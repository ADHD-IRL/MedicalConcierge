"""Sign-in endpoints. Served at /api/auth/... (and /api/v1/auth/...).

`status`, `setup` and `login` work before signing in; the guard still makes
`setup` and `login` prove they came from the app's own page. `logout` and
`password` need a session and the CSRF token like every other change.
"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from app.auth import guard
from app.auth.passwords import MAX_LENGTH, burn_time, problem_with
from app.config import get_settings

router = APIRouter(prefix="/auth")


class SetupRequest(BaseModel):
    username: str = Field(..., min_length=1, max_length=64)
    password: str = Field(..., min_length=1, max_length=MAX_LENGTH)
    setup_code: str | None = Field(None, max_length=32)


class LoginRequest(BaseModel):
    username: str = Field(..., min_length=1, max_length=64)
    password: str = Field(..., min_length=1, max_length=MAX_LENGTH)


class PasswordChangeRequest(BaseModel):
    current_password: str = Field(..., min_length=1, max_length=MAX_LENGTH)
    new_password: str = Field(..., min_length=1, max_length=MAX_LENGTH)


def _status_body(request: Request, session=None) -> dict:
    store = guard.get_auth_store()
    if session is None:
        session = guard.session_from(request)
    setup_required = not store.has_user()
    return {
        "setup_required": setup_required,
        # Creating the account from the machine the app runs on needs no
        # code; from any other device it needs the code from the app's log.
        "setup_code_required": setup_required and not guard.is_local_request(request),
        "signed_in": session is not None,
        "username": session.user.username if session else None,
        "csrf_token": session.csrf_token if session else None,
    }


def _signed_in_response(request: Request, user) -> JSONResponse:
    new = guard.get_auth_store().create_session(user, get_settings().session_days)
    response = JSONResponse(_status_body(request, new.session),
                            headers={"Cache-Control": "no-store"})
    guard.set_session_cookies(response, request, new.token, new.session.csrf_token)
    return response


def _refuse_if_throttled(request: Request) -> None:
    wait = guard.throttle.wait_seconds(guard.client_key(request))
    if wait:
        raise HTTPException(
            status_code=429,
            detail=f"Too many wrong tries. Wait {wait} seconds and try again.",
            headers={"Retry-After": str(wait)},
        )


@router.get("/status")
def status(request: Request):
    return JSONResponse(_status_body(request), headers={"Cache-Control": "no-store"})


@router.post("/setup")
def setup(body: SetupRequest, request: Request):
    """First run only: create the household sign-in and sign straight in."""
    store = guard.get_auth_store()
    if store.has_user():
        raise HTTPException(status_code=409, detail="A sign-in already exists. Sign in instead.")

    _refuse_if_throttled(request)
    if not guard.is_local_request(request) and not guard.setup_code_matches(body.setup_code):
        guard.throttle.failed(guard.client_key(request))
        raise HTTPException(
            status_code=403,
            detail="That setup code isn't right. It's printed in the app's log: in the "
            "launcher window, or run `docker compose logs app`.",
        )

    username = body.username.strip()
    if not username:
        raise HTTPException(status_code=400, detail="Choose a username.")
    problem = problem_with(body.password)
    if problem:
        raise HTTPException(status_code=400, detail=problem)

    user = store.create_user(username, body.password)
    if user is None:
        raise HTTPException(status_code=409, detail="A sign-in already exists. Sign in instead.")
    guard.throttle.succeeded(guard.client_key(request))
    return _signed_in_response(request, user)


@router.post("/login")
def login(body: LoginRequest, request: Request):
    _refuse_if_throttled(request)
    store = guard.get_auth_store()
    if not store.has_user():
        burn_time(body.password)
        raise HTTPException(status_code=409, detail="No sign-in exists yet. Create one first.")

    user = store.check_credentials(body.username, body.password)
    if user is None:
        guard.throttle.failed(guard.client_key(request))
        raise HTTPException(status_code=401, detail="That username or password isn't right.")
    guard.throttle.succeeded(guard.client_key(request))
    return _signed_in_response(request, user)


@router.post("/logout")
def logout(request: Request):
    guard.get_auth_store().delete_session(request.cookies.get(guard.SESSION_COOKIE))
    response = JSONResponse({"ok": True}, headers={"Cache-Control": "no-store"})
    guard.clear_session_cookies(response, request)
    return response


@router.post("/password")
def change_password(body: PasswordChangeRequest, request: Request):
    """Signs out every other browser too, then keeps this one signed in."""
    _refuse_if_throttled(request)
    session = guard.session_from(request)
    if session is None:  # the guard already checked; this covers a race with sign-out
        raise HTTPException(status_code=401, detail="Sign in first.")

    store = guard.get_auth_store()
    if store.check_credentials(session.user.username, body.current_password) is None:
        guard.throttle.failed(guard.client_key(request))
        raise HTTPException(status_code=401, detail="Your current password isn't right.")
    problem = problem_with(body.new_password)
    if problem:
        raise HTTPException(status_code=400, detail=problem)

    guard.throttle.succeeded(guard.client_key(request))
    store.set_password(session.user.id, body.new_password)
    return _signed_in_response(request, session.user)
