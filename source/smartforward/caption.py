"""Caption manipulation pipeline."""
import re
from typing import Dict, List, Tuple

URL_RE = re.compile(r"(?:https?://|www\.|t\.me/)[^\s<>\)\]]+", re.IGNORECASE)
MD_LINK_RE = re.compile(r"\[([^\]]*)\]\((?:[^)]*)\)")
USERNAME_RE = re.compile(r"(?<![\w/])@[A-Za-z][A-Za-z0-9_]{3,}")
HASHTAG_RE = re.compile(r"(?<!\w)#\w+")

KNOWN_OPS = {"replace", "strip_links", "strip_usernames", "strip_hashtags", "remove_lines_containing",
             "clear", "prepend", "append", "template", "set_if_empty"}


def _fill(template: str, ctx: Dict) -> str:
    return re.sub(r"\{(\w+)\}", lambda m: str(ctx.get(m.group(1), m.group(0))), template)


def _clean(text: str) -> str:
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def apply_ops(text: str, ops: List[Dict], ctx: Dict) -> str:
    ctx = dict(ctx)
    for op in ops:
        name = op["op"]
        if name == "replace":
            flags = re.IGNORECASE if op.get("ignore_case") else 0
            pattern = op["find"] if op.get("regex") else re.escape(op["find"])
            text = re.sub(pattern, op.get("with", ""), text, flags=flags)
        elif name == "strip_links":
            text = URL_RE.sub("", MD_LINK_RE.sub(r"\1", text))
        elif name == "strip_usernames":
            text = USERNAME_RE.sub("", text)
        elif name == "strip_hashtags":
            text = HASHTAG_RE.sub("", text)
        elif name == "remove_lines_containing":
            needles = [n.lower() for n in (op["text"] if isinstance(op["text"], list) else [op["text"]])]
            text = "\n".join(l for l in text.split("\n") if not any(n in l.lower() for n in needles))
        elif name == "clear":
            text = ""
        elif name == "prepend":
            text = _fill(op["text"], ctx) + text
        elif name == "append":
            text = text + _fill(op["text"], ctx)
        elif name == "template":
            text = _fill(op["text"], {**ctx, "caption": text})
        elif name == "set_if_empty":
            if not text.strip():
                text = _fill(op["text"], ctx)
        text = _clean(text) if name not in ("prepend", "append", "template") else text
    return _clean(text)


def split_for_limit(text: str, limit: int) -> Tuple[str, str]:
    """Return (head, rest). Cuts at a newline/space near the limit when possible."""
    if len(text) <= limit:
        return text, ""
    cut = max(text.rfind("\n", 0, limit), text.rfind(" ", 0, limit))
    if cut < limit * 0.6:
        cut = limit
    return text[:cut].rstrip(), text[cut:].lstrip()


def chunk_text(text: str, limit: int = 4096) -> List[str]:
    parts = []
    while text:
        head, text = split_for_limit(text, limit)
        parts.append(head)
    return parts or [""]
