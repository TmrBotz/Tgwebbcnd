"""
Boot-time overrides.

The Pyrogram clients are created when Backend.pyrofork is imported, which is
before the async database connection exists. So credentials that were changed
from the admin panel are read here once, synchronously, and written onto the
Telegram config class before anything else uses them.

Only keys that were saved from the panel are present in the database; every
other value keeps coming from the environment.
"""
from Backend.helper import validators as v
from Backend.logger import LOGGER

DB_NAME = "projectS"

# settings key -> (Telegram attribute, validator)
BOOT_KEYS = {
    "bot_token": ("BOT_TOKEN", v.bot_token),
    "api_id": ("API_ID", v.api_id),
    "api_hash": ("API_HASH", v.api_hash),
    "multi_tokens": ("MULTI_TOKENS", v.bot_token_list),
}


def apply_boot_overrides(telegram) -> None:
    uri = telegram.DATABASE
    if not uri or not any(uri):
        return
    try:
        from pymongo import MongoClient

        client = MongoClient(uri, serverSelectionTimeoutMS=5000)
        try:
            doc = client[DB_NAME]["settings"].find_one({"_id": "global"}) or {}
        finally:
            client.close()
    except Exception as e:
        LOGGER.warning(f"Boot overrides skipped (database not reachable yet): {e}")
        return

    stored = doc.get("values") or {}
    applied = []
    for key, (attr, validate) in BOOT_KEYS.items():
        if key not in stored:
            continue
        try:
            setattr(telegram, attr, validate(stored[key]))
            applied.append(key)
        except ValueError as e:
            LOGGER.warning(f"Ignoring saved '{key}': {e}")
    if applied:
        LOGGER.info(f"Loaded from admin panel settings: {', '.join(applied)}")
