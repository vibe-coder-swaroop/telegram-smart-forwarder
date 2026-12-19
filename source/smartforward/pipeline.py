"""Bounded streaming transfer pipeline.

A large file is transferred without first writing the whole file to disk:

1. A file-level orchestrator runs at most ``STREAM_FILE_CONCURRENCY`` (default 2) files at once.
2. One download worker pool per file pulls 512 KB chunks from the file's source Data Center with
   ``GetFileRequest`` and pushes ``(part_index, chunk_bytes)`` into a bounded RAM queue
   (default 16 chunks ~= 8 MB per file). Full queues apply back-pressure to downloaders.
3. One upload worker pool per file pulls chunks from the RAM queue and uploads them with
   ``SaveBigFilePartRequest`` to the account's home Data Center.
4. When every part is uploaded, a single ordered commit gate calls ``send_file`` with the
   ``InputFileBig`` handle. Calls are spaced by ``STREAM_SEND_DELAY`` (default 1.75 s); albums of
   up to ``STREAM_MAX_ALBUM`` (default 10) files can be sent together.

Every non-terminal file job lives in SQLite so a crash or Codespace timeout resumes from the next
file that has not been marked DONE. DONE is written only after Telegram confirms the final
``send_file`` for that file.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Optional, Tuple

from telethon import helpers
from telethon.tl import functions, types

from source.smartforward import transfer
from source.smartforward.errors import UserError

log = logging.getLogger("smartforward")

CHUNK_SIZE = 512 * 1024
DEFAULT_BIG = 10 * 1024 * 1024

# Global flood-pause: any worker that hits FloodWaitError clears this event, sleeps as told,
# then sets it again. All transfer pools wait on it before each request.
FLOOD_PAUSE = asyncio.Event()
FLOOD_PAUSE.set()


class StreamUnavailable(Exception):
    """The file cannot be streamed with the chunk API; fall back to the normal spool path."""


class CdnRedirect(Exception):
    """GetFileRequest asked for a CDN path; not supported by the streaming path."""


def _env_int(name: str, default: int, low: int, high: int) -> int:
    raw = os.getenv(name)
    try:
        value = int(raw) if raw not in (None, "") else default
    except (TypeError, ValueError):
        log.warning("%s=%r is not a number; using %s.", name, raw, default)
        return default
    return max(low, min(high, value))


def _env_float(name: str, default: float, low: float, high: float) -> float:
    raw = os.getenv(name)
    try:
        value = float(raw) if raw not in (None, "") else default
    except (TypeError, ValueError):
        log.warning("%s=%r is not a number; using %s.", name, raw, default)
        return default
    return max(low, min(high, value))


@dataclass
class StreamConfig:
    enabled: bool = True
    big_threshold: int = DEFAULT_BIG
    file_concurrency: int = 2
    download_workers: int = 6
    upload_workers: int = 6
    chunk_size: int = CHUNK_SIZE
    ram_queue_maxsize: int = 16
    send_delay: float = 1.75
    max_album: int = 10
    chunk_retries: int = 4

    @classmethod
    def from_env(cls) -> "StreamConfig":
        return cls(
            enabled=os.getenv("SMARTFORWARD_STREAMING", "1") not in ("0", "false", "no", "off"),
            big_threshold=_env_int("STREAM_BIG_THRESHOLD", DEFAULT_BIG, 1024, 4 * 1024 * 1024 * 1024),
            file_concurrency=_env_int("STREAM_FILE_CONCURRENCY", 2, 1, 8),
            download_workers=_env_int("STREAM_DOWNLOAD_WORKERS", 6, 1, 16),
            upload_workers=_env_int("STREAM_UPLOAD_WORKERS", 6, 1, 16),
            chunk_size=_env_int("STREAM_CHUNK_SIZE", CHUNK_SIZE, 64 * 1024, 1024 * 1024),
            ram_queue_maxsize=_env_int("STREAM_RAM_QUEUE", 16, 1, 128),
            send_delay=_env_float("STREAM_SEND_DELAY", 1.75, 0.1, 60.0),
            max_album=_env_int("STREAM_MAX_ALBUM", 10, 1, 100),
            chunk_retries=_env_int("STREAM_CHUNK_RETRIES", 4, 1, 10),
        )


async def _run_with_flood_and_retries(coro_factory: Callable[[], Any], retries: int, what: str) -> Any:
    """Run one chunk RPC. FloodWait pauses every pool; transient network errors retry with backoff."""
    attempt = 0
    while True:
        await FLOOD_PAUSE.wait()
        try:
            return await coro_factory()
        except (transfer.NoRetry, CdnRedirect, asyncio.CancelledError):
            raise
        except Exception as e:
            if isinstance(e, transfer.NoRetry) or isinstance(e, CdnRedirect):
                raise
            text = f"{type(e).__name__} {e}".lower()
            is_flood = isinstance(e, transfer.FloodWaitError) if hasattr(transfer, "FloodWaitError") else False
            try:
                from telethon.errors import FloodWaitError, SlowModeWaitError  # type: ignore
                is_flood = is_flood or isinstance(e, (FloodWaitError, SlowModeWaitError))
            except Exception:
                pass
            if is_flood or "floodwait" in text or "slowmode" in text:
                FLOOD_PAUSE.clear()
                wait = int(getattr(e, "seconds", 30)) + 1
                log.warning("FloodWait during %s: pausing transfer pools for %ss", what, wait)
                await asyncio.sleep(wait)
                FLOOD_PAUSE.set()
                continue
            attempt += 1
            if attempt > retries:
                raise
            delay = min(float(2 ** attempt), 30.0)
            log.warning("Transfer %s failed (%s: %s); retry %d/%d in %ss",
                        what, type(e).__name__, e, attempt, retries, delay)
            await asyncio.sleep(delay)


class DCSenderPool:
    """A small pool of exported MTProto senders pinned to one Data Center.

    Each sender slot allows at most ``in_flight`` concurrent requests, matching the
    "6-8 senders, 2 in flight per sender" tuning.
    """

    def __init__(self, client: Any, dc_id: int, size: int = 6, in_flight: int = 2):
        self.client = client
        self.dc_id = max(1, int(dc_id or 0))
        self.size = max(1, int(size))
        self.in_flight = max(1, int(in_flight))
        self._senders: list = []
        self._slots: list = []
        self._round = 0
        self._pick_lock = asyncio.Lock()
        self._opened = False

    async def open(self) -> None:
        if self._opened:
            return
        if not self.client.is_connected():
            await self.client.connect()
        maker = getattr(self.client, "_create_exported_sender", None) \
            or getattr(self.client, "_borrow_exported_sender", None)
        if maker is None:
            raise UserError("Telethon client has no exported sender API; streaming transfers are unavailable")
        borrowed = maker.__name__ == "_borrow_exported_sender"
        if borrowed:
            log.warning("Streaming pool for DC %s is sharing one borrowed exported sender; "
                        "create dedicated senders with _create_exported_sender for true isolation",
                        self.dc_id)
        for _ in range(self.size):
            sender = await maker(self.dc_id)
            self._senders.append(sender)
            self._slots.append(asyncio.Semaphore(self.in_flight))
        self._opened = True
        log.info("Opened %s exported sender slot(s) for DC %s (in-flight %s)",
                 self.size, self.dc_id, self.in_flight)

    async def acquire(self) -> Tuple[Any, int]:
        await self.open()
        async with self._pick_lock:
            idx = self._round % self.size
            self._round += 1
        await self._slots[idx].acquire()
        return self._senders[idx], idx

    def release(self, idx: int) -> None:
        self._slots[idx].release()

    async def close(self) -> None:
        for sender in self._senders:
            closer = getattr(sender, "disconnect", None) or getattr(sender, "close", None)
            if closer:
                try:
                    await closer()
                except Exception:
                    pass
        self._senders = []
        self._slots = []
        self._opened = False


def _file_location_and_dc(msg: Any) -> Tuple[Any, int]:
    """Return (InputFileLocation, dc_id) for a document or photo, or raise StreamUnavailable."""
    doc = getattr(msg, "document", None)
    if doc is not None and getattr(doc, "id", None) is not None:
        return (
            types.InputDocumentFileLocation(
                id=doc.id,
                access_hash=getattr(doc, "access_hash", 0) or 0,
                file_reference=getattr(doc, "file_reference", b"") or b"",
                thumb_size=0,
            ),
            int(getattr(doc, "dc_id", 0) or 0),
        )
    photo = getattr(msg, "photo", None)
    if photo is not None and getattr(photo, "id", None) is not None:
        return (
            types.InputPhotoFileLocation(
                id=photo.id,
                access_hash=getattr(photo, "access_hash", 0) or 0,
                file_reference=getattr(photo, "file_reference", b"") or b"",
                thumb_size=0,
            ),
            int(getattr(photo, "dc_id", 0) or 0),
        )
    raise StreamUnavailable("message has no document/photo file location")


def _home_dc_id(client: Any) -> int:
    dc = getattr(getattr(client, "session", None), "dc_id", None)
    try:
        value = int(dc) if dc else 0
    except (TypeError, ValueError):
        value = 0
    if not value:
        log.warning("Session home DC is unknown; upload pool will use DC 2. Set the session DC or "
                    "make one request first so Telethon learns the home DC.")
        value = 2
    return value


class _DownloadWorker:
    """Pulls part indices and pushes downloaded chunks into the bounded RAM queue."""

    def __init__(self, pool: DCSenderPool, location: Any, size: int, chunk_size: int,
                 part_queue: asyncio.Queue, ram_queue: asyncio.Queue, retries: int, what: str):
        self.pool = pool
        self.location = location
        self.size = size
        self.chunk_size = chunk_size
        self.part_queue = part_queue
        self.ram_queue = ram_queue
        self.retries = retries
        self.what = what

    async def run(self) -> None:
        while True:
            try:
                part_index = self.part_queue.get_nowait()
            except asyncio.QueueEmpty:
                return
            offset = part_index * self.chunk_size
            limit = min(self.chunk_size, self.size - offset)
            if limit <= 0:
                continue
            sender, idx = await self.pool.acquire()
            try:
                async def fetch() -> bytes:
                    await sender.send(functions.upload.GetFileRequest(
                        self.location, offset=offset, limit=limit))
                    while True:
                        reply = await sender.recv()
                        if isinstance(reply, types.upload.File):
                            return reply.bytes
                        if isinstance(reply, types.upload.FileCdnRedirect):
                            raise CdnRedirect("GetFileRequest redirected to CDN")
                        # Ignore intermediate TL objects and keep waiting for the file chunk.
                data = await _run_with_flood_and_retries(fetch, self.retries, self.what)
                await self.ram_queue.put((part_index, data))
            finally:
                self.pool.release(idx)


class _UploadWorker:
    """Pulls chunks from the RAM queue and saves them as big-file parts on the home DC."""

    def __init__(self, pool: DCSenderPool, file_id: int, parts: int, ram_queue: asyncio.Queue,
                 retries: int, what: str):
        self.pool = pool
        self.file_id = file_id
        self.parts = parts
        self.ram_queue = ram_queue
        self.retries = retries
        self.what = what

    async def run(self) -> None:
        while True:
            item = await self.ram_queue.get()
            if item is None:
                return
            part_index, data = item
            sender, idx = await self.pool.acquire()
            try:
                async def save() -> Any:
                    await sender.send(functions.upload.SaveBigFilePartRequest(
                        self.file_id, part_index, self.parts, data))
                    return await sender.recv()
                result = await _run_with_flood_and_retries(save, self.retries, self.what)
                if not result:
                    raise transfer.NoRetry(f"SaveBigFilePartRequest part {part_index} was not accepted")
            finally:
                self.pool.release(idx)


class StreamingTransfer:
    """Stream one or more large files through download -> RAM queue -> upload -> commit gate."""

    def __init__(self, client: Any, store: Optional[Any] = None,
                 config: Optional[StreamConfig] = None, tracker: Optional[Any] = None):
        self.client = client
        self.store = store
        self.config = config or StreamConfig.from_env()
        self.tracker = tracker
        self.file_semaphore = asyncio.Semaphore(self.config.file_concurrency)
        self.commit_gate = CommitGate(client, delay=self.config.send_delay,
                                      max_album=self.config.max_album)
        self._proxy_checked = False

    def _check_no_proxy(self) -> None:
        if self._proxy_checked:
            return
        self._proxy_checked = True
        session = getattr(self.client, "session", None)
        proxy = getattr(session, "proxy", None) or getattr(self.client, "proxy", None)
        if proxy:
            raise UserError("Streaming transfers require a direct Telegram connection; "
                            "remove the proxy or set SMARTFORWARD_STREAMING=0")

    async def start(self) -> None:
        self._check_no_proxy()
        await self.commit_gate.start()

    async def close(self) -> None:
        await self.commit_gate.close()

    # ------------------------------------------------------------------ durable jobs
    def _job_status(self, route_key: str, src_msg: int) -> Optional[str]:
        if self.store is None:
            return None
        return self.store.file_job_status(route_key, src_msg)

    async def prepare_unit(self, route_key: str, src_chat: int, msgs: list) -> Optional[list]:
        """Prepare upload handles for every media message in a unit.

        Returns None if any item cannot be streamed, so the caller can fall back to the spool path.
        """
        if not self.config.enabled:
            return None
        handles = []
        for m in msgs:
            handle = await self.prepare_handle(route_key, src_chat, m)
            if handle is None:
                return None
            handles.append(handle)
        return handles

    async def prepare_handle(self, route_key: str, src_chat: int, msg: Any) -> Optional[Any]:
        """Stream one file to an ``InputFileBig`` handle. DONE is not set until the commit gate sends it."""
        if not self.config.enabled:
            return None
        doc = getattr(msg, "document", None)
        photo = getattr(msg, "photo", None)
        size = 0
        if doc is not None:
            size = int(getattr(doc, "size", 0) or 0)
        elif photo is not None:
            size = int(getattr(photo, "size", 0) or 0)
        if size <= 0 or size <= self.config.big_threshold:
            return None
        job_id = None
        if self.store is not None:
            job_id = self.store.add_file_job(
                session="", route_key=route_key, src_chat=src_chat, src_msg=msg.id,
                file_size=size, max_retries=self.config.chunk_retries,
            )
            self.store.update_file_job(job_id, status="downloading", updated=time.time())
        try:
            location, dc_id = _file_location_and_dc(msg)
            handle = await self._stream_file(msg, location, dc_id, size)
        except (StreamUnavailable, CdnRedirect, transfer.NoRetry):
            if job_id is not None:
                self.store.update_file_job(job_id, status="failed",
                                           error="not streamable; use spool path",
                                           updated=time.time())
            return None
        except asyncio.CancelledError:
            raise
        except Exception as e:
            if job_id is not None:
                self.store.update_file_job(job_id, status="failed", error=str(e)[:300],
                                           retries=1, updated=time.time())
            raise
        if job_id is not None:
            self.store.update_file_job(job_id, status="uploaded",
                                       file_id=getattr(handle, "id", None),
                                       parts_uploaded=getattr(handle, "parts", 0),
                                       updated=time.time())
        return handle

    async def mark_unit_done(self, route_key: str, src_msgs: list) -> None:
        if self.store is None:
            return
        self.store.mark_file_jobs_done(route_key, src_msgs)

    async def mark_unit_failed(self, route_key: str, src_msgs: list, error: str) -> None:
        if self.store is None:
            return
        self.store.mark_file_jobs_failed(route_key, src_msgs, error)

    # ------------------------------------------------------------------ streaming one file
    async def _stream_file(self, msg: Any, location: Any, dc_id: int, size: int) -> Any:
        parts = max(1, -(-size // self.config.chunk_size))
        file_id = helpers.generate_random_long()
        home_dc = _home_dc_id(self.client)
        name = getattr(getattr(msg, "file", None), "name", None) or f"{getattr(msg, 'id', 'file')}"
        name = os.path.basename(str(name))

        download_pool = DCSenderPool(self.client, dc_id, self.config.download_workers, 2)
        upload_pool = DCSenderPool(self.client, home_dc, self.config.upload_workers, 2)
        part_queue: asyncio.Queue = asyncio.Queue()
        ram_queue: asyncio.Queue = asyncio.Queue(maxsize=self.config.ram_queue_maxsize)
        for part_index in range(parts):
            await part_queue.put(part_index)

        what = f"msg {getattr(msg, 'id', '?')} {size // 2**20} MB"
        downloaders = [
            _DownloadWorker(download_pool, location, size, self.config.chunk_size,
                            part_queue, ram_queue, self.config.chunk_retries, what)
            for _ in range(self.config.download_workers)
        ]
        uploaders = [
            _UploadWorker(upload_pool, file_id, parts, ram_queue, self.config.chunk_retries, what)
            for _ in range(self.config.upload_workers)
        ]

        async def download_all():
            await asyncio.gather(*[d.run() for d in downloaders], return_exceptions=True)
            # All chunks are now enqueued; tell uploaders to drain and stop.
            for _ in range(self.config.upload_workers):
                await ram_queue.put(None)

        async def upload_all():
            await asyncio.gather(*[u.run() for u in uploaders], return_exceptions=True)

        tasks = [asyncio.create_task(download_all()), asyncio.create_task(upload_all())]
        try:
            await _run_until_first_failure(tasks)
        except BaseException:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise
        finally:
            await download_pool.close()
            await upload_pool.close()

        return types.InputFileBig(file_id, parts, name)


async def _run_until_first_failure(tasks: list) -> None:
    """Run tasks until all finish or one fails; cancel the rest on failure."""
    pending = {t if isinstance(t, asyncio.Task) else asyncio.ensure_future(t) for t in tasks}
    all_tasks = list(pending)
    while pending:
        done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            if task.cancelled():
                continue
            exc = task.exception()
            if exc is not None:
                for p in pending:
                    p.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
                raise exc
    for task in all_tasks:
        if not task.cancelled():
            exc = task.exception()
            if exc is not None:
                raise exc


class CommitGate:
    """Serializes send_file() calls so large transfers do not hammer Telegram with parallel sends."""

    def __init__(self, client: Any, delay: float = 1.75, max_album: int = 10):
        self.client = client
        self.delay = float(delay)
        self.max_album = max(1, int(max_album))
        self.queue: asyncio.Queue = asyncio.Queue()
        self._consumer: Optional[asyncio.Task] = None
        self._last_send: float = 0.0

    async def start(self) -> None:
        if self._consumer is None:
            self._consumer = asyncio.create_task(self._run())

    async def close(self) -> None:
        if self._consumer is not None:
            await self.queue.put(None)
            await self._consumer
            self._consumer = None

    async def _wait_slot(self) -> None:
        now = time.monotonic()
        wait = self.delay - (now - self._last_send)
        if wait > 0:
            await asyncio.sleep(wait)
        self._last_send = time.monotonic()

    async def _send_once(self, dest: Any, handles: list, captions: list, reply_to: Any,
                         kwargs: dict, album: bool) -> Any:
        if album and len(handles) > 1:
            return await self.client.send_file(
                dest, handles,
                caption=captions if len(captions) > 1 else (captions[0] if captions else ""),
                reply_to=reply_to, **kwargs)
        return await self.client.send_file(
            dest, handles[0],
            caption=captions[0] if captions else "",
            reply_to=reply_to, **kwargs)

    async def _run(self) -> None:
        while True:
            item = await self.queue.get()
            if item is None:
                return
            fut, dest, handles, captions, reply_to, kwargs, album = item
            try:
                while True:
                    try:
                        await self._wait_slot()
                        result = await self._send_once(dest, handles, captions, reply_to, kwargs, album)
                        if not fut.done():
                            fut.set_result(result)
                        break
                    except asyncio.CancelledError:
                        raise
                    except Exception as e:
                        text = f"{type(e).__name__} {e}".lower()
                        try:
                            from telethon.errors import FloodWaitError, SlowModeWaitError  # type: ignore
                            is_flood = isinstance(e, (FloodWaitError, SlowModeWaitError))
                        except Exception:
                            is_flood = False
                        if not (is_flood or "floodwait" in text or "slowmode" in text):
                            if not fut.done():
                                fut.set_exception(e)
                            break
                        FLOOD_PAUSE.clear()
                        wait = int(getattr(e, "seconds", 30)) + 1
                        log.warning("Commit gate FloodWait: pausing sends for %ss", wait)
                        await asyncio.sleep(wait)
                        FLOOD_PAUSE.set()
                        # Retry the same send.
            except asyncio.CancelledError:
                if not fut.done():
                    fut.cancel()
                raise
            except Exception as e:  # defensive: never kill the consumer
                log.exception("Commit gate consumer error")
                if not fut.done():
                    fut.set_exception(e)

    async def submit(self, dest: Any, handles: list, captions: list = None,
                     reply_to: Any = None, kwargs: Optional[dict] = None,
                     album: bool = False) -> Any:
        """Queue one send_file() call and wait for its result."""
        loop = asyncio.get_running_loop()
        fut: asyncio.Future = loop.create_future()
        await self.queue.put((fut, dest, list(handles), list(captions or []),
                              reply_to, kwargs or {}, bool(album)))
        await self.start()
        return await fut
