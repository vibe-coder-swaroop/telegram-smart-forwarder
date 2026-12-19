
"""Core engine: per-route ordered queues, backfill -> live handoff,
rules, deduplication, checkpoints, and forum topic mapping.
"""

import asyncio
import heapq
import itertools
import logging
from dataclasses import dataclass
from typing import Optional

from source.smartforward.caption import (
    apply_ops,
    chunk_text,
    split_for_limit,
)
from source.smartforward.config import AppConfig, RouteCfg, RuleCfg
from source.smartforward.matcher import combine, matches
from source.smartforward.chatref import parse_chat_ref, resolve_chat
from source.smartforward.errors import UserError, explain
from source.smartforward.sender import Sender, Unavailable
from source.smartforward.store import Store
from source.smartforward import transfer
from source.smartforward.tele_utils import (
    describe,
    is_protected,
    source_topic_id,
)

log = logging.getLogger("smartforward")


class StopRoute(RuntimeError):
    """A route stops on purpose (on_failure=halt, or queue mode keeping its order)."""


class RunnerList(list):
    """The routes of a run; `skipped` holds (name, reason) of routes that could not start."""
    skipped: tuple = ()


def _peer_id(entity) -> int:
    try:
        from telethon import utils
        return utils.get_peer_id(entity)
    except Exception:
        return entity.id

@dataclass
class Unit:
    """One message, or one album sharing a grouped_id."""

    msgs: list
    enqueued: float = 0.0

    @property
    def first_id(self) -> int:
        return min(m.id for m in self.msgs)

    @property
    def last_id(self) -> int:
        return max(m.id for m in self.msgs)

class RouteRunner:

    def __init__(
        self,
        cfg: RouteCfg,
        client,
        store: Store,
        sender: Sender,
        dry_run: bool = False,
    ):
        self.cfg = cfg
        self.client = client
        self.store = store
        self.sender = sender
        self.dry_run = dry_run
        self.queue_mode = False
        self.error = None  # why this route stopped early, in plain words

        self.src = None
        self.dest = None

        self.src_id = 0
        self.dest_id = 0

        self.src_title = cfg.name
        self.restricted = False
        self.key = ""

        self.topic_map = {}

        self._heap = []
        self._seq = itertools.count()
        self._wake = asyncio.Event()

        self.stats = {
            "sent": 0,
            "skipped": 0,
            "failed": 0,
        }

    # ---------------------------------------------------------
    # Setup
    # ---------------------------------------------------------

    def _topic_from_link(self):
        """A topic link (t.me/group/5) names the topic to copy from, when the group is a forum."""
        try:
            hint = parse_chat_ref(self.cfg.source).topic
        except ValueError:
            return
        if hint is None or self.cfg.source_topic is not None:
            return
        if getattr(self.src, "forum", False):
            self.cfg.source_topic = hint
            log.info("[%s] Copying only topic %s, taken from the source link", self.cfg.name, hint)
        else:
            log.info("[%s] The number in the source link is ignored: that chat is not a forum", self.cfg.name)

    async def resolve(self):

        self.src = await resolve_chat(self.client, self.cfg.source, "source")
        self.dest = await resolve_chat(self.client, self.cfg.destination, "destination")
        self._topic_from_link()

        self.src_id = _peer_id(self.src)
        self.dest_id = _peer_id(self.dest)

        self.src_title = (
            getattr(self.src, "title", None)
            or getattr(self.src, "first_name", None)
            or self.cfg.name
        )
        self.restricted = is_protected(chat=self.src)

        self.key = (
            f"{self.src_id}:"
            f"{self.cfg.source_topic or 0}"
            f"->{self.dest_id}"
        )

        if self.restricted:
            raise RuntimeError(
                "Source has protected content enabled. "
                "Forwarding is stopped. Use an authorized source "
                "where transfer is permitted."
            )

        if self.cfg.mirror_topics:
            await self._load_topic_map()

    # ---------------------------------------------------------
    # Forum topic mapping
    # ---------------------------------------------------------

    async def _load_topic_map(self):

        from telethon import utils
        from telethon.tl.functions.channels import (
            GetForumTopicsRequest,
            CreateForumTopicRequest,
        )

        async def get_topics(entity):

            channel = utils.get_input_channel(
                await self.client.get_input_entity(entity)
            )

            result = await self.client(
                GetForumTopicsRequest(
                    channel=channel,
                    q="",
                    offset_date=None,
                    offset_id=0,
                    offset_topic=0,
                    limit=100,
                )
            )

            return channel, result.topics

        # Read source and destination topics.
        _, source_topics = await get_topics(self.src)

        destination_channel, destination_topics = (
            await get_topics(self.dest)
        )

        destination_by_name = {
            topic.title: topic.id
            for topic in destination_topics
        }

        # Create missing destination topics.
        # Existing destination topics are never renamed or deleted.
        for source_topic in source_topics:

            if source_topic.id == 1:
                continue

            if source_topic.title not in destination_by_name:

                if self.dry_run:
                    log.info(
                        "[DRY RUN][%s] Would create topic: %s",
                        self.cfg.name,
                        source_topic.title,
                    )
                    continue

                log.info(
                    "[%s] Creating destination topic: %s",
                    self.cfg.name,
                    source_topic.title,
                )

                await self.client(
                    CreateForumTopicRequest(
                        channel=destination_channel,
                        title=source_topic.title,
                        random_id=utils.generate_random_long(),
                    )
                )

        # Refresh destination topics after creation.
        _, destination_topics = await get_topics(self.dest)

        destination_by_name = {
            topic.title: topic.id
            for topic in destination_topics
        }

        # General topic always maps to General.
        self.topic_map = {
            1: 1,
        }

        for source_topic in source_topics:

            if source_topic.id == 1:
                continue

            destination_id = destination_by_name.get(
                source_topic.title
            )

            if destination_id is not None:

                self.topic_map[source_topic.id] = destination_id

            else:

                log.warning(
                    "[%s] Destination topic not mapped: %s",
                    self.cfg.name,
                    source_topic.title,
                )

        log.info(
            "[%s] Topic mapping completed: %s topics mapped",
            self.cfg.name,
            len(self.topic_map),
        )

    # ---------------------------------------------------------
    # Live event handlers
    # ---------------------------------------------------------

    def register_live(self):

        from telethon import events

        async def on_message(event):

            if event.grouped_id:
                return

            self._push([event.message])

        async def on_album(event):

            self._push(list(event.messages))

        self.client.add_event_handler(
            on_message,
            events.NewMessage(chats=[self.src]),
        )

        self.client.add_event_handler(
            on_album,
            events.Album(chats=[self.src]),
        )

    # ---------------------------------------------------------
    # Queue
    # ---------------------------------------------------------

    def _in_scope(self, m) -> bool:

        st = self.cfg.source_topic

        if st is None:
            return True

        topic = source_topic_id(m)

        return topic == st or (st == 1 and topic is None)

    def _push(self, msgs: list):

        msgs = [
            m for m in msgs
            if self._in_scope(m)
        ]

        if not msgs:
            return

        loop = asyncio.get_event_loop()

        unit = Unit(
            sorted(msgs, key=lambda m: m.id),
            loop.time(),
        )

        heapq.heappush(
            self._heap,
            (
                unit.first_id,
                next(self._seq),
                unit,
            ),
        )

        self._wake.set()

    # ---------------------------------------------------------
    # Main loops
    # ---------------------------------------------------------

    async def run(self, backfill: bool, live: bool):

        if backfill and self.cfg.backfill.get("enabled", True):
            await self.run_backfill()

        if live and self.cfg.live:

            log.info(
                "[%s] Live mode: waiting for new messages",
                self.cfg.name,
            )

            await self.run_live()

    async def run_backfill(self):

        bf = self.cfg.backfill

        start = max(
            int(bf.get("min_id") or 0),
            self.store.get_checkpoint(self.key),
        )

        kwargs = dict(
            reverse=True,
            min_id=start,
        )

        if self.cfg.source_topic:
            kwargs["reply_to"] = self.cfg.source_topic

        if bf.get("since"):

            from datetime import datetime

            kwargs["offset_date"] = datetime.fromisoformat(
                bf["since"]
            )

        if bf.get("limit"):
            kwargs["limit"] = int(bf["limit"])

        log.info(
            "[%s] Backfill from message ID > %s",
            self.cfg.name,
            start,
        )

        units = self._backfill_units(kwargs)
        if self.queue_mode:
            units = self._queued_units(units)
        await self._pipeline(units)

        log.info(
            "[%s] Backfill finished: %s",
            self.cfg.name,
            self.stats,
        )

    async def _backfill_units(self, kwargs):
        group = []
        gid = None

        async for m in self.client.iter_messages(
            self.src,
            **kwargs,
        ):

            if not self._in_scope(m):
                continue

            current_gid = getattr(m, "grouped_id", None)

            if group and (
                current_gid is None
                or current_gid != gid
                or len(group) >= 10
            ):

                yield Unit(group)

                group = []
                gid = None

            if current_gid is None:

                yield Unit([m])

            else:

                group.append(m)
                gid = current_gid

        if group:
            yield Unit(group)

    def _to_prefetch(self, unit: Unit) -> list:
        """Messages that will need a download, so skipped items are not fetched."""
        if self.dry_run or self.cfg.send_mode != "reupload":
            return []
        return self._pending(unit)

    def _pending(self, unit: Unit) -> list:
        """Media in this unit that a rule matches and that was not sent before."""
        cfg = self.cfg
        pairs = [(m, describe(m)) for m in unit.msgs if self._eligible(m)]
        pairs = [(m, i) for m, i in pairs if i.media_types]
        if not pairs or self._select_rule([i for _, i in pairs]) is None:
            return []
        return [
            m for m, i in pairs
            if i.media_types - {"text"} and "unsupported" not in i.media_types
            and not (cfg.skip_duplicates and self.store.was_sent(self.src_id, m.id, self.dest_id))
            and not (cfg.dedupe_by_file and i.uid and cfg.dedupe_scope != "topic"
                     and self.store.file_sent(self.dest_id, None, i.uid))
        ]

    async def _queued_units(self, units):
        """Scan the whole source first, list the queue, then hand it out in source order."""
        queue = []  # message ids only; messages are re-read just before download
        per_topic = {}
        async for unit in units:
            msgs = self._pending(unit)
            if not msgs:
                continue
            topic = source_topic_id(msgs[0]) or 1
            for m in msgs:
                per_topic[topic] = per_topic.get(topic, 0) + 1
                info = describe(m)
                log.info("[%s] queue %d: topic %s #%d msg %s %s %s", self.cfg.name,
                         sum(per_topic.values()), topic, per_topic[topic], m.id,
                         "/".join(sorted(info.media_types - {"text"})), info.filename or "")
            queue.append([m.id for m in unit.msgs])
        log.info("[%s] Scan finished: %d files in %d topic(s)", self.cfg.name,
                 sum(per_topic.values()), len(per_topic))
        if self.dry_run:
            return
        for ids in queue:
            msgs = [m for m in await self.client.get_messages(self.src, ids=ids) if m]
            if msgs:
                yield Unit(msgs)
            else:
                log.warning("[%s] Messages %s no longer exist; skipped", self.cfg.name, ids)

    async def _pipeline(self, units):
        """Download ahead in one task while this one uploads in the original order."""
        size = transfer.queue_size()
        if size == 0:
            async for unit in units:
                await self._process(unit)
            return

        queue = asyncio.Queue()
        slots = asyncio.Semaphore(size + 1)  # waiting items plus the one uploading

        async def downloader():
            try:
                async for unit in units:
                    await slots.acquire()
                    msgs = self._to_prefetch(unit)
                    if msgs:
                        await self.sender.prefetch(msgs, self.cfg.max_retries)  # saved in the spool
                    queue.put_nowait(unit)
            finally:
                queue.put_nowait(None)

        task = asyncio.create_task(downloader())
        try:
            while (unit := await queue.get()) is not None:
                try:
                    await self._process(unit)
                finally:
                    slots.release()
            await task  # surface errors from reading the source
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            # downloads that were not uploaded stay in the spool for the next run

    async def run_live(self):

        loop = asyncio.get_event_loop()

        while True:

            if not self._heap:

                self._wake.clear()
                await self._wake.wait()

                continue

            unit = self._heap[0][2]

            wait = (
                unit.enqueued
                + self.cfg.settle_seconds
                - loop.time()
            )

            if wait > 0:

                await asyncio.sleep(wait)
                continue

            heapq.heappop(self._heap)

            await self._process(unit)

    async def retry_failed(self):

        for row_id, ids in self.store.list_failed(self.key):

            msgs = [
                m
                for m in await self.client.get_messages(
                    self.src,
                    ids=ids,
                )
                if m
            ]

            if msgs and await self._process(
                Unit(msgs),
                advance=False,
            ):

                self.store.clear_failed(row_id)

    # ---------------------------------------------------------
    # Processing and rules
    # ---------------------------------------------------------

    def _eligible(self, m) -> bool:

        if is_protected(m):
            log.warning("[%s] Message %s is protected; skipped", self.cfg.name, m.id)
            return False

        return getattr(m, "action", None) is None

    def _select_rule(self, infos) -> Optional[RuleCfg]:

        merged = combine(infos)

        for rule in self.cfg.rules:

            if matches(merged, rule.match):
                return rule

        return None

    async def _process(self, unit: Unit, advance: bool = True) -> bool:
        """Process one unit. An unexpected problem with one message is recorded and does not stop the route."""
        try:
            return await self._process_unit(unit, advance)
        except (StopRoute, asyncio.CancelledError):
            raise
        except Exception as e:
            ids = [m.id for m in unit.msgs]
            log.error("[%s] Unexpected problem with messages %s: %s", self.cfg.name, ids, explain(e))
            log.debug("details", exc_info=True)
            self.stats["failed"] += 1
            self.store.record_failed(self.key, ids, f"{type(e).__name__}: {e}")
            if self.cfg.on_failure == "halt" or self.queue_mode:
                raise StopRoute(f"Stopped at messages {ids}: {explain(e)}") from e
            return False

    async def _process_unit(
        self,
        unit: Unit,
        advance: bool = True,
    ) -> bool:

        cfg = self.cfg

        msgs = [
            m for m in unit.msgs
            if self._eligible(m)
        ]

        infos_all = [
            describe(m)
            for m in msgs
        ]

        pairs = [
            (m, i)
            for m, i in zip(msgs, infos_all)
            if i.media_types
        ]

        ok = True

        if pairs:

            rule = self._select_rule(
                [i for _, i in pairs]
            )

            if rule is None:

                if cfg.on_unmatched == "log":

                    log.info(
                        "[%s] No rule matched messages %s",
                        cfg.name,
                        [m.id for m, _ in pairs],
                    )

                self.stats["skipped"] += 1

            else:

                ok = await self._deliver(pairs, rule)

        if not ok and self.queue_mode:
            raise StopRoute(
                f"Queue stopped at messages {[m.id for m in unit.msgs]} to keep the order. "
                "Fix the problem and run --queue again.")

        if ok and advance and not self.dry_run:

            self.store.set_checkpoint(
                self.key,
                unit.last_id,
            )

        return ok

    # ---------------------------------------------------------
    # Delivery
    # ---------------------------------------------------------

    def _record(self, keep, sent, topic) -> None:
        """Remember what was delivered, so a retry never sends it again."""
        scope_topic = topic if self.cfg.dedupe_scope == "topic" else None
        for idx, (m, i) in enumerate(keep):
            dest_msg = sent[idx].id if idx < len(sent) else sent[0].id
            self.store.record_sent(self.src_id, m.id, self.dest_id, dest_msg, topic, i.uid, scope_topic)

    async def _deliver(
        self,
        pairs,
        rule: RuleCfg,
    ) -> bool:

        cfg = self.cfg

        # Select destination topic.
        if cfg.mirror_topics:

            source_tid = source_topic_id(
                pairs[0][0]
            ) or 1

            topic = self.topic_map.get(source_tid)

            if topic is None:

                log.error(
                    "[%s] No destination topic mapping for "
                    "source topic %s. Skipping.",
                    cfg.name,
                    source_tid,
                )

                self.stats["failed"] += 1
                return False

            if topic == 1:
                topic = None

        else:

            topic = (
                rule.topic
                if rule.topic and rule.topic > 1
                else None
            )

        # Duplicate checking.
        keep = []

        for m, i in pairs:

            if (
                cfg.skip_duplicates
                and self.store.was_sent(
                    self.src_id,
                    m.id,
                    self.dest_id,
                )
            ):
                continue

            if cfg.dedupe_by_file and i.uid:

                scope_topic = (
                    topic
                    if cfg.dedupe_scope == "topic"
                    else None
                )

                if self.store.file_sent(
                    self.dest_id,
                    scope_topic,
                    i.uid,
                ):

                    log.info(
                        "[%s] Skip duplicate file (message %s)",
                        cfg.name,
                        m.id,
                    )

                    continue

            keep.append((m, i))

        if not keep:

            self.stats["skipped"] += 1
            return True

        # Determine message type.
        is_text = all(
            i.media_types == {"text"}
            for _, i in keep
        )

        if (
            not is_text
            and any(
                "unsupported" in i.media_types
                for _, i in keep
            )
        ):

            log.warning(
                "[%s] Unsupported media in messages %s; skipped",
                cfg.name,
                [m.id for m, _ in keep],
            )

            self.stats["skipped"] += 1
            return True

        limit = 4096 if is_text else rule.max_length

        captions = []
        extras = []

        for m, i in keep:

            ctx = {
                "source": self.src_title,
                "filename": i.filename,
                "msg_id": m.id,
                "rule": rule.name,
                "topic": topic or "",
                "date": (
                    i.date.strftime("%Y-%m-%d")
                    if i.date
                    else ""
                ),
            }

            text = apply_ops(
                i.caption_md,
                rule.ops,
                ctx,
            )

            if is_text:

                captions.append(text)

            else:

                head, rest = split_for_limit(
                    text,
                    limit,
                )

                captions.append(head)

                if rest and rule.overflow == "followup":
                    extras.append(rest)

        ids = [
            m.id for m, _ in keep
        ]

        types = sorted({
            t
            for _, i in keep
            for t in i.media_types
        })

        if is_text and not any(captions):

            self.stats["skipped"] += 1
            return True

        # Reply handling.
        reply_to = topic

        if cfg.keep_replies and keep[0][0].is_reply:

            mapped = self.store.get_mapping(
                self.src_id,
                keep[0][0].reply_to_msg_id,
                self.dest_id,
            )

            if mapped and (mapped[1] or None) == topic:
                reply_to = mapped[0]

        # Dry-run mode.
        if self.dry_run:

            log.info(
                "[DRY RUN][%s] Would send messages %s "
                "%s -> %s topic=%s rule=%r caption=%r",
                cfg.name,
                ids,
                types,
                cfg.destination,
                topic,
                rule.name,
                (captions[0] or "")[:80],
            )

            return True

        # Send messages.
        sent = []
        try:

            if is_text:

                for chunk in chunk_text(
                    captions[0],
                    4096,
                ):

                    sent += await self.sender.send_text(
                        self.dest,
                        chunk,
                        reply_to,
                        cfg.max_retries,
                    )

            else:

                sent = await self.sender.send_media(
                    [m for m, _ in keep],
                    self.dest,
                    captions,
                    reply_to,
                    cfg.send_mode,
                    cfg.max_retries,
                    self.src_id,
                    self.restricted,
                )

        except Exception as e:

            self.stats["failed"] += 1

            if isinstance(e, Unavailable):  # gone for good: counted apart, never retried
                self.stats["unavailable"] = self.stats.get("unavailable", 0) + 1

            log.error(
                "[%s] FAILED messages %s: %s: %s",
                cfg.name,
                ids,
                type(e).__name__,
                e,
            )

            self.store.record_failed(
                self.key,
                ids,
                f"{type(e).__name__}: {e}",
            )

            if sent:  # part of a long text was delivered: remember it so a retry does not repeat it
                self._record(keep, sent, topic)

            if cfg.on_failure == "halt":
                raise StopRoute(f"Stopped at messages {ids}: {explain(e)}") from e

            return False

        # The delivery is recorded BEFORE anything optional, so a later failure never sends the media again.
        self._record(keep, sent, topic)

        for extra in extras:

            try:

                for chunk in chunk_text(
                    extra,
                    4096,
                ):

                    await self.sender.send_text(
                        self.dest,
                        chunk,
                        topic,
                        cfg.max_retries,
                    )

            except Exception as e:

                self.stats["followup_failed"] = self.stats.get("followup_failed", 0) + 1

                log.error(
                    "[%s] The caption overflow of messages %s was not sent (%s: %s); the media itself was delivered",
                    cfg.name,
                    ids,
                    type(e).__name__,
                    e,
                )

                self.store.record_failed(
                    self.key,
                    ids,
                    f"caption overflow not sent: {type(e).__name__}: {e}",
                )

                break

        self.stats["sent"] += len(keep)

        log.info(
            "[%s] Sent messages %s %s -> topic %s (rule %r)",
            cfg.name,
            ids,
            types,
            topic,
            rule.name,
        )

        await asyncio.sleep(cfg.delay_seconds)

        return True

# -------------------------------------------------------------
# Run all routes
# -------------------------------------------------------------

async def run_all(
    client,
    app: AppConfig,
    store: Store,
    mode: str = "both",
    dry_run: bool = False,
    retry_failed: bool = False,
    media_dir: str = "media",
    queue: bool = False,
    tracker=None,
):
    """Run routes in backfill, live, or both modes."""

    await client.get_dialogs()

    sender = Sender(
        client,
        media_dir,
        tracker,
    )

    runners = RunnerList()
    skipped = []

    for route in app.routes:

        runner = RouteRunner(route, client, store, sender, dry_run)

        if queue:  # always download from the source, then upload
            route.send_mode = "reupload"
            runner.queue_mode = True

        try:
            await runner.resolve()
        except asyncio.CancelledError:
            raise
        except Exception as e:  # one unusable route must not stop the others
            message = explain(e)
            log.error("[%s] This route is skipped: %s", route.name, message)
            skipped.append((route.name, message))
            continue

        runners.append(runner)

    runners.skipped = tuple(skipped)

    if not runners:
        raise UserError("No route could start:\n" + "\n".join(f"- {n}: {m}" for n, m in skipped))

    if tracker is not None:
        tracker.runners = runners  # the run's counters, read for the session summary

    async def guarded(runner, coro):
        try:
            await coro
        except asyncio.CancelledError:
            raise
        except Exception as e:  # only this route stops; the others carry on
            runner.error = explain(e)
            log.error("[%s] Stopped: %s", runner.cfg.name, runner.error)
            log.debug("details", exc_info=True)

    if retry_failed:
        await asyncio.gather(*[guarded(r, r.retry_failed()) for r in runners])
        return runners

    do_live = not queue and mode in ("live", "both")
    do_backfill = queue or mode in ("backfill", "both")

    if do_live:
        for runner in runners:
            runner.register_live()

    try:
        runners = await asyncio.gather(*[guarded(r, r.run(do_backfill, do_live)) for r in runners])
    finally:
        try:
            await sender.close()
        except Exception as e:  # closing must never mask the run result
            log.debug("Sender close failed: %s", e)
    return runners
