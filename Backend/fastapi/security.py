"""
Frontend-only access guard.

A pure ASGI middleware (not BaseHTTPMiddleware) so streaming downloads and
Range requests are never buffered or slowed down.

Rule for every request except the exempt paths:
  1. `Origin` header present  -> it must be an allowed origin (or this server itself)
  2. else `Referer` present   -> its origin must be allowed (or this server itself)
  3. neither header           -> allowed only if "allow_empty_referer" is on
Anything else gets 403 and no data.

CORS is answered here too, from the same allow-list, instead of "*".

Honest limit: Origin/Referer stop other *websites* (browsers) from using this
API. A script that fakes the headers (curl) is not stopped by header checks.
"""
from typing import Dict, Optional, Tuple
from urllib.parse import urlparse

from starlette.datastructures import MutableHeaders
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from Backend.helper.settings import settings
from Backend.helper.validators import normalize_origin
from Backend.logger import LOGGER

_PREFLIGHT_METHODS = "DELETE, GET, HEAD, OPTIONS, PATCH, POST, PUT"
_EXEMPT_PATHS = {"/"}            # health checks / uptime pingers
_EXEMPT_PREFIXES = ("/admin",)   # the panel has its own login (JWT)
_logged: set = set()


def _is_exempt(path: str) -> bool:
    if path in _EXEMPT_PATHS:
        return True
    return any(path == p or path.startswith(p + "/") for p in _EXEMPT_PREFIXES)


def _origin_of(url: str) -> Optional[str]:
    try:
        return normalize_origin(url)
    except ValueError:
        return None


def _bare_host(value: str) -> str:
    value = value.strip().lower()
    for suffix in (":443", ":80"):
        if value.endswith(suffix):
            return value[: -len(suffix)]
    return value


def evaluate(headers: Dict[str, str]) -> Tuple[bool, Optional[str], str]:
    """-> (allowed, origin to echo in CORS headers, text used for logging)"""
    allowed = settings.allowed_origins
    host = _bare_host(headers.get("host", ""))

    def ok(origin: Optional[str]) -> bool:
        if not origin:
            return False
        if origin in allowed:
            return True
        return bool(host) and urlparse(origin).netloc == host  # this server's own pages

    if "origin" in headers:
        origin = _origin_of(headers["origin"])  # "null" -> None -> denied
        good = ok(origin)
        return good, (origin if good else None), headers["origin"]
    if headers.get("referer"):
        return ok(_origin_of(headers["referer"])), None, headers["referer"]
    return settings.allow_empty_referer, None, ""


def _log_block(path: str, source: str) -> None:
    key = source or "(no Origin/Referer)"
    if key in _logged:
        return
    if len(_logged) > 500:
        _logged.clear()
    _logged.add(key)
    LOGGER.info(f"Blocked request to {path} from {key[:120]}")


class OriginGuardMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or _is_exempt(scope.get("path", "")):
            await self.app(scope, receive, send)
            return

        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}

        # Guard off (or no origin configured yet) -> behave as before, still answer CORS.
        guard_on = settings.origin_check_enabled and bool(settings.allowed_origins)
        if guard_on:
            allowed, cors_origin, source = evaluate(headers)
        else:
            allowed, source = True, ""
            cors_origin = _origin_of(headers["origin"]) if "origin" in headers else None

        if not allowed:
            _log_block(scope.get("path", ""), source)
            response = JSONResponse({"detail": "Access denied: this site is not allowed"}, status_code=403)
            await response(scope, receive, send)
            return

        if scope["method"] == "OPTIONS" and "access-control-request-method" in headers:
            reply = {
                "Access-Control-Allow-Methods": _PREFLIGHT_METHODS,
                "Access-Control-Max-Age": "600",
                "Vary": "Origin",
            }
            if cors_origin:
                reply["Access-Control-Allow-Origin"] = cors_origin
                reply["Access-Control-Allow-Credentials"] = "true"
            if headers.get("access-control-request-headers"):
                reply["Access-Control-Allow-Headers"] = headers["access-control-request-headers"]
            await Response(status_code=204, headers=reply)(scope, receive, send)
            return

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                out = MutableHeaders(scope=message)
                if cors_origin:
                    out["Access-Control-Allow-Origin"] = cors_origin
                    out["Access-Control-Allow-Credentials"] = "true"
                if guard_on:
                    out.append("Vary", "Origin, Referer")
            await send(message)

        await self.app(scope, receive, send_with_headers)
