from __future__ import annotations

import sqlite3
import unittest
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

class Step5StoreTestsPresetDrafts(_Step5StoreTestsSupport):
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

if __name__ == "__main__":
    unittest.main()
