"""Loads and validates resources/rules.json."""
import copy
import json
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Union

from source.smartforward.caption import KNOWN_OPS
from source.smartforward.matcher import KNOWN_MATCH_KEYS


class ConfigError(Exception):
    pass


DEFAULTS: Dict = {
    "delay_seconds": 1.0,        # pause after every sent unit (gentle on rate limits)
    "settle_seconds": 2.0,       # live mode: wait this long so late album parts slot in order
    "send_mode": "auto",         # auto = copy by reference, fall back to download+upload; reupload = always download
    "skip_duplicates": True,     # never send the same source message twice
    "dedupe_by_file": True,      # also skip the same file arriving from another message/chat
    "dedupe_scope": "destination",  # destination | topic
    "keep_replies": False,       # keep reply chains when the replied-to message was copied into the same topic
    "on_unmatched": "skip",      # skip | log
    "on_failure": "skip",        # skip (record in failed table) | halt
    "max_retries": 3,
    "backfill": {"enabled": True, "since": None, "limit": None, "min_id": 0},
    "live": True,
    "caption": {"ops": [], "max_length": 1024, "overflow": "truncate"},  # overflow: truncate | followup,
    "mirror_topics": False
}


@dataclass
class RuleCfg:
    name: str
    match: Dict
    topic: Optional[int]
    ops: List[Dict]
    max_length: int
    overflow: str


@dataclass
class RouteCfg:
    name: str
    source: Union[int, str]
    source_topic: Optional[int]
    destination: Union[int, str]
    mirror_topics: bool
    rules: List[RuleCfg]
    delay_seconds: float
    settle_seconds: float
    send_mode: str
    skip_duplicates: bool
    dedupe_by_file: bool
    dedupe_scope: str
    keep_replies: bool
    on_unmatched: str
    on_failure: str
    max_retries: int
    backfill: Dict
    live: bool


@dataclass
class AppConfig:
    account: Optional[str]
    routes: List[RouteCfg] = field(default_factory=list)


def _chat_ref(v, where):
    if isinstance(v, bool) or v is None:
        raise ConfigError(f"{where}: must be a chat id or @username")
    if isinstance(v, int):
        return v
    if isinstance(v, str):
        s = v.strip()
        if s.lstrip("-").isdigit():
            return int(s)
        if s:
            return s
    raise ConfigError(f"{where}: must be a chat id or @username")


def _check_ops(ops, where):
    for op in ops:
        if not isinstance(op, dict) or op.get("op") not in KNOWN_OPS:
            raise ConfigError(f"{where}: unknown caption op {op!r}. Known: {sorted(KNOWN_OPS)}")
        if op["op"] == "replace" and "find" not in op:
            raise ConfigError(f"{where}: 'replace' needs 'find'")
        if op["op"] in ("prepend", "append", "template", "set_if_empty", "remove_lines_containing") and "text" not in op:
            raise ConfigError(f"{where}: '{op['op']}' needs 'text'")


def _merge(base: Dict, over: Dict) -> Dict:
    out = copy.deepcopy(base)
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def parse(data: Dict) -> AppConfig:
    if not isinstance(data, dict) or not isinstance(data.get("routes"), list) or not data["routes"]:
        raise ConfigError("rules.json needs a non-empty 'routes' list")
    global_cfg = _merge(DEFAULTS, {k: v for k, v in data.items() if k in DEFAULTS})
    app = AppConfig(account=data.get("account"))

    for ri, r in enumerate(data["routes"]):
        where = f"routes[{ri}]"
        if "source" not in r or "destination" not in r:
            raise ConfigError(f"{where}: 'source' and 'destination' are required")
        cfg = _merge(global_cfg, {k: v for k, v in r.items() if k in DEFAULTS})
        if cfg["send_mode"] not in ("auto", "reupload"):
            raise ConfigError(f"{where}: send_mode must be auto or reupload")
        if cfg["dedupe_scope"] not in ("destination", "topic"):
            raise ConfigError(f"{where}: dedupe_scope must be destination or topic")
        if cfg["caption"]["overflow"] not in ("truncate", "followup"):
            raise ConfigError(f"{where}: caption.overflow must be truncate or followup")
        _check_ops(cfg["caption"]["ops"], f"{where}.caption")

        rules = []
        raw_rules = r.get("rules") or [{"name": "all", "match": {}, "topic": None}]
        for ui, u in enumerate(raw_rules):
            uw = f"{where}.rules[{ui}]"
            match = u.get("match", {}) or {}
            bad = set(match) - KNOWN_MATCH_KEYS
            if bad:
                raise ConfigError(f"{uw}: unknown match keys {sorted(bad)}. Known: {sorted(KNOWN_MATCH_KEYS)}")
            topic = u.get("topic")
            if topic is not None and not isinstance(topic, int):
                raise ConfigError(f"{uw}: topic must be an integer topic id")
            ccfg = _merge(cfg["caption"], {k: v for k, v in (u.get("caption") or {}).items() if k != "ops"})
            ops = list(cfg["caption"]["ops"])
            if u.get("caption") and "ops" in u["caption"]:
                _check_ops(u["caption"]["ops"], f"{uw}.caption")
                ops = ops + u["caption"]["ops"] if u["caption"].get("extend") else list(u["caption"]["ops"])
            rules.append(RuleCfg(u.get("name", f"rule{ui + 1}"), match, topic, ops,
                                 int(ccfg["max_length"]), ccfg["overflow"]))

        st = r.get("source_topic")
        app.routes.append(RouteCfg(
            name=r.get("name", f"route{ri + 1}"),
            source=_chat_ref(r["source"], f"{where}.source"),
            source_topic=st if isinstance(st, int) else None,
            destination=_chat_ref(r["destination"], f"{where}.destination"),
            rules=rules,
            delay_seconds=float(cfg["delay_seconds"]),
            settle_seconds=float(cfg["settle_seconds"]),
            send_mode=cfg["send_mode"],
            skip_duplicates=bool(cfg["skip_duplicates"]),
            dedupe_by_file=bool(cfg["dedupe_by_file"]),
            dedupe_scope=cfg["dedupe_scope"],
            keep_replies=bool(cfg["keep_replies"]),
            on_unmatched=cfg["on_unmatched"],
            on_failure=cfg["on_failure"],
            max_retries=int(cfg["max_retries"]),
            backfill=cfg["backfill"],
            live=bool(cfg["live"]),
            mirror_topics=bool(cfg["mirror_topics"])
        ))
    return app


def load(path: str) -> AppConfig:
    try:
        with open(path, "r", encoding="utf-8") as f:
            return parse(json.load(f))
    except FileNotFoundError:
        raise ConfigError(f"Config file not found: {path}. Create it with: python run.py --init "
                          "(Docker: docker compose run --rm forwarder init), then edit it, or build it from the "
                          "Telegram bot with /rules.")
    except json.JSONDecodeError as e:
        raise ConfigError(f"{path} is not valid JSON: {e}")
