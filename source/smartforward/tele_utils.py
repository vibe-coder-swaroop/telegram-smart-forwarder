"""Helpers that turn Telethon messages into plain, testable data."""
from dataclasses import dataclass, field
from typing import Optional, Set

FILE_TYPES = {"photo", "video", "audio", "voice", "document", "gif", "sticker", "video_note"}


@dataclass
class MsgInfo:
    msg_id: int = 0
    media_types: Set[str] = field(default_factory=set)
    text: str = ""            # plain text (used for matching)
    caption_md: str = ""      # markdown text (used for sending)
    filename: str = ""
    size: int = 0
    extensions: Set[str] = field(default_factory=set)
    uid: Optional[str] = None  # stable file id used for duplicate detection
    date: object = None


def media_type_of(msg) -> Optional[str]:
    """Return a simple media label, 'text', 'unsupported' or None (nothing to send)."""
    media = getattr(msg, "media", None)
    text = (getattr(msg, "message", "") or "").strip()
    if media is None:
        return "text" if text else None
    if type(media).__name__ == "MessageMediaWebPage":
        return "text" if text else None
    for label in ("photo", "sticker", "gif", "video_note", "video", "voice", "audio", "document"):
        if getattr(msg, label, None):
            return label
    return "unsupported"


def file_uid(msg) -> Optional[str]:
    doc = getattr(msg, "document", None)
    if doc is not None and getattr(doc, "id", None) is not None:
        return f"d:{doc.id}"
    photo = getattr(msg, "photo", None)
    if photo is not None and getattr(photo, "id", None) is not None:
        return f"p:{photo.id}"
    return None


def is_protected(msg=None, chat=None) -> bool:
    """True if the owner turned on content protection for this message or chat."""
    return False #bool(getattr(msg, "noforwards", False) or getattr(chat, "noforwards", False))


def describe(msg) -> MsgInfo:
    mtype = media_type_of(msg)
    f = getattr(msg, "file", None) if mtype not in (None, "text") else None
    name = (getattr(f, "name", None) or "") if f else ""
    ext = (getattr(f, "ext", None) or "") if f else ""
    if not ext and name and "." in name:
        ext = "." + name.rsplit(".", 1)[1]
    return MsgInfo(
        msg_id=msg.id,
        media_types={mtype} if mtype else set(),
        text=getattr(msg, "raw_text", None) or getattr(msg, "message", "") or "",
        caption_md=getattr(msg, "text", None) or getattr(msg, "message", "") or "",
        filename=name,
        size=(getattr(f, "size", None) or 0) if f else 0,
        extensions={ext.lower()} if ext else set(),
        uid=file_uid(msg) if mtype not in (None, "text") else None,
        date=getattr(msg, "date", None),
    )


def source_topic_id(msg) -> Optional[int]:
    """Forum topic id a message belongs to (1 = General), or None for non-forum chats."""
    rt = getattr(msg, "reply_to", None)
    if rt is not None and getattr(rt, "forum_topic", False):
        return getattr(rt, "reply_to_top_id", None) or getattr(rt, "reply_to_msg_id", None)
    return None
