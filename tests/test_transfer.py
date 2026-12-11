import asyncio
import os

from source.smartforward import transfer


class Doc:
    def __init__(self, size):
        self.size = size


class Client:
    def __init__(self, blob):
        self.blob, self.parts = blob, {}

    async def iter_download(self, doc, offset, stride, limit, request_size, file_size):
        for i in range(limit):
            await asyncio.sleep(0)
            start = offset + i * stride
            yield self.blob[start:start + request_size]

    async def __call__(self, request):
        await asyncio.sleep(0)
        self.parts[request.file_part] = request.bytes
        return True


def test_parallel_roundtrip(tmp_path):
    blob = os.urandom(transfer.CHUNK * 7 + 123)
    client, path = Client(blob), str(tmp_path / "f.bin")
    asyncio.run(transfer.download(client, Doc(len(blob)), path, 4))
    assert open(path, "rb").read() == blob
    handle = asyncio.run(transfer.upload(client, path, 4))
    assert handle.parts == 8
    assert b"".join(client.parts[i] for i in range(8)) == blob
