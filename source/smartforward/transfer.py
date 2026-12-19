"""Parallel chunk transfers for large files (concurrent requests, not OS threads)."""
import asyncio
import logging
import os
import shutil
import time

from telethon import helpers
from telethon.tl import functions, types

CHUNK = 512 * 1024
BIG = 10 * 1024 * 1024  # smaller files use Telethon's normal path


_warned = set()


def _env(name: str, default: int, low: int, high: int) -> int:
    raw = os.getenv(name)
    try:
        value = int(raw) if raw not in (None, "") else default
    except ValueError:
        if name not in _warned:
            _warned.add(name)
            log.warning("%s=%r is not a number; using %s.", name, raw, default)
        return default
    if not low <= value <= high:
        if name not in _warned:
            _warned.add(name)
            log.warning("%s=%s is outside %s-%s; using %s.", name, value, low, high, max(low, min(high, value)))
        return max(low, min(high, value))
    return value



log = logging.getLogger("smartforward")
_degraded = {"on": False}


def degrade(reason: str = "") -> None:
    """The connection looks unhealthy: use one request at a time for the rest of this run."""
    if not _degraded["on"]:
        _degraded["on"] = True
        log.warning("Connection problems (%s): using 1 transfer worker for the rest of this run.", reason[:80])


def worker_warnings() -> list:
    """Settings in the environment that are not used as written."""
    out = []
    for name, low, high in (("TRANSFER_WORKERS", 1, 8), ("DOWNLOAD_WORKERS", 1, 8), ("UPLOAD_WORKERS", 1, 8),
                            ("QUEUE_SIZE", 0, 5)):
        raw = os.getenv(name)
        if raw in (None, ""):
            continue
        try:
            value = int(raw)
        except ValueError:
            out.append(f"{name}={raw!r} is not a number; the default is used")
            continue
        if not low <= value <= high:
            out.append(f"{name}={value} is outside {low}-{high}; {max(low, min(high, value))} is used "
                       "(many parallel requests cause FloodWait and session errors)")
    return out


def reset_degrade() -> None:
    _degraded["on"] = False


def workers(name: str) -> int:
    """DOWNLOAD_WORKERS / UPLOAD_WORKERS, falling back to TRANSFER_WORKERS (1-8, default 4)."""
    return 1 if _degraded["on"] else _env(name, _env("TRANSFER_WORKERS", 4, 1, 8), 1, 8)


def queue_size() -> int:
    """QUEUE_SIZE: items downloaded ahead of the uploader (0-5, default 2; 0 turns it off)."""
    return _env("QUEUE_SIZE", 2, 0, 5)


async def _gather(coros):
    tasks = [asyncio.ensure_future(c) for c in coros]
    try:
        return await asyncio.gather(*tasks)
    except BaseException:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise


class NoRetry(Exception):
    """A problem that retrying will not fix (for example a full disk)."""


def check_space(folder: str, need: int, margin: int = 200 * 1024 * 1024) -> None:
    os.makedirs(folder, exist_ok=True)
    free = shutil.disk_usage(folder).free
    if free < need + margin:
        raise NoRetry(f"Not enough disk space in {folder}: need about {(need + margin) // 2**20} MB, "
                      f"{free // 2**20} MB free. Free some space and run again.")


def cleanup_partials(media_dir: str, days: int = 7) -> int:
    """Remove partial downloads that have not been touched for a while."""
    folder, removed = os.path.join(media_dir, "partial"), 0
    cutoff = time.time() - days * 86400
    try:
        for name in os.listdir(folder):
            p = os.path.join(folder, name)
            if os.path.getmtime(p) < cutoff:
                os.remove(p)
                removed += 1
    except OSError:
        pass
    return removed


_active = set()  # documents with a partial file in use


def _done_chunks(part: str, state: str) -> int:
    """How many chunks from the start are already on disk."""
    try:
        with open(state) as f:
            done = {int(x) for x in f.read().split()}
        k = 0
        while k in done:
            k += 1
        return k if os.path.getsize(part) >= k * CHUNK else 0
    except (OSError, ValueError):
        return 0


async def download(client, document, path: str, n: int, progress=None, partial_dir: str = None) -> str:
    """Parallel download. With partial_dir, an interrupted download continues next time."""
    size = document.size
    parts = (size + CHUNK - 1) // CHUNK
    key = getattr(document, "id", None)
    resume = bool(partial_dir) and key is not None and key not in _active
    target, state, start = path, None, 0
    if resume:
        os.makedirs(partial_dir, exist_ok=True)
        target = os.path.join(partial_dir, f"{key}-{size}.part")
        state = target + ".done"
        start = min(_done_chunks(target, state), parts)
        _active.add(key)
    n = min(n, parts - start)
    done = min(start * CHUNK, size)

    try:
        if state:  # keep only the chunks we trust
            with open(state, "w") as f:
                f.write("".join(f"{i}\n" for i in range(start)))
        with open(target, "r+b" if start else "wb") as out, open(state or os.devnull, "a") as log:
            async def worker(i):
                nonlocal done
                index = start + i
                async for data in client.iter_download(document, offset=index * CHUNK, stride=n * CHUNK,
                                                       limit=len(range(index, parts, n)),
                                                       request_size=CHUNK, file_size=size):
                    out.seek(index * CHUNK)
                    out.write(data)
                    out.flush()
                    if len(data) == min(CHUNK, size - index * CHUNK):
                        log.write(f"{index}\n")
                        log.flush()
                    index += n
                    done += len(data)
                    if progress:
                        progress(done, size)

            await _gather(worker(i) for i in range(n))

        if done != size:
            raise IOError(f"incomplete download: {done} of {size} bytes")
        if resume:
            os.replace(target, path)
            os.remove(state)
        return path
    finally:
        if resume:
            _active.discard(key)


async def upload(client, path: str, n: int, progress=None):
    """Upload a file larger than BIG and return a handle for send_file."""
    size = os.path.getsize(path)
    parts = (size + CHUNK - 1) // CHUNK
    file_id = helpers.generate_random_long()
    done = 0
    pending = iter(range(parts))

    with open(path, "rb") as src:
        async def worker():
            nonlocal done
            for part in pending:  # shared iterator: each part is taken once
                src.seek(part * CHUNK)
                data = src.read(CHUNK)
                if not await client(functions.upload.SaveBigFilePartRequest(file_id, part, parts, data)):
                    raise IOError(f"upload of part {part} failed")
                done += len(data)
                if progress:
                    progress(done, size)

        await _gather(worker() for _ in range(min(n, parts)))

    return types.InputFileBig(file_id, parts, os.path.basename(path))
