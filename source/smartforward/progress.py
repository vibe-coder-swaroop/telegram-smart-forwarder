"""Live tracking of every download and upload, and text reports for sessions."""
import contextlib
import logging
import os
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional

log = logging.getLogger("smartforward")
CURRENT = {"tracker": None}  # the tracker of the run in this process, if any
RESUMABLE = ("stopped", "interrupted", "failed", "finished")
STALE_AFTER = 120  # seconds without a heartbeat means the process is gone


def human_size(n) -> str:
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


def human_time(seconds) -> str:
    seconds = int(max(0, seconds))
    h, rest = divmod(seconds, 3600)
    m, s = divmod(rest, 60)
    return f"{h}h {m:02d}m" if h else f"{m}m {s:02d}s" if m else f"{s}s"


def bar(fraction: float, width: int = 10) -> str:
    filled = int(max(0.0, min(1.0, fraction)) * width)
    return "█" * filled + "░" * (width - filled)


def when(ts) -> str:
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M") if ts else "-"


@dataclass
class Transfer:
    name: str
    direction: str  # "down" or "up"
    total: int = 0
    done: int = 0
    msg_id: Optional[int] = None
    attempt: int = 1
    state: str = "running"
    error: str = ""
    started: float = field(default_factory=time.time)
    updated: float = field(default_factory=time.time)
    speed: float = 0.0
    db_id: Optional[int] = None

    @property
    def fraction(self) -> float:
        return self.done / self.total if self.total else 0.0

    @property
    def eta(self) -> Optional[float]:
        return (self.total - self.done) / self.speed if self.speed > 0 and self.total > self.done else None


class Tracker:
    """Knows every transfer of one run. Optionally mirrors them into the database for the session."""

    def __init__(self, store=None, session: Optional[str] = None):
        self.store, self.session = store, session
        self.active = {}
        self.recent = deque(maxlen=8)
        self.files_done = self.files_failed = 0
        self.bytes = {"down": 0, "up": 0}
        self.runners = []
        self.started = time.time()
        self._attempts = {}

    def _db(self, call, *args, **kwargs):
        if self.store is not None and self.session:
            try:
                return call(*args, **kwargs)
            except Exception as e:  # progress must never break a transfer
                log.debug("Could not record progress: %s", e)

    @contextlib.contextmanager
    def transfer(self, direction: str, name: str, total: int = 0, msg_id=None):
        """Use as `with tracker.transfer("down", name, size, msg_id) as progress:` and pass `progress` as the
        progress callback. Leaving the block records success, or failure with the error."""
        key = (direction, msg_id if msg_id is not None else name)
        self._attempts[key] = self._attempts.get(key, 0) + 1
        t = Transfer(name=name, direction=direction, total=total or 0, msg_id=msg_id, attempt=self._attempts[key])
        self.active[key] = t
        t.db_id = self._db(self.store.add_transfer, self.session, msg_id, name, direction, t.total, t.attempt) \
            if self.store is not None else None
        label, last_step = f"{'download' if direction == 'down' else 'upload'} {name}", [-1]

        def callback(done, total_now=0):
            now = time.time()
            if total_now:
                t.total = total_now
            dt = now - t.updated
            if dt >= 0.25 and done >= t.done:
                inst = (done - t.done) / dt
                t.speed = inst if t.speed == 0 else 0.7 * t.speed + 0.3 * inst
                t.updated = now
            t.done = done
            if t.total:
                step = int(done * 10 / t.total)
                if step != last_step[0]:
                    last_step[0] = step
                    log.info("%s: %d%%", label, step * 10)

        try:
            yield callback
        except BaseException as e:
            t.state = "failed" if isinstance(e, Exception) else "stopped"  # cancelled or interrupted is not a failure
            t.error = f"{type(e).__name__}: {e}"[:300]
            self._finish(key, t)
            raise
        t.state, t.done = "done", max(t.done, t.total)
        self._attempts.pop(key, None)
        self._finish(key, t)

    def _finish(self, key, t: Transfer):
        self.active.pop(key, None)
        t.updated = time.time()
        if t.state == "done":
            self.files_done += 1
            self.bytes[t.direction] += t.done
        elif t.state == "failed":
            self.files_failed += 1
        self.recent.appendleft(t)
        if t.db_id is not None:
            self._db(self.store.update_transfer, t.db_id, t.done, t.total, t.state, t.error)

    def flush(self):
        """Write the progress of running transfers to the database (called by the heartbeat)."""
        for t in list(self.active.values()):
            if t.db_id is not None:
                self._db(self.store.update_transfer, t.db_id, t.done, t.total, "running", "")
        if self.session:
            self._db(self.store.update_session, self.session, updated=time.time())

    def totals(self) -> dict:
        return {"done": self.files_done, "failed": self.files_failed, "running": len(self.active),
                "down": self.bytes["down"], "up": self.bytes["up"]}


# -- reports ----------------------------------------------------------------------------
def effective_status(row: dict, now: Optional[float] = None) -> str:
    if row["status"] == "running" and (now or time.time()) - (row["updated"] or 0) > STALE_AFTER:
        return "interrupted"
    return row["status"]


def _transfer_lines(items) -> list:
    lines = []
    for t in items:
        arrow = "⬇" if t.direction == "down" else "⬆"
        speed = f" · {human_size(t.speed)}/s" if t.speed > 0 else ""
        eta = f" · ETA {human_time(t.eta)}" if t.eta is not None else ""
        retry = f" · attempt {t.attempt}" if t.attempt > 1 else ""
        lines.append(f"{arrow} {t.name[:48]}\n   {bar(t.fraction)} {t.fraction * 100:.0f}% · "
                     f"{human_size(t.done)}/{human_size(t.total) if t.total else '?'}{speed}{eta}{retry}")
    return lines


def _from_rows(rows: list) -> list:
    out = []
    for r in rows:
        t = Transfer(name=r["name"], direction=r["direction"], total=r["total"] or 0, done=r["done"] or 0,
                     msg_id=r["msg_id"], attempt=r["attempt"] or 1, state=r["state"], error=r["error"] or "",
                     started=r["started"] or 0, updated=r["updated"] or 0)
        span = (t.updated - t.started) if t.updated and t.started else 0
        t.speed = t.done / span if span > 1 and t.state == "running" else 0.0
        out.append(t)
    return out


def progress_text(store, tracker: Optional[Tracker] = None) -> str:
    """What is happening now. Uses the live tracker of this process, or the database for another process."""
    live = tracker is not None and tracker.session
    row = store.find_session(tracker.session) if live else (store.list_sessions(1) or [None])[0]
    if row is None:
        return "Nothing has run yet."
    status = effective_status(row)
    if live:
        active, recent = list(tracker.active.values()), list(tracker.recent)
        totals = store.transfer_totals(row["id"])
    else:
        active = _from_rows(store.list_transfers(row["id"], "running", 10)) if status == "running" else []
        recent = _from_rows([r for r in store.list_transfers(row["id"], limit=8) if r["state"] != "running"])
        totals = store.transfer_totals(row["id"])
    elapsed = (row["ended"] or time.time()) - row["started"]
    out = [f"Session {row['id']} · {status} · {human_time(elapsed)}",
           f"Files: {totals['done']} done · {totals['failed']} failed · {len(active)} active",
           f"⬇ {human_size(totals['down'])} downloaded · ⬆ {human_size(totals['up'])} uploaded"]
    if active:
        out += [""] + _transfer_lines(active)
    elif status == "running":
        out += ["", "Working (scanning, copying by reference or waiting)."]
    if recent:
        out += ["", "Recent:"]
        for t in recent[:5]:
            mark = {"done": "✅", "failed": "❌"}.get(t.state, "⏸")
            out.append(f"{mark} {t.name[:40]} ({human_size(t.done)})" + (f" - {t.error[:60]}" if t.error else ""))
    return "\n".join(out)


def sessions_text(store, limit: int = 10) -> str:
    rows = store.list_sessions(limit)
    if not rows:
        return "No sessions yet. Every run creates one."
    lines = ["Recent sessions (newest first):"]
    for r in rows:
        mark = {"finished": "✅", "running": "▶", "failed": "❌"}.get(effective_status(r), "⏸")
        lines.append(f"{mark} {r['id']}  {effective_status(r):<11} {when(r['started'])}  {r['label'][:40]}")
    lines.append("\nResume one with: python run.py --resume <id>")
    return "\n".join(lines)


def session_text(store, ident: str) -> str:
    row = store.find_session(ident)
    if row is None:
        return f"No session '{ident}'."
    status = effective_status(row)
    totals = store.transfer_totals(row["id"])
    flags = ", ".join(x for x, on in (("queue", row["queue"]), ("dry run", row["dry_run"]),
                                      ("retry failed", row["retry_failed"])) if on)
    out = [f"Session {row['id']} · {status}",
           f"Label: {row['label']}",
           f"Mode: {row['mode']}" + (f" ({flags})" if flags else ""),
           f"Started {when(row['started'])} · last activity {when(row['updated'])} · runs: {row['runs']}",
           f"Messages: sent {row['sent']} · failed {row['failed']} · skipped {row['skipped']}",
           f"Files: {totals['done']} done · {totals['failed']} failed · ⬇ {human_size(totals['down'])} · "
           f"⬆ {human_size(totals['up'])}"]
    if row["error"]:
        out.append(f"Error: {row['error'][:200]}")
    failed = store.list_transfers(row["id"], "failed", 5)
    if failed:
        out += ["", "Failed files:"] + [f"❌ {r['name'][:40]} - {(r['error'] or '')[:70]}" for r in failed]
    if status != "running":
        out.append(f"\nResume: python run.py --resume {row['id']}")
    return "\n".join(out)


def apply_runtime_tuning() -> None:
    """Optional production tuning: uvloop event loop and cryptg crypto (Telethon picks cryptg up
    automatically). Called before asyncio.run so the policy applies to the new loop."""
    if os.getenv("SMARTFORWARD_UVLOOP", "1") not in ("0", "false", "no", "off"):
        try:
            import uvloop  # type: ignore
            asyncio.set_event_loop_policy(uvloop.EventLoopPolicy())
            log.info("uvloop event loop policy enabled")
        except Exception as e:
            log.debug("uvloop not available: %s", e)
    try:
        import cryptg  # type: ignore
        log.info("cryptg accelerated crypto available")
    except Exception:
        log.debug("cryptg not available; Telethon will use pure Python crypto")
