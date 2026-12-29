"""Sessions operations for the SQLite support store."""

from __future__ import annotations

import sqlite3
from typing import Any
from .auth import (
    ALL_LIBRARIAN_PERMISSIONS,
    RESERVED_BOOTSTRAP_USERNAMES,
    VALID_ROLES,
    DashboardPrincipal,
    SSOUsernameError,
    normalize_staff_email,
    hash_session_token,
    normalize_permissions,
    normalize_sso_username,
)
from .schema import utc_iso as _utc_iso


class DashboardSessions:
    def verify_dashboard_user(
        self,
        username: str,
        password: str,
        *,
        now_epoch: float | None = None,
    ) -> DashboardPrincipal | None:
        """Authenticate an active DB dashboard user."""
        verified = self.verify_dashboard_credentials(username, password, now_epoch=now_epoch)
        return verified.principal if verified is not None else None

    def _dashboard_principal_from_row(self, row: sqlite3.Row) -> DashboardPrincipal:
        role = str(row["role"])
        perms = (
            frozenset(ALL_LIBRARIAN_PERMISSIONS)
            if role == "admin"
            else frozenset(normalize_permissions(self._parse_json_str_list(row["permissions_json"])))
        )
        return DashboardPrincipal(
            username=str(row["username"]),
            display_name=str(row["display_name"]),
            role=role,
            permissions=perms,
            department=row["department"],
            source="roster" if "sso_email" in row.keys() and row["sso_email"] is not None else "db",
        )

    def create_dashboard_sso_session(
        self, sso_username: str, *, ttl_seconds: float, email: str | None = None
    ) -> tuple[DashboardPrincipal, str] | None:
        """Issue a session only for an explicit binding or a verified roster email."""
        try:
            clean_sso = normalize_sso_username(sso_username)
        except SSOUsernameError:
            return None
        if clean_sso is None:
            return None
        clean_email = normalize_staff_email(email) if email is not None else None
        if email is not None and clean_email is None:
            return None

        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            fields = (
                "user_id, username, display_name, role, permissions_json, department, "
                "sso_email, sso_username, is_active, deleted_at_utc"
            )
            username_row = self._conn.execute(
                f"SELECT {fields} FROM dashboard_users WHERE sso_username = ?",
                (clean_sso,),
            ).fetchone()
            email_row = (
                self._conn.execute(
                    f"SELECT {fields} FROM dashboard_users WHERE sso_email = ?",
                    (clean_email,),
                ).fetchone()
                if clean_email is not None
                else None
            )
            if (
                username_row is not None and email_row is not None
                and username_row["user_id"] != email_row["user_id"]
            ):
                return None
            row = email_row or username_row
            if (
                row is None or not row["is_active"] or row["deleted_at_utc"] is not None
                or str(row["username"]).lower() in RESERVED_BOOTSTRAP_USERNAMES
            ):
                return None

            is_roster = row["sso_email"] is not None
            if is_roster:
                if clean_email != row["sso_email"]:
                    return None
                if row["sso_username"] is not None and row["sso_username"] != clean_sso:
                    return None
                if row["sso_username"] is None:
                    self._conn.execute(
                        "UPDATE dashboard_users SET sso_username = ? "
                        "WHERE user_id = ? AND sso_username IS NULL",
                        (clean_sso, row["user_id"]),
                    )
            elif username_row is None or username_row["user_id"] != row["user_id"]:
                return None

            principal = self._dashboard_principal_from_row(row)
            now_val = float(self._clock())
            self._conn.execute(
                "UPDATE dashboard_users SET last_login_utc = ? WHERE user_id = ?",
                (_utc_iso(now_val), row["user_id"]),
            )
            token = self._create_dashboard_session_locked(
                principal.username, principal.role, now_epoch=now_val, ttl_seconds=ttl_seconds
            )
            assert token is not None
            return principal, token

    def create_dashboard_session(
        self,
        username: str,
        role: str,
        *,
        ttl_seconds: float = 12 * 3600,
        now_epoch: float | None = None,
        expected_password_hash: str | None = None,
    ) -> str | None:
        """Issue a session unless the verified DB credential is no longer active."""
        clean_user = username.strip() if isinstance(username, str) else ""
        if not clean_user:
            raise ValueError("username must be non-empty")
        clean_role = role.strip() if isinstance(role, str) else ""
        if clean_role not in VALID_ROLES:
            raise ValueError(f"invalid role: {role!r}")

        with self._lock, self._conn:
            return self._create_dashboard_session_locked(
                clean_user,
                clean_role,
                ttl_seconds=ttl_seconds,
                now_epoch=float(self._clock() if now_epoch is None else now_epoch),
                expected_password_hash=expected_password_hash,
            )

    def get_dashboard_session(
        self, token: str, *, now_epoch: float | None = None
    ) -> dict[str, Any] | None:
        """Look up a session by raw token; deletes and returns None if expired."""
        if not isinstance(token, str) or not token.strip():
            return None
        token_hash = hash_session_token(token)
        with self._lock:
            now_val = float(self._clock() if now_epoch is None else now_epoch)
            row = self._conn.execute(
                """
                SELECT token_hash, username, role, expires_at_epoch
                FROM dashboard_sessions
                WHERE token_hash = ?
                """,
                (token_hash,),
            ).fetchone()
            if row is None:
                return None
            expires_at = float(row["expires_at_epoch"])
            if expires_at <= now_val:
                with self._conn:
                    self._conn.execute(
                        "DELETE FROM dashboard_sessions WHERE token_hash = ?",
                        (token_hash,),
                    )
                return None
            return {
                "username": str(row["username"]),
                "role": str(row["role"]),
                "expires_at_epoch": expires_at,
            }

    def delete_dashboard_session(self, token: str) -> None:
        """Delete one session by raw token."""
        if not isinstance(token, str) or not token:
            return
        token_hash = hash_session_token(token)
        with self._lock:
            with self._conn:
                self._conn.execute(
                    "DELETE FROM dashboard_sessions WHERE token_hash = ?",
                    (token_hash,),
                )

    def purge_expired_sessions(self, now_epoch: float | None = None) -> int:
        """Delete all expired sessions and return deleted row count."""
        with self._lock:
            now_val = float(self._clock() if now_epoch is None else now_epoch)
            with self._conn:
                cursor = self._conn.execute(
                    "DELETE FROM dashboard_sessions WHERE expires_at_epoch <= ?",
                    (now_val,),
                )
                return int(cursor.rowcount)
