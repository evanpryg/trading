"""Role-based permissions.

Permission strings are '<area>.<verb>' (e.g. 'telegram.delete'). Roles map to permissions in the
role_permissions table; 'owner' has '*'. Telegram users listed in TELEGRAM_OWNER_IDS are
auto-provisioned as owners; everybody else is unknown and denied (not even viewer).
"""
from __future__ import annotations

from dataclasses import dataclass

from ..config import get_settings
from ..db import execute, query, query_one, utcnow
from .activity import audit


@dataclass(frozen=True)
class User:
    id: int
    telegram_user_id: int | None
    role: str
    display_name: str | None = None

    @property
    def actor(self) -> str:
        return f"tg:{self.telegram_user_id}" if self.telegram_user_id else f"user:{self.id}"


def get_or_provision_user(telegram_user_id: int, username: str | None = None,
                          display_name: str | None = None) -> User | None:
    """Return the user if known/allowed. Owners from config are created on first contact."""
    row = query_one("SELECT * FROM users WHERE telegram_user_id=?", (telegram_user_id,))
    if row is None:
        if telegram_user_id not in get_settings().telegram_owner_ids:
            return None
        execute("INSERT INTO users(telegram_user_id, username, display_name, role, created_at) VALUES (?,?,?,?,?)",
                (telegram_user_id, username, display_name, "owner", utcnow()))
        row = query_one("SELECT * FROM users WHERE telegram_user_id=?", (telegram_user_id,))
    if not row["is_active"]:
        return None
    return User(id=row["id"], telegram_user_id=row["telegram_user_id"], role=row["role"],
                display_name=row["display_name"])


def system_user() -> User:
    """Pseudo-user for scheduled/system tasks and the local dashboard (owner-equivalent)."""
    return User(id=0, telegram_user_id=None, role="owner", display_name="system")


def role_permissions(role: str) -> set[str]:
    return {r["permission"] for r in query("SELECT permission FROM role_permissions WHERE role=?", (role,))}


def has_permission(user: User, permission: str) -> bool:
    perms = role_permissions(user.role) if user.id != 0 else {"*"}
    if "*" in perms or permission in perms:
        return True
    area = permission.split(".", 1)[0]
    return f"{area}.*" in perms


def check(user: User, permission: str, *, target: str | None = None) -> bool:
    ok = has_permission(user, permission)
    audit(user.actor, permission, "allowed" if ok else "denied", target=target)
    return ok
