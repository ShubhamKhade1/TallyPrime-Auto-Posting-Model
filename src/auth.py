"""Authentication, salted scrypt password hashing, and Role-Based Access Control (RBAC)."""

from __future__ import annotations

import base64
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import hmac
import os
from typing import TYPE_CHECKING

from src.db import Database

if TYPE_CHECKING:
    from src.logger import AuditLogger


VALID_ROLES: frozenset[str] = frozenset({"preparer", "approver", "admin"})

ROLE_PERMISSIONS: dict[str, frozenset[str]] = {
    "stage_voucher": frozenset({"preparer"}),
    "approve_voucher": frozenset({"approver"}),
    "reject_voucher": frozenset({"approver"}),
    "post_voucher": frozenset({"approver"}),
    "manage_users": frozenset({"admin"}),
    "view_reconciliation": frozenset({"preparer", "approver", "admin"}),
}

_SCRYPT_N = 16384
_SCRYPT_R = 8
_SCRYPT_P = 1
_SCRYPT_DKLEN = 64
_SCRYPT_MAXMEM = 32 * 1024 * 1024


class AuthError(ValueError):
    """Raised when authentication or user-management validation fails."""


class AuthorizationError(PermissionError):
    """Raised when an unauthenticated or unauthorized user attempts an action."""


@dataclass(frozen=True)
class User:
    """Authenticated user representation (never holds password hashes)."""

    id: int
    username: str
    display_name: str
    role: str
    is_active: bool
    created_at: str
    updated_at: str


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _normalize_username(username: str) -> str:
    cleaned = str(username or "").strip().casefold()
    if not cleaned:
        raise AuthError("Username cannot be blank.")
    return cleaned


def _validate_role(role: str) -> str:
    cleaned = str(role or "").strip().casefold()
    if cleaned not in VALID_ROLES:
        raise AuthError(
            f"Invalid role {role!r}. Allowed roles: {', '.join(sorted(VALID_ROLES))}."
        )
    return cleaned


def hash_password(password: str, *, min_length: int = 8) -> str:
    """Hash a password using a random 16-byte salt and stdlib hashlib.scrypt."""
    if not isinstance(password, str) or not password:
        raise AuthError("Password cannot be empty.")
    if len(password) < min_length:
        raise AuthError(f"Password must be at least {min_length} characters long.")

    salt = os.urandom(16)
    dk = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=_SCRYPT_N,
        r=_SCRYPT_R,
        p=_SCRYPT_P,
        maxmem=_SCRYPT_MAXMEM,
        dklen=_SCRYPT_DKLEN,
    )
    salt_b64 = base64.b64encode(salt).decode("ascii")
    dk_b64 = base64.b64encode(dk).decode("ascii")
    return f"scrypt${_SCRYPT_N}${_SCRYPT_R}${_SCRYPT_P}${salt_b64}${dk_b64}"


def verify_password(password: str, stored_hash: str) -> bool:
    """Verify a plaintext password against a stored scrypt hash in constant time."""
    if not isinstance(password, str) or not password:
        return False
    if not isinstance(stored_hash, str) or not stored_hash:
        return False

    parts = stored_hash.split("$")
    if len(parts) != 6 or parts[0] != "scrypt":
        return False

    try:
        n = int(parts[1])
        r = int(parts[2])
        p = int(parts[3])
        salt = base64.b64decode(parts[4].encode("ascii"), validate=True)
        expected_dk = base64.b64decode(parts[5].encode("ascii"), validate=True)
    except (ValueError, TypeError, OverflowError):
        return False

    if not (1 < n <= 2**20 and (n & (n - 1)) == 0):
        return False
    if not (1 <= r <= 64 and 1 <= p <= 16):
        return False
    if not salt or not expected_dk:
        return False

    try:
        maxmem = max(_SCRYPT_MAXMEM, 128 * n * r * 2)
        actual_dk = hashlib.scrypt(
            password.encode("utf-8"),
            salt=salt,
            n=n,
            r=r,
            p=p,
            maxmem=maxmem,
            dklen=len(expected_dk),
        )
    except (ValueError, TypeError, OverflowError, MemoryError):
        return False

    return hmac.compare_digest(actual_dk, expected_dk)


def require_permission(user: User | None, permission: str) -> User:
    """Enforce that ``user`` is authenticated, active, and holds ``permission``."""
    if user is None:
        raise AuthorizationError(
            f"Authentication failed: sign in before performing '{permission}'."
        )
    if not user.is_active:
        raise AuthorizationError(
            f"Permission denied: account '{user.username}' is disabled."
        )
    allowed_roles = ROLE_PERMISSIONS.get(permission)
    if allowed_roles is None:
        raise AuthorizationError(f"Permission denied: unknown permission '{permission}'.")
    if user.role not in allowed_roles:
        roles_str = ", ".join(sorted(allowed_roles))
        raise AuthorizationError(
            f"User '{user.username}' with role '{user.role}' is not permitted to "
            f"'{permission}' (requires role: {roles_str})."
        )
    return user


def _row_to_user(row: dict[str, object]) -> User:
    return User(
        id=int(row["id"]),  # type: ignore[arg-type]
        username=str(row["username"]),
        display_name=str(row.get("display_name", "")),
        role=str(row["role"]),
        is_active=bool(int(row.get("is_active", 1))),  # type: ignore[arg-type]
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
    )


class AuthManager:
    """Database-backed user lifecycle, scrypt authentication, and RBAC audit logging."""

    def __init__(self, db: Database, audit_logger: AuditLogger | None = None) -> None:
        self.db = db
        self.audit_logger = audit_logger
        self.db.ensure_schema()

    def _record_auth_event(
        self,
        *,
        status: str,
        actor_username: str,
        actor_role: str = "",
        note: str = "",
    ) -> None:
        if self.audit_logger is None:
            return
        self.audit_logger.record(
            ref_no="",
            voucher_type="AUTH",
            status=status,
            company="",
            note=note,
            actor_username=actor_username,
            actor_role=actor_role,
        )

    def count_users(self) -> int:
        """Return total number of registered users."""
        row = self.db.fetchone("SELECT COUNT(*) AS cnt FROM users")
        return int(row["cnt"]) if row else 0

    def _count_active_admins(self) -> int:
        row = self.db.fetchone(
            "SELECT COUNT(*) AS cnt FROM users WHERE role = 'admin' AND is_active = 1"
        )
        return int(row["cnt"]) if row else 0

    def _get_user_by_username(self, username: str) -> User | None:
        norm = _normalize_username(username)
        row = self.db.fetchone(
            """
            SELECT id, username, display_name, role, is_active, created_at, updated_at
            FROM users
            WHERE username = ?
            """,
            (norm,),
        )
        return _row_to_user(row) if row is not None else None

    def bootstrap_admin(
        self,
        username: str,
        password: str,
        display_name: str = "Administrator",
    ) -> User:
        """Create the initial admin account when no users exist yet."""
        if self.count_users() > 0:
            raise AuthError(
                "Bootstrap admin is only allowed when no users exist in the database."
            )
        norm = _normalize_username(username)
        pw_hash = hash_password(password)
        now = _utc_now_iso()
        new_id = self.db.insert_returning_id(
            """
            INSERT INTO users (
                username, display_name, role, password_hash, is_active, created_at, updated_at
            )
            VALUES (?, ?, 'admin', ?, 1, ?, ?)
            """,
            (norm, display_name.strip() or "Administrator", pw_hash, now, now),
        )
        user = User(
            id=new_id,
            username=norm,
            display_name=display_name.strip() or "Administrator",
            role="admin",
            is_active=True,
            created_at=now,
            updated_at=now,
        )
        self._record_auth_event(
            status="USER_CREATED",
            actor_username=norm,
            actor_role="admin",
            note=f"Bootstrapped initial admin '{norm}'.",
        )
        return user

    def authenticate(self, username: str, password: str) -> User | None:
        """Authenticate username and password; log LOGIN_SUCCESS or LOGIN_FAILED."""
        cleaned_name = str(username or "").strip().casefold()
        if not cleaned_name or not isinstance(password, str) or not password:
            self._record_auth_event(
                status="LOGIN_FAILED",
                actor_username=cleaned_name,
                note="Invalid username or password.",
            )
            return None

        row = self.db.fetchone(
            """
            SELECT id, username, display_name, role, password_hash, is_active, created_at, updated_at
            FROM users
            WHERE username = ?
            """,
            (cleaned_name,),
        )
        if row is None:
            self._record_auth_event(
                status="LOGIN_FAILED",
                actor_username=cleaned_name,
                note="Invalid username or password.",
            )
            return None

        if not bool(int(row["is_active"])):
            self._record_auth_event(
                status="LOGIN_FAILED",
                actor_username=cleaned_name,
                actor_role=str(row["role"]),
                note="Account is disabled.",
            )
            return None

        if not verify_password(password, str(row["password_hash"])):
            self._record_auth_event(
                status="LOGIN_FAILED",
                actor_username=cleaned_name,
                actor_role=str(row["role"]),
                note="Invalid username or password.",
            )
            return None

        user = _row_to_user(row)
        self._record_auth_event(
            status="LOGIN_SUCCESS",
            actor_username=user.username,
            actor_role=user.role,
            note="Authenticated successfully.",
        )
        return user

    def create_user(
        self,
        username: str,
        password: str,
        role: str,
        display_name: str = "",
        *,
        actor: User,
    ) -> User:
        """Create a new user (admin only)."""
        require_permission(actor, "manage_users")
        norm = _normalize_username(username)
        valid_role = _validate_role(role)
        pw_hash = hash_password(password)

        if self._get_user_by_username(norm) is not None:
            raise AuthError(f"User '{norm}' already exists.")

        now = _utc_now_iso()
        new_id = self.db.insert_returning_id(
            """
            INSERT INTO users (
                username, display_name, role, password_hash, is_active, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, 1, ?, ?)
            """,
            (norm, display_name.strip(), valid_role, pw_hash, now, now),
        )
        created = User(
            id=new_id,
            username=norm,
            display_name=display_name.strip(),
            role=valid_role,
            is_active=True,
            created_at=now,
            updated_at=now,
        )
        self._record_auth_event(
            status="USER_CREATED",
            actor_username=actor.username,
            actor_role=actor.role,
            note=f"Created user '{norm}' with role '{valid_role}'.",
        )
        return created

    def update_user_role(
        self,
        username: str,
        new_role: str,
        *,
        actor: User,
    ) -> User:
        """Update a user's role (admin only), protecting the last active admin."""
        require_permission(actor, "manage_users")
        norm = _normalize_username(username)
        valid_role = _validate_role(new_role)

        target = self._get_user_by_username(norm)
        if target is None:
            raise AuthError(f"User '{norm}' not found.")

        if target.role == "admin" and target.is_active and valid_role != "admin":
            if self._count_active_admins() <= 1:
                raise AuthError("Cannot demote the last active admin.")

        now = _utc_now_iso()
        self.db.execute(
            "UPDATE users SET role = ?, updated_at = ? WHERE username = ?",
            (valid_role, now, norm),
        )
        updated = self._get_user_by_username(norm)
        assert updated is not None
        self._record_auth_event(
            status="USER_UPDATED",
            actor_username=actor.username,
            actor_role=actor.role,
            note=f"Changed role of '{norm}' from '{target.role}' to '{valid_role}'.",
        )
        return updated

    def set_user_active(
        self,
        username: str,
        is_active: bool,
        *,
        actor: User,
    ) -> User:
        """Activate or deactivate a user (admin only); blocks self or last active admin."""
        require_permission(actor, "manage_users")
        norm = _normalize_username(username)

        target = self._get_user_by_username(norm)
        if target is None:
            raise AuthError(f"User '{norm}' not found.")

        active_flag = bool(is_active)
        if not active_flag:
            if norm == actor.username:
                raise AuthError("Cannot deactivate your own active account.")
            if target.role == "admin" and target.is_active and self._count_active_admins() <= 1:
                raise AuthError("Cannot deactivate the last active admin.")

        now = _utc_now_iso()
        self.db.execute(
            "UPDATE users SET is_active = ?, updated_at = ? WHERE username = ?",
            (1 if active_flag else 0, now, norm),
        )
        updated = self._get_user_by_username(norm)
        assert updated is not None
        action_word = "Activated" if active_flag else "Deactivated"
        self._record_auth_event(
            status="USER_UPDATED",
            actor_username=actor.username,
            actor_role=actor.role,
            note=f"{action_word} user '{norm}'.",
        )
        return updated

    def reset_password(
        self,
        username: str,
        new_password: str,
        *,
        actor: User,
    ) -> None:
        """Reset a user's password (allowed for admins or the user themselves)."""
        if actor is None or not actor.is_active:
            require_permission(actor, "manage_users")

        norm = _normalize_username(username)
        if actor.role != "admin" and actor.username != norm:
            require_permission(actor, "manage_users")

        target = self._get_user_by_username(norm)
        if target is None:
            raise AuthError(f"User '{norm}' not found.")

        pw_hash = hash_password(new_password)
        now = _utc_now_iso()
        self.db.execute(
            "UPDATE users SET password_hash = ?, updated_at = ? WHERE username = ?",
            (pw_hash, now, norm),
        )
        self._record_auth_event(
            status="USER_UPDATED",
            actor_username=actor.username,
            actor_role=actor.role,
            note=f"Reset password for user '{norm}'.",
        )

    def list_users(self, *, actor: User) -> list[User]:
        """Return all users without password hashes (admin only)."""
        require_permission(actor, "manage_users")
        rows = self.db.fetchall(
            """
            SELECT id, username, display_name, role, is_active, created_at, updated_at
            FROM users
            ORDER BY id ASC
            """
        )
        return [_row_to_user(row) for row in rows]
