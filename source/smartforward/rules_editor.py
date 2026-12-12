"""Edit rules.json from Telegram with buttons and text replies."""
import copy
import json
import os
import re
import shutil
from dataclasses import dataclass, field
from datetime import datetime
from typing import Callable, Optional

from source.smartforward import config as cfgmod
from source.smartforward.wizard import MENU_ROWS, Screen

PAGE = 8
GONE = object()
MEDIA_TYPES = ["photo", "video", "audio", "voice", "document", "gif", "sticker", "video_note", "text",
               "any_media", "unsupported"]
PLACEHOLDERS = "{source} {filename} {date} {msg_id} {rule} {topic} (and {caption} in a template)"

# (path, label, kind, choices)  kinds: bool choice int float opt_int opt_text
FIELDS = [
    (("send_mode",), "Send mode", "choice", ["auto", "reupload"]),
    (("live",), "Keep forwarding new messages", "bool", None),
    (("backfill", "enabled"), "Copy old messages", "bool", None),
    (("backfill", "since"), "Old messages since (ISO date, e.g. 2025-01-31)", "opt_date", None),
    (("backfill", "limit"), "Max old messages", "opt_int", None),
    (("backfill", "min_id"), "Start after message id", "int", None),
    (("skip_duplicates",), "Skip messages already sent", "bool", None),
    (("dedupe_by_file",), "Skip files already sent", "bool", None),
    (("dedupe_scope",), "File duplicate check scope", "choice", ["destination", "topic"]),
    (("mirror_topics",), "Mirror source topics", "bool", None),
    (("keep_replies",), "Keep reply chains", "bool", None),
    (("on_unmatched",), "Messages no rule matches", "choice", ["skip", "log"]),
    (("on_failure",), "When a send fails", "choice", ["skip", "halt"]),
    (("max_retries",), "Retries per send", "int", None),
    (("delay_seconds",), "Pause after each send (seconds)", "float", None),
    (("settle_seconds",), "Live: wait for album parts (seconds)", "float", None),
]
GLOBAL_FIELDS = FIELDS + [(("account",), "Account phone (optional)", "opt_text", None)]

# key, label, kind
MATCH_KEYS = [
    ("keywords", "Any of these words", "list"),
    ("keywords_all", "All of these words", "list"),
    ("exclude_keywords", "None of these words", "list"),
    ("extensions", "File extensions", "list"),
    ("regex", "Regex", "regex"),
    ("min_size_mb", "Min size (MB)", "number"),
    ("max_size_mb", "Max size (MB)", "number"),
]
OPS = ["replace", "strip_links", "strip_usernames", "strip_hashtags", "remove_lines_containing", "clear",
       "prepend", "append", "template", "set_if_empty"]
OP_LABELS = {
    "replace": "Replace text", "strip_links": "Remove links", "strip_usernames": "Remove @usernames",
    "strip_hashtags": "Remove #hashtags", "remove_lines_containing": "Remove lines containing words",
    "clear": "Clear the caption", "prepend": "Add text at the start", "append": "Add text at the end",
    "template": "Wrap in a template", "set_if_empty": "Set text if empty",
}
OP_PARAMS = {
    "replace": [("find", "Send the text to find."), ("with", "Send the replacement text (send - to remove it).")],
    "remove_lines_containing": [("text", "Send the words, separated by commas. Lines containing any are removed.")],
    "prepend": [("text", f"Send the text to add at the start. Placeholders: {PLACEHOLDERS}")],
    "append": [("text", f"Send the text to add at the end. Placeholders: {PLACEHOLDERS}")],
    "template": [("text", f"Send the template. Placeholders: {PLACEHOLDERS}")],
    "set_if_empty": [("text", f"Send the text to use when the caption is empty. Placeholders: {PLACEHOLDERS}")],
}


@dataclass
class Prompt:
    label: str
    apply: Callable  # text -> None (done) | error string | Prompt (ask the next question)


@dataclass
class EState:
    draft: dict
    original: dict
    screen: tuple = ("home",)
    prompt: Optional[Prompt] = None
    note: str = ""
    chats: Optional[list] = None
    topics: list = field(default_factory=list)
    view: list = field(default_factory=list)
    page: int = 0
    query: str = ""


# -- small helpers ----------------------------------------------------------------
def _get(d, path):
    for k in path:
        if not isinstance(d, dict) or k not in d:
            return GONE
        d = d[k]
    return d


def _set(d, path, value):
    for k in path[:-1]:
        d = d.setdefault(k, {})
    d[path[-1]] = value


def _unset(d, path):
    chain = [d]
    for k in path[:-1]:
        if not isinstance(chain[-1].get(k), dict):
            return
        chain.append(chain[-1][k])
    chain[-1].pop(path[-1], None)
    for parent, k in zip(reversed(chain[:-1]), reversed(path[:-1])):
        if not parent[k]:
            del parent[k]


def _fmt(v) -> str:
    if v is True:
        return "on"
    if v is False:
        return "off"
    if v is None or v is GONE:
        return "none"
    return str(v)


def _short(text, n=60) -> str:
    text = str(text).replace("\n", " ")
    return text if len(text) <= n else text[:n - 1] + "…"


def _ref(text: str):
    """A chat id, @username, plain username or t.me link; anything else is a typo."""
    t = text.strip()
    if re.fullmatch(r"-?\d+", t):
        return int(t)
    if re.fullmatch(r"@?[A-Za-z][A-Za-z0-9_]{3,}", t):
        return t if t.startswith("@") else "@" + t
    if re.fullmatch(r"(https?://)?t\.me/[A-Za-z0-9_+/-]+", t):
        return t
    raise cfgmod.ConfigError("not a chat id or @username")


def _parse(kind: str, text: str):
    t = text.strip()
    if kind in ("opt_int", "opt_text", "opt_date") and t.lower() in ("", "-", "none"):
        return None
    if kind in ("int", "opt_int"):
        if not t.isdigit():
            raise ValueError("Send a whole number, for example 3.")
        return int(t)
    if kind == "float":
        try:
            v = float(t)
        except ValueError:
            raise ValueError("Send a number, for example 1.5.")
        if v < 0:
            raise ValueError("Send a number that is not negative.")
        return v
    if kind == "opt_date":
        try:
            datetime.fromisoformat(t)
        except ValueError:
            raise ValueError("Send a date like 2025-01-31 or 2025-01-31T08:00:00 (send - for none).")
    return t


def op_text(op: dict) -> str:
    name = op.get("op", "?")
    label = OP_LABELS.get(name, name)
    if name == "replace":
        extra = (" (ignore case)" if op.get("ignore_case") else "") + (" (regex)" if op.get("regex") else "")
        return f"{label}: {_short(op.get('find', ''), 25)} → {_short(op.get('with', '') or '(nothing)', 25)}{extra}"
    if "text" in op:
        t = op["text"]
        return f"{label}: {_short(', '.join(t) if isinstance(t, list) else t, 40)}"
    return label


class RulesEditor:
    """One editing session per admin. Nothing is written until Save, and Save validates first."""

    def __init__(self, path: str, list_chats: Callable, list_topics: Callable):
        self.path, self.list_chats, self.list_topics = path, list_chats, list_topics
        self.states = {}

    # -- loading / saving --------------------------------------------------------
    def _load(self):
        try:
            with open(self.path, encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                raise ValueError("the top level must be an object")
        except FileNotFoundError:
            return {"routes": []}, "No rules file yet; starting a new one."
        except (OSError, ValueError) as e:
            return {"routes": []}, (f"Could not read {self.path} ({e}). Starting empty; saving replaces it "
                                    "and keeps a .bak copy.")
        if not isinstance(data.get("routes"), list):
            data["routes"] = []
        return data, ""

    async def start(self, sender: int) -> Screen:
        data, note = self._load()
        st = EState(draft=data, original=copy.deepcopy(data), note=note)
        self.states[sender] = st
        return self._render(st)

    def _save(self, st: EState):
        draft = copy.deepcopy(st.draft)
        try:
            cfgmod.parse(copy.deepcopy(draft))
        except cfgmod.ConfigError as e:
            st.note = f"Not saved: {e}"
            return
        except Exception as e:
            st.note = f"Not saved: {type(e).__name__}: {e}"
            return
        folder = os.path.dirname(os.path.abspath(self.path))
        os.makedirs(folder, exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(draft, f, indent=2, ensure_ascii=False)
            f.write("\n")
        if os.path.exists(self.path):
            shutil.copy2(self.path, self.path + ".bak")
        os.replace(tmp, self.path)
        st.original = draft
        st.note = "✅ Saved. A running job keeps its old rules; the next run uses these."

    # -- state access ---------------------------------------------------------------
    @staticmethod
    def _routes(st: EState) -> list:
        return st.draft.setdefault("routes", [])

    def _route(self, st: EState, ri) -> dict:
        return self._routes(st)[int(ri)]

    def _rules(self, st: EState, ri) -> list:
        return self._route(st, ri).setdefault("rules", [])

    def _rule(self, st: EState, ri, ui) -> dict:
        return self._rules(st, ri)[int(ui)]

    def _scope_dict(self, st: EState, scope: str) -> dict:
        return st.draft if scope == "g" else self._route(st, scope)

    def _cap(self, st: EState, cs: str, create: bool = False) -> dict:
        if cs == "g":
            d = st.draft
        elif cs[0] == "r":
            d = self._route(st, cs[1:])
        else:
            ri, ui = cs[1:].split(".")
            d = self._rule(st, ri, ui)
        return d.setdefault("caption", {}) if create else (d.get("caption") or {})

    def _effective(self, st: EState, scope: str, path):
        if scope != "g":
            v = _get(self._route(st, scope), path)
            if v is not GONE:
                return v, True
        v = _get(st.draft, path)
        if v is GONE:
            v = _get(cfgmod.DEFAULTS, path)
        return (None if v is GONE else v), False

    # -- public entry points -----------------------------------------------------
    def prompting(self, sender: int) -> bool:
        st = self.states.get(sender)
        return bool(st and st.prompt)

    async def text(self, sender: int, text: str) -> Optional[Screen]:
        st = self.states.get(sender)
        if not st or not st.prompt:
            return None
        prompt = st.prompt
        try:
            result = prompt.apply(text)
        except Exception as e:
            result = f"{type(e).__name__}: {e}"
        if isinstance(result, Prompt):
            st.prompt = result
            return self._prompt_screen(result)
        if isinstance(result, str):
            return self._prompt_screen(prompt, result)
        st.prompt = None
        st.note = "✓ Saved in the draft. Press 💾 Save on the first screen to write the file."
        return self._render(st)

    async def callback(self, sender: int, data: str) -> Screen:
        st = self.states.get(sender)
        verb, *args = data.split(":")
        if st is None:
            if verb == "home":
                return await self.start(sender)
            return Screen("That menu is out of date. Pick again:", MENU_ROWS)
        if verb != "cp":
            st.prompt = None
        try:
            await self._dispatch(st, verb, args)
        except (IndexError, KeyError, ValueError, TypeError):
            st.note = "That item no longer exists."
            st.screen = ("home",)
        if st.prompt:
            return self._prompt_screen(st.prompt)
        return self._render(st)

    # -- actions ---------------------------------------------------------------------
    def _go(self, st: EState, *screen):
        st.screen, st.page = tuple(screen), 0

    def _ask(self, st: EState, label: str, apply: Callable):
        st.prompt = Prompt(label, apply)

    async def _ensure_chats(self, st: EState):
        if st.chats is None:
            try:
                st.chats = await self.list_chats()
            except Exception:
                st.chats = []
                st.note = "Could not read your chats. Use ⌨ Type id or @username instead."

    async def _dispatch(self, st: EState, verb: str, a: list):
        routes = self._routes(st)
        if verb == "home":
            self._go(st, "home")
        elif verb == "cp":
            st.prompt = None
        elif verb == "pg":
            st.page = max(0, int(a[0]))
        elif verb == "g":
            self._go(st, "global")
        elif verb == "json":
            self._go(st, "json")
        elif verb == "save":
            self._save(st)
        elif verb == "discard":
            data, note = self._load()
            st.draft, st.original, st.note = data, copy.deepcopy(data), note or "Changes discarded."
            self._go(st, "home")
        # settings fields (scope g = global, else route index)
        elif verb == "f":
            self._go(st, "field", a[0], int(a[1]))
        elif verb == "fv":
            self._field_value(st, a[0], int(a[1]), a[2])
        elif verb == "fe":
            self._field_prompt(st, a[0], int(a[1]))
        elif verb == "fr":
            path = self._fields(a[0])[int(a[1])][0]
            _unset(self._route(st, a[0]), path)
            st.note = "Now uses the global value."
        # routes
        elif verb == "rs":
            self._go(st, "routes")
        elif verb == "ra":
            routes.append({"name": f"Route {len(routes) + 1}", "rules": [{"name": "all", "match": {}, "topic": None}]})
            self._go(st, "route", len(routes) - 1)
        elif verb == "r":
            self._go(st, "route", int(a[0]))
        elif verb == "rn":
            route = self._route(st, a[0])
            self._ask(st, "Send a name for this route.", lambda t: self._set_key(route, "name", t.strip()))
        elif verb == "rset":
            self._go(st, "rset", int(a[0]))
        elif verb == "rd":
            self._go(st, "confirm", "route", int(a[0]), 0)
        elif verb == "pc":
            await self._ensure_chats(st)
            st.query = ""
            self._go(st, "pickchat", int(a[0]), a[1])
        elif verb == "pcf":
            st.prompt = Prompt("Send part of the chat name to search for.", self._set_query(st))
        elif verb == "pcc":
            st.query, st.page = "", 0
        elif verb == "pci":
            ri, which = st.screen[1], st.screen[2]
            self._route(st, ri)["source" if which == "s" else "destination"] = st.view[int(a[0])]["id"]
            self._go(st, "route", ri)
        elif verb == "pcx":
            ri, which = st.screen[1], st.screen[2]
            route = self._route(st, ri)
            key = "source" if which == "s" else "destination"
            def apply(t):
                error = self._set_ref(route, key, t)
                if error is None:
                    st.screen = ("route", ri)  # back to the route, like picking from the list
                return error

            self._ask(st, "Send the chat id (like -1001234567890) or @username.", apply)
        elif verb == "tp":  # open the topic picker: tp:<ri>:<ui or -1>
            ri, ui = int(a[0]), int(a[1])
            route = self._route(st, ri)
            ref = route.get("source" if ui < 0 else "destination")
            st.topics = []
            if ref is not None:
                try:
                    st.topics = [t for t in await self.list_topics(ref) if ui >= 0 or t[0] != 1]
                except Exception:
                    st.note = "Could not read topics for that chat. Use ⌨ Type topic id instead."
            else:
                st.note = "Set the chat first. You can still type a topic id."
            self._go(st, "topic", ri, ui)
        elif verb == "tpi":
            ri, ui = st.screen[1], st.screen[2]
            self._apply_topic(st, ri, ui, st.topics[int(a[0])][0])
        elif verb == "tpc":
            self._apply_topic(st, st.screen[1], st.screen[2], None)
        elif verb == "tpx":
            ri, ui = st.screen[1], st.screen[2]

            def apply(t):
                t = t.strip()
                if not t.isdigit():
                    return "Send a topic id, a whole number."
                self._apply_topic(st, ri, ui, int(t), back=False)

            self._ask(st, "Send the topic id (a number).", apply)
        # rules
        elif verb == "ul":
            self._go(st, "rules", int(a[0]))
        elif verb == "ua":
            rules = self._rules(st, a[0])
            rules.append({"name": f"rule{len(rules) + 1}", "match": {}, "topic": None})
            self._go(st, "rule", int(a[0]), len(rules) - 1)
        elif verb == "u":
            self._go(st, "rule", int(a[0]), int(a[1]))
        elif verb == "un":
            rule = self._rule(st, a[0], a[1])
            self._ask(st, "Send a name for this rule.", lambda t: self._set_key(rule, "name", t.strip()))
        elif verb in ("uup", "udn"):
            rules, i = self._rules(st, a[0]), int(a[1])
            j = i - 1 if verb == "uup" else i + 1
            if 0 <= j < len(rules):
                rules[i], rules[j] = rules[j], rules[i]
                self._go(st, "rule", int(a[0]), j)
        elif verb == "ud":
            self._go(st, "confirm", "rule", int(a[0]), int(a[1]))
        elif verb == "yes":
            self._confirmed(st)
        # match
        elif verb == "um":
            self._go(st, "match", int(a[0]), int(a[1]))
        elif verb == "umm":
            self._go(st, "media", int(a[0]), int(a[1]))
        elif verb == "mt":
            self._toggle_media(st, a[0], a[1], MEDIA_TYPES[int(a[2])])
        elif verb == "me":
            self._match_prompt(st, a[0], a[1], MATCH_KEYS[int(a[2])])
        elif verb == "mc":
            self._rule(st, a[0], a[1])["match"] = {}
            st.note = "This rule now matches everything."
        # captions
        elif verb == "c":
            self._go(st, "caption", a[0])
        elif verb == "ca":
            self._go(st, "addop", a[0])
        elif verb == "cat":
            self._add_op(st, a[0], OPS[int(a[1])])
        elif verb == "co":
            self._go(st, "op", a[0], int(a[1]))
        elif verb in ("oup", "odn"):
            ops, i = self._cap(st, a[0], True).setdefault("ops", []), int(a[1])
            j = i - 1 if verb == "oup" else i + 1
            if 0 <= j < len(ops):
                ops[i], ops[j] = ops[j], ops[i]
                self._go(st, "op", a[0], j)
        elif verb == "od":
            del self._cap(st, a[0], True).setdefault("ops", [])[int(a[1])]
            self._go(st, "caption", a[0])
        elif verb == "oe":
            self._op_prompt(st, a[0], int(a[1]), int(a[2]))
        elif verb == "of":
            op = self._cap(st, a[0], True)["ops"][int(a[1])]
            op[a[2]] = not op.get(a[2])
        elif verb == "cl":
            self._cap_length_prompt(st, a[0])
        elif verb == "cv":
            self._cap_overflow(st, a[0])
        elif verb == "ce":
            cap = self._cap(st, a[0], True)
            cap["extend"] = not cap.get("extend")
        elif verb == "ci":
            self._cap(st, a[0], True).pop("ops", None)
            st.note = "This rule now inherits the route's steps."
        else:
            st.note = "Unknown button."

    # -- action helpers -------------------------------------------------------------
    @staticmethod
    def _fields(scope: str) -> list:
        return GLOBAL_FIELDS if scope == "g" else FIELDS

    @staticmethod
    def _set_key(d: dict, key: str, value):
        if value == "":
            return "That cannot be empty."
        d[key] = value

    @staticmethod
    def _set_ref(route: dict, key: str, text: str):
        try:
            route[key] = _ref(text)
        except cfgmod.ConfigError:
            return "Send a chat id like -1001234567890 or an @username."

    def _set_query(self, st: EState):
        def apply(t):
            st.query, st.page = t.strip(), 0
        return apply

    def _field_value(self, st: EState, scope: str, i: int, raw: str):
        path, _, kind, choices = self._fields(scope)[i]
        value = (raw == "1") if kind == "bool" else choices[int(raw)]
        _set(self._scope_dict(st, scope), path, value)

    def _field_prompt(self, st: EState, scope: str, i: int):
        path, label, kind, _ = self._fields(scope)[i]
        target = self._scope_dict(st, scope)

        def apply(t):
            try:
                value = _parse(kind, t)
            except ValueError as e:
                return str(e)
            if value is None and kind == "opt_text" and scope == "g":
                _unset(target, path)
            else:
                _set(target, path, value)

        self._ask(st, f"{label}\nSend the new value (send - for none).", apply)

    def _apply_topic(self, st: EState, ri, ui, topic, back: bool = True):
        route = self._route(st, ri)
        if ui < 0:
            if topic is None:
                route.pop("source_topic", None)
            else:
                route["source_topic"] = topic
            target = ("route", ri)
        else:
            self._rule(st, ri, ui)["topic"] = topic
            target = ("rule", ri, ui)
        if back:
            self._go(st, *target)
        else:
            st.screen = target

    def _toggle_media(self, st: EState, ri, ui, media: str):
        match = self._rule(st, ri, ui).setdefault("match", {})
        chosen = list(match.get("media", []))
        chosen.remove(media) if media in chosen else chosen.append(media)
        if chosen:
            match["media"] = chosen
        else:
            match.pop("media", None)

    def _match_prompt(self, st: EState, ri, ui, spec):
        key, label, kind = spec
        match = self._rule(st, ri, ui).setdefault("match", {})
        hint = {"list": "Send words separated by commas (send - to clear).",
                "regex": "Send a regular expression (send - to clear).",
                "number": "Send a number (send - to clear)."}[kind]

        def apply(t):
            t = t.strip()
            if t in ("-", ""):
                match.pop(key, None)
                return
            if kind == "list":
                match[key] = [w.strip() for w in re.split(r"[,\n]", t) if w.strip()]
            elif kind == "regex":
                try:
                    re.compile(t)
                except re.error as e:
                    return f"That is not a valid regex: {e}"
                match[key] = t
            else:
                try:
                    match[key] = float(t) if not t.isdigit() else int(t)
                except ValueError:
                    return "Send a number, for example 50."

        self._ask(st, f"{label}\n{hint}", apply)

    def _add_op(self, st: EState, cs: str, name: str):
        ops = self._cap(st, cs, True).setdefault("ops", [])
        ops.append({"op": name})
        k = len(ops) - 1
        self._go(st, "op", cs, k)
        if name in OP_PARAMS:
            self._op_prompt(st, cs, k, 0, chain=True)

    def _op_prompt(self, st: EState, cs: str, k: int, p: int, chain: bool = False):
        op = self._cap(st, cs, True)["ops"][k]
        params = OP_PARAMS[op["op"]]
        key, label = params[p]

        def apply(t):
            if key == "with":
                t = "" if t.strip() == "-" else t
            elif not t.strip():
                return "That cannot be empty."
            if op["op"] == "remove_lines_containing":
                words = [w.strip() for w in t.split(",") if w.strip()]
                op[key] = words[0] if len(words) == 1 else words
            else:
                op[key] = t
            if chain and p + 1 < len(params):
                return Prompt(params[p + 1][1], self._op_apply_next(st, cs, k, p + 1))

        self._ask(st, label, apply)

    def _op_apply_next(self, st: EState, cs: str, k: int, p: int):
        self._op_prompt(st, cs, k, p, chain=False)
        prompt, st.prompt = st.prompt, None
        return prompt.apply

    def _cap_length_prompt(self, st: EState, cs: str):
        def apply(t):
            cap = self._cap(st, cs, True)
            if t.strip() in ("-", "") and cs != "g":
                cap.pop("max_length", None)
                return
            if not t.strip().isdigit() or int(t) < 1:
                return "Send a whole number, for example 1024."
            cap["max_length"] = int(t)

        self._ask(st, "Maximum caption length (Telegram allows 1024 on media, 4096 on text).\n"
                      "Send a number" + ("." if cs == "g" else " (send - to inherit)."), apply)

    def _cap_overflow(self, st: EState, cs: str):
        cap = self._cap(st, cs, True)
        order = ["truncate", "followup"] if cs == "g" else [None, "truncate", "followup"]
        cur = cap.get("overflow")
        nxt = order[(order.index(cur) + 1) % len(order)] if cur in order else order[0]
        if nxt is None:
            cap.pop("overflow", None)
        else:
            cap["overflow"] = nxt

    def _confirmed(self, st: EState):
        kind, ri, ui = st.screen[1], st.screen[2], st.screen[3]
        if kind == "route":
            del self._routes(st)[ri]
            self._go(st, "routes")
        else:
            del self._rules(st, ri)[ui]
            self._go(st, "rules", ri)
        st.note = "Deleted (in the draft)."

    # -- rendering ----------------------------------------------------------------
    def _prompt_screen(self, prompt: Prompt, error: str = "") -> Screen:
        text = (f"⚠ {error}\n\n" if error else "") + prompt.label + "\n\nSend your answer as a message."
        return Screen(text, [[("✖ Cancel", "r:cp")]])

    def _render(self, st: EState) -> Screen:
        note, st.note = (st.note + "\n\n") if st.note else "", ""
        kind = st.screen[0]
        try:
            text, rows = getattr(self, f"_r_{kind}")(st, *st.screen[1:])
        except (IndexError, KeyError):
            st.screen = ("home",)
            note, (text, rows) = "That item no longer exists.\n\n", self._r_home(st)
        return Screen(note + text, rows)

    def _pager(self, st: EState, labels: list, data_prefix: str):
        start = st.page * PAGE
        rows = [[(label[:60], f"{data_prefix}:{start + i}")] for i, label in enumerate(labels[start:start + PAGE])]
        nav = ([("◀ Prev", f"r:pg:{st.page - 1}")] if st.page > 0 else []) + \
              ([("Next ▶", f"r:pg:{st.page + 1}")] if start + PAGE < len(labels) else [])
        return rows + ([nav] if nav else [])

    def _r_home(self, st: EState):
        dirty = st.draft != st.original
        text = (f"Rules editor\nFile: {self.path}\nRoutes: {len(self._routes(st))}\n"
                + ("⚠ Unsaved changes" if dirty else "No unsaved changes"))
        return text, [
            [("⚙ Global settings", "r:g"), ("🛣 Routes", "r:rs")],
            [("✏ Global caption steps", "r:c:g")],
            [("👁 Show JSON", "r:json")],
            [("💾 Save", "r:save"), ("↩ Discard changes", "r:discard")],
            [("🏠 Menu", "menu")],
        ]

    def _r_json(self, st: EState):
        text = json.dumps(st.draft, indent=2, ensure_ascii=False)
        if len(text) > 3500:
            text = text[:3500] + "\n… (shortened)"
        return text, [[("⬅ Back", "r:home")]]

    def _r_global(self, st: EState):
        rows = []
        for i, (path, label, _, _) in enumerate(GLOBAL_FIELDS):
            rows.append([(f"{label}: {_fmt(self._effective(st, 'g', path)[0])}"[:60], f"r:f:g:{i}")])
        rows.append([("⬅ Back", "r:home")])
        return "Global settings. Routes use these unless they override them.", rows

    def _r_rset(self, st: EState, ri):
        route = self._route(st, ri)
        rows = []
        for i, (path, label, _, _) in enumerate(FIELDS):
            v, own = self._effective(st, str(ri), path)
            rows.append([(f"{label}: {_fmt(v)}{' ✎' if own else ''}"[:60], f"r:f:{ri}:{i}")])
        rows.append([("⬅ Back", f"r:r:{ri}")])
        return f"Settings for {route.get('name', 'route')}. ✎ marks a value set only for this route.", rows

    def _r_field(self, st: EState, scope, i):
        path, label, kind, choices = self._fields(scope)[i]
        v, own = self._effective(st, scope, path)
        where = "" if scope == "g" else (" (set for this route)" if own else " (from global settings)")
        rows = []
        if kind == "bool":
            rows.append([("✅ On", f"r:fv:{scope}:{i}:1"), ("⬜ Off", f"r:fv:{scope}:{i}:0")])
        elif kind == "choice":
            rows += [[(("● " if v == c else "") + c, f"r:fv:{scope}:{i}:{j}")] for j, c in enumerate(choices)]
        else:
            rows.append([("✏ Set value", f"r:fe:{scope}:{i}")])
        if scope != "g" and own:
            rows.append([("↺ Use the global value", f"r:fr:{scope}:{i}")])
        rows.append([("⬅ Back", "r:g" if scope == "g" else f"r:rset:{scope}")])
        return f"{label}\nCurrent: {_fmt(v)}{where}", rows

    def _r_routes(self, st: EState):
        rows = [[(f"{i + 1}. {r.get('name', 'route')}"[:60], f"r:r:{i}")] for i, r in enumerate(self._routes(st))]
        rows += [[("➕ Add route", "r:ra")], [("⬅ Back", "r:home")]]
        return "Routes: each copies one source chat to one destination.", rows

    def _r_route(self, st: EState, ri):
        r = self._route(st, ri)
        text = (f"Route: {r.get('name', '')}\n"
                f"From: {r.get('source', '⚠ not set')}"
                + (f"  (topic {r['source_topic']})" if r.get("source_topic") else "  (all topics)") + "\n"
                f"To: {r.get('destination', '⚠ not set')}\n"
                f"Rules: {len(r.get('rules') or [])}")
        return text, [
            [("✏ Name", f"r:rn:{ri}")],
            [("📥 Source chat", f"r:pc:{ri}:s"), ("📤 Destination chat", f"r:pc:{ri}:d")],
            [("🧵 Source topic", f"r:tp:{ri}:-1"), ("⚙ Route settings", f"r:rset:{ri}")],
            [(f"📜 Rules ({len(r.get('rules') or [])})", f"r:ul:{ri}"), ("✏ Route caption", f"r:c:r{ri}")],
            [("🗑 Delete route", f"r:rd:{ri}"), ("⬅ Back", "r:rs")],
        ]

    def _r_pickchat(self, st: EState, ri, which):
        q = st.query.lower()
        st.view = [c for c in (st.chats or []) if q in c["title"].lower()]
        rows = self._pager(st, [f"{'🗂' if c.get('forum') else '👥'} {c['title']}" for c in st.view], "r:pci")
        tools = [("🔎 Search", "r:pcf"), ("⌨ Type id or @username", "r:pcx")]
        if st.query:
            tools.insert(1, ("✖ Clear search", "r:pcc"))
        rows += [tools, [("⬅ Back", f"r:r:{ri}")]]
        title = "source" if which == "s" else "destination"
        return f"Pick the {title} chat." + (f"\nSearch: {st.query}" if st.query else ""), rows

    def _r_topic(self, st: EState, ri, ui):
        rows = [[("All topics" if ui < 0 else "No topic (General)", "r:tpc")]]
        rows += self._pager(st, [f"💬 {t[1]}" for t in st.topics], "r:tpi")
        rows += [[("⌨ Type topic id", "r:tpx")], [("⬅ Back", f"r:r:{ri}" if ui < 0 else f"r:u:{ri}:{ui}")]]
        return ("Pick the source topic to copy from." if ui < 0 else "Pick the destination topic."), rows

    def _r_rules(self, st: EState, ri):
        rules = self._rules(st, ri)
        rows = [[(f"{i + 1}. {u.get('name', 'rule')} → {u.get('topic') or 'General'}"[:60], f"r:u:{ri}:{i}")]
                for i, u in enumerate(rules)]
        rows += [[("➕ Add rule", f"r:ua:{ri}")], [("⬅ Back", f"r:r:{ri}")]]
        return "Rules are checked top to bottom; the first match wins. Keep a catch-all last.", rows

    @staticmethod
    def _match_text(match: dict) -> str:
        if not match:
            return "everything"
        return "; ".join(f"{k}={','.join(map(str, v)) if isinstance(v, list) else v}" for k, v in match.items())

    def _r_rule(self, st: EState, ri, ui):
        u = self._rule(st, ri, ui)
        cap = u.get("caption") or {}
        steps = ("inherits route steps" if "ops" not in cap else f"{len(cap['ops'])} steps") + \
                (" (added to route steps)" if cap.get("extend") else "")
        text = (f"Rule: {u.get('name', '')}\nMatches: {self._match_text(u.get('match') or {})}\n"
                f"Destination topic: {u.get('topic') or 'General (none)'}\nCaption: {steps}")
        return text, [
            [("✏ Name", f"r:un:{ri}:{ui}"), ("🔍 What it matches", f"r:um:{ri}:{ui}")],
            [("🧵 Destination topic", f"r:tp:{ri}:{ui}"), ("✏ Caption steps", f"r:c:u{ri}.{ui}")],
            [("⬆ Move up", f"r:uup:{ri}:{ui}"), ("⬇ Move down", f"r:udn:{ri}:{ui}")],
            [("🗑 Delete rule", f"r:ud:{ri}:{ui}"), ("⬅ Back", f"r:ul:{ri}")],
        ]

    def _r_match(self, st: EState, ri, ui):
        match = self._rule(st, ri, ui).get("match") or {}
        media = match.get("media")
        rows = [[(f"File types: {','.join(media) if media else '—'}"[:60], f"r:umm:{ri}:{ui}")]]
        for k, (key, label, _) in enumerate(MATCH_KEYS):
            v = match.get(key)
            rows.append([(f"{label}: {','.join(map(str, v)) if isinstance(v, list) else (v if v is not None else '—')}"[:60],
                          f"r:me:{ri}:{ui}:{k}")])
        rows += [[("🧹 Match everything", f"r:mc:{ri}:{ui}")], [("⬅ Back", f"r:u:{ri}:{ui}")]]
        return "What this rule matches. All conditions you set must hold.", rows

    def _r_media(self, st: EState, ri, ui):
        chosen = (self._rule(st, ri, ui).get("match") or {}).get("media") or []
        rows = [[(("✅ " if m in chosen else "⬜ ") + m, f"r:mt:{ri}:{ui}:{k}")] for k, m in enumerate(MEDIA_TYPES)]
        rows.append([("⬅ Back", f"r:um:{ri}:{ui}")])
        return "Which kinds of messages? (any_media = every file type)", rows

    @staticmethod
    def _cap_back(cs: str) -> str:
        if cs == "g":
            return "r:home"
        return f"r:r:{cs[1:]}" if cs[0] == "r" else "r:u:" + cs[1:].replace(".", ":")

    def _r_caption(self, st: EState, cs):
        cap = self._cap(st, cs)
        ops = cap.get("ops")
        lines = ["No steps." if not ops else "\n".join(f"{k + 1}. {op_text(o)}" for k, o in enumerate(ops))]
        if ops is None and cs != "g":
            lines = ["Inherits the steps from above."]
        rows = [[(f"{k + 1}. {op_text(o)}"[:60], f"r:co:{cs}:{k}")] for k, o in enumerate(ops or [])]
        rows.append([("➕ Add step", f"r:ca:{cs}")])
        default = "inherit" if cs != "g" else cfgmod.DEFAULTS["caption"]["max_length"]
        rows.append([(f"Max length: {cap.get('max_length', default)}", f"r:cl:{cs}"),
                     (f"Too long: {cap.get('overflow', 'inherit' if cs != 'g' else 'truncate')}", f"r:cv:{cs}")])
        if cs and cs[0] == "u":
            rows.append([(f"Add to route steps: {_fmt(bool(cap.get('extend')))}", f"r:ce:{cs}"),
                         ("↺ Inherit steps", f"r:ci:{cs}")])
        rows.append([("⬅ Back", self._cap_back(cs))])
        who = {"g": "all routes", "r": "this route"}.get(cs[0], "this rule")
        return f"Caption steps for {who}, applied in order:\n" + "\n".join(lines), rows

    def _r_addop(self, st: EState, cs):
        rows = [[(OP_LABELS[o], f"r:cat:{cs}:{i}")] for i, o in enumerate(OPS)]
        rows.append([("⬅ Back", f"r:c:{cs}")])
        return "Which step do you want to add?", rows

    def _r_op(self, st: EState, cs, k):
        op = self._cap(st, cs)["ops"][k]
        rows = []
        for p, (key, _) in enumerate(OP_PARAMS.get(op["op"], [])):
            rows.append([(f"✏ Edit {'replacement' if key == 'with' else 'find text' if key == 'find' else 'text'}",
                          f"r:oe:{cs}:{k}:{p}")])
        if op["op"] == "replace":
            rows.append([(f"Ignore case: {_fmt(bool(op.get('ignore_case')))}", f"r:of:{cs}:{k}:ignore_case"),
                         (f"Regex: {_fmt(bool(op.get('regex')))}", f"r:of:{cs}:{k}:regex")])
        rows += [[("⬆ Up", f"r:oup:{cs}:{k}"), ("⬇ Down", f"r:odn:{cs}:{k}")],
                 [("🗑 Remove", f"r:od:{cs}:{k}"), ("⬅ Back", f"r:c:{cs}")]]
        return f"Step {k + 1}: {op_text(op)}", rows

    def _r_confirm(self, st: EState, kind, ri, ui):
        name = (self._route(st, ri) if kind == "route" else self._rule(st, ri, ui)).get("name", kind)
        back = f"r:r:{ri}" if kind == "route" else f"r:u:{ri}:{ui}"
        return f"Delete {kind} “{name}”?", [[("🗑 Yes, delete", "r:yes"), ("No", back)]]
