"""Button wizard for starting a forward from Telegram, with no JSON editing."""
import copy
from dataclasses import dataclass, field
from typing import Awaitable, Callable, Optional

from source.smartforward import config as cfgmod
from source.smartforward.errors import explain

PAGE = 8
CANCEL = ("✖ Cancel", "w:cancel")
BACK = ("⬅ Back", "w:back")
MENU_ROWS = [
    [("➕ New forward", "new")],
    [("📊 Status", "status"), ("📜 Logs", "logs")],
    [("📈 Progress", "progress"), ("🗂 Sessions", "sessions")],
    [("▶ Run saved rules", "run"), ("🔁 Retry failed", "retry")],
    [("⚙ Edit rules", "r:home"), ("🧵 Sync topics", "sync")],
    [("🗃 Saved downloads", "spool"), ("🩺 Check setup", "check")],
    [("⏹ Stop", "stop")],
]
PREFIX = {"src": "src", "src_topic": "st", "dst": "dst", "dst_topic": "dt", "send": "sm", "run": "ra"}
NEEDS = {v: k for k, v in PREFIX.items()}
LISTS = ("src", "src_topic", "dst", "dst_topic")
RUN_LABELS = {
    "queue": "Queue: scan all media first, then download and upload in order",
    "backfill": "Backfill only: old messages, then stop",
    "both": "Backfill, then keep forwarding new messages",
    "live": "New messages only",
}


@dataclass
class Screen:
    text: str
    rows: list = field(default_factory=list)  # rows of (label, callback data)


@dataclass
class State:
    kind: str = "forward"  # or "sync": only copy forum topic names
    step: str = "src"
    history: list = field(default_factory=list)
    chats: list = field(default_factory=list)
    src_topics: list = field(default_factory=list)
    dst_topics: list = field(default_factory=list)
    view: list = field(default_factory=list)  # what the numbered buttons on screen point to
    page: int = 0
    query: str = ""
    searching: bool = False
    typing: bool = False  # waiting for a typed @username or link
    note: str = ""
    src: Optional[dict] = None
    src_topic: Optional[tuple] = None  # (id, title); None = all topics
    dst: Optional[dict] = None
    dst_topic: Optional[tuple] = None  # ("topic", id, title) | ("mirror",) | None
    send_mode: str = "auto"
    run: str = "queue"
    dry: bool = False


def _icon(chat: dict) -> str:
    return ("🗂" if chat.get("forum") else "📣" if chat.get("kind") == "channel" else "👥") + \
        (" 🔒" if chat.get("protected") else "")


class Wizard:
    """Walks one admin through source, destination, send mode and run type."""

    def __init__(self, list_chats: Callable[[], Awaitable[list]], list_topics: Callable[[int], Awaitable[list]],
                 lookup: Optional[Callable[[str], Awaitable[dict]]] = None):
        self.list_chats, self.list_topics, self.lookup = list_chats, list_topics, lookup
        self.states = {}

    def searching(self, sender: int) -> bool:
        st = self.states.get(sender)
        return bool(st and (st.searching or st.typing))

    async def start(self, sender: int) -> Screen:
        st = State(chats=await self.list_chats())
        self.states[sender] = st
        return self._render(st)

    async def start_sync(self, sender: int) -> Screen:
        st = State(kind="sync", chats=[c for c in await self.list_chats() if c.get("forum")])
        self.states[sender] = st
        if not st.chats:
            self.states.pop(sender)
            return Screen("No forum groups found in your chats.", MENU_ROWS)
        return self._render(st)

    async def text(self, sender: int, text: str) -> Optional[Screen]:
        st = self.states.get(sender)
        if not st or not (st.searching or st.typing):
            return None
        if st.typing:  # a public @username, link or id typed instead of picked from the list
            st.typing = False
            try:
                chat = await self.lookup(text.strip())
            except Exception as e:
                st.note = explain(e)
                return self._render(st)
            st.view = [chat]
            await self._choose(st, st.step, "0")
            return self._render(st)
        st.query, st.page, st.searching = text.strip(), 0, False
        return self._render(st)

    # -- buttons ---------------------------------------------------------------
    async def callback(self, sender: int, data: str):
        """Returns (screen, launch). launch is None or {"label": ..., "kwargs": {...}}."""
        kind, _, arg = data.partition(":")
        if kind == "cancel":
            self.states.pop(sender, None)
            return Screen("Cancelled.", MENU_ROWS), None
        st = self.states.get(sender)
        if st is None or (kind in NEEDS and st.step != NEEDS[kind]):
            return Screen("That menu is out of date. Pick again:", MENU_ROWS), None

        if kind == "back":
            if st.history:
                st.step = st.history.pop()
                st.page, st.query, st.searching = 0, "", False
        elif kind == "pg" and st.step in LISTS:
            st.page, st.searching, st.typing = max(0, int(arg)), False, False
        elif kind == "type" and self.lookup and st.step in ("src", "dst"):
            st.typing = True
            return Screen("Send the chat's @username, a t.me link, or its id.\n"
                          "Public groups and channels have no id you can see: use @name or the link.",
                          [[("⬅ Back to list", "w:pg:0"), CANCEL]]), None
        elif kind == "find":
            st.searching = True
            return Screen("Type part of the chat name.", [[("⬅ Back to list", "w:pg:0"), CANCEL]]), None
        elif kind == "clr":
            st.query, st.page = "", 0
        elif kind == "dry" and st.step == "confirm":
            st.dry = not st.dry
        elif kind == "go" and st.step == "confirm":
            return self._launch(sender, st)
        elif kind in NEEDS:
            await self._choose(st, kind, arg)
        return self._render(st), None

    def _go(self, st: State, step: str):
        st.history.append(st.step)
        st.step, st.page, st.query, st.searching, st.typing = step, 0, "", False, False

    def _item(self, st: State, arg: str):
        try:
            return st.view[int(arg)]
        except (ValueError, IndexError):
            return None

    async def _topics(self, st: State, chat: dict) -> list:
        try:
            return [t for t in await self.list_topics(chat["id"]) if t[0] != 1]  # General cannot be filtered
        except Exception:
            st.note = "Could not read the topics of that group, so all topics are used."
            return []

    async def _choose(self, st: State, kind: str, arg: str):
        if kind == "src":
            chat = self._item(st, arg)
            if chat is None:
                return
            if st.kind == "sync":  # only topic names are read, never messages
                st.src = chat
                self._go(st, "dst")
                return
            if chat.get("protected"):
                st.note = "🔒 That chat has content protection on, so its content cannot be copied. Pick another."
                return
            st.src = chat
            st.src_topics = await self._topics(st, chat) if chat.get("forum") else []
            self._go(st, "src_topic" if st.src_topics else "dst")
        elif kind == "st":
            st.src_topic = None if arg == "all" else self._item(st, arg)
            self._go(st, "dst")
        elif kind == "dst":
            chat = self._item(st, arg)
            if chat is None:
                return
            if chat["id"] == st.src["id"]:
                st.note = "Source and destination are the same chat. Pick a different destination."
                return
            st.dst = chat
            if st.kind == "sync":
                self._go(st, "confirm")
                return
            st.dst_topics = await self._topics(st, chat) if chat.get("forum") else []
            self._go(st, "dst_topic" if st.dst_topics else "send")
        elif kind == "dt":
            if arg == "none":
                st.dst_topic = None
            elif arg == "mirror":
                st.dst_topic = ("mirror",)
            else:
                item = self._item(st, arg)
                st.dst_topic = ("topic", item[0], item[1]) if item else None
            self._go(st, "send")
        elif kind == "sm":
            st.send_mode = "reupload" if arg == "reup" else "auto"
            self._go(st, "run")
        elif kind == "ra" and arg in RUN_LABELS:
            st.run = arg
            self._go(st, "confirm")

    # -- screens ---------------------------------------------------------------
    def _render(self, st: State) -> Screen:
        note, st.note = (st.note + "\n\n") if st.note else "", ""
        if st.step == "src":
            title = ("Which forum should the topic names be copied FROM?" if st.kind == "sync"
                     else "Where should it copy FROM? Pick a group or channel.")
            return self._list(st, note + title, self._chat_items(st), search=True)
        if st.step == "src_topic":
            extras = [[("All topics", "w:st:all")]]
            return self._list(st, note + f"Which topic of {st.src['title']}?", st.src_topics, extras=extras, topics=True)
        if st.step == "dst":
            title = ("Which forum should the missing topics be created IN?" if st.kind == "sync"
                     else "Where should it copy TO? Pick the destination group or channel.")
            return self._list(st, note + title, self._chat_items(st), search=True)
        if st.step == "dst_topic":
            extras = [[("No topic (General)", "w:dt:none")]]
            if st.src and st.src_topics and st.src_topic is None:
                extras.append([("🪞 Mirror source topics (missing ones are created)", "w:dt:mirror")])
            return self._list(st, note + f"Which topic of {st.dst['title']}?", st.dst_topics, extras=extras, topics=True)
        if st.step == "send":
            return Screen(note + "How should files be sent?\n\n"
                          "⚡ Auto: copy directly (fast); download and upload only if that fails.\n"
                          "📥 Re-upload: always download first, then upload.",
                          [[("⚡ Auto", "w:sm:auto"), ("📥 Re-upload", "w:sm:reup")], [BACK, CANCEL]])
        if st.step == "run":
            rows = [[(label, f"w:ra:{key}")] for key, label in RUN_LABELS.items()]
            return Screen(note + "What should it do?", rows + [[BACK, CANCEL]])
        return self._confirm(st, note)

    def _chat_items(self, st: State) -> list:
        q = st.query.lower()
        return [c for c in st.chats if q in c["title"].lower()]

    def _list(self, st: State, title: str, items: list, extras=(), search=False, topics=False) -> Screen:
        st.view = list(items)
        pages = max(1, -(-len(items) // PAGE))
        st.page = min(st.page, pages - 1)
        start, prefix = st.page * PAGE, PREFIX[st.step]
        rows = [list(r) for r in extras]
        for i, item in enumerate(items[start:start + PAGE]):
            label = f"💬 {item[1]}" if topics else f"{_icon(item)} {item['title']}"
            rows.append([(label[:60], f"w:{prefix}:{start + i}")])
        nav = ([("◀ Prev", f"w:pg:{st.page - 1}")] if st.page > 0 else []) + \
              ([("Next ▶", f"w:pg:{st.page + 1}")] if start + PAGE < len(items) else [])
        if nav:
            rows.append(nav)
        tools = ([("🔎 Search", "w:find")] if search else []) + \
                ([("⌨ Type @username or link", "w:type")] if search and self.lookup else []) + \
                ([("✖ Clear search", "w:clr")] if st.query else [])
        if tools:
            rows.append(tools)
        rows.append(([BACK] if st.history else []) + [CANCEL])
        info = f"\nPage {st.page + 1}/{pages}" + (f" · search: {st.query}" if st.query else "")
        if not items:
            info = "\nNothing found."
        return Screen(title + info, rows)

    @staticmethod
    def _dst_text(st: State) -> str:
        if st.dst_topic is None:
            return st.dst["title"]
        if st.dst_topic[0] == "mirror":
            return f"{st.dst['title']} (mirror topics)"
        return f"{st.dst['title']} / {st.dst_topic[2]}"

    def _confirm(self, st: State, note: str = "") -> Screen:
        if st.kind == "sync":
            return Screen(f"{note}Create the missing topics\n\nFrom: {st.src['title']}\nIn: {st.dst['title']}\n\n"
                          "Only topic names are copied. Existing topics and all messages are left alone.",
                          [[("✅ Create topics", "w:go")], [BACK, CANCEL]])
        send = "Re-upload (queue always downloads first)" if st.run == "queue" else \
            ("Re-upload" if st.send_mode == "reupload" else "Auto")
        text = (f"{note}Ready to start\n\n"
                f"From: {st.src['title']}" + (f" / {st.src_topic[1]}" if st.src_topic else "") + "\n"
                f"To: {self._dst_text(st)}\n"
                f"Send: {send}\n"
                f"Run: {RUN_LABELS[st.run]}\n"
                f"Dry run: {'yes, nothing is sent' if st.dry else 'no'}")
        return Screen(text, [[("✅ Start", "w:go")],
                             [(f"🧪 Dry run: {'on' if st.dry else 'off'}", "w:dry")], [BACK, CANCEL]])

    # -- start -------------------------------------------------------------------
    def build_app(self, st: State):
        return cfgmod.parse(self.build_raw(st))

    def build_raw(self, st: State) -> dict:
        """The rules.json content for this forward (saved in the session so it can be resumed)."""
        route = {
            "name": f"bot: {st.src['title']} -> {st.dst['title']}"[:80],
            "source": st.src["id"],
            "destination": st.dst["id"],
            "send_mode": "reupload" if st.run == "queue" else st.send_mode,
            "mirror_topics": st.dst_topic == ("mirror",),
            "live": st.run in ("both", "live"),
            "rules": [{"name": "all", "match": {},
                       "topic": st.dst_topic[1] if st.dst_topic and st.dst_topic[0] == "topic" else None}],
        }
        if st.src_topic:
            route["source_topic"] = st.src_topic[0]
        return {"routes": [route]}

    def _launch(self, sender: int, st: State):
        if st.kind == "sync":
            self.states.pop(sender, None)
            return Screen("Starting…", []), {"label": f"sync topics {st.src['title']} -> {st.dst['title']}",
                                             "action": "sync", "args": {"src": st.src["id"], "dst": st.dst["id"]}}
        try:
            raw = self.build_raw(st)
            cfgmod.parse(copy.deepcopy(raw))  # fail here, in the chat, rather than when the job starts
        except cfgmod.ConfigError as e:
            return Screen(f"Could not build that forward: {e}", MENU_ROWS), None
        self.states.pop(sender, None)
        mode = {"queue": "backfill", "backfill": "backfill", "both": "both", "live": "live"}[st.run]
        label = f"{st.src['title']} -> {st.dst['title']} ({st.run}{', dry run' if st.dry else ''})"
        kwargs = {"raw": raw, "mode": mode, "dry_run": st.dry, "queue": st.run == "queue"}
        return Screen("Starting…", []), {"label": label, "kwargs": kwargs}
