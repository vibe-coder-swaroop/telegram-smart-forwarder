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


class Dropping(Client):
    fail_after = 5
    served = 0

    async def iter_download(self, doc, **kw):
        async for data in super().iter_download(doc, **kw):
            if self.served == self.fail_after:
                raise ConnectionError("dropped")
            self.served += 1
            yield data


def test_interrupted_download_resumes(tmp_path):
    blob = os.urandom(transfer.CHUNK * 12 + 50)
    doc = Doc(len(blob))
    doc.id = 7
    client, path = Dropping(blob), str(tmp_path / "f.bin")
    run = lambda n: asyncio.run(transfer.download(client, doc, path, n, partial_dir=str(tmp_path / "p")))
    try:
        run(4)
        raise AssertionError("should have failed")
    except ConnectionError:
        pass
    client.fail_after, client.served = 99, 0
    run(3)  # a different worker count still resumes
    assert open(path, "rb").read() == blob
    assert client.served < 13  # did not start over
    assert not list((tmp_path / "p").iterdir())
