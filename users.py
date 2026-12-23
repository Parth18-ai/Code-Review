"""User accounts, stored in data/users.json.

Passwords are never saved as plain text. We save a "hash" instead: a
scrambled version that can check a password but can't be turned back into it.
"""
import json
import re
from datetime import datetime, timezone
from pathlib import Path

from werkzeug.security import check_password_hash, generate_password_hash

USERS_FILE = Path(__file__).parent / "data" / "users.json"


def _load() -> dict:
    if not USERS_FILE.exists():
        return {}
    return json.loads(USERS_FILE.read_text())


def _save(users: dict) -> None:
    USERS_FILE.parent.mkdir(exist_ok=True)
    USERS_FILE.write_text(json.dumps(users, indent=2))


def validate_new_user(username: str, password: str) -> str | None:
    """Return an error message, or None if the details are fine."""
    if not re.fullmatch(r"[A-Za-z0-9_]{3,30}", username or ""):
        return "Username must be 3-30 characters: letters, numbers or _"
    if len(password or "") < 8:
        return "Password must be at least 8 characters"
    return None


def create_user(username: str, password: str) -> str | None:
    """Create an account. Returns an error message, or None on success."""
    users = _load()
    key = username.lower()
    if key in users:
        return "That username is already taken"
    users[key] = {
        "username": username,
        "password_hash": generate_password_hash(password),
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    _save(users)
    return None


def check_login(username: str, password: str) -> str | None:
    """Return the username if the password is right, otherwise None."""
    user = _load().get((username or "").lower())
    if user and check_password_hash(user["password_hash"], password or ""):
        return user["username"]
    return None
