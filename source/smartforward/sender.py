"""Sending: copy messages as brand-new messages (no 'Forwarded from' tag)."""
import asyncio
import logging
import os
from typing import List, Optional

try:  # telethon is a hard requirement of the project, but keep import errors readable
    from telethon.errors import FloodWaitError, SlowModeWaitError
except Exception:  # pragma: no cover
    class FloodWaitError(Exception):
        seconds = 30

    class SlowModeWaitError(Exception):
        seconds = 30

from source.smartforward import spool, transfer, pipeline
from source.smartforward.progress import Tracker

log = logging.getLogger("smartforward")


class Unavailable(transfer.NoRetry):
    """The message or its media is gone for good; retrying cannot help."""


def _stale_reference(e: Exception) -> bool:
    return "filereference" in type(e).__name__.lower() or "file_reference" in str(e).lower()


def _connection_broken(e: Exception) -> bool:
    text = f"{type(e).__name__} {e}".lower()
    return any(w in text for w in ("wrong session id", "security error", "connectionerror"))


async def with_retry(factory, retries: int, what: str, refresh=None):
    """Run an async call. FloodWait => sleep as told. An expired Telegram file reference => fetch the message
    again with `refresh` and retry. Other errors => exponential backoff."""
    attempt, floods, refreshes = 0, 0, 0
    while True:
        try:
            return await factory()
        except (FloodWaitError, SlowModeWaitError) as e:
            floods += 1
            if floods > 20:
                raise
            wait = int(getattr(e, "seconds", 30)) + 1
            log.warning("FloodWait during %s: sleeping %ss", what, wait)
            await asyncio.sleep(wait)
        except (asyncio.CancelledError, transfer.NoRetry):
            raise
        except Exception as e:
            if refresh is not None and _stale_reference(e) and refreshes < 3:
                refreshes += 1
                log.warning("%s: the Telegram file reference expired; fetching the message again (%d/3)",
                            what, refreshes)
                await refresh()
                continue
            if _connection_broken(e):
                transfer.degrade(str(e))
            attempt += 1
            if attempt > retries:
                raise
            delay = min(2 ** attempt, 30)
            log.warning("%s failed (%s: %s); retry %d/%d in %ss", what, type(e).__name__, e, attempt, retries, delay)
            await asyncio.sleep(delay)


def _as_list(x):
    return list(x) if isinstance(x, (list, tuple)) else [x]


def _looks_restricted(e: Exception) -> bool:
    s = f"{type(e).__name__} {e}".lower()
    return any(w in s for w in ("forwards_restricted", "forwardsrestricted", "noforwards"))


class Sender:
    def __init__(self, client, media_dir: str = "media", tracker: Optional[Tracker] = None,
                 store=None, streaming: Optional[bool] = None):
        self.client = client
        self.media_dir = media_dir
        self.tracker = tracker or Tracker()  # records every download and upload
        self._fresh = set()  # spool folders downloaded by this process; older ones are checksummed before use
        self.store = store
        self.dry_run = False
        self.stream_config = pipeline.StreamConfig.from_env()
        self.streaming = self.stream_config.enabled if streaming is None else bool(streaming)
        self.pipeline = (
            pipeline.StreamingTransfer(client, store=store, config=self.stream_config, tracker=self.tracker)
            if self.streaming else None
        )

    def _spool_dir(self, m) -> str:
        return spool.folder_for(self.media_dir, getattr(m, "chat_id", None) or "chat", m.id)

    async def _refresh(self, m) -> None:
        """Fetch the message again so its media has a fresh file reference (the same object is updated)."""
        source = getattr(m, "input_chat", None) or getattr(m, "chat_id", None)
        res = await self.client.get_messages(source, ids=m.id)
        fresh = res[0] if isinstance(res, (list, tuple)) and res else (None if isinstance(res, (list, tuple)) else res)
        if fresh is None or not getattr(fresh, "media", None):
            raise Unavailable(f"Message {m.id} was deleted or no longer has media in the source chat")
        m.__dict__.update(fresh.__dict__)

    async def _spooled(self, m, retries: int) -> str:
        """The downloaded file of a message: reuse a saved one, or download it into the spool."""
        folder = self._spool_dir(m)
        saved = await asyncio.to_thread(spool.find_complete, folder, folder not in self._fresh)
        if saved:
            log.info("Using the saved download of message %s", m.id)
            return saved
        spool.remove(folder)  # leftovers of an unfinished attempt
        os.makedirs(folder, exist_ok=True)
        path = await with_retry(lambda: self._download(m, folder), retries, f"download msg {m.id}",
                                refresh=lambda: self._refresh(m))
        if not path:
            raise RuntimeError(f"download of message {m.id} returned nothing")
        await asyncio.to_thread(spool.mark_complete, folder, path)
        self._fresh.add(folder)
        return path

    async def prefetch(self, msgs: list, retries: int) -> None:
        """Download media into the spool before its turn to upload."""
        for m in msgs:
            try:
                await self._spooled(m, retries)
            except Exception as e:  # the upload stage tries again and records any failure
                log.warning("Download ahead failed for message %s (%s: %s)", m.id, type(e).__name__, e)
                return

    def _forget(self, msgs: list) -> None:
        """Telegram confirmed the upload: only now may the local copies go."""
        for m in msgs:
            folder = self._spool_dir(m)
            spool.remove(folder)
            self._fresh.discard(folder)

    async def send_text(self, dest, text: str, reply_to: Optional[int], retries: int) -> List:
        res = await with_retry(lambda: self.client.send_message(dest, text, reply_to=reply_to), retries, "send text")
        return _as_list(res)

    async def send_media(self, msgs: list, dest, captions: List[str], reply_to: Optional[int],
                         mode: str, retries: int, src_key, restricted: bool) -> List:
        """Send one media message or an album, returning the sent messages in order."""
        if restricted:
            raise RuntimeError("Source content is protected; not copying.")
        use_fast = mode == "auto"
        if use_fast:
            try:
                media = [m.media for m in msgs]
                caption = captions if len(msgs) > 1 else captions[0]
                res = await with_retry(
                    lambda: self.client.send_file(dest, media if len(msgs) > 1 else media[0],
                                                  caption=caption, reply_to=reply_to),
                    1, "copy by reference")
                return _as_list(res)
            except (FloodWaitError, SlowModeWaitError):
                raise
            except Exception as e:
                if _looks_restricted(e):
                    raise  # protected content: never work around it
                log.info("Copy by reference failed (%s: %s); falling back to download+upload.", type(e).__name__, e)
        return await self._reupload(msgs, dest, captions, reply_to, retries,
                                    route_key=src_key, src_chat=getattr(msgs[0], "chat_id", 0) or 0)

    async def _download(self, m, folder: str):
        n = transfer.workers("DOWNLOAD_WORKERS")
        doc = getattr(m, "document", None)
        size = getattr(doc, "size", 0) or 0
        if size:
            transfer.check_space(self.media_dir, size)
        info = getattr(m, "file", None)
        name = os.path.basename(getattr(info, "name", None) or "") or f"{m.id}{getattr(info, 'ext', None) or ''}"
        with self.tracker.transfer("down", name, size, m.id) as progress:
            if size > transfer.BIG:
                return await transfer.download(self.client, doc, os.path.join(folder, name), n, progress,
                                               partial_dir=os.path.join(self.media_dir, "partial"))
            path = await self.client.download_media(m, file=folder + os.sep, progress_callback=progress)
            if path and size and os.path.getsize(path) != size:  # never upload a truncated file
                raise IOError(f"download of message {m.id} is incomplete: {os.path.getsize(path)} of {size} bytes")
            return path

    async def _reupload(self, msgs: list, dest, captions: List[str], reply_to, retries: int,
                        route_key: str = "", src_chat: int = 0) -> List:
        src_chat = src_chat or getattr(msgs[0], "chat_id", 0) or 0
        ids = [m.id for m in msgs]

        # Streaming pipeline: download chunks from the source DC, upload parts to the home DC,
        # then commit through a single send gate. DONE is recorded only after send_file succeeds.
        if self.streaming and not self.dry_run and self.pipeline:
            try:
                handles = await self.pipeline.prepare_unit(route_key, src_chat, msgs)
            except Exception as e:  # one bad file should not kill the whole unit; fall back
                log.warning("Streaming prepare failed for messages %s (%s: %s); falling back to spool path",
                            ids, type(e).__name__, e)
                handles = None
            if handles is not None:
                first = msgs[0]
                doc = getattr(first, "document", None)
                kwargs = {}
                if doc is not None:
                    kwargs["attributes"] = list(getattr(doc, "attributes", []) or [])
                if getattr(first, "voice", None):
                    kwargs["voice_note"] = True
                elif getattr(first, "video_note", None):
                    kwargs["video_note"] = True
                elif doc is not None and (getattr(first, "video", None)
                                          or getattr(first, "gif", None)
                                          or getattr(first, "audio", None)):
                    if getattr(first, "video", None):
                        kwargs["supports_streaming"] = True
                try:
                    sent = await self.pipeline.commit_gate.submit(
                        dest, handles, captions, reply_to, kwargs, album=len(handles) > 1)
                    await self.pipeline.mark_unit_done(route_key, ids)
                    if not sent or not all(getattr(s, "id", None) for s in sent):
                        raise RuntimeError("Telegram did not confirm the streaming upload")
                    log.info("Streamed messages %s -> %s", ids, dest)
                    return _as_list(sent)
                except Exception as e:
                    await self.pipeline.mark_unit_failed(route_key, ids, str(e))
                    log.warning("Streaming send failed for messages %s (%s: %s); falling back to spool path",
                                ids, type(e).__name__, e)

        return await self._reupload_from_spool(msgs, dest, captions, reply_to, retries)

    async def _reupload_from_spool(self, msgs: list, dest, captions: List[str], reply_to, retries: int) -> List:
        limit = asyncio.Semaphore(3)  # album items downloaded at once

        async def fetch(m):
            async with limit:
                return await self._spooled(m, retries)

        paths = await transfer._gather(fetch(m) for m in msgs)
        sent = await self._upload(msgs, paths, dest, captions, reply_to, retries)
        if not sent or not all(getattr(s, "id", None) for s in sent):
            raise RuntimeError("Telegram did not confirm the upload; the saved download is kept")
        self._forget(msgs)
        return sent

    async def _upload(self, msgs: list, paths: list, dest, captions: List[str], reply_to, retries: int) -> List:
        if len(msgs) > 1:
            async def upload_album():
                size = sum(os.path.getsize(p) for p in paths if os.path.isfile(p))
                with self.tracker.transfer("up", f"album of {len(paths)} files", size, msgs[0].id) as progress:
                    return await self.client.send_file(dest, paths, caption=captions, reply_to=reply_to,
                                                       supports_streaming=True, progress_callback=progress)

            return _as_list(await with_retry(upload_album, retries, "upload album"))

        m, path, caption = msgs[0], paths[0], captions[0]
        kwargs = {"caption": caption, "reply_to": reply_to}
        doc = getattr(m, "document", None)
        if getattr(m, "voice", None):
            kwargs["voice_note"] = True
        elif getattr(m, "video_note", None):
            kwargs["video_note"] = True
        elif doc is not None and (getattr(m, "video", None) or getattr(m, "gif", None) or getattr(m, "audio", None)):
            kwargs["attributes"] = list(getattr(doc, "attributes", []) or [])
            if getattr(m, "video", None):
                kwargs["supports_streaming"] = True
                try:
                    thumb = await self.client.download_media(m, file=os.path.join(self._spool_dir(m), "thumb"),
                                                             thumb=-1)
                    if thumb:
                        kwargs["thumb"] = thumb
                except Exception:
                    pass
        elif doc is not None and not getattr(m, "sticker", None):
            kwargs["force_document"] = True
        n = transfer.workers("UPLOAD_WORKERS")
        size = os.path.getsize(path) if os.path.isfile(path) else 0

        async def upload_and_send():
            with self.tracker.transfer("up", os.path.basename(path), size, m.id) as progress:
                if n > 1 and size > transfer.BIG:
                    if doc is not None:  # a pre-uploaded handle needs the original metadata
                        kwargs["attributes"] = list(getattr(doc, "attributes", []) or [])
                    handle = await transfer.upload(self.client, path, n, progress)
                    return await self.client.send_file(dest, handle, **kwargs)
                return await self.client.send_file(dest, path, progress_callback=progress, **kwargs)

        return _as_list(await with_retry(upload_and_send, retries, "upload"))

    async def close(self) -> None:
        """Stop the streaming commit gate and any open exported sender pools."""
        if self.pipeline is not None:
            await self.pipeline.close()
