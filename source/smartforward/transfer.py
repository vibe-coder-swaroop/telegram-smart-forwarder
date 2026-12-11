"""Parallel chunk transfers for large files (concurrent requests, not OS threads)."""
import asyncio
import os

from telethon import helpers
from telethon.tl import functions, types

CHUNK = 512 * 1024
BIG = 10 * 1024 * 1024  # smaller files use Telethon's normal path


def workers() -> int:
    """TRANSFER_WORKERS env var, 1-8 (default 4). 1 turns parallel transfers off."""
    try:
        return max(1, min(8, int(os.getenv("TRANSFER_WORKERS", "4"))))
    except ValueError:
        return 4


async def _gather(coros):
    tasks = [asyncio.ensure_future(c) for c in coros]
    try:
        return await asyncio.gather(*tasks)
    except BaseException:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise


async def download(client, document, path: str, n: int, progress=None) -> str:
    size = document.size
    parts = (size + CHUNK - 1) // CHUNK
    n = min(n, parts)
    done = 0

    with open(path, "wb") as out:
        async def worker(i):
            nonlocal done
            pos = i * CHUNK
            async for data in client.iter_download(document, offset=pos, stride=n * CHUNK,
                                                   limit=len(range(i, parts, n)),
                                                   request_size=CHUNK, file_size=size):
                out.seek(pos)
                out.write(data)
                pos += n * CHUNK
                done += len(data)
                if progress:
                    progress(done, size)

        await _gather(worker(i) for i in range(n))

    if done != size:
        raise IOError(f"incomplete download: {done} of {size} bytes")
    return path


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
