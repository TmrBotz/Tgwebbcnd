"""
Runtime settings that the admin panel can change without a restart.

* Stored in MongoDB: collection `settings`, document _id="global", field `values`.
* Only keys that were changed from the panel are stored. Everything else keeps
  coming from the environment (config.py), so editing the env still works.
* Reads are served from memory, so using a setting in a hot path is free.
* Keys marked `restart` (bot token, API id/hash, extra bots) are saved here but
  are read once at startup (see boot.py), so they need a restart to take effect.
"""
import asyncio
from copy import deepcopy
from datetime import datetime
from typing import Any, Dict, List, Optional

from Backend.config import Telegram
from Backend.helper import validators as v
from Backend.helper.titles import Collection, build_collections, parse_collection_rules
from Backend.logger import LOGGER

DOC_ID = "global"
FSUB_MODES = ("normal", "request")


# ----------------------------------------------------------------------
# validators that need more than a few lines
# ----------------------------------------------------------------------
def _rules(value: Any) -> List[dict]:
    if not isinstance(value, list):
        raise ValueError("must be a list of collections")
    if len(value) > 100:
        raise ValueError("at most 100 collections")
    merged: List[dict] = []
    for rule in value:
        if not isinstance(rule, dict):
            raise ValueError("invalid collection entry")
        name = str(rule.get("name") or "").strip()
        if not name or len(name) > 60:
            raise ValueError("collection name must be 1 to 60 characters")
        raw = rule.get("keywords") or []
        if isinstance(raw, str):
            raw = raw.replace("\n", ",").split(",")
        keywords = [str(k).strip() for k in raw if str(k).strip()]
        if not keywords:
            raise ValueError(f"'{name}' needs at least one keyword")
        if any(len(k) > 200 for k in keywords):
            raise ValueError(f"'{name}': a keyword is longer than 200 characters")
        existing = next((r for r in merged if r["name"].lower() == name.lower()), None)
        if existing:
            existing["keywords"].extend(k for k in keywords if k not in existing["keywords"])
        else:
            merged.append({"name": name, "keywords": list(dict.fromkeys(keywords))})
    build_collections(merged)  # raises ValueError for a bad regex
    return merged


def _fsub_list(value: Any) -> List[dict]:
    if not isinstance(value, list):
        raise ValueError("must be a list")
    if len(value) > 10:
        raise ValueError("at most 10 force-subscribe channels")
    out: List[dict] = []
    for item in value:
        if not isinstance(item, dict):
            raise ValueError("invalid channel entry")
        try:
            chat_id = int(item["chat_id"])
        except (KeyError, TypeError, ValueError):
            raise ValueError("channel entry needs a numeric chat_id") from None
        mode = item.get("mode", "normal")
        if mode not in FSUB_MODES:
            raise ValueError("mode must be 'normal' or 'request'")
        if any(c["chat_id"] == chat_id for c in out):
            raise ValueError("the same channel is listed twice")
        out.append(
            {
                "chat_id": chat_id,
                "title": str(item.get("title") or chat_id)[:100],
                "username": item.get("username") or None,
                "mode": mode,
                "invite_link": str(item.get("invite_link") or "")[:300],
                "enabled": bool(item.get("enabled", True)),
                "custom_link": bool(item.get("custom_link", False)),
            }
        )
    return out


# ----------------------------------------------------------------------
# schema: key -> validator, default (read lazily from the env config), flags
#   secret : masked in API responses
#   restart: only applied after a restart
#   panel  : may be changed through the generic settings endpoint
# ----------------------------------------------------------------------
SCHEMA: Dict[str, Dict[str, Any]] = {
    # --- frontend-only access
    "origin_check_enabled": {"v": v.to_bool, "d": lambda: Telegram.ORIGIN_CHECK},
    "allowed_origins": {"v": v.origin_list, "d": lambda: _safe_origins(Telegram.FRONTEND_URLS)},
    "allow_empty_referer": {"v": v.to_bool, "d": lambda: Telegram.ALLOW_EMPTY_REFERER},
    # --- API behaviour
    "max_page_size": {"v": v.int_range(1, 500), "d": lambda: 100},
    "thumb_cache_max": {"v": v.int_range(0, 5000), "d": lambda: 500},
    # --- collections
    "collections": {"v": _rules, "d": lambda: parse_collection_rules(Telegram.COLLECTIONS_RAW)},
    "default_collection": {
        "v": v.text(60, allow_empty=False),
        "d": lambda: Telegram.DEFAULT_COLLECTION,
    },
    # --- bot: delivery
    "caption_prefix": {"v": v.text(400), "d": lambda: ""},
    "caption_suffix": {"v": v.text(400), "d": lambda: ""},
    "protect_content": {"v": v.to_bool, "d": lambda: False},
    "delete_timer": {"v": v.int_range(0, 86400), "d": lambda: 300},
    # --- bot: messages
    "start_message": {"v": v.text(1000, allow_empty=False), "d": lambda: "Hello 👋"},
    "not_found_message": {"v": v.text(1000, allow_empty=False), "d": lambda: "File not found."},
    "warning_message": {
        "v": v.text(1000, allow_empty=False),
        "d": lambda: (
            "Forward these files to your saved messages. "
            "These files will be deleted from the bot within {time}."
        ),
    },
    # --- bot: force subscribe (channels are managed by their own endpoints)
    "fsub_enabled": {"v": v.to_bool, "d": lambda: True},
    "fsub_message": {
        "v": v.text(1000, allow_empty=False),
        "d": lambda: "To get this file, please join the channel(s) below first, then tap Try Again.",
    },
    "fsub_channels": {"v": _fsub_list, "d": lambda: [], "panel": False},
    # --- bot: access (applied live)
    "auth_channels": {"v": v.chat_id_list, "d": lambda: list(Telegram.AUTH_CHANNEL)},
    "owner_id": {"v": v.int_range(1, 2**63 - 1), "d": lambda: Telegram.OWNER_ID},
    # --- bot: credentials (applied after restart)
    "bot_token": {"v": v.bot_token, "d": lambda: Telegram.BOT_TOKEN, "secret": True, "restart": True},
    "api_id": {"v": v.api_id, "d": lambda: Telegram.API_ID, "restart": True},
    "api_hash": {"v": v.api_hash, "d": lambda: Telegram.API_HASH, "secret": True, "restart": True},
    "multi_tokens": {
        "v": v.bot_token_list,
        "d": lambda: list(Telegram.MULTI_TOKENS),
        "secret": True,
        "restart": True,
    },
}


def _safe_origins(urls: List[str]) -> List[str]:
    out: List[str] = []
    for url in urls:
        try:
            origin = v.normalize_origin(url)
        except ValueError as e:
            LOGGER.warning(f"FRONTEND_URLS: ignoring {url!r}: {e}")
            continue
        if origin not in out:
            out.append(origin)
    return out


def _defaults() -> Dict[str, Any]:
    return {key: spec["d"]() for key, spec in SCHEMA.items()}


# ----------------------------------------------------------------------
# manager
# ----------------------------------------------------------------------
class SettingsManager:
    def __init__(self) -> None:
        self._col = None
        self._lock = asyncio.Lock()
        self._values: Dict[str, Any] = {}
        self._origins: frozenset = frozenset()
        self._collections: List[Collection] = []
        self._set(_defaults())

    # ---- loading -----------------------------------------------------
    async def load(self, collection) -> None:
        self._col = collection
        values = _defaults()
        if collection is None:
            LOGGER.warning("Settings: database not available, using environment defaults")
        else:
            try:
                doc = await collection.find_one({"_id": DOC_ID}) or {}
                stored = doc.get("values") or {}
                for key, spec in SCHEMA.items():
                    if key not in stored:
                        continue
                    try:
                        values[key] = spec["v"](stored[key])
                    except ValueError as e:
                        LOGGER.warning(f"Settings: ignoring saved '{key}' ({e})")
                LOGGER.info(f"Settings loaded ({len(stored)} saved from the admin panel)")
            except Exception as e:
                LOGGER.error(f"Settings: could not read the database: {e}")
        self._set(values)
        if values["origin_check_enabled"] and not values["allowed_origins"]:
            LOGGER.warning(
                "Frontend-only access is ON but no allowed origin is set - "
                "all origins are accepted until you add one in the admin panel."
            )

    def _set(self, values: Dict[str, Any]) -> None:
        try:
            compiled = build_collections(values["collections"])
        except ValueError as e:
            LOGGER.warning(f"Settings: collection rules not usable ({e})")
            compiled = []
        self._values = values
        self._origins = frozenset(values["allowed_origins"])
        self._collections = compiled

    # ---- reading -----------------------------------------------------
    def get(self, key: str) -> Any:
        return deepcopy(self._values[key])

    @property
    def origin_check_enabled(self) -> bool:
        return self._values["origin_check_enabled"]

    @property
    def allowed_origins(self) -> frozenset:
        return self._origins

    @property
    def allow_empty_referer(self) -> bool:
        return self._values["allow_empty_referer"]

    @property
    def collections(self) -> List[Collection]:
        return self._collections

    @property
    def default_collection(self) -> str:
        return self._values["default_collection"]

    @property
    def owner_id(self) -> int:
        return self._values["owner_id"]

    @property
    def auth_channels(self) -> List[str]:
        return self._values["auth_channels"]

    def public(self) -> Dict[str, Any]:
        """Everything the panel may show. Secrets are masked."""
        out: Dict[str, Any] = {}
        for key, spec in SCHEMA.items():
            if not spec.get("panel", True):
                continue
            value = deepcopy(self._values[key])
            if spec.get("secret"):
                value = [v.mask_secret(x) for x in value] if isinstance(value, list) else v.mask_secret(value)
            out[key] = value
        return out

    @staticmethod
    def restart_keys() -> List[str]:
        return [k for k, s in SCHEMA.items() if s.get("restart")]

    # ---- writing -----------------------------------------------------
    def _demask(self, key: str, incoming: Any) -> Any:
        """A masked value sent back by the panel means 'unchanged'."""
        current = self._values.get(key)
        if isinstance(incoming, str) and isinstance(current, str):
            return current if v.is_masked(incoming) and incoming == v.mask_secret(current) else incoming
        if isinstance(incoming, list) and isinstance(current, list):
            lookup = {v.mask_secret(c): c for c in current}
            return [lookup.get(i, i) if v.is_masked(i) else i for i in incoming]
        return incoming

    async def update(self, changes: Dict[str, Any], from_panel: bool = False) -> List[str]:
        """
        Validate and save. Returns the keys whose value really changed.
        Raises ValueError (bad input) or RuntimeError (database unavailable).
        """
        clean: Dict[str, Any] = {}
        for key, raw in changes.items():
            spec = SCHEMA.get(key)
            if spec is None or (from_panel and not spec.get("panel", True)):
                raise ValueError(f"Unknown setting: {key}")
            if spec.get("secret"):
                raw = self._demask(key, raw)
            try:
                clean[key] = spec["v"](raw)
            except ValueError as e:
                raise ValueError(f"{key}: {e}") from None

        changed = [k for k, val in clean.items() if val != self._values.get(k)]
        if not changed:
            return []
        if self._col is None:
            raise RuntimeError("Database is not connected, nothing was saved")

        async with self._lock:
            payload = {f"values.{k}": clean[k] for k in changed}
            payload["updated_at"] = datetime.utcnow()
            await self._col.update_one({"_id": DOC_ID}, {"$set": payload}, upsert=True)
            values = dict(self._values)
            values.update({k: clean[k] for k in changed})
            self._set(values)
        LOGGER.info(f"Settings updated: {', '.join(changed)}")
        return changed


settings = SettingsManager()
