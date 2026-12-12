"""Sending: copy messages as brand-new messages (no 'Forwarded from' tag)."""
import asyncio
import logging
import os
import shutil
import uuid
from typing import List, Optional

try:  # telethon is a hard requirement of the project, but keep import errors readable
    from telethon.errors import FloodWaitError, SlowModeWaitError
except Exception:  # pragma: no cover
    class FloodWaitError(Exception):
        seconds = 30

    class SlowModeWaitError(Exception):
        seconds = 30

from source.smartforward import transfer

log = logging.getLogger("smartforward")


async def with_retry(factory, retries: int, what: str):
    """Run an async call. FloodWait => sleep as told. Other errors => exponential backoff."""
    attempt, floods = 0, 0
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
            attempt += 1
            if attempt > retries:
                raise
            delay = min(2 ** attempt, 30)
            log.warning("%s failed (%s: %s); retry %d/%d in %ss", what, type(e).__name__, e, attempt, retries, delay)
            await asyncio.sleep(delay)


def _as_list(x):
    return list(x) if isinstance(x, (list, tuple)) else [x]


def _progress(label: str):
    """Log transfer progress about every 10%."""
    last = [-1]

    def callback(done, total):
        if total:
            step = int(done * 10 / total)
            if step != last[0]:
                last[0] = step
                log.info("%s: %d%%", label, step * 10)

    return callback


def _looks_restricted(e: Exception) -> bool:
    s = f"{type(e).__name__} {e}".lower()
    return any(w in s for w in ("forwards_restricted", "forwardsrestricted", "noforwards"))


class Sender:
    def __init__(self, client, media_dir: str = "media"):
        self.client = client
        self.media_dir = media_dir
        self._staged = {}  # id(message) -> file downloaded ahead of time
        transfer.cleanup_partials(media_dir)

    async def prefetch(self, msgs: list, retries: int) -> str:
        """Download media before its turn to upload. Returns the temp folder."""
        work = os.path.join(self.media_dir, uuid.uuid4().hex)
        try:
            for i, m in enumerate(msgs):
                folder = os.path.join(work, str(i))
                os.makedirs(folder, exist_ok=True)
                p = await with_retry(lambda: self._download(m, folder), retries, f"download msg {m.id}")
                if p:
                    self._staged[id(m)] = p
        except Exception as e:  # the upload stage tries again and records any failure
            log.warning("Download ahead failed (%s: %s)", type(e).__name__, e)
        except BaseException:
            self.discard(msgs, work)
            raise
        return work

    def discard(self, msgs: list, work: str) -> None:
        for m in msgs:
            self._staged.pop(id(m), None)
        shutil.rmtree(work, ignore_errors=True)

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
        return await self._reupload(msgs, dest, captions, reply_to, retries)

    async def _download(self, m, folder: str):
        n = transfer.workers("DOWNLOAD_WORKERS")
        doc = getattr(m, "document", None)
        size = getattr(doc, "size", 0) or 0
        if size:
            transfer.check_space(self.media_dir, size)
        if size > transfer.BIG:
            info = getattr(m, "file", None)
            name = os.path.basename(getattr(info, "name", None) or "") or f"{m.id}{getattr(info, 'ext', None) or ''}"
            return await transfer.download(self.client, doc, os.path.join(folder, name), n,
                                           _progress(f"download {m.id}"),
                                           partial_dir=os.path.join(self.media_dir, "partial"))
        path = await self.client.download_media(
            m, file=folder + os.sep, progress_callback=_progress(f"download {m.id}"))
        if path and size and os.path.getsize(path) != size:  # never upload a truncated file
            raise IOError(f"download of message {m.id} is incomplete: {os.path.getsize(path)} of {size} bytes")
        return path

    async def _reupload(self, msgs: list, dest, captions: List[str], reply_to, retries: int) -> List:
        work = os.path.join(self.media_dir, uuid.uuid4().hex)
        os.makedirs(work, exist_ok=True)
        try:
            limit = asyncio.Semaphore(3)  # album items downloaded at once

            async def fetch(i, m):
                if id(m) in self._staged:
                    return self._staged[id(m)]
                async with limit:
                    folder = os.path.join(work, str(i))  # separate folders: names may repeat
                    os.makedirs(folder, exist_ok=True)
                    p = await with_retry(lambda: self._download(m, folder), retries, f"download msg {m.id}")
                    if not p:
                        raise RuntimeError(f"download of message {m.id} returned nothing")
                    return p

            paths = await transfer._gather(fetch(i, m) for i, m in enumerate(msgs))

            if len(msgs) > 1:
                res = await with_retry(lambda: self.client.send_file(
                    dest, paths, caption=captions, reply_to=reply_to, supports_streaming=True,
                    progress_callback=_progress("upload album")),
                                       retries, "upload album")
                return _as_list(res)

            m, path, caption = msgs[0], paths[0], captions[0]
            kwargs = {"caption": caption, "reply_to": reply_to,
                      "progress_callback": _progress(f"upload {m.id}")}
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
                        thumb = await self.client.download_media(m, file=os.path.join(work, "thumb"), thumb=-1)
                        if thumb:
                            kwargs["thumb"] = thumb
                    except Exception:
                        pass
            elif doc is not None and not getattr(m, "sticker", None):
                kwargs["force_document"] = True
            n = transfer.workers("UPLOAD_WORKERS")
            if n > 1 and os.path.isfile(path) and os.path.getsize(path) > transfer.BIG:
                if doc is not None:  # a pre-uploaded handle needs the original metadata
                    kwargs["attributes"] = list(getattr(doc, "attributes", []) or [])
                handle = await with_retry(lambda: transfer.upload(
                    self.client, path, n, _progress(f"upload {m.id}")), retries, "upload parts")
            else:
                handle = path
            res = await with_retry(lambda: self.client.send_file(dest, handle, **kwargs), retries, "send")
            return _as_list(res)
        finally:
            shutil.rmtree(work, ignore_errors=True)
