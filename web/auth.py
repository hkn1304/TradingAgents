"""
Password login for the web app.

One password (APP_PASSWORD in .env) protects every page, API route and WebSocket
except the short list in PUBLIC_PATHS. A route added later is protected by default.

Without a usable password the app answers only to a browser on the same computer, so
exposing the server through ngrok can never publish it unprotected by accident.
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import logging
import math
import os
import secrets
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from pydantic import BaseModel
from starlette.requests import HTTPConnection
from starlette.types import ASGIApp, Receive, Scope, Send

import web.database as db

logger = logging.getLogger(__name__)

COOKIE = "ta_session"
SESSION_SECONDS = 30 * 24 * 3600
MIN_PASSWORD_LEN = 12

MAX_FAILURES = 5
FAILURE_WINDOW = 15 * 60

PUBLIC_PATHS = frozenset({
    "/login",
    "/api/login",
    "/manifest.json",               # browsers fetch these without cookies
    "/icon-192.svg",
    "/icon-512.svg",
    "/api/tradingview/webhook",     # checks its own secret
})

_LOGIN_PAGE = Path(__file__).parent / "login.html"
_SETUP_MESSAGE = (
    f"This app has no password yet, so it only opens on the computer it runs on.\n"
    f"Set APP_PASSWORD ({MIN_PASSWORD_LEN} or more characters) in the .env file and restart the server.\n"
)


def _password() -> str | None:
    """The configured password, or None when it is missing or too short to be safe."""
    value = os.getenv("APP_PASSWORD", "").strip()
    return value if len(value) >= MIN_PASSWORD_LEN else None


def login_enabled() -> bool:
    return _password() is not None


# ── Session cookie ────────────────────────────────────────────────────────────
# "<expiry>.<signature>". The signature covers the password, so changing the password
# logs every device out. The random key keeps a leaked cookie from being useful for
# guessing the password offline.

_key_lock = threading.Lock()


def _signing_key() -> bytes:
    path = db.DB_PATH.parent / "session.key"
    with _key_lock:
        try:
            key = path.read_bytes()
        except FileNotFoundError:
            path.parent.mkdir(parents=True, exist_ok=True)
            key = secrets.token_bytes(32)
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
            with os.fdopen(fd, "wb") as f:
                f.write(key)
    if len(key) != 32:
        raise RuntimeError(f"{path} is damaged. Delete it and restart; everyone has to log in again.")
    return key


def _sign(expiry: str, password: str) -> str:
    return hmac.new(_signing_key(), f"{expiry}|{password}".encode(), hashlib.sha256).hexdigest()


def _make_token(password: str) -> str:
    expiry = str(int(time.time()) + SESSION_SECONDS)
    return f"{expiry}.{_sign(expiry, password)}"


def _valid_token(token: str, password: str) -> bool:
    expiry, _, signature = token.partition(".")
    if not (expiry.isascii() and expiry.isdigit() and signature.isascii()):
        return False
    return hmac.compare_digest(signature, _sign(expiry, password)) and int(expiry) > time.time()


# ── Request checks ────────────────────────────────────────────────────────────

def _is_this_computer(conn: HTTPConnection) -> bool:
    """True for a browser on the server itself. Tunnels also connect from 127.0.0.1,
    but they add forwarding headers and keep their public host name."""
    if any(h.startswith("x-forwarded-") or h == "forwarded" for h in conn.headers):
        return False
    try:
        loopback = conn.client is not None and ipaddress.ip_address(conn.client.host).is_loopback
        host = urlsplit("//" + conn.headers.get("host", "")).hostname
    except ValueError:
        return False
    return loopback and host in ("localhost", "127.0.0.1", "::1")


def _from_other_site(conn: HTTPConnection) -> bool:
    """Browsers name the page a request comes from; refuse anything but this app."""
    origin = conn.headers.get("origin")
    if origin is None:
        return False
    return origin.lower().partition("://")[2] != conn.headers.get("host", "").lower()


def _refusal(conn: HTTPConnection) -> Response | None:
    """The response to send instead of the app, or None to let the request through."""
    if _from_other_site(conn):
        return JSONResponse({"detail": "Cross-site request refused"}, status_code=403)
    # Not conn.url.path: that is built from the Host header, which the caller controls
    if conn.scope["path"] in PUBLIC_PATHS:
        return None

    password = _password()
    if password is None:
        if _is_this_computer(conn):
            return None
        return PlainTextResponse(_SETUP_MESSAGE, status_code=503)
    if _valid_token(conn.cookies.get(COOKIE, ""), password):
        return None
    if conn.scope.get("method") == "GET" and "text/html" in conn.headers.get("accept", ""):
        return RedirectResponse("/login", status_code=303)
    return JSONResponse({"detail": "Login required"}, status_code=401)


class LoginMiddleware:
    """Plain ASGI middleware, because Starlette's BaseHTTPMiddleware skips WebSockets."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket"):
            return await self.app(scope, receive, send)
        refusal = _refusal(HTTPConnection(scope))
        if refusal is None:
            return await self.app(scope, receive, send)
        if scope["type"] == "websocket":
            await receive()                                    # websocket.connect
            return await send({"type": "websocket.close", "code": 1008})
        await refusal(scope, receive, send)


# ── Guess limiting ────────────────────────────────────────────────────────────

_failures: dict[str, list[float]] = {}
_failures_lock = threading.Lock()


def _client_key(request: Request) -> str:
    host = request.client.host if request.client else "unknown"
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return host
    # One home connection owns a whole IPv6 /64, so count it as one client
    return str(ipaddress.ip_network((ip, 64), strict=False)) if ip.version == 6 else host


def _check_password(client: str, attempt: str, password: str) -> None:
    now = time.monotonic()
    with _failures_lock:
        for key in [k for k, t in _failures.items() if now - t[-1] > FAILURE_WINDOW]:
            del _failures[key]
        recent = [t for t in _failures.get(client, []) if now - t <= FAILURE_WINDOW]
        if len(recent) >= MAX_FAILURES:
            wait = math.ceil((FAILURE_WINDOW - (now - recent[0])) / 60)
            raise HTTPException(429, detail=f"Too many attempts. Try again in {wait} min.")
        if hmac.compare_digest(attempt.encode("utf-8", "replace"), password.encode()):
            _failures.pop(client, None)
            return
        _failures[client] = recent + [now]
    logger.warning("Failed login from %s", client)
    raise HTTPException(401, detail="Wrong password.")


# ── Routes ────────────────────────────────────────────────────────────────────

router = APIRouter()


class LoginRequest(BaseModel):
    password: str


@router.get("/login", include_in_schema=False)
def login_page(request: Request):
    password = _password()
    if password is None or _valid_token(request.cookies.get(COOKIE, ""), password):
        return RedirectResponse("/", status_code=303)
    return FileResponse(_LOGIN_PAGE, headers={"Cache-Control": "no-store"})


@router.post("/api/login", status_code=204)
def login(body: LoginRequest, request: Request, response: Response):
    password = _password()
    if password is None:
        raise HTTPException(503, detail=_SETUP_MESSAGE)
    _check_password(_client_key(request), body.password.strip(), password)
    response.set_cookie(
        COOKIE, _make_token(password),
        max_age=SESSION_SECONDS, httponly=True, samesite="lax",
        secure=request.scope["scheme"] == "https",
    )


@router.post("/api/logout", status_code=204)
def logout(response: Response):
    response.delete_cookie(COOKIE, httponly=True, samesite="lax")
