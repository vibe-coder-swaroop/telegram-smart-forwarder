from typing import Optional, List

from telethon import TelegramClient
from telethon.tl.custom import Message

from source.smartforward.sender import Sender
from source.smartforward.tele_utils import is_protected, media_type_of
from source.utils.Constants import MEDIA_FOLDER_PATH

RETRIES = 3


class MessageForwardService:
    """Service for handling message forwarding and sending operations."""

    def __init__(self, client: TelegramClient):
        self.client = client
        self.sender = Sender(client, MEDIA_FOLDER_PATH)

    @staticmethod
    async def _check_allowed(message: Message) -> None:
        if is_protected(message, await message.get_chat()):
            raise RuntimeError(f"Message {message.id} is protected content; not copying.")

    async def forward_message(self, destination_id: int, message: Message,
                              reply_to: Optional[int] = None) -> Optional[Message]:
        await self._check_allowed(message)

        if message.forward is not None:
            return await self.client.forward_messages(destination_id, message)

        kind = media_type_of(message)
        if kind is None:
            return None
        if kind == "text":
            sent = await self.sender.send_text(destination_id, message.text, reply_to, RETRIES)
        else:
            sent = await self.sender.send_media([message], destination_id, [message.text or ""], reply_to,
                                                "auto", RETRIES, message.chat_id, False)
        return sent[0]

    async def forward_album(self, destination_id: int, messages: List[Message],
                            reply_to: Optional[int] = None) -> List[Message]:
        for message in messages:
            await self._check_allowed(message)
        return await self.sender.send_media(list(messages), destination_id, [m.text or "" for m in messages],
                                            reply_to, "auto", RETRIES, messages[0].chat_id, False)
