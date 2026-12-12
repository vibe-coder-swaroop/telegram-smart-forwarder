import asyncio

from source.smartforward import config as cfgmod
from source.smartforward.bot import Controller
from source.smartforward.wizard import Screen, Wizard

CHATS = [
    {"id": -100, "title": "Course channel", "kind": "channel", "forum": False},
    {"id": -200, "title": "Study forum", "kind": "group", "forum": True},
    {"id": -300, "title": "My forum", "kind": "group", "forum": True},
    {"id": -400, "title": "Locked", "kind": "channel", "forum": False, "protected": True},
] + [{"id": -1000 - i, "title": f"Extra {i}", "kind": "group", "forum": False} for i in range(12)]
TOPICS = {-200: [(1, "General"), (5, "Physics"), (6, "Maths")], -300: [(1, "General"), (9, "Videos")]}


async def chats():
    return CHATS


async def topics(chat_id):
    return TOPICS[chat_id]


def idx(screen, text):
    """Callback data of the button whose label contains text."""
    for row in screen.rows:
        for label, data in row:
            if text in label:
                return data
    raise AssertionError(f"no button {text!r} in {[l for r in screen.rows for l, _ in r]}")


def setup():
    calls = []

    async def job(**kw):
        calls.append(kw)
        return []

    c = Controller({1}, job, lambda: "STATUS", wizard=Wizard(chats, topics))
    return c, calls


async def press(c, screen, text):
    return await c.handle_callback(1, idx(screen, text))


def test_full_flow_mirror_queue():
    async def go():
        c, calls = setup()
        s = await c.handle_callback(1, "new")
        s = await press(c, s, "Study forum")
        assert "Which topic of Study forum" in s.text
        s = await press(c, s, "All topics")
        s = await press(c, s, "My forum")
        s = await press(c, s, "Mirror")
        s = await press(c, s, "Auto")
        s = await press(c, s, "Queue")
        assert "Study forum" in s.text and "mirror topics" in s.text and "queue always downloads" in s.text
        s = await press(c, s, "Dry run: off")
        assert "Dry run: yes" in s.text
        s = await press(c, s, "Dry run: on")
        s = await press(c, s, "Start")
        assert "Started" in s.text
        await c.task
        kw = calls[0]
        route = cfgmod.parse(kw["raw"]).routes[0]
        assert (kw["mode"], kw["queue"], kw["dry_run"]) == ("backfill", True, False)
        assert (route.source, route.destination) == (-200, -300)
        assert route.mirror_topics and route.send_mode == "reupload" and route.source_topic is None
    asyncio.run(go())


def test_topic_to_topic_live_auto():
    async def go():
        c, calls = setup()
        s = await c.handle_callback(1, "new")
        s = await press(c, s, "Study forum")
        s = await press(c, s, "Physics")
        s = await press(c, s, "My forum")
        assert "Mirror" not in str(s.rows)  # one source topic: nothing to mirror
        s = await press(c, s, "Videos")
        s = await press(c, s, "Auto")
        s = await press(c, s, "New messages only")
        await press(c, s, "Start")
        await c.task
        route = cfgmod.parse(calls[0]["raw"]).routes[0]
        assert calls[0]["mode"] == "live" and route.source_topic == 5
        assert route.rules[0].topic == 9 and route.send_mode == "auto" and not route.mirror_topics
    asyncio.run(go())


def test_plain_chats_reupload_backfill():
    async def go():
        c, calls = setup()
        s = await c.handle_callback(1, "new")
        s = await press(c, s, "Course channel")
        assert "Where should it copy TO" in s.text  # no topic step for a channel
        s = await press(c, s, "Extra 0")
        s = await press(c, s, "Re-upload")
        s = await press(c, s, "Backfill only")
        await press(c, s, "Start")
        await c.task
        route = cfgmod.parse(calls[0]["raw"]).routes[0]
        assert route.send_mode == "reupload" and route.rules[0].topic is None and calls[0]["queue"] is False
    asyncio.run(go())


def test_protected_source_and_same_chat_are_refused():
    async def go():
        c, _ = setup()
        s = await c.handle_callback(1, "new")
        s2 = await press(c, s, "Locked")
        assert "content protection" in s2.text and "Where should it copy FROM" in s2.text
        s = await press(c, s2, "Course channel")
        s3 = await press(c, s, "Course channel")
        assert "same chat" in s3.text
    asyncio.run(go())


def test_search_paging_and_back():
    async def go():
        c, _ = setup()
        s = await c.handle_callback(1, "new")
        assert "Page 1/2" in s.text and "Next" in str(s.rows)
        s = await c.handle_callback(1, idx(s, "Next"))
        assert "Page 2/2" in s.text
        s = await c.handle_callback(1, idx(s, "Search"))
        assert "Type part" in s.text
        s = await c.handle(1, "forum")
        assert isinstance(s, Screen) and "search: forum" in s.text
        assert "Study forum" in str(s.rows) and "Course channel" not in str(s.rows)
        s = await press(c, s, "Study forum")
        s = await press(c, s, "Back")
        assert "Where should it copy FROM" in s.text
    asyncio.run(go())


def test_old_buttons_and_strangers():
    async def go():
        c, calls = setup()
        assert await c.handle_callback(2, "new") is None
        assert await c.handle_callback(2, "w:go") is None
        s = await c.handle_callback(1, "w:go")  # no wizard in progress
        assert "out of date" in s.text
        s = await c.handle_callback(1, "new")
        s = await press(c, s, "Course channel")
        stale = await c.handle_callback(1, "w:ra:queue")  # wrong step
        assert "out of date" in stale.text and calls == []
        assert "Cancelled" in (await c.handle_callback(1, "w:cancel")).text
    asyncio.run(go())


def test_menu_buttons():
    async def go():
        c, calls = setup()
        menu = await c.handle(1, "/menu")
        assert isinstance(menu, Screen) and "New forward" in str(menu.rows)
        assert "STATUS" in (await c.handle_callback(1, "status")).text
        assert "Started" in (await c.handle_callback(1, "retry")).text
        await c.task
        assert calls == [{"mode": "backfill", "retry_failed": True}]
    asyncio.run(go())


def test_wizard_forward_runs_through_the_engine(tmp_path):
    from source.smartforward.wizard import State
    from tests.fakes import FakeClient, FakeMsg
    from tests.test_engine import run

    st = State(src={"id": 1, "title": "A"}, dst={"id": 2, "title": "B"}, dst_topic=("topic", 77, "T"), run="queue")
    app = Wizard(chats, topics).build_app(st)
    c = FakeClient([FakeMsg(1, "a", "video"), FakeMsg(2, "note"), FakeMsg(3, "b", "document")])
    run(app, c, tmp_path, queue=True)
    assert [(x[0], x[2], x[3]) for x in c.calls] == [("file_upload", "a", 77), ("file_upload", "b", 77)]
