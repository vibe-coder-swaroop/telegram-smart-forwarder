import asyncio
import json

from source.smartforward import config as cfgmod
from source.smartforward.bot import Controller
from source.smartforward.rules_editor import RulesEditor
from source.smartforward.wizard import Screen, Wizard

CHATS = [
    {"id": -200, "title": "Study forum", "kind": "group", "forum": True},
    {"id": -300, "title": "My forum", "kind": "group", "forum": True},
    {"id": -100, "title": "Course channel", "kind": "channel", "forum": False},
]
TOPICS = {-200: [(1, "General"), (5, "Physics"), (6, "Maths")], -300: [(1, "General"), (9, "Videos")]}


async def chats():
    return CHATS


async def topics(ref):
    return TOPICS[ref]


def find(screen, text):
    for row in screen.rows:
        for label, data in row:
            if text in label:
                return data
    raise AssertionError(f"no button {text!r} in {[l for r in screen.rows for l, _ in r]}")


class Session:
    """Drives the editor like an admin pressing buttons and typing."""

    def __init__(self, tmp_path, content=None):
        self.path = tmp_path / "rules.json"
        if content is not None:
            self.path.write_text(content)
        self.ed = RulesEditor(str(self.path), chats, topics)
        self.screen = None

    async def open(self):
        self.screen = await self.ed.callback(1, "home")
        return self

    async def press(self, text):
        self.screen = await self.ed.callback(1, find(self.screen, text)[2:])
        return self.screen

    async def type(self, text):
        self.screen = await self.ed.text(1, text)
        return self.screen

    @property
    def draft(self):
        return self.ed.states[1].draft


def run(coro):
    return asyncio.run(coro)


def test_build_complete_rules_from_nothing(tmp_path):
    async def go():
        s = await Session(tmp_path).open()
        assert "starting a new one" in s.screen.text

        await s.press("Global settings")
        await s.press("Send mode")
        await s.press("reupload")
        await s.press("Back")
        await s.press("Pause after each send")
        await s.press("Set value")
        await s.type("2.5")
        await s.press("Back")
        await s.press("Back")

        await s.press("Routes")
        await s.press("Add route")
        await s.press("Name")
        await s.type("Physics videos")
        await s.press("Source chat")
        await s.press("Study forum")
        await s.press("Destination chat")
        await s.press("My forum")
        await s.press("Source topic")
        await s.press("Physics")
        assert "topic 5" in s.screen.text

        await s.press("Route settings")
        await s.press("Mirror source topics")
        await s.press("On")
        await s.press("Back")  # route settings
        await s.press("Back")  # the route

        await s.press("Rules (1)")
        await s.press("1. all")
        await s.press("Name")
        await s.type("lectures")
        await s.press("What it matches")
        await s.press("File types")
        await s.press("video")
        await s.press("document")
        await s.press("Back")
        await s.press("Any of these words")
        await s.type("lecture, notes")
        await s.press("Min size")
        await s.type("5")
        await s.press("Back")
        await s.press("Destination topic")
        await s.press("Videos")

        await s.press("Caption steps")
        await s.press("Add step")
        await s.press("Replace text")
        await s.type("@old")
        s.screen = await s.type("@new")
        assert "@old" in s.screen.text and "@new" in s.screen.text
        await s.press("Ignore case")
        await s.press("Back")
        await s.press("Add step")
        await s.press("Remove links")
        await s.press("Back")
        await s.press("Add step")
        await s.press("end")
        await s.type("Source: {source}")
        await s.press("Back")
        await s.press("Max length")
        await s.type("900")
        await s.press("Too long")  # inherit -> truncate
        await s.press("Too long")  # truncate -> followup
        await s.press("Back")

        await s.press("Back")  # rules list
        await s.press("Add rule")
        await s.press("Move up")
        await s.press("Back")
        assert [r["name"] for r in s.draft["routes"][0]["rules"]] == ["rule2", "lectures"]
        await s.press("2. lectures")
        await s.press("Move up")
        assert [r["name"] for r in s.draft["routes"][0]["rules"]] == ["lectures", "rule2"]

        # nothing is on disk until Save
        assert not s.path.exists()
        await s.press("Back"); await s.press("Back"); await s.press("Back"); await s.press("Back")
        assert "Unsaved" in s.screen.text
        await s.press("Save")
        assert "Saved" in s.screen.text and s.path.exists()

        app = cfgmod.load(str(s.path))
        route = app.routes[0]
        assert (route.name, route.source, route.destination, route.source_topic) == ("Physics videos", -200, -300, 5)
        assert route.send_mode == "reupload" and route.delay_seconds == 2.5 and route.mirror_topics
        rule = route.rules[0]
        assert rule.name == "lectures" and rule.topic == 9
        raw = json.loads(s.path.read_text())["routes"][0]["rules"][0]
        assert raw["match"] == {"media": ["video", "document"], "keywords": ["lecture", "notes"], "min_size_mb": 5}
        assert raw["caption"]["max_length"] == 900 and raw["caption"]["overflow"] == "followup"
        assert [o["op"] for o in raw["caption"]["ops"]] == ["replace", "strip_links", "append"]
        assert raw["caption"]["ops"][0] == {"op": "replace", "find": "@old", "with": "@new", "ignore_case": True}
        assert raw["caption"]["ops"][2]["text"] == "Source: {source}"

        # a second save keeps a backup of the previous file
        await s.press("Global settings")
        await s.press("Retries per send")
        await s.press("Set value")
        await s.type("7")
        await s.press("Back"); await s.press("Back")
        await s.press("Save")
        assert (tmp_path / "rules.json.bak").exists()
        assert cfgmod.load(str(s.path)).routes[0].max_retries == 7
    run(go())


def test_invalid_rules_are_not_saved(tmp_path):
    async def go():
        good = json.dumps({"routes": [{"name": "r", "source": 1, "destination": 2, "rules": [{"name": "a", "match": {}}]}]})
        s = await Session(tmp_path, good).open()
        await s.press("Routes")
        await s.press("Add route")  # no source or destination
        await s.press("Back"); await s.press("Back")
        await s.press("Save")
        assert "Not saved" in s.screen.text
        assert json.loads(s.path.read_text()) == json.loads(good)
        await s.press("Discard")
        assert "No unsaved" in s.screen.text and len(s.draft["routes"]) == 1
    run(go())


def test_bad_input_is_rejected_and_can_be_cancelled(tmp_path):
    async def go():
        s = await Session(tmp_path).open()
        await s.press("Global settings")
        await s.press("Retries per send")
        await s.press("Set value")
        bad = await s.type("lots")
        assert "whole number" in bad.text and s.ed.prompting(1)
        await s.press("Cancel")
        assert not s.ed.prompting(1)
        await s.press("Back")
        await s.press("Old messages since")
        await s.press("Set value")
        assert "ISO" in (await s.type("yesterday")).text
        await s.type("2025-01-31")
        assert s.draft["backfill"]["since"] == "2025-01-31"
        await s.press("Set value")
        await s.type("-")
        assert s.draft["backfill"]["since"] is None
    run(go())


def test_route_override_and_reset(tmp_path):
    async def go():
        content = json.dumps({"send_mode": "auto", "routes": [
            {"name": "r", "source": 1, "destination": 2, "rules": [{"name": "a", "match": {}}]}]})
        s = await Session(tmp_path, content).open()
        await s.press("Routes"); await s.press("1. r"); await s.press("Route settings")
        await s.press("Send mode")
        assert "from global" in s.screen.text
        await s.press("reupload")
        assert s.draft["routes"][0]["send_mode"] == "reupload"
        assert "set for this route" in s.screen.text
        await s.press("Use the global value")
        assert "send_mode" not in s.draft["routes"][0]
        await s.press("Back")
        await s.press("Copy old messages")
        await s.press("Off")
        assert s.draft["routes"][0]["backfill"] == {"enabled": False}
        await s.press("Use the global value")
        assert "backfill" not in s.draft["routes"][0]  # empty parents are pruned
    run(go())


def test_delete_with_confirmation_and_json_view(tmp_path):
    async def go():
        content = json.dumps({"routes": [
            {"name": "keep me", "source": 1, "destination": 2, "rules": [{"name": "a", "match": {}}, {"name": "b", "match": {}}]}]})
        s = await Session(tmp_path, content).open()
        assert "keep me" in (await s.press("Show JSON")).text
        await s.press("Back"); await s.press("Routes"); await s.press("1. keep me"); await s.press("Rules (2)")
        await s.press("2. b")
        await s.press("Delete rule")
        assert "Delete rule" in s.screen.text
        await s.press("No")
        assert len(s.draft["routes"][0]["rules"]) == 2
        await s.press("Delete rule")
        await s.press("Yes, delete")
        assert [r["name"] for r in s.draft["routes"][0]["rules"]] == ["a"]
        await s.press("Back")  # the rules list; one more reaches the route
        await s.press("Delete route")
        await s.press("Yes, delete")
        assert s.draft["routes"] == []
    run(go())


def test_chat_search_and_typed_ids(tmp_path):
    async def go():
        s = await Session(tmp_path).open()
        await s.press("Routes"); await s.press("Add route"); await s.press("Source chat")
        s.screen = await s.ed.callback(1, "pcf")
        await s.type("channel")
        assert "Course channel" in str(s.screen.rows) and "Study forum" not in str(s.screen.rows)
        await s.press("Type id")
        assert "chat id" in (await s.type("nonsense words")).text
        await s.type("my_channel")
        assert s.draft["routes"][0]["source"] == "@my_channel"
        await s.press("Destination chat"); await s.press("Type id")
        await s.type("-1001234567890")
        assert s.draft["routes"][0]["destination"] == -1001234567890
    run(go())


def test_broken_file_starts_empty_and_keeps_backup(tmp_path):
    async def go():
        s = await Session(tmp_path, "{ not json").open()
        assert "Could not read" in s.screen.text
    run(go())


def test_controller_routes_buttons_and_text(tmp_path):
    async def go():
        async def job(**kw):
            return []

        ed = RulesEditor(str(tmp_path / "rules.json"), chats, topics)
        c = Controller({1}, job, lambda: "STATUS", wizard=Wizard(chats, topics), editor=ed)
        assert await c.handle_callback(2, "r:home") is None  # strangers
        assert isinstance(await c.handle(1, "/rules"), Screen)
        screen = await c.handle_callback(1, "r:g")
        screen = await c.handle_callback(1, find(screen, "Retries per send"))
        screen = await c.handle_callback(1, find(screen, "Set value"))
        assert ed.prompting(1)
        assert "STATUS" in await c.handle(1, "/status")  # real commands still work while a value is awaited
        reply = await c.handle(1, "/9 not a command")  # anything else is the value (and is rejected here)
        assert isinstance(reply, Screen) and "whole number" in reply.text
        reply = await c.handle(1, "4")
        assert ed.states[1].draft["max_retries"] == 4 and isinstance(reply, Screen)
        assert (await c.handle_callback(1, "menu")).text.startswith("What do you want")
        menu = await c.handle(1, "/menu")
        assert "Edit rules" in str(menu.rows)
    run(go())


def test_old_buttons_do_nothing_harmful(tmp_path):
    async def go():
        ed = RulesEditor(str(tmp_path / "rules.json"), chats, topics)
        assert "out of date" in (await ed.callback(1, "ra")).text
        s = await Session(tmp_path).open()
        s.screen = await s.ed.callback(1, "r:99")  # a route that does not exist
        assert "no longer exists" in s.screen.text
    run(go())
