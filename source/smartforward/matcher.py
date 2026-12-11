"""Rule matching: decide which destination topic a message (or album) goes to."""
import re
from typing import Dict, List

from source.smartforward.tele_utils import FILE_TYPES, MsgInfo


def combine(infos: List[MsgInfo]) -> MsgInfo:
    """Merge the infos of an album into one description used for matching."""
    out = MsgInfo(msg_id=infos[0].msg_id if infos else 0)
    texts, names = [], []
    for i in infos:
        out.media_types |= i.media_types
        out.extensions |= i.extensions
        out.size = max(out.size, i.size)
        if i.text:
            texts.append(i.text)
        if i.filename:
            names.append(i.filename)
    out.text = "\n".join(texts)
    out.filename = "\n".join(names)
    return out


def _as_list(v):
    return v if isinstance(v, (list, tuple)) else [v]


def matches(info: MsgInfo, match: Dict) -> bool:
    """All conditions in `match` must hold. An empty match matches everything."""
    if not match:
        return True

    wanted = {m.lower() for m in _as_list(match["media"])} if "media" in match else None
    if wanted is not None:
        ok = False
        for t in info.media_types:
            if t in wanted or (t in FILE_TYPES and "any_media" in wanted) or (t == "unsupported" and "unsupported" in wanted):
                ok = True
        if not ok:
            return False

    hay = f"{info.text}\n{info.filename}".lower()
    if "keywords" in match and not any(k.lower() in hay for k in _as_list(match["keywords"])):
        return False
    if "keywords_all" in match and not all(k.lower() in hay for k in _as_list(match["keywords_all"])):
        return False
    if "exclude_keywords" in match and any(k.lower() in hay for k in _as_list(match["exclude_keywords"])):
        return False
    if "regex" in match and not re.search(match["regex"], f"{info.text}\n{info.filename}", re.IGNORECASE | re.MULTILINE):
        return False
    if "extensions" in match:
        exts = {("." + e.lstrip(".")).lower() for e in _as_list(match["extensions"])}
        if not (info.extensions & exts):
            return False
    mb = info.size / (1024 * 1024)
    if "min_size_mb" in match and mb < float(match["min_size_mb"]):
        return False
    if "max_size_mb" in match and mb > float(match["max_size_mb"]):
        return False
    return True


KNOWN_MATCH_KEYS = {"media", "keywords", "keywords_all", "exclude_keywords", "regex",
                    "extensions", "min_size_mb", "max_size_mb"}
