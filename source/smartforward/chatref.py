"""Chat references: how a group or channel is written in the rules, and how it is found.

A public group or channel has no id you can see in the Telegram app, only a public name, so every form people copy
from Telegram is accepted: @name, name, https://t.me/name, a topic link (t.me/name/5), a private link
(t.me/c/1234567890/5), an invite link (only for chats this account already joined) and numeric ids.
"""
import asyncio
import re
from dataclasses import dataclass
from typing import Optional, Union

from source.smartforward.errors import UserError, explain

FORMATS = ("Use a chat id (-1001234567890), a public @username, a link such as https://t.me/name, or an invite "
           "link of a chat this account already joined.")
_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_]{2,31}")  # Telegram needs 5+, but never reject a real one
_LINK = re.compile(r"^(?:https?://)?(?:www\.)?(?:t|telegram)\.(?:me|dog)/(?P<rest>.+)$", re.I)


@dataclass(frozen=True)
class ChatRef:
    value: Union[int, str, None]  # what Telethon accepts: an id or "@username"; None for an invite link
    topic: Optional[int] = None  # a number found in a link: a forum topic, or just a message id
    invite: Optional[str] = None
    original: str = ""


def parse_chat_ref(v) -> ChatRef:
    """Understand any supported way of writing a chat. Raises ValueError with the accepted forms."""
    if isinstance(v, bool) or v is None or not isinstance(v, (int, str)):
        raise ValueError(FORMATS)
    if isinstance(v, int):
        return ChatRef(v, original=str(v))
    s = v.strip()
    if re.fullmatch(r"-?\d+", s):
        return ChatRef(int(s), original=s)
    if s.lower() in ("me", "self"):
        return ChatRef("me", original=s)
    if re.fullmatch(r"\+\d{6,15}", s):  # a phone number of a contact
        return ChatRef(s, original=s)
    m = _LINK.match(s.split("?")[0].split("#")[0])
    if m:
        parts = [p for p in m.group("rest").split("/") if p]
        head = parts[0] if parts else ""
        numbers = lambda items: [int(p) for p in items if p.isdigit()]
        if head.startswith("+") and len(head) > 1:
            return ChatRef(None, invite=head[1:], original=s)
        if head.lower() == "joinchat" and len(parts) > 1:
            return ChatRef(None, invite=parts[1], original=s)
        if head.lower() == "c" and len(parts) > 1 and parts[1].isdigit():
            nums = numbers(parts[2:])
            return ChatRef(int("-100" + parts[1]), nums[0] if nums else None, original=s)
        name = head[1:] if head.startswith("@") else head
        if _NAME.fullmatch(name):
            nums = numbers(parts[1:])
            return ChatRef("@" + name, nums[0] if nums else None, original=s)
        raise ValueError(f"{s!r} is not a link to a chat. {FORMATS}")
    name = s[1:] if s.startswith("@") else s
    if _NAME.fullmatch(name):
        return ChatRef("@" + name, original=s)
    raise ValueError(f"{s!r} is not a chat id or @username. {FORMATS}")


def store_value(ref: ChatRef):
    """What to write in rules.json: the plain value, or the whole link when it carries a topic or an invite."""
    return ref.original if (ref.topic is not None or ref.invite) else ref.value


async def _by_invite(client, invite: str):
    from telethon.tl.functions.messages import CheckChatInviteRequest

    res = await client(CheckChatInviteRequest(invite))
    chat = getattr(res, "chat", None)  # only present when this account is already a member
    if chat is None:
        raise UserError("This invite link leads to a chat this account has not joined yet. Join it with the "
                        "logged-in account first, then run again.")
    return chat


async def _by_value(client, value):
    try:
        return await client.get_entity(value)
    except ValueError:
        if not isinstance(value, int):
            raise
    await client.get_dialogs()  # fills the entity cache with the chats this account is in
    try:
        return await client.get_entity(value)
    except ValueError:
        pass
    if value > 0:  # a channel id copied without the -100 prefix
        from telethon.tl.types import PeerChannel, PeerChat

        for peer in (PeerChannel(value), PeerChat(value)):
            try:
                return await client.get_entity(peer)
            except ValueError:
                continue
    raise ValueError(f"Could not find the input entity for {value}")


async def resolve_chat(client, value, what: str = "chat"):
    """Find the chat on Telegram. Raises UserError with a message that says what to do."""
    try:
        ref = value if isinstance(value, ChatRef) else parse_chat_ref(value)
    except ValueError as e:
        raise UserError(f"The {what} {value!r} cannot be used. {e}") from None
    shown = ref.original or str(ref.value)
    try:
        return await (_by_invite(client, ref.invite) if ref.invite else _by_value(client, ref.value))
    except (UserError, asyncio.CancelledError):
        raise
    except Exception as e:
        raise UserError(f"Could not use the {what} {shown}: {explain(e)}") from e


async def forum_topics(client, entity) -> list:
    """[(topic id, title)] of a forum group."""
    from telethon import utils
    from telethon.tl.functions.channels import GetForumTopicsRequest

    if not getattr(entity, "forum", False):
        raise UserError(f"{getattr(entity, 'title', 'That chat')} is not a forum group, so it has no topics.")
    res = await client(GetForumTopicsRequest(
        channel=utils.get_input_channel(await client.get_input_entity(entity)),
        q="", offset_date=None, offset_id=0, offset_topic=0, limit=100))
    return [(t.id, getattr(t, "title", "") or str(t.id)) for t in res.topics]


def describe_entity(entity) -> dict:
    """A chat as the menus show it: id, title, kind, forum, protected, public."""
    try:
        from telethon import utils
        chat_id = utils.get_peer_id(entity)
    except Exception:
        chat_id = getattr(entity, "id", None)
    if getattr(entity, "megagroup", False) or (getattr(entity, "broadcast", None) is False):
        kind = "group"
    elif getattr(entity, "broadcast", False):
        kind = "channel"
    else:
        kind = "group" if hasattr(entity, "title") else "user"
    return {"id": chat_id, "title": getattr(entity, "title", None) or getattr(entity, "first_name", None) or str(chat_id),
            "kind": kind, "forum": bool(getattr(entity, "forum", False)),
            "protected": bool(getattr(entity, "noforwards", False)), "public": bool(getattr(entity, "username", None))}
