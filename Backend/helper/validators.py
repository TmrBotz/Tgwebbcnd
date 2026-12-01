"""
Small, dependency-free validators shared by settings.py and boot.py.

Every validator takes the raw value and returns the cleaned value, or raises
ValueError with a message that is safe to show in the admin panel.
"""
import re
from typing import Any, Callable, List
from urllib.parse import urlparse

MASK_CHAR = "…"

_DEFAULT_PORTS = {"http": 80, "https": 443}
_TOKEN_RE = re.compile(r"^\d{5,}:[A-Za-z0-9_-]{30,}$")
_HASH_RE = re.compile(r"^[0-9a-fA-F]{32}$")
_CHAT_RE = re.compile(r"^-?\d+$")


# ----------------------------------------------------------------------
# primitives
# ----------------------------------------------------------------------
def to_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        v = value.strip().lower()
        if v in ("1", "true", "yes", "on"):
            return True
        if v in ("0", "false", "no", "off"):
            return False
    raise ValueError("must be on or off")


def int_range(lo: int, hi: int) -> Callable[[Any], int]:
    def check(value: Any) -> int:
        if isinstance(value, bool):
            raise ValueError("must be a whole number")
        try:
            number = int(str(value).strip())
        except (TypeError, ValueError):
            raise ValueError("must be a whole number") from None
        if not lo <= number <= hi:
            raise ValueError(f"must be between {lo} and {hi}")
        return number

    return check


def text(max_len: int, allow_empty: bool = True) -> Callable[[Any], str]:
    def check(value: Any) -> str:
        if value is None:
            value = ""
        if not isinstance(value, str):
            raise ValueError("must be text")
        value = value.strip()
        if len(value) > max_len:
            raise ValueError(f"must be at most {max_len} characters")
        if not allow_empty and not value:
            raise ValueError("cannot be empty")
        return value

    return check


def _split_list(value: Any) -> List[str]:
    if isinstance(value, str):
        value = re.split(r"[\s,]+", value)
    if not isinstance(value, (list, tuple)):
        raise ValueError("must be a list")
    return [str(item).strip() for item in value if str(item).strip()]


# ----------------------------------------------------------------------
# Telegram credentials
# ----------------------------------------------------------------------
def bot_token(value: Any) -> str:
    value = str(value or "").strip()
    if not _TOKEN_RE.match(value):
        raise ValueError("is not a valid bot token (expected 123456:ABC...)")
    return value


def api_hash(value: Any) -> str:
    value = str(value or "").strip()
    if not _HASH_RE.match(value):
        raise ValueError("must be 32 hex characters")
    return value


api_id = int_range(1, 2**31 - 1)


def bot_token_list(value: Any) -> List[str]:
    out: List[str] = []
    for item in _split_list(value):
        token = bot_token(item)
        if token not in out:
            out.append(token)
    return out


def chat_id_list(value: Any) -> List[str]:
    out: List[str] = []
    for item in _split_list(value):
        if not _CHAT_RE.match(item):
            raise ValueError(f"'{item}' is not a numeric chat id (example: -1001234567890)")
        if item not in out:
            out.append(item)
    return out


# ----------------------------------------------------------------------
# origins
# ----------------------------------------------------------------------
def normalize_origin(value: Any) -> str:
    """'https://Site.com/path?x' -> 'https://site.com'  (what browsers send in Origin)."""
    value = str(value or "").strip()
    if not value:
        raise ValueError("empty URL")
    if "://" not in value:
        value = "https://" + value
    try:
        parsed = urlparse(value)
        port = parsed.port
    except ValueError:
        raise ValueError(f"'{value}' is not a valid URL") from None
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError(f"'{value}' must start with http:// or https://")
    host = parsed.hostname.lower()
    if ":" in host:  # IPv6
        host = f"[{host}]"
    if port and port != _DEFAULT_PORTS.get(parsed.scheme):
        host = f"{host}:{port}"
    return f"{parsed.scheme}://{host}"


def origin_list(value: Any) -> List[str]:
    out: List[str] = []
    for item in _split_list(value):
        origin = normalize_origin(item)
        if origin not in out:
            out.append(origin)
    return out


# ----------------------------------------------------------------------
# secrets in API responses
# ----------------------------------------------------------------------
def mask_secret(value: Any) -> str:
    value = str(value or "")
    if not value:
        return ""
    if len(value) < 12:
        return MASK_CHAR * 4
    return f"{value[:4]}{MASK_CHAR}{value[-4:]}"


def is_masked(value: Any) -> bool:
    return isinstance(value, str) and MASK_CHAR in value
