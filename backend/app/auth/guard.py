"""The gate in front of the app: sign-in for every read, and three separate
checks on every change, so that a link or form on some other website can
never alter or erase the record.

Why a middleware rather than a FastAPI dependency: it covers every path under
/api (both /api and /api/v1, and any route added later) without each router
having to remember it, and it turns a request away before its body is read,
so an anonymous 30 MB upload is never accepted only to be rejected.

The rules, per request:

- Reads (GET/HEAD) under /api need a signed-in session.
- Changes (everything else) under /api need, in order:
  1. a same-origin request - the browser's own Sec-Fetch-Site and Origin
     headers must say it came from this app's page, not another site;
  2. a signed-in session (cookie is SameSite=Strict, so another site's form
     doesn't carry it in the first place);
  3. the session's CSRF token echoed in an X-CSRF-Token header - which a
     plain HTML form on another site cannot set at all.
- The handful of endpoints needed before signing in (health, sign-in status,
  first-run setup, sign-in itself) skip 2 and 3 but not 1.
- The app's main page redirects to the sign-in page when signed out.
"""

from __future__ import annotations

import ipaddress
import secrets
import sys
import threading
import time
from urllib.parse import urlsplit

from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.auth.store import AuthStore, Session
from app.config import get_settings
from app.storage.db import database_target

SESSION_COOKIE = "mc_session"
CSRF_COOKIE = "mc_csrf"
CSRF_HEADER = "x-csrf-token"

SAFE_METHODS = frozenset({"GET", "HEAD"})
API_PREFIXES = ("/api/v1", "/api")
# Reachable before signing in. Changes here still get the same-origin check.
PUBLIC_API = frozenset({"/health", "/auth/status", "/auth/setup", "/auth/login"})
# Pages that need a sign-in (they redirect rather than return JSON).
SIGNED_IN_PAGES = frozenset({"/", "/index.html", "/clinician.html"})
# FastAPI's generated API docs: not health data, but no reason to hand the
# map of the API to anyone on the network either.
SIGNED_IN_DOCS = frozenset({"/docs", "/docs/oauth2-redirect", "/redoc", "/openapi.json"})
SIGN_IN_PAGE = "/signin.html"

_LOOPBACK_NAMES = frozenset({"localhost", "127.0.0.1", "::1"})


def get_auth_store() -> AuthStore:
    return AuthStore(database_target())


# --- request helpers ------------------------------------------------------------


def _api_subpath(path: str) -> str | None:
    for prefix in API_PREFIXES:
        if path == prefix or path.startswith(prefix + "/"):
            return path[len(prefix):] or "/"
    return None


def _host_only(netloc: str) -> str:
    netloc = netloc.strip().lower()
    if netloc.startswith("["):  # [::1]:8000
        return netloc[1:].split("]", 1)[0]
    return netloc.rsplit(":", 1)[0] if netloc.count(":") == 1 else netloc


def _normalize_netloc(netloc: str, scheme: str | None = None) -> str:
    """host[:port], lowercased, with a default port dropped so that
    `https://box` and a Host header of `box:443` compare equal."""
    netloc = netloc.strip().lower()
    defaults = {"https": (":443",), "http": (":80",)}.get(scheme, (":443", ":80"))
    for suffix in defaults:
        if netloc.endswith(suffix):
            return netloc[: -len(suffix)]
    return netloc


def _first(value: str | None) -> str | None:
    return value.split(",")[0].strip() if value else None


def _trusted_origins() -> set[str]:
    raw = get_settings().trusted_origins
    return {o.strip().rstrip("/").lower() for o in raw.split(",") if o.strip()}


def same_origin_problem(request: Request) -> str | None:
    """None when the request came from this app's own page (or from a
    non-browser client such as curl, which no website can drive). Otherwise
    a short reason, for the 403."""
    headers = request.headers
    fetch_site = (headers.get("sec-fetch-site") or "").lower()
    # Set by the browser itself; a web page cannot forge or remove it.
    if fetch_site and fetch_site not in ("same-origin", "none"):
        return f"came from another site (Sec-Fetch-Site: {fetch_site})"

    origin = headers.get("origin")
    if origin is None:
        return None  # not a browser: still needs a session and the token
    if origin.strip().lower() == "null":
        # Sent by sandboxed frames and by forms on pages that hide their
        # referrer. Accept it only when the browser vouches it's same-origin.
        return None if fetch_site == "same-origin" else "came from a hidden origin"

    if origin.strip().rstrip("/").lower() in _trusted_origins():
        return None

    parts = urlsplit(origin)
    origin_netloc = _normalize_netloc(parts.netloc, parts.scheme)
    # Host as the browser addressed us. X-Forwarded-Host covers a proxy that
    # rewrites Host; a cross-site form can't add that header, and a
    # cross-site fetch that tries is stopped by the browser's CORS preflight.
    candidates = {
        _normalize_netloc(h)
        for h in (headers.get("host"), _first(headers.get("x-forwarded-host")))
        if h
    }
    if origin_netloc in candidates:
        return None
    return f"came from another site ({origin})"


def is_local_request(request: Request) -> bool:
    """The Windows launcher case: the browser and the app on one machine,
    talking over loopback to `localhost`. A page on another site that
    re-points its own domain at 127.0.0.1 (DNS rebinding) still arrives with
    its own domain in the Host header, so it does not count as local."""
    client = request.client.host if request.client else ""
    try:
        client_is_loopback = ipaddress.ip_address(client).is_loopback
    except ValueError:
        client_is_loopback = client == "localhost"
    host = _host_only(request.headers.get("host", ""))
    return client_is_loopback and host in _LOOPBACK_NAMES


def is_https(request: Request) -> bool:
    return request.url.scheme == "https" or (
        (_first(request.headers.get("x-forwarded-proto")) or "").lower() == "https"
    )


def session_from(request: Request) -> Session | None:
    return get_auth_store().get_session(request.cookies.get(SESSION_COOKIE))


def set_session_cookies(response, request: Request, token: str, csrf: str) -> None:
    max_age = get_settings().session_days * 86400
    secure = is_https(request)
    response.set_cookie(SESSION_COOKIE, token, max_age=max_age, path="/",
                        httponly=True, samesite="strict", secure=secure)
    # Readable by the app's own script, which copies it into the X-CSRF-Token
    # header. Other sites can neither read it nor make a browser send it.
    response.set_cookie(CSRF_COOKIE, csrf, max_age=max_age, path="/",
                        httponly=False, samesite="strict", secure=secure)


def clear_session_cookies(response, request: Request) -> None:
    secure = is_https(request)
    response.delete_cookie(SESSION_COOKIE, path="/", httponly=True,
                           samesite="strict", secure=secure)
    response.delete_cookie(CSRF_COOKIE, path="/", samesite="strict", secure=secure)


# --- first-run setup code ----------------------------------------------------------

_SETUP_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"  # no 0/O, 1/I/L
_setup_code: str | None = None
_setup_lock = threading.Lock()


def current_setup_code() -> str:
    """A one-time code for creating the account from anywhere but the
    machine the app runs on. Printed in the app's log at startup; valid
    until the account exists."""
    global _setup_code
    with _setup_lock:
        if _setup_code is None:
            raw = "".join(secrets.choice(_SETUP_ALPHABET) for _ in range(8))
            _setup_code = f"{raw[:4]}-{raw[4:]}"
        return _setup_code


def setup_code_matches(given: str | None) -> bool:
    def clean(code: str) -> str:
        return "".join(ch for ch in code.upper() if ch.isalnum())

    return bool(given) and secrets.compare_digest(
        clean(given).encode(), clean(current_setup_code()).encode()
    )


def announce_setup_if_needed() -> None:
    if get_auth_store().has_user():
        return
    line = "=" * 66
    print(
        f"\n{line}\n"
        "  Medical Concierge: no sign-in has been created yet.\n"
        "  Open the app in your browser to create one.\n"
        f"  If it asks for a setup code, enter:   {current_setup_code()}\n"
        f"{line}\n",
        file=sys.stderr,
        flush=True,
    )


# --- sign-in throttle --------------------------------------------------------------


class LoginThrottle:
    """Slows down password guessing. After five wrong tries in a row from
    one address, sign-in pauses for 30 seconds, doubling with each further
    miss up to 15 minutes. A correct sign-in clears it."""

    FREE_TRIES = 5
    FIRST_PAUSE = 30.0
    MAX_PAUSE = 15 * 60.0

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._state: dict[str, tuple[int, float]] = {}

    def wait_seconds(self, key: str) -> int:
        with self._lock:
            _, until = self._state.get(key, (0, 0.0))
        remaining = until - time.monotonic()
        return int(remaining) + 1 if remaining > 0 else 0

    def failed(self, key: str) -> None:
        with self._lock:
            count, _ = self._state.get(key, (0, 0.0))
            count += 1
            until = 0.0
            if count >= self.FREE_TRIES:
                pause = min(self.FIRST_PAUSE * 2 ** (count - self.FREE_TRIES), self.MAX_PAUSE)
                until = time.monotonic() + pause
            self._state[key] = (count, until)

    def succeeded(self, key: str) -> None:
        with self._lock:
            self._state.pop(key, None)

    def reset(self) -> None:
        with self._lock:
            self._state.clear()


throttle = LoginThrottle()


def client_key(request: Request) -> str:
    return request.client.host if request.client else "unknown"


# --- the middleware -----------------------------------------------------------------


def _deny(status: int, detail: str) -> JSONResponse:
    return JSONResponse({"detail": detail}, status_code=status,
                        headers={"Cache-Control": "no-store"})


class AuthGuard:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        refusal = self._check(Request(scope))
        if refusal is not None:
            await refusal(scope, receive, send)
            return
        await self.app(scope, receive, _no_framing(send))

    def _check(self, request: Request):
        path = request.url.path
        method = request.method.upper()
        subpath = _api_subpath(path)

        if subpath is None:
            if path in SIGNED_IN_PAGES and method in SAFE_METHODS and session_from(request) is None:
                return RedirectResponse(SIGN_IN_PAGE, status_code=303)
            if path in SIGNED_IN_DOCS and session_from(request) is None:
                return _deny(401, "Sign in first.")
            return None

        changes_data = method not in SAFE_METHODS
        if changes_data:
            problem = same_origin_problem(request)
            if problem:
                return _deny(403, f"Blocked: this request {problem}. Changes can only "
                                  "be made from the app's own page.")

        if subpath in PUBLIC_API:
            return None

        session = session_from(request)
        if session is None:
            return _deny(401, "Sign in first.")

        if changes_data:
            sent = request.headers.get(CSRF_HEADER, "")
            if not sent or not secrets.compare_digest(sent.encode(), session.csrf_token.encode()):
                return _deny(403, "Blocked: this change didn't come from the app's own page "
                                  "(missing or wrong security token). Reload the page and try again.")
        return None


def _no_framing(send: Send) -> Send:
    """No other site may show this app inside a frame, so it can't be dressed
    up as something else to trick a click on "Start over"."""

    async def wrapped(message: Message) -> None:
        if message["type"] == "http.response.start":
            headers = list(message.get("headers", []))
            names = {k.lower() for k, _ in headers}
            if b"x-frame-options" not in names:
                headers.append((b"x-frame-options", b"DENY"))
            if b"content-security-policy" not in names:
                headers.append((b"content-security-policy", b"frame-ancestors 'none'"))
            # Pages are re-checked on every load (a cheap 304 when unchanged),
            # so an update reaches a phone at once instead of whenever its
            # cache decides the old copy is stale.
            ctype = next((v for k, v in headers if k.lower() == b"content-type"), b"")
            if ctype.startswith(b"text/html") and b"cache-control" not in names:
                headers.append((b"cache-control", b"no-cache"))
            message = {**message, "headers": headers}
        await send(message)

    return wrapped
