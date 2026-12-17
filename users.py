"""Dashboard logins, all read from .env on every request (edit and save; no restart needed).

  ADMIN_USERNAME=admin
  ADMIN_PASSWORD=...
  USER_1_NAME=alice
  USER_1_PASSWORD=...
  USER_2_NAME=bob
  USER_2_PASSWORD=...

Any number of USER_<n>_NAME / USER_<n>_PASSWORD pairs. A pair with an empty password is ignored.
"""
from __future__ import annotations

import hashlib
import hmac
import os
import re
import secrets
from pathlib import Path

ROOT = Path(__file__).resolve().parent
ENV_FILE = ROOT / ".env"
SECRET_FILE = ROOT / "data" / "session.key"
_USER_KEY = re.compile(r"^USER_(\d+)_NAME$")


def read_env() -> dict[str, str]:
    """KEY=VALUE lines from .env. The whole text after '=' is the value; outer quotes are dropped."""
    values: dict[str, str] = {}
    if not ENV_FILE.exists():
        return values
    for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        values[key.strip()] = value
    return values


def load_logins() -> dict[str, str]:
    """username -> password. The admin entry wins if a user line repeats its name."""
    env = read_env()
    logins: dict[str, str] = {}
    numbered = sorted(
        (int(m.group(1)), key) for key in env if (m := _USER_KEY.match(key))
    )
    for slot, key in numbered:
        name = env[key].strip()
        password = env.get(f"USER_{slot}_PASSWORD", "")
        if name and password:
            logins[name] = password
    admin_password = env.get("ADMIN_PASSWORD", "")
    if admin_password:
        logins[env.get("ADMIN_USERNAME", "").strip() or "admin"] = admin_password
    return logins


def has_any_user() -> bool:
    return bool(load_logins())


def _digest(text: str) -> bytes:
    return hashlib.sha256(text.encode()).digest()


def check_login(username: str, password: str) -> bool:
    stored = load_logins().get(username.strip())
    # Compare even for unknown names so they take as long to reject as a wrong password.
    ok = hmac.compare_digest(_digest(password), _digest(stored if stored is not None else secrets.token_hex(16)))
    return ok and stored is not None


def password_hash_for(username: str) -> str | None:
    """What a session is tied to: changing the password (or removing the user) signs them out."""
    password = load_logins().get(username)
    return None if password is None else "env$" + _digest(password).hex()


def session_secret() -> bytes:
    """Random server key for signing session cookies, created on first use."""
    if SECRET_FILE.exists():
        return bytes.fromhex(SECRET_FILE.read_text().strip())
    key = secrets.token_bytes(32)
    SECRET_FILE.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(SECRET_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(key.hex() + "\n")
    return key
