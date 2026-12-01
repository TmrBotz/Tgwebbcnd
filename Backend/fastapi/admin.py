"""
Admin panel: /admin (page) and /admin/api/* (JSON, JWT cookie).

Everything here needs a signed-in admin except the page itself and /login.
Credentials come from ADMIN_USERNAME / ADMIN_PASSWORD (env). After the
password is changed from the panel, the bcrypt hash in the database is used.
"""
import asyncio
import hashlib
import hmac
import os
import platform
import secrets
import string
import sys
from datetime import datetime, timedelta
from pathlib import Path
from time import time
from typing import Any, Dict, List, Literal, Optional
from urllib.parse import urlparse

import httpx
import jwt
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import HTMLResponse
from passlib.context import CryptContext
from pydantic import BaseModel, Field

from Backend import StartTime, __version__, db
from Backend.config import Telegram
from Backend.helper import fsub
from Backend.helper.cache import thumb_cache
from Backend.helper.pyro import get_readable_time
from Backend.helper.settings import SCHEMA, settings
from Backend.helper.titles import match_collections
from Backend.logger import LOGGER
from Backend.pyrofork import StreamBot, multi_clients, work_loads

PAGE = Path(__file__).resolve().parent / "templates" / "admin.html"
COOKIE = "tgweb_admin"
TOKEN_TTL = 12 * 3600
LOG_FILE = "log.txt"

pwd_ctx = CryptContext(schemes=["bcrypt"], deprecated="auto")
_jwt_secret = Telegram.JWT_SECRET or secrets.token_urlsafe(48)
if not Telegram.JWT_SECRET:
    LOGGER.warning("JWT_SECRET is not set: admin sessions will end whenever the server restarts.")

_cred_cache: Optional[dict] = None
_failed_logins: Dict[str, List[float]] = {}
_background: set = set()

router = APIRouter()


# ----------------------------------------------------------------------
# auth
# ----------------------------------------------------------------------
async def _creds() -> Optional[dict]:
    """{'username', 'hash'|None, 'plain'|None} or None when the panel is not configured."""
    global _cred_cache
    if _cred_cache is None:
        doc = None
        if db.settings_collection is not None:
            doc = await db.settings_collection.find_one({"_id": "admin"})
        if doc and doc.get("password_hash"):
            _cred_cache = {
                "username": doc.get("username") or Telegram.ADMIN_USERNAME,
                "hash": doc["password_hash"],
                "plain": None,
            }
        elif Telegram.ADMIN_USERNAME and Telegram.ADMIN_PASSWORD:
            _cred_cache = {"username": Telegram.ADMIN_USERNAME, "hash": None, "plain": Telegram.ADMIN_PASSWORD}
        else:
            _cred_cache = {}
    return _cred_cache or None


def _marker(creds: dict) -> str:
    """Changes whenever the password changes, so old sessions stop working."""
    return hashlib.sha256((creds["hash"] or creds["plain"]).encode()).hexdigest()[:12]


async def _check_password(creds: dict, username: str, password: str) -> bool:
    user_ok = hmac.compare_digest(username.encode(), creds["username"].encode())
    if creds["hash"]:
        pass_ok = await asyncio.to_thread(pwd_ctx.verify, password, creds["hash"])
    else:
        pass_ok = hmac.compare_digest(password.encode(), creds["plain"].encode())
    return user_ok and pass_ok


def _client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def _make_token(creds: dict) -> str:
    now = int(time())
    payload = {"sub": creds["username"], "pv": _marker(creds), "iat": now, "exp": now + TOKEN_TTL}
    return jwt.encode(payload, _jwt_secret, algorithm="HS256")


def _set_cookie(request: Request, response: Response, token: str) -> None:
    secure = request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https"
    response.set_cookie(
        COOKIE, token, max_age=TOKEN_TTL, httponly=True, samesite="strict", secure=secure, path="/admin"
    )


async def require_admin(request: Request) -> str:
    creds = await _creds()
    if not creds:
        raise HTTPException(503, "Admin panel is not configured. Set ADMIN_USERNAME and ADMIN_PASSWORD.")
    token = request.cookies.get(COOKIE)
    if not token and request.headers.get("authorization", "").lower().startswith("bearer "):
        token = request.headers["authorization"][7:].strip()
    if not token:
        raise HTTPException(401, "Please sign in")
    try:
        payload = jwt.decode(token, _jwt_secret, algorithms=["HS256"])
    except jwt.PyJWTError:
        raise HTTPException(401, "Session expired, please sign in again") from None
    if payload.get("sub") != creds["username"] or payload.get("pv") != _marker(creds):
        raise HTTPException(401, "Session expired, please sign in again")

    # extra CSRF defence for writes: a browser Origin, if sent, must be this server
    if request.method not in ("GET", "HEAD", "OPTIONS"):
        origin = request.headers.get("origin")
        if origin:
            hosts = {request.headers.get("host", ""), request.headers.get("x-forwarded-host", "")}
            if urlparse(origin).netloc not in hosts:
                raise HTTPException(403, "Cross-site request blocked")
    return payload["sub"]


# every route below needs a signed-in admin
secured = APIRouter(prefix="/admin/api", dependencies=[Depends(require_admin)])


def _spawn(coro) -> None:
    task = asyncio.create_task(coro)
    _background.add(task)
    task.add_done_callback(_background.discard)


async def _save_settings(changes: Dict[str, Any], from_panel: bool = True) -> List[str]:
    try:
        return await settings.update(changes, from_panel=from_panel)
    except ValueError as e:
        raise HTTPException(400, str(e)) from None
    except RuntimeError as e:
        raise HTTPException(503, str(e)) from None


def _clean_names(names: List[str]) -> List[str]:
    out: List[str] = []
    for name in names:
        name = str(name).strip()
        if not name:
            continue
        if len(name) > 60:
            raise HTTPException(400, "Collection names can be at most 60 characters")
        name = db.resolve_collection(name)
        if name not in out:
            out.append(name)
    if not out:
        raise HTTPException(400, "Pick at least one collection")
    return out


# ----------------------------------------------------------------------
# page + session
# ----------------------------------------------------------------------
_PAGE_HEADERS = {
    "Cache-Control": "no-store",
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self' 'unsafe-inline'; "
        "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
        "font-src https://fonts.gstatic.com; img-src 'self' data:; connect-src 'self'; "
        "frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
    ),
}


@router.get("/admin", response_class=HTMLResponse)
async def admin_page():
    return HTMLResponse(PAGE.read_text(encoding="utf-8"), headers=_PAGE_HEADERS)


class LoginBody(BaseModel):
    username: str = Field(..., max_length=100)
    password: str = Field(..., max_length=200)


@router.post("/admin/api/login")
async def login(body: LoginBody, request: Request, response: Response):
    creds = await _creds()
    if not creds:
        raise HTTPException(503, "Admin panel is not configured. Set ADMIN_USERNAME and ADMIN_PASSWORD.")
    ip = _client_ip(request)
    recent = [t for t in _failed_logins.get(ip, []) if time() - t < 600]
    if len(recent) >= 5:
        raise HTTPException(429, "Too many failed attempts. Try again in 10 minutes.")
    if not await _check_password(creds, body.username, body.password):
        recent.append(time())
        _failed_logins[ip] = recent
        LOGGER.warning(f"Admin login failed from {ip}")
        raise HTTPException(401, "Wrong username or password")
    _failed_logins.pop(ip, None)
    _set_cookie(request, response, _make_token(creds))
    LOGGER.info(f"Admin signed in from {ip}")
    return {"ok": True, "username": creds["username"]}


@router.post("/admin/api/logout")
async def logout(response: Response):
    response.delete_cookie(COOKIE, path="/admin")
    return {"ok": True}


@secured.get("/me")
async def me(username: str = Depends(require_admin)):
    return {"username": username, "version": __version__}


# ----------------------------------------------------------------------
# overview
# ----------------------------------------------------------------------
@secured.get("/overview")
async def overview():
    stats = await db.list_collections()
    users = await db.db["auth_users"].count_documents({})
    elapsed = time() - StartTime
    return {
        "version": __version__,
        "uptime": get_readable_time(elapsed),
        "uptime_seconds": int(elapsed),
        "bot_username": getattr(StreamBot, "username", None),
        "bots": [{"id": i + 1, "load": work_loads[i]} for i in sorted(work_loads)],
        "connected_bots": len(multi_clients),
        "total_files": stats["total_count"],
        "collections": stats["collections"],
        "users": users,
        "fsub_channels": len(fsub.active_channels()),
        "fsub_enabled": settings.get("fsub_enabled"),
        "origin_guard": settings.origin_check_enabled and bool(settings.allowed_origins),
        "allowed_origins": sorted(settings.allowed_origins),
        "thumb_cache": len(thumb_cache),
        "python": platform.python_version(),
    }


# ----------------------------------------------------------------------
# media
# ----------------------------------------------------------------------
@secured.get("/media")
async def media_list(
    q: str = "",
    collection: str = "",
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
):
    return await db.admin_list_media(q, collection or None, page, page_size)


class MediaPatch(BaseModel):
    title: Optional[str] = Field(None, max_length=2000)
    collections: Optional[List[str]] = None
    reclassify: bool = False


@secured.patch("/media/{media_id}")
async def media_update(media_id: str, body: MediaPatch):
    title = body.title.strip() if body.title is not None else None
    if title is not None and not title:
        raise HTTPException(400, "Title cannot be empty")
    collections = _clean_names(body.collections) if body.collections is not None else None
    item = await db.update_media(media_id, title, collections, body.reclassify)
    if not item:
        raise HTTPException(404, "File not found")
    return item


@secured.delete("/media/{media_id}")
async def media_delete(media_id: str):
    if not await db.delete_media(media_id):
        raise HTTPException(404, "File not found")
    return {"deleted": 1}


class BulkIds(BaseModel):
    ids: List[str] = Field(..., min_length=1, max_length=500)


class BulkCollections(BulkIds):
    collections: List[str]
    mode: Literal["add", "replace"] = "add"


@secured.post("/media/bulk-delete")
async def media_bulk_delete(body: BulkIds):
    return {"deleted": await db.delete_many(body.ids)}


@secured.post("/media/bulk-collections")
async def media_bulk_collections(body: BulkCollections):
    return {"updated": await db.bulk_set_collections(body.ids, _clean_names(body.collections), body.mode)}


# ----------------------------------------------------------------------
# collections
# ----------------------------------------------------------------------
@secured.get("/collections")
async def collections_get():
    stats = await db.list_collections()
    return {
        "rules": settings.get("collections"),
        "default_collection": settings.get("default_collection"),
        "counts": stats["collections"],
        "total_count": stats["total_count"],
    }


class CollectionsBody(BaseModel):
    rules: List[Dict[str, Any]]
    default_collection: Optional[str] = None


@secured.put("/collections")
async def collections_put(body: CollectionsBody):
    changes: Dict[str, Any] = {"collections": body.rules}
    if body.default_collection is not None:
        changes["default_collection"] = body.default_collection
    await _save_settings(changes)
    return await collections_get()


@secured.post("/collections/reapply")
async def collections_reapply():
    return await db.reapply_collections()


# ----------------------------------------------------------------------
# settings (bot, access, API)
# ----------------------------------------------------------------------
async def _verify_token(token: str) -> None:
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            reply = await client.get(f"https://api.telegram.org/bot{token}/getMe")
    except httpx.HTTPError:
        raise HTTPException(502, "Could not reach Telegram to verify the bot token") from None
    if reply.status_code != 200 or not reply.json().get("ok"):
        raise HTTPException(400, "Telegram rejected this bot token")


@secured.get("/settings")
async def settings_get():
    return {"values": settings.public(), "restart_keys": settings.restart_keys()}


@secured.put("/settings")
async def settings_put(changes: Dict[str, Any]):
    if not changes:
        raise HTTPException(400, "Nothing to save")

    # new bot tokens are checked with Telegram before they are stored
    for key in ("bot_token", "multi_tokens"):
        if key not in changes:
            continue
        raw = changes[key]
        incoming = raw if isinstance(raw, list) else [raw]
        known = set(settings.get("multi_tokens") + [settings.get("bot_token")])
        for token in incoming:
            if isinstance(token, str) and token and token not in known and "…" not in token:
                await _verify_token(token.strip())

    changed = await _save_settings(changes)
    return {
        "values": settings.public(),
        "changed": changed,
        "restart_required": any(SCHEMA[k].get("restart") for k in changed),
    }


# ----------------------------------------------------------------------
# force subscribe
# ----------------------------------------------------------------------
class FsubAdd(BaseModel):
    chat: str = Field(..., max_length=300)
    mode: Literal["normal", "request"] = "normal"
    invite_link: Optional[str] = Field(None, max_length=300)


class FsubPatch(BaseModel):
    mode: Optional[Literal["normal", "request"]] = None
    enabled: Optional[bool] = None
    invite_link: Optional[str] = Field(None, max_length=300)
    regenerate: bool = False


async def _fsub_state() -> dict:
    channels = settings.get("fsub_channels")
    for ch in channels:
        ch["join_requests"] = await fsub.count_join_requests(ch["chat_id"])
    return {
        "enabled": settings.get("fsub_enabled"),
        "message": settings.get("fsub_message"),
        "channels": channels,
    }


@secured.get("/fsub")
async def fsub_get():
    return await _fsub_state()


@secured.post("/fsub")
async def fsub_add(body: FsubAdd):
    channels = settings.get("fsub_channels")
    try:
        entry = await fsub.prepare_channel(StreamBot, body.chat, body.mode, body.invite_link)
    except ValueError as e:
        raise HTTPException(400, str(e)) from None
    if any(c["chat_id"] == entry["chat_id"] for c in channels):
        raise HTTPException(409, "This channel is already in the list")
    channels.append(entry)
    await _save_settings({"fsub_channels": channels}, from_panel=False)
    return await _fsub_state()


@secured.patch("/fsub/{chat_id}")
async def fsub_update(chat_id: int, body: FsubPatch):
    channels = settings.get("fsub_channels")
    entry = next((c for c in channels if c["chat_id"] == chat_id), None)
    if not entry:
        raise HTTPException(404, "Channel not found")

    if body.enabled is not None:
        entry["enabled"] = body.enabled

    new_mode = body.mode or entry["mode"]
    custom = (body.invite_link or "").strip()
    if custom:
        entry["invite_link"], entry["custom_link"] = custom, True
        entry["mode"] = new_mode
    elif body.regenerate or (new_mode != entry["mode"] and not entry["custom_link"]):
        try:
            fresh = await fsub.prepare_channel(StreamBot, str(chat_id), new_mode)
        except ValueError as e:
            raise HTTPException(400, str(e)) from None
        entry.update(
            mode=new_mode, invite_link=fresh["invite_link"], custom_link=False,
            title=fresh["title"], username=fresh["username"],
        )
    else:
        entry["mode"] = new_mode

    await _save_settings({"fsub_channels": channels}, from_panel=False)
    return await _fsub_state()


@secured.delete("/fsub/{chat_id}")
async def fsub_delete(chat_id: int):
    channels = settings.get("fsub_channels")
    kept = [c for c in channels if c["chat_id"] != chat_id]
    if len(kept) == len(channels):
        raise HTTPException(404, "Channel not found")
    await _save_settings({"fsub_channels": kept}, from_panel=False)
    if db.join_requests is not None:
        await db.join_requests.delete_many({"chat_id": chat_id})
    return await _fsub_state()


# ----------------------------------------------------------------------
# website users (auth_users, created by the bot's /user command too)
# ----------------------------------------------------------------------
def _gen_password(length: int = 10) -> str:
    alphabet = string.ascii_letters + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(length))


def _user_public(doc: dict) -> dict:
    expires = doc.get("expires_at")
    return {
        "username": doc["username"],
        "expires_at": expires.isoformat() + "Z" if isinstance(expires, datetime) else None,
        "expired": bool(isinstance(expires, datetime) and expires < datetime.utcnow()),
    }


class UserNew(BaseModel):
    username: str = Field(..., min_length=3, max_length=40, pattern=r"^[A-Za-z0-9_.-]+$")
    password: Optional[str] = Field(None, min_length=6, max_length=64)
    expiry_days: int = Field(30, ge=1, le=3650)


class UserPatch(BaseModel):
    expiry_days: Optional[int] = Field(None, ge=1, le=3650)
    password: Optional[str] = Field(None, min_length=6, max_length=64)
    reset_password: bool = False


@secured.get("/users")
async def users_list():
    docs = await db.db["auth_users"].find({}).sort("username", 1).to_list(length=1000)
    return {"users": [_user_public(d) for d in docs]}


@secured.post("/users")
async def users_create(body: UserNew):
    users = db.db["auth_users"]
    if await users.find_one({"username": body.username}):
        raise HTTPException(409, "That username already exists")
    password = body.password or _gen_password()
    expires = datetime.utcnow() + timedelta(days=body.expiry_days)
    await users.insert_one(
        {"username": body.username, "password": await asyncio.to_thread(pwd_ctx.hash, password), "expires_at": expires}
    )
    # the password is shown once, it is only stored hashed
    return {"user": _user_public({"username": body.username, "expires_at": expires}), "password": password}


@secured.patch("/users/{username}")
async def users_update(username: str, body: UserPatch):
    users = db.db["auth_users"]
    changes: Dict[str, Any] = {}
    new_password = None
    if body.expiry_days is not None:
        changes["expires_at"] = datetime.utcnow() + timedelta(days=body.expiry_days)
    if body.password or body.reset_password:
        new_password = body.password or _gen_password()
        changes["password"] = await asyncio.to_thread(pwd_ctx.hash, new_password)
    if not changes:
        raise HTTPException(400, "Nothing to change")
    result = await users.update_one({"username": username}, {"$set": changes})
    if result.matched_count == 0:
        raise HTTPException(404, "User not found")
    doc = await users.find_one({"username": username})
    return {"user": _user_public(doc), "password": new_password}


@secured.delete("/users/{username}")
async def users_delete(username: str):
    result = await db.db["auth_users"].delete_one({"username": username})
    if result.deleted_count == 0:
        raise HTTPException(404, "User not found")
    return {"deleted": 1}


# ----------------------------------------------------------------------
# system
# ----------------------------------------------------------------------
def _tail(path: str, lines: int) -> List[str]:
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - 400_000))
            data = f.read().decode("utf-8", errors="replace")
    except FileNotFoundError:
        return []
    return data.splitlines()[-lines:]


@secured.get("/logs")
async def logs(lines: int = Query(200, ge=10, le=2000)):
    return {"lines": await asyncio.to_thread(_tail, LOG_FILE, lines)}


async def _restart(update: bool) -> None:
    await asyncio.sleep(1.0)  # let the HTTP response reach the browser first
    try:
        if update:
            proc = await asyncio.create_subprocess_exec("python3", "update.py")
            await proc.wait()
        LOGGER.info("Restart requested from the admin panel")
        os.execl(sys.executable, sys.executable, "-m", "Backend")
    except Exception as e:
        LOGGER.error(f"Restart failed: {e}")


class RestartBody(BaseModel):
    update: bool = False


@secured.post("/restart")
async def restart(body: RestartBody):
    _spawn(_restart(body.update))
    return {"ok": True, "message": "Restarting. This page reconnects when the server is back."}


@secured.post("/cache/clear")
async def cache_clear():
    cleared = len(thumb_cache)
    thumb_cache.clear()
    return {"cleared": cleared}


class AccountBody(BaseModel):
    current_password: str = Field(..., max_length=200)
    new_password: Optional[str] = Field(None, min_length=8, max_length=64)
    new_username: Optional[str] = Field(None, min_length=3, max_length=40, pattern=r"^[A-Za-z0-9_.-]+$")


@secured.post("/account")
async def account(body: AccountBody, request: Request, response: Response, username: str = Depends(require_admin)):
    global _cred_cache
    creds = await _creds()
    if not await _check_password(creds, username, body.current_password):
        raise HTTPException(400, "Current password is wrong")
    if not body.new_password and not body.new_username:
        raise HTTPException(400, "Enter a new username or a new password")
    if db.settings_collection is None:
        raise HTTPException(503, "Database is not connected")

    new_hash = (
        await asyncio.to_thread(pwd_ctx.hash, body.new_password) if body.new_password else
        (creds["hash"] or await asyncio.to_thread(pwd_ctx.hash, creds["plain"]))
    )
    await db.settings_collection.update_one(
        {"_id": "admin"},
        {"$set": {"username": body.new_username or creds["username"], "password_hash": new_hash}},
        upsert=True,
    )
    _cred_cache = None
    fresh = await _creds()
    _set_cookie(request, response, _make_token(fresh))  # keep this browser signed in
    LOGGER.info("Admin account updated from the panel")
    return {"ok": True, "username": fresh["username"]}


router.include_router(secured)
