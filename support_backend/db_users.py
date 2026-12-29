"""Users operations for the SQLite support store."""

from __future__ import annotations

import json
import sqlite3
import uuid
from typing import Any, Iterable, Sequence
from .auth import (
    ALL_LIBRARIAN_PERMISSIONS,
    DEFAULT_LIBRARIAN_PERMISSIONS,
    DEPARTMENT_LABELS,
    VALID_ROLES,
    SSOUsernameError,
    hash_password,
    normalize_staff_email,
    normalize_permissions,
    normalize_sso_username,
    valid_password,
    valid_username,
)
from .schema import utc_iso as _utc_iso
from .db_common import LastActiveAdminError


class DashboardUsers:
    # ------------------------------------------------------------------
    # Dashboard Users & Sessions (RBAC)
    # ------------------------------------------------------------------

    @staticmethod
    def _parse_json_str_list(raw: Any) -> list[str]:
        if not isinstance(raw, str) or not raw.strip():
            return []
        try:
            parsed = json.loads(raw)
        except ValueError:
            return []
        if not isinstance(parsed, list):
            return []
        return [str(item).strip() for item in parsed if isinstance(item, str) and item.strip()]

    def _row_to_dashboard_user(self, row: sqlite3.Row) -> dict[str, Any]:
        perms = normalize_permissions(self._parse_json_str_list(row["permissions_json"]))
        return {
            "user_id": int(row["user_id"]),
            "username": str(row["username"]),
            "sso_username": row["sso_username"],
            "sso_email": row["sso_email"],
            "department": row["department"],
            "display_name": str(row["display_name"]),
            "role": str(row["role"]),
            "permissions": list(perms),
            "is_active": bool(row["is_active"]),
            "created_at_utc": str(row["created_at_utc"]),
            "updated_at_utc": str(row["updated_at_utc"]),
            "last_login_utc": row["last_login_utc"],
        }

    def _delete_user_sessions_locked(self, username: str) -> int:
        cursor = self._conn.execute(
            "DELETE FROM dashboard_sessions WHERE username = ?",
            (username,),
        )
        return int(cursor.rowcount)

    def _has_other_active_dashboard_admin_locked(self, username: str) -> bool:
        return self._conn.execute(
            "SELECT 1 FROM dashboard_users WHERE username != ? AND role = 'admin' "
            "AND is_active = 1 AND deleted_at_utc IS NULL LIMIT 1",
            (username,),
        ).fetchone() is not None

    def create_dashboard_user(
        self,
        *,
        username: str,
        password: str,
        display_name: str = "",
        role: str = "librarian",
        permissions: Iterable[str] | None = None,
        department: str | None = None,
        sso_username: str | None = None,
        is_active: bool = True,
        now_epoch: float | None = None,
    ) -> dict[str, Any]:
        """Create a dashboard user with PBKDF2-hashed password and normalized permissions."""
        clean_user = username.strip() if isinstance(username, str) else ""
        if not valid_username(clean_user):
            raise ValueError(f"invalid username: {username!r}")
        if not valid_password(password):
            raise ValueError("password must be 6..256 UTF-8 bytes and not whitespace-only")
        clean_role = role.strip() if isinstance(role, str) else ""
        if clean_role not in VALID_ROLES:
            raise ValueError(f"invalid role: {role!r}")
        if department not in (None, "") and department not in DEPARTMENT_LABELS:
            raise ValueError(f"invalid department: {department!r}")
        clean_sso = normalize_sso_username(sso_username)

        if permissions is None:
            norm_perms = (
                ALL_LIBRARIAN_PERMISSIONS if clean_role == "admin" else DEFAULT_LIBRARIAN_PERMISSIONS
            )
        else:
            norm_perms = normalize_permissions(permissions)
        perms_json = json.dumps(list(norm_perms), ensure_ascii=False, separators=(",", ":"))
        pw_hash = hash_password(password)
        clean_display = display_name.strip() if isinstance(display_name, str) else ""

        with self._lock:
            now_val = float(self._clock() if now_epoch is None else now_epoch)
            now_utc = _utc_iso(now_val)
            try:
                with self._conn:
                    cursor = self._conn.execute(
                        """
                        INSERT INTO dashboard_users(
                            username, display_name, password_hash, role, permissions_json,
                            is_active, created_at_epoch, created_at_utc,
                            updated_at_epoch, updated_at_utc, department, sso_username
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            clean_user,
                            clean_display,
                            pw_hash,
                            clean_role,
                            perms_json,
                            1 if is_active else 0,
                            now_val,
                            now_utc,
                            now_val,
                            now_utc,
                            department or None,
                            clean_sso,
                        ),
                    )
                    user_id = int(cursor.lastrowid)
            except sqlite3.IntegrityError as exc:
                if "dashboard_users.sso_username" in str(exc):
                    raise SSOUsernameError("SSO username already bound") from exc
                raise ValueError(f"username already exists: {clean_user}") from exc
            row = self._conn.execute(
                """
                SELECT user_id, username, display_name, role, permissions_json, is_active,
                       created_at_utc, updated_at_utc, last_login_utc, department, sso_username, sso_email
                FROM dashboard_users
                WHERE user_id = ?
                """,
                (user_id,),
            ).fetchone()
            assert row is not None
            return self._row_to_dashboard_user(row)

    def import_dashboard_staff(self, staff: Sequence[tuple[str, str, str | None]]) -> tuple[int, int]:
        """Import validated school-roster staff without changing existing email accounts."""
        normalized: list[tuple[str, str, str | None]] = []
        seen_emails: set[str] = set()
        for email, display_name, department in staff:
            clean_email = normalize_staff_email(email)
            if clean_email is None:
                raise ValueError("invalid staff email")
            if clean_email in seen_emails:
                raise ValueError("duplicate staff email")
            seen_emails.add(clean_email)
            normalized.append((clean_email, display_name, department))

        added = skipped = 0
        perms_json = json.dumps(DEFAULT_LIBRARIAN_PERMISSIONS, separators=(",", ":"))
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            pending = []
            for email, display_name, department in normalized:
                if self._conn.execute(
                    "SELECT 1 FROM dashboard_users WHERE sso_email = ? LIMIT 1", (email,)
                ).fetchone():
                    skipped += 1
                else:
                    pending.append((email, display_name, department))

            now_val = float(self._clock())
            now_utc = _utc_iso(now_val)
            for email, display_name, department in pending:
                username = f"stu_{uuid.uuid4().hex[:12]}"
                while self._conn.execute(
                    "SELECT 1 FROM dashboard_users WHERE username = ? COLLATE NOCASE "
                    "OR sso_username = ? COLLATE NOCASE LIMIT 1",
                    (username, username),
                ).fetchone():
                    username = f"stu_{uuid.uuid4().hex[:12]}"
                self._conn.execute(
                    """
                    INSERT INTO dashboard_users(
                        username, display_name, password_hash, role, permissions_json, is_active,
                        created_at_epoch, created_at_utc, updated_at_epoch, updated_at_utc,
                        department, sso_email
                    ) VALUES (?, ?, '', 'librarian', ?, 1, ?, ?, ?, ?, ?, ?)
                    """,
                    (username, display_name, perms_json, now_val, now_utc, now_val, now_utc, department, email),
                )
                added += 1
        return added, skipped

    def list_dashboard_users(self) -> list[dict[str, Any]]:
        """List all dashboard users without ever exposing password_hash."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT user_id, username, display_name, role, permissions_json, is_active,
                       created_at_utc, updated_at_utc, last_login_utc, department, sso_username, sso_email
                FROM dashboard_users
                WHERE deleted_at_utc IS NULL
                ORDER BY user_id ASC
                """
            ).fetchall()
            return [self._row_to_dashboard_user(row) for row in rows]

    def get_dashboard_user(self, username: str) -> dict[str, Any] | None:
        """Fetch one dashboard user by username without exposing password_hash."""
        clean_user = username.strip() if isinstance(username, str) else ""
        if not clean_user:
            return None
        with self._lock:
            row = self._conn.execute(
                """
                SELECT user_id, username, display_name, role, permissions_json, is_active,
                       created_at_utc, updated_at_utc, last_login_utc, department, sso_username, sso_email
                FROM dashboard_users
                WHERE username = ? AND deleted_at_utc IS NULL
                """,
                (clean_user,),
            ).fetchone()
            return self._row_to_dashboard_user(row) if row is not None else None

    def set_dashboard_user_department(
        self, username: str, department: str
    ) -> dict[str, Any] | None:
        """Set an active roster user's department and invalidate its sessions on change."""
        clean_user = username.strip() if isinstance(username, str) else ""
        if not clean_user:
            return None
        if not isinstance(department, str) or department not in DEPARTMENT_LABELS:
            raise ValueError(f"invalid department: {department!r}")
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            row = self._conn.execute(
                """
                SELECT user_id, username, display_name, role, permissions_json, is_active,
                       created_at_utc, updated_at_utc, last_login_utc, department,
                       sso_username, sso_email, deleted_at_utc
                FROM dashboard_users
                WHERE username = ? AND deleted_at_utc IS NULL
                """,
                (clean_user,),
            ).fetchone()
            if (
                row is None or not row["is_active"] or row["sso_email"] is None
                or row["role"] == "admin"
            ):
                return None
            if row["department"] == department:
                return self._row_to_dashboard_user(row)

            now_val = float(self._clock())
            now_utc = _utc_iso(now_val)
            self._conn.execute(
                """
                UPDATE dashboard_users
                SET department = ?, updated_at_epoch = ?, updated_at_utc = ?
                WHERE user_id = ? AND is_active = 1 AND deleted_at_utc IS NULL
                """,
                (department, now_val, now_utc, row["user_id"]),
            )
            self._delete_user_sessions_locked(clean_user)
            updated = self._conn.execute(
                """
                SELECT user_id, username, display_name, role, permissions_json, is_active,
                       created_at_utc, updated_at_utc, last_login_utc, department,
                       sso_username, sso_email
                FROM dashboard_users
                WHERE user_id = ?
                """,
                (row["user_id"],),
            ).fetchone()
            return self._row_to_dashboard_user(updated) if updated is not None else None

    def _operator_identity_profiles_locked(
        self, usernames: Iterable[str]
    ) -> dict[str, dict[str, Any]]:
        """Load current display identities for stored usernames in bounded batches."""
        names = sorted({str(username or "").strip() for username in usernames} - {""})
        profiles: dict[str, dict[str, Any]] = {}
        for offset in range(0, len(names), 500):
            batch = names[offset : offset + 500]
            placeholders = ",".join("?" for _ in batch)
            rows = self._conn.execute(
                f"""
                SELECT username, display_name, department, deleted_at_utc
                FROM dashboard_users
                WHERE username IN ({placeholders})
                """,
                batch,
            ).fetchall()
            for row in rows:
                profiles[str(row["username"])] = {
                    "operator_display_name": str(row["display_name"] or ""),
                    "operator_department": str(row["department"] or ""),
                    "operator_profile_found": True,
                    "operator_deleted": row["deleted_at_utc"] is not None,
                }
        return profiles

    def update_dashboard_user(
        self,
        username: str,
        *,
        display_name: str | None = None,
        role: str | None = None,
        permissions: Iterable[str] | None = None,
        department: str | None = None,
        sso_username: str | None = None,
        is_active: bool | None = None,
        now_epoch: float | None = None,
        has_bootstrap_admin: bool = False,
    ) -> dict[str, Any] | None:
        """Update dashboard user metadata/permissions and revoke sessions on access changes."""
        clean_user = username.strip() if isinstance(username, str) else ""
        if not clean_user:
            return None
        if role is not None:
            clean_role = role.strip() if isinstance(role, str) else ""
            if clean_role not in VALID_ROLES:
                raise ValueError(f"invalid role: {role!r}")
        else:
            clean_role = None
        if department not in (None, "") and department not in DEPARTMENT_LABELS:
            raise ValueError(f"invalid department: {department!r}")

        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            existing = self._conn.execute(
                """
                SELECT user_id, username, display_name, role, permissions_json, is_active,
                       department, sso_username, sso_email
                FROM dashboard_users
                WHERE username = ? AND deleted_at_utc IS NULL
                """,
                (clean_user,),
            ).fetchone()
            if existing is None:
                return None
            if existing["sso_email"] is not None:
                if sso_username is not None:
                    raise SSOUsernameError("roster SSO username is assigned by CAS login")
                if clean_role is not None and clean_role != "librarian":
                    raise ValueError("roster users cannot be promoted to admin")

            new_display = (
                display_name.strip() if isinstance(display_name, str) else str(existing["display_name"])
            )
            new_role = clean_role if clean_role is not None else str(existing["role"])
            if permissions is not None:
                norm_perms = normalize_permissions(permissions)
                new_perms_json = json.dumps(list(norm_perms), ensure_ascii=False, separators=(",", ":"))
            else:
                new_perms_json = str(existing["permissions_json"])
            new_active = (1 if is_active else 0) if is_active is not None else int(existing["is_active"])
            new_department = existing["department"] if department is None else department or None
            new_sso = existing["sso_username"] if sso_username is None else normalize_sso_username(sso_username)
            if (
                existing["role"] == "admin"
                and existing["is_active"]
                and (new_role != "admin" or not new_active)
                and not has_bootstrap_admin
                and not self._has_other_active_dashboard_admin_locked(clean_user)
            ):
                raise LastActiveAdminError("cannot update the last active database administrator")
            now_val = float(self._clock() if now_epoch is None else now_epoch)
            now_utc = _utc_iso(now_val)

            try:
                self._conn.execute(
                    """
                    UPDATE dashboard_users
                    SET display_name = ?,
                        role = ?,
                        permissions_json = ?,
                        is_active = ?,
                        department = ?,
                        sso_username = ?,
                        updated_at_epoch = ?,
                        updated_at_utc = ?
                    WHERE username = ? AND deleted_at_utc IS NULL
                    """,
                    (new_display, new_role, new_perms_json, new_active, new_department, new_sso,
                     now_val, now_utc, clean_user),
                )
            except sqlite3.IntegrityError as exc:
                if "dashboard_users.sso_username" in str(exc):
                    raise SSOUsernameError("SSO username already bound") from exc
                raise
            if (
                is_active is False
                or new_role != str(existing["role"])
                or new_department != existing["department"]
                or new_sso != existing["sso_username"]
            ):
                self._delete_user_sessions_locked(clean_user)

            row = self._conn.execute(
                """
                SELECT user_id, username, display_name, role, permissions_json, is_active,
                       created_at_utc, updated_at_utc, last_login_utc, department, sso_username, sso_email
                FROM dashboard_users
                WHERE username = ?
                """,
                (clean_user,),
            ).fetchone()
            return self._row_to_dashboard_user(row) if row is not None else None

    def delete_dashboard_user(
        self, username: str, *, operator: str, has_bootstrap_admin: bool
    ) -> str:
        """Remove account access while retaining its identity for historical attribution."""
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            row = self._conn.execute(
                "SELECT role, is_active FROM dashboard_users WHERE username = ? AND deleted_at_utc IS NULL",
                (username,),
            ).fetchone()
            if row is None:
                return "not-found"
            if username == operator:
                return "self-protected"
            if (
                row["role"] == "admin"
                and row["is_active"]
                and not has_bootstrap_admin
                and not self._has_other_active_dashboard_admin_locked(username)
            ):
                return "last-admin"
            now_val = float(self._clock())
            now_utc = _utc_iso(now_val)
            self._conn.execute(
                "UPDATE dashboard_users SET is_active = 0, password_hash = '', permissions_json = '[]', "
                "sso_username = NULL, sso_email = NULL, deleted_at_utc = ?, deleted_by = ?, "
                "updated_at_epoch = ?, updated_at_utc = ? "
                "WHERE username = ? AND deleted_at_utc IS NULL",
                (now_utc, operator, now_val, now_utc, username),
            )
            self._delete_user_sessions_locked(username)
            return "deleted"

    def set_dashboard_user_password(
        self,
        username: str,
        new_password: str,
        *,
        now_epoch: float | None = None,
    ) -> bool:
        """Reset a dashboard user's password and invalidate all active sessions for that user."""
        if not valid_password(new_password):
            raise ValueError("password must be 6..256 UTF-8 bytes and not whitespace-only")
        clean_user = username.strip() if isinstance(username, str) else ""
        if not clean_user:
            return False
        pw_hash = hash_password(new_password)
        with self._lock:
            now_val = float(self._clock() if now_epoch is None else now_epoch)
            now_utc = _utc_iso(now_val)
            with self._conn:
                cursor = self._conn.execute(
                    """
                    UPDATE dashboard_users
                    SET password_hash = ?, updated_at_epoch = ?, updated_at_utc = ?
                    WHERE username = ? AND deleted_at_utc IS NULL AND sso_email IS NULL
                    """,
                    (pw_hash, now_val, now_utc, clean_user),
                )
                if cursor.rowcount == 0:
                    return False
                self._delete_user_sessions_locked(clean_user)
                return True
