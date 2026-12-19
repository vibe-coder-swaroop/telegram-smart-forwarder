import asyncio
import errno
import json
import sqlite3
import types

import pytest
from telethon.tl.types import PeerChannel

from source.smartforward import cli, doctor, engine, transfer
from source.smartforward import config as cfgmod
from source.smartforward.bot import Controller
from source.smartforward.chatref import parse_chat_ref, resolve_chat, store_value
from source.smartforward.engine import RunnerList
from source.smartforward.errors import UserError, explain
from source.smartforward.store import Store
from source.smartforward.wizard import Wizard
from tests.fakes import FakeClient, FakeMsg
from tests.test_engine import BASE, run
from tests.test_rules_editor import Session


class Ent:
    def __init__(self, ref, forum=False, username="pub", broadcast=False):
        self.id, self.ref, self.forum, self.username, self.broadcast = ref, ref, forum, username, broadcast
        self.title = f"Chat {ref}"


class World(FakeClient):
    """A Telegram where only some chats exist. Public ones are found by name."""

    def __init__(self, known, messages=()):
        super().__init__(list(messages))
        self.known, self.invites, self.dialogs_loaded = dict(known), {}, False

    async def get_entity(self, ref):
        if isinstance(ref, PeerChannel):
            return Ent(ref.channel_id)
        if ref in self.known:
            return self.known[ref]
        if self.known.get(("raise", ref)):
            raise self.known[("raise", ref)]
        if isinstance(ref, int):
            raise ValueError(f"Could not find the input entity for {ref}")
        raise ValueError(f'Cannot find any entity corresponding to "{ref}"')

    async def get_dialogs(self, *a, **kw):
        self.dialogs_loaded = True
        return []

    async def get_messages(self, entity, ids=None, limit=None):
        return [] if ids is None else await super().get_messages(entity, ids)

    async def __call__(self, request):
        return self.invites[request.hash]


def raw(*routes, **extra):
    return {**BASE, **extra, "routes": [{"rules": [{"name": "a", "match": {}}], **r} for r in routes]}


def named(name, text="", **attrs):
    e = type(name, (Exception,), {})(text)
    e.__dict__.update(attrs)
    return e


# -- every way of writing a chat -----------------------------------------------------------
@pytest.mark.parametrize("text,value,topic", [
    ("-1001234567890", -1001234567890, None),
    ("@publicgroup", "@publicgroup", None),
    ("publicgroup", "@publicgroup", None),
    ("https://t.me/publicgroup", "@publicgroup", None),
    ("t.me/publicgroup", "@publicgroup", None),
    ("https://t.me/publicgroup/5", "@publicgroup", 5),
    ("https://t.me/publicgroup/5/9?single", "@publicgroup", 5),
    ("https://t.me/c/1234567890/7/9", -1001234567890, 7),
    ("https://t.me/c/1234567890", -1001234567890, None),
    ("me", "me", None),
    ("+15551234567", "+15551234567", None),
])
def test_every_way_of_writing_a_chat_is_understood(text, value, topic):
    ref = parse_chat_ref(text)
    assert (ref.value, ref.topic) == (value, topic)


def test_invite_links_and_what_gets_stored():
    assert parse_chat_ref("https://t.me/+AbCdEf123").invite == "AbCdEf123"
    assert parse_chat_ref("t.me/joinchat/XyZ789").invite == "XyZ789"
    assert store_value(parse_chat_ref("https://t.me/forumgroup/5")) == "https://t.me/forumgroup/5"  # keeps the topic
    assert store_value(parse_chat_ref("https://t.me/+AbCdEf123")) == "https://t.me/+AbCdEf123"
    assert store_value(parse_chat_ref("https://t.me/publicgroup")) == "@publicgroup"
    assert store_value(parse_chat_ref("-100123")) == -100123


@pytest.mark.parametrize("bad", ["My Group", "", "   ", "ab", "https://example.com/x", None, True, 3.5])
def test_nonsense_is_rejected_with_the_accepted_forms(bad):
    with pytest.raises(ValueError, match="chat id"):
        parse_chat_ref(bad)


def test_config_takes_public_names_and_links_and_says_where_a_typo_is():
    app = cfgmod.parse(raw({"name": "r", "source": "https://t.me/publicgroup/5", "destination": "@mydest"}))
    assert app.routes[0].source == "https://t.me/publicgroup/5" and app.routes[0].destination == "@mydest"
    with pytest.raises(cfgmod.ConfigError, match=r"routes\[0\]\.source: 'My Group' is not a chat id"):
        cfgmod.parse(raw({"name": "r", "source": "My Group", "destination": "@mydest"}))


# -- finding the chat ----------------------------------------------------------------------
def test_chats_are_found_by_name_link_id_and_invite():
    async def go():
        w = World({"@publicgroup": Ent("@publicgroup"), -100777: Ent(-100777)})
        assert (await resolve_chat(w, "https://t.me/publicgroup/12")).ref == "@publicgroup"
        assert (await resolve_chat(w, -100777)).ref == -100777
        assert not w.dialogs_loaded  # a known chat needs no scan of all chats

        # an id this session has not seen yet: the chats are loaded once and it is found
        class Unseen(World):
            async def get_entity(self, ref):
                if isinstance(ref, int) and not self.dialogs_loaded:
                    raise ValueError(f"Could not find the input entity for {ref}")
                return Ent(ref)
        assert (await resolve_chat(Unseen({}), -100999)).ref == -100999

        # a channel id copied without the -100 prefix
        assert (await resolve_chat(World({}), 123456789)).ref == 123456789

        w.invites = {"JoinedHash": types.SimpleNamespace(chat=Ent("joined")),
                     "NewHash": types.SimpleNamespace(title="Not joined")}
        assert (await resolve_chat(w, "https://t.me/+JoinedHash")).ref == "joined"
        with pytest.raises(UserError, match="has not joined yet"):
            await resolve_chat(w, "https://t.me/+NewHash")
    asyncio.run(go())


def test_a_lookup_that_fails_says_what_to_do():
    async def go():
        w = World({})
        with pytest.raises(UserError) as e:
            await resolve_chat(w, "@ghost_group", "source")
        assert "source @ghost_group" in str(e.value) and "Could not find a chat called" in str(e.value)
        with pytest.raises(UserError, match="source 'My Group' cannot be used"):
            await resolve_chat(w, "My Group", "source")
        w.known[("raise", "@gone_name")] = named("UsernameNotOccupiedError")
        with pytest.raises(UserError, match="No public chat has that username"):
            await resolve_chat(w, "@gone_name")
    asyncio.run(go())


# -- plain-language errors -----------------------------------------------------------------
@pytest.mark.parametrize("exc,expected", [
    (named("ChannelPrivateError"), "private"),
    (named("ChatWriteForbiddenError"), "may not send"),
    (named("ChatSendMediaForbiddenError"), "may not send"),
    (named("FloodWaitError", seconds=42), "42 seconds"),
    (named("AuthKeyDuplicatedError"), "two places"),
    (named("SessionRevokedError"), "--login"),
    (named("UserNotParticipantError"), "not a member"),
    (named("InviteHashExpiredError"), "expired"),
    (ValueError("Could not find the input entity for PeerChannel(1)"), "--list-chats"),
    (ValueError('Cannot find any entity corresponding to "@ghost"'), "Could not find a chat called '@ghost'"),
    (RuntimeError("Server replied with a wrong session ID"), "two programs"),
    (sqlite3.OperationalError("database is locked"), "busy"),
    (OSError(errno.ENOSPC, "No space left"), "disk is full"),
    (PermissionError(13, "denied", "/x/y"), "Permission denied: /x/y"),
    (ConnectionError("reset"), "Cannot reach Telegram"),
    (cfgmod.ConfigError("routes[0]: bad"), "Problem in the rules file"),
    (UserError("already readable"), "already readable"),
    (engine.StopRoute("Stopped at messages [3]: why"), "Stopped at messages [3]: why"),
    (RuntimeError("weird"), "RuntimeError: weird"),
])
def test_explain(exc, expected):
    assert expected in explain(exc)


# -- public groups end to end ----------------------------------------------------------------
def test_public_groups_work_by_username(tmp_path):
    w = World({"@publicgroup": Ent("@publicgroup"), "@mydest": Ent("@mydest")},
              [FakeMsg(1, "a", "video"), FakeMsg(2, "hello")])
    app = cfgmod.parse(raw({"name": "r", "source": "https://t.me/publicgroup", "destination": "mydest"}))
    _, runners = run(app, w, tmp_path)
    assert runners[0].stats["sent"] == 2 and runners[0].error is None and len(w.calls) == 2


def test_topic_link_picks_the_topic_only_in_a_forum(tmp_path):
    msgs = [FakeMsg(1, "five", "video", topic=5), FakeMsg(2, "six", "video", topic=6)]
    forum = World({"@forumgroup": Ent("@forumgroup", forum=True), "@mydest": Ent("@mydest")}, msgs)
    app = cfgmod.parse(raw({"name": "r", "source": "https://t.me/forumgroup/5", "destination": "@mydest"}))
    _, runners = run(app, forum, tmp_path)
    assert runners[0].stats["sent"] == 1 and runners[0].cfg.source_topic == 5

    plain = World({"@publicgroup": Ent("@publicgroup"), "@mydest": Ent("@mydest")}, msgs)
    app = cfgmod.parse(raw({"name": "r", "source": "https://t.me/publicgroup/12", "destination": "@mydest"}))
    (tmp_path / "second").mkdir()
    _, runners = run(app, plain, tmp_path / "second")
    assert runners[0].stats["sent"] == 2  # 12 was a message id, so it is ignored


# -- one problem does not stop the rest ------------------------------------------------------
def test_an_unusable_route_is_skipped_and_the_others_run(tmp_path):
    w = World({"@publicgroup": Ent("@publicgroup"), "@mydest": Ent("@mydest")}, [FakeMsg(1, "a", "video")])
    app = cfgmod.parse(raw({"name": "bad", "source": "@ghost_group", "destination": "@mydest"},
                           {"name": "good", "source": "@publicgroup", "destination": "@mydest"}))
    _, runners = run(app, w, tmp_path)
    assert [r.cfg.name for r in runners] == ["good"] and runners[0].stats["sent"] == 1
    assert runners.skipped[0][0] == "bad" and "Could not find a chat called" in runners.skipped[0][1]


def test_no_usable_route_says_why_for_each(tmp_path):
    app = cfgmod.parse(raw({"name": "one", "source": "@ghost_one", "destination": "@mydest"},
                           {"name": "two", "source": "@ghost_two", "destination": "@mydest"}))
    with pytest.raises(UserError) as e:
        run(app, World({"@mydest": Ent("@mydest")}), tmp_path)
    assert "No route could start" in str(e.value) and "one:" in str(e.value) and "two:" in str(e.value)


def test_unexpected_problem_with_one_message_does_not_stop_the_rest(tmp_path, monkeypatch):
    real = engine.describe

    def flaky(m):
        if m.id == 2:
            raise KeyError("weird media")
        return real(m)

    monkeypatch.setattr(engine, "describe", flaky)
    w = World({"@src_group": Ent("@src_group"), "@mydest": Ent("@mydest")},
              [FakeMsg(i, f"m{i}", "video") for i in (1, 2, 3)])
    app = cfgmod.parse(raw({"name": "r", "source": "@src_group", "destination": "@mydest"}))
    store, runners = run(app, w, tmp_path)
    assert runners[0].stats["sent"] == 2 and runners[0].stats["failed"] == 1 and runners[0].error is None
    assert "KeyError" in store.db.execute("SELECT error FROM failed").fetchone()[0]


def test_halt_stops_only_that_route_with_a_readable_reason(tmp_path):
    w = World({"@src_group": Ent("@src_group"), "@mydest": Ent("@mydest")},
              [FakeMsg(i, f"m{i}", "video") for i in (1, 2, 3)])
    w.fail_all = True
    app = cfgmod.parse(raw({"name": "r", "source": "@src_group", "destination": "@mydest", "on_failure": "halt",
                            "max_retries": 0}))
    _, runners = run(app, w, tmp_path)
    assert "Stopped at messages [1]" in runners[0].error and runners[0].stats["failed"] == 1


def test_a_run_with_problems_is_a_failed_session(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "DEFAULT_DB", str(tmp_path / "s.db"))
    w = World({"@src_group": Ent("@src_group"), "@mydest": Ent("@mydest")}, [FakeMsg(1, "a", "video")])
    runners = asyncio.run(cli.run_with_client(
        w, raw=raw({"name": "bad", "source": "@ghost_group", "destination": "@mydest"},
                   {"name": "good", "source": "@src_group", "destination": "@mydest"}), mode="backfill"))
    assert cli._has_problems(runners)
    store = Store(str(tmp_path / "s.db"))
    row = store.list_sessions()[0]
    assert row["status"] == "failed" and "Could not find a chat called" in row["error"] and row["sent"] == 1


# -- the command line never shows a traceback ----------------------------------------------
def test_cli_shows_a_plain_message_and_keeps_the_traceback_in_the_log(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    async def boom(args):
        raise ValueError('Cannot find any entity corresponding to "@ghost"')

    monkeypatch.setattr(cli, "_amain", boom)
    with pytest.raises(SystemExit) as e:
        cli.main([])
    message = str(e.value.code)
    assert "Could not find a chat called" in message and "Traceback" not in message
    log = (tmp_path / "resources" / "smartforward.log").read_text()
    assert "Traceback" in log and "Cannot find any entity" in log


def test_cli_exit_codes_and_ctrl_c(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)

    async def problems(args):
        return True

    async def interrupted(args):
        raise KeyboardInterrupt()

    monkeypatch.setattr(cli, "_amain", problems)
    with pytest.raises(SystemExit) as e:
        cli.main([])
    assert e.value.code == 1
    monkeypatch.setattr(cli, "_amain", interrupted)
    cli.main([])
    assert "Stopped" in capsys.readouterr().out


# -- checking the setup first ----------------------------------------------------------------
def test_check_names_every_problem(tmp_path, monkeypatch):
    class Strict(World):
        async def get_permissions(self, entity):
            if entity.ref == "@closed":
                raise named("UserNotParticipantError")
            return types.SimpleNamespace(is_admin=False, send_messages=True)

    async def topics(client, entity):
        return [(5, "Physics")]

    monkeypatch.setattr(doctor, "forum_topics", topics)
    monkeypatch.setenv("TRANSFER_WORKERS", "20")
    w = Strict({"@publicgroup": Ent("@publicgroup", forum=True), "@mydest": Ent("@mydest"), "@closed": Ent("@closed")})
    path = tmp_path / "rules.json"
    path.write_text(json.dumps(raw(
        {"name": "ok", "source": "@publicgroup", "destination": "@mydest", "source_topic": 5},
        {"name": "ghost", "source": "@ghost_group", "destination": "@mydest"},
        {"name": "locked", "source": "@publicgroup", "destination": "@closed"},
        {"name": "topics", "source": "@publicgroup", "destination": "@mydest", "source_topic": 9,
         "rules": [{"name": "a", "match": {}, "topic": 77}]})))
    lines = asyncio.run(doctor.check(w, str(path)))
    text = doctor.format_check(lines)
    assert "✅ [ok] source: Chat @publicgroup (group, forum, public)" in text
    assert "❌ [ghost] Could not use the source @ghost_group: Could not find a chat called" in text
    assert "❌ [locked] destination permissions: This account is not a member" in text
    assert "❌ [topics] source topic 9 does not exist. Topics: 5 Physics" in text
    assert "destination topic 77 does not exist (the destination is not a forum)" in text
    assert "⚠ TRANSFER_WORKERS=20 is outside 1-8; 8 is used" in text and "problem(s) will stop a run" in text

    path.write_text("{ not json")
    assert doctor.format_check(asyncio.run(doctor.check(w, str(path)))).startswith("❌")
    assert asyncio.run(doctor.check(w, str(tmp_path / "missing.json")))[0][0] == "❌"


# -- the bot -------------------------------------------------------------------------------
def test_bot_reports_failures_in_plain_words():
    async def go():
        notes = []

        async def notify(text):
            notes.append(text)

        async def boom(**kw):
            raise ValueError('Cannot find any entity corresponding to "@ghost"')

        c = Controller({1}, boom, lambda: "", notify)
        await c.handle(1, "/run")
        await c.task
        assert notes[-1].startswith("Failed: run both") and "Could not find a chat called '@ghost'" in notes[-1]
        assert "ValueError" not in notes[-1]

        async def partial(**kw):
            r = RunnerList([types.SimpleNamespace(cfg=types.SimpleNamespace(name="good"), stats={"sent": 1}, error="boom")])
            r.skipped = (("bad", "Could not find a chat called '@x'"),)
            return r

        c = Controller({1}, partial, lambda: "", notify)
        await c.handle(1, "/run")
        await c.task
        assert notes[-1].startswith("Finished with problems") and "⚠ boom" in notes[-1] and "Skipped bad" in notes[-1]
    asyncio.run(go())


def test_bot_check_command_and_button():
    async def go():
        class Api:
            async def check(self):
                return "CHECK TEXT"

        c = Controller({1}, None, lambda: "", api=Api())
        assert (await c.handle(1, "/check")).text == "CHECK TEXT"
        assert (await c.handle_callback(1, "check")).text == "CHECK TEXT"
        assert "Check setup" in str((await c.handle(1, "/menu")).rows)
        assert "/check" in await c.handle(1, "/help")

        class Broken:
            async def check(self):
                raise named("ChannelPrivateError")

        c = Controller({1}, None, lambda: "", api=Broken())
        assert "private" in (await c.handle(1, "/check")).text
    asyncio.run(go())


def test_wizard_accepts_a_typed_public_name():
    async def go():
        async def chats():
            return [{"id": -1, "title": "Joined group", "kind": "group", "forum": False}]

        async def topics(chat):
            return []

        async def lookup(text):
            if text == "@publicgroup":
                return {"id": -1009, "title": "Public group", "kind": "group", "forum": False, "protected": False}
            raise UserError("Could not use the chat nope: No public chat has that username.")

        c = Controller({1}, None, lambda: "", wizard=Wizard(chats, topics, lookup))
        s = await c.handle_callback(1, "new")
        assert "Type @username or link" in str(s.rows)
        typed = next(d for row in s.rows for label, d in row if "Type @username" in label)
        assert "Public groups and channels have no id" in (await c.handle_callback(1, typed)).text
        wrong = await c.handle(1, "nope")
        assert "No public chat has that username" in wrong.text and "copy FROM" in wrong.text
        await c.handle_callback(1, typed)
        s = await c.handle(1, "@publicgroup")
        assert "copy TO" in s.text  # the public group was taken as the source
        typed = next(d for row in s.rows for label, d in row if "Type @username" in label)
        await c.handle_callback(1, typed)
        s = await c.handle(1, "@publicgroup")
        assert "same chat" in s.text  # and cannot also be the destination
    asyncio.run(go())


def test_rules_editor_keeps_a_topic_link_whole(tmp_path):
    async def go():
        async def chats():
            return []

        async def topics(ref):
            return []

        s = await Session(tmp_path).open()
        await s.press("Routes")
        await s.press("Add route")
        await s.press("Source chat")
        await s.press("Type id")
        await s.type("https://t.me/forumgroup/5")
        assert s.draft["routes"][0]["source"] == "https://t.me/forumgroup/5"
        await s.press("Destination chat")
        await s.press("Type id")
        await s.type("my_public_group")
        assert s.draft["routes"][0]["destination"] == "@my_public_group"
        await s.press("Source chat")
        await s.press("Type id")
        assert "chat id" in (await s.type("My Group")).text
    asyncio.run(go())


# -- small things ----------------------------------------------------------------------------
def test_worker_settings_outside_the_range_are_reported(monkeypatch, caplog):
    transfer._warned.clear()
    monkeypatch.setenv("TRANSFER_WORKERS", "20")
    monkeypatch.setenv("QUEUE_SIZE", "lots")
    with caplog.at_level("WARNING", logger="smartforward"):
        assert transfer.workers("UPLOAD_WORKERS") == 8
        assert transfer.queue_size() == 2
    assert "TRANSFER_WORKERS=20 is outside 1-8" in caplog.text and "QUEUE_SIZE='lots' is not a number" in caplog.text
    assert len(transfer.worker_warnings()) == 2


def test_database_waits_for_a_busy_writer(tmp_path):
    store = Store(str(tmp_path / "s.db"))
    assert store.db.execute("PRAGMA busy_timeout").fetchone()[0] == 30000
