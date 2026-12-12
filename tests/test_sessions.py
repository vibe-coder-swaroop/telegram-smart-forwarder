import asyncio
import json
import time

import pytest

from source.smartforward import cli, progress
from source.smartforward import config as cfgmod
from source.smartforward.bot import BotApi, Controller
from source.smartforward.store import Store
from source.smartforward.wizard import Screen, Wizard
from tests.fakes import FakeClient, FakeMsg
from tests.test_engine import BASE


def raw_rules(**route):
    return {**BASE, "routes": [{"name": "Course", "source": 1, "destination": 2, "send_mode": "reupload",
                                "rules": [{"name": "all", "match": {}}], **route}]}


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "DEFAULT_DB", str(tmp_path / "s.db"))
    return tmp_path


def sessions(home):
    store = Store(str(home / "s.db"))
    try:
        return store.list_sessions(), store
    finally:
        pass


def msgs():
    return [FakeMsg(1, "a", "video"), FakeMsg(2, "b", "document"), FakeMsg(3, "note")]


# -- database ---------------------------------------------------------------------------
def test_store_sessions_prefix_and_stale(tmp_path):
    store = Store(str(tmp_path / "s.db"))
    a = store.new_session("one", "both", False, False, False, "{}")
    b = store.new_session("two", "backfill", True, True, False, "{}")
    assert store.find_session(a[:4])["label"] == "one" and store.find_session("zzzz") is None
    assert store.find_session(a)["status"] == "running" and store.find_session(b)["queue"] == 1
    store.update_session(a, status="finished", sent=5, bogus="ignored")
    assert store.find_session(a)["sent"] == 5
    store.update_session(b, updated=time.time() - 500)
    assert store.mark_stale() == 1 and store.find_session(b)["status"] == "interrupted"
    t = store.add_transfer(a, 7, "x.mp4", "down", 100, 1)
    store.update_transfer(t, 100, 100, "done")
    store.update_transfer(store.add_transfer(a, 8, "y.mp4", "up", 50, 1), 10, 50, "failed", "boom")
    assert store.transfer_totals(a) == {"done": 1, "failed": 1, "running": 0, "down": 100, "up": 0}
    assert [r["name"] for r in store.list_transfers(a, "failed")] == ["y.mp4"]


def test_ambiguous_prefix_is_reported(tmp_path):
    store = Store(str(tmp_path / "s.db"))
    store.db.executemany("INSERT INTO sessions(id, label, status, started, updated) VALUES(?,?,?,?,?)",
                         [("ab110000", "x", "finished", 1, 1), ("ab220000", "y", "finished", 2, 2)])
    store.db.commit()
    with pytest.raises(ValueError, match="matches 2"):
        store.find_session("ab")
    assert cli._report(lambda s: s.find_session("ab"), str(tmp_path / "s.db")).startswith("'ab' matches 2")


# -- tracker -----------------------------------------------------------------------------
def test_tracker_records_success_failure_and_cancel(tmp_path):
    store = Store(str(tmp_path / "s.db"))
    sid = store.new_session("t", "both", False, False, False, "{}")
    tr = progress.Tracker(store, sid)

    with tr.transfer("down", "a.mp4", 1000, 1) as cb:
        cb(500, 1000)
        assert tr.active and tr.active[("down", 1)].fraction == 0.5
        tr.flush()
        assert store.list_transfers(sid, "running")[0]["done"] == 500
        cb(1000, 1000)
    with pytest.raises(RuntimeError):
        with tr.transfer("up", "b.mp4", 10, 2):
            raise RuntimeError("boom")
    with pytest.raises(asyncio.CancelledError):
        with tr.transfer("up", "c.mp4", 10, 3):
            raise asyncio.CancelledError()

    states = {r["name"]: (r["state"], r["error"]) for r in store.list_transfers(sid)}
    assert states["a.mp4"][0] == "done" and states["b.mp4"][0] == "failed" and "boom" in states["b.mp4"][1]
    assert states["c.mp4"][0] == "stopped"
    assert tr.totals() == {"done": 1, "failed": 1, "running": 0, "down": 1000, "up": 0}
    assert not tr.active


def test_retries_count_attempts(tmp_path):
    tr = progress.Tracker()
    for _ in range(2):
        with pytest.raises(IOError):
            with tr.transfer("down", "a", 10, 5):
                raise IOError("x")
    with tr.transfer("down", "a", 10, 5):
        assert tr.active[("down", 5)].attempt == 3


def test_progress_text_live_and_from_database(tmp_path):
    store = Store(str(tmp_path / "s.db"))
    sid = store.new_session("lectures", "queue", False, True, False, "{}")
    tr = progress.Tracker(store, sid)
    with tr.transfer("down", "lecture12.mp4", 2 * 2**20, 12) as cb:
        cb(2**20, 2 * 2**20)
        tr.flush()
        live = progress.progress_text(store, tr)
        other_process = progress.progress_text(store, None)
    for text in (live, other_process):
        assert sid in text and "lecture12.mp4" in text and "50%" in text and "⬇" in text
    done = progress.progress_text(store, tr)
    assert "1 done" in done and "✅ lecture12.mp4" in done


# -- sessions around real runs ----------------------------------------------------------
def test_every_run_is_a_session_with_tracked_files(home):
    client = FakeClient(msgs())
    runners = asyncio.run(cli.run_with_client(client, raw=raw_rules(), mode="backfill"))
    rows, store = sessions(home)
    s = rows[0]
    assert len(rows) == 1 and s["status"] == "finished" and s["sent"] == 3 and s["runs"] == 1
    assert s["label"] == "Course (backfill)" and json.loads(s["config"])["routes"][0]["name"] == "Course"
    t = store.list_transfers(s["id"], limit=50)
    assert sorted((r["direction"], r["state"]) for r in t) == [("down", "done")] * 2 + [("up", "done")] * 2
    assert store.transfer_totals(s["id"])["done"] == 4 and len(runners) == 1
    report = cli.session_report(s["id"][:4])
    assert s["id"] in report and "sent 3" in report and f"--resume {s['id']}" in report
    assert s["id"] in cli.sessions_report() and s["id"] in cli.progress_report()
    assert progress.CURRENT["tracker"] is None


def test_resume_reuses_saved_rules_and_skips_what_was_sent(home):
    asyncio.run(cli.run_with_client(FakeClient(msgs()), raw=raw_rules(), mode="backfill", queue=True))
    sid = sessions(home)[0][0]["id"]
    again = FakeClient(msgs() + [FakeMsg(4, "late", "video")])
    # no config file exists any more: the session carries its own rules, mode and flags
    asyncio.run(cli.run_with_client(again, config_path=str(home / "missing.json"), session=sid))
    rows, _ = sessions(home)
    assert len(rows) == 1 and rows[0]["runs"] == 2 and rows[0]["queue"] == 1 and rows[0]["status"] == "finished"
    assert [c[0] for c in again.calls] == ["file_upload"]  # only the new video; the rest was already sent


def test_stopped_run_can_be_resumed(home):
    class Slow(FakeClient):
        async def send_file(self, *a, **kw):
            await asyncio.sleep(30)

    async def go():
        task = asyncio.create_task(cli.run_with_client(Slow(msgs()), raw=raw_rules(), mode="backfill"))
        await asyncio.sleep(0.5)
        assert progress.CURRENT["tracker"].active  # the upload is in flight
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    asyncio.run(go())
    rows, store = sessions(home)
    sid = rows[0]["id"]
    assert rows[0]["status"] == "stopped"
    assert [r["state"] for r in store.list_transfers(sid, "stopped")] == ["stopped"]
    ok = FakeClient(msgs())
    asyncio.run(cli.run_with_client(ok, session=sid))
    after = sessions(home)[0][0]
    assert after["status"] == "finished" and after["runs"] == 2 and after["sent"] == 3


def test_failed_and_unknown_and_running_sessions(home):
    asyncio.run(cli.run_with_client(FakeClient(msgs(), fail_all=True), raw=raw_rules(max_retries=0), mode="backfill"))
    row = sessions(home)[0][0]
    assert row["sent"] == 0 and row["failed"] >= 1
    with pytest.raises(cfgmod.ConfigError, match="No session"):
        asyncio.run(cli.run_with_client(FakeClient([]), session="nope"))
    _, store = sessions(home)
    store.update_session(row["id"], status="running", updated=time.time())
    with pytest.raises(cfgmod.ConfigError, match="still running"):
        asyncio.run(cli.run_with_client(FakeClient([]), session=row["id"]))
    store.update_session(row["id"], updated=time.time() - 999)  # no heartbeat: that process is gone
    assert "interrupted" in cli.sessions_report()


def test_reports_without_a_database(tmp_path):
    missing = str(tmp_path / "none.db")
    for text in (cli.sessions_report(missing), cli.progress_report(missing), cli.session_report("x", missing)):
        assert "no database" in text


# -- the bot: every CLI command ----------------------------------------------------------
class FakeApi:
    def __init__(self):
        self.synced = []

    def progress(self):
        return "PROGRESS"

    def sessions(self):
        return "SESSIONS", [("stopped · ab12cd34 · Course", "ab12cd34")]

    def session(self, ident):
        return (f"DETAIL {ident}", "ab12cd34") if ident.startswith("ab") else ("No session 'x'.", None)

    def resolve(self, ident):
        sid, msg = (("ab12cd34", "") if ident.startswith("ab") else (None, "No session 'x'."))
        return sid, msg

    async def chats(self, q=""):
        return f"CHATS {q}"

    async def topics(self, chat):
        return f"TOPICS {chat}"

    async def sync(self, src, dst):
        self.synced.append((src, dst))
        return f"Created: 2 ({src}->{dst})"

    async def whoami(self):
        return "Logged in as Swroop"

    def verbose(self, on):
        return f"verbose {on}"


async def _chats():
    return [{"id": -1, "title": "Plain channel", "kind": "channel", "forum": False},
            {"id": -2, "title": "Forum A", "kind": "group", "forum": True},
            {"id": -3, "title": "Forum B", "kind": "group", "forum": True}]


async def _topics(chat):
    return []


def make_controller():
    calls, notes = [], []

    async def job(**kw):
        calls.append(kw)
        return []

    async def notify(text):
        notes.append(text)

    api = FakeApi()
    c = Controller({1}, job, lambda: "STATUS", notify, wizard=Wizard(_chats, _topics), api=api)
    return c, calls, notes, api


def button(screen, text):
    return next(d for row in screen.rows for label, d in row if text in label)


def test_bot_progress_sessions_and_resume():
    async def go():
        c, calls, notes, _ = make_controller()
        p = await c.handle(1, "/progress")
        assert isinstance(p, Screen) and p.text == "PROGRESS" and "Refresh" in str(p.rows)
        s = await c.handle(1, "/sessions")
        assert "SESSIONS" in s.text
        detail = await c.handle_callback(1, button(s, "ab12cd34"))
        assert detail.text == "DETAIL ab12cd34" and "Resume" in str(detail.rows)
        started = await c.handle_callback(1, button(detail, "Resume"))
        assert "Started: resume ab12cd34" in started.text
        await c.task
        assert calls == [{"session": "ab12cd34"}]
        await c.handle(1, "/resume ab12")
        await c.task
        assert calls[-1] == {"session": "ab12cd34"}
        assert "No session" in await c.handle(1, "/resume zz")
        assert "Usage" in await c.handle(1, "/session")
        assert (await c.handle(1, "/session zz")).text == "No session 'x'."
        assert await c.handle(2, "/progress") is None
    asyncio.run(go())


def test_bot_has_every_cli_command():
    async def go():
        c, calls, notes, api = make_controller()
        assert await c.handle(1, "/chats physics") == "CHATS physics"
        assert await c.handle(1, "/topics -100123") == "TOPICS -100123"
        assert "Usage" in await c.handle(1, "/topics")
        assert await c.handle(1, "/whoami") == "Logged in as Swroop"
        assert await c.handle(1, "/verbose on") == "verbose True"
        assert await c.handle(1, "/verbose off") == "verbose False"
        assert "run.py --login" in await c.handle(1, "/login")
        assert "STATUS" in await c.handle(1, "/status")
        assert "Started" in await c.handle(1, "/synctopics -2 -3")
        await c.task
        assert api.synced == [("-2", "-3")] and notes[-1].startswith("Finished: sync topics") and "Created: 2" in notes[-1]
        help_text = await c.handle(1, "/help")
        for cmd in ("/run", "/queue", "/retry", "/stop", "/status", "/progress", "/sessions", "/resume", "/chats",
                    "/topics", "/synctopics", "/whoami", "/verbose", "/logs"):
            assert cmd in help_text
    asyncio.run(go())


def test_sync_topics_wizard_buttons():
    async def go():
        c, _, notes, api = make_controller()
        menu = await c.handle(1, "/menu")
        assert "Sync topics" in str(menu.rows) and "Progress" in str(menu.rows) and "Sessions" in str(menu.rows)
        s = await c.handle_callback(1, "sync")
        assert "Plain channel" not in str(s.rows) and "Forum A" in str(s.rows)  # only forums
        s = await c.handle_callback(1, button(s, "Forum A"))
        assert "Forum B" in str(s.rows)
        s = await c.handle_callback(1, button(s, "Forum B"))
        assert "Only topic names are copied" in s.text
        started = await c.handle_callback(1, button(s, "Create topics"))
        assert "Started: sync topics Forum A -> Forum B" in started.text
        await c.task
        assert api.synced == [(-2, -3)] and "Created: 2" in notes[-1]
    asyncio.run(go())


def test_bot_api_reuses_the_cli_functions(home):
    class D:
        def __init__(self, id, name, forum=False, channel=False):
            self.id, self.name, self.is_user = id, name, False
            self.is_channel, self.is_group = channel, not channel
            self.entity = type("E", (), {"forum": forum})()

    class Client(FakeClient):
        async def iter_dialogs(self):
            for d in (D(-1, "Physics lectures"), D(-2, "Chemistry forum", forum=True), D(-3, "News", channel=True)):
                yield d

        async def get_me(self):
            return type("Me", (), {"first_name": "Swroop", "username": "sw"})()

    api = BotApi(Client([]), str(home / "s.db"))
    everything = asyncio.run(api.chats())
    assert "Physics lectures" in everything and "forum" in everything and "channel" in everything
    only = asyncio.run(api.chats("chem"))
    assert "Chemistry" in only and "Physics" not in only
    assert asyncio.run(api.whoami()) == "Logged in as Swroop (@sw)"
    assert api.verbose(True) == "Detailed logging is on." and api.verbose(False) == "Detailed logging is off."
    assert api.sessions()[0].startswith("No sessions")
    asyncio.run(cli.run_with_client(FakeClient(msgs()), raw=raw_rules(), mode="backfill"))
    text, buttons = api.sessions()
    sid = buttons[0][1]
    assert sid in text and api.session(sid[:3])[1] == sid and api.resolve(sid[:3]) == (sid, "")
    assert api.resolve("nope")[0] is None
