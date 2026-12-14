import os
import time

import pytest

from source.smartforward import transfer
from source.smartforward.cli import show_status
from source.smartforward.sender import Sender
from source.smartforward.store import Store
from tests.fakes import FakeClient, FakeMsg


def test_status_reads_database(tmp_path, capsys):
    db = str(tmp_path / "s.db")
    store = Store(db)
    store.record_sent(1, 1, 2, 9, None, None, None)
    store.set_checkpoint("route-a", 42)
    store.record_failed("route-a", [5], "boom")
    store.close()
    show_status(db_path=db, media_dir=str(tmp_path / "media"))
    out = capsys.readouterr().out
    assert "sent so far: 1" in out and "checkpoint 42" in out and "failed 1" in out


def test_status_without_database(tmp_path, capsys):
    show_status(db_path=str(tmp_path / "none.db"))
    assert "Nothing recorded" in capsys.readouterr().out


def test_not_enough_space_is_not_retried(tmp_path):
    with pytest.raises(transfer.NoRetry):
        transfer.check_space(str(tmp_path), 10 ** 15)


def test_partials_are_never_deleted_automatically(tmp_path):
    part = tmp_path / "partial"
    part.mkdir()
    old, new = part / "1.part", part / "2.part"
    old.write_text("x")
    new.write_text("y")
    t = time.time() - 30 * 86400
    os.utime(old, (t, t))
    Sender(FakeClient([]), str(tmp_path))
    assert old.exists() and new.exists()  # only an explicit clean-up removes them
    assert transfer.cleanup_partials(str(tmp_path)) == 1 and not old.exists() and new.exists()


def test_truncated_download_is_rejected(tmp_path):
    class Doc:
        size = 100

    class Client(FakeClient):
        async def download_media(self, msg, file=None, thumb=None, progress_callback=None):
            path = os.path.join(file, "f.bin")
            open(path, "wb").write(b"short")
            return path

    m = FakeMsg(1, "a", "document")
    m.document = Doc()
    folder = tmp_path / "w"
    folder.mkdir()
    with pytest.raises(IOError, match="incomplete"):
        import asyncio
        asyncio.run(Sender(Client([m]), str(tmp_path))._download(m, str(folder)))
