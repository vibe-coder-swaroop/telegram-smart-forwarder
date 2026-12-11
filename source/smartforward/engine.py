"""Core engine: per-route ordered queues, backfill -> live handoff, rules, dedup, checkpoints."""
import asyncio
import heapq
import itertools
import logging
from dataclasses import dataclass
from typing import List, Optional

from source.smartforward.caption import apply_ops, chunk_text, split_for_limit
from source.smartforward.config import AppConfig, RouteCfg, RuleCfg
from source.smartforward.matcher import combine, matches
from source.smartforward.sender import Sender
from source.smartforward.store import Store
from source.smartforward.tele_utils import FILE_TYPES, describe, source_topic_id

log = logging.getLogger("smartforward")


def _peer_id(entity) -> int:
    try:
        from telethon import utils
        return utils.get_peer_id(entity)
    except Exception:
        return entity.id


@dataclass
class Unit:
    """One message, or one album (messages sharing a grouped_id)."""
    msgs: list
    enqueued: float = 0.0

    @property
    def first_id(self) -> int:
        return min(m.id for m in self.msgs)

    @property
    def last_id(self) -> int:
        return max(m.id for m in self.msgs)


class RouteRunner:
    def __init__(self, cfg: RouteCfg, client, store: Store, sender: Sender, dry_run: bool = False):
        self.cfg, self.client, self.store, self.sender, self.dry_run = cfg, client, store, sender, dry_run
        self.src = self.dest = None
        self.src_id = self.dest_id = 0
        self.src_title = cfg.name
        self.restricted = False
        self.key = ""
        self._heap, self._seq = [], itertools.count()
        self._wake = asyncio.Event()
        self.stats = {"sent": 0, "skipped": 0, "failed": 0}

    # -- setup ---------------------------------------------------------------
    async def resolve(self):
        self.src = await self.client.get_entity(self.cfg.source)
        self.dest = await self.client.get_entity(self.cfg.destination)
        self.src_id, self.dest_id = _peer_id(self.src), _peer_id(self.dest)
        self.src_title = getattr(self.src, "title", None) or getattr(self.src, "first_name", None) or self.cfg.name
        self.restricted = bool(getattr(self.src, "noforwards", False))
        self.key = f"{self.src_id}:{self.cfg.source_topic or 0}->{self.dest_id}"
        if self.restricted:
            log.info("[%s] source has 'restrict saving content' - using download+upload", self.cfg.name)

    def register_live(self):
        from telethon import events

        async def on_message(event):
            if event.grouped_id:
                return  # albums are delivered by the Album handler below
            self._push([event.message])

        async def on_album(event):
            self._push(list(event.messages))

        self.client.add_event_handler(on_message, events.NewMessage(chats=[self.src]))
        self.client.add_event_handler(on_album, events.Album(chats=[self.src]))

    # -- queue -----------------------------------------------------------------
    def _in_scope(self, m) -> bool:
        st = self.cfg.source_topic
        if st is None:
            return True
        t = source_topic_id(m)
        return t == st or (st == 1 and t is None)

    def _push(self, msgs: list):
        msgs = [m for m in msgs if self._in_scope(m)]
        if not msgs:
            return
        loop = asyncio.get_event_loop()
        unit = Unit(sorted(msgs, key=lambda m: m.id), loop.time())
        heapq.heappush(self._heap, (unit.first_id, next(self._seq), unit))
        self._wake.set()

    # -- main loops ---------------------------------------------------------------
    async def run(self, backfill: bool, live: bool):
        if backfill and self.cfg.backfill.get("enabled", True):
            await self.run_backfill()
        if live and self.cfg.live:
            log.info("[%s] live mode: waiting for new messages", self.cfg.name)
            await self.run_live()

    async def run_backfill(self):
        bf = self.cfg.backfill
        start = max(int(bf.get("min_id") or 0), self.store.get_checkpoint(self.key))
        kwargs = dict(reverse=True, min_id=start)
        if self.cfg.source_topic:
            kwargs["reply_to"] = self.cfg.source_topic
        if bf.get("since"):
            from datetime import datetime
            kwargs["offset_date"] = datetime.fromisoformat(bf["since"])
        if bf.get("limit"):
            kwargs["limit"] = int(bf["limit"])
        log.info("[%s] backfill from message id > %s", self.cfg.name, start)

        group, gid = [], None
        async for m in self.client.iter_messages(self.src, **kwargs):
            if not self._in_scope(m):
                continue
            g = getattr(m, "grouped_id", None)
            if group and (g is None or g != gid or len(group) >= 10):
                await self._process(Unit(group))
                group, gid = [], None
            if g is None:
                await self._process(Unit([m]))
            else:
                group.append(m)
                gid = g
        if group:
            await self._process(Unit(group))
        log.info("[%s] backfill finished %s", self.cfg.name, self.stats)

    async def run_live(self):
        loop = asyncio.get_event_loop()
        while True:
            if not self._heap:
                self._wake.clear()
                await self._wake.wait()
                continue
            unit = self._heap[0][2]
            wait = unit.enqueued + self.cfg.settle_seconds - loop.time()
            if wait > 0:
                await asyncio.sleep(wait)
                continue  # re-peek: an earlier-id album may have arrived meanwhile
            heapq.heappop(self._heap)
            await self._process(unit)

    async def retry_failed(self):
        for row_id, ids in self.store.list_failed(self.key):
            msgs = [m for m in await self.client.get_messages(self.src, ids=ids) if m]
            if msgs and await self._process(Unit(msgs), advance=False):
                self.store.clear_failed(row_id)

    # -- processing -----------------------------------------------------------------
    def _eligible(self, m) -> bool:
        return getattr(m, "action", None) is None

    def _select_rule(self, infos) -> Optional[RuleCfg]:
        merged = combine(infos)
        for rule in self.cfg.rules:
            if matches(merged, rule.match):
                return rule
        return None

    async def _process(self, unit: Unit, advance: bool = True) -> bool:
        cfg = self.cfg
        msgs = [m for m in unit.msgs if self._eligible(m)]
        infos_all = [describe(m) for m in msgs]
        pairs = [(m, i) for m, i in zip(msgs, infos_all) if i.media_types]
        ok = True
        if pairs:
            rule = self._select_rule([i for _, i in pairs])
            if rule is None:
                if cfg.on_unmatched == "log":
                    log.info("[%s] no rule matched message(s) %s", cfg.name, [m.id for m, _ in pairs])
                self.stats["skipped"] += 1
            else:
                ok = await self._deliver(pairs, rule)
        if ok and advance and not self.dry_run:
            self.store.set_checkpoint(self.key, unit.last_id)
        return ok

    async def _deliver(self, pairs, rule: RuleCfg) -> bool:
        cfg = self.cfg
        topic = rule.topic if rule.topic and rule.topic > 1 else None

        keep = []
        for m, i in pairs:
            if cfg.skip_duplicates and self.store.was_sent(self.src_id, m.id, self.dest_id):
                continue
            if cfg.dedupe_by_file and i.uid:
                scope_topic = topic if cfg.dedupe_scope == "topic" else None
                if self.store.file_sent(self.dest_id, scope_topic, i.uid):
                    log.info("[%s] skip duplicate file (msg %s)", cfg.name, m.id)
                    continue
            keep.append((m, i))
        if not keep:
            self.stats["skipped"] += 1
            return True

        is_text = all(i.media_types == {"text"} for _, i in keep)
        if not is_text and any("unsupported" in i.media_types for _, i in keep):
            log.warning("[%s] message(s) %s contain unsupported media (poll/location/contact); skipped",
                        cfg.name, [m.id for m, _ in keep])
            self.stats["skipped"] += 1
            return True

        limit = 4096 if is_text else rule.max_length
        captions, extras = [], []
        for m, i in keep:
            ctx = {"source": self.src_title, "filename": i.filename, "msg_id": m.id, "rule": rule.name,
                   "topic": topic or "", "date": i.date.strftime("%Y-%m-%d") if i.date else ""}
            text = apply_ops(i.caption_md, rule.ops, ctx)
            if is_text:
                captions.append(text)
            else:
                head, rest = split_for_limit(text, limit)
                captions.append(head)
                if rest and rule.overflow == "followup":
                    extras.append(rest)
        ids = [m.id for m, _ in keep]
        types = sorted({t for _, i in keep for t in i.media_types})

        if is_text and not any(captions):
            self.stats["skipped"] += 1
            return True  # text emptied by the caption rules -> nothing to send

        reply_to = topic
        if cfg.keep_replies and keep[0][0].is_reply:
            mapped = self.store.get_mapping(self.src_id, keep[0][0].reply_to_msg_id, self.dest_id)
            if mapped and (mapped[1] or None) == topic:
                reply_to = mapped[0]

        if self.dry_run:
            log.info("[DRY RUN][%s] would send msgs %s %s -> %s topic=%s rule=%r caption=%r",
                     cfg.name, ids, types, cfg.destination, topic, rule.name, (captions[0] or "")[:80])
            return True

        try:
            if is_text:
                sent = []
                for chunk in chunk_text(captions[0], 4096):
                    sent += await self.sender.send_text(self.dest, chunk, reply_to, cfg.max_retries)
            else:
                sent = await self.sender.send_media([m for m, _ in keep], self.dest, captions, reply_to,
                                                    cfg.send_mode, cfg.max_retries, self.src_id, self.restricted)
                for extra in extras:
                    for chunk in chunk_text(extra, 4096):
                        await self.sender.send_text(self.dest, chunk, topic, cfg.max_retries)
        except Exception as e:
            self.stats["failed"] += 1
            log.error("[%s] FAILED msgs %s: %s: %s", cfg.name, ids, type(e).__name__, e)
            self.store.record_failed(self.key, ids, f"{type(e).__name__}: {e}")
            if cfg.on_failure == "halt":
                raise
            return False

        scope_topic = topic if cfg.dedupe_scope == "topic" else None
        for idx, (m, i) in enumerate(keep):
            dest_msg = sent[idx].id if idx < len(sent) else sent[0].id
            self.store.record_sent(self.src_id, m.id, self.dest_id, dest_msg, topic, i.uid, scope_topic)
        self.stats["sent"] += len(keep)
        log.info("[%s] sent msgs %s %s -> topic %s (rule %r)", cfg.name, ids, types, topic, rule.name)
        await asyncio.sleep(cfg.delay_seconds)
        return True


async def run_all(client, app: AppConfig, store: Store, mode: str = "both", dry_run: bool = False,
                  retry_failed: bool = False, media_dir: str = "media"):
    """mode: backfill | live | both"""
    await client.get_dialogs()  # fills Telethon's entity cache so numeric ids resolve
    sender = Sender(client, media_dir)
    runners = []
    for r in app.routes:
        runner = RouteRunner(r, client, store, sender, dry_run)
        await runner.resolve()
        runners.append(runner)

    if retry_failed:
        for r in runners:
            await r.retry_failed()
        return runners

    do_live = mode in ("live", "both")
    do_backfill = mode in ("backfill", "both")
    if do_live:
        for r in runners:  # register BEFORE backfill so nothing posted meanwhile is missed
            r.register_live()
    await asyncio.gather(*[r.run(do_backfill, do_live) for r in runners])
    return runners
