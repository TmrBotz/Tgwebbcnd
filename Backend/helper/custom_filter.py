from pyrogram.filters import create
from Backend.helper.settings import settings

class CustomFilters:

    @staticmethod
    async def owner_filter(client, message):
        user = message.from_user or message.sender_chat
        uid = user.id
        return uid == settings.owner_id

    owner = create(owner_filter)