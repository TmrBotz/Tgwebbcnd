"""
Force-subscribe helpers.

Two modes per channel:
  normal  - the user must be a member of the channel
  request - the channel's invite link needs admin approval. A user who has sent
            a join request counts as joined (the bot records requests it
            receives, see plugins/join_requests.py).

The bot has to be an admin of every force-subscribe channel.
"""
import re
from asyncio import gather
from datetime import datetime
from typing import List, Optional

from pyrogram import Client, enums
from pyrogram.errors import UserNotParticipant
from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from Backend import db
from Backend.helper.settings import settings
from Backend.logger import LOGGER

_MEMBER = (
    enums.ChatMemberStatus.OWNER,
    enums.ChatMemberStatus.ADMINISTRATOR,
    enums.ChatMemberStatus.MEMBER,
)


def active_channels() -> List[dict]:
    return [c for c in settings.get("fsub_channels") if c.get("enabled", True)]


# ----------------------------------------------------------------------
# join requests
# ----------------------------------------------------------------------
async def record_join_request(user_id: int, chat_id: int) -> None:
    if db.join_requests is None:
        return
    await db.join_requests.update_one(
        {"user_id": user_id, "chat_id": chat_id},
        {"$set": {"at": datetime.utcnow()}},
        upsert=True,
    )


async def has_join_request(user_id: int, chat_id: int) -> bool:
    if db.join_requests is None:
        return False
    return await db.join_requests.find_one({"user_id": user_id, "chat_id": chat_id}) is not None


async def count_join_requests(chat_id: int) -> int:
    if db.join_requests is None:
        return 0
    return await db.join_requests.count_documents({"chat_id": chat_id})


# ----------------------------------------------------------------------
# membership
# ----------------------------------------------------------------------
async def is_joined(client: Client, user_id: int, chat_id: int, fail_open: bool = False) -> bool:
    """
    True when the user is a member, or has a pending join request.
    fail_open: what to answer when Telegram cannot tell us (bot not admin, channel
    gone...). The bot flow uses True so one broken channel never locks everybody out.
    """
    try:
        member = await client.get_chat_member(chat_id, user_id)
        if member.status in _MEMBER:
            return True
        if member.status == enums.ChatMemberStatus.RESTRICTED:
            return bool(getattr(member, "is_member", True))
        return False  # left or banned
    except UserNotParticipant:
        return await has_join_request(user_id, chat_id)
    except Exception as e:
        LOGGER.warning(f"Force-sub check failed for {chat_id}: {e}")
        return fail_open


async def missing_channels(client: Client, user_id: int) -> List[dict]:
    channels = active_channels()
    if not channels:
        return []
    results = await gather(*(is_joined(client, user_id, c["chat_id"], fail_open=True) for c in channels))
    return [c for c, ok in zip(channels, results) if not ok]


def join_keyboard(missing: List[dict], retry_url: Optional[str]) -> InlineKeyboardMarkup:
    rows, row = [], []
    for ch in missing:
        if not ch.get("invite_link"):
            continue
        prefix = "📨 Request " if ch["mode"] == "request" else "📢 Join "
        row.append(InlineKeyboardButton(prefix + ch["title"][:24], url=ch["invite_link"]))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    if retry_url:
        rows.append([InlineKeyboardButton("🔄 Try Again", url=retry_url)])
    return InlineKeyboardMarkup(rows)


# ----------------------------------------------------------------------
# used by the admin panel
# ----------------------------------------------------------------------
async def make_invite_link(client: Client, chat, mode: str) -> str:
    if mode == "normal" and getattr(chat, "username", None):
        return f"https://t.me/{chat.username}"
    try:
        link = await client.create_chat_invite_link(
            chat.id,
            name="Force-sub (request)" if mode == "request" else "Force-sub",
            creates_join_request=(mode == "request"),
        )
    except Exception as e:
        raise ValueError(f"Could not create an invite link - give the bot the 'Invite users' right ({e})") from None
    return link.invite_link


async def prepare_channel(client: Client, ref: str, mode: str, custom_link: Optional[str] = None) -> dict:
    """Resolve a channel (id, @username or t.me link), check the bot is admin, build its entry."""
    ref = (ref or "").strip()
    if not ref:
        raise ValueError("Enter a channel id, @username or t.me link")
    target = int(ref) if re.fullmatch(r"-?\d+", ref) else ref
    try:
        chat = await client.get_chat(target)
    except Exception as e:
        raise ValueError(f"Telegram could not find that channel - add the bot to it first ({e})") from None
    if chat.type not in (enums.ChatType.CHANNEL, enums.ChatType.SUPERGROUP):
        raise ValueError("Only channels and supergroups can be used")
    try:
        me = await client.get_chat_member(chat.id, "me")
    except Exception:
        raise ValueError("The bot is not in this channel - add it as an admin first") from None
    if me.status not in (enums.ChatMemberStatus.ADMINISTRATOR, enums.ChatMemberStatus.OWNER):
        raise ValueError("Make the bot an admin of this channel first")

    link = (custom_link or "").strip() or await make_invite_link(client, chat, mode)
    return {
        "chat_id": chat.id,
        "title": chat.title or str(chat.id),
        "username": getattr(chat, "username", None),
        "mode": mode,
        "invite_link": link,
        "enabled": True,
        "custom_link": bool((custom_link or "").strip()),
    }
