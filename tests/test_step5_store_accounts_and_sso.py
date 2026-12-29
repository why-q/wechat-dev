from __future__ import annotations

import sqlite3
import threading
import unittest
from unittest.mock import patch
from support_backend.auth import (
    ALL_LIBRARIAN_PERMISSIONS,
    DEFAULT_LIBRARIAN_PERMISSIONS,
    DUMMY_PASSWORD_HASH,
    PERM_REPLY_READER,
    PERM_REVIEW_PRESET,
    PERM_VIEW_WORKBENCH,
    DashboardPrincipal,
    SSOUsernameError,
    hash_session_token,
    valid_username,
    verify_password,
)
from support_backend.db import SupportStore
from support_backend.schema import SCHEMA_VERSION

if __package__:
    from tests._step5_store_fixtures import (
        FakeClock,
        _Step5StoreTestsSupport,
    )
else:
    from _step5_store_fixtures import (
        FakeClock,
        _Step5StoreTestsSupport,
    )

class Step5StoreTests(_Step5StoreTestsSupport):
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

if __name__ == "__main__":
    unittest.main()
