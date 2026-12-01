from pyrogram import Client
from pyrogram.types import ChatJoinRequest

from Backend.helper import fsub
from Backend.helper.settings import settings
from Backend.logger import LOGGER
from Backend.pyrofork import StreamBot


@StreamBot.on_chat_join_request()
async def remember_join_request(client: Client, request: ChatJoinRequest):
    """Request-mode force-subscribe: remember who asked to join a configured channel."""
    try:
        if any(c["chat_id"] == request.chat.id for c in settings.get("fsub_channels")):
            await fsub.record_join_request(request.from_user.id, request.chat.id)
    except Exception as e:
        LOGGER.error(f"Could not store join request: {e}")
