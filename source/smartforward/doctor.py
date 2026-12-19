"""Check the setup before a run: rules file, every chat, topics, permissions, disk and settings."""
import os
import shutil

from source.smartforward import config as cfgmod
from source.smartforward import transfer
from source.smartforward.chatref import describe_entity, forum_topics, parse_chat_ref, resolve_chat
from source.smartforward.errors import UserError, explain

OK, WARN, BAD = "✅", "⚠", "❌"


async def _forum_ids(client, entity, out, label):
    try:
        return {tid: title for tid, title in await forum_topics(client, entity)}
    except Exception as e:
        out.append((WARN, f"{label}: could not read the topics ({explain(e)})"))
        return None


async def _route(client, route) -> list:
    out, name = [], route.name
    entities = {}
    for side, ref in (("source", route.source), ("destination", route.destination)):
        try:
            entities[side] = await resolve_chat(client, ref, side)
        except UserError as e:
            out.append((BAD, f"[{name}] {e}"))
            continue
        info = describe_entity(entities[side])
        facts = [info["kind"]] + (["forum"] if info["forum"] else []) + (["public"] if info["public"] else ["private"])
        out.append((OK, f"[{name}] {side}: {info['title']} ({', '.join(facts)})"))
    src, dest = entities.get("source"), entities.get("destination")

    if src is not None:
        try:
            await client.get_messages(src, limit=1)
        except Exception as e:
            out.append((BAD, f"[{name}] cannot read the source: {explain(e)}"))
    if dest is not None and hasattr(client, "get_permissions"):
        try:
            perm = await client.get_permissions(dest)
            broadcast = bool(getattr(dest, "broadcast", False))
            can = bool(getattr(perm, "is_admin", False)) or (not broadcast and bool(getattr(perm, "send_messages", True)))
            if not can:
                out.append((BAD, f"[{name}] this account cannot post in the destination "
                                 "(channels need admin rights with 'post messages')"))
        except Exception as e:
            kind = BAD if type(e).__name__ == "UserNotParticipantError" else WARN
            out.append((kind, f"[{name}] destination permissions: {explain(e)}"))

    try:
        hint = parse_chat_ref(route.source).topic
    except ValueError:
        hint = None
    wanted = route.source_topic if route.source_topic is not None else (hint if getattr(src, "forum", False) else None)
    if wanted is not None and src is not None:
        topics = await _forum_ids(client, src, out, f"[{name}] source")
        if topics is not None and wanted not in topics:
            out.append((BAD, f"[{name}] source topic {wanted} does not exist. Topics: "
                             + ", ".join(f"{i} {t}" for i, t in list(topics.items())[:10])))
    if route.mirror_topics and (src is not None and dest is not None):
        if not (getattr(src, "forum", False) and getattr(dest, "forum", False)):
            out.append((BAD, f"[{name}] mirror_topics needs forum groups on both sides"))
    wanted_dest = {r.topic for r in route.rules if r.topic}
    if wanted_dest and dest is not None:
        topics = await _forum_ids(client, dest, out, f"[{name}] destination") if getattr(dest, "forum", False) else {}
        if topics is not None:
            for t in sorted(wanted_dest - set(topics)):
                out.append((BAD, f"[{name}] destination topic {t} does not exist"
                                 + ("" if getattr(dest, "forum", False) else " (the destination is not a forum)")))
    elif dest is not None and getattr(dest, "forum", False) and not route.mirror_topics:
        out.append((WARN, f"[{name}] the destination is a forum and no rule sets a topic: messages go to General"))
    return out


async def check(client, config_path: str) -> list:
    """[(mark, text)]: everything that is fine, worth a look, or will stop a run."""
    try:
        app = cfgmod.load(config_path)
    except cfgmod.ConfigError as e:
        return [(BAD, str(e))]
    out = [(OK, f"Rules file: {len(app.routes)} route(s)")]
    for route in app.routes:
        out += await _route(client, route)
    from source.utils.Constants import MEDIA_FOLDER_PATH
    try:
        free = shutil.disk_usage(MEDIA_FOLDER_PATH if os.path.isdir(MEDIA_FOLDER_PATH) else ".").free
        out.append((WARN if free < 2 * 1024 ** 3 else OK, f"Free disk space: {free / 1024 ** 3:.1f} GB"))
    except OSError:
        pass
    out += [(WARN, w) for w in transfer.worker_warnings()]
    return out


def format_check(lines: list) -> str:
    problems = sum(1 for m, _ in lines if m == BAD)
    warnings = sum(1 for m, _ in lines if m == WARN)
    summary = ("Everything needed is in place." if not problems and not warnings else
               f"{problems} problem(s) will stop a run; {warnings} warning(s)." if problems else
               f"No blocking problems; {warnings} warning(s).")
    return "\n".join(f"{m} {t}" for m, t in lines) + f"\n\n{summary}"
