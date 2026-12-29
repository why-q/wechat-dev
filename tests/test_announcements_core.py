"""Unit and JS runtime tests for Bulletin Board (announcements) schema, store, and notifications."""

from __future__ import annotations

import sqlite3
import unittest
from support_backend.db import (
    ANNOUNCEMENT_CONTENT_MAX_LEN,
    ANNOUNCEMENT_TITLE_MAX_LEN,
    OPERATIONAL_HISTORY_TABLES,
    RESTORABLE_CONFIG_TABLES,
    SupportStore,
)
from support_backend.schema import SCHEMA_VERSION

if __package__:
    from tests._announcements_core_fixtures import (
        _AnnouncementsCoreStoreTestsSupport,
    )
else:
    from _announcements_core_fixtures import (
        _AnnouncementsCoreStoreTestsSupport,
    )

class AnnouncementsCoreStoreTests(_AnnouncementsCoreStoreTestsSupport):
    def test_fresh_schema_v10_and_v8_v9_migrations(self) -> None:
        self.assertGreaterEqual(SCHEMA_VERSION, 10)
        self.assertEqual(self.store.overview_metrics()["schema_version"], SCHEMA_VERSION)
        self.assertIn("announcements", RESTORABLE_CONFIG_TABLES)
        self.assertIn("announcement_reads", RESTORABLE_CONFIG_TABLES)
        self.assertIn("announcement_version_reads", RESTORABLE_CONFIG_TABLES)
        self.assertNotIn("announcements", OPERATIONAL_HISTORY_TABLES)
        self.assertNotIn("announcement_reads", OPERATIONAL_HISTORY_TABLES)

        with self.store._lock:
            indexes = {
                str(r[0])
                for r in self.store._conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = 'announcements'"
                ).fetchall()
            }
            reads_cols = {
                str(r["name"])
                for r in self.store._conn.execute("PRAGMA table_info(announcement_reads)").fetchall()
            }
            version_reads_cols = {
                str(r["name"])
                for r in self.store._conn.execute("PRAGMA table_info(announcement_version_reads)").fetchall()
            }
        self.assertIn("idx_announcements_order", indexes)
        self.assertIn("idx_announcements_publish_seq", indexes)
        self.assertEqual(version_reads_cols, {"username", "publish_seq"})
        self.assertEqual(
            reads_cols,
            {"username", "last_read_publish_seq", "read_at_epoch", "read_at_utc"},
        )

        # Simulate an existing schema v8 DB (no announcements or announcement_reads table) and migrate to v10
        v8_path = self.root / "v8.sqlite"
        conn = sqlite3.connect(str(v8_path))
        try:
            conn.executescript(
                """
                CREATE TABLE schema_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                INSERT INTO schema_meta(key, value) VALUES('schema_version', '8');
                CREATE TABLE staff_cases (
                    case_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    account_id TEXT NOT NULL, reader_id TEXT NOT NULL,
                    source_batch_id INTEGER, source_event_seq INTEGER,
                    case_kind TEXT NOT NULL DEFAULT 'staff_todo',
                    status TEXT NOT NULL DEFAULT 'open',
                    summary TEXT NOT NULL, latest_message TEXT NOT NULL,
                    created_at_epoch REAL NOT NULL, created_at_utc TEXT NOT NULL,
                    updated_at_epoch REAL NOT NULL, updated_at_utc TEXT NOT NULL,
                    closed_at_utc TEXT, resolution_note TEXT NOT NULL DEFAULT '',
                    closed_by TEXT NOT NULL DEFAULT ''
                );
                INSERT INTO staff_cases(
                    account_id, reader_id, summary, latest_message,
                    created_at_epoch, created_at_utc, updated_at_epoch, updated_at_utc
                ) VALUES ('gh_v8', 'o_v8', 'v8工单', 'v8内容',
                          1700000000.0, '2023-11-14T22:13:20+00:00',
                          1700000000.0, '2023-11-14T22:13:20+00:00');
                """
            )
            conn.commit()
        finally:
            conn.close()

        migrated = SupportStore(v8_path, clock=self.clock)
        try:
            self.assertEqual(migrated.overview_metrics()["schema_version"], SCHEMA_VERSION)
            self.assertEqual(len(migrated.list_staff_cases(status="open")), 1)
            created = migrated.create_announcement(
                title="迁移后首条公告",
                content="数据库已顺利升级至 v10。",
                author_username="admin",
                author_display_name="系统管理员",
            )
            self.assertEqual(created["publish_seq"], 1)
            self.assertEqual(migrated.count_announcements(), {"total": 1, "pinned": 0})
        finally:
            migrated.close()

        # Simulate an existing schema v9 DB (has announcements, no announcement_reads) and migrate to v10
        v9_path = self.root / "v9.sqlite"
        conn9 = sqlite3.connect(str(v9_path))
        try:
            conn9.executescript(
                """
                CREATE TABLE schema_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                INSERT INTO schema_meta(key, value) VALUES('schema_version', '9');
                INSERT INTO schema_meta(key, value) VALUES('announcement_publish_seq', '2');
                CREATE TABLE announcements (
                    announcement_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    title TEXT NOT NULL, content TEXT NOT NULL,
                    is_pinned INTEGER NOT NULL DEFAULT 0, pinned_at_epoch REAL,
                    author_username TEXT NOT NULL DEFAULT '', author_display_name TEXT NOT NULL DEFAULT '',
                    created_at_epoch REAL NOT NULL, created_at_utc TEXT NOT NULL,
                    updated_by TEXT NOT NULL DEFAULT '', updated_by_display_name TEXT NOT NULL DEFAULT '',
                    updated_at_epoch REAL NOT NULL, updated_at_utc TEXT NOT NULL,
                    last_sent_by TEXT NOT NULL DEFAULT '', last_sent_by_display_name TEXT NOT NULL DEFAULT '',
                    published_at_epoch REAL NOT NULL, published_at_utc TEXT NOT NULL,
                    publish_seq INTEGER NOT NULL UNIQUE, send_count INTEGER NOT NULL DEFAULT 1
                );
                INSERT INTO announcements(
                    title, content, is_pinned, author_username, author_display_name,
                    created_at_epoch, created_at_utc, updated_by, updated_by_display_name,
                    updated_at_epoch, updated_at_utc, last_sent_by, last_sent_by_display_name,
                    published_at_epoch, published_at_utc, publish_seq, send_count
                ) VALUES (
                    'v9旧公告', 'v9既有正文', 1, 'admin', '管理员',
                    1700000000.0, '2023-11-14T22:13:20+00:00', 'admin', '管理员',
                    1700000000.0, '2023-11-14T22:13:20+00:00', 'admin', '管理员',
                    1700000000.0, '2023-11-14T22:13:20+00:00', 2, 1
                );
                """
            )
            conn9.commit()
        finally:
            conn9.close()

        migrated9 = SupportStore(v9_path, clock=self.clock)
        try:
            self.assertEqual(migrated9.overview_metrics()["schema_version"], SCHEMA_VERSION)
            self.assertEqual(
                migrated9.get_announcement_unread_status("lib_v9"),
                {"total": 1, "pinned": 1, "latest_seq": 2, "last_read_seq": 0, "unread_count": 1},
            )
            self.assertEqual(migrated9.mark_announcements_read("lib_v9"), 2)
            self.assertEqual(migrated9.get_announcement_unread_status("lib_v9")["unread_count"], 0)
        finally:
            migrated9.close()

    def test_crud_ordering_fields_and_counts(self) -> None:
        self.assertEqual(self.store.count_announcements(), {"total": 0, "pinned": 0})
        self.assertIsNone(self.store.get_announcement(999))
        self.assertFalse(self.store.delete_announcement(999))

        a1 = self.store.create_announcement(
            title="  第一条\n普通\t公告  ",
            content="  第一行\r\n第二行\r第三行\t附注  ",
            is_pinned=False,
            author_username="admin1",
            author_display_name="馆长室",
        )
        self.assertEqual(a1["title"], "第一条 普通 公告")
        self.assertEqual(a1["content"], "第一行\n第二行\n第三行\t附注")
        self.assertFalse(a1["is_pinned"])
        self.assertIsNone(a1["pinned_at_epoch"])
        self.assertEqual(a1["author_username"], "admin1")
        self.assertEqual(a1["author_display_name"], "馆长室")
        self.assertEqual(a1["updated_by"], "admin1")
        self.assertEqual(a1["updated_by_display_name"], "馆长室")
        self.assertEqual(a1["last_sent_by"], "admin1")
        self.assertEqual(a1["last_sent_by_display_name"], "馆长室")
        self.assertEqual(a1["created_at_utc8"], "2026-12-05 10:30")
        self.assertEqual(a1["updated_at_utc8"], "2026-12-05 10:30")
        self.assertEqual(a1["published_at_utc8"], "2026-12-05 10:30")
        self.assertEqual(a1["published_hm"], "10:30")
        self.assertEqual(a1["publish_seq"], 1)
        self.assertEqual(a1["send_count"], 1)
        self.assertFalse(a1["is_resent"])
        self.assertFalse(a1["edited_after_send"])
        self.assertFalse(a1["is_edited"])

        expected_keys = {
            "announcement_id",
            "title",
            "content",
            "is_pinned",
            "pinned_at_epoch",
            "author_username",
            "author_display_name",
            "created_at_epoch",
            "created_at_utc",
            "created_at_utc8",
            "updated_by",
            "updated_by_display_name",
            "updated_at_epoch",
            "updated_at_utc",
            "updated_at_utc8",
            "last_sent_by",
            "last_sent_by_display_name",
            "published_at_epoch",
            "published_at_utc",
            "published_at_utc8",
            "published_hm",
            "publish_seq",
            "send_count",
            "is_resent",
            "edited_after_send",
            "is_edited",
        }
        self.assertEqual(set(a1.keys()), expected_keys)

        # Fallback display_name -> username when omitted
        self.clock.advance(60)
        a2 = self.store.create_announcement(
            title="置顶公告A",
            content="闭馆演练通知",
            is_pinned=True,
            author_username="admin2",
        )
        self.assertEqual(a2["author_display_name"], "admin2")
        self.assertEqual(a2["last_sent_by_display_name"], "admin2")
        self.assertEqual(a2["updated_by_display_name"], "admin2")
        self.assertTrue(a2["is_pinned"])
        self.assertEqual(a2["pinned_at_epoch"], a2["created_at_epoch"])

        self.clock.advance(60)
        a3 = self.store.create_announcement(
            title="第二条普通公告",
            content="新书上架通知",
            is_pinned=False,
            author_username="admin1",
            author_display_name="馆长室",
        )

        self.clock.advance(60)
        a4 = self.store.create_announcement(
            title="置顶公告B",
            content="最新置顶事项",
            is_pinned=True,
            author_username="admin1",
            author_display_name="馆长室",
        )

        # Order: pinned_at DESC (a4, a2), then published_at DESC (a3, a1)
        listed = self.store.list_announcements()
        self.assertEqual(
            [item["announcement_id"] for item in listed],
            [a4["announcement_id"], a2["announcement_id"], a3["announcement_id"], a1["announcement_id"]],
        )
        self.assertEqual(
            [item["announcement_id"] for item in self.store.list_announcements(pinned_only=True)],
            [a4["announcement_id"], a2["announcement_id"]],
        )
        self.assertEqual(
            [item["announcement_id"] for item in self.store.list_announcements(limit=2, offset=1)],
            [a2["announcement_id"], a3["announcement_id"]],
        )
        self.assertEqual(self.store.count_announcements(), {"total": 4, "pinned": 2})

        fetched = self.store.get_announcement(a3["announcement_id"])
        self.assertEqual(fetched, a3)

        self.assertTrue(self.store.delete_announcement(a2["announcement_id"]))
        self.assertIsNone(self.store.get_announcement(a2["announcement_id"]))
        self.assertEqual(self.store.count_announcements(), {"total": 3, "pinned": 1})

    def test_pin_toggle_does_not_bump_seq_or_mark_edited(self) -> None:
        a = self.store.create_announcement(
            title="值班排班表",
            content="本周值班安排见附件。",
            is_pinned=False,
            author_username="admin",
            author_display_name="管理员",
        )
        self.clock.advance(300)
        pinned = self.store.set_announcement_pinned(
            a["announcement_id"],
            is_pinned=True,
            operator_username="admin2",
            operator_display_name="管理员二号",
        )
        assert pinned is not None
        self.assertTrue(pinned["is_pinned"])
        self.assertEqual(pinned["pinned_at_epoch"], self.clock.now)
        self.assertEqual(pinned["publish_seq"], a["publish_seq"])
        self.assertEqual(pinned["send_count"], 1)
        self.assertEqual(pinned["published_at_epoch"], a["published_at_epoch"])
        self.assertEqual(pinned["updated_at_epoch"], a["updated_at_epoch"])
        self.assertFalse(pinned["is_edited"])
        self.assertFalse(pinned["edited_after_send"])
        self.assertFalse(pinned["is_resent"])

        self.clock.advance(300)
        unpinned = self.store.set_announcement_pinned(a["announcement_id"], is_pinned=False)
        assert unpinned is not None
        self.assertFalse(unpinned["is_pinned"])
        self.assertIsNone(unpinned["pinned_at_epoch"])
        self.assertEqual(unpinned["publish_seq"], a["publish_seq"])
        self.assertEqual(unpinned["send_count"], 1)
        self.assertFalse(unpinned["is_edited"])

        self.assertIsNone(self.store.set_announcement_pinned(99999, is_pinned=True))

    def test_update_announcement_resend_and_silent_edit(self) -> None:
        a = self.store.create_announcement(
            title="初始标题",
            content="初始内容",
            is_pinned=True,
            author_username="admin1",
            author_display_name="甲管理",
        )
        orig_pinned_at = a["pinned_at_epoch"]
        self.assertIsNotNone(orig_pinned_at)

        # Silent edit (resend=False) while keeping pinned -> preserves publish_seq, send_count, pinned_at_epoch
        self.clock.advance(120)
        silent = self.store.update_announcement(
            a["announcement_id"],
            title="静默修订标题",
            content="仅修正错别字，不打扰同事",
            is_pinned=True,
            operator_username="admin2",
            operator_display_name="乙管理",
            resend=False,
        )
        assert silent is not None
        self.assertEqual(silent["title"], "静默修订标题")
        self.assertEqual(silent["publish_seq"], a["publish_seq"])
        self.assertEqual(silent["send_count"], 1)
        self.assertEqual(silent["published_at_epoch"], a["published_at_epoch"])
        self.assertEqual(silent["last_sent_by"], "admin1")
        self.assertEqual(silent["last_sent_by_display_name"], "甲管理")
        self.assertEqual(silent["updated_by"], "admin2")
        self.assertEqual(silent["updated_by_display_name"], "乙管理")
        self.assertEqual(silent["updated_at_epoch"], self.clock.now)
        self.assertEqual(silent["pinned_at_epoch"], orig_pinned_at)
        self.assertFalse(silent["is_resent"])
        self.assertTrue(silent["edited_after_send"])
        self.assertTrue(silent["is_edited"])

        # Resend edit (resend=True) -> bumps publish_seq, send_count, published_at, last_sent_by, pinned_at
        self.clock.advance(180)
        resent = self.store.update_announcement(
            a["announcement_id"],
            title="修订重发标题",
            content="重要变更，请全体馆员知悉",
            is_pinned=True,
            operator_username="admin3",
            operator_display_name="丙管理",
            resend=True,
        )
        assert resent is not None
        self.assertEqual(resent["publish_seq"], a["publish_seq"] + 1)
        self.assertEqual(resent["send_count"], 2)
        self.assertEqual(resent["published_at_epoch"], self.clock.now)
        self.assertEqual(resent["updated_at_epoch"], self.clock.now)
        self.assertEqual(resent["pinned_at_epoch"], self.clock.now)
        self.assertEqual(resent["last_sent_by"], "admin3")
        self.assertEqual(resent["last_sent_by_display_name"], "丙管理")
        self.assertTrue(resent["is_resent"])
        self.assertFalse(resent["edited_after_send"])
        self.assertTrue(resent["is_edited"])

        # Unpin via silent update -> clears pinned_at_epoch; re-pin via silent update -> sets fresh pinned_at_epoch
        self.clock.advance(60)
        unpinned = self.store.update_announcement(
            a["announcement_id"],
            title="取消置顶",
            content="取消置顶后的内容",
            is_pinned=False,
            operator_username="admin3",
            resend=False,
        )
        assert unpinned is not None
        self.assertFalse(unpinned["is_pinned"])
        self.assertIsNone(unpinned["pinned_at_epoch"])
        self.assertTrue(unpinned["edited_after_send"])
        self.assertTrue(unpinned["is_resent"])

        self.clock.advance(60)
        repinned = self.store.update_announcement(
            a["announcement_id"],
            title="重新置顶",
            content="重新置顶内容",
            is_pinned=True,
            operator_username="admin3",
            resend=False,
        )
        assert repinned is not None
        self.assertTrue(repinned["is_pinned"])
        self.assertEqual(repinned["pinned_at_epoch"], self.clock.now)

        # Missing announcement returns None (after valid input check)
        self.assertIsNone(
            self.store.update_announcement(
                999999,
                title="有效标题",
                content="有效正文",
                is_pinned=False,
                operator_username="admin",
            )
        )

    def test_validation_rejects_empty_overlong_and_control_chars(self) -> None:
        # Exact max bounds succeed
        max_ok = self.store.create_announcement(
            title="标" * ANNOUNCEMENT_TITLE_MAX_LEN,
            content="正" * ANNOUNCEMENT_CONTENT_MAX_LEN,
            author_username="admin",
        )
        self.assertEqual(len(max_ok["title"]), ANNOUNCEMENT_TITLE_MAX_LEN)
        self.assertEqual(len(max_ok["content"]), ANNOUNCEMENT_CONTENT_MAX_LEN)

        bad_titles = [
            "",
            "   \n\t\r  ",
            "a" * (ANNOUNCEMENT_TITLE_MAX_LEN + 1),
            "bad\x00title",
            "bad\x07title",
            "bad\x1btitle",
            "bad\x7ftitle",
            "bad\x0btitle",
            "bad\x85title",
        ]
        for bad in bad_titles:
            with self.assertRaises(ValueError, msg=f"expected ValueError for title={bad!r}"):
                self.store.create_announcement(title=bad, content="合法正文", author_username="admin")

        bad_contents = [
            "",
            "  \r\n\t  ",
            "x" * (ANNOUNCEMENT_CONTENT_MAX_LEN + 1),
            "ok\x00bad",
            "ok\x08bad",
            "ok\x1bbad",
            "ok\x7fbad",
            "\x0bleading-vt",
        ]
        for bad in bad_contents:
            with self.assertRaises(ValueError, msg=f"expected ValueError for content={bad!r}"):
                self.store.create_announcement(title="合法标题", content=bad, author_username="admin")

        # update_announcement validates fields before checking existence
        with self.assertRaises(ValueError):
            self.store.update_announcement(
                99999,
                title="",
                content="合法正文",
                is_pinned=False,
                operator_username="admin",
            )

if __name__ == "__main__":
    from test_announcements_core_publish_and_read_state import AnnouncementsCoreStoreTestsPublishAndReadState as _AnnouncementsCoreStoreTestsPublishAndReadState
    from test_announcements_core_notification_delivery import AnnouncementNotificationHelperAndJsTests as _AnnouncementNotificationHelperAndJsTests
    from test_announcements_core_notification_read_state import AnnouncementNotificationHelperAndJsTestsNotificationReadState as _AnnouncementNotificationHelperAndJsTestsNotificationReadState
    unittest.main()
