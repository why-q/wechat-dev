"""Unit and JS runtime tests for Bulletin Board (announcements) schema, store, and notifications."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
import unittest

from support_backend.db import (
    ANNOUNCEMENT_CONTENT_MAX_LEN,
    ANNOUNCEMENT_TITLE_MAX_LEN,
    OPERATIONAL_HISTORY_TABLES,
    RESTORABLE_CONFIG_TABLES,
    SupportStore,
)
from support_backend.filters import FilterDecision
from support_backend.notifications import (
    NOTIFICATION_LEVEL_ALL,
    NOTIFICATION_LEVEL_EMERGENCY,
    NOTIFICATION_LEVEL_MANUAL,
    NOTIFICATION_SCRIPT,
    build_announcement_target_url,
    should_notify_for_level,
)
from support_backend.schema import SCHEMA_VERSION

_UTC8 = timezone(timedelta(hours=8))


class _FakeClock:
    def __init__(self, start: float = 1_800_000_000.0) -> None:
        self.now = float(start)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += float(seconds)
        return self.now


class AnnouncementsCoreStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name)
        self.clock = _FakeClock(datetime(2026, 12, 5, 10, 30, tzinfo=_UTC8).timestamp())
        self.store = SupportStore(self.root / "support.sqlite", clock=self.clock)

    def tearDown(self) -> None:
        self.store.close()
        self.tempdir.cleanup()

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

    def test_monotonic_publish_seq_survives_delete_clear_history_and_restore(self) -> None:
        a1 = self.store.create_announcement(title="公告一", content="正文一", author_username="admin")
        a2 = self.store.create_announcement(title="公告二", content="正文二", author_username="admin")
        self.assertEqual((a1["publish_seq"], a2["publish_seq"]), (1, 2))

        # Deleting latest announcement must NOT rewind publish_seq
        self.assertTrue(self.store.delete_announcement(a2["announcement_id"]))
        self.assertEqual(self.store.poll_announcement_notifications(after_seq=None)["latest_seq"], 2)
        a3 = self.store.create_announcement(title="公告三", content="正文三", author_username="admin")
        self.assertEqual(a3["publish_seq"], 3)

        # Seed operational history, take backup, clear history -> announcements survive
        self.store.ingest_event(
            {
                "to_user": "acct-1",
                "from_user": "reader-1",
                "msg_type": "text",
                "msg_id": "msg-ann-1",
                "content": "测试消息",
            },
            FilterDecision(category="question", reason="normal", normalized_text="测试消息"),
        )
        backup_path = self.root / "backup.sqlite"
        self.store.export_sqlite_backup(backup_path)

        self.store.clear_operational_history()
        self.assertEqual(self.store.count_announcements(), {"total": 2, "pinned": 0})
        self.assertEqual(self.store.poll_announcement_notifications(after_seq=None)["latest_seq"], 3)

        # Publish two more announcements after backup -> publish_seq reaches 5
        a4 = self.store.create_announcement(title="备份后公告四", content="正文四", author_username="admin")
        a5 = self.store.create_announcement(title="备份后公告五", content="正文五", author_username="admin")
        self.assertEqual((a4["publish_seq"], a5["publish_seq"]), (4, 5))

        # Restore with include_config=False -> announcements untouched
        self.store.restore_from_sqlite(backup_path, include_config=False)
        self.assertEqual(self.store.count_announcements(), {"total": 4, "pinned": 0})

        # Restore with include_config=True -> restores backup's 2 announcements, keeps publish_seq floor >= 5
        restored_counts = self.store.restore_from_sqlite(backup_path, include_config=True)
        self.assertEqual(restored_counts["announcements"], 2)
        self.assertEqual(self.store.count_announcements(), {"total": 2, "pinned": 0})
        self.assertEqual(self.store.poll_announcement_notifications(after_seq=None)["latest_seq"], 5)

        a6 = self.store.create_announcement(title="恢复后新公告", content="正文六", author_username="admin")
        self.assertEqual(a6["publish_seq"], 6)

    def test_poll_announcement_notifications_bootstrap_filter_pagination_and_resend(self) -> None:
        empty = self.store.poll_announcement_notifications(after_seq=None)
        self.assertEqual(
            empty,
            {
                "latest_seq": 0,
                "has_more": False,
                "items": [],
                "unread_count": 0,
                "total_count": 0,
                "latest_id": None,
                "latest_title": "",
            },
        )

        # Seed historical announcement before client connects
        hist = self.store.create_announcement(
            title="历史公告",
            content="连接前已发布",
            author_username="admin_a",
            author_display_name="张主任",
        )
        boot = self.store.poll_announcement_notifications(after_seq=None)
        self.assertEqual(
            boot,
            {
                "latest_seq": hist["publish_seq"],
                "has_more": False,
                "items": [],
                "unread_count": 0,
                "total_count": 1,
                "latest_id": None,
                "latest_title": "",
            },
        )
        cursor = boot["latest_seq"]

        # Publish 4 new announcements from two operators
        long_body = "系统将于今晚进行升级维护，" + ("请注意保存工作台内容。" * 20)
        self.clock.advance(60)
        n1 = self.store.create_announcement(
            title="系统维护置顶",
            content=long_body,
            is_pinned=True,
            author_username="admin_a",
            author_display_name="张主任",
        )
        self.clock.advance(60)
        n2 = self.store.create_announcement(
            title="自发公告",
            content="由 admin_b 发布",
            is_pinned=False,
            author_username="admin_b",
            author_display_name="李老师",
        )
        self.clock.advance(60)
        n3 = self.store.create_announcement(
            title="第三条公告",
            content="正文三",
            author_username="admin_a",
            author_display_name="张主任",
        )
        self.clock.advance(60)
        n4 = self.store.create_announcement(
            title="第四条公告",
            content="正文四",
            author_username="admin_c",
        )

        # Paginate 2 at a time (without operator exclusion)
        p1 = self.store.poll_announcement_notifications(after_seq=cursor, limit=2)
        self.assertTrue(p1["has_more"])
        self.assertEqual([it["announcement_id"] for it in p1["items"]], [n1["announcement_id"], n2["announcement_id"]])
        self.assertEqual(p1["latest_seq"], n2["publish_seq"])
        first = p1["items"][0]
        self.assertEqual(first["title"], "系统维护置顶")
        self.assertTrue(first["is_pinned"])
        self.assertEqual(first["send_count"], 1)
        self.assertFalse(first["is_resent"])
        self.assertEqual(first["sender_name"], "张主任")
        self.assertLessEqual(len(first["content_preview"]), 120)
        self.assertTrue(first["content_preview"].endswith("…"))
        self.assertEqual(first["target_url"], build_announcement_target_url(n1["announcement_id"]))

        p2 = self.store.poll_announcement_notifications(after_seq=p1["latest_seq"], limit=2)
        self.assertFalse(p2["has_more"])
        self.assertEqual([it["announcement_id"] for it in p2["items"]], [n3["announcement_id"], n4["announcement_id"]])
        self.assertEqual(p2["latest_seq"], n4["publish_seq"])
        self.assertEqual(p2["items"][1]["sender_name"], "admin_c")

        # Self-skip via exclude_operator still advances latest_seq
        excl = self.store.poll_announcement_notifications(after_seq=cursor, exclude_operator="admin_b")
        self.assertFalse(excl["has_more"])
        self.assertEqual(excl["latest_seq"], n4["publish_seq"])
        self.assertEqual(
            [it["announcement_id"] for it in excl["items"]],
            [n1["announcement_id"], n3["announcement_id"], n4["announcement_id"]],
        )

        # Silent edit does NOT re-appear; resend DOES re-appear with higher publish_seq & is_resent=True
        cur2 = p2["latest_seq"]
        self.clock.advance(60)
        self.store.update_announcement(
            n1["announcement_id"],
            title="静默改标题",
            content="不重发",
            is_pinned=True,
            operator_username="admin_a",
            resend=False,
        )
        self.assertEqual(self.store.poll_announcement_notifications(after_seq=cur2)["items"], [])

        self.clock.advance(60)
        resent = self.store.update_announcement(
            n1["announcement_id"],
            title="系统维护时间变更",
            content="改至明晚 23:00 进行",
            is_pinned=True,
            operator_username="admin_b",
            operator_display_name="李老师",
            resend=True,
        )
        assert resent is not None
        # Excluded for admin_b (last_sent_by), visible to admin_a
        self_poll = self.store.poll_announcement_notifications(after_seq=cur2, exclude_operator="admin_b")
        self.assertEqual(self_poll["items"], [])
        self.assertEqual(self_poll["latest_seq"], resent["publish_seq"])

        other_poll = self.store.poll_announcement_notifications(after_seq=cur2, exclude_operator="admin_a")
        self.assertEqual(len(other_poll["items"]), 1)
        item = other_poll["items"][0]
        self.assertEqual(item["announcement_id"], n1["announcement_id"])
        self.assertEqual(item["publish_seq"], resent["publish_seq"])
        self.assertTrue(item["is_resent"])
        self.assertEqual(item["send_count"], 2)
        self.assertEqual(item["sender_name"], "李老师")

    def test_per_user_read_tracking_clamping_resend_quiet_edit_pin_and_delete(self) -> None:
        self.assertEqual(self.store.get_announcement_read_seq(""), 0)
        self.assertEqual(self.store.get_announcement_read_seq("lib_a"), 0)
        with self.assertRaises(ValueError):
            self.store.mark_announcements_read("   ")

        a1 = self.store.create_announcement(
            title="公告一",
            content="正文一",
            is_pinned=False,
            author_username="admin",
            author_display_name="张主任",
        )
        self.clock.advance(60)
        a2 = self.store.create_announcement(
            title="置顶公告二",
            content="正文二",
            is_pinned=True,
            author_username="admin",
        )
        self.assertEqual((a1["publish_seq"], a2["publish_seq"]), (1, 2))

        # Before reading: both users see 2 unread
        self.assertEqual(
            self.store.get_announcement_unread_status("lib_a"),
            {"total": 2, "pinned": 1, "latest_seq": 2, "last_read_seq": 0, "unread_count": 2},
        )
        self.assertEqual(self.store.get_announcement_unread_status("lib_b")["unread_count"], 2)

        # Clamping: lib_a tries to mark up_to_seq=999 -> clamped to current latest_seq (2)
        self.assertEqual(self.store.mark_announcements_read("lib_a", up_to_seq=999), 2)
        self.assertEqual(self.store.get_announcement_read_seq("lib_a"), 2)
        self.assertEqual(self.store.get_announcement_unread_status("lib_a")["unread_count"], 0)
        # Re-marking with a lower seq must not rewind lib_a's cursor
        self.assertEqual(self.store.mark_announcements_read("lib_a", up_to_seq=1), 2)
        # Independent per-user state: lib_b still sees 2 unread
        self.assertEqual(self.store.get_announcement_unread_status("lib_b")["unread_count"], 2)

        # Next announcement gets seq=3 -> lib_a sees 1 unread (proving 999 was clamped!)
        self.clock.advance(60)
        a3 = self.store.create_announcement(
            title="新公告三",
            content="正文三",
            author_username="admin",
            author_display_name="张主任",
        )
        self.assertEqual(a3["publish_seq"], 3)
        self.assertEqual(self.store.get_announcement_unread_status("lib_a")["unread_count"], 1)
        self.assertEqual(self.store.get_announcement_unread_status("lib_b")["unread_count"], 3)

        # Deleting unread announcement a3 drops lib_a unread back to 0 (and lib_b to 2)
        self.assertTrue(self.store.delete_announcement(a3["announcement_id"]))
        self.assertEqual(self.store.get_announcement_unread_status("lib_a")["unread_count"], 0)
        self.assertEqual(self.store.get_announcement_unread_status("lib_b")["unread_count"], 2)

        # Quiet save (resend=False) and pin/unpin do NOT re-trigger unread for lib_a
        self.clock.advance(60)
        self.store.update_announcement(
            a1["announcement_id"],
            title="公告一（静默修正）",
            content="静默修订正文",
            is_pinned=False,
            operator_username="admin",
            resend=False,
        )
        self.store.set_announcement_pinned(a1["announcement_id"], is_pinned=True)
        self.store.set_announcement_pinned(a1["announcement_id"], is_pinned=False)
        self.assertEqual(self.store.get_announcement_unread_status("lib_a")["unread_count"], 0)

        # Edit & resend (resend=True) allocates publish_seq=4 -> re-triggers unread for lib_a!
        self.clock.advance(60)
        resent = self.store.update_announcement(
            a1["announcement_id"],
            title="公告一（重发更新）",
            content="请全体馆员重新查看",
            is_pinned=False,
            operator_username="admin2",
            operator_display_name="李主任",
            resend=True,
        )
        assert resent is not None
        self.assertEqual(resent["publish_seq"], 4)
        self.assertEqual(self.store.get_announcement_unread_status("lib_a")["unread_count"], 1)

        # list_announcements_for_user: pinned first (a2), then published_at DESC (a1 resent)
        user_list = self.store.list_announcements_for_user("lib_a")
        self.assertEqual(user_list["total"], 2)
        self.assertEqual(user_list["pinned"], 1)
        self.assertEqual(user_list["latest_seq"], 4)
        self.assertEqual(user_list["last_read_seq"], 2)
        self.assertEqual(user_list["unread_count"], 1)
        self.assertEqual(
            [(it["announcement_id"], it["is_unread"], it["sender_name"]) for it in user_list["items"]],
            [
                (a2["announcement_id"], False, "admin"),
                (a1["announcement_id"], True, "李主任"),
            ],
        )

        # poll_announcement_notifications with reader_username returns accurate unread_count & total_count
        boot_a = self.store.poll_announcement_notifications(after_seq=None, reader_username="lib_a")
        self.assertEqual(boot_a["unread_count"], 1)
        self.assertEqual(boot_a["total_count"], 2)
        self.assertEqual(boot_a["items"], [])

        inc_a = self.store.poll_announcement_notifications(after_seq=2, reader_username="lib_a")
        self.assertEqual(inc_a["unread_count"], 1)
        self.assertEqual(inc_a["total_count"], 2)
        self.assertEqual([it["announcement_id"] for it in inc_a["items"]], [a1["announcement_id"]])

        inc_b = self.store.poll_announcement_notifications(after_seq=2, reader_username="lib_b")
        self.assertEqual(inc_b["unread_count"], 2)
        self.assertEqual(inc_b["total_count"], 2)

        # Backwards compatibility when reader_username omitted
        no_reader = self.store.poll_announcement_notifications(after_seq=2)
        self.assertEqual(no_reader["unread_count"], 0)
        self.assertEqual(no_reader["total_count"], 2)

        # Mark all read without explicit up_to_seq advances to latest_seq (4)
        self.assertEqual(self.store.mark_announcements_read("lib_a"), 4)
        self.assertEqual(
            self.store.poll_announcement_notifications(after_seq=4, reader_username="lib_a")["unread_count"],
            0,
        )

    def test_announcement_feed_paginates_exact_read_versions_without_losing_new_publishes(self) -> None:
        for index in range(100):
            self.store.create_announcement(
                title=f"置顶公告 {index + 1}",
                content="分页回归",
                is_pinned=True,
                author_username="admin",
            )
            self.clock.advance(1)
        omitted = self.store.create_announcement(
            title="较旧普通公告",
            content="应留在未读",
            author_username="admin",
        )

        first = self.store.list_announcements_for_user("lib_a", limit=100)
        self.assertEqual(len(first["items"]), 100)
        self.assertTrue(all(item["is_pinned"] for item in first["items"]))
        self.assertEqual({item["publish_seq"] for item in first["items"]}, set(range(1, 101)))
        self.assertIsNone(first["previous_cursor"])
        self.assertIsNotNone(first["next_cursor"])

        concurrent = self.store.create_announcement(
            title="并发新公告",
            content="不得被旧页确认",
            author_username="admin",
        )
        self.assertEqual(concurrent["publish_seq"], 102)
        first_receipt = self.store.mark_displayed_announcements_read(
            "lib_a", [item["publish_seq"] for item in first["items"]]
        )
        self.assertEqual(first_receipt["unread_count"], 2)
        self.assertEqual(first_receipt["last_read_seq"], 100)

        def parse_cursor(value: str) -> tuple[int, int, str, int, float, float, int]:
            revision, snapshot, direction, pin, pin_time, published, aid = value.split(":")
            return int(revision), int(snapshot), direction, int(pin), float(pin_time), float(published), int(aid)

        older = self.store.list_announcements_for_user(
            "lib_a", limit=100, cursor=parse_cursor(first["next_cursor"])
        )
        self.assertEqual([item["announcement_id"] for item in older["items"]], [omitted["announcement_id"]])
        self.assertEqual(older["snapshot_seq"], 101)
        self.assertEqual(older["unread_count"], 2)
        second_receipt = self.store.mark_displayed_announcements_read(
            "lib_a", [item["publish_seq"] for item in older["items"]]
        )
        self.assertEqual(second_receipt["last_read_seq"], 101)
        self.assertEqual(second_receipt["unread_count"], 1)

        refreshed = self.store.list_announcements_for_user("lib_a", limit=100)
        self.assertEqual(refreshed["snapshot_seq"], 102)
        newest_page = self.store.list_announcements_for_user(
            "lib_a", limit=100, cursor=parse_cursor(refreshed["next_cursor"])
        )
        self.assertEqual(
            [item["publish_seq"] for item in newest_page["items"]],
            [102, 101],
        )
        self.assertEqual(
            [item["is_unread"] for item in newest_page["items"]],
            [True, False],
        )
        final_receipt = self.store.mark_displayed_announcements_read(
            "lib_a", [item["publish_seq"] for item in newest_page["items"]]
        )
        self.assertEqual(final_receipt["unread_count"], 0)
        self.assertEqual(final_receipt["last_read_seq"], 102)
        self.assertEqual(self.store.get_announcement_unread_status("lib_b")["unread_count"], 102)

        stale_cursor = parse_cursor(refreshed["next_cursor"])
        self.store.set_announcement_pinned(concurrent["announcement_id"], is_pinned=True)
        with self.assertRaisesRegex(ValueError, "announcement order changed"):
            self.store.list_announcements_for_user("lib_a", limit=100, cursor=stale_cursor)

    def test_restore_preserves_pinned_read_ahead_of_unread_announcement(self) -> None:
        self.store.create_announcement(title="未读公告", content="普通公告", author_username="admin")
        pinned = self.store.create_announcement(
            title="已读公告", content="置顶公告", author_username="admin", is_pinned=True,
        )
        self.store.mark_displayed_announcements_read("lib", [pinned["publish_seq"]])
        backup = self.root / "pinned.sqlite"
        self.store.export_sqlite_backup(backup)
        self.store.mark_announcements_read("lib", up_to_seq=pinned["publish_seq"])
        self.store.restore_from_sqlite(backup, include_config=True)
        feed = self.store.list_announcements_for_user("lib")
        self.assertEqual([(a["title"], a["is_unread"]) for a in feed["items"]],
                         [("已读公告", False), ("未读公告", True)])
        poll = self.store.poll_announcement_notifications(after_seq=0, reader_username="lib", limit=1)
        self.assertEqual([item["title"] for item in poll["items"]], ["未读公告"])
        self.assertFalse(poll["has_more"])

    def test_announcement_reads_survives_clear_history_and_restores_with_config(self) -> None:
        a1 = self.store.create_announcement(title="保留公告一", content="正文一", author_username="admin")
        a2 = self.store.create_announcement(title="保留公告二", content="正文二", author_username="admin")
        a3 = self.store.create_announcement(title="保留公告三", content="正文三", author_username="admin")
        self.assertEqual(self.store.mark_announcements_read("lib_keep", up_to_seq=a1["publish_seq"]), 1)
        partial = self.store.mark_displayed_announcements_read("lib_keep", [a3["publish_seq"]])
        self.assertEqual(partial["last_read_seq"], 1)
        self.assertEqual(partial["unread_count"], 1)
        self.assertEqual(self.store.mark_announcements_read("lib_all", up_to_seq=a3["publish_seq"]), 3)

        self.store.ingest_event(
            {
                "to_user": "acct-1",
                "from_user": "reader-1",
                "msg_type": "text",
                "msg_id": "msg-reads-1",
                "content": "测试消息",
            },
            FilterDecision(category="question", reason="normal", normalized_text="测试消息"),
        )
        backup_path = self.root / "backup_reads.sqlite"
        self.store.export_sqlite_backup(backup_path)

        # clear_operational_history preserves announcement_reads
        self.store.clear_operational_history()
        self.assertEqual(self.store.get_announcement_read_seq("lib_keep"), 1)
        self.assertEqual(self.store.get_announcement_read_seq("lib_all"), 3)

        # Advance lib_keep to 2 and add another user after backup
        self.store.mark_announcements_read("lib_keep", up_to_seq=2)
        self.store.mark_announcements_read("lib_after", up_to_seq=2)

        # restore_from_sqlite(include_config=False) leaves announcement_reads untouched
        self.store.restore_from_sqlite(backup_path, include_config=False)
        self.assertEqual(self.store.get_announcement_read_seq("lib_keep"), 2)
        self.assertEqual(self.store.get_announcement_read_seq("lib_after"), 2)

        # restore_from_sqlite(include_config=True) restores announcement_reads from backup
        restored = self.store.restore_from_sqlite(backup_path, include_config=True)
        self.assertEqual(restored["announcement_reads"], 2)
        self.assertEqual(restored["announcement_version_reads"], 1)
        self.assertEqual(self.store.get_announcement_read_seq("lib_keep"), 1)
        self.assertEqual(self.store.get_announcement_read_seq("lib_all"), 3)
        self.assertEqual(self.store.get_announcement_read_seq("lib_after"), 0)
        self.assertEqual(self.store.get_announcement_unread_status("lib_keep")["unread_count"], 1)
        self.assertEqual(self.store.get_announcement_unread_status("lib_after")["unread_count"], 3)


class AnnouncementNotificationHelperAndJsTests(unittest.TestCase):
    def test_target_url_and_announcement_notification_levels(self) -> None:
        self.assertEqual(build_announcement_target_url(42), "/dashboard/announcements#announcement-42")
        for lv in (NOTIFICATION_LEVEL_ALL, NOTIFICATION_LEVEL_MANUAL):
            self.assertTrue(should_notify_for_level(level=lv, item_kind="announcement"), msg=f"level={lv}")
        self.assertFalse(should_notify_for_level(level=NOTIFICATION_LEVEL_EMERGENCY, item_kind="announcement"))

    def test_notification_client_js_announcements_bootstrap_toasts_pagination_and_storage_sync(self) -> None:
        node_bin = shutil.which("node")
        self.assertIsNotNone(node_bin, "node is required to execute NOTIFICATION_SCRIPT announcement test")

        harness = r"""
const fs = require('fs');
const scriptSrc = fs.readFileSync(0, 'utf8');

function runAnnScenario(initialStorage, responses, opts) {
  const storage = Object.assign({}, initialStorage || {});
  const fetchedUrls = [];
  const nativeCalls = [];
  const toasts = [];
  let newMsgEvents = 0;
  let storageHandler = null;
  let respIdx = 0;
  let scheduled = null;

  function mkEl(tag, attrs) {
    const listeners = {};
    return {
      tagName: String(tag || 'div').toUpperCase(),
      attributes: Object.assign({}, attrs || {}),
      children: [],
      get firstChild() { return this.children[0] || null; },
      textContent: '',
      hidden: false,
      disabled: false,
      title: '',
      className: '',
      href: '',
      classList: { toggle() {}, add() {}, remove() {} },
      getAttribute(k) { return k in this.attributes ? this.attributes[k] : null; },
      setAttribute(k, v) { this.attributes[k] = String(v); },
      addEventListener(ev, fn) { listeners[ev] = fn; },
      appendChild(c) { c.parentNode = this; this.children.push(c); return c; },
      removeChild(c) { const i = this.children.indexOf(c); if (i >= 0) this.children.splice(i, 1); },
      querySelector() { return null; },
      querySelectorAll() { return []; },
    };
  }

  const toastBox = mkEl('div');
  const origAppend = toastBox.appendChild.bind(toastBox);
  toastBox.appendChild = (card) => {
    const head = card.children[0];
    const badgeText = head && head.children[0] ? head.children[0].textContent : '';
    const titleEl = card.children[1];
    const footEl = card.children[card.children.length - 1];
    const linkEl = footEl && footEl.children && footEl.children[0] && footEl.children[0].tagName === 'A'
      ? footEl.children[0]
      : null;
    toasts.push({
      className: card.className,
      badgeText,
      title: titleEl ? titleEl.textContent : '',
      linkHref: linkEl ? linkEl.href : '',
      linkText: linkEl ? linkEl.textContent : '',
    });
    return origAppend(card);
  };

  const bar = mkEl('div', {
    'data-poll-url': '/dashboard/notifications/poll',
    'data-icon-url': '/icon.png',
    'data-initial-open': '0',
    'data-initial-emergency': '0',
  });
  const elems = {
    'dashboard-notif-bar': bar,
    'dashboard-notif-toggle': mkEl('button'),
    'dashboard-notif-label': mkEl('span'),
    'dashboard-notif-test': mkEl('button'),
    'dashboard-notif-toasts': toastBox,
  };

  function FakeNotif(title, nOpts) {
    nativeCalls.push({
      title,
      body: nOpts && nOpts.body,
      tag: nOpts && nOpts.tag,
      requireInteraction: Boolean(nOpts && nOpts.requireInteraction),
    });
  }
  FakeNotif.permission = 'granted';
  FakeNotif.requestPermission = () => Promise.resolve('granted');

  global.CustomEvent = function(type) { this.type = type; };
  global.window = {
    Notification: FakeNotif,
    isSecureContext: true,
    localStorage: {
      getItem(k) { return Object.prototype.hasOwnProperty.call(storage, k) ? storage[k] : null; },
      setItem(k, v) { storage[k] = String(v); },
      removeItem(k) { delete storage[k]; },
    },
    location: { href: 'https://dashboard.example/dashboard/librarian', pathname: '/dashboard/librarian', hash: '' },
    addEventListener(ev, fn) { if (ev === 'storage') storageHandler = fn; },
    dispatchEvent(ev) { if (ev && ev.type === 'dashboard:new-messages') newMsgEvents++; },
    focus() {},
  };
  global.document = {
    title: 'Librarian',
    hidden: false,
    getElementById(id) { return elems[id] || null; },
    querySelector() { return mkEl('span'); },
    createElement(tag) { return mkEl(tag); },
    addEventListener() {},
  };
  global.setTimeout = (fn, ms) => { if (ms === 5000) scheduled = fn; return 1; };
  global.clearTimeout = () => {};
  global.fetch = (url) => {
    fetchedUrls.push(url);
    if (opts && opts.onFetch) opts.onFetch(storage, respIdx);
    const payload = responses[respIdx++];
    return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve(payload) });
  };

  eval(scriptSrc);

  async function flush() {
    for (let i = 0; i < 12; i++) await Promise.resolve();
  }
  async function tick() {
    if (scheduled) {
      const fn = scheduled;
      scheduled = null;
      fn();
      await flush();
    }
  }

  return (async () => {
    await flush();
    if (opts && opts.scripted) {
      await opts.scripted({ tick, flush, storage, triggerStorage: (e) => storageHandler && storageHandler(e) });
    } else {
      while (respIdx < responses.length && scheduled) {
        await tick();
      }
    }
    return {
      fetchedUrls,
      nativeCalls,
      toasts,
      newMsgEvents,
      finalAnnCursor: storage['library_dashboard_notif_announcement_cursor_v1'],
    };
  })();
}

(async () => {
  // 1) Bootstrap + pinned + resent + multi-item batch + self-skip + cross-tab storage sync
  const runLifecycle = (level) => runAnnScenario(
    {
      library_dashboard_notif_level_v1: level,
      library_dashboard_notif_cursor_v1: '0',
    },
    [
      // Poll 1: bootstrap (annCursor null -> sets cursor=5, zero alerts)
      { latest_id: 0, open_count: 0, emergency_count: 0, items: [], announcement_latest_seq: 5, announcement_has_more: false, announcement_items: [] },
      // Poll 2: fresh pinned announcement (seq 6)
      {
        latest_id: 0, open_count: 0, emergency_count: 0, items: [],
        announcement_latest_seq: 6, announcement_has_more: false,
        announcement_items: [{
          announcement_id: 10, publish_seq: 6, title: '寒假开馆安排',
          content_preview: '寒假期间主馆开放时间为 09:00-17:00',
          is_pinned: true, send_count: 1, is_resent: false,
          sender_name: '馆长室', published_hm: '10:30',
          target_url: '/dashboard/announcements#announcement-10',
        }],
      },
      // Poll 3: resent unpinned announcement (seq 7)
      {
        latest_id: 0, open_count: 0, emergency_count: 0, items: [],
        announcement_latest_seq: 7, announcement_has_more: false,
        announcement_items: [{
          announcement_id: 11, publish_seq: 7, title: '值班表更新',
          content_preview: '周五晚班已微调',
          is_pinned: false, send_count: 2, is_resent: true,
          sender_name: '排班组', published_hm: '11:05',
          target_url: '/dashboard/announcements#announcement-11',
        }],
      },
      // Poll 4: self-sent announcement advances latest_seq to 8 with empty items
      { latest_id: 0, open_count: 0, emergency_count: 0, items: [], announcement_latest_seq: 8, announcement_has_more: false, announcement_items: [] },
      // Poll 5: multi-item batch (1 pinned + 1 regular) -> picks pinned lead
      {
        latest_id: 0, open_count: 0, emergency_count: 0, items: [],
        announcement_latest_seq: 10, announcement_has_more: false,
        announcement_items: [
          {
            announcement_id: 12, publish_seq: 9, title: '重要置顶通知',
            content_preview: '消防演练通知',
            is_pinned: true, send_count: 1, is_resent: false,
            sender_name: '管理员', published_hm: '14:00',
            target_url: '/dashboard/announcements#announcement-12',
          },
          {
            announcement_id: 13, publish_seq: 10, title: '普通通知',
            content_preview: '常规提醒',
            is_pinned: false, send_count: 1, is_resent: false,
            sender_name: '管理员', published_hm: '14:02',
            target_url: '/dashboard/announcements#announcement-13',
          },
        ],
      },
      // Poll 6: after cross-tab storage sync to 25 -> requests after_announcement_seq=25
      { latest_id: 0, open_count: 0, emergency_count: 0, items: [], announcement_latest_seq: 25, announcement_has_more: false, announcement_items: [] },
    ],
    {
      scripted: async ({ tick, storage, triggerStorage }) => {
        await tick(); // Poll 2
        await tick(); // Poll 3
        await tick(); // Poll 4
        await tick(); // Poll 5
        // Simulate another tab advancing announcement cursor to 25 (and lower value 12 ignored)
        storage['library_dashboard_notif_announcement_cursor_v1'] = '25';
        triggerStorage({ key: 'library_dashboard_notif_announcement_cursor_v1' });
        await tick(); // Poll 6
      },
    },
  );

  const lifecycle = await runLifecycle('2');
  const emergency = await runLifecycle('3');

  // 2) Truncated pagination + multi-tab no-rewind
  const multiTabNoRewind = await runAnnScenario(
    {
      library_dashboard_notif_cursor_v1: '0',
      library_dashboard_notif_announcement_cursor_v1: '10',
    },
    [
      {
        latest_id: 0, open_count: 0, emergency_count: 0, items: [],
        announcement_latest_seq: 20, announcement_has_more: true,
        announcement_items: [
          { announcement_id: 1, publish_seq: 12, title: '旧页公告', content_preview: 'old', is_pinned: false, is_resent: false },
        ],
      },
    ],
    {
      onFetch: (storage) => {
        storage['library_dashboard_notif_announcement_cursor_v1'] = '50';
      },
    },
  );

  // 3) DB reset (has_more=false, latest < cursor) resets cleanly
  const dbReset = await runAnnScenario(
    {
      library_dashboard_notif_cursor_v1: '0',
      library_dashboard_notif_announcement_cursor_v1: '500',
    },
    [
      { latest_id: 0, open_count: 0, emergency_count: 0, items: [], announcement_latest_seq: 2, announcement_has_more: false, announcement_items: [] },
      {
        latest_id: 0, open_count: 0, emergency_count: 0, items: [],
        announcement_latest_seq: 3, announcement_has_more: false,
        announcement_items: [
          { announcement_id: 3, publish_seq: 3, title: '重置后公告', content_preview: '恢复通知', is_pinned: false, is_resent: false, sender_name: '管理员', published_hm: '15:00' },
        ],
      },
    ],
  );

  console.log(JSON.stringify({ lifecycle, emergency, multiTabNoRewind, dbReset }));
})();
"""
        proc = subprocess.run(
            [node_bin, "-e", harness],
            input=NOTIFICATION_SCRIPT,
            text=True,
            capture_output=True,
            check=True,
            timeout=10,
        )
        out = json.loads(proc.stdout)

        lc = out["lifecycle"]
        self.assertEqual(
            lc["fetchedUrls"],
            [
                "/dashboard/notifications/poll?after_id=0",
                "/dashboard/notifications/poll?after_id=0&after_announcement_seq=5",
                "/dashboard/notifications/poll?after_id=0&after_announcement_seq=6",
                "/dashboard/notifications/poll?after_id=0&after_announcement_seq=7",
                "/dashboard/notifications/poll?after_id=0&after_announcement_seq=8",
                "/dashboard/notifications/poll?after_id=0&after_announcement_seq=25",
            ],
        )
        self.assertEqual(lc["finalAnnCursor"], "25")
        self.assertEqual(lc["newMsgEvents"], 3)
        self.assertEqual(len(lc["nativeCalls"]), 3)
        self.assertEqual(out["emergency"]["nativeCalls"], [])
        self.assertEqual(out["emergency"]["toasts"], [])
        self.assertEqual(out["emergency"]["newMsgEvents"], 3)
        self.assertEqual(out["emergency"]["fetchedUrls"], lc["fetchedUrls"])

        # Call 1: pinned announcement
        self.assertEqual(lc["nativeCalls"][0]["title"], "【置顶公告】寒假开馆安排")
        self.assertEqual(lc["nativeCalls"][0]["body"], "10:30 · 馆长室：寒假期间主馆开放时间为 09:00-17:00")
        self.assertEqual(lc["nativeCalls"][0]["tag"], "library-announcement-10-6")
        self.assertTrue(lc["nativeCalls"][0]["requireInteraction"])
        self.assertEqual(lc["toasts"][0]["badgeText"], "置顶公告")
        self.assertIn("notif-toast--fallback", lc["toasts"][0]["className"])
        self.assertEqual(lc["toasts"][0]["linkHref"], "/dashboard/announcements#announcement-10")
        self.assertEqual(lc["toasts"][0]["linkText"], "查看公告板 →")

        # Call 2: resent unpinned announcement
        self.assertEqual(lc["nativeCalls"][1]["title"], "【公告更新】值班表更新")
        self.assertEqual(lc["nativeCalls"][1]["tag"], "library-announcement-11-7")
        self.assertFalse(lc["nativeCalls"][1]["requireInteraction"])
        self.assertEqual(lc["toasts"][1]["badgeText"], "修订重发")
        self.assertIn("notif-toast--fallback", lc["toasts"][1]["className"])

        # Call 3: multi-item batch picks pinned lead (#announcement-12)
        self.assertIn("2 条公告通知", lc["nativeCalls"][2]["title"])
        self.assertTrue(lc["nativeCalls"][2]["requireInteraction"])
        self.assertEqual(lc["toasts"][2]["linkHref"], "/dashboard/announcements#announcement-12")

        # Multi-tab no-rewind
        self.assertEqual(out["multiTabNoRewind"]["finalAnnCursor"], "50")
        self.assertEqual(out["multiTabNoRewind"]["nativeCalls"], [])

        # DB reset
        self.assertEqual(
            out["dbReset"]["fetchedUrls"],
            [
                "/dashboard/notifications/poll?after_id=0&after_announcement_seq=500",
                "/dashboard/notifications/poll?after_id=0&after_announcement_seq=2",
            ],
        )
        self.assertEqual(out["dbReset"]["finalAnnCursor"], "3")
        self.assertEqual(len(out["dbReset"]["nativeCalls"]), 1)
        self.assertEqual(out["dbReset"]["nativeCalls"][0]["title"], "【管理员公告】重置后公告")

    def test_notification_client_js_unread_state_and_modal_open_on_toast_click(self) -> None:
        node_bin = shutil.which("node")
        self.assertIsNotNone(node_bin, "node is required to execute NOTIFICATION_SCRIPT modal/unread test")

        harness = r"""
const fs = require('fs');
const scriptSrc = fs.readFileSync(0, 'utf8');

function runModalScenario(hasAnnBtn, responses) {
  const storage = {
    library_dashboard_notif_cursor_v1: '0',
    library_dashboard_notif_announcement_cursor_v1: '5',
  };
  const fetchedUrls = [];
  const stateEvents = [];
  const openEvents = [];
  const navUrls = [];
  const createdLinks = [];
  const nativeNotifs = [];
  let respIdx = 0;
  let scheduled = null;

  function mkEl(tag, attrs) {
    const listeners = {};
    return {
      tagName: String(tag || 'div').toUpperCase(),
      attributes: Object.assign({}, attrs || {}),
      children: [],
      parentNode: null,
      get firstChild() { return this.children[0] || null; },
      textContent: '',
      hidden: false,
      disabled: false,
      title: '',
      className: '',
      href: '',
      classList: { toggle() {}, add() {}, remove() {} },
      getAttribute(k) { return k in this.attributes ? this.attributes[k] : null; },
      setAttribute(k, v) { this.attributes[k] = String(v); },
      addEventListener(ev, fn) { listeners[ev] = fn; },
      trigger(ev, arg) { if (listeners[ev]) listeners[ev](arg); },
      appendChild(c) { c.parentNode = this; this.children.push(c); return c; },
      removeChild(c) {
        const i = this.children.indexOf(c);
        if (i >= 0) this.children.splice(i, 1);
        c.parentNode = null;
      },
      querySelector() { return null; },
      querySelectorAll() { return []; },
    };
  }

  const toastBox = mkEl('div');
  const bar = mkEl('div', {
    'data-poll-url': '/dashboard/notifications/poll',
    'data-icon-url': '/icon.png',
    'data-initial-open': '0',
    'data-initial-emergency': '0',
  });
  const elems = {
    'dashboard-notif-bar': bar,
    'dashboard-notif-toggle': mkEl('button'),
    'dashboard-notif-label': mkEl('span'),
    'dashboard-notif-test': mkEl('button'),
    'dashboard-notif-toasts': toastBox,
  };
  if (hasAnnBtn) {
    elems['dashboard-ann-btn'] = mkEl('button');
  }

  function FakeNotif(title, nOpts) {
    this.title = title;
    this.opts = nOpts;
    this.closed = false;
    this.close = () => { this.closed = true; };
    nativeNotifs.push(this);
  }
  FakeNotif.permission = 'granted';
  FakeNotif.requestPermission = () => Promise.resolve('granted');

  global.CustomEvent = function(type, init) {
    this.type = type;
    this.detail = init && init.detail;
  };
  const loc = {
    _href: 'https://dashboard.example/dashboard/librarian',
    get href() { return this._href; },
    set href(v) { this._href = v; navUrls.push(v); },
    pathname: '/dashboard/librarian',
    hash: '',
  };
  global.window = {
    Notification: FakeNotif,
    isSecureContext: true,
    localStorage: {
      getItem(k) { return Object.prototype.hasOwnProperty.call(storage, k) ? storage[k] : null; },
      setItem(k, v) { storage[k] = String(v); },
      removeItem(k) { delete storage[k]; },
    },
    location: loc,
    addEventListener() {},
    dispatchEvent(ev) {
      if (!ev) return;
      if (ev.type === 'dashboard:announcement-state') stateEvents.push(ev.detail);
      if (ev.type === 'dashboard:open-announcements') openEvents.push(ev.detail);
    },
    focus() {},
  };
  global.document = {
    title: 'Librarian',
    hidden: false,
    getElementById(id) { return elems[id] || null; },
    querySelector() { return mkEl('span'); },
    createElement(tag) {
      const el = mkEl(tag);
      if (tag === 'a') createdLinks.push(el);
      return el;
    },
    addEventListener() {},
  };
  global.setTimeout = (fn, ms) => { if (ms === 5000) scheduled = fn; return 1; };
  global.clearTimeout = () => {};
  global.fetch = (url) => {
    fetchedUrls.push(url);
    const payload = responses[respIdx++];
    return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve(payload) });
  };

  eval(scriptSrc);

  async function flush() {
    for (let i = 0; i < 12; i++) await Promise.resolve();
  }

  return (async () => {
    await flush();
    while (respIdx < responses.length && scheduled) {
      const fn = scheduled;
      scheduled = null;
      fn();
      await flush();
    }
    const toastCountBeforeClick = toastBox.children.length;
    const toastBadges = toastBox.children.map((card) => {
      const head = card.children[0];
      return head && head.children[0] ? head.children[0].textContent : '';
    });
    const nativeTitles = nativeNotifs.map((n) => n.title);
    const linkTexts = createdLinks.map((a) => a.textContent);
    createdLinks.forEach((a) => {
      a.trigger('click', { preventDefault() {} });
    });
    const toastCountAfterClick = toastBox.children.length;
    if (nativeNotifs.length && typeof nativeNotifs[0].onclick === 'function') {
      nativeNotifs[0].onclick();
    }
    return {
      fetchedUrls,
      stateEvents,
      openEvents,
      navUrls,
      linkTexts,
      toastBadges,
      nativeTitles,
      toastCountBeforeClick,
      toastCountAfterClick,
    };
  })();
}

(async () => {
  const librarian = await runModalScenario(true, [
    {
      latest_id: 0, open_count: 0, emergency_count: 0, items: [],
      announcement_latest_seq: 6, announcement_has_more: false,
      announcement_unread_count: 2, announcement_total_count: 4,
      announcement_items: [{
        announcement_id: 42, publish_seq: 6, title: '馆员弹窗公告',
        content_preview: '点击 toast 直接打开弹窗',
        is_pinned: false, send_count: 2, is_resent: true,
        sender_name: '管理员', published_hm: '09:30',
        target_url: '/dashboard/announcements#announcement-42',
      }],
    },
    {
      latest_id: 0, open_count: 0, emergency_count: 0, items: [],
      announcement_latest_seq: 6, announcement_has_more: false,
      announcement_unread_count: '0', announcement_total_count: '4',
      announcement_items: [],
    },
  ]);

  const admin = await runModalScenario(false, [
    {
      latest_id: 0, open_count: 0, emergency_count: 0, items: [],
      announcement_latest_seq: 6, announcement_has_more: false,
      announcement_unread_count: 1, announcement_total_count: 4,
      announcement_items: [{
        announcement_id: 42, publish_seq: 6, title: '管理员跳页公告',
        content_preview: '无 bell 按钮则保留原跳转行为',
        is_pinned: false, send_count: 1, is_resent: false,
        sender_name: '管理员', published_hm: '09:30',
        target_url: '/dashboard/announcements#announcement-42',
      }],
    },
  ]);

  console.log(JSON.stringify({ librarian, admin }));
})();
"""
        proc = subprocess.run(
            [node_bin, "-e", harness],
            input=NOTIFICATION_SCRIPT,
            text=True,
            capture_output=True,
            check=True,
            timeout=10,
        )
        out = json.loads(proc.stdout)

        lib = out["librarian"]
        self.assertEqual(
            lib["stateEvents"],
            [
                {
                    "unreadCount": 2,
                    "totalCount": 4,
                    "latestSeq": 6,
                    "hasNew": True,
                    "latestTitle": "馆员弹窗公告",
                    "latestId": 42,
                },
                {
                    "unreadCount": 0,
                    "totalCount": 4,
                    "latestSeq": 6,
                    "hasNew": False,
                    "latestTitle": "",
                    "latestId": None,
                },
            ],
        )
        self.assertEqual(lib["linkTexts"], ["查看公告 →"])
        self.assertEqual(lib["toastBadges"], ["新公告"])
        self.assertEqual(lib["nativeTitles"], ["【管理员公告】馆员弹窗公告"])
        self.assertEqual(lib["toastCountBeforeClick"], 1)
        self.assertEqual(lib["toastCountAfterClick"], 0)
        self.assertEqual(lib["navUrls"], [])
        self.assertEqual(lib["openEvents"], [{"focusId": 42}, {"focusId": 42}])

        adm = out["admin"]
        self.assertEqual(
            adm["stateEvents"],
            [
                {
                    "unreadCount": 1,
                    "totalCount": 4,
                    "latestSeq": 6,
                    "hasNew": True,
                    "latestTitle": "管理员跳页公告",
                    "latestId": 42,
                }
            ],
        )
        self.assertEqual(adm["linkTexts"], ["查看公告板 →"])
        self.assertEqual(adm["openEvents"], [])
        self.assertEqual(
            adm["navUrls"],
            [
                "https://dashboard.example/dashboard/announcements#announcement-42",
                "https://dashboard.example/dashboard/announcements#announcement-42",
            ],
        )

    def test_notification_client_js_wakes_on_focus_visibility_and_propagates_latest_meta(self) -> None:
        node_bin = shutil.which("node")
        self.assertIsNotNone(node_bin, "node is required to execute NOTIFICATION_SCRIPT focus/visibility test")
        harness = r"""
const fs = require('fs');
const scriptSrc = fs.readFileSync(0, 'utf8');

function mkEl(tag) {
  const attrs = {};
  const listeners = {};
  return {
    tagName: String(tag || 'div').toUpperCase(),
    textContent: '',
    hidden: false,
    disabled: false,
    title: '',
    className: '',
    children: [],
    parentNode: null,
    classList: { toggle() {}, add() {}, remove() {} },
    getAttribute(k) { return attrs[k] !== undefined ? attrs[k] : null; },
    setAttribute(k, v) { attrs[k] = String(v); },
    addEventListener(ev, fn) { (listeners[ev] = listeners[ev] || []).push(fn); },
    querySelectorAll() { return []; },
    appendChild(c) { c.parentNode = this; this.children.push(c); return c; },
    removeChild(c) {
      const i = this.children.indexOf(c);
      if (i >= 0) this.children.splice(i, 1);
      c.parentNode = null;
      return c;
    },
  };
}

let fakeNow = 100000;
const origNow = Date.now;
Date.now = () => fakeNow;

const bar = mkEl('div');
bar.setAttribute('data-poll-url', '/dashboard/notifications/poll');
bar.setAttribute('data-icon-url', '/icon.png');
bar.setAttribute('data-initial-open', '0');
bar.setAttribute('data-initial-emergency', '0');
const elems = {
  'dashboard-notif-bar': bar,
  'dashboard-notif-toggle': mkEl('button'),
  'dashboard-notif-label': mkEl('span'),
  'dashboard-notif-test': mkEl('button'),
  'dashboard-notif-levels': mkEl('div'),
  'dashboard-notif-toasts': mkEl('div'),
  'dashboard-ann-btn': mkEl('button'),
};
const storage = {
  library_dashboard_notif_cursor_v1: '0',
  library_dashboard_notif_announcement_cursor_v1: '5',
};
const winListeners = {};
const docListeners = {};
const stateEvents = [];
const scheduledDelays = [];
const fetchedUrls = [];
let scheduledFn = null;

function FakeNotification() {}
FakeNotification.permission = 'default';
global.CustomEvent = function(type, init) { this.type = type; this.detail = init && init.detail; };
global.window = {
  Notification: FakeNotification,
  isSecureContext: true,
  localStorage: {
    getItem(k) { return Object.prototype.hasOwnProperty.call(storage, k) ? storage[k] : null; },
    setItem(k, v) { storage[k] = String(v); },
    removeItem(k) { delete storage[k]; },
  },
  location: { href: 'https://dashboard.example/dashboard/librarian', pathname: '/dashboard/librarian', hash: '' },
  addEventListener(ev, fn) { (winListeners[ev] = winListeners[ev] || []).push(fn); },
  dispatchEvent(ev) {
    if (ev && ev.type === 'dashboard:announcement-state') stateEvents.push(ev.detail);
    (winListeners[ev.type] || []).forEach((fn) => fn(ev));
  },
  focus() {},
};
global.document = {
  title: 'Librarian',
  hidden: false,
  getElementById(id) { return elems[id] || null; },
  querySelector() { return mkEl('span'); },
  createElement(tag) { return mkEl(tag); },
  addEventListener(ev, fn) { (docListeners[ev] = docListeners[ev] || []).push(fn); },
};
global.setTimeout = (fn, ms) => {
  if (ms === 5000 || ms === 10000 || ms === 15000 || ms === 20000) {
    scheduledDelays.push(ms);
    scheduledFn = fn;
  }
  return scheduledDelays.length;
};
global.clearTimeout = () => {};

const responses = [
  // Poll 1: initial load while visible -> seq=5, unread=0
  { latest_id: 0, open_count: 0, emergency_count: 0, items: [], announcement_latest_seq: 5, announcement_has_more: false, announcement_unread_count: 0, announcement_total_count: 5, announcement_items: [] },
  // Poll 2: after window.focus (2s later) -> admin published seq=6 while user was in admin window!
  {
    latest_id: 0, open_count: 0, emergency_count: 0, items: [],
    announcement_latest_seq: 6, announcement_has_more: false,
    announcement_unread_count: 1, announcement_total_count: 6,
    announcement_latest_title: '窗口切换后新公告', announcement_latest_id: 60,
    announcement_items: [{
      announcement_id: 60, publish_seq: 6, title: '窗口切换后新公告',
      content_preview: '内容', is_pinned: false, send_count: 1, is_resent: false,
      sender_name: '管理员', published_hm: '15:30', target_url: '/dashboard/announcements#announcement-60',
    }],
  },
  // Poll 3: background poll while hidden -> schedules 15s hidden timer; then visibilitychange within 500ms must reschedule to 5s!
  { latest_id: 0, open_count: 0, emergency_count: 0, items: [], announcement_latest_seq: 6, announcement_has_more: false, announcement_unread_count: 1, announcement_total_count: 6, announcement_latest_title: '窗口切换后新公告', announcement_latest_id: 60, announcement_items: [] },
  // Poll 4: visibilitychange >1s later with cursor already bumped by another tab (announcement_items=[]) still propagates announcement_latest_title/id!
  { latest_id: 0, open_count: 0, emergency_count: 0, items: [], announcement_latest_seq: 7, announcement_has_more: false, announcement_unread_count: 2, announcement_total_count: 7, announcement_latest_title: '跨标签同步标题', announcement_latest_id: 70, announcement_items: [] },
];
let idx = 0;
global.fetch = (url) => {
  fetchedUrls.push(url);
  const payload = responses[idx++];
  return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve(payload) });
};

eval(scriptSrc);

async function flush() { for (let i = 0; i < 12; i++) await Promise.resolve(); }

(async () => {
  await flush();
  const delayAfterPoll1 = scheduledDelays[scheduledDelays.length - 1];

  // User returns to librarian window 2s later via window.focus -> must poll immediately!
  fakeNow += 2000;
  (winListeners['focus'] || []).forEach((fn) => fn());
  await flush();
  const countAfterFocus = fetchedUrls.length;

  // Tab hides and a background poll runs -> schedules 15000ms timer
  global.document.hidden = true;
  fakeNow += 15000;
  const bgFn = scheduledFn;
  scheduledFn = null;
  if (bgFn) bgFn();
  await flush();
  const delayWhileHidden = scheduledDelays[scheduledDelays.length - 1];

  // Tab returns 500ms later (<=1000ms debounce): must NOT leave 15000ms timer armed; must reschedule to 5000ms!
  global.document.hidden = false;
  fakeNow += 500;
  (docListeners['visibilitychange'] || []).forEach((fn) => fn());
  await flush();
  const delayAfterQuickReturn = scheduledDelays[scheduledDelays.length - 1];

  // Tab returns 1500ms later (>1000ms debounce) -> polls immediately & propagates fallback title/id even when announcement_items=[]
  fakeNow += 1500;
  (docListeners['visibilitychange'] || []).forEach((fn) => fn());
  await flush();

  Date.now = origNow;
  console.log(JSON.stringify({
    delayAfterPoll1,
    countAfterFocus,
    delayWhileHidden,
    delayAfterQuickReturn,
    totalFetches: fetchedUrls.length,
    stateEvents,
  }));
})();
"""
        proc = subprocess.run(
            [node_bin, "-e", harness],
            input=NOTIFICATION_SCRIPT,
            text=True,
            capture_output=True,
            check=True,
            timeout=10,
        )
        out = json.loads(proc.stdout)
        self.assertEqual(out["delayAfterPoll1"], 5000)
        self.assertEqual(out["countAfterFocus"], 2)
        self.assertEqual(out["delayWhileHidden"], 15000)
        self.assertEqual(out["delayAfterQuickReturn"], 5000)
        self.assertEqual(out["totalFetches"], 4)
        self.assertEqual(out["stateEvents"][-1]["latestTitle"], "跨标签同步标题")
        self.assertEqual(out["stateEvents"][-1]["latestId"], 70)
        self.assertEqual(out["stateEvents"][-1]["unreadCount"], 2)


if __name__ == "__main__":
    unittest.main()
