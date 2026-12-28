"""Unit tests for Step 5 storage: Schema v5 migration, Auth/RBAC, Reply Quota, and Preset Drafts."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import patch

from support_backend import SupportPipeline
from support_backend.auth import (
    ALL_LIBRARIAN_PERMISSIONS,
    DEFAULT_LIBRARIAN_PERMISSIONS,
    DUMMY_PASSWORD_HASH,
    PERM_CLOSE_CASE,
    PERM_DRAFT_PRESET,
    PERM_REPLY_READER,
    PERM_REVIEW_PRESET,
    PERM_VIEW_WORKBENCH,
    PERMISSION_LABELS,
    DashboardPrincipal,
    SSOUsernameError,
    generate_session_token,
    hash_password,
    hash_session_token,
    normalize_permissions,
    valid_password,
    valid_username,
    verify_password,
)
from support_backend.db import (
    WECHAT_INTERACTION_QUOTA_LIMIT,
    WECHAT_INTERACTION_WINDOW_SECONDS,
    SupportStore,
)
from support_backend.filters import classify_message
from support_backend.schema import SCHEMA_VERSION, StaffCaseSnapshot

_UTC8 = timezone(timedelta(hours=8))


class FakeClock:
    def __init__(self, start: float = 1_800_000_000.0) -> None:
        self.now = float(start)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += float(seconds)
        return self.now


class AuthHelperTests(unittest.TestCase):
    def test_password_hashing_and_verification(self):
        hashed = hash_password("LibSecret123", iterations=10_000)
        self.assertTrue(hashed.startswith("pbkdf2_sha256$10000$"))
        self.assertEqual(len(hashed.split("$")), 4)
        self.assertTrue(verify_password("LibSecret123", hashed))
        self.assertFalse(verify_password("WrongPass", hashed))
        # Different salts produce different hashes.
        hashed2 = hash_password("LibSecret123", iterations=10_000)
        self.assertNotEqual(hashed, hashed2)
        self.assertTrue(verify_password("LibSecret123", hashed2))
        # Malformed inputs fail safely without raising.
        for bad in (
            "",
            "plain",
            "md5$1$a$b",
            "pbkdf2_sha256$0$aa$bb",
            "pbkdf2_sha256$abc$aa$bb",
            "pbkdf2_sha256$10$!!!$@@@",
            "pbkdf2_sha256$2000001$cHfS83PRpGIeCAYJXwztjw==$jt9CEyZ4M/SZ9DG3RC6KiUV+cTkPSqBi1lBvaTqZZ2I=",
        ):
            self.assertFalse(verify_password("LibSecret123", bad))

        # Password byte cap & iteration validation
        self.assertFalse(verify_password("a" * 257, hashed))
        for bad_iter in (True, False, 0, 9_999, 2_000_001):
            with self.assertRaises(ValueError):
                hash_password("LibSecret123", iterations=bad_iter)
        with self.assertRaises(ValueError):
            hash_password("   ")
        with self.assertRaises(ValueError):
            hash_password("a" * 257)

        # valid_password checks
        self.assertTrue(valid_password("secret123"))
        self.assertTrue(valid_password("a" * 256))
        self.assertFalse(valid_password("12345"))
        self.assertFalse(valid_password("      "))
        self.assertFalse(valid_password("a" * 257))
        self.assertFalse(valid_password("密" * 86))  # 258 UTF-8 bytes

    def test_principal_permissions_and_helpers(self):
        self.assertEqual(set(PERMISSION_LABELS.keys()), set(ALL_LIBRARIAN_PERMISSIONS))
        self.assertEqual(
            normalize_permissions([PERM_REVIEW_PRESET, "unknown", PERM_VIEW_WORKBENCH, PERM_REVIEW_PRESET]),
            (PERM_VIEW_WORKBENCH, PERM_REVIEW_PRESET),
        )
        self.assertTrue(valid_username("lib_01.a-b"))
        self.assertTrue(valid_username("ab"))
        self.assertFalse(valid_username("a"))
        self.assertFalse(valid_username("bad user"))
        self.assertFalse(valid_username("x" * 33))
        for bad_user in ("..", "a..b", ".hidden", "-dash", "_under", "alice\n"):
            self.assertFalse(valid_username(bad_user), f"expected invalid username for {bad_user!r}")

        admin = DashboardPrincipal(
            username="root", display_name="管理员", role="admin", permissions=frozenset(), source="env_admin"
        )
        self.assertTrue(admin.is_admin)
        self.assertTrue(admin.has_permission(PERM_REVIEW_PRESET))

        lib = DashboardPrincipal(
            username="zhang",
            display_name="张馆员",
            role="librarian",
            permissions=frozenset({PERM_VIEW_WORKBENCH, PERM_REPLY_READER}),
            source="db",
        )
        self.assertFalse(lib.is_admin)
        self.assertTrue(lib.has_permission(PERM_REPLY_READER))
        self.assertFalse(lib.has_permission(PERM_REVIEW_PRESET))

        tok = generate_session_token()
        self.assertGreaterEqual(len(tok), 32)
        self.assertEqual(len(hash_session_token(tok)), 64)


class Step5StoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "support.db"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    @staticmethod
    def _epoch_utc8(year: int, month: int, day: int, hour: int, minute: int = 0) -> float:
        return datetime(year, month, day, hour, minute, tzinfo=_UTC8).timestamp()

    def test_account_delete_migration_preserves_existing_users(self):
        store = SupportStore(self.db_path)
        store.create_dashboard_user(username="legacy_user", password="legacy-password")
        store.close()
        conn = sqlite3.connect(self.db_path)
        try:
            with conn:
                conn.execute("ALTER TABLE dashboard_users DROP COLUMN deleted_by")
                conn.execute("ALTER TABLE dashboard_users DROP COLUMN deleted_at_utc")
                conn.execute("UPDATE schema_meta SET value = '16' WHERE key = 'schema_version'")
        finally:
            conn.close()
        store = SupportStore(self.db_path)
        try:
            self.assertIsNotNone(store.verify_dashboard_user("legacy_user", "legacy-password"))
            self.assertEqual(
                store.delete_dashboard_user("legacy_user", operator="admin", has_bootstrap_admin=True),
                "deleted",
            )
            self.assertIsNone(store.get_dashboard_user("legacy_user"))
        finally:
            store.close()

    def test_v4_to_v5_schema_migration(self):
        conn = sqlite3.connect(self.db_path)
        conn.executescript(
            """
            CREATE TABLE schema_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE staff_cases (
                case_id INTEGER PRIMARY KEY AUTOINCREMENT,
                account_id TEXT NOT NULL, reader_id TEXT NOT NULL,
                source_batch_id INTEGER, source_event_seq INTEGER,
                case_kind TEXT NOT NULL DEFAULT 'staff_todo',
                status TEXT NOT NULL DEFAULT 'open',
                summary TEXT NOT NULL, latest_message TEXT NOT NULL,
                created_at_epoch REAL NOT NULL, created_at_utc TEXT NOT NULL,
                updated_at_epoch REAL NOT NULL, updated_at_utc TEXT NOT NULL,
                closed_at_utc TEXT, resolution_note TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE staff_case_messages (
                item_id INTEGER PRIMARY KEY AUTOINCREMENT,
                case_id INTEGER NOT NULL,
                batch_id INTEGER, event_seq INTEGER,
                sender_role TEXT NOT NULL, content TEXT NOT NULL,
                created_at_epoch REAL NOT NULL, created_at_utc TEXT NOT NULL
            );
            CREATE TABLE outbound_replies (
                reply_id INTEGER PRIMARY KEY AUTOINCREMENT,
                account_id TEXT NOT NULL, reader_id TEXT NOT NULL,
                trigger_kind TEXT NOT NULL, trigger_ref_id INTEGER,
                content TEXT NOT NULL, delivery_mode TEXT NOT NULL, status TEXT NOT NULL,
                errcode INTEGER, errmsg TEXT NOT NULL DEFAULT '', duration_ms INTEGER,
                created_at_epoch REAL NOT NULL, created_at_utc TEXT NOT NULL
            );
            INSERT INTO schema_meta(key, value) VALUES('schema_version', '4');
            INSERT INTO staff_cases(
                account_id, reader_id, case_kind, status, summary, latest_message,
                created_at_epoch, created_at_utc, updated_at_epoch, updated_at_utc
            ) VALUES ('gh_v4', 'o_v4_reader', 'staff_todo', 'open', '旧版工单', '旧内容',
                      1700000000.0, '2023-11-14T22:13:20+00:00',
                      1700000000.0, '2023-11-14T22:13:20+00:00');
            """
        )
        conn.commit()
        conn.close()

        store = SupportStore(self.db_path)
        try:
            self.assertGreaterEqual(SCHEMA_VERSION, 5)
            self.assertEqual(store.overview_metrics()["schema_version"], SCHEMA_VERSION)

            # Verify migrated columns and new tables exist.
            cases = store.list_staff_cases(status="open")
            self.assertEqual(len(cases), 1)
            self.assertEqual(cases[0]["closed_by"], "")

            closed = store.close_staff_case(
                cases[0]["case_id"], resolution_note="已解决", closed_by="lib_chen"
            )
            self.assertIsNotNone(closed)
            assert closed is not None
            self.assertEqual(closed.closed_by, "lib_chen")
            self.assertEqual(closed.to_dict()["closed_by"], "lib_chen")

            rid = store.record_outbound_reply(
                account_id="gh_v4",
                reader_id="o_v4_reader",
                trigger_kind="staff_dashboard_reply",
                trigger_ref_id=1,
                content="已为您处理",
                delivery_mode="live",
                status="sent",
                operator_username="lib_chen",
            )
            self.assertGreater(rid, 0)
            replies = store.list_outbound_replies(limit=5)
            self.assertEqual(replies[0]["operator_username"], "lib_chen")

            # New tables work cleanly after migration.
            user = store.create_dashboard_user(username="lib_chen", password="password123")
            self.assertEqual(user["username"], "lib_chen")
            draft = store.create_preset_draft(title="测试模板", preset_id="test_1", created_by="lib_chen")
            self.assertEqual(draft["draft_id"], 1)
        finally:
            store.close()

    def test_dashboard_user_rbac_and_session_lifecycle(self):
        clock = FakeClock(1_800_000_000.0)
        store = SupportStore(self.db_path, clock=clock)
        try:
            # Validation errors.
            with self.assertRaises(ValueError):
                store.create_dashboard_user(username="x", password="password123")
            with self.assertRaises(ValueError):
                store.create_dashboard_user(username="valid_user", password="123")
            with self.assertRaises(ValueError):
                store.create_dashboard_user(username="valid_user", password="password123", role="superuser")

            u = store.create_dashboard_user(
                username="lib_wang",
                password="secret123",
                display_name="王馆员",
                role="librarian",
            )
            self.assertNotIn("password_hash", u)
            self.assertEqual(tuple(u["permissions"]), DEFAULT_LIBRARIAN_PERMISSIONS)
            self.assertTrue(u["is_active"])
            self.assertIsNone(u["last_login_utc"])

            # Duplicate username rejected.
            with self.assertRaises(ValueError):
                store.create_dashboard_user(username="lib_wang", password="another_password")

            # List & get never expose password_hash.
            listed = store.list_dashboard_users()
            self.assertEqual(len(listed), 1)
            self.assertNotIn("password_hash", listed[0])
            fetched = store.get_dashboard_user("lib_wang")
            self.assertIsNotNone(fetched)
            assert fetched is not None
            self.assertNotIn("password_hash", fetched)

            # Verify password & check last_login_utc update.
            self.assertIsNone(store.verify_dashboard_user("lib_wang", "wrongpass"))
            principal = store.verify_dashboard_user("lib_wang", "secret123")
            self.assertIsNotNone(principal)
            assert principal is not None
            self.assertEqual(principal.username, "lib_wang")
            self.assertEqual(principal.source, "db")
            self.assertTrue(principal.has_permission(PERM_REPLY_READER))
            self.assertFalse(principal.has_permission(PERM_REVIEW_PRESET))
            self.assertIsNotNone(store.get_dashboard_user("lib_wang")["last_login_utc"])

            # Session creation, lookup, expiry, and purge.
            tok1 = store.create_dashboard_session("lib_wang", "librarian", ttl_seconds=600)
            tok2 = store.create_dashboard_session("lib_wang", "librarian", ttl_seconds=1200)
            sess1 = store.get_dashboard_session(tok1)
            self.assertIsNotNone(sess1)
            assert sess1 is not None
            self.assertEqual(sess1["username"], "lib_wang")
            self.assertEqual(sess1["role"], "librarian")

            clock.advance(601)
            # tok1 expired and auto-deleted on lookup; tok2 still active.
            self.assertIsNone(store.get_dashboard_session(tok1))
            self.assertIsNotNone(store.get_dashboard_session(tok2))

            # Explicit delete.
            store.delete_dashboard_session(tok2)
            self.assertIsNone(store.get_dashboard_session(tok2))

            # Disabling user invalidates all active sessions & blocks login.
            tok3 = store.create_dashboard_session("lib_wang", "librarian", ttl_seconds=3600)
            updated = store.update_dashboard_user(
                "lib_wang",
                display_name="王老师",
                permissions=[PERM_VIEW_WORKBENCH, PERM_REVIEW_PRESET, "bogus"],
                is_active=False,
            )
            self.assertIsNotNone(updated)
            assert updated is not None
            self.assertEqual(updated["display_name"], "王老师")
            self.assertEqual(updated["permissions"], [PERM_VIEW_WORKBENCH, PERM_REVIEW_PRESET])
            self.assertFalse(updated["is_active"])
            self.assertIsNone(store.get_dashboard_session(tok3))
            self.assertIsNone(store.verify_dashboard_user("lib_wang", "secret123"))

            # Re-enable and change password -> invalidates active sessions.
            store.update_dashboard_user("lib_wang", is_active=True)
            tok4 = store.create_dashboard_session("lib_wang", "librarian", ttl_seconds=3600)
            with self.assertRaises(ValueError):
                store.set_dashboard_user_password("lib_wang", "short")
            self.assertFalse(store.set_dashboard_user_password("missing_user", "newpass123"))
            self.assertTrue(store.set_dashboard_user_password("lib_wang", "newpass123"))
            self.assertIsNone(store.get_dashboard_session(tok4))
            self.assertIsNone(store.verify_dashboard_user("lib_wang", "secret123"))
            self.assertIsNotNone(store.verify_dashboard_user("lib_wang", "newpass123"))

            # Purge expired sessions.
            tok_short = store.create_dashboard_session("lib_wang", "librarian", ttl_seconds=60)
            tok_long = store.create_dashboard_session("lib_wang", "librarian", ttl_seconds=3600)
            clock.advance(120)
            purged = store.purge_expired_sessions()
            self.assertEqual(purged, 1)
            self.assertIsNone(store.get_dashboard_session(tok_short))
            self.assertIsNotNone(store.get_dashboard_session(tok_long))

            # get_dashboard_session does NOT write last_seen_epoch on read
            before_row = store._conn.execute(
                "SELECT last_seen_epoch FROM dashboard_sessions WHERE token_hash = ?",
                (hash_session_token(tok_long),),
            ).fetchone()
            clock.advance(500)
            self.assertIsNotNone(store.get_dashboard_session(tok_long))
            after_row = store._conn.execute(
                "SELECT last_seen_epoch FROM dashboard_sessions WHERE token_hash = ?",
                (hash_session_token(tok_long),),
            ).fetchone()
            self.assertEqual(float(before_row["last_seen_epoch"]), float(after_row["last_seen_epoch"]))

            # Changing role invalidates all active sessions!
            store.update_dashboard_user("lib_wang", role="admin")
            self.assertIsNone(store.get_dashboard_session(tok_long))
            self.assertFalse(hasattr(store, "delete_user_sessions"))

            # Whitespace-only or oversized password rejected by create / reset
            with self.assertRaises(ValueError):
                store.create_dashboard_user(username="ws_user", password="      ")
            with self.assertRaises(ValueError):
                store.set_dashboard_user_password("lib_wang", "a" * 257)
        finally:
            store.close()

    def test_sso_migration_keeps_legacy_accounts_unbound_and_enforces_uniqueness(self):
        with SupportStore(self.db_path) as store:
            store.create_dashboard_user(username="legacy_user", password="legacy-password")
            with store._conn as conn:
                conn.execute("DROP INDEX idx_dashboard_users_sso_username")
                conn.execute("ALTER TABLE dashboard_users DROP COLUMN sso_username")
                conn.execute("UPDATE schema_meta SET value = '21' WHERE key = 'schema_version'")

        with SupportStore(self.db_path) as store:
            self.assertIsNone(store.get_dashboard_user("legacy_user")["sso_username"])
            self.assertIsNone(store.create_dashboard_sso_session("legacy_user", ttl_seconds=60))
            self.assertIsNotNone(store.verify_dashboard_user("legacy_user", "legacy-password"))
            other = store.create_dashboard_user(username="other_user", password="other-password")
            self.assertIsNone(other["sso_username"])
            bound = store.update_dashboard_user("legacy_user", sso_username=" 9X.Test_1-A ")
            self.assertEqual(bound["sso_username"], "9x.test_1-a")
            self.assertEqual([u["sso_username"] for u in store.list_dashboard_users()], ["9x.test_1-a", None])
            with self.assertRaises(SSOUsernameError):
                store.create_dashboard_user(username="third_user", password="third-password", sso_username="9x.Test_1-a")
            self.assertIsNone(store.get_dashboard_user("third_user"))

        with SupportStore(self.db_path) as store:
            result = store.create_dashboard_sso_session("9X.TEST_1-A", ttl_seconds=60)
            self.assertIsNotNone(result)
            self.assertEqual(result[0].username, "legacy_user")

    def test_v23_to_v24_schema_migration_preserves_text_department(self):
        with SupportStore(self.db_path) as store:
            store.create_dashboard_user(username="legacy_user", password="secret123")
            with store._conn:
                store._conn.execute(
                    "UPDATE schema_meta SET value = '23' WHERE key = 'schema_version'"
                )

        with SupportStore(self.db_path) as store:
            self.assertEqual(SCHEMA_VERSION, 24)
            self.assertEqual(store.overview_metrics()["schema_version"], 24)
            department = next(
                row for row in store._conn.execute("PRAGMA table_info(dashboard_users)")
                if row["name"] == "department"
            )
            self.assertEqual(department["type"], "TEXT")
            self.assertIsNotNone(store.get_dashboard_user("legacy_user"))

    def test_sso_email_v22_migration_and_nocase_uniqueness(self):
        with SupportStore(self.db_path) as store:
            store.create_dashboard_user(username="legacy_one", password="secret123")
            store.create_dashboard_user(username="legacy_two", password="secret123")

        conn = sqlite3.connect(self.db_path)
        try:
            with conn:
                conn.execute("DROP INDEX IF EXISTS idx_dashboard_users_sso_email")
                conn.execute("ALTER TABLE dashboard_users DROP COLUMN sso_email")
                conn.execute("UPDATE schema_meta SET value = '22' WHERE key = 'schema_version'")
        finally:
            conn.close()

        with SupportStore(self.db_path) as store:
            self.assertEqual(store.overview_metrics()["schema_version"], SCHEMA_VERSION)
            self.assertIsNotNone(store.verify_dashboard_user("legacy_one", "secret123"))
            self.assertEqual(store.get_dashboard_user("legacy_one")["sso_email"], None)
            self.assertEqual(store.get_dashboard_user("legacy_two")["sso_email"], None)
            with store._conn:
                store._conn.execute(
                    "UPDATE dashboard_users SET sso_email = 'Staff@stu.edu.cn' WHERE username = 'legacy_one'"
                )
                with self.assertRaises(sqlite3.IntegrityError):
                    store._conn.execute(
                        "UPDATE dashboard_users SET sso_email = 'staff@stu.edu.cn' WHERE username = 'legacy_two'"
                    )

    def test_dashboard_staff_import_is_atomic_and_immutable(self):
        with SupportStore(self.db_path) as store:
            with self.assertRaises(ValueError):
                store.import_dashboard_staff([
                    ("new.user@stu.edu.cn", "新馆员", "technology"),
                    ("NEW.USER@stu.edu.cn", "重复馆员", "office"),
                ])
            self.assertEqual(store.list_dashboard_users(), [])

            self.assertEqual(
                store.import_dashboard_staff([("new.user@stu.edu.cn", "新馆员", "technology")]),
                (1, 0),
            )
            user = store.list_dashboard_users()[0]
            username = user["username"]
            self.assertTrue(username.startswith("stu_"))
            self.assertTrue(valid_username(username))
            self.assertEqual(user["sso_email"], "new.user@stu.edu.cn")
            self.assertEqual(user["sso_username"], None)
            self.assertEqual(user["display_name"], "新馆员")
            self.assertEqual(user["department"], "technology")
            self.assertEqual(user["role"], "librarian")
            self.assertEqual(tuple(user["permissions"]), DEFAULT_LIBRARIAN_PERMISSIONS)
            self.assertNotIn("password_hash", user)
            self.assertIsNone(store.verify_dashboard_user(username, "LocalPassword#123"))
            self.assertFalse(store.set_dashboard_user_password(username, "LocalPassword#123"))
            self.assertEqual(
                store.change_dashboard_user_password(username, "LocalPassword#123", "OtherPassword#123"),
                "not_found",
            )
            with self.assertRaises(SSOUsernameError):
                store.update_dashboard_user(username, sso_username="campus.user")
            with self.assertRaises(ValueError):
                store.update_dashboard_user(username, role="admin")

            store.update_dashboard_user(username, permissions=[PERM_VIEW_WORKBENCH])
            self.assertEqual(store.get_dashboard_user(username)["permissions"], [PERM_VIEW_WORKBENCH])
            updated = store.update_dashboard_user(username, department="other")
            self.assertEqual(updated["department"], "other")
            self.assertEqual(
                store.import_dashboard_staff([("NEW.USER@stu.edu.cn", "覆盖名", "office")]),
                (0, 1),
            )
            user = store.get_dashboard_user(username)
            self.assertEqual(user["display_name"], "新馆员")
            self.assertEqual(user["department"], "other")
            self.assertEqual(user["permissions"], [PERM_VIEW_WORKBENCH])

    def test_dashboard_staff_can_set_own_department(self):
        clock = FakeClock()
        with SupportStore(self.db_path, clock=clock) as store:
            store.import_dashboard_staff([("self.user@stu.edu.cn", "本人", "technology")])
            username = store.list_dashboard_users()[0]["username"]
            before = store.get_dashboard_user(username)
            _, old_token = store.create_dashboard_sso_session(
                "self.user", ttl_seconds=60, email="self.user@stu.edu.cn"
            )
            other_token = store.create_dashboard_session(username, "librarian", ttl_seconds=60)

            clock.advance(1)
            updated = store.set_dashboard_user_department(username, "other")
            self.assertEqual(updated["department"], "other")
            self.assertNotIn("password_hash", updated)
            self.assertGreater(updated["updated_at_utc"], before["updated_at_utc"])
            self.assertIsNone(store.get_dashboard_session(old_token))
            self.assertIsNone(store.get_dashboard_session(other_token))

            _, current_token = store.create_dashboard_sso_session(
                "self.user", ttl_seconds=60, email="self.user@stu.edu.cn"
            )
            unchanged = store.set_dashboard_user_department(username, "other")
            self.assertEqual(unchanged["updated_at_utc"], updated["updated_at_utc"])
            self.assertIsNotNone(store.get_dashboard_session(current_token))

            for invalid in ("", "unknown", None):
                with self.subTest(invalid=invalid):
                    with self.assertRaises(ValueError):
                        store.set_dashboard_user_department(username, invalid)
            self.assertEqual(store.get_dashboard_user(username)["department"], "other")
            self.assertIsNotNone(store.get_dashboard_session(current_token))

            store.create_dashboard_user(username="local_user", password="secret123")
            store.create_dashboard_user(username="local_admin", password="secret123", role="admin")
            self.assertIsNone(store.set_dashboard_user_department("local_user", "office"))
            self.assertIsNone(store.set_dashboard_user_department("local_admin", "office"))
            store.import_dashboard_staff([("roster.admin@stu.edu.cn", "名单管理员", "office")])
            roster_admin = store.list_dashboard_users()[-1]
            with store._conn:
                store._conn.execute(
                    "UPDATE dashboard_users SET role = 'admin' WHERE username = ?",
                    (roster_admin["username"],),
                )
            self.assertIsNone(store.set_dashboard_user_department(roster_admin["username"], "other"))

            store.update_dashboard_user(username, is_active=False)
            self.assertIsNone(store.set_dashboard_user_department(username, "office"))

    def test_dashboard_staff_cas_requires_matching_email_and_fixed_username(self):
        with SupportStore(self.db_path) as store:
            manual = store.create_dashboard_user(
                username="manual_bind", password="secret123", sso_username="campus.user"
            )
            self.assertIsNotNone(store.create_dashboard_sso_session(
                "campus.user", ttl_seconds=60, email="manual.user@stu.edu.cn"
            ))
            self.assertEqual(manual["sso_username"], "campus.user")
            store.import_dashboard_staff([("roster.user@stu.edu.cn", "名单馆员", None)])
            roster_user = store.list_dashboard_users()[-1]
            username = roster_user["username"]

            self.assertIsNone(store.create_dashboard_sso_session(
                "campus.user", ttl_seconds=60, email="roster.user@stu.edu.cn"
            ))
            self.assertIsNone(store.get_dashboard_user(username)["sso_username"])
            result = store.create_dashboard_sso_session(
                "Campus.Roster", ttl_seconds=60, email="ROSTER.USER@stu.edu.cn"
            )
            self.assertIsNotNone(result)
            principal, token = result
            self.assertEqual(principal.source, "roster")
            self.assertEqual(principal.username, username)
            self.assertEqual(store.get_dashboard_user(username)["sso_username"], "campus.roster")
            self.assertEqual(store.get_dashboard_session(token)["username"], username)
            self.assertIsNone(store.create_dashboard_sso_session(
                "campus.roster", ttl_seconds=60, email="wrong.user@stu.edu.cn"
            ))
            self.assertIsNone(store.create_dashboard_sso_session(
                "changed.campus", ttl_seconds=60, email="roster.user@stu.edu.cn"
            ))
            self.assertIsNone(store.create_dashboard_sso_session("campus.roster", ttl_seconds=60))

    def test_dashboard_staff_disable_delete_and_reimport(self):
        with SupportStore(self.db_path) as store:
            self.assertEqual(
                store.import_dashboard_staff([("return.user@stu.edu.cn", "原馆员", "circulation")]),
                (1, 0),
            )
            old_user = store.list_dashboard_users()[0]
            old_username = old_user["username"]
            first = store.create_dashboard_sso_session(
                "returning.user", ttl_seconds=60, email="return.user@stu.edu.cn"
            )
            self.assertEqual(first[0].source, "roster")
            _, token = first

            store.update_dashboard_user(old_username, is_active=False)
            self.assertIsNone(store.get_dashboard_session(token))
            self.assertIsNone(store.create_dashboard_sso_session(
                "returning.user", ttl_seconds=60, email="return.user@stu.edu.cn"
            ))
            self.assertEqual(
                store.import_dashboard_staff([("return.user@stu.edu.cn", "覆盖名", "office")]),
                (0, 1),
            )
            self.assertFalse(store.get_dashboard_user(old_username)["is_active"])

            self.assertEqual(
                store.delete_dashboard_user(old_username, operator="admin", has_bootstrap_admin=True),
                "deleted",
            )
            old_row = store._conn.execute(
                "SELECT username, display_name, sso_email, deleted_at_utc FROM dashboard_users WHERE username = ?",
                (old_username,),
            ).fetchone()
            self.assertEqual(old_row["username"], old_username)
            self.assertEqual(old_row["display_name"], "原馆员")
            self.assertIsNone(old_row["sso_email"])
            self.assertIsNotNone(old_row["deleted_at_utc"])

            self.assertEqual(
                store.import_dashboard_staff([("return.user@stu.edu.cn", "新馆员", "office")]),
                (1, 0),
            )
            new_user = store.list_dashboard_users()[0]
            self.assertNotEqual(new_user["username"], old_username)
            self.assertEqual(new_user["display_name"], "新馆员")
            self.assertEqual(new_user["department"], "office")
            next_login = store.create_dashboard_sso_session(
                "new.cas.user", ttl_seconds=60, email="return.user@stu.edu.cn"
            )
            self.assertEqual(next_login[0].source, "roster")
            self.assertEqual(next_login[0].username, new_user["username"])

    def test_sso_binding_rejects_invalid_and_duplicate_names_without_partial_updates(self):
        with SupportStore(self.db_path) as store:
            with self.assertRaises(SSOUsernameError):
                store.create_dashboard_user(username="bad_user", password="secret123", sso_username="user@example.edu")
            created = store.create_dashboard_user(username="first", password="secret123", sso_username=" A ")
            self.assertEqual(created["sso_username"], "a")
            store.create_dashboard_user(username="second", password="secret123", sso_username="B" * 64)
            token = store.create_dashboard_session("first", "librarian")
            for invalid in ("_bad", ".bad", "-bad", "a b", "a@stu.edu.cn", "a/b", "K", "x" * 65):
                with self.subTest(invalid=invalid):
                    with self.assertRaises(SSOUsernameError):
                        store.update_dashboard_user("first", sso_username=invalid)
                    self.assertIsNone(store.create_dashboard_sso_session(invalid, ttl_seconds=60))
            for empty in ("", " \t ", None):
                self.assertIsNone(store.create_dashboard_sso_session(empty, ttl_seconds=60))
            with self.assertRaises(SSOUsernameError):
                store.update_dashboard_user("first", sso_username=" b" + "B" * 63, is_active=False)
            first = store.get_dashboard_user("first")
            self.assertIsNone(first["last_login_utc"])
            self.assertTrue(first["is_active"])
            self.assertEqual(first["sso_username"], "a")
            self.assertIsNotNone(store.get_dashboard_session(token))
            updated = store.update_dashboard_user("first", display_name="新显示名", sso_username=None)
            self.assertEqual(updated["sso_username"], "a")
            store.update_dashboard_user("first", sso_username=" A ")
            self.assertIsNotNone(store.get_dashboard_session(token))

    def test_sso_session_uses_local_permissions_and_revokes_on_rebind_unbind_or_delete(self):
        clock = FakeClock()
        with SupportStore(self.db_path, clock=clock) as store:
            store.create_dashboard_user(
                username="staff", password="secret123", display_name="测试馆员", department="technology",
                permissions=[PERM_VIEW_WORKBENCH], sso_username="Campus.Id",
            )
            store.create_dashboard_user(username="campus.id", password="secret456")
            self.assertIsNone(store.create_dashboard_sso_session("staff", ttl_seconds=60))
            principal, token = store.create_dashboard_sso_session(" CAMPUS.ID ", ttl_seconds=60)
            self.assertEqual(principal, DashboardPrincipal(
                username="staff", display_name="测试馆员", role="librarian", source="db",
                permissions=frozenset({PERM_VIEW_WORKBENCH}), department="technology",
            ))
            self.assertIsNotNone(store.get_dashboard_user("staff")["last_login_utc"])
            self.assertIsNone(store.get_dashboard_user("campus.id")["last_login_utc"])
            self.assertEqual(store.get_dashboard_session(token)["expires_at_epoch"], clock() + 60)
            local_token = store.create_dashboard_session("staff", "librarian")
            other_token = store.create_dashboard_session("campus.id", "librarian")
            store.update_dashboard_user("staff", sso_username="new.id")
            self.assertIsNone(store.get_dashboard_session(token))
            self.assertIsNone(store.get_dashboard_session(local_token))
            self.assertIsNotNone(store.get_dashboard_session(other_token))
            self.assertIsNone(store.create_dashboard_sso_session("campus.id", ttl_seconds=60))
            _, rebound = store.create_dashboard_sso_session("new.id", ttl_seconds=60)
            cleared = store.update_dashboard_user("staff", sso_username="")
            self.assertIsNone(cleared["sso_username"])
            self.assertIsNone(store.get_dashboard_session(rebound))
            self.assertIsNone(store.create_dashboard_sso_session("new.id", ttl_seconds=60))
            store.update_dashboard_user("campus.id", sso_username="new.id")
            self.assertIsNone(store.get_dashboard_session(other_token))
            _, reassigned = store.create_dashboard_sso_session("new.id", ttl_seconds=60)
            self.assertEqual(store.get_dashboard_session(reassigned)["username"], "campus.id")
            store.delete_dashboard_user("campus.id", operator="admin", has_bootstrap_admin=True)
            self.assertIsNone(store.get_dashboard_session(reassigned))
            self.assertIsNone(store.create_dashboard_sso_session("new.id", ttl_seconds=60))
            store.update_dashboard_user("staff", sso_username="new.id", is_active=False)
            self.assertIsNone(store.create_dashboard_sso_session("new.id", ttl_seconds=60))
            store.update_dashboard_user("staff", is_active=True)
            _, expiring = store.create_dashboard_sso_session("new.id", ttl_seconds=60)
            clock.advance(60)
            self.assertIsNone(store.get_dashboard_session(expiring))

    def test_sso_rejects_bootstrap_accounts_but_keeps_db_admin_permissions(self):
        with SupportStore(self.db_path) as store:
            for local, campus in (("AdMiN", "campus1"), ("LIBRARIAN", "campus2")):
                store.create_dashboard_user(username=local, password="secret123", sso_username=campus)
                self.assertIsNone(store.create_dashboard_sso_session(campus, ttl_seconds=60))
                self.assertIsNone(store.get_dashboard_user(local)["last_login_utc"])
            store.create_dashboard_user(
                username="db_admin", password="secret123", role="admin", permissions=[], sso_username="campus3",
            )
            principal, admin_token = store.create_dashboard_sso_session("campus3", ttl_seconds=60)
            self.assertTrue(principal.is_admin)
            self.assertEqual(principal.permissions, frozenset(ALL_LIBRARIAN_PERMISSIONS))
            store.update_dashboard_user(
                "db_admin", role="librarian", permissions=[PERM_REPLY_READER], department="office",
                has_bootstrap_admin=True,
            )
            self.assertIsNone(store.get_dashboard_session(admin_token))
            staff, new_token = store.create_dashboard_sso_session("campus3", ttl_seconds=60)
            self.assertEqual(staff.permissions, frozenset({PERM_REPLY_READER}))
            self.assertEqual(staff.department, "office")
            self.assertFalse(staff.is_admin)
            self.assertEqual(store.get_dashboard_session(new_token)["role"], "librarian")

    def test_sso_failed_session_insert_rolls_back_login_time(self):
        with SupportStore(self.db_path) as store:
            store.create_dashboard_user(username="staff", password="secret123", sso_username="campus1")
            existing = store.create_dashboard_session("staff", "librarian")
            with patch("support_backend.db.generate_session_token", return_value=existing):
                with self.assertRaises(sqlite3.IntegrityError):
                    store.create_dashboard_sso_session("campus1", ttl_seconds=60)
            self.assertIsNone(store.get_dashboard_user("staff")["last_login_utc"])
            self.assertIsNotNone(store.get_dashboard_session(existing))

    def test_verify_dashboard_user_releases_lock_and_uses_dummy_hash_timing_oracle_guard(self):
        clock = FakeClock(1_800_000_000.0)
        with SupportStore(self.db_path, clock=clock) as store:
            store.create_dashboard_user(username="active_u", password="secret123", role="librarian")
            store.create_dashboard_user(username="disabled_u", password="secret123", role="librarian", is_active=False)

            seen_hashes: list[str] = []
            lock_acquired_in_other_thread: list[bool] = []

            def spy_verify(pw: str, stored_hash: str) -> bool:
                seen_hashes.append(stored_hash)
                result_holder: list[bool] = []

                def probe_lock() -> None:
                    acquired = store._lock.acquire(blocking=False)
                    if acquired:
                        store._lock.release()
                    result_holder.append(acquired)

                t = threading.Thread(target=probe_lock)
                t.start()
                t.join(timeout=2.0)
                lock_acquired_in_other_thread.append(bool(result_holder and result_holder[0]))
                return verify_password(pw, stored_hash)

            with patch("support_backend.db.verify_password", side_effect=spy_verify):
                self.assertIsNone(store.verify_dashboard_user("nonexistent_u", "secret123"))
                self.assertIsNone(store.verify_dashboard_user("disabled_u", "secret123"))
                principal = store.verify_dashboard_user("active_u", "secret123")
                self.assertIsNotNone(principal)

            # Lock was NOT held during verify_password for any of the 3 calls!
            self.assertEqual(lock_acquired_in_other_thread, [True, True, True])
            # Unknown and inactive users BOTH ran verify_password against DUMMY_PASSWORD_HASH!
            self.assertEqual(seen_hashes[0], DUMMY_PASSWORD_HASH)
            self.assertEqual(seen_hashes[1], DUMMY_PASSWORD_HASH)
            self.assertNotEqual(seen_hashes[2], DUMMY_PASSWORD_HASH)

    def test_reader_reply_quota_window_exhaustion_and_menu_events(self):
        clock = FakeClock(1_800_000_000.0)
        store = SupportStore(self.db_path, clock=clock)
        try:
            # No inbound messages at all.
            q0 = store.get_reader_reply_quota("gh_lib", "o_reader_1")
            self.assertEqual(
                q0,
                {
                    "window_open": False,
                    "window_remaining_seconds": 0,
                    "sent_in_window": 0,
                    "quota_limit": WECHAT_INTERACTION_QUOTA_LIMIT,
                    "quota_remaining": 0,
                    "remaining_quota": 0,
                    "can_reply": False,
                    "blocked_reason": "no_inbound",
                },
            )
            self.assertNotIn("reader_id", q0)

            # Menu / subscribe events must NOT open the 48h reply window.
            store.ingest_event(
                {
                    "transport": "cloud",
                    "msg_type": "event",
                    "event": "CLICK",
                    "from_user": "o_reader_1",
                    "to_user": "gh_lib",
                    "content": "",
                },
                classify_message(msg_type="event", content="", event="CLICK"),
            )
            q_event = store.get_reader_reply_quota("gh_lib", "o_reader_1")
            self.assertFalse(q_event["can_reply"])
            self.assertEqual(q_event["blocked_reason"], "no_inbound")

            # Reader sends a real text message -> opens 48h window with 5/5 quota.
            ing = store.ingest_event(
                {
                    "transport": "cloud",
                    "msg_type": "text",
                    "event": "",
                    "msg_id": "m1",
                    "from_user": "o_reader_1",
                    "to_user": "gh_lib",
                    "content": "请问借书证丢了怎么办",
                },
                classify_message("text", "请问借书证丢了怎么办"),
            )
            q_fresh = store.get_reader_reply_quota("gh_lib", "o_reader_1")
            self.assertTrue(q_fresh["window_open"])
            self.assertEqual(q_fresh["window_remaining_seconds"], WECHAT_INTERACTION_WINDOW_SECONDS)
            self.assertEqual(q_fresh["sent_in_window"], 0)
            self.assertEqual(q_fresh["quota_remaining"], 5)
            self.assertTrue(q_fresh["can_reply"])
            self.assertEqual(q_fresh["blocked_reason"], "")

            # Shadow and failed replies leave the quota unchanged.
            store.record_outbound_reply(
                account_id="gh_lib",
                reader_id="o_reader_1",
                trigger_kind="staff_dashboard_reply",
                trigger_ref_id=ing.seq,
                content="shadow reply",
                delivery_mode="shadow",
                status="shadow",
                operator_username="lib_a",
            )
            store.record_outbound_reply(
                account_id="gh_lib",
                reader_id="o_reader_1",
                trigger_kind="staff_dashboard_reply",
                trigger_ref_id=ing.seq,
                content="failed reply",
                delivery_mode="live",
                status="failed",
                operator_username="lib_a",
            )
            self.assertEqual(store.get_reader_reply_quota("gh_lib", "o_reader_1")["sent_in_window"], 0)
            self.assertEqual(store.get_reader_reply_quota("gh_lib", "o_reader_1")["quota_remaining"], 5)

            # Send 5 successful replies -> exhausts 5/5 quota.
            for idx in range(5):
                clock.advance(10)
                store.record_outbound_reply(
                    account_id="gh_lib",
                    reader_id="o_reader_1",
                    trigger_kind="staff_dashboard_reply",
                    trigger_ref_id=ing.seq,
                    content=f"回复{idx + 1}",
                    delivery_mode="live",
                    status="sent",
                    operator_username="lib_a",
                )
            q_exhausted = store.get_reader_reply_quota("gh_lib", "o_reader_1")
            self.assertTrue(q_exhausted["window_open"])
            self.assertEqual(q_exhausted["sent_in_window"], 5)
            self.assertEqual(q_exhausted["quota_remaining"], 0)
            self.assertFalse(q_exhausted["can_reply"])
            self.assertEqual(q_exhausted["blocked_reason"], "quota_exhausted")

            # Verify inbox projects reply_quota & staff_replies without leaking reader_id.
            inbox = store.list_librarian_inbox(limit=10)
            self.assertEqual(len(inbox), 1)
            self.assertEqual(inbox[0]["reply_quota"]["blocked_reason"], "quota_exhausted")
            self.assertEqual(len(inbox[0]["staff_replies"]), 7)
            self.assertEqual(inbox[0]["staff_replies"][-1]["operator_username"], "lib_a")
            self.assertNotIn("reader_id", json.dumps(inbox, ensure_ascii=False))
            self.assertNotIn("o_reader_1", json.dumps(inbox, ensure_ascii=False))

            # Advance past 48h -> window_expired.
            clock.advance(WECHAT_INTERACTION_WINDOW_SECONDS)
            q_expired = store.get_reader_reply_quota("gh_lib", "o_reader_1")
            self.assertFalse(q_expired["window_open"])
            self.assertEqual(q_expired["window_remaining_seconds"], 0)
            self.assertFalse(q_expired["can_reply"])
            self.assertEqual(q_expired["blocked_reason"], "window_expired")

            # Target lookup helpers.
            ev_target = store.get_inbox_event_target(ing.seq)
            self.assertIsNotNone(ev_target)
            assert ev_target is not None
            self.assertEqual(ev_target["reader_id"], "o_reader_1")
            # Menu event seq must return None from get_inbox_event_target.
            self.assertIsNone(store.get_inbox_event_target(1))
        finally:
            store.close()

    def test_reader_reply_quota_reserves_unconfirmed_deliveries_until_next_message(self):
        clock = FakeClock()
        store = SupportStore(self.db_path, clock=clock)
        try:
            event = {
                "transport": "cloud",
                "msg_type": "text",
                "event": "",
                "msg_id": "m1",
                "from_user": "o_reader_1",
                "to_user": "gh_lib",
                "content": "如何续借？",
            }
            category = classify_message("text", event["content"])
            inbound = store.ingest_event(event, category)
            reply = {
                "account_id": "gh_lib",
                "reader_id": "o_reader_1",
                "trigger_kind": "staff_dashboard_reply",
                "trigger_ref_id": inbound.seq,
                "content": "请在借阅记录中续借。",
                "delivery_mode": "direct_https",
            }
            for _ in range(4):
                store.record_outbound_reply(**reply, status="sent")

            attempt = store.record_outbound_reply(**reply, status="sending")
            sending = store.get_reader_reply_quota("gh_lib", "o_reader_1")
            self.assertEqual(sending["sent_in_window"], 4)
            self.assertEqual(sending["remaining_quota"], 0)
            self.assertFalse(sending["can_reply"])

            self.assertTrue(store.finish_outbound_reply(attempt, status="failed"))
            failed = store.get_reader_reply_quota("gh_lib", "o_reader_1")
            self.assertEqual(failed["sent_in_window"], 4)
            self.assertEqual(failed["remaining_quota"], 1)
            self.assertTrue(failed["can_reply"])

            attempt = store.record_outbound_reply(**reply, status="sending")
            self.assertTrue(store.finish_outbound_reply(attempt, status="unknown"))
            unconfirmed = store.get_reader_reply_quota("gh_lib", "o_reader_1")
            self.assertEqual(unconfirmed["sent_in_window"], 4)
            self.assertEqual(unconfirmed["quota_remaining"], 0)
            self.assertEqual(unconfirmed["remaining_quota"], 0)
            self.assertFalse(unconfirmed["can_reply"])
            self.assertEqual(unconfirmed["blocked_reason"], "quota_exhausted")

            clock.advance(60)
            inbound = store.ingest_event({**event, "msg_id": "m2"}, category)
            fresh = store.get_reader_reply_quota("gh_lib", "o_reader_1")
            self.assertEqual(fresh["sent_in_window"], 0)
            self.assertEqual(fresh["remaining_quota"], 5)
            self.assertEqual(fresh["window_remaining_seconds"], WECHAT_INTERACTION_WINDOW_SECONDS)
            self.assertTrue(fresh["can_reply"])

            reply["trigger_ref_id"] = inbound.seq
            attempt = store.record_outbound_reply(**reply, status="sending")
            self.assertTrue(store.finish_outbound_reply(attempt, status="sent"))
            confirmed = store.get_reader_reply_quota("gh_lib", "o_reader_1")
            self.assertEqual(confirmed["sent_in_window"], 1)
            self.assertEqual(confirmed["remaining_quota"], 4)
        finally:
            store.close()

    def test_append_case_reply_open_and_closed_and_analytics_privacy(self):
        now_ep = self._epoch_utc8(2026, 11, 28, 15, 0)
        clock = FakeClock(now_ep)
        store = SupportStore(self.db_path, clock=clock)
        try:
            # Ingest reader messages so 48h window is open for both readers.
            store.ingest_event(
                {
                    "transport": "cloud",
                    "msg_type": "text",
                    "event": "",
                    "msg_id": "m_open",
                    "from_user": "o_secret_open",
                    "to_user": "gh_lib",
                    "content": "自习室门禁卡打不开",
                },
                classify_message("text", "自习室门禁卡打不开"),
                received_at_epoch=now_ep - 600,
            )
            store.ingest_event(
                {
                    "transport": "cloud",
                    "msg_type": "text",
                    "event": "",
                    "msg_id": "m_closed",
                    "from_user": "o_secret_closed",
                    "to_user": "gh_lib",
                    "content": "查收电子资源权限",
                },
                classify_message("text", "查收电子资源权限"),
                received_at_epoch=now_ep - 1800,
            )

            c_open = store.create_staff_case(
                account_id="gh_lib",
                reader_id="o_secret_open",
                summary="门禁问题",
                latest_message="自习室门禁卡打不开",
                now_epoch=now_ep - 600,
            )
            c_closed = store.create_staff_case(
                account_id="gh_lib",
                reader_id="o_secret_closed",
                summary="电子资源权限",
                latest_message="查收电子资源权限",
                now_epoch=now_ep - 1800,
            )
            store.close_staff_case(
                c_closed.case_id,
                resolution_note="已核对开通",
                closed_by="lib_li",
                now_epoch=now_ep - 1200,
            )

            # Append replies to BOTH open and closed cases.
            self.assertTrue(
                store.append_staff_case_reply(
                    c_open.case_id, "请到一楼总台刷新校园卡", operator_username="lib_zhang", now_epoch=now_ep - 300
                )
            )
            self.assertTrue(
                store.append_staff_case_reply(
                    c_closed.case_id, "补充说明：VPN 登录后即可访问", operator_username="lib_li", now_epoch=now_ep - 60
                )
            )
            self.assertFalse(store.append_staff_case_reply(999999, "不存在工单"))
            self.assertFalse(store.append_staff_case_reply(c_open.case_id, "   "))

            # Verify get_staff_case_target returns reader_id for backend sending.
            target = store.get_staff_case_target(c_closed.case_id)
            self.assertIsNotNone(target)
            assert target is not None
            self.assertEqual(target["reader_id"], "o_secret_closed")
            self.assertEqual(target["status"], "closed")

            # Default include_closed=False returns empty closed_cases.
            a_default = store.dashboard_librarian_analytics(now_epoch=now_ep)
            self.assertEqual(a_default["closed_cases"], [])
            self.assertEqual(len(a_default["open_todo"]), 1)
            self.assertTrue(a_default["open_todo"][0]["reply_quota"]["can_reply"])
            self.assertEqual(a_default["open_todo"][0]["messages"][-1]["operator_username"], "lib_zhang")

            # include_closed=True returns closed_cases with closed_by, messages, and reply_quota.
            a_full = store.dashboard_librarian_analytics(now_epoch=now_ep, include_closed=True)
            self.assertEqual(len(a_full["closed_cases"]), 1)
            cc = a_full["closed_cases"][0]
            self.assertEqual(cc["case_id"], c_closed.case_id)
            self.assertEqual(cc["status"], "closed")
            self.assertEqual(cc["closed_by"], "lib_li")
            self.assertEqual(cc["resolution_note"], "已核对开通")
            self.assertTrue(cc["reply_quota"]["can_reply"])
            self.assertEqual(len(cc["messages"]), 3)
            self.assertEqual(cc["messages"][-1]["content"], "补充说明：VPN 登录后即可访问")
            self.assertEqual(cc["messages"][-1]["operator_username"], "lib_li")

            # Zero reader_id / OpenID leakage in analytics payload!
            dumped = json.dumps(a_full, ensure_ascii=False)
            self.assertNotIn("reader_id", dumped)
            self.assertNotIn("o_secret_", dumped)
        finally:
            store.close()

    def test_preset_drafts_full_lifecycle(self):
        clock = FakeClock(1_800_000_000.0)
        store = SupportStore(self.db_path, clock=clock)
        try:
            with self.assertRaises(ValueError):
                store.create_preset_draft(mode="invalid_mode", title="x")

            d1 = store.create_preset_draft(
                source_case_id=12,
                source_event_seq=34,
                source_question="周末几点闭馆？",
                staff_reply="周末 22:00 闭馆。",
                mode="create",
                preset_id="weekend_hours",
                title="周末开放时间",
                aliases=["周末闭馆", "周六周日开放时间", "周末闭馆"],
                applicability="读者咨询周末开闭馆时间时使用",
                body="图书馆周末开放时间为 08:00-22:00。",
                ai_generation_note="新建常规问答模板",
                created_by="lib_zhang",
            )
            self.assertEqual(d1["status"], "draft")
            self.assertEqual(d1["ai_review_status"], "pending")
            self.assertEqual(d1["aliases"], ["周末闭馆", "周六周日开放时间"])

            # Review passes.
            clock.advance(5)
            reviewed = store.set_preset_draft_review(
                d1["draft_id"],
                ai_review_status="passed",
                reasons=[],
                suggestion="内容规范，可发布",
                reviewed_by="admin",
            )
            self.assertIsNotNone(reviewed)
            assert reviewed is not None
            self.assertEqual(reviewed["ai_review_status"], "passed")
            self.assertEqual(reviewed["ai_review_suggestion"], "内容规范，可发布")

            # Editing content resets ai_review_status back to 'pending'.
            clock.advance(5)
            edited = store.update_preset_draft(
                d1["draft_id"],
                body="图书馆周末开放时间为 08:30-22:00。",
                aliases=["周末闭馆", "双休日开放时间"],
            )
            self.assertIsNotNone(edited)
            assert edited is not None
            self.assertEqual(edited["ai_review_status"], "pending")
            self.assertEqual(edited["ai_review_reasons"], [])
            self.assertEqual(edited["ai_review_suggestion"], "")
            self.assertEqual(edited["body"], "图书馆周末开放时间为 08:30-22:00。")

            # Re-review and publish.
            clock.advance(5)
            store.set_preset_draft_review(
                d1["draft_id"],
                ai_review_status="passed",
                reasons=[],
                suggestion="通过",
                reviewed_by="admin",
            )
            published = store.mark_preset_draft_published(d1["draft_id"], reviewed_by="admin")
            self.assertIsNotNone(published)
            assert published is not None
            self.assertEqual(published["status"], "published")
            self.assertIsNotNone(published["published_at_utc"])
            self.assertEqual(published["reviewed_by"], "admin")

            # Create a second draft and reject it.
            clock.advance(5)
            d2 = store.create_preset_draft(
                mode="merge",
                target_preset_id="weekend_hours",
                preset_id="weekend_hours",
                title="周末开放时间（合并）",
                body="含个人学号 20230001 的回复",
                created_by="lib_li",
            )
            rejected = store.reject_preset_draft(
                d2["draft_id"], reviewed_by="admin", reason="包含个人隐私学号"
            )
            self.assertIsNotNone(rejected)
            assert rejected is not None
            self.assertEqual(rejected["status"], "rejected")
            self.assertIn("包含个人隐私学号", rejected["ai_review_reasons"])

            # Filtering by status.
            self.assertEqual(len(store.list_preset_drafts()), 2)
            self.assertEqual(len(store.list_preset_drafts(status="published")), 1)
            self.assertEqual(len(store.list_preset_drafts(status="rejected")), 1)
            self.assertEqual(store.get_preset_draft(d2["draft_id"])["status"], "rejected")
            self.assertIsNone(store.get_preset_draft(99999))

            # State guard: terminal published/rejected drafts CANNOT be updated, reviewed, re-published, or rejected!
            for terminal_id in (d1["draft_id"], d2["draft_id"]):
                self.assertIsNone(store.update_preset_draft(terminal_id, body="tampered"))
                self.assertIsNone(
                    store.set_preset_draft_review(
                        terminal_id, ai_review_status="passed", reasons=[], suggestion="ok"
                    )
                )
                self.assertIsNone(store.mark_preset_draft_published(terminal_id, reviewed_by="admin"))
                self.assertIsNone(store.reject_preset_draft(terminal_id, reviewed_by="admin", reason="late"))

            # Optimistic concurrency guard: expected_updated_at_epoch mismatch returns None without mutating
            clock.advance(5)
            d3 = store.create_preset_draft(
                mode="create", preset_id="opt_test", title="并发测试", body="初版", created_by="lib_a"
            )
            stale_ts = d3["updated_at_epoch"] - 1.0
            self.assertIsNone(
                store.update_preset_draft(d3["draft_id"], body="冲突修改", expected_updated_at_epoch=stale_ts)
            )
            self.assertIsNone(
                store.set_preset_draft_review(
                    d3["draft_id"],
                    ai_review_status="passed",
                    reasons=[],
                    suggestion="ok",
                    expected_updated_at_epoch=stale_ts,
                )
            )
            self.assertIsNone(
                store.mark_preset_draft_published(d3["draft_id"], expected_updated_at_epoch=stale_ts)
            )
            self.assertIsNone(
                store.reject_preset_draft(d3["draft_id"], expected_updated_at_epoch=stale_ts)
            )
            self.assertEqual(store.get_preset_draft(d3["draft_id"])["body"], "初版")

            # Matching expected_updated_at_epoch succeeds on each transition
            clock.advance(5)
            d3_v2 = store.update_preset_draft(
                d3["draft_id"], body="二版", expected_updated_at_epoch=d3["updated_at_epoch"]
            )
            self.assertIsNotNone(d3_v2)
            assert d3_v2 is not None
            clock.advance(5)
            d3_v3 = store.set_preset_draft_review(
                d3["draft_id"],
                ai_review_status="passed",
                reasons=[],
                suggestion="ok",
                expected_updated_at_epoch=d3_v2["updated_at_epoch"],
            )
            self.assertIsNotNone(d3_v3)
            assert d3_v3 is not None
            # Old timestamp from d3_v2 now rejected!
            self.assertIsNone(
                store.mark_preset_draft_published(d3["draft_id"], expected_updated_at_epoch=d3_v2["updated_at_epoch"])
            )
            clock.advance(5)
            d3_pub = store.mark_preset_draft_published(
                d3["draft_id"], expected_updated_at_epoch=d3_v3["updated_at_epoch"]
            )
            self.assertIsNotNone(d3_pub)
            assert d3_pub is not None
            self.assertEqual(d3_pub["status"], "published")
        finally:
            store.close()

    def test_v11_to_v12_preset_drafts_revision_note_migration_and_update(self):
        # Seed a v11 preset_drafts table without revision_note column.
        conn = sqlite3.connect(self.db_path)
        conn.executescript(
            """
            CREATE TABLE schema_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE preset_drafts (
                draft_id INTEGER PRIMARY KEY AUTOINCREMENT,
                source_case_id INTEGER,
                source_event_seq INTEGER,
                source_question TEXT NOT NULL DEFAULT '',
                staff_reply TEXT NOT NULL DEFAULT '',
                mode TEXT NOT NULL DEFAULT 'create',
                target_preset_id TEXT NOT NULL DEFAULT '',
                preset_id TEXT NOT NULL DEFAULT '',
                title TEXT NOT NULL DEFAULT '',
                aliases_json TEXT NOT NULL DEFAULT '[]',
                applicability TEXT NOT NULL DEFAULT '',
                body TEXT NOT NULL DEFAULT '',
                ai_generation_note TEXT NOT NULL DEFAULT '',
                ai_review_status TEXT NOT NULL DEFAULT 'pending',
                ai_review_reasons_json TEXT NOT NULL DEFAULT '[]',
                ai_review_suggestion TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'draft',
                created_by TEXT NOT NULL DEFAULT '',
                reviewed_by TEXT NOT NULL DEFAULT '',
                created_at_epoch REAL NOT NULL,
                created_at_utc TEXT NOT NULL,
                updated_at_epoch REAL NOT NULL,
                updated_at_utc TEXT NOT NULL,
                published_at_utc TEXT
            );
            INSERT INTO schema_meta(key, value) VALUES('schema_version', '11');
            INSERT INTO preset_drafts(
                mode, target_preset_id, preset_id, title, aliases_json,
                applicability, body, ai_review_status, status, created_by,
                created_at_epoch, created_at_utc, updated_at_epoch, updated_at_utc
            ) VALUES (
                'merge', 'preset_hours', 'preset_hours', '开馆时间', '["开馆时间"]',
                '查询开闭馆时间', '每日 7:30-22:30 开放。', 'rejected', 'draft', 'admin',
                1800000000.0, '2027-01-15T08:00:00+00:00',
                1800000000.0, '2027-01-15T08:00:00+00:00'
            );
            """
        )
        conn.commit()
        conn.close()

        clock = FakeClock(1_800_000_100.0)
        store = SupportStore(self.db_path, clock=clock)
        try:
            self.assertGreaterEqual(SCHEMA_VERSION, 12)
            self.assertEqual(store.overview_metrics()["schema_version"], SCHEMA_VERSION)

            migrated = store.get_preset_draft(1)
            self.assertIsNotNone(migrated)
            assert migrated is not None
            self.assertEqual(migrated["revision_note"], "")
            self.assertEqual(migrated["ai_review_status"], "rejected")

            # Updating revision_note alone persists normalized text and resets ai_review_status to pending.
            clock.advance(5)
            updated = store.update_preset_draft(
                1,
                revision_note="  2026春季开馆时间调整为 7:30-22:30\r\n原 8:00-22:00 作废  ",
            )
            self.assertIsNotNone(updated)
            assert updated is not None
            self.assertEqual(
                updated["revision_note"],
                "2026春季开馆时间调整为 7:30-22:30\n原 8:00-22:00 作废",
            )
            self.assertEqual(updated["ai_review_status"], "pending")

            # Updating another field with revision_note=None preserves existing revision_note.
            clock.advance(5)
            updated2 = store.update_preset_draft(1, title="开馆时间（新版）")
            self.assertIsNotNone(updated2)
            assert updated2 is not None
            self.assertEqual(
                updated2["revision_note"],
                "2026春季开馆时间调整为 7:30-22:30\n原 8:00-22:00 作废",
            )

            # create_preset_draft persists initial revision_note cleanly.
            created = store.create_preset_draft(
                mode="merge",
                target_preset_id="preset_hours",
                preset_id="preset_hours",
                title="开馆时间",
                body="每日 7:30-23:00 开放。",
                revision_note="期末延长时间\r\n临时更新",
                created_by="admin",
            )
            self.assertEqual(created["revision_note"], "期末延长时间\n临时更新")
        finally:
            store.close()

    def _send_staff_case_reply(
        self, store: SupportStore, case: StaffCaseSnapshot, content: str, *, operator_username: str
    ) -> None:
        reply_id = store.record_outbound_reply(
            account_id=case.account_id,
            reader_id=case.reader_id,
            trigger_kind="staff_case_reply",
            trigger_ref_id=case.case_id,
            content=content,
            delivery_mode="direct_https",
            status="sending",
            operator_username=operator_username,
            outbox_case_id=case.case_id,
        )
        self.assertTrue(store.finish_outbound_reply(reply_id, status="sent"))

    def test_reopen_recent_closed_staff_case_preserves_continuity_without_hijacking_new_topics(self):
        now = [1_800_000_000.0]
        store = SupportStore(self.db_path, clock=lambda: now[0])
        try:
            case = store.create_staff_case(
                account_id="gh_lib",
                reader_id="o_reader_cont",
                summary="静音舱怎么预约",
                latest_message="静音舱怎么预约？",
            )
            assert case is not None
            self._send_staff_case_reply(
                store,
                case,
                "静音舱可以通过图书馆微信小程序提前一天预约，每次最多2小时。",
                operator_username="test_lib",
            )
            self.assertTrue(
                store.append_staff_case_reply(case.case_id, "银杏服务台", operator_username="test_lib")
            )
            store.close_staff_case(case.case_id, resolution_note="已在工作台回复", closed_by="test_lib")
            self.assertEqual(len(store.list_staff_cases(status="open")), 0)

            # Distinct new topic must NOT reopen the closed silent-pod case.
            now[0] += 120.0
            unrelated = store.reopen_recent_closed_staff_case_if_matching(
                account_id="gh_lib",
                reader_id="o_reader_cont",
                merged_text="请问图书馆几点关门？",
            )
            self.assertIsNone(unrelated)
            self.assertEqual(len(store.list_staff_cases(status="open")), 0)

            # Enough topic overlap to reopen if the internal-only note were used for matching.
            self.assertIsNone(
                store.reopen_recent_closed_staff_case_if_matching(
                    account_id="gh_lib",
                    reader_id="o_reader_cont",
                    merged_text="银杏服务台在哪里？",
                )
            )

            # Follow-up referencing term from the librarian's reply ("小程序") reopens the SAME case!
            reopened = store.reopen_recent_closed_staff_case_if_matching(
                account_id="gh_lib",
                reader_id="o_reader_cont",
                merged_text="那个微信小程序叫什么名字呀？",
            )
            self.assertIsNotNone(reopened)
            assert reopened is not None
            self.assertEqual(reopened.case_id, case.case_id)
            self.assertEqual(reopened.status, "open")
            self.assertIsNone(reopened.closed_at_utc)

            open_cases = store.list_staff_cases(status="open")
            self.assertEqual(len(open_cases), 1)
            self.assertEqual(open_cases[0]["case_id"], case.case_id)
            self.assertGreaterEqual(len(open_cases[0]["messages"]), 3)
            self.assertEqual(open_cases[0]["messages"][-1]["content"], "那个微信小程序叫什么名字呀？")

            # After 48h (still inside 72h default reopen window), closed case IS reopened
            # (proving default_same_case_matcher no longer clips at 1800s).
            store.close_staff_case(case.case_id, resolution_note="已告知小程序名称", closed_by="test_lib")
            now[0] += 48 * 3600.0
            active_48h = store.get_latest_active_staff_case("gh_lib", "o_reader_cont")
            self.assertIsNotNone(active_48h)
            assert active_48h is not None
            self.assertEqual(active_48h["case_id"], case.case_id)
            self.assertEqual(active_48h["status"], "closed")
            self.assertIsNone(
                store.get_latest_active_staff_case("gh_lib", "o_reader_cont", closed_window_seconds=0.0)
            )

            reopened_48h = store.reopen_recent_closed_staff_case_if_matching(
                account_id="gh_lib",
                reader_id="o_reader_cont",
                merged_text="那个微信小程序还是找不到",
            )
            self.assertIsNotNone(reopened_48h)
            assert reopened_48h is not None
            self.assertEqual(reopened_48h.case_id, case.case_id)
            self.assertEqual(reopened_48h.status, "open")

            # After 73h (outside 72h default window), closed case is neither returned nor reopened.
            store.close_staff_case(case.case_id, resolution_note="已再次协助", closed_by="test_lib")
            now[0] += 73 * 3600.0
            self.assertIsNone(store.get_latest_active_staff_case("gh_lib", "o_reader_cont"))
            too_late = store.reopen_recent_closed_staff_case_if_matching(
                account_id="gh_lib",
                reader_id="o_reader_cont",
                merged_text="那个微信小程序还是找不到",
            )
            self.assertIsNone(too_late)
        finally:
            store.close()

    def test_replied_lifecycle_reader_ack_followup_and_timeout_auto_close(self):
        from support_backend.filters import is_reader_closing_ack

        self.assertTrue(is_reader_closing_ack("谢谢"))
        self.assertTrue(is_reader_closing_ack("好的，谢谢老师！"))
        self.assertTrue(is_reader_closing_ack("收到，明白了"))
        self.assertFalse(is_reader_closing_ack("谢谢，那周末也能预约吗？"))
        self.assertFalse(is_reader_closing_ack("静音舱怎么预约"))
        # Compound gratitude phrases must be classified as invalid (never trigger AI fallback or bogus staff cases)
        self.assertEqual(classify_message("text", "好的，谢谢").category, "invalid")
        self.assertEqual(classify_message("text", "好的谢谢").category, "invalid")
        self.assertEqual(classify_message("text", "收到，谢谢老师！").category, "invalid")
        self.assertEqual(classify_message("text", "谢谢，那周末也能预约吗？").category, "question")

        now = [1_800_000_000.0]
        store = SupportStore(self.db_path, clock=lambda: now[0], merge_enabled=True)
        try:
            # 1) Create case -> send reply -> follow-up flips replied -> open
            case1 = store.create_staff_case(
                account_id="gh_lib",
                reader_id="o_reader_lifecycle_1",
                summary="静音舱怎么预约",
                latest_message="静音舱怎么预约？",
            )
            assert case1 is not None
            self._send_staff_case_reply(
                store,
                case1,
                "静音舱可以通过图书馆微信小程序提前一天预约。",
                operator_username="lib_a",
            )
            self.assertEqual(len(store.list_staff_cases(status="open")), 0)
            self.assertEqual(len(store.list_staff_cases(status="replied")), 1)

            # Follow-up question from same reader matches replied case & reopens it back to open
            now[0] += 300.0
            ev_fu = store.ingest_event(
                {
                    "to_user": "gh_lib",
                    "from_user": "o_reader_lifecycle_1",
                    "msg_type": "text",
                    "msg_id": "m_fu_1",
                    "content": "那个微信小程序叫什么名字？",
                },
                classify_message("text", "那个微信小程序叫什么名字？"),
            )
            self.assertIsNotNone(ev_fu.batch)
            outcome = store.flush_batch(ev_fu.batch.batch_id)
            self.assertIsNotNone(outcome)
            assert outcome is not None
            self.assertEqual(outcome.route_stage, "staff_case_appended")
            self.assertEqual(outcome.staff_case_id, case1.case_id)
            open_cases = store.list_staff_cases(status="open")
            self.assertEqual(len(open_cases), 1)
            self.assertEqual(open_cases[0]["case_id"], case1.case_id)
            self.assertEqual(open_cases[0]["status"], "open")

            # 2) Reply again -> reader says "好的谢谢老师" -> auto-closes without creating triage batch
            now[0] += 60.0
            self._send_staff_case_reply(
                store,
                case1,
                "微信搜索汕头大学图书馆微服务小程序即可预约。",
                operator_username="lib_a",
            )
            self.assertEqual(len(store.list_staff_cases(status="replied")), 1)

            now[0] += 60.0
            ev_ack = store.ingest_event(
                {
                    "to_user": "gh_lib",
                    "from_user": "o_reader_lifecycle_1",
                    "msg_type": "text",
                    "msg_id": "m_ack_1",
                    "content": "好的，谢谢老师！",
                },
                classify_message("text", "好的，谢谢老师！"),
            )
            self.assertIsNone(ev_ack.batch)
            self.assertEqual(ev_ack.staff_case_id, case1.case_id)
            closed_list = store.list_staff_cases(status="closed")
            self.assertEqual(len(closed_list), 1)
            self.assertEqual(closed_list[0]["case_id"], case1.case_id)
            self.assertEqual(closed_list[0]["closed_by"], "auto:reader_ack")
            self.assertEqual(closed_list[0]["messages"][-1]["content"], "好的，谢谢老师！")

            # 3) Timeout auto-close after 24h with no reader reply
            case2 = store.create_staff_case(
                account_id="gh_lib",
                reader_id="o_reader_lifecycle_2",
                summary="研习室插座问题",
                latest_message="三楼研习室插座没电了",
            )
            assert case2 is not None
            self._send_staff_case_reply(
                store,
                case2,
                "已安排电工老师前往三楼研习室检查处理。",
                operator_username="lib_b",
            )
            # 12h later: still replied
            now[0] += 12 * 3600.0
            self.assertEqual(store.auto_close_stale_replied_cases(), 0)
            self.assertEqual(len(store.list_staff_cases(status="replied")), 1)

            # 25h later: auto-closed with closed_by='auto:timeout'
            now[0] += 13 * 3600.0
            self.assertEqual(store.auto_close_stale_replied_cases(), 1)
            self.assertEqual(len(store.list_staff_cases(status="replied")), 0)
            closed2 = next(c for c in store.list_staff_cases(status="closed") if c["case_id"] == case2.case_id)
            self.assertEqual(closed2["closed_by"], "auto:timeout")
        finally:
            store.close()

    def test_reopen_closed_case_clears_closed_by_and_resolution_note(self):
        clock = FakeClock(1_800_000_000.0)
        with SupportStore(self.db_path, clock=clock, merge_enabled=True) as store:
            # 1) reopen_recent_closed_staff_case_if_matching clears closed_by and resolution_note
            case1 = store.create_staff_case(
                account_id="gh_lib",
                reader_id="o_reopen_1",
                summary="静音舱预约",
                latest_message="静音舱怎么预约？",
            )
            store.close_staff_case(
                case1.case_id,
                resolution_note="已在工作台告知预约方式",
                closed_by="lib_zhang",
            )
            clock.advance(60.0)
            reopened1 = store.reopen_recent_closed_staff_case_if_matching(
                account_id="gh_lib",
                reader_id="o_reopen_1",
                merged_text="静音舱预约入口在哪？",
            )
            self.assertIsNotNone(reopened1)
            assert reopened1 is not None
            self.assertEqual(reopened1.status, "open")
            self.assertIsNone(reopened1.closed_at_utc)
            self.assertEqual(reopened1.closed_by, "")
            self.assertEqual(reopened1.resolution_note, "")

            # 2) append_followup_to_staff_case clears auto:timeout closed_by and resolution_note
            case2 = store.create_staff_case(
                account_id="gh_lib",
                reader_id="o_reopen_2",
                summary="研习室报修",
                latest_message="研习室空调不制冷",
            )
            store.mark_staff_case_replied(case2.case_id, "已报修后勤处理", operator_username="lib_li")
            clock.advance(25 * 3600.0)
            self.assertEqual(store.auto_close_stale_replied_cases(), 1)
            reopened2 = store.append_followup_to_staff_case(
                case2.case_id,
                merged_text="空调还是不制冷",
            )
            self.assertIsNotNone(reopened2)
            assert reopened2 is not None
            self.assertEqual(reopened2.status, "open")
            self.assertIsNone(reopened2.closed_at_utc)
            self.assertEqual(reopened2.closed_by, "")
            self.assertEqual(reopened2.resolution_note, "")

            # 3) Batch flush match (_commit_batch_locked) also clears stale closed_by / resolution_note
            case3 = store.create_staff_case(
                account_id="gh_lib",
                reader_id="o_reopen_3",
                summary="借书证挂失",
                latest_message="借书证丢了怎么办",
            )
            with store._conn:
                store._conn.execute(
                    "UPDATE staff_cases SET status = 'replied', closed_by = 'auto:timeout', resolution_note = '旧结案备注' WHERE case_id = ?",
                    (case3.case_id,),
                )
            clock.advance(60.0)
            ing = store.ingest_event(
                {
                    "to_user": "gh_lib",
                    "from_user": "o_reopen_3",
                    "msg_type": "text",
                    "msg_id": "m_reopen_3",
                    "content": "借书证挂失需要带身份证吗",
                },
                classify_message("text", "借书证挂失需要带身份证吗"),
            )
            assert ing.batch is not None
            outcome = store.flush_batch(ing.batch.batch_id)
            self.assertIsNotNone(outcome)
            assert outcome is not None
            self.assertEqual(outcome.staff_case_id, case3.case_id)
            case3_row = store.get_staff_case_with_messages(case3.case_id)
            self.assertIsNotNone(case3_row)
            assert case3_row is not None
            self.assertEqual(case3_row["status"], "open")
            self.assertIsNone(case3_row["closed_at_utc"])
            self.assertEqual(case3_row["closed_by"], "")
            self.assertEqual(case3_row["resolution_note"], "")

    def test_count_preset_drafts_by_status_open_todo_order_and_session_default(self):
        clock = FakeClock(1_800_000_000.0)
        with SupportStore(self.db_path, clock=clock) as store:
            # Empty draft counts
            self.assertEqual(
                store.count_preset_drafts_by_status(),
                {"draft": 0, "published": 0, "rejected": 0},
            )
            drafts = [
                store.create_preset_draft(
                    source_question=f"问题{i}",
                    staff_reply=f"回复{i}",
                    preset_id=f"p_{i}",
                    title=f"标题{i}",
                    body=f"正文{i}",
                    created_by="lib_a",
                )
                for i in range(6)
            ]
            store.mark_preset_draft_published(drafts[0]["draft_id"], reviewed_by="admin_a")
            store.reject_preset_draft(drafts[1]["draft_id"], reviewed_by="admin_a", reason="重复")
            store.reject_preset_draft(drafts[2]["draft_id"], reviewed_by="admin_a", reason="过时")
            self.assertEqual(
                store.count_preset_drafts_by_status(),
                {"draft": 3, "published": 1, "rejected": 2},
            )

            # Open non-emergency cases follow dashboard_librarian_analytics ordering (created_at_epoch ASC, case_id ASC)
            store.create_staff_case(
                account_id="gh_lib",
                reader_id="o_e",
                summary="紧急电梯故障",
                latest_message="被困电梯",
                case_kind="emergency",
                now_epoch=clock.now - 500,
            )
            closed_c = store.create_staff_case(
                account_id="gh_lib",
                reader_id="o_closed",
                summary="已结案",
                latest_message="已解决",
                now_epoch=clock.now - 400,
            )
            store.close_staff_case(closed_c.case_id, closed_by="lib_a")
            replied_c = store.create_staff_case(
                account_id="gh_lib",
                reader_id="o_replied",
                summary="已回复",
                latest_message="待确认",
                now_epoch=clock.now - 300,
            )
            store.mark_staff_case_replied(replied_c.case_id, "已处理", operator_username="lib_a")

            c1 = store.create_staff_case(
                account_id="gh_lib",
                reader_id="o_1",
                summary="待办1",
                latest_message="问题1",
                now_epoch=clock.now + 100,
            )
            c2 = store.create_staff_case(
                account_id="gh_lib",
                reader_id="o_2",
                summary="待办2(同时间戳)",
                latest_message="问题2",
                now_epoch=clock.now + 100,
            )
            c3 = store.create_staff_case(
                account_id="gh_lib",
                reader_id="o_3",
                summary="待办3",
                latest_message="问题3",
                now_epoch=clock.now + 200,
            )

            self.assertFalse(hasattr(store, "find_open_case_rank"))
            analytics = store.dashboard_librarian_analytics(now_epoch=clock.now + 300)
            todo_ids = [item["case_id"] for item in analytics["open_todo"]]
            self.assertEqual(todo_ids, [c1.case_id, c2.case_id, c3.case_id])

            # dashboard_sessions.last_seen_epoch defaults to 0 when omitted
            with store._conn:
                store._conn.execute(
                    """
                    INSERT INTO dashboard_sessions(token_hash, username, role, created_at_epoch, expires_at_epoch)
                    VALUES ('tok_default_test', 'admin_a', 'admin', ?, ?)
                    """,
                    (clock.now, clock.now + 3600),
                )
            sess_row = store._conn.execute(
                "SELECT last_seen_epoch FROM dashboard_sessions WHERE token_hash = 'tok_default_test'"
            ).fetchone()
            self.assertEqual(float(sess_row["last_seen_epoch"]), 0.0)

    def test_get_latest_active_staff_case_priority_order_and_recent_messages_limit(self):
        clock = FakeClock(1_800_000_000.0)
        with SupportStore(self.db_path, clock=clock) as store:
            # Create closed case (newest), replied case (middle), open case (oldest) for same reader
            c_open = store.create_staff_case(
                account_id="gh_lib",
                reader_id="o_prio",
                summary="未回复旧工单",
                latest_message="问题1",
            )
            clock.advance(100)
            c_replied = store.create_staff_case(
                account_id="gh_lib",
                reader_id="o_prio",
                summary="已回复工单",
                latest_message="问题2",
            )
            store.mark_staff_case_replied(c_replied.case_id, "已回复内容", operator_username="lib_a")
            clock.advance(100)
            c_closed = store.create_staff_case(
                account_id="gh_lib",
                reader_id="o_prio",
                summary="最新已结案工单",
                latest_message="问题3",
            )
            for idx in range(4):
                store.record_outbound_reply(
                    account_id="gh_lib", reader_id="o_prio", trigger_kind="staff_case_reply",
                    trigger_ref_id=c_closed.case_id, content=f"回复{idx}", delivery_mode="direct_https", status="sent",
                    operator_username="lib_a",
                )
                store.append_staff_case_reply(c_closed.case_id, f"回复{idx}", operator_username="lib_a")
            store.close_staff_case(c_closed.case_id, closed_by="lib_a")

            # Priority 1: open beats newer replied & closed
            got = store.get_latest_active_staff_case("gh_lib", "o_prio")
            assert got is not None
            self.assertEqual(got["case_id"], c_open.case_id)
            self.assertEqual(got["status"], "open")

            # Close open case far in the past (80h ago) -> Priority 2: recent replied beats newer closed
            store.close_staff_case(c_open.case_id, closed_by="lib_a", now_epoch=clock.now - 80 * 3600.0)
            got2 = store.get_latest_active_staff_case("gh_lib", "o_prio")
            assert got2 is not None
            self.assertEqual(got2["case_id"], c_replied.case_id)
            self.assertEqual(got2["status"], "replied")

            # Advance 30h: replied (>24h) expires, closed (30h < 72h) is returned!
            clock.advance(30 * 3600.0)
            got3 = store.get_latest_active_staff_case("gh_lib", "o_prio", recent_messages_limit=2)
            assert got3 is not None
            self.assertEqual(got3["case_id"], c_closed.case_id)
            self.assertEqual(got3["status"], "closed")
            self.assertEqual(len(got3["recent_messages"]), 2)

            # Advance another 43h (73h total > 72h): returns None
            clock.advance(43 * 3600.0)
            self.assertIsNone(store.get_latest_active_staff_case("gh_lib", "o_prio"))

    def test_preset_drafts_same_tick_monotonic_updated_at_epoch_cas(self):
        # Frozen clock: never advances!
        clock = FakeClock(1_800_000_000.0)
        with SupportStore(self.db_path, clock=clock) as store:
            d0 = store.create_preset_draft(
                mode="create", preset_id="same_tick_1", title="同刻度测试", body="v0", created_by="lib_a"
            )
            d1 = store.update_preset_draft(
                d0["draft_id"], body="v1", expected_updated_at_epoch=d0["updated_at_epoch"]
            )
            assert d1 is not None
            self.assertGreater(d1["updated_at_epoch"], d0["updated_at_epoch"])
            # Stale d0 timestamp MUST fail CAS on the exact same clock tick!
            self.assertIsNone(
                store.update_preset_draft(
                    d0["draft_id"], body="stale_v1", expected_updated_at_epoch=d0["updated_at_epoch"]
                )
            )

            d2 = store.set_preset_draft_review(
                d0["draft_id"],
                ai_review_status="passed",
                reasons=[],
                suggestion="ok",
                expected_updated_at_epoch=d1["updated_at_epoch"],
            )
            assert d2 is not None
            self.assertGreater(d2["updated_at_epoch"], d1["updated_at_epoch"])
            self.assertIsNone(
                store.mark_preset_draft_published(
                    d0["draft_id"], expected_updated_at_epoch=d1["updated_at_epoch"]
                )
            )

            d3 = store.mark_preset_draft_published(
                d0["draft_id"], reviewed_by="admin_a", expected_updated_at_epoch=d2["updated_at_epoch"]
            )
            assert d3 is not None
            self.assertGreater(d3["updated_at_epoch"], d2["updated_at_epoch"])

            # Also verify reject_preset_draft advances updated_at_epoch on same clock tick
            r0 = store.create_preset_draft(
                mode="create", preset_id="same_tick_2", title="同刻度驳回", body="v0", created_by="lib_a"
            )
            r1 = store.reject_preset_draft(
                r0["draft_id"],
                reviewed_by="admin_a",
                reason="重复",
                expected_updated_at_epoch=r0["updated_at_epoch"],
            )
            assert r1 is not None
            self.assertGreater(r1["updated_at_epoch"], r0["updated_at_epoch"])

    def test_verify_dashboard_user_password_change_and_role_demotion_toctou(self):
        clock = FakeClock(1_800_000_000.0)
        with SupportStore(self.db_path, clock=clock) as store:
            u1 = store.create_dashboard_user(
                username="toctou_pw",
                password="OldPassword#123",
                role="admin",
                display_name="管理员甲",
            )
            u2 = store.create_dashboard_user(
                username="toctou_role",
                password="KeepPassword#123",
                role="admin",
                display_name="管理员乙",
            )

            # 1) Password changed mid-PBKDF2 -> verify_dashboard_user MUST return None and not touch last_login_utc
            def _verify_and_rotate_pw(raw_pw: str, stored_hash: str) -> bool:
                ok = verify_password(raw_pw, stored_hash)
                self.assertTrue(store.set_dashboard_user_password("toctou_pw", "NewPassword#999"))
                return ok

            with patch("support_backend.db.verify_password", side_effect=_verify_and_rotate_pw):
                res_pw = store.verify_dashboard_user("toctou_pw", "OldPassword#123")
            self.assertIsNone(res_pw)
            refreshed_u1 = store.get_dashboard_user("toctou_pw")
            assert refreshed_u1 is not None
            self.assertIsNone(refreshed_u1["last_login_utc"])

            # 2) Role demoted & display_name updated mid-PBKDF2 -> returned principal MUST reflect fresh role/permissions
            def _verify_and_demote_role(raw_pw: str, stored_hash: str) -> bool:
                ok = verify_password(raw_pw, stored_hash)
                updated = store.update_dashboard_user(
                    "toctou_role",
                    role="librarian",
                    display_name="降权馆员乙",
                    permissions=[PERM_VIEW_WORKBENCH],
                )
                self.assertIsNotNone(updated)
                return ok

            with patch("support_backend.db.verify_password", side_effect=_verify_and_demote_role):
                principal = store.verify_dashboard_user("toctou_role", "KeepPassword#123")
            self.assertIsNotNone(principal)
            assert principal is not None
            self.assertEqual(principal.role, "librarian")
            self.assertEqual(principal.display_name, "降权馆员乙")
            self.assertEqual(principal.permissions, frozenset({PERM_VIEW_WORKBENCH}))

    def test_commit_batch_generation_mode_switch_avoids_integrity_error(self):
        clock = FakeClock(1_800_000_000.0)
        with SupportStore(
            self.db_path,
            clock=clock,
            merge_enabled=False,
            max_preempts=0,
        ) as store:
            # 1) Immediate mode: msg1 creates processing batch B1; msg2 hits max_preempts=0,
            #    locks B1 (preempt_locked=1) and creates queued batch B2.
            ing1 = store.ingest_event(
                {
                    "to_user": "gh_lib",
                    "from_user": "o_switch_reader",
                    "msg_type": "text",
                    "msg_id": "m_sw_1",
                    "content": "请问图书馆几点开门？",
                },
                classify_message("text", "请问图书馆几点开门？"),
            )
            assert ing1.batch is not None
            b1_id = ing1.batch.batch_id
            self.assertEqual(ing1.batch.status, "processing")

            clock.advance(1.0)
            ing2 = store.ingest_event(
                {
                    "to_user": "gh_lib",
                    "from_user": "o_switch_reader",
                    "msg_type": "text",
                    "msg_id": "m_sw_2",
                    "content": "顺便问下周末开馆吗？",
                },
                classify_message("text", "顺便问下周末开馆吗？"),
            )
            assert ing2.batch is not None
            b2_id = ing2.batch.batch_id
            self.assertEqual(ing2.batch.status, "queued")

            # 2) Switch merge_enabled False -> True while B1 (processing, locked) and B2 (queued) exist.
            #    msg3 creates a new open debounce batch B3 for the same reader.
            store.merge_enabled = True
            clock.advance(1.0)
            ing3 = store.ingest_event(
                {
                    "to_user": "gh_lib",
                    "from_user": "o_switch_reader",
                    "msg_type": "text",
                    "msg_id": "m_sw_3",
                    "content": "还有自习室需要预约吗？",
                },
                classify_message("text", "还有自习室需要预约吗？"),
            )
            assert ing3.batch is not None
            b3_id = ing3.batch.batch_id
            self.assertEqual(ing3.batch.status, "open")

            # 3) Committing B1 must NOT raise sqlite3.IntegrityError on idx_merge_active_reader!
            clock.advance(1.0)
            outcome, promoted = store.commit_batch_generation(
                b1_id,
                expected_generation=1,
                route_stage="preset_exact",
            )
            self.assertIsNotNone(outcome)
            assert outcome is not None
            self.assertEqual(outcome.batch.batch_id, b1_id)
            self.assertEqual(outcome.batch.status, "flushed")
            self.assertIsNone(promoted)

            b2_after = store.get_batch(b2_id)
            b3_after = store.get_batch(b3_id)
            assert b2_after is not None and b3_after is not None
            self.assertEqual(b2_after.status, "queued")
            self.assertEqual(b3_after.status, "open")

            # 4) Once B3 flushes, the startup recovery page can safely promote B2.
            flushed_b3 = store.flush_batch(b3_id)
            self.assertIsNotNone(flushed_b3)
            recovered = SupportPipeline(store)._load_immediate_page(store.maintenance_epoch, 0, None, (), 4)
            self.assertEqual([b.batch_id for b in recovered], [b2_id])
            self.assertEqual(recovered[0].status, "processing")

            # 5) Normal immediate-mode promotion (no conflicting open batch) still promotes queued batch.
            store.merge_enabled = False
            clock.advance(1.0)
            ing4 = store.ingest_event(
                {
                    "to_user": "gh_lib",
                    "from_user": "o_switch_reader",
                    "msg_type": "text",
                    "msg_id": "m_sw_4",
                    "content": "借书证怎么补办？",
                },
                classify_message("text", "借书证怎么补办？"),
            )
            assert ing4.batch is not None
            b4_id = ing4.batch.batch_id
            self.assertEqual(ing4.batch.status, "queued")
            outcome2, promoted2 = store.commit_batch_generation(
                b2_id,
                expected_generation=1,
                route_stage="preset_exact",
            )
            self.assertIsNotNone(outcome2)
            self.assertIsNotNone(promoted2)
            assert promoted2 is not None
            self.assertEqual(promoted2.batch_id, b4_id)
            self.assertEqual(promoted2.status, "processing")

    def test_change_dashboard_user_password_atomic_and_toctou(self):
        clock = FakeClock(1_800_000_000.0)
        with SupportStore(self.db_path, clock=clock) as store:
            store.create_dashboard_user(
                username="self_pw_user",
                password="OldPassword#123",
                role="librarian",
                display_name="改密馆员",
            )
            store.create_dashboard_user(
                username="disabled_pw_user",
                password="OldPassword#123",
                role="librarian",
                is_active=False,
            )
            sess_a = store.create_dashboard_session("self_pw_user", "librarian", ttl_seconds=3600)
            sess_b = store.create_dashboard_session("self_pw_user", "librarian", ttl_seconds=3600)

            # Policy validation raises ValueError before mutating
            with self.assertRaises(ValueError):
                store.change_dashboard_user_password("self_pw_user", "OldPassword#123", "short")
            with self.assertRaises(ValueError):
                store.change_dashboard_user_password("self_pw_user", "OldPassword#123", "      ")
            with self.assertRaises(ValueError):
                store.change_dashboard_user_password("self_pw_user", "OldPassword#123", "x" * 257)

            # Missing / disabled / wrong / same password
            self.assertEqual(
                store.change_dashboard_user_password("missing_user", "OldPassword#123", "NewPassword#456"),
                "not_found",
            )
            self.assertEqual(
                store.change_dashboard_user_password("disabled_pw_user", "OldPassword#123", "NewPassword#456"),
                "not_found",
            )
            self.assertEqual(
                store.change_dashboard_user_password("self_pw_user", "WrongPassword#1", "NewPassword#456"),
                "wrong_current",
            )
            self.assertEqual(
                store.change_dashboard_user_password("self_pw_user", "OldPassword#123", "OldPassword#123"),
                "same_password",
            )
            # Failed attempts keep existing sessions intact
            self.assertIsNotNone(store.get_dashboard_session(sess_a))
            self.assertIsNotNone(store.get_dashboard_session(sess_b))

            # Concurrent admin reset mid-PBKDF2 -> CAS fails without overwriting admin's reset
            def _verify_and_admin_reset(raw_pw: str, stored_hash: str) -> bool:
                ok = verify_password(raw_pw, stored_hash)
                self.assertTrue(store.set_dashboard_user_password("self_pw_user", "AdminReset#999"))
                return ok

            with patch("support_backend.db.verify_password", side_effect=_verify_and_admin_reset):
                outcome = store.change_dashboard_user_password(
                    "self_pw_user", "OldPassword#123", "StaleSelf#456"
                )
            self.assertEqual(outcome, "wrong_current")
            self.assertIsNotNone(store.verify_dashboard_user("self_pw_user", "AdminReset#999"))
            self.assertIsNone(store.verify_dashboard_user("self_pw_user", "StaleSelf#456"))

            # Successful change updates hash, revokes all sessions, and does not mutate last_login_utc
            before = store.get_dashboard_user("self_pw_user")
            assert before is not None
            last_login_before = before["last_login_utc"]
            sess_c = store.create_dashboard_session("self_pw_user", "librarian", ttl_seconds=3600)
            clock.advance(60.0)
            self.assertEqual(
                store.change_dashboard_user_password("self_pw_user", "AdminReset#999", "FinalSelf#777"),
                "ok",
            )
            self.assertIsNone(store.get_dashboard_session(sess_c))
            after = store.get_dashboard_user("self_pw_user")
            assert after is not None
            self.assertEqual(after["last_login_utc"], last_login_before)
            self.assertIsNone(store.verify_dashboard_user("self_pw_user", "AdminReset#999"))
            self.assertIsNotNone(store.verify_dashboard_user("self_pw_user", "FinalSelf#777"))


if __name__ == "__main__":
    unittest.main()
