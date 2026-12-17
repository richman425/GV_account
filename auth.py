from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import time

from starlette.requests import Request
from starlette.responses import Response

from users import check_login, password_hash_for, session_secret

COOKIE_NAME = "account_vault_auth"
MAX_AGE_SECONDS = 14 * 24 * 60 * 60


def credentials_match(username: str, password: str) -> bool:
    return check_login(username, password)


def _sign(user_b64: str, expires: str, password_hash: str) -> str:
    message = f"{user_b64}.{expires}.{password_hash}".encode()
    return hmac.new(session_secret(), message, hashlib.sha256).hexdigest()


def issue_token(username: str) -> str:
    user_b64 = base64.urlsafe_b64encode(username.encode()).decode().rstrip("=")
    expires = str(int(time.time()) + MAX_AGE_SECONDS)
    return f"{user_b64}.{expires}.{_sign(user_b64, expires, password_hash_for(username) or '')}"


def token_user(token: str | None) -> str | None:
    """The username a valid session cookie belongs to, or None."""
    if not token or token.count(".") != 2:
        return None
    user_b64, expires, signature = token.split(".")
    try:
        username = base64.urlsafe_b64decode(user_b64 + "=" * (-len(user_b64) % 4)).decode()
        if int(expires) <= int(time.time()):
            return None
    except (ValueError, binascii.Error, UnicodeDecodeError):
        return None
    password_hash = password_hash_for(username)
    if password_hash is None:
        return None
    if not hmac.compare_digest(_sign(user_b64, expires, password_hash), signature):
        return None
    return username


def current_user(request: Request) -> str | None:
    return token_user(request.cookies.get(COOKIE_NAME))


def is_authed(request: Request) -> bool:
    return current_user(request) is not None


def set_auth_cookie(response: Response, username: str) -> None:
    response.set_cookie(
        COOKIE_NAME,
        issue_token(username),
        max_age=MAX_AGE_SECONDS,
        httponly=True,
        samesite="lax",
        path="/",
    )


def clear_auth_cookie(response: Response) -> None:
    response.delete_cookie(COOKIE_NAME, path="/", httponly=True, samesite="lax")


def safe_next(value: str) -> str:
    if not value.startswith("/") or value.startswith("//") or "\\" in value:
        return "/"
    return value
