"""Control the forwarder from Telegram through a bot (python run.py --bot)."""
import asyncio
import contextlib
import io
import logging
import os
from typing import Awaitable, Callable, Iterable, Optional, Union

from source.smartforward import chatref, doctor
from source.smartforward.errors import explain
from source.smartforward.progress import human_size
from source.smartforward.rules_editor import RulesEditor
from source.smartforward.wizard import MENU_ROWS, Screen, Wizard

log = logging.getLogger("smartforward")

HELP = """Forwarder controls
/menu - buttons for everything below
/new - start a new forward step by step
/rules - edit the rules with buttons
/run [backfill|live|both] [dry] - start forwarding
/queue [dry] - scan all media, then download and upload in order
/retry - retry failed items
/stop - stop the current job
Progress and sessions
/progress - every file downloading or uploading now
/sessions - recent runs with their ids
/session <id> - details of one run
/resume <id> - continue a run where it stopped
/status - totals, checkpoints, failed counts
Tools
/chats [text] - list your chats with ids
/topics <chat> - list a forum's topics
/synctopics [source destination] - create missing forum topics
/whoami - the logged-in account
/verbose [on|off] - detailed logging
/check - test the rules file and every chat in it
/spool - saved downloads waiting to be uploaded
/cleanspool [days] - delete saved downloads (asks first)
/logs - last log lines

Only one job runs at a time. A stopped job continues where it left off when started again."""


COMMANDS = {"start", "menu", "help", "new", "rules", "status", "logs", "stop", "run", "queue", "retry", "progress",
            "sessions", "session", "resume", "chats", "topics", "synctopics", "whoami", "verbose", "login", "spool",
            "cleanspool", "check"}
LOGIN_TEXT = ("Login cannot be done from the bot. Telegram blocks login codes that are sent through chats, and the "
              "bot only starts after you are logged in. Run `python run.py --login` once on the machine (Docker: "
              "`docker compose run --rm forwarder login`); the session is then saved. /whoami shows the account.")
PROGRESS_ROWS = [[("🔄 Refresh", "progress"), ("⏹ Stop", "stop")], [("🗂 Sessions", "sessions"), ("🏠 Menu", "menu")]]



def parse_admin_ids(value: Optional[str]) -> set:
    ids = set()
    for part in (value or "").replace(";", ",").split(","):
        part = part.strip()
        if part.lstrip("-").isdigit():
            ids.add(int(part))
    return ids


def log_tail(path: str = "resources/smartforward.log", lines: int = 15, limit: int = 3500) -> str:
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            text = "".join(f.readlines()[-lines:])
    except OSError:
        return "No log yet."
    return text[-limit:] or "No log yet."


async def _capture(fn, *args) -> str:
    """Run one of the CLI's own printing functions and return what it printed."""
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        await fn(*args)
    return buf.getvalue().strip() or "(nothing)"


class BotApi:
    """Everything the CLI offers, as functions the bot can call. It reuses the CLI code, so both behave alike."""

    def __init__(self, client, db_path: str, config_path: str = "", media_dir: str = "media"):
        self.client, self.db_path, self.config_path, self.media_dir = client, db_path, config_path, media_dir

    def spool(self) -> str:
        from source.smartforward import spool
        return spool.report(self.media_dir)

    async def check(self) -> str:
        return doctor.format_check(await doctor.check(self.client, self.config_path))

    def clean_preview(self, days=None):
        from source.smartforward import spool
        return spool.clean(self.media_dir, days, dry_run=True)

    def clean(self, days=None):
        from source.smartforward import spool
        return spool.clean(self.media_dir, days, dry_run=False)

    def progress(self) -> str:
        from source.smartforward import cli
        return cli.progress_report(self.db_path)

    def _with_store(self, make):
        from source.smartforward.store import Store
        if not os.path.exists(self.db_path):
            return None
        store = Store(self.db_path)
        try:
            return make(store)
        finally:
            store.close()

    def sessions(self):
        """(text, [(button label, session id)])"""
        from source.smartforward import progress

        def make(store):
            rows = store.list_sessions(8)
            buttons = [(f"{progress.effective_status(r)} · {r['id']} · {r['label'][:24]}", r["id"]) for r in rows]
            return progress.sessions_text(store), buttons

        return self._with_store(make) or ("No sessions yet. Every run creates one.", [])

    def session(self, ident: str):
        """(text, resumable id or None)"""
        from source.smartforward import progress

        def make(store):
            try:
                row = store.find_session(ident)
            except ValueError as e:
                return str(e), None
            if row is None:
                return f"No session '{ident}'.", None
            ok = progress.effective_status(row) != "running"
            return progress.session_text(store, row["id"]), row["id"] if ok else None

        return self._with_store(make) or ("No sessions yet.", None)

    def resolve(self, ident: str):
        """(session id, error message)"""
        text, sid = self.session(ident) if ident else ("Usage: /resume <session id>", None)
        return (sid, "") if sid else (None, text if "still" not in text else "That session is still running.")

    async def chats(self, query: str = "") -> str:
        from source.smartforward import cli
        lines = (await _capture(cli.list_chats, self.client)).split("\n")
        if query:
            lines = [l for l in lines if query.lower() in l.lower()]
        more = f"\n… and {len(lines) - 50} more. Add text to narrow it down." if len(lines) > 50 else ""
        return "\n".join(lines[:50]) + more if lines else "No chats match."

    async def topics(self, chat: str) -> str:
        from source.smartforward import cli
        return await _capture(cli.list_topics, self.client, chat)

    async def sync(self, src, dst) -> str:
        from source.smartforward import cli
        return await _capture(cli.sync_topics, self.client, src, dst)

    async def whoami(self) -> str:
        me = await self.client.get_me()
        return f"Logged in as {me.first_name or ''} (@{me.username or '-'})"

    def verbose(self, on: Optional[bool]) -> str:
        logger = logging.getLogger("smartforward")
        if on is not None:
            logger.setLevel(logging.DEBUG if on else logging.INFO)
        return f"Detailed logging is {'on' if logger.level == logging.DEBUG else 'off'}."


class Controller:
    """Chat commands -> jobs. Telegram-free so it can be tested."""

    def __init__(self, admin_ids: Iterable[int], job: Callable[..., Awaitable],
                 status_text: Callable[[], str], notify: Callable[[str], Awaitable] = None,
                 logs: Callable[[], str] = log_tail, wizard: Optional[Wizard] = None,
                 editor: Optional[RulesEditor] = None, api=None):
        self.admin_ids = set(admin_ids)
        self.job, self.status_text, self.logs = job, status_text, logs
        self.notify = notify or self._silent
        self.wizard = wizard
        self.editor = editor
        self.api = api
        self.task: Optional[asyncio.Task] = None
        self.label = ""

    @staticmethod
    async def _silent(text: str):
        pass

    @property
    def running(self) -> bool:
        return self.task is not None and not self.task.done()

    async def _check(self) -> Screen:
        if not self.api:
            return Screen("Not available.", MENU_ROWS)
        return Screen(await self._safe(self.api.check), MENU_ROWS)

    def _spool_screen(self) -> Screen:
        if not self.api:
            return Screen("Not available.", MENU_ROWS)
        return Screen(self.api.spool(), [[("🧹 Clean up…", "cs:all")], [("🏠 Menu", "menu")]])

    @staticmethod
    def _days(arg: str):
        """None for all, a number of days, or ValueError."""
        return None if arg in ("", "all") else int(arg)

    def _clean_ask(self, arg: str) -> Screen:
        if not self.api:
            return Screen("Not available.", MENU_ROWS)
        try:
            days = self._days(arg)
        except ValueError:
            return Screen("Usage: /cleanspool [days]", MENU_ROWS)
        files, size = self.api.clean_preview(days)
        if not files:
            return Screen("Nothing to delete.", MENU_ROWS)
        scope = f"older than {days} days" if days is not None else "all of them"
        return Screen(f"Delete {files} saved downloads ({human_size(size)}), {scope}?\n"
                      "Anything not yet uploaded will have to be downloaded again.",
                      [[("🗑 Yes, delete", f"cy:{arg or 'all'}"), ("No", "spool")]])

    def _clean_do(self, arg: str) -> Screen:
        if not self.api:
            return Screen("Not available.", MENU_ROWS)
        files, size = self.api.clean(self._days(arg))
        return Screen(f"Deleted {files} saved downloads ({human_size(size)}).", MENU_ROWS)

    def _progress_screen(self) -> Screen:
        return Screen(self.api.progress() if self.api else "Not available.", PROGRESS_ROWS)

    def _sessions_screen(self) -> Screen:
        if not self.api:
            return Screen("Not available.", MENU_ROWS)
        text, buttons = self.api.sessions()
        return Screen(text + ("\n\nPress one for details or to resume it." if buttons else ""),
                      [[(label[:60], f"s:{sid}")] for label, sid in buttons] + [[("🏠 Menu", "menu")]])

    def _session_screen(self, ident: str) -> Screen:
        if not self.api:
            return Screen("Not available.", MENU_ROWS)
        text, sid = self.api.session(ident)
        rows = ([[("▶ Resume this session", f"sr:{sid}")]] if sid else []) + [[("🗂 Sessions", "sessions"), ("🏠 Menu", "menu")]]
        return Screen(text, rows)

    def _resume(self, ident: str) -> str:
        if not self.api:
            return "Not available."
        sid, error = self.api.resolve(ident)
        return self._launch(f"resume {sid}", session=sid) if sid else error

    async def _safe(self, fn, *args) -> str:
        try:
            return await fn(*args)
        except Exception as e:
            return f"Failed: {explain(e)}"

    def _status(self) -> str:
        job = f"Running: {self.label}" if self.running else "No job running."
        return f"{job}\n\n{self.status_text()}"

    def _stop(self) -> str:
        if not self.running:
            return "No job is running."
        self.task.cancel()
        return "Stopping. It continues from here next time you start it."

    async def handle_callback(self, sender_id: int, data: str) -> Optional[Screen]:
        """A button press. None for strangers."""
        if sender_id not in self.admin_ids:
            return None
        if data == "menu":
            return Screen("What do you want to do?", MENU_ROWS)
        if data.startswith("r:"):
            if not self.editor:
                return Screen("The rules editor is not available.", MENU_ROWS)
            return await self.editor.callback(sender_id, data[2:])
        if data.startswith("w:") or data == "new":
            if not self.wizard:
                return Screen("The step-by-step menu is not available.", MENU_ROWS)
            if data == "new":
                return await self.wizard.start(sender_id)
            screen, launch = await self.wizard.callback(sender_id, data[2:])
            if launch:
                if launch.get("action") == "sync":
                    started = self._launch(launch["label"], _job=self.api.sync, **launch["args"]) if self.api \
                        else "Not available."
                else:
                    started = self._launch(launch["label"], **launch["kwargs"])
                return Screen(started, MENU_ROWS)
            return screen
        if data == "sync":
            return await self.wizard.start_sync(sender_id) if self.wizard else Screen("Not available.", MENU_ROWS)
        if data == "check":
            return await self._check()
        if data == "spool":
            return self._spool_screen()
        if data.startswith("cs:"):
            return self._clean_ask(data[3:])
        if data.startswith("cy:"):
            return self._clean_do(data[3:])
        if data == "progress":
            return self._progress_screen()
        if data == "sessions":
            return self._sessions_screen()
        if data.startswith("s:"):
            return self._session_screen(data[2:])
        if data.startswith("sr:"):
            return Screen(self._resume(data[3:]), MENU_ROWS)
        if data == "status":
            return Screen(self._status(), MENU_ROWS)
        if data == "logs":
            return Screen(self.logs(), MENU_ROWS)
        if data == "stop":
            return Screen(self._stop(), MENU_ROWS)
        if data == "run":
            return Screen(self._launch("run saved rules", mode="both"), MENU_ROWS)
        if data == "retry":
            return Screen(self._launch("retry failed", mode="backfill", retry_failed=True), MENU_ROWS)
        return Screen("Unknown button.", MENU_ROWS)

    async def handle(self, sender_id: int, text: str) -> Union[str, Screen, None]:
        """Return the reply (text or a menu screen), or None to stay silent."""
        if sender_id not in self.admin_ids:
            return None
        command = text.split()[0][1:].split("@")[0].lower() if text.startswith("/") and text.split() else ""
        if self.editor and self.editor.prompting(sender_id) and command not in COMMANDS:
            return await self.editor.text(sender_id, text)  # a value typed for a setting
        if not text.startswith("/"):
            if self.wizard and self.wizard.searching(sender_id):
                return await self.wizard.text(sender_id, text)
            return None
        words = text.split()
        cmd, args = words[0][1:].split("@")[0].lower(), [w.lower() for w in words[1:]]
        dry = "dry" in args

        if cmd == "help":
            return HELP
        if cmd in ("start", "menu"):
            return Screen("What do you want to do?", MENU_ROWS)
        raw_args = words[1:]
        if cmd == "check":
            return await self._check()
        if cmd == "spool":
            return self._spool_screen()
        if cmd == "cleanspool":
            return self._clean_ask(raw_args[0].lower() if raw_args else "all")
        if cmd == "progress":
            return self._progress_screen()
        if cmd == "sessions":
            return self._sessions_screen()
        if cmd == "session":
            return self._session_screen(raw_args[0]) if raw_args else "Usage: /session <id>"
        if cmd == "resume":
            return self._resume(raw_args[0] if raw_args else "")
        if cmd == "login":
            return LOGIN_TEXT
        if cmd in ("chats", "topics", "synctopics", "whoami", "verbose") and not self.api:
            return "Not available."
        if cmd == "chats":
            return await self._safe(self.api.chats, " ".join(raw_args))
        if cmd == "topics":
            return await self._safe(self.api.topics, raw_args[0]) if raw_args else "Usage: /topics <chat id or @name>"
        if cmd == "whoami":
            return await self._safe(self.api.whoami)
        if cmd == "verbose":
            return self.api.verbose({"on": True, "off": False}.get(raw_args[0].lower()) if raw_args else None)
        if cmd == "synctopics":
            if len(raw_args) >= 2:
                return self._launch(f"sync topics {raw_args[0]} -> {raw_args[1]}", _job=self.api.sync,
                                    src=raw_args[0], dst=raw_args[1])
            return await self.handle_callback(sender_id, "sync") if self.wizard else "Not available."
        if cmd == "rules":
            return await self.handle_callback(sender_id, "r:home") if self.editor else "Not available."
        if cmd == "new":
            return await self.handle_callback(sender_id, "new") if self.wizard else "Not available."
        if cmd == "status":
            return self._status()
        if cmd == "logs":
            return self.logs()
        if cmd == "stop":
            return self._stop()
        if cmd == "run":
            mode = next((a for a in args if a in ("backfill", "live", "both")), "both")
            return self._launch(f"run {mode}{' (dry run)' if dry else ''}", mode=mode, dry_run=dry)
        if cmd == "queue":
            return self._launch(f"queue{' (dry run)' if dry else ''}", mode="backfill", dry_run=dry, queue=True)
        if cmd == "retry":
            return self._launch("retry failed", mode="backfill", retry_failed=True)
        return "Unknown command. Send /help."

    def _launch(self, label: str, _job=None, **kwargs) -> str:
        if self.running:
            return f"Already running: {self.label}. Send /stop first."
        self.label = label
        self.task = asyncio.create_task(self._run(label, kwargs, _job))
        # a job stopped before it started never reaches the except block in _run
        self.task.add_done_callback(
            lambda t: asyncio.ensure_future(self.notify(f"Stopped: {label}")) if t.cancelled() else None)
        return f"Started: {label}"

    async def _run(self, label: str, kwargs: dict, job=None):
        try:
            result = await (job or self.job)(**kwargs)
            if isinstance(result, str):
                lines, problems = [result], False
            else:
                lines = [f"{r.cfg.name}: {r.stats}" + (f"\n   ⚠ {r.error}" if getattr(r, "error", None) else "")
                         for r in result or []]
                lines += [f"⚠ Skipped {n}: {m}" for n, m in getattr(result, "skipped", ())]
                problems = any(getattr(r, "error", None) for r in result or []) or bool(getattr(result, "skipped", ()))
            await self.notify(f"{'Finished with problems' if problems else 'Finished'}: {label}\n" + "\n".join(lines))
        except asyncio.CancelledError:
            await self.notify(f"Stopped: {label}")
        except Exception as e:  # tell the admin instead of dying silently
            log.exception("Bot job failed")
            await self.notify(f"Failed: {label}\n{explain(e)}")

    async def shutdown(self):
        if self.running:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)


async def _list_chats(client) -> list:
    out = []
    async for d in client.iter_dialogs():
        if d.is_user:
            continue
        e = d.entity
        out.append({"id": d.id, "title": d.name or str(d.id), "forum": bool(getattr(e, "forum", False)),
                    "kind": "channel" if d.is_channel and not d.is_group else "group",
                    "protected": bool(getattr(e, "noforwards", False))})
    return out


async def _list_topics(client, chat) -> list:
    entity = await chatref.resolve_chat(client, chat)
    return await chatref.forum_topics(client, entity)


async def _lookup_chat(client, text: str) -> dict:
    return chatref.describe_entity(await chatref.resolve_chat(client, text))


async def run_bot(client, config_path: str, run_job, status_text):
    """Connect the bot account and answer admin commands until stopped."""
    from telethon import TelegramClient, events
    from source.utils.Constants import SESSION_FOLDER_PATH

    token, admins = os.getenv("BOT_TOKEN"), parse_admin_ids(os.getenv("BOT_ADMIN_IDS"))
    if not token or not admins:
        raise SystemExit("Set BOT_TOKEN (from @BotFather) and BOT_ADMIN_IDS (your numeric Telegram id, "
                         "comma separated) in .env first.")
    bot = TelegramClient(os.path.join(SESSION_FOLDER_PATH, "bot"), client.api_id, client.api_hash)
    await bot.start(bot_token=token)
    bot.parse_mode = None  # chat names and log lines often contain _ and *

    async def notify(text: str):
        for admin in admins:
            try:
                await bot.send_message(admin, text[:4000])
            except Exception as e:
                log.warning("Could not message admin %s: %s", admin, e)

    wizard = Wizard(lambda: _list_chats(client), lambda chat_id: _list_topics(client, chat_id),
                    lambda text: _lookup_chat(client, text))
    editor = RulesEditor(config_path, lambda: _list_chats(client), lambda ref: _list_topics(client, ref))
    from source.smartforward.cli import DEFAULT_DB
    api = BotApi(client, DEFAULT_DB, config_path)
    ctrl = Controller(admins, lambda **kw: run_job(**kw), status_text, notify, wizard=wizard, editor=editor, api=api)

    def markup(screen):
        from telethon import Button
        return [[Button.inline(label, data.encode()) for label, data in row] for row in screen.rows] or None

    async def fail(event, e):
        log.exception("Bot handler failed")
        if event.sender_id in admins:
            try:
                await event.respond(f"⚠ {explain(e)}"[:4000])
            except Exception:
                pass

    @bot.on(events.NewMessage(incoming=True))
    async def on_message(event):
        if not event.is_private:
            return
        try:
            reply = await ctrl.handle(event.sender_id, event.raw_text or "")
            if isinstance(reply, Screen):
                await event.respond(reply.text[:4000], buttons=markup(reply))
            elif reply:
                await event.reply(reply[:4000])
        except Exception as e:
            await fail(event, e)

    @bot.on(events.CallbackQuery)
    async def on_button(event):
        try:
            screen = await ctrl.handle_callback(event.sender_id, (event.data or b"").decode())
        except Exception as e:
            await fail(event, e)
            screen = None
        if screen is not None:
            try:
                await event.edit(screen.text[:4000], buttons=markup(screen))
            except Exception as e:  # e.g. the message did not change
                log.debug("Could not edit message: %s", e)
        await event.answer()

    try:
        from telethon.tl.functions.bots import SetBotCommandsRequest
        from telethon.tl.types import BotCommand, BotCommandScopeDefault
        await bot(SetBotCommandsRequest(scope=BotCommandScopeDefault(), lang_code="", commands=[
            BotCommand(c, d) for c, d in (
                ("menu", "buttons for everything"), ("new", "start a new forward step by step"),
                ("rules", "edit the rules with buttons"), ("progress", "files downloading and uploading now"),
                ("sessions", "recent runs and their ids"), ("resume", "continue a run: /resume <id>"),
                ("chats", "list your chats"), ("synctopics", "create missing forum topics"),
                ("spool", "saved downloads waiting to upload"), ("check", "test the rules and every chat in them"),
                ("status", "progress and current job"), ("run", "start forwarding"),
                ("queue", "scan, then download and upload in order"), ("retry", "retry failed items"),
                ("stop", "stop the current job"), ("logs", "last log lines"), ("help", "list commands"))]))
    except Exception as e:  # the menu is optional
        log.debug("Could not set bot commands: %s", e)

    log.info("Bot online. Admins: %s", sorted(admins))
    await notify("Bot online. Send /help.")
    try:
        await bot.run_until_disconnected()
    finally:
        await ctrl.shutdown()
        await bot.disconnect()
