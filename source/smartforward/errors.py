"""Turn exceptions into messages a person can act on."""
import errno
import re


class UserError(Exception):
    """A problem with a readable message. No traceback is needed for it."""


_NOT_FOUND = re.compile(r'Cannot find any entity corresponding to "?(.+?)"?\s*$', re.S)

_BY_NAME = [
    ({"UsernameNotOccupiedError", "UsernameInvalidError"},
     "No public chat has that username. Public groups and channels are written like @name (letters, digits and "
     "underscores). Check the spelling, or run --list-chats to see the chats this account can reach."),
    ({"ChannelPrivateError", "ChannelInvalidError"},
     "That chat is private, or this account was removed or banned from it. Join it with the logged-in account first."),
    ({"InviteHashExpiredError", "InviteHashInvalidError", "InviteHashEmptyError"},
     "That invite link is expired or invalid. Ask for a new one."),
    ({"UserNotParticipantError"},
     "This account is not a member of that chat. Join it first."),
    ({"PeerIdInvalidError"},
     "Telegram does not know that chat id for this account. Use the chat's @username instead, or run --list-chats "
     "to see the ids this account can reach."),
    ({"AuthKeyDuplicatedError"},
     "The same Telegram login was used from two places at once, so Telegram cancelled it. Run only one copy of the "
     "app, then log in again: python run.py --login"),
    ({"AuthKeyUnregisteredError", "SessionRevokedError", "SessionExpiredError", "UserDeactivatedError",
      "UserDeactivatedBanError"},
     "The Telegram login is no longer valid. Log in again: python run.py --login"),
    ({"MessageIdInvalidError", "MsgIdInvalidError", "TopicDeletedError"},
     "Telegram says that message or topic does not exist (deleted, or the topic id is wrong). "
     "Use --list-topics CHAT to see the topic ids."),
]


def explain(e: BaseException) -> str:
    """One or two sentences saying what went wrong and what to do about it."""
    if isinstance(e, UserError):
        return str(e)
    name, text = type(e).__name__, str(e)
    if name == "StopRoute":  # the route stopped on purpose and already says why
        return text
    low = f"{name} {text}".lower()

    for names, message in _BY_NAME:
        if name in names:
            return message
    if name.startswith("ChatSend") and name.endswith("ForbiddenError") or name in {
            "ChatWriteForbiddenError", "ChatAdminRequiredError", "UserBannedInChannelError", "ChatRestrictedError"}:
        return ("This account may not send that kind of message there (not a member, muted or banned, or only "
                "admins can post).")
    if name in {"FloodWaitError", "SlowModeWaitError"}:
        return f"Telegram asked to slow down; try again in {getattr(e, 'seconds', '?')} seconds."
    if name == "ConfigError":
        return f"Problem in the rules file: {text}"

    m = _NOT_FOUND.search(text)
    if m:
        return (f"Could not find a chat called {m.group(1)!r}. Public groups and channels are written like @name or "
                "https://t.me/name. A private chat is found only if this account is a member (see --list-chats).")
    if "could not find the input entity" in low:
        return ("Telegram does not know that chat for this account. Use the chat's @username instead of a number, or "
                "run --list-chats to see the ids this account can reach.")
    if "wrong session id" in low or "security error while unpacking" in low:
        return ("Telegram rejected the session: two programs are probably using the same login. Run only one copy "
                "of the app (stop the bot container before running commands), then try again.")
    if "database is locked" in low:
        return "The database is busy because another copy of the app is writing to it. Wait a moment and try again."
    if isinstance(e, OSError) and e.errno == errno.ENOSPC:
        return "The disk is full. Free some space, or delete saved downloads with --clean-spool."
    if isinstance(e, PermissionError):
        return f"Permission denied: {getattr(e, 'filename', None) or text}. Check the folder permissions."
    if isinstance(e, FileNotFoundError):
        return f"File not found: {getattr(e, 'filename', None) or text}"
    if isinstance(e, (ConnectionError, TimeoutError)) or name in {"TimeoutError", "ServerError"}:
        return "Cannot reach Telegram right now. Check the internet connection; short outages are retried."
    return f"{name}: {text}" if text else name
