"""Headless entry point:  python run.py --help"""
import secrets
import argparse
import asyncio
import copy
import json
import logging
import logging.handlers
import os
import shutil
import sys
import time

from source.smartforward import config as cfgmod
from source.smartforward import chatref, doctor, errors, lock, progress, spool
from source.smartforward.engine import run_all
from source.smartforward.store import Store

DEFAULT_CONFIG = "resources/rules.json"
DEFAULT_DB = "resources/smartforward.db"


def setup_logging(verbose: bool = False):
    os.makedirs("resources", exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%H:%M:%S")
    root = logging.getLogger("smartforward")
    root.setLevel(logging.DEBUG if verbose else logging.INFO)
    root.handlers.clear()
    sh = logging.StreamHandler()
    sh.setFormatter(fmt)
    fh = logging.handlers.RotatingFileHandler("resources/smartforward.log", maxBytes=2_000_000, backupCount=3,
                                              encoding="utf-8")
    fh.setFormatter(fmt)
    root.addHandler(sh)
    root.addHandler(fh)


async def list_chats(client):
    async for d in client.iter_dialogs():
        e = d.entity
        kind = "forum" if getattr(e, "forum", False) else ("channel" if d.is_channel and not d.is_group
                                                           else "group" if d.is_group else "user")
        print(f"{d.id:>16}  {kind:<8} {d.name}")


async def list_topics(client, chat):
    entity = await chatref.resolve_chat(client, chat)
    print(f"Topics in {getattr(entity, 'title', chat)}:")
    for topic_id, title in await chatref.forum_topics(client, entity):
        print(f"{topic_id:>8}  {title}")


async def sync_topics(client, source_chat, destination_chat):
    """Mirror forum topic titles only; never reads or transfers messages."""
    from telethon import utils
    from telethon.tl.functions.channels import (
        GetForumTopicsRequest,
        CreateForumTopicRequest,
    )

    async def get_entity_and_topics(chat):
        entity = await chatref.resolve_chat(client, chat)
        channel = utils.get_input_channel(
            await client.get_input_entity(entity)
        )
        result = await client(
            GetForumTopicsRequest(
                channel=channel,
                q="",
                offset_date=None,
                offset_id=0,
                offset_topic=0,
                limit=100,
            )
        )
        return entity, channel, result.topics

    source, _, source_topics = await get_entity_and_topics(source_chat)
    destination, destination_channel, destination_topics = (
        await get_entity_and_topics(destination_chat)
    )

    if not getattr(source, "forum", False):
        raise RuntimeError("Source is not a Telegram forum.")
    if not getattr(destination, "forum", False):
        raise RuntimeError("Destination is not a Telegram forum.")

    existing = {
        topic.title.strip(): topic.id
        for topic in destination_topics
    }

    created = 0
    skipped = 0

    print(f"Source: {getattr(source, 'title', source_chat)}")
    print(f"Destination: {getattr(destination, 'title', destination_chat)}")

    for topic in source_topics:
        title = topic.title.strip()

        if topic.id == 1 or title.lower() == "general":
            print("PRESERVED: General")
            continue

        if title in existing:
            print(f"EXISTS: {title} (destination ID {existing[title]})")
            skipped += 1
            continue

        await client(
            CreateForumTopicRequest(
                channel=destination_channel,
                title=title,
                random_id=secrets.randbits(63),
            )
        )

        print(f"CREATED: {title}")
        created += 1

    print("\nTopic synchronization finished.")
    print(f"Created: {created}")
    print(f"Already existed: {skipped}")
    print("Existing destination topics were preserved.")




def _pick_credentials(phone):
    """Env vars (TG_API_ID, TG_API_HASH, TG_PHONE) win; otherwise resources/credentials.json."""
    env_id, env_hash = os.getenv("TG_API_ID"), os.getenv("TG_API_HASH")
    env_phone = phone or os.getenv("TG_PHONE")
    if env_id and env_hash and env_phone:
        from types import SimpleNamespace
        return SimpleNamespace(api_id=env_id, api_hash=env_hash, phone_number=env_phone)
    from source.model.Credentials import Credentials
    creds = Credentials.get_all()
    if not creds:
        sys.exit("No account found. Set TG_API_ID, TG_API_HASH and TG_PHONE (e.g. in .env), "
                 "or run `python main.py` once and add credentials.")
    if phone:
        for c in creds:
            if c.phone_number == phone:
                return c
        sys.exit(f"Account {phone} not found in resources/credentials.json")
    return creds[0]


def status_text(db_path=DEFAULT_DB, media_dir="media") -> str:
    """Progress from the local database. Needs no Telegram login."""
    if not os.path.exists(db_path):
        return "Nothing recorded yet (no database)."
    store = Store(db_path)
    try:
        out = [f"Messages sent so far: {store.count_sent()}"]
        points = store.checkpoints()
        for route_key, last_id in sorted(points.items()):
            out.append(f"  checkpoint {last_id}  failed {store.count_failed(route_key):<3} {route_key}")
        if not points:
            out.append("  no checkpoints yet")
        part = os.path.join(media_dir, "partial")
        files = [f for f in os.listdir(part) if f.endswith(".part")] if os.path.isdir(part) else []
        size = sum(os.path.getsize(os.path.join(part, f)) for f in files)
        out.append(f"Partial downloads: {len(files)} ({size // 2**20} MB)" if files else "Partial downloads: none")
        return "\n".join(out)
    finally:
        store.close()


def show_status(config_path=DEFAULT_CONFIG, db_path=DEFAULT_DB, media_dir="media"):
    print(status_text(db_path, media_dir))


def _load_raw(config_path: str) -> dict:
    cfgmod.load(config_path)  # raises the usual readable ConfigError for a missing or broken file
    with open(config_path, encoding="utf-8") as f:
        return json.load(f)


def _describe_run(raw: dict, mode: str, queue: bool, dry_run: bool, retry_failed: bool) -> str:
    names = ", ".join(str(r.get("name", "route")) for r in raw.get("routes", []))[:60]
    kind = "queue" if queue else "retry failed" if retry_failed else mode
    return f"{names} ({kind}{', dry run' if dry_run else ''})"


async def run_with_client(client, config_path=DEFAULT_CONFIG, mode="both", dry_run=False, retry_failed=False,
                          queue=False, raw=None, session=None, label=None):
    """Run once. Every run is a session; pass session=<id> to resume one with its saved settings and rules."""
    log = logging.getLogger("smartforward")
    store = Store(DEFAULT_DB)
    try:
        store.mark_stale()
        store.reset_stale_file_jobs()
        if session:
            row = store.find_session(session)
            if row is None:
                raise cfgmod.ConfigError(f"No session '{session}'. List them with --sessions.")
            if progress.effective_status(row) == "running":
                raise cfgmod.ConfigError(f"Session {row['id']} is still running.")
            mode, dry_run, queue, retry_failed = row["mode"], bool(row["dry_run"]), bool(row["queue"]), \
                bool(row["retry_failed"])
            raw, sid = json.loads(row["config"]), row["id"]
            store.update_session(sid, status="running", runs=row["runs"] + 1, ended=None, error=None,
                                 updated=time.time())
            log.info("Resuming session %s (run %d)", sid, row["runs"] + 1)
        else:
            raw = raw if raw is not None else _load_raw(config_path)
            sid = None
        app = cfgmod.parse(copy.deepcopy(raw))
        if sid is None:
            sid = store.new_session(label or _describe_run(raw, mode, queue, dry_run, retry_failed), mode, dry_run,
                                    queue, retry_failed, json.dumps(raw))
            log.info("Session %s started (resume later with --resume %s)", sid, sid)

        tracker = progress.Tracker(store, sid)
        progress.CURRENT["tracker"] = tracker

        async def heartbeat():
            while True:
                await asyncio.sleep(5)
                tracker.flush()

        beat = asyncio.create_task(heartbeat())
        status, error = "finished", None
        try:
            runners = await run_all(client, app, store, mode=mode, dry_run=dry_run, retry_failed=retry_failed,
                                    queue=queue, tracker=tracker)
            for r in runners:
                log.info("[%s] summary: %s", r.cfg.name, r.stats)
            problems = [f"{r.cfg.name}: {r.error}" for r in runners if r.error] + \
                       [f"{n}: {m}" for n, m in runners.skipped]
            if problems:
                status, error = "failed", "; ".join(problems)[:500]
                log.error("Finished with problems:\n  %s", "\n  ".join(problems))
            return runners
        except (asyncio.CancelledError, KeyboardInterrupt):
            status = "stopped"
            raise
        except Exception as e:
            status, error = "failed", f"{type(e).__name__}: {e}"
            raise
        finally:
            beat.cancel()
            await asyncio.gather(beat, return_exceptions=True)
            stats = [r.stats for r in tracker.runners]
            store.update_session(sid, status=status, ended=time.time(), updated=time.time(), error=error,
                                 sent=sum(s.get("sent", 0) for s in stats), failed=sum(s.get("failed", 0) for s in stats),
                                 skipped=sum(s.get("skipped", 0) for s in stats))
            log.info("Session %s %s. Resume with --resume %s", sid, status, sid)
            progress.CURRENT["tracker"] = None
    finally:
        store.close()


def init_rules(path: str) -> str:
    """Create the rules file from the example, never overwriting an existing one."""
    if os.path.exists(path):
        return f"{path} already exists - not touching it."
    example = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "rules.example.json")
    if not os.path.exists(example):
        return "rules.example.json was not found next to the program. Create the file by hand or use /rules in the bot."
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    shutil.copyfile(example, path)
    return f"Created {path}. Edit the chat ids and topic ids (or use /rules in the bot)."


def clean_spool_report(older_than=None, yes=False, media_dir=None) -> str:
    from source.utils.Constants import MEDIA_FOLDER_PATH
    files, size = spool.clean(media_dir or MEDIA_FOLDER_PATH, older_than, dry_run=not yes)
    scope = f"older than {older_than} days" if older_than is not None else "all"
    if not files:
        return "Nothing to delete."
    if yes:
        return f"Deleted {files} saved downloads ({progress.human_size(size)}), {scope}."
    return (f"Would delete {files} saved downloads ({progress.human_size(size)}), {scope}. Anything not yet uploaded "
            "would have to be downloaded again. Add --yes to delete.")


def _has_problems(runners) -> bool:
    return any(r.error for r in runners) or bool(getattr(runners, "skipped", ()))


def _log_crash(e: BaseException) -> None:
    """Write the full traceback to the log file only; the screen gets the plain explanation."""
    record = logging.LogRecord("smartforward", logging.ERROR, __file__, 0, "Unexpected error: %s", (e,),
                               (type(e), e, e.__traceback__))
    for handler in logging.getLogger("smartforward").handlers:
        if isinstance(handler, logging.FileHandler):
            handler.handle(record)


def progress_report(db_path=None) -> str:
    return _report(lambda store: progress.progress_text(store, progress.CURRENT["tracker"]), db_path)


def sessions_report(db_path=None) -> str:
    return _report(lambda store: progress.sessions_text(store), db_path)


def session_report(ident: str, db_path=None) -> str:
    return _report(lambda store: progress.session_text(store, ident), db_path)


def _report(make, db_path=None) -> str:
    db_path = db_path or DEFAULT_DB
    if not os.path.exists(db_path):
        return "Nothing recorded yet (no database)."
    store = Store(db_path)
    try:
        return make(store)
    except ValueError as e:  # an ambiguous session id
        return str(e)
    finally:
        store.close()


async def run_interactive(client):
    """Used from the classic menu (option 8)."""
    from InquirerPy import inquirer
    setup_logging()
    choice = await inquirer.select(message="Smart Forward mode:", choices=[
        {"name": "Backfill old history, then keep running live", "value": ("both", False)},
        {"name": "Backfill only", "value": ("backfill", False)},
        {"name": "Live only", "value": ("live", False)},
        {"name": "Dry run (backfill, send nothing)", "value": ("backfill", True)},
        {"name": "Retry failed items", "value": ("both", "retry")},
    ]).execute_async()
    mode, flag = choice
    try:
        await run_with_client(client, mode=mode, dry_run=(flag is True), retry_failed=(flag == "retry"))
    except cfgmod.ConfigError as e:
        print(f"Config error: {e}")


async def _amain(args):
    from telethon import TelegramClient
    from source.utils.Constants import SESSION_PREFIX_PATH, SESSION_FOLDER_PATH, MEDIA_FOLDER_PATH, RESOURCE_FILE_PATH
    for d in (SESSION_FOLDER_PATH, MEDIA_FOLDER_PATH, RESOURCE_FILE_PATH):
        os.makedirs(d, exist_ok=True)

    phone = args.phone
    if not phone and os.path.exists(args.config):
        try:
            phone = cfgmod.load(args.config).account
        except cfgmod.ConfigError:
            pass
    cred = _pick_credentials(phone)
    session_lock = lock.SessionLock(SESSION_PREFIX_PATH + cred.phone_number + ".lock")
    try:
        session_lock.acquire()  # two processes on one session give "wrong session ID" errors
    except lock.SessionBusy as e:
        sys.exit(str(e))
    lock.harden(SESSION_FOLDER_PATH, RESOURCE_FILE_PATH)
    client = TelegramClient(SESSION_PREFIX_PATH + cred.phone_number, int(cred.api_id), cred.api_hash)
    await client.connect()
    if not await client.is_user_authorized():
        if not sys.stdin.isatty():
            await client.disconnect()
            session_lock.release()
            sys.exit("Not logged in and no terminal available for the login code.\n"
                     "Run once interactively:  docker compose run --rm forwarder login   (or: python run.py --login)")
        await client.start(phone=cred.phone_number)  # asks for the code (and 2FA password)
    lock.harden(SESSION_FOLDER_PATH, RESOURCE_FILE_PATH)  # the session file exists by now
    try:
        if args.login:
            me = await client.get_me()
            print(f"Logged in as {me.first_name or ''} (@{me.username or '-'}). Session saved in {SESSION_FOLDER_PATH}/")
        elif args.list_chats:
            await list_chats(client)
        elif args.list_topics:
            await list_topics(client, args.list_topics)
        elif args.check:
            lines = await doctor.check(client, args.config)
            print(doctor.format_check(lines))
            if any(mark == doctor.BAD for mark, _ in lines):
                sys.exit(1)
        elif args.bot:
            from source.smartforward.bot import run_bot

            def job(**kw):
                return run_with_client(client, args.config, **kw)

            await run_bot(client, args.config, job, status_text)
        elif args.sync_topics:
            source_chat, destination_chat = args.sync_topics
            await sync_topics(client, source_chat, destination_chat)
        elif args.resume:
            return _has_problems(await run_with_client(client, args.config, session=args.resume))
        else:
            return _has_problems(await run_with_client(client, args.config, args.mode, args.dry_run,
                                                       args.retry_failed, args.queue))
    finally:
        await client.disconnect()
        session_lock.release()


def main(argv=None):
    p = argparse.ArgumentParser(description="Rules-based Telegram forwarder (topics, backfill, live, dedup).")
    p.add_argument("--config", default=DEFAULT_CONFIG, help="rules file (default: resources/rules.json)")
    p.add_argument("--mode", choices=["both", "backfill", "live"], default="both")
    p.add_argument("--dry-run", action="store_true", help="log what would be sent; send and record nothing")
    p.add_argument("--retry-failed", action="store_true", help="re-process items that failed earlier, then exit")
    p.add_argument("--queue", action="store_true",
                   help="scan all media first, then download and re-upload in source order")
    p.add_argument("--bot", action="store_true", help="control the forwarder from Telegram (needs BOT_TOKEN)")
    p.add_argument("--status", action="store_true", help="show progress and failed counts, then exit")
    p.add_argument("--progress", action="store_true", help="show what is downloading and uploading now, then exit")
    p.add_argument("--sessions", action="store_true", help="list recent runs (sessions) with their ids, then exit")
    p.add_argument("--session", metavar="ID", help="show the details of one session, then exit")
    p.add_argument("--resume", metavar="ID", help="continue a session with its saved settings and rules")
    p.add_argument("--spool", action="store_true", help="show saved downloads waiting for upload, then exit")
    p.add_argument("--clean-spool", action="store_true",
                   help="delete saved downloads (only lists what would go unless --yes is given)")
    p.add_argument("--older-than", type=int, metavar="DAYS", help="with --clean-spool: only items older than this")
    p.add_argument("--yes", action="store_true", help="with --clean-spool: really delete")
    p.add_argument("--init", action="store_true", help="create the rules file from the example, then exit")
    p.add_argument("--check", action="store_true",
                   help="test the rules file and every chat in it (needs login), then exit")
    p.add_argument("--phone", help="which saved account to use (default: first / 'account' in rules.json)")
    p.add_argument("--login", action="store_true", help="log in interactively, save the session and exit")
    p.add_argument("--list-chats", action="store_true", help="print chat ids and exit")
    p.add_argument("--list-topics", metavar="CHAT", help="print forum topic ids of a group and exit")
    p.add_argument(
    "--sync-topics",
    nargs=2,
    metavar=("SOURCE", "DESTINATION"),
    help="create missing destination forum topics using source topic titles only"
)
    p.add_argument("-v", "--verbose", action="store_true")
    args = p.parse_args(argv)
    if args.status:
        show_status(args.config)
        return
    if args.init:
        print(init_rules(args.config))
        return
    if args.spool or args.clean_spool:
        from source.utils.Constants import MEDIA_FOLDER_PATH
        print(spool.report(MEDIA_FOLDER_PATH) if args.spool else clean_spool_report(args.older_than, args.yes))
        return
    for flag, report in ((args.progress, progress_report), (args.sessions, sessions_report),
                         (args.session, lambda: session_report(args.session))):
        if flag:
            print(report())
            return
    setup_logging(args.verbose)
    import signal
    signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(KeyboardInterrupt()))  # docker stop => clean exit
    try:
        if asyncio.run(_amain(args)):
            sys.exit(1)  # the run ended with problems; they were printed above and are in the session
    except cfgmod.ConfigError as e:
        sys.exit(f"Config error: {e}")
    except KeyboardInterrupt:
        print("\nStopped. See your runs with: python run.py --sessions")
    except Exception as e:
        _log_crash(e)
        sys.exit(f"Error: {errors.explain(e)}\n(The technical details are in resources/smartforward.log.)")
