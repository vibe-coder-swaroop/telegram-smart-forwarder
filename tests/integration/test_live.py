"""Opt-in checks against real Telegram. They are skipped unless TG_LIVE_TEST=1.

    TG_LIVE_TEST=1 TG_API_ID=123 TG_API_HASH=abc TG_SESSION=sessions/session_+1555 TG_TEST_CHAT=me \\
        python -m pytest tests/integration -q

TG_TEST_CHAT is where a small random file is sent (default: Saved Messages). The test downloads it back through the
app's spool, compares checksums, refreshes the file reference, re-uploads it, confirms that the saved copy is removed
only afterwards, and deletes its test messages. Stop the forwarder and the bot first: two processes on one session
break it.
"""
import asyncio
import hashlib
import os

import pytest

from source.smartforward.sender import Sender

pytestmark = pytest.mark.skipif(os.getenv("TG_LIVE_TEST") != "1", reason="set TG_LIVE_TEST=1 to talk to Telegram")


def test_download_refresh_and_reupload_roundtrip(tmp_path):
    from telethon import TelegramClient

    async def go():
        client = TelegramClient(os.environ["TG_SESSION"], int(os.environ["TG_API_ID"]), os.environ["TG_API_HASH"])
        await client.connect()
        assert await client.is_user_authorized(), "log in first: python run.py --login"
        chat = os.getenv("TG_TEST_CHAT", "me")
        blob = os.urandom(3 * 1024 * 1024)
        probe = tmp_path / "probe.bin"
        probe.write_bytes(blob)
        original = await client.send_file(chat, str(probe), force_document=True, caption="smart-forwarder live test")
        cleanup = [original.id]
        try:
            sender = Sender(client, str(tmp_path / "media"))
            message = await client.get_messages(chat, ids=original.id)
            path = await sender._spooled(message, retries=1)
            assert hashlib.sha256(open(path, "rb").read()).hexdigest() == hashlib.sha256(blob).hexdigest()
            await sender._refresh(message)  # a fresh file reference
            sent = await sender.send_media([message], chat, ["live test copy"], None, "reupload", 1, 0, False)
            cleanup += [s.id for s in sent]
            assert sent and all(s.id for s in sent)
            assert not os.path.exists(sender._spool_dir(message))  # removed only after the upload was confirmed
        finally:
            await client.delete_messages(chat, cleanup)
            await client.disconnect()

    asyncio.run(go())
