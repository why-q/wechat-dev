"""Unit and route tests for librarian ignore / restore actions (cases + inbox)."""

from __future__ import annotations

import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from support_backend import SupportStore
from support_backend.dashboard_inbox_history import format_inbox_history_payload
from frontend.dashboard_inbox import render_inbox
from frontend.dashboard_librarian import render_librarian_workbench
from support_backend.eval_export import export_eval_candidates
from support_backend.filters import classify_message
from support_backend.schema import SCHEMA_VERSION

class IgnoreStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name)
        self.now = 1_800_000_000.0
        self.store = SupportStore(self.root / "ignore.db", clock=lambda: self.now)

    def tearDown(self) -> None:
        self.store.close()
        self.tempdir.cleanup()

    def test_schema_v11_migration_adds_ignored_columns_to_v10_db(self) -> None:
        self.assertGreaterEqual(SCHEMA_VERSION, 11)
        legacy_db = self.root / "v10.db"
        conn = sqlite3.connect(str(legacy_db))
        conn.executescript(
            """
            CREATE TABLE schema_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            INSERT INTO schema_meta(key, value) VALUES('schema_version', '10');
            CREATE TABLE inbound_events (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                dedup_key TEXT UNIQUE,
                transport TEXT NOT NULL,
                received_at_epoch REAL NOT NULL,
                received_at_utc TEXT NOT NULL,
                create_time TEXT NOT NULL,
                account_id TEXT NOT NULL,
                reader_id TEXT NOT NULL,
                msg_type TEXT NOT NULL,
                event TEXT NOT NULL,
                msg_id TEXT,
                content TEXT NOT NULL,
                filter_category TEXT NOT NULL,
                filter_reason TEXT NOT NULL,
                batch_id INTEGER,
                staff_case_id INTEGER,
                feedback_id INTEGER,
                client_ip TEXT NOT NULL,
                wx_headers_json TEXT NOT NULL,
                raw_body TEXT NOT NULL,
                expires_at_epoch REAL,
                link_meta_json TEXT NOT NULL DEFAULT '',
                context_consumed_at_epoch REAL
            );
            """
        )
        conn.commit()
        conn.close()

        migrated = SupportStore(legacy_db, clock=lambda: self.now)
        try:
            self.assertEqual(migrated.overview_metrics()["schema_version"], SCHEMA_VERSION)
            with migrated._lock:
                cols = {
                    str(r["name"])
                    for r in migrated._conn.execute("PRAGMA table_info(inbound_events)").fetchall()
                }
            self.assertIn("ignored_at_epoch", cols)
            self.assertIn("ignored_by", cols)
        finally:
            migrated.close()

    def test_ignore_case_excludes_kpis_72h_reopen_notifications_and_eval_export(self) -> None:
        ing = self.store.ingest_event(
            {
                "transport": "cloud",
                "to_user": "gh_lib",
                "from_user": "reader_ad",
                "msg_type": "text",
                "msg_id": "m_ad_1",
                "content": "兼职刷单日结300加微信abc123",
            },
            classify_message("text", "兼职刷单日结300加微信abc123"),
        )
        case = self.store.create_staff_case(
            account_id="gh_lib",
            reader_id="reader_ad",
            summary="兼职刷单日结300加微信abc123",
            latest_message="兼职刷单日结300加微信abc123",
            source_event_seq=ing.seq,
            case_kind="staff_todo",
        )
        with self.store._lock, self.store._conn:
            self.store._conn.execute(
                "UPDATE inbound_events SET staff_case_id = ? WHERE seq = ?",
                (case.case_id, ing.seq),
            )

        self.now += 120.0
        ignored = self.store.ignore_staff_case(case.case_id, ignored_by="librarian_a")
        self.assertIsNotNone(ignored)
        assert ignored is not None
        self.assertEqual(ignored.status, "ignored")
        self.assertEqual(ignored.closed_by, "librarian_a")

        # 1) Excluded from open queues, today_stats, response_stats, recent_closed, notifications
        analytics_open = self.store.dashboard_librarian_analytics(include_closed=False)
        self.assertEqual(analytics_open["open_counts"]["total"], 0)
        self.assertEqual(analytics_open["today_stats"]["created"], 0)
        self.assertEqual(analytics_open["today_stats"]["closed"], 0)
        self.assertIsNone(analytics_open["response_stats"]["avg_minutes"])
        self.assertEqual(analytics_open["recent_closed"], [])
        self.assertEqual(self.store.poll_manual_reply_notifications()["open_count"], 0)

        # 2) Excluded from 72h follow-up & closed-case reopen
        self.assertIsNone(
            self.store.get_latest_active_staff_case("gh_lib", "reader_ad")
        )
        self.assertIsNone(
            self.store.find_recent_closed_matching_case(
                account_id="gh_lib",
                reader_id="reader_ad",
                merged_text="还是不行 兼职刷单日结300",
                reopen_window_seconds=72 * 3600.0,
            )
        )

        # 3) Linked inbox event marked ignored & hidden in unreplied view
        all_inbox = self.store.list_librarian_inbox(hide_auto_replied=False)
        self.assertEqual(len(all_inbox), 1)
        self.assertTrue(all_inbox[0]["ignored"])
        self.assertEqual(all_inbox[0]["ignored_by"], "librarian_a")
        self.assertEqual(self.store.count_librarian_inbox(hide_auto_replied=True), 0)
        self.assertEqual(self.store.list_librarian_inbox(hide_auto_replied=True), [])

        # 4) Visible in show=all (include_closed=True) with restore button and NO draft-preset button
        analytics_all = self.store.dashboard_librarian_analytics(include_closed=True)
        self.assertEqual(len(analytics_all["closed_cases"]), 1)
        self.assertEqual(analytics_all["closed_cases"][0]["status"], "ignored")
        wb_html = render_librarian_workbench(
            analytics_all,
            inbox_html="",
            active_view="cases",
            show_closed=True,
            can_reply=True,
            can_close=True,
            can_draft_preset=True,
        )
        self.assertIn("已忽略", wb_html)
        self.assertIn(f"/dashboard/librarian/cases/{case.case_id}/restore", wb_html)
        self.assertNotIn(f"/dashboard/librarian/cases/{case.case_id}/draft-preset", wb_html)

        # 5) Inbox history payload labels ignored case cleanly
        raw_hist = self.store.get_inbox_message_history(ing.seq)
        self.assertIsNotNone(raw_hist)
        assert raw_hist is not None
        formatted_hist = format_inbox_history_payload(raw_hist, can_reply=True)
        self.assertEqual(formatted_hist["case"]["status"], "ignored")
        self.assertEqual(formatted_hist["case"]["status_label"], "已忽略")

        # 6) Excluded from eval_export staff_cases candidates
        export_res = export_eval_candidates(
            db_path=self.root / "ignore.db",
            out_path=self.root / "candidates.jsonl",
            days=7,
            now_epoch=self.now,
        )
        self.assertEqual(export_res["exported_count"], 0)

        # 7) Restoring brings case back to open and clears event ignored flag
        restored = self.store.restore_ignored_staff_case(case.case_id)
        self.assertIsNotNone(restored)
        assert restored is not None
        self.assertEqual(restored.status, "open")
        self.assertEqual(self.store.dashboard_librarian_analytics()["open_counts"]["total"], 1)
        inbox_after = self.store.list_librarian_inbox(hide_auto_replied=True)
        self.assertEqual(len(inbox_after), 1)
        self.assertFalse(inbox_after[0]["ignored"])

    def test_ignore_inbox_event_syncs_linked_case_and_reply_unignores(self) -> None:
        ing = self.store.ingest_event(
            {
                "transport": "cloud",
                "to_user": "gh_lib",
                "from_user": "reader_fav",
                "msg_type": "text",
                "msg_id": "m_fav_1",
                "content": "收藏文章：周末做菜食谱合集 https://example.com/cook",
            },
            classify_message("text", "收藏文章：周末做菜食谱合集 https://example.com/cook"),
        )
        case = self.store.create_staff_case(
            account_id="gh_lib",
            reader_id="reader_fav",
            summary="收藏文章：周末做菜食谱合集",
            latest_message="收藏文章：周末做菜食谱合集 https://example.com/cook",
            source_event_seq=ing.seq,
            case_kind="staff_todo",
        )

        # Ignore from inbox -> linked open case also transitions to ignored
        res = self.store.ignore_inbox_event(ing.seq, ignored_by="librarian_b")
        self.assertIsNotNone(res)
        assert res is not None
        self.assertEqual(res["ignored_case_id"], case.case_id)
        self.assertEqual(self.store.get_staff_case_target(case.case_id)["status"], "ignored")

        # Inbox render shows 已忽略 + 撤销忽略
        html_all = render_inbox(self.store, can_reply=True, can_ignore=True, hide_auto_replied=False)
        self.assertIn("已忽略", html_all)
        self.assertIn(f"/dashboard/librarian/inbox/{ing.seq}/restore", html_all)

        # Replying to an ignored case clears ignored state on both case and inbox event
        ok = self.store.mark_staff_case_replied(case.case_id, "您好，有馆藏需要可随时咨询。", operator_username="librarian_b")
        self.assertTrue(ok)
        self.assertEqual(self.store.get_staff_case_target(case.case_id)["status"], "replied")
        inbox_now = self.store.list_librarian_inbox()
        self.assertFalse(inbox_now[0]["ignored"])

    def _ingest_flushed_triage(
        self,
        *,
        reader_id: str,
        msg_id: str,
        content: str,
        stage_path: str,
        decision_route: str = "tier2",
        decision_confidence: float | None = 0.35,
        with_case: bool = False,
    ) -> tuple[int, int, int | None]:
        ing = self.store.ingest_event(
            {
                "transport": "cloud",
                "to_user": "gh_lib",
                "from_user": reader_id,
                "msg_type": "text",
                "msg_id": msg_id,
                "content": content,
            },
            classify_message("text", content),
        )
        assert ing.batch is not None
        batch_id = ing.batch.batch_id
        outcome = self.store.flush_batch(batch_id)
        assert outcome is not None
        case_id: int | None = None
        if with_case:
            case = self.store.create_staff_case(
                account_id="gh_lib",
                reader_id=reader_id,
                summary=content,
                latest_message=content,
                source_batch_id=batch_id,
                source_event_seq=ing.seq,
                case_kind="staff_todo",
            )
            case_id = case.case_id
        self.store.record_triage_run(
            batch_id=batch_id,
            account_id="gh_lib",
            reader_id=reader_id,
            generation=ing.batch.generation,
            clarified_already=False,
            stage_path=stage_path,
            decision_route=decision_route,
            decision_confidence=decision_confidence,
            staff_case_id=case_id,
        )
        return ing.seq, batch_id, case_id

    def _export_records(self, *, days: int = 7, out_name: str = "candidates.jsonl") -> tuple[dict[str, object], list[dict[str, object]]]:
        out_path = self.root / out_name
        summary = export_eval_candidates(
            db_path=self.root / "ignore.db",
            out_path=out_path,
            days=days,
            now_epoch=self.now,
        )
        raw = out_path.read_text(encoding="utf-8")
        records = [json.loads(line) for line in raw.splitlines() if line.strip()]
        return summary, records

    def test_eval_export_excludes_ignored_triaged_fallback_case_and_restores(self) -> None:
        seq, _batch_id, case_id = self._ingest_flushed_triage(
            reader_id="reader_spam_fb",
            msg_id="m_spam_fb_1",
            content="兼职刷单日结300加微信abc123",
            stage_path="tier2_fallback",
            decision_confidence=0.35,
            with_case=True,
        )
        assert case_id is not None

        summary_before, recs_before = self._export_records(out_name="before.jsonl")
        self.assertEqual(summary_before["exported_count"], 1)
        self.assertEqual(recs_before[0]["sources"], ["staff_cases", "triage_runs"])

        # Ignore via staff case -> excluded from BOTH staff_cases and triage_runs
        self.now += 60.0
        self.assertIsNotNone(self.store.ignore_staff_case(case_id, ignored_by="librarian_a"))
        summary_ignored, recs_ignored = self._export_records(out_name="ignored.jsonl")
        self.assertEqual(summary_ignored["exported_count"], 0)
        self.assertEqual(recs_ignored, [])

        # Restore staff case -> re-included from BOTH sources
        self.now += 60.0
        self.assertIsNotNone(self.store.restore_ignored_staff_case(case_id))
        summary_restored, recs_restored = self._export_records(out_name="restored.jsonl")
        self.assertEqual(summary_restored["exported_count"], 1)
        self.assertEqual(recs_restored[0]["sources"], ["staff_cases", "triage_runs"])

        # Ignore via inbox event -> also excludes linked case & triage_runs
        self.now += 60.0
        res = self.store.ignore_inbox_event(seq, ignored_by="librarian_b")
        self.assertIsNotNone(res)
        summary_inbox_ign, _ = self._export_records(out_name="inbox_ignored.jsonl")
        self.assertEqual(summary_inbox_ign["exported_count"], 0)

    def test_eval_export_excludes_ignored_inbox_triage_runs_without_case(self) -> None:
        seq_clarify, _, _ = self._ingest_flushed_triage(
            reader_id="reader_clarify_ign",
            msg_id="m_clarify_1",
            content="加群领资料链接点这里",
            stage_path="decision_clarify",
            decision_route="clarify",
            decision_confidence=0.88,
            with_case=False,
        )
        seq_lowconf, _, _ = self._ingest_flushed_triage(
            reader_id="reader_lowconf_ign",
            msg_id="m_lowconf_1",
            content="发错窗口了买点苹果香蕉",
            stage_path="tier2_short",
            decision_route="tier2",
            decision_confidence=0.45,
            with_case=False,
        )

        summary_before, _ = self._export_records(out_name="nocase_before.jsonl")
        self.assertEqual(summary_before["exported_count"], 2)

        self.assertIsNotNone(self.store.ignore_inbox_event(seq_clarify, ignored_by="librarian_a"))
        summary_mid, recs_mid = self._export_records(out_name="nocase_mid.jsonl")
        self.assertEqual(summary_mid["exported_count"], 1)
        self.assertEqual(recs_mid[0]["question"], "发错窗口了买点苹果香蕉")

        self.assertIsNotNone(self.store.ignore_inbox_event(seq_lowconf, ignored_by="librarian_a"))
        summary_all_ign, _ = self._export_records(out_name="nocase_all_ign.jsonl")
        self.assertEqual(summary_all_ign["exported_count"], 0)

        # Restoring an ignored inbox event re-includes its triage_run
        self.assertIsNotNone(self.store.restore_ignored_inbox_event(seq_clarify))
        summary_restored, recs_restored = self._export_records(out_name="nocase_restored.jsonl")
        self.assertEqual(summary_restored["exported_count"], 1)
        self.assertEqual(recs_restored[0]["question"], "加群领资料链接点这里")

        # Multi-message merged batch without case: excluded only when ALL retained events are ignored
        merge_db = self.root / "merge_ignore.db"
        merge_now = self.now
        merge_store = SupportStore(merge_db, merge_enabled=True, clock=lambda: merge_now)
        try:
            e1 = merge_store.ingest_event(
                {
                    "transport": "cloud",
                    "to_user": "gh_lib",
                    "from_user": "reader_multi",
                    "msg_type": "text",
                    "msg_id": "m_multi_1",
                    "content": "发错了第一条",
                },
                classify_message("text", "发错了第一条"),
            )
            merge_now += 1.0
            e2 = merge_store.ingest_event(
                {
                    "transport": "cloud",
                    "to_user": "gh_lib",
                    "from_user": "reader_multi",
                    "msg_type": "text",
                    "msg_id": "m_multi_2",
                    "content": "发错了第二条",
                },
                classify_message("text", "发错了第二条"),
            )
            merge_now += 5.0
            flushed = merge_store.flush_due_batches()
            self.assertEqual(len(flushed), 1)
            merge_store.record_triage_run(
                batch_id=flushed[0].batch.batch_id,
                account_id="gh_lib",
                reader_id="reader_multi",
                generation=flushed[0].batch.generation,
                clarified_already=False,
                stage_path="decision_clarify",
                decision_route="clarify",
                decision_confidence=0.85,
            )
            with merge_store._conn:
                merge_store._conn.execute(
                    """
                    INSERT INTO staff_cases(
                        account_id, reader_id, source_batch_id, case_kind, status,
                        summary, latest_message, created_at_epoch, created_at_utc,
                        updated_at_epoch, updated_at_utc
                    ) VALUES (
                        'gh_lib', 'reader_multi', ?, 'staff_todo', 'open',
                        '发错了第一条', '发错了第一条', ?, '2026-11-30T00:00:00+00:00',
                        ?, '2026-11-30T00:00:00+00:00'
                    )
                    """,
                    (flushed[0].batch.batch_id, merge_now, merge_now),
                )

            # Ignoring only 1 of 2 messages keeps the batch eligible
            self.assertIsNotNone(merge_store.ignore_inbox_event(e1.seq, ignored_by="librarian_a"))
            partial = export_eval_candidates(
                db_path=merge_db,
                out_path=self.root / "multi_partial.jsonl",
                days=7,
                now_epoch=merge_now,
            )
            self.assertEqual(partial["exported_count"], 1)
            partial_out = (self.root / "multi_partial.jsonl").read_text(encoding="utf-8")
            self.assertEqual(json.loads(partial_out)["question"], "发错了第二条")
            self.assertNotIn("发错了第一条", partial_out)

            # Ignoring both excludes the batch
            self.assertIsNotNone(merge_store.ignore_inbox_event(e2.seq, ignored_by="librarian_a"))
            both = export_eval_candidates(
                db_path=merge_db,
                out_path=self.root / "multi_both.jsonl",
                days=7,
                now_epoch=merge_now,
            )
            self.assertEqual(both["exported_count"], 0)
        finally:
            merge_store.close()

    def test_eval_export_purges_ignored_text_from_expired_batch_summaries(self) -> None:
        db_path = self.root / "expired_mixed_ignore.db"
        now = [self.now]
        store = SupportStore(
            db_path, merge_enabled=True, retention_seconds=7 * 86400, clock=lambda: now[0]
        )
        try:
            events = []
            for index, content in enumerate(("忽略的敏感内容", "保留的公开问题"), start=1):
                ing = store.ingest_event(
                    {
                        "transport": "cloud",
                        "to_user": "gh_lib",
                        "from_user": "reader_expired_mixed",
                        "msg_type": "text",
                        "msg_id": f"m_expired_mixed_{index}",
                        "content": content,
                    },
                    classify_message("text", content),
                )
                events.append(ing)
                now[0] += 1
            now[0] += 5
            flushed = store.flush_due_batches()
            self.assertEqual(len(flushed), 1)
            store.record_triage_run(
                batch_id=flushed[0].batch.batch_id,
                account_id="gh_lib",
                reader_id="reader_expired_mixed",
                generation=flushed[0].batch.generation,
                clarified_already=False,
                stage_path="decision_clarify",
                decision_route="clarify",
                decision_confidence=0.85,
            )
            store.create_preset_draft(
                source_event_seq=events[0].seq,
                source_question="忽略的敏感内容",
                now_epoch=now[0],
            )
            self.assertIsNotNone(store.ignore_inbox_event(events[0].seq))
            now[0] += 8 * 86400
            store.purge_expired_events(now_epoch=now[0])

            out_path = self.root / "expired_mixed_ignore.jsonl"
            summary = export_eval_candidates(
                db_path=db_path,
                out_path=out_path,
                days=14,
                now_epoch=now[0],
            )
            records = [json.loads(line) for line in out_path.read_text(encoding="utf-8").splitlines()]
            self.assertEqual(summary["exported_count"], 1)
            self.assertEqual(records[0]["question"], "保留的公开问题")
            self.assertNotIn("忽略的敏感内容", out_path.read_text(encoding="utf-8"))
            draft = store._conn.execute(
                "SELECT source_question FROM preset_drafts"
            ).fetchone()
            self.assertEqual(draft["source_question"], "")
        finally:
            store.close()


    def test_eval_export_keeps_expired_non_ignored_batches_and_excludes_expired_ignored_case(
        self,
    ) -> None:
        self.store.retention_seconds = 7 * 86400
        # 1) Non-ignored clarify batch (no staff case) -> should survive inbound_events expiry
        self._ingest_flushed_triage(
            reader_id="reader_legit_old",
            msg_id="m_legit_old",
            content="研讨室预约规则是什么",
            stage_path="decision_clarify",
            decision_route="clarify",
            decision_confidence=0.85,
            with_case=False,
        )
        # 2) Ignored fallback case -> must stay excluded even after inbound_events expiry
        _, _, ignored_case_id = self._ingest_flushed_triage(
            reader_id="reader_spam_old",
            msg_id="m_spam_old",
            content="高薪兼职扫码进群",
            stage_path="tier2_fallback",
            decision_confidence=0.30,
            with_case=True,
        )
        assert ignored_case_id is not None
        self.assertIsNotNone(self.store.ignore_staff_case(ignored_case_id, ignored_by="librarian_a"))

        # Advance past 7-day retention and purge expired inbound_events & batch_messages
        self.now += 8 * 86400.0
        purged = self.store.purge_expired_events(now_epoch=self.now)
        self.assertGreaterEqual(purged, 2)
        with self.store._lock:
            ie_cnt = self.store._conn.execute("SELECT COUNT(*) FROM inbound_events").fetchone()[0]
            bm_cnt = self.store._conn.execute("SELECT COUNT(*) FROM batch_messages").fetchone()[0]
        self.assertEqual(ie_cnt, 0)
        self.assertEqual(bm_cnt, 0)

        summary, recs = self._export_records(days=14, out_name="after_expiry.jsonl")
        self.assertEqual(summary["exported_count"], 1)
        self.assertEqual(recs[0]["question"], "研讨室预约规则是什么")
        self.assertEqual(recs[0]["sources"], ["triage_runs"])

    def test_eval_export_triage_runs_compatible_with_pre_v11_db(self) -> None:
        legacy_db = self.root / "legacy_pre_v11_export.db"
        conn = sqlite3.connect(str(legacy_db))
        ts = self.now - 3600.0
        conn.executescript(
            """
            CREATE TABLE merge_batches (
                batch_id INTEGER PRIMARY KEY AUTOINCREMENT,
                merged_text TEXT
            );
            CREATE TABLE triage_runs (
                run_id INTEGER PRIMARY KEY AUTOINCREMENT,
                batch_id INTEGER NOT NULL,
                stage_path TEXT NOT NULL,
                decision_confidence REAL,
                created_at_epoch REAL NOT NULL
            );
            CREATE TABLE inbound_events (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                batch_id INTEGER,
                content TEXT NOT NULL
            );
            """
        )
        with conn:
            conn.execute("INSERT INTO merge_batches(batch_id, merged_text) VALUES (1, '静音舱怎么预约')")
            conn.execute(
                "INSERT INTO triage_runs(batch_id, stage_path, decision_confidence, created_at_epoch) "
                "VALUES (1, 'tier2_fallback', 0.4, ?)",
                (ts,),
            )
            conn.execute("INSERT INTO inbound_events(batch_id, content) VALUES (1, '静音舱怎么预约')")
        conn.close()

        out_path = self.root / "legacy_out.jsonl"
        summary = export_eval_candidates(
            db_path=legacy_db,
            out_path=out_path,
            days=7,
            now_epoch=self.now,
        )
        self.assertEqual(summary["exported_count"], 1)
        recs = [json.loads(line) for line in out_path.read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertEqual(recs[0]["question"], "静音舱怎么预约")

if __name__ == "__main__":
    from test_ignore_action_case_and_emergency_ignore import IgnoreDashboardRouteTests as _IgnoreDashboardRouteTests
    from test_ignore_action_stale_forms_and_previews import IgnoreDashboardRouteTestsStaleFormsAndPreviews as _IgnoreDashboardRouteTestsStaleFormsAndPreviews
    from test_ignore_action_session_ignore_and_history import IgnoreDashboardRouteTestsSessionIgnoreAndHistory as _IgnoreDashboardRouteTestsSessionIgnoreAndHistory
    unittest.main()
