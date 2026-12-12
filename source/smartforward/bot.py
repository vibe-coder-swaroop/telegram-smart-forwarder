"""Control the forwarder from Telegram through a bot (python run.py --bot)."""
import asyncio
import logging
import os
from typing import Awaitable, Callable, Iterable, Optional, Union

from source.smartforward.rules_editor import RulesEditor
from source.smartforward.wizard import MENU_ROWS, Screen, Wizard

log = logging.getLogger("smartforward")

HELP = """Forwarder controls
/menu - buttons for everything below
/new - start a new forward step by step
/rules - edit the rules with buttons
/status - progress and current job
/run [backfill|live|both] [dry] - start forwarding
/queue [dry] - scan all media, then download and upload in order
/retry - retry failed items
/stop - stop the current job
/logs - last log lines
/help - this message

Only one job runs at a time. A stopped job continues where it left off when started again."""


COMMANDS = {"start", "menu", "help", "new", "rules", "status", "logs", "stop", "run", "queue", "retry"}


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


class Controller:
    """Chat commands -> jobs. Telegram-free so it can be tested."""

    def __init__(self, admin_ids: Iterable[int], job: Callable[..., Awaitable],
                 status_text: Callable[[], str], notify: Callable[[str], Awaitable] = None,
                 logs: Callable[[], str] = log_tail, wizard: Optional[Wizard] = None,
                 editor: Optional[RulesEditor] = None):
        self.admin_ids = set(admin_ids)
        self.job, self.status_text, self.logs = job, status_text, logs
        self.notify = notify or self._silent
        self.wizard = wizard
        self.editor = editor
        self.task: Optional[asyncio.Task] = None
        self.label = ""

    @staticmethod
    async def _silent(text: str):
        pass

    @property
    def running(self) -> bool:
        return self.task is not None and not self.task.done()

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
                return Screen(self._launch(launch["label"], **launch["kwargs"]), MENU_ROWS)
            return screen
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

    def _launch(self, label: str, **kwargs) -> str:
        if self.running:
            return f"Already running: {self.label}. Send /stop first."
        self.label = label
        self.task = asyncio.create_task(self._run(label, kwargs))
        # a job stopped before it started never reaches the except block in _run
        self.task.add_done_callback(
            lambda t: asyncio.ensure_future(self.notify(f"Stopped: {label}")) if t.cancelled() else None)
        return f"Started: {label}"

    async def _run(self, label: str, kwargs: dict):
        try:
            runners = await self.job(**kwargs)
            lines = [f"{r.cfg.name}: {r.stats}" for r in runners or []]
            await self.notify(f"Finished: {label}\n" + "\n".join(lines))
        except asyncio.CancelledError:
            await self.notify(f"Stopped: {label}")
        except Exception as e:  # tell the admin instead of dying silently
            log.exception("Bot job failed")
            await self.notify(f"Failed: {label}\n{type(e).__name__}: {e}")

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


async def _list_topics(client, chat_id: int) -> list:
    from telethon import utils
    from telethon.tl.functions.channels import GetForumTopicsRequest

    entity = await client.get_entity(chat_id)
    res = await client(GetForumTopicsRequest(channel=utils.get_input_channel(await client.get_input_entity(entity)),
                                             q="", offset_date=None, offset_id=0, offset_topic=0, limit=100))
    return [(t.id, getattr(t, "title", "") or str(t.id)) for t in res.topics]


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

    wizard = Wizard(lambda: _list_chats(client), lambda chat_id: _list_topics(client, chat_id))
    editor = RulesEditor(config_path, lambda: _list_chats(client), lambda ref: _list_topics(client, ref))
    ctrl = Controller(admins, lambda **kw: run_job(**kw), status_text, notify, wizard=wizard, editor=editor)

    def markup(screen):
        from telethon import Button
        return [[Button.inline(label, data.encode()) for label, data in row] for row in screen.rows] or None

    @bot.on(events.NewMessage(incoming=True))
    async def on_message(event):
        if not event.is_private:
            return
        reply = await ctrl.handle(event.sender_id, event.raw_text or "")
        if isinstance(reply, Screen):
            await event.respond(reply.text[:4000], buttons=markup(reply))
        elif reply:
            await event.reply(reply[:4000])

    @bot.on(events.CallbackQuery)
    async def on_button(event):
        screen = await ctrl.handle_callback(event.sender_id, (event.data or b"").decode())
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
                ("rules", "edit the rules with buttons"),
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
