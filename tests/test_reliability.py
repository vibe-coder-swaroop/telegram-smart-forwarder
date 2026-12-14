import asyncio
import os
import stat
import sys
import time

import pytest

from source.smartforward import cli, lock, spool, transfer
from source.smartforward import config as cfgmod
from source.smartforward.bot import Controller
from source.smartforward.sender import Sender, Unavailable, with_retry
from tests.fakes import FakeClient, FakeMsg
from tests.test_engine import RULES, make, run


class FileReferenceExpiredError(Exception):
    """Same name as Telethon's error, which the sender recognises by name."""


def send(sender, m, retries=0):
    return asyncio.run(sender.send_media([m], 2, [""], None, "reupload", retries, 1, False))


class Counting(FakeClient):
    """Counts downloads and can make the first uploads fail."""
    downloads = 0
    fail_uploads = 0

    async def download_media(self, msg, file=None, thumb=None, progress_callback=None):
        if thumb is not None:
            return None
        Counting.downloads += 1
        return await super().download_media(msg, file, thumb, progress_callback)

    async def send_file(self, dest, file, **kw):
        if isinstance(file, str) and Counting.fail_uploads:
            Counting.fail_uploads -= 1
            raise RuntimeError("upload broke")
        return await super().send_file(dest, file, **kw)


@pytest.fixture(autouse=True)
def fresh_state():
    Counting.downloads, Counting.fail_uploads = 0, 0
    transfer.reset_degrade()
    yield
    transfer.reset_degrade()


# -- the saved download survives a failed upload ----------------------------------------------
def test_failed_upload_keeps_the_download_and_the_retry_reuses_it(tmp_path):
    m = FakeMsg(5, "x", "video")
    sender = Sender(Counting([m]), str(tmp_path / "media"))
    Counting.fail_uploads = 1
    with pytest.raises(RuntimeError, match="upload broke"):
        send(sender, m)
    folder = sender._spool_dir(m)
    assert spool.find_complete(folder)  # still there, with its checksum

    sent = send(sender, m)
    assert sent and Counting.downloads == 1  # not downloaded a second time
    assert not os.path.exists(folder)  # removed only after Telegram confirmed the upload


def test_saved_download_is_checksummed_in_a_later_run(tmp_path):
    m = FakeMsg(5, "x", "video")
    Counting.fail_uploads = 1
    with pytest.raises(RuntimeError):
        send(Sender(Counting([m]), str(tmp_path / "media")), m)
    saved = spool.find_complete(spool.folder_for(str(tmp_path / "media"), "chat", 5))
    open(saved, "wb").write(b"y")  # same size, different content: a damaged file

    send(Sender(Counting([m]), str(tmp_path / "media")), m)  # a new process: the checksum is verified
    assert Counting.downloads == 2  # damaged copy was not trusted


def test_unconfirmed_upload_keeps_the_saved_download(tmp_path):
    class Silent(Counting):
        async def send_file(self, dest, file, **kw):
            return [type("NoId", (), {"id": None})()]

    m = FakeMsg(5, "x", "video")
    sender = Sender(Silent([m]), str(tmp_path / "media"))
    with pytest.raises(RuntimeError, match="did not confirm"):
        send(sender, m)
    assert spool.find_complete(sender._spool_dir(m))


def test_engine_keeps_what_failed_and_reuses_it_next_run(tmp_path, monkeypatch):
    monkeypatch.setenv("QUEUE_SIZE", "2")

    class FailsOnSecond(Counting):
        async def send_file(self, dest, file, **kw):
            if isinstance(file, str) and "m2.bin" in file and FailsOnSecond.broken:
                raise RuntimeError("upload broke")
            return await FakeClient.send_file(self, dest, file, **kw)

    FailsOnSecond.broken = True
    msgs = [FakeMsg(i, f"v{i}", "document") for i in (1, 2, 3)]
    client = FailsOnSecond(msgs)
    app = make(RULES, send_mode="reupload", max_retries=0)
    _, runners = run(app, client, tmp_path)
    assert runners[0].stats["sent"] == 2 and runners[0].stats["failed"] == 1
    left = [e for e in spool.entries(str(tmp_path / "media")) if e["complete"]]
    assert [e["name"] for e in left] == ["chat_2"]  # only the failed one stays, ready for the retry

    FailsOnSecond.broken = False
    _, runners = run(app, client, tmp_path, retry_failed=True)
    assert runners[0].stats["sent"] == 1 and Counting.downloads == 3  # message 2 was not downloaded again
    assert not spool.entries(str(tmp_path / "media"))


# -- expired Telegram file references ----------------------------------------------------------
class Expiring(FakeClient):
    def __init__(self, messages, expire_times=1, gone=False):
        super().__init__(messages)
        self.expire_times, self.gone, self.refreshed = expire_times, gone, 0
        self.attempts = 0

    async def download_media(self, msg, file=None, thumb=None, progress_callback=None):
        if thumb is not None:
            return None
        self.attempts += 1
        if self.expire_times:
            self.expire_times -= 1
            raise FileReferenceExpiredError("The file reference has expired and is no longer valid")
        return await super().download_media(msg, file, thumb, progress_callback)

    async def get_messages(self, entity, ids):
        self.refreshed += 1
        return [None] if self.gone else [FakeMsg(ids, "x", "video", uid=999)]


def test_expired_file_reference_is_refreshed_not_just_retried(tmp_path):
    m = FakeMsg(5, "x", "video")
    client = Expiring([m])
    sent = send(Sender(client, str(tmp_path / "media")), m, retries=0)  # no ordinary retries needed
    assert sent and client.refreshed == 1 and client.attempts == 2
    assert m.document.id == 999  # the same message object now carries the fresh reference


def test_a_permanently_expired_reference_stops_after_three_refreshes(tmp_path):
    m = FakeMsg(5, "x", "video")
    client = Expiring([m], expire_times=99)
    with pytest.raises(FileReferenceExpiredError):
        send(Sender(client, str(tmp_path / "media")), m, retries=0)
    assert client.refreshed == 3


def test_deleted_source_message_is_unavailable_and_not_retried(tmp_path):
    m = FakeMsg(5, "x", "video")
    client = Expiring([m], expire_times=99, gone=True)
    with pytest.raises(Unavailable, match="deleted"):
        send(Sender(client, str(tmp_path / "media")), m, retries=5)
    assert client.attempts == 1  # no backoff loop on something that cannot come back


def test_unavailable_is_recorded_apart_in_the_engine(tmp_path):
    client = Expiring([FakeMsg(1, "x", "video")], expire_times=99, gone=True)
    store, runners = run(make(RULES, send_mode="reupload", max_retries=2), client, tmp_path)
    stats = runners[0].stats
    assert stats["failed"] == 1 and stats["unavailable"] == 1
    rows = store.db.execute("SELECT error FROM failed").fetchall()
    assert rows and "Unavailable" in rows[0][0]


# -- a failed follow-up never sends the media twice --------------------------------------------
def test_caption_overflow_failure_does_not_resend_the_media(tmp_path):
    class NoText(FakeClient):
        async def send_message(self, *a, **kw):
            raise RuntimeError("text broke")

    rules = [{"name": "all", "match": {}, "caption": {"max_length": 5, "overflow": "followup"}}]
    client = NoText([FakeMsg(1, "a caption that is far too long", "video")])
    app = make(rules, max_retries=0)
    store, runners = run(app, client, tmp_path)
    assert runners[0].stats["sent"] == 1 and runners[0].stats["followup_failed"] == 1
    assert store.was_sent(1, 1, 2)  # the delivery was recorded before the follow-up was tried
    run(app, client, tmp_path)  # a second run
    assert [c[0] for c in client.calls].count("file_ref") == 1  # the media was sent exactly once


def test_part_of_a_long_text_delivered_is_not_repeated(tmp_path):
    class SecondChunkFails(FakeClient):
        n = 0

        async def send_message(self, dest, text, reply_to=None):
            SecondChunkFails.n += 1
            if SecondChunkFails.n == 2:
                raise RuntimeError("chunk broke")
            return await super().send_message(dest, text, reply_to)

    SecondChunkFails.n = 0
    client = SecondChunkFails([FakeMsg(1, "word " * 1500)])  # longer than one 4096 message
    app = make([{"name": "all", "match": {}}], max_retries=0)
    store, runners = run(app, client, tmp_path)
    assert runners[0].stats["failed"] == 1 and store.was_sent(1, 1, 2)
    run(app, client, tmp_path)
    assert [c[0] for c in client.calls].count("text") == 1


# -- unhealthy connections --------------------------------------------------------------------
def test_wrong_session_id_drops_to_one_worker():
    assert transfer.workers("UPLOAD_WORKERS") == 4

    async def go():
        calls = []

        async def flaky():
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("Security error while unpacking a received message: Server replied with a wrong session ID")
            return "ok"

        return await with_retry(flaky, 1, "test")

    assert asyncio.run(go()) == "ok"
    assert transfer.workers("UPLOAD_WORKERS") == 1 and transfer.workers("DOWNLOAD_WORKERS") == 1


# -- one process per session ------------------------------------------------------------------
def test_second_process_on_the_same_session_is_refused(tmp_path):
    path = str(tmp_path / "sessions" / "session_+1.lock")
    first = lock.SessionLock(path)
    first.acquire()
    with pytest.raises(lock.SessionBusy) as e:
        lock.SessionLock(path).acquire()
    assert "wrong session ID" in str(e.value) and "pid" in str(e.value)
    first.release()
    again = lock.SessionLock(path)
    again.acquire()  # free once the first one is gone
    again.release()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permissions")
def test_secret_files_become_private(tmp_path):
    sessions, resources = tmp_path / "sessions", tmp_path / "resources"
    sessions.mkdir()
    resources.mkdir()
    for f in (sessions / "session_+1.session", resources / "credentials.json", resources / "rules.json"):
        f.write_text("x")
        f.chmod(0o644)
    lock.harden(str(sessions), str(resources))
    mode = lambda p: stat.S_IMODE(os.stat(p).st_mode)
    assert mode(sessions) == 0o700
    assert mode(sessions / "session_+1.session") == 0o600 and mode(resources / "credentials.json") == 0o600
    assert mode(resources / "rules.json") == 0o644  # not secret: left alone


# -- the spool: listing and manual clean-up ------------------------------------------------------
def make_spool(media, name, age_days, size=10):
    folder = os.path.join(spool.root(str(media)), name)
    os.makedirs(folder)
    path = os.path.join(folder, "f.bin")
    open(path, "wb").write(b"z" * size)
    spool.mark_complete(folder, path)
    t = time.time() - age_days * 86400
    for p in (path, os.path.join(folder, spool.META), folder):
        os.utime(p, (t, t))
    return folder


def test_spool_report_and_manual_cleanup(tmp_path):
    media = tmp_path / "media"
    old, recent = make_spool(media, "c_1", 10), make_spool(media, "c_2", 0)
    (media / "partial").mkdir()
    (media / "partial" / "9-5.part").write_bytes(b"p" * 5)
    text = spool.report(str(media))
    assert "2 complete" in text and "c_1" in text and "Partly downloaded big files: 1" in text

    assert spool.clean(str(media), 7, dry_run=True)[0] == 1 and os.path.exists(old)  # a preview deletes nothing
    files, size = spool.clean(str(media), 7, dry_run=False)
    assert files == 1 and size >= 10 and not os.path.exists(old) and os.path.exists(recent)
    files, _ = spool.clean(str(media), None, dry_run=False)
    assert files == 2 and not spool.entries(str(media)) and not spool.partials(str(media))
    assert spool.report(str(media)).startswith("Nothing saved")


def test_cli_spool_commands(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    cli.main(["--spool"])
    assert "Nothing saved" in capsys.readouterr().out
    make_spool(tmp_path / "media", "c_1", 40)
    cli.main(["--clean-spool", "--older-than", "30"])
    assert "Would delete 1" in capsys.readouterr().out and spool.entries("media")  # needs --yes
    cli.main(["--clean-spool", "--older-than", "30", "--yes"])
    assert "Deleted 1" in capsys.readouterr().out and not spool.entries("media")
    cli.main(["--clean-spool"])
    assert "Nothing to delete" in capsys.readouterr().out


def test_missing_rules_file_explains_how_to_create_it(tmp_path, monkeypatch, capsys):
    with pytest.raises(cfgmod.ConfigError) as e:
        cfgmod.load(str(tmp_path / "resources" / "rules.json"))
    assert "--init" in str(e.value) and "docker compose run --rm forwarder init" in str(e.value)
    path = str(tmp_path / "resources" / "rules.json")
    cli.main(["--config", path, "--init"])
    assert os.path.exists(path) and cfgmod.load(path).routes
    assert "already exists" in cli.init_rules(path)


# -- the bot ----------------------------------------------------------------------------------------
class SpoolApi:
    def __init__(self, files=2):
        self.files, self.cleaned = files, []

    def spool(self):
        return "SPOOL REPORT"

    def clean_preview(self, days):
        return self.files, 2048

    def clean(self, days):
        self.cleaned.append(days)
        return self.files, 2048


def test_bot_spool_needs_confirmation_before_deleting():
    async def go():
        api = SpoolApi()
        c = Controller({1}, None, lambda: "", api=api)
        s = await c.handle(1, "/spool")
        assert s.text == "SPOOL REPORT" and "Clean up" in str(s.rows)
        ask = await c.handle(1, "/cleanspool 7")
        assert "Delete 2 saved downloads" in ask.text and "older than 7 days" in ask.text and api.cleaned == []
        yes = next(d for row in ask.rows for label, d in row if "Yes" in label)
        assert yes == "cy:7"
        done = await c.handle_callback(1, yes)
        assert "Deleted 2" in done.text and api.cleaned == [7]
        everything = await c.handle(1, "/cleanspool")
        assert "all of them" in everything.text
        assert "Usage" in (await c.handle(1, "/cleanspool abc")).text
        assert await c.handle(2, "/spool") is None  # strangers
        assert "Nothing to delete" in (await Controller({1}, None, lambda: "", api=SpoolApi(0)).handle(1, "/cleanspool")).text
        assert "/spool" in await c.handle(1, "/help") and "Saved downloads" in str((await c.handle(1, "/menu")).rows)
    asyncio.run(go())
