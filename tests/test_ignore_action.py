"""Unit and route tests for librarian ignore / restore actions (cases + inbox)."""

from __future__ import annotations

import asyncio
import base64
from html import unescape
import json
from pathlib import Path
import re
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from urllib.parse import urlencode, urlsplit

from fastapi import FastAPI

from support_backend import SupportPipeline, SupportStore
from support_backend.auth import PERM_VIEW_WORKBENCH
from support_backend.dashboard import create_dashboard_router
from support_backend.dashboard_inbox import format_inbox_history_payload, render_inbox
from support_backend.dashboard_librarian import render_librarian_workbench
from support_backend.eval_export import export_eval_candidates
from support_backend.filters import classify_message
from support_backend.schema import SCHEMA_VERSION, IngestResult


class _ASGIClient:
    def __init__(self, app: FastAPI):
        self.app = app

    def request(
        self,
        method: str,
        target: str,
        *,
        body: bytes = b"",
        headers: dict[str, str] | None = None,
        scheme: str = "https",
    ) -> SimpleNamespace:
        parsed = urlsplit(target)
        path = parsed.path or "/"
        provided = {name.lower(): value for name, value in (headers or {}).items()}
        raw_headers = []
        if "host" not in provided:
            raw_headers.append((b"host", b"dashboard.example"))
        raw_headers.extend(
            (name.encode("ascii"), value.encode("utf-8"))
            for name, value in provided.items()
        )
        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "method": method,
            "scheme": scheme,
            "path": path,
            "raw_path": path.encode("ascii"),
            "query_string": parsed.query.encode("ascii"),
            "root_path": "",
            "headers": raw_headers,
            "client": ("127.0.0.1", 12345),
            "server": ("dashboard.example", 443 if scheme == "https" else 80),
            "state": {},
        }
        response_start: dict[str, object] = {}
        response_body = bytearray()
        delivered = False

        async def receive():
            nonlocal delivered
            if not delivered:
                delivered = True
                return {"type": "http.request", "body": body, "more_body": False}
            return {"type": "http.disconnect"}

        async def send(message):
            if message["type"] == "http.response.start":
                response_start.update(message)
            elif message["type"] == "http.response.body":
                response_body.extend(message.get("body", b""))

        asyncio.run(self.app(scope, receive, send))
        response_headers: dict[str, str] = {}
        for key, value in response_start.get("headers", []):
            response_headers[key.decode("latin-1").lower()] = value.decode("latin-1")
        return SimpleNamespace(
            status_code=response_start["status"],
            headers=response_headers,
            text=response_body.decode("utf-8", errors="replace"),
        )


def _basic_auth(username: str, password: str) -> dict[str, str]:
    token = base64.b64encode(f"{username}:{password}".encode("utf-8")).decode("ascii")
    return {"authorization": f"Basic {token}"}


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


class IgnoreDashboardRouteTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name)
        self.now = 1_800_000_000.0
        self.store = SupportStore(self.root / "routes.db", clock=lambda: self.now)
        self.store.create_dashboard_user(
            username="librarian", password="librarian-test-password", department="circulation"
        )
        self.pipeline = SupportPipeline(self.store)
        self.app = FastAPI()
        self.app.state.support_pipeline = self.pipeline
        self.app.include_router(
            create_dashboard_router(
                admin_password="admin-test-password",
                librarian_password="librarian-test-password",
                public_origin="https://dashboard.example",
            )
        )
        self.client = _ASGIClient(self.app)
        self.csrf_headers = {
            "content-type": "application/x-www-form-urlencoded",
            "origin": "https://dashboard.example",
            "sec-fetch-site": "same-origin",
        }
        self.lib_headers = {**self.csrf_headers, **_basic_auth("librarian", "librarian-test-password")}

    def tearDown(self) -> None:
        self.store.close()
        self.tempdir.cleanup()

    def _ingest_emergency(self, reader_id: str) -> tuple[int, int]:
        content = "我被反锁在三楼了"
        ing = self.store.ingest_event(
            {
                "transport": "cloud",
                "to_user": "gh_lib",
                "from_user": reader_id,
                "msg_type": "text",
                "msg_id": reader_id,
                "content": content,
            },
            classify_message("text", content),
        )
        assert ing.staff_case_id is not None
        return ing.staff_case_id, ing.seq

    def test_case_ignore_restore_and_emergency_confirm_gate(self) -> None:
        todo_case = self.store.create_staff_case(
            account_id="gh_lib",
            reader_id="r_todo",
            summary="校园代理日结兼职",
            latest_message="校园代理日结兼职",
            case_kind="staff_todo",
        )
        emg_case = self.store.create_staff_case(
            account_id="gh_lib",
            reader_id="r_emg",
            summary="我被反锁在三楼了",
            latest_message="我被反锁在三楼了",
            case_kind="emergency",
        )

        # Both actions are in the menu. Only false alarms require confirmation.
        page = self.client.request(
            "GET",
            "/dashboard/librarian?view=cases",
            headers=_basic_auth("librarian", "librarian-test-password"),
        )
        self.assertEqual(page.status_code, 200)
        self.assertIn(f"/dashboard/librarian/cases/{todo_case.case_id}/ignore", page.text)
        self.assertIn("忽略（无需回复）", page.text)
        self.assertIn("忽略误报", page.text)

        # Cross-origin blocked
        bad_origin = self.client.request(
            "POST",
            f"/dashboard/librarian/cases/{todo_case.case_id}/ignore",
            body=urlencode({"view": "cases"}).encode(),
            headers={**self.lib_headers, "origin": "https://evil.example"},
        )
        self.assertEqual(bad_origin.status_code, 403)

        # 1-click ignore succeeds for normal todo
        resp = self.client.request(
            "POST",
            f"/dashboard/librarian/cases/{todo_case.case_id}/ignore",
            body=urlencode({"view": "cases"}).encode(),
            headers=self.lib_headers,
        )
        self.assertEqual(resp.status_code, 303)
        self.assertEqual(resp.headers["location"], "/dashboard/librarian?view=cases&result=ignored")
        self.assertEqual(self.store.get_staff_case_target(todo_case.case_id)["status"], "ignored")

        path = f"/dashboard/librarian/cases/{emg_case.case_id}/ignore"
        version = self._ignore_version(self._get_action_form(path, view="cases"))
        for fields, result, status in (
            ({}, "invalid", "open"),
            ({"ignore_version": version}, "invalid", "open"),
            ({"confirm": "yes"}, "ignore-stale", "open"),
            ({"confirm": "yes", "ignore_version": version}, "ignored", "ignored"),
        ):
            with self.subTest(fields=fields):
                self._submit_ignore(path, "cases", result, **fields)
                self.assertEqual(self.store.get_staff_case_target(emg_case.case_id)["status"], status)

        # Restore works
        restored = self.client.request(
            "POST",
            f"/dashboard/librarian/cases/{todo_case.case_id}/restore",
            body=urlencode({"view": "cases", "show": "all"}).encode(),
            headers=self.lib_headers,
        )
        self.assertEqual(restored.status_code, 303)
        self.assertIn("result=restored", restored.headers["location"])
        self.assertEqual(self.store.get_staff_case_target(todo_case.case_id)["status"], "open")

    def _get_action_form(self, path: str, *, view: str = "inbox") -> str:
        page = self.client.request("GET", f"/dashboard/librarian?view={view}", headers=self.lib_headers)
        self.assertEqual(page.status_code, 200)
        form = re.search(rf'<form\b[^>]*action="{re.escape(path)}"[^>]*>(.*?)</form>', page.text, re.DOTALL)
        self.assertIsNotNone(form, path)
        return form.group(1)

    def _ignore_version(self, form: str) -> str:
        return self._version_fields("cases", form)["ignore_version"]

    def _version_fields(self, view: str, form: str) -> dict[str, str]:
        field = "session_version" if view == "inbox" else "ignore_version"
        if view == "inbox":
            for legacy_field in ("ignore_version", "batch_seqs", "history_single"):
                self.assertNotIn(f'name="{legacy_field}"', form)
        match = re.search(rf'<input type="hidden" name="{field}" value="([^"]+)"', form)
        self.assertIsNotNone(match, f"missing {field} in GET form")
        return {field: unescape(match.group(1))}

    def _submit_ignore(self, path: str, view: str, result: str, **fields: str) -> None:
        response = self.client.request(
            "POST", path, body=urlencode({"view": view, **fields}).encode(), headers=self.lib_headers,
        )
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["location"], f"/dashboard/librarian?view={view}&result={result}")

    def test_inbox_ignore_requires_confirmation_for_linked_emergency(self) -> None:
        for source_only in (False, True):
            with self.subTest(source_only=source_only):
                case_id, seq = self._ingest_emergency(f"r_emg_{source_only}")
                if source_only:
                    # Leave staff_cases.source_event_seq as the only link.
                    with self.store._conn:
                        self.store._conn.execute(
                            "UPDATE inbound_events SET staff_case_id = NULL WHERE seq = ?", (seq,)
                        )
                        self.store._conn.execute(
                            "UPDATE staff_case_messages SET event_seq = NULL WHERE case_id = ?", (case_id,)
                        )

                def assert_state(status: str, *, ignored: bool = False) -> None:
                    self.assertEqual(self.store.get_staff_case_target(case_id)["status"], status)
                    row = self.store.list_librarian_inbox(through_seq=seq, limit=1)[0]
                    self.assertEqual((row["seq"], row["ignored"]), (seq, ignored))

                path = f"/dashboard/librarian/inbox/{seq}"
                form = self._get_action_form(f"{path}/ignore")
                self.assertIn('<input type="checkbox" name="confirm" value="yes" required>', form)
                self.assertIn("确认非紧急求助，无需回复", form)
                version = self._version_fields("inbox", form)

                for ignore, key in ((self.store.ignore_staff_case, case_id), (self.store.ignore_inbox_event, seq)):
                    with self.assertRaises(ValueError, msg=ignore.__name__):
                        ignore(key)
                    assert_state("open")

                for fields, result, status in (
                    ({}, "invalid", "open"),
                    (version, "invalid", "open"),
                    ({"confirm": "no", **version}, "invalid", "open"),
                    ({"confirm": "yes"}, "ignore-stale", "open"),
                    ({"confirm": "yes", **version}, "inbox-ignored", "ignored"),
                ):
                    with self.subTest(fields=fields):
                        self._submit_ignore(f"{path}/ignore", "inbox", result, **fields)
                        assert_state(status, ignored=status == "ignored")

                undo_form = self._get_action_form(f"{path}/restore")
                self.assertNotIn('name="confirm"', undo_form)
                restored = self.client.request(
                    "POST", f"{path}/restore",
                    body=urlencode({"view": "inbox", **self._version_fields("inbox", undo_form)}).encode(),
                    headers=self.lib_headers,
                )
                self.assertEqual(restored.status_code, 303)
                self.assertEqual(restored.headers["location"], "/dashboard/librarian?view=inbox&result=inbox-restored")
                assert_state("open")

                # Older inbox clients still submit the linked emergency case version.
                legacy = self.store.list_librarian_inbox(through_seq=seq, limit=1)[0]
                self._submit_ignore(f"{path}/ignore", "inbox", "inbox-ignored",
                                    confirm="yes", ignore_version=legacy["ignore_version"])
                assert_state("ignored", ignored=True)
                legacy = self.store.list_librarian_inbox(through_seq=seq, limit=1)[0]
                self._submit_ignore(f"{path}/restore", "inbox", "inbox-restored", ignore_version=legacy["ignore_version"])
                assert_state("open")

                self.store.close_staff_case(case_id)
                form = self._get_action_form(f"{path}/ignore")
                self.assertNotIn('name="confirm"', form)
                ignored = self.client.request(
                    "POST", f"{path}/ignore",
                    body=urlencode({"view": "inbox", **self._version_fields("inbox", form)}).encode(),
                    headers=self.lib_headers,
                )
                self.assertEqual(ignored.status_code, 303)
                self.assertEqual(ignored.headers["location"], "/dashboard/librarian?view=inbox&result=inbox-ignored")
                assert_state("closed", ignored=True)

    def test_batch_only_emergency_link_syncs_ignore_and_restore(self) -> None:
        reader_id = "r_batch_only"
        event = self._ingest_preview_text(reader_id, "batch-only", "借阅系统没有显示借阅记录。")
        assert event.batch is not None
        self.assertIsNotNone(self.store.flush_batch(event.batch.batch_id))
        case = self.store.create_staff_case(
            account_id="gh_lib", reader_id=reader_id, summary="误报待核实", case_kind="emergency",
        )
        with self.store._conn:
            self.store._conn.execute(
                "UPDATE merge_batches SET staff_case_id = ? WHERE batch_id = ?",
                (case.case_id, event.batch.batch_id),
            )

        paths = {
            "cases": f"/dashboard/librarian/cases/{case.case_id}",
            "inbox": f"/dashboard/librarian/inbox/{event.seq}",
        }
        prefixes = {"cases": "", "inbox": "inbox-"}

        def assert_state(ignored: bool) -> None:
            self.assertEqual(self.store.get_staff_case_target(case.case_id)["status"], "ignored" if ignored else "open")
            self.assertEqual({row["seq"]: row["ignored"] for row in self.store.list_librarian_inbox()}, {event.seq: ignored})

        for ignore_view, undo_view in (("cases", "inbox"), ("inbox", "cases")):
            with self.subTest(ignore=ignore_view, undo=undo_view):
                ignore = paths[ignore_view] + "/ignore"
                form = self._get_action_form(ignore, view=ignore_view)
                self.assertIn('<input type="checkbox" name="confirm" value="yes" required>', form)
                version = self._version_fields(ignore_view, form)
                pre_ignore_undo_version = self._version_fields(
                    undo_view, self._get_action_form(paths[undo_view] + "/ignore", view=undo_view),
                )
                self._submit_ignore(ignore, ignore_view, "invalid", **version)
                assert_state(False)
                self._submit_ignore(ignore, ignore_view, "ignore-stale", confirm="yes")
                assert_state(False)
                self._submit_ignore(ignore, ignore_view, prefixes[ignore_view] + "ignored",
                                    confirm="yes", **version)
                assert_state(True)

                undo = paths[undo_view] + "/restore"
                undo_version = self._version_fields(undo_view, self._get_action_form(undo, view=undo_view + "&show=all"))
                self._submit_ignore(undo, undo_view, "restore-stale", **pre_ignore_undo_version)
                assert_state(True)
                self._submit_ignore(undo, undo_view, prefixes[undo_view] + "restored", **undo_version)
                assert_state(False)

    def test_ambiguous_inbox_case_links_reject_writes(self) -> None:
        reader_id = "r_ambiguous"
        event = self._ingest_preview_text(reader_id, "ambiguous", "借阅系统没有显示借阅记录。")
        case_ids = [
            self.store.create_staff_case(
                account_id="gh_lib", reader_id=reader_id, summary=summary, source_event_seq=event.seq,
            ).case_id
            for summary in ("第一张工单", "第二张工单")
        ]
        # Two equally valid source links, with no direct link to disambiguate them.
        with self.store._conn:
            self.store._conn.execute("UPDATE inbound_events SET staff_case_id = NULL WHERE seq = ?", (event.seq,))

        for action, write in (("ignore", self.store.ignore_inbox_event), ("restore", self.store.restore_ignored_inbox_event)):
            with self.subTest(action=action):
                ignored = action == "restore"
                if ignored:
                    for case_id in case_ids:
                        self.assertIsNotNone(self.store.ignore_staff_case(case_id, expected_department="circulation"))
                    # An ambiguous event can still carry an ignored flag from older data.
                    with self.store._conn:
                        self.store._conn.execute(
                            "UPDATE inbound_events SET ignored_at_epoch = ? WHERE seq = ?", (self.now, event.seq),
                        )
                before = [self.store.get_staff_case_target(case_id) for case_id in case_ids]
                self.assertIsNone(write(event.seq))
                path = f"/dashboard/librarian/inbox/{event.seq}/{action}"
                page = self.client.request("GET", "/dashboard/librarian?view=inbox", headers=self.lib_headers)
                self.assertEqual(page.status_code, 200)
                self.assertNotIn(f'action="{path}"', page.text)
                for fields in ({}, {"session_version": "untrusted-version"}):
                    response = self.client.request(
                        "POST", path,
                        body=urlencode({"view": "inbox", **fields}).encode(), headers=self.lib_headers,
                    )
                    self.assertEqual(response.status_code, 404)
                self.assertEqual([self.store.get_staff_case_target(case_id) for case_id in case_ids], before)
                self.assertEqual(self.store.list_librarian_inbox()[0]["ignored"], ignored)

    def test_ignore_replied_inbox_linked_only_by_event_seq(self) -> None:
        case_id, seq = self._ingest_emergency("r_replied")
        self.assertTrue(self.store.mark_staff_case_replied(case_id, "请问现在能打开门了吗？"))
        with self.store._conn:
            self.store._conn.execute("UPDATE staff_cases SET source_event_seq = NULL WHERE case_id = ?", (case_id,))
            self.store._conn.execute("UPDATE inbound_events SET staff_case_id = NULL WHERE seq = ?", (seq,))

        path = f"/dashboard/librarian/inbox/{seq}/ignore"
        version = self._version_fields("inbox", self._get_action_form(path))
        self._submit_ignore(path, "inbox", "invalid", **version)
        self.assertEqual(self.store.get_staff_case_target(case_id)["status"], "replied")
        self.assertFalse(self.store.list_librarian_inbox()[0]["ignored"])

        self._submit_ignore(path, "inbox", "inbox-ignored", confirm="yes", **version)
        self.assertEqual(self.store.get_staff_case_target(case_id)["status"], "ignored")
        self.assertTrue(self.store.list_librarian_inbox()[0]["ignored"])

    def test_ignore_forms_go_stale_after_reader_image(self) -> None:
        reader_id = "r_image"
        case_id, seq = self._ingest_emergency(reader_id)
        case_path = f"/dashboard/librarian/cases/{case_id}/ignore"
        inbox_path = f"/dashboard/librarian/inbox/{seq}/ignore"
        old_forms = [
            (path, view, self._version_fields(view, self._get_action_form(path, view=view)))
            for path, view in ((case_path, "cases"), (inbox_path, "inbox"))
        ]

        image = self.store.ingest_event(
            {
                "transport": "cloud",
                "to_user": "gh_lib",
                "from_user": reader_id,
                "msg_type": "image",
                "msg_id": "reader-image",
                "content": "",
                "raw_body": '{"MediaId":"reader_image"}',
            },
            classify_message("image", ""),
        )
        self.assertEqual(image.staff_case_id, case_id)

        for path, view, version in old_forms:
            with self.subTest(view=view):
                self._submit_ignore(path, view, "ignore-stale", confirm="yes", **version)
                self.assertEqual(self.store.get_staff_case_target(case_id)["status"], "open")
                self.assertEqual(
                    {row["seq"]: row["ignored"] for row in self.store.list_librarian_inbox()},
                    {seq: False, image.seq: False},
                )

        # Only the latest message may anchor a new session form.
        page = self.client.request("GET", "/dashboard/librarian?view=inbox", headers=self.lib_headers)
        self.assertEqual(page.status_code, 200)
        self.assertNotIn(f'action="{inbox_path}"', page.text)
        fresh_path = f"/dashboard/librarian/inbox/{image.seq}/ignore"
        version = self._version_fields("inbox", self._get_action_form(fresh_path))
        self._submit_ignore(fresh_path, "inbox", "inbox-ignored", confirm="yes", **version)
        self.assertEqual(self.store.get_staff_case_target(case_id)["status"], "ignored")
        self.assertEqual(
            {row["seq"]: row["ignored"] for row in self.store.list_librarian_inbox()},
            {seq: True, image.seq: True},
        )
        undo = fresh_path.removesuffix("/ignore") + "/restore"
        self._submit_ignore(undo, "inbox", "inbox-restored", **self._version_fields("inbox", self._get_action_form(undo)))
        version = self._version_fields("cases", self._get_action_form(case_path, view="cases"))
        self._submit_ignore(case_path, "cases", "ignored", confirm="yes", **version)
        self.assertEqual(self.store.get_staff_case_target(case_id)["status"], "ignored")
        self.assertEqual(
            {row["seq"]: row["ignored"] for row in self.store.list_librarian_inbox()},
            {seq: True, image.seq: True},
        )

    def _get_emergency_ignore_forms(self, case_id: int, seq: int) -> dict[str, tuple[str, dict[str, str]]]:
        forms = {}
        for view, target in (("cases", case_id), ("inbox", seq)):
            path = f"/dashboard/librarian/{view}/{target}/ignore"
            forms[view] = (path, self._version_fields(view, self._get_action_form(path, view=view)))
        return forms

    def _assert_ignore_forms_stale(self, forms: dict[str, tuple[str, dict[str, str]]]) -> None:
        for view, (path, version) in forms.items():
            self._submit_ignore(path, view, "ignore-stale", confirm="yes", **version)

    def test_old_ignore_forms_stay_stale_after_either_undo(self) -> None:
        for undo_view, prefix in (("cases", ""), ("inbox", "inbox-")):
            for fresh_view, result in (("cases", "ignored"), ("inbox", "inbox-ignored")):
                with self.subTest(undo=undo_view, fresh=fresh_view):
                    case_id, seq = self._ingest_emergency(f"r_undo_{undo_view}_{fresh_view}")
                    old_forms = self._get_emergency_ignore_forms(case_id, seq)
                    path, version = old_forms[undo_view]
                    self._submit_ignore(path, undo_view, f"{prefix}ignored", confirm="yes", **version)
                    undo = path.removesuffix("/ignore") + "/restore"
                    undo_form = self._get_action_form(undo, view=undo_view + "&show=all")
                    restored = self.client.request(
                        "POST", undo,
                        body=urlencode({"view": undo_view, **self._version_fields(undo_view, undo_form)}).encode(),
                        headers=self.lib_headers,
                    )
                    self.assertEqual(restored.status_code, 303)
                    self.assertEqual(
                        restored.headers["location"], f"/dashboard/librarian?view={undo_view}&result={prefix}restored",
                    )

                    self._assert_ignore_forms_stale(old_forms)
                    self.assertEqual(self.store.get_staff_case_target(case_id)["status"], "open")
                    path, version = self._get_emergency_ignore_forms(case_id, seq)[fresh_view]
                    self._submit_ignore(path, fresh_view, result, confirm="yes", **version)
                    self.assertEqual(self.store.get_staff_case_target(case_id)["status"], "ignored")
                    self._submit_ignore(undo, undo_view, "restore-stale", **self._version_fields(undo_view, undo_form))
                    self.assertEqual(self.store.get_staff_case_target(case_id)["status"], "ignored")

    def test_restore_forms_expire_after_backup_restore(self) -> None:
        case_id, seq = self._ingest_emergency("undo_backup")
        path, version = self._get_emergency_ignore_forms(case_id, seq)["cases"]
        self._submit_ignore(path, "cases", "ignored", confirm="yes", **version)
        backup = self.root / "ignored.db"
        self.store.export_sqlite_backup(backup)
        for view, target in (("cases", case_id), ("inbox", seq)):
            undo = f"/dashboard/librarian/{view}/{target}/restore"
            old = self._version_fields(view, self._get_action_form(undo, view=view + "&show=all"))
            self.store.restore_from_sqlite(backup)
            self._submit_ignore(undo, view, "restore-stale")
            self._submit_ignore(undo, view, "restore-stale", **old)
            self.assertEqual(self.store.get_staff_case_target(case_id)["status"], "ignored")
            self.assertTrue(self.store.list_librarian_inbox()[0]["ignored"])

    def test_old_ignore_forms_stay_stale_after_same_backup_restore(self) -> None:
        case_id, seq = self._ingest_emergency("r_backup")
        backup = self.root / "backup.db"
        self.store.export_sqlite_backup(backup)
        forms = self._get_emergency_ignore_forms(case_id, seq)
        for view, result in (("cases", "ignored"), ("inbox", "inbox-ignored")):
            with self.subTest(view=view):
                self.store.restore_from_sqlite(backup)
                self._assert_ignore_forms_stale(forms)
                self.assertEqual(self.store.get_staff_case_target(case_id)["status"], "open")
                forms = self._get_emergency_ignore_forms(case_id, seq)
                path, version = forms[view]
                self._submit_ignore(path, view, result, confirm="yes", **version)
                self.assertEqual(self.store.get_staff_case_target(case_id)["status"], "ignored")

    def test_restore_normalizes_case_kinds(self) -> None:
        kinds = (
            ("Emergency", "emergency"),
            (" emergency ", "emergency"),
            ("emergency\t", "emergency"),
            ("STAFF_TODO", "staff_todo"),
            (" Unknown_Kind\t", " Unknown_Kind\t"),
        )
        cases = [self._ingest_emergency(f"r_backup_kind_{index}") for index in range(len(kinds))]
        backup = self.root / "legacy-kinds.db"
        self.store.export_sqlite_backup(backup)
        with sqlite3.connect(backup) as conn:
            conn.executemany(
                "UPDATE staff_cases SET case_kind = ? WHERE case_id = ?",
                [(raw, case_id) for (case_id, _), (raw, _) in zip(cases, kinds)],
            )
        conn.close()

        self.store.restore_from_sqlite(backup)

        self.assertEqual(self.store.get_open_case_counts()["emergency_count"], 3)
        for (case_id, seq), (raw, expected) in zip(cases, kinds):
            with self.subTest(case_kind=raw):
                self.assertEqual(self.store.get_staff_case_target(case_id)["case_kind"], expected)
                if expected == "emergency":
                    for view, (_, version) in self._get_emergency_ignore_forms(case_id, seq).items():
                        self.assertTrue(next(iter(version.values())), view)

    def test_same_time_followup_without_source_event_keeps_full_text(self) -> None:
        case_id, seq = self._ingest_emergency("legacy_preview")
        latest = "现场情况" * 40 + "最后一行"
        self.store.append_followup_to_staff_case(case_id, merged_text=latest)
        form = self._get_action_form(f"/dashboard/librarian/inbox/{seq}/ignore")
        self.assertIn(latest, form)
    def test_ignore_dialogs_show_latest_reader_message(self) -> None:
        reader_id = "r_preview"
        case_id, seq = self._ingest_emergency(reader_id)
        latest = "门牌是 305，入口朝东。"
        reply = "请在原地等候工作人员。"
        # A reader follow-up arrives before the earlier librarian reply finishes sending.
        reply_id = self.store.record_outbound_reply(
            account_id="gh_lib", reader_id=reader_id, trigger_kind="staff_case_reply",
            trigger_ref_id=case_id, content=reply, delivery_mode="direct_https", status="sending",
            outbox_case_id=case_id, outbox_reader_event_seq=seq,
        )
        self.now += 1
        followup = self.store.ingest_event(
            {
                "transport": "cloud", "to_user": "gh_lib", "from_user": reader_id,
                "msg_type": "text", "msg_id": "preview-followup", "content": latest,
            },
            classify_message("text", latest),
        )
        self.store.append_followup_to_staff_case(case_id, merged_text=latest, source_event_seq=followup.seq)
        self.now += 1
        self.assertTrue(self.store.finish_outbound_reply(reply_id, status="sent"))

        for view, key in (("cases", f"case-{case_id}"), ("inbox", str(followup.seq))):
            with self.subTest(view=view):
                page = self.client.request("GET", f"/dashboard/librarian?view={view}", headers=self.lib_headers)
                self.assertEqual(page.status_code, 200)
                dialog = re.search(rf'<dialog\b[^>]*id="inbox-operation-{key}-ignore"[^>]*>(.*?)</dialog>',
                                   page.text, re.DOTALL)
                self.assertIsNotNone(dialog, view)
                self.assertIn(latest, dialog.group(1))
                self.assertNotIn("我被反锁在三楼了", dialog.group(1))
                self.assertNotIn(reply, dialog.group(1))

    def _ingest_preview_text(
        self, reader_id: str, msg_id: str, text: str, *, account_id: str = "gh_lib",
    ) -> IngestResult:
        return self.store.ingest_event(
            {
                "transport": "cloud", "to_user": account_id, "from_user": reader_id,
                "msg_type": "text", "msg_id": msg_id, "content": text,
            },
            classify_message("text", text),
        )

    def test_ignore_previews_use_image_received_during_triage(self) -> None:
        reader_id = "r_triage_image"
        text = "借阅系统报错，发图给老师看。"
        source = self._ingest_preview_text(reader_id, "triage-text", text)
        assert source.batch is not None
        self.assertIsNotNone(self.store.flush_batch(source.batch.batch_id))
        self.now += 1
        image = self.store.ingest_event(
            {
                "transport": "cloud", "to_user": "gh_lib", "from_user": reader_id,
                "msg_type": "image", "msg_id": "triage-image", "content": "",
                "raw_body": '{"MediaId":"triage_image"}',
            },
            classify_message("image", ""),
        )
        assert image.pending_media_attachment_id is not None
        self.now += 1
        case = self.store.create_staff_case(
            account_id="gh_lib", reader_id=reader_id, summary=text, case_kind="emergency",
            source_batch_id=source.batch.batch_id, source_event_seq=source.seq,
        )
        for status, label, other_label in (
            ("pending", "图片加载中", "图片加载失败"),
            ("failed", "图片加载失败", "图片加载中"),
        ):
            if status == "failed":
                self.assertTrue(self.store.update_media_attachment_fetched(
                    image.pending_media_attachment_id, status=status, error="test fetch failure",
                ))
            for view, target in (("cases", case.case_id), ("inbox", image.seq)):
                with self.subTest(status=status, view=view):
                    form = self._get_action_form(f"/dashboard/librarian/{view}/{target}/ignore", view=view)
                    self.assertIn("[图片消息]", form)
                    self.assertIn(label, form)
                    self.assertNotIn(other_label, form)
                    self.assertNotIn(text, form)
                    if view == "inbox":
                        self.assertIn('<input type="checkbox" name="confirm" value="yes" required>', form)
                        self._version_fields("inbox", form)

    def test_ignore_previews_expand_original_source_text_not_merged_text(self) -> None:
        reader_id = "r_merged_preview"
        earlier = "借阅系统没有显示借阅记录。"
        original = "切换到另一个页面后仍然无法看到记录。" * 8 + "请帮忙核实。"
        first = self._ingest_preview_text(reader_id, "merge-first", earlier)
        self.now += 1
        source = self._ingest_preview_text(reader_id, "merge-source", original)
        assert first.batch is not None
        outcome = self.store.flush_batch(first.batch.batch_id)
        assert outcome is not None
        merged = outcome.batch.merged_text or ""
        self.assertIn(earlier, merged)
        self.assertIn(original, merged)
        case = self.store.create_staff_case(
            account_id="gh_lib", reader_id=reader_id, summary=earlier, latest_message=merged,
            source_batch_id=first.batch.batch_id, source_event_seq=source.seq, case_kind="emergency",
        )
        for view, target in (("cases", case.case_id), ("inbox", source.seq)):
            with self.subTest(view=view):
                form = self._get_action_form(f"/dashboard/librarian/{view}/{target}/ignore", view=view)
                self.assertIn(f"{original[:120]}…", form)
                self.assertRegex(form, rf"(?s)<details\b[^>]*>.*?{re.escape(original)}.*?</details>")
                self.assertNotIn(earlier, form)

    def test_mismatched_direct_inbox_links_do_not_preview_or_sync(self) -> None:
        for mismatch in ("reader", "account"):
            with self.subTest(mismatch=mismatch):
                reader_id = f"r_mismatch_{mismatch}"
                case_id, source_seq = self._ingest_emergency(reader_id)
                source_version = self._version_fields("inbox", self._get_action_form(
                    f"/dashboard/librarian/inbox/{source_seq}/ignore",
                ))
                foreign = self._ingest_preview_text(
                    "r_other" if mismatch == "reader" else reader_id, f"foreign-{mismatch}",
                    "请问周末什么时候开馆？", account_id="gh_other" if mismatch == "account" else "gh_lib",
                )
                with self.store._conn:
                    self.store._conn.execute(
                        "UPDATE inbound_events SET staff_case_id = ? WHERE seq = ?", (case_id, foreign.seq),
                    )

                def assert_state(status: str, *, source_ignored: bool = False, foreign_ignored: bool = False) -> None:
                    self.assertEqual(self.store.get_staff_case_target(case_id)["status"], status)
                    self.assertEqual(
                        {row["seq"]: row["ignored"] for row in self.store.list_librarian_inbox()
                         if row["seq"] in (source_seq, foreign.seq)},
                        {source_seq: source_ignored, foreign.seq: foreign_ignored},
                    )

                page = self.client.request("GET", "/dashboard/librarian?view=inbox", headers=self.lib_headers)
                self.assertEqual(page.status_code, 200)
                self.assertNotIn(f'action="/dashboard/librarian/inbox/{foreign.seq}/ignore"', page.text)
                self.assertIsNone(self.store.list_librarian_inbox()[0]["ignore_preview"])
                self.assertIsNone(self.store.ignore_inbox_event(foreign.seq))
                assert_state("open")
                response = self.client.request(
                    "POST", f"/dashboard/librarian/inbox/{foreign.seq}/ignore",
                    body=urlencode({"view": "inbox", "confirm": "yes", **source_version}).encode(),
                    headers=self.lib_headers,
                )
                self.assertEqual(response.status_code, 404)
                assert_state("open")
                path = f"/dashboard/librarian/cases/{case_id}/ignore"
                version = self._version_fields("cases", self._get_action_form(path, view="cases"))
                self._submit_ignore(path, "cases", "ignored", confirm="yes", **version)
                self.assertIsNone(self.store.restore_ignored_inbox_event(foreign.seq))
                assert_state("ignored", source_ignored=True)
                with self.store._conn:
                    self.store._conn.execute("UPDATE inbound_events SET ignored_at_epoch = ? WHERE seq = ?",
                                             (self.now, foreign.seq))
                undo = self._get_action_form(f"/dashboard/librarian/cases/{case_id}/restore", view="cases&show=all")
                self.store.restore_ignored_staff_case(case_id, ignore_version=self._ignore_version(undo))
                assert_state("open", foreign_ignored=True)

    def test_inbox_ignore_restore_and_permission_enforcement(self) -> None:
        old = self._ingest_preview_text("r_inbox", "old", "请问这本书可以续借吗？")
        assert old.batch is not None
        self.assertIsNotNone(self.store.flush_batch(old.batch.batch_id))
        self.now += 25 * 3600
        earlier = self._ingest_preview_text("r_inbox", "earlier", "发错窗口啦 买菜清单：牛奶")
        assert earlier.batch is not None
        self.assertIsNotNone(self.store.flush_batch(earlier.batch.batch_id))
        self.now += 1
        ing = self._ingest_preview_text("r_inbox", "latest", "发错窗口啦 买菜清单：鸡蛋")
        foreign_reader = self._ingest_preview_text("r_other", "outside-reader", "请问周末开馆时间？")
        foreign_account = self._ingest_preview_text(
            "r_inbox", "outside-account", "请问今天开馆时间？", account_id="gh_other",
        )
        assert ing.batch is not None
        self.assertNotEqual(earlier.batch.batch_id, ing.batch.batch_id)

        def assert_state(ignored: bool) -> None:
            self.assertEqual(
                {row["seq"]: row["ignored"] for row in self.store.list_librarian_inbox()},
                {old.seq: False, earlier.seq: ignored, ing.seq: ignored,
                 foreign_reader.seq: False, foreign_account.seq: False},
            )

        ignore_path = f"/dashboard/librarian/inbox/{ing.seq}/ignore"
        page = self.client.request("GET", "/dashboard/librarian?view=inbox", headers=self.lib_headers)
        self.assertEqual(page.status_code, 200)
        self.assertNotIn(f'action="/dashboard/librarian/inbox/{earlier.seq}/ignore"', page.text)
        self.assertIn(f'action="/dashboard/librarian/inbox/{old.seq}/ignore"', page.text)
        form = self._get_action_form(ignore_path)
        version = self._version_fields("inbox", form)

        # Read-only librarian without PERM_CLOSE_CASE gets 403
        self.store.create_dashboard_user(
            username="viewer_only",
            password="viewer-password",
            role="librarian",
            permissions=(PERM_VIEW_WORKBENCH,),
            department="circulation",
        )
        denied = self.client.request(
            "POST",
            ignore_path,
            body=urlencode({"view": "inbox", **version}).encode(),
            headers={**self.csrf_headers, **_basic_auth("viewer_only", "viewer-password")},
        )
        self.assertEqual(denied.status_code, 403)

        # Cross-origin requests cannot use an otherwise valid session form.
        denied = self.client.request(
            "POST", ignore_path,
            body=urlencode({"view": "inbox", **version}).encode(),
            headers={**self.lib_headers, "origin": "https://evil.example"},
        )
        self.assertEqual(denied.status_code, 403)
        assert_state(False)

        # A session token cannot be used against another session.
        self._submit_ignore(f"/dashboard/librarian/inbox/{old.seq}/ignore", "inbox", "ignore-stale", **version)
        assert_state(False)

        # Standard librarian ignores an ordinary inbox session without confirmation.
        self.assertNotIn('name="confirm"', form)
        ignored = self.client.request(
            "POST",
            ignore_path,
            body=urlencode({"view": "inbox", **version}).encode(),
            headers=self.lib_headers,
        )
        self.assertEqual(ignored.status_code, 303)
        self.assertEqual(ignored.headers["location"], "/dashboard/librarian?view=inbox&result=inbox-ignored")
        assert_state(True)

        # Restore inbox session
        restore_path = f"/dashboard/librarian/inbox/{ing.seq}/restore"
        undo_version = self._version_fields("inbox", self._get_action_form(restore_path))
        self._submit_ignore(restore_path, "inbox", "restore-stale", **version)
        denied = self.client.request(
            "POST", restore_path,
            body=urlencode({"view": "inbox", **undo_version}).encode(),
            headers={**self.csrf_headers, **_basic_auth("viewer_only", "viewer-password")},
        )
        self.assertEqual(denied.status_code, 403)
        assert_state(True)
        restored = self.client.request(
            "POST",
            restore_path,
            body=urlencode({"view": "inbox", **undo_version}).encode(),
            headers=self.lib_headers,
        )
        self.assertEqual(restored.status_code, 303)
        self.assertEqual(restored.headers["location"], "/dashboard/librarian?view=inbox&result=inbox-restored")
        assert_state(False)

        # Legacy single-event writes retain their original scope without a session token.
        legacy_path = f"/dashboard/librarian/inbox/{earlier.seq}"
        self._submit_ignore(f"{legacy_path}/ignore", "inbox", "inbox-ignored")
        self.assertEqual(
            {row["seq"]: row["ignored"] for row in self.store.list_librarian_inbox()},
            {old.seq: False, earlier.seq: True, ing.seq: False,
             foreign_reader.seq: False, foreign_account.seq: False},
        )
        self._submit_ignore(f"{legacy_path}/restore", "inbox", "inbox-restored")
        assert_state(False)

    def test_session_restore_form_stays_stale_when_new_message_arrives(self) -> None:
        reader_id = "r_new_message_after_ignore"
        old = self._ingest_preview_text(reader_id, "ignored-message", "借阅系统没有显示借阅记录。")
        path = f"/dashboard/librarian/inbox/{old.seq}"
        self._submit_ignore(f"{path}/ignore", "inbox", "inbox-ignored",
                            **self._version_fields("inbox", self._get_action_form(f"{path}/ignore")))
        undo = self._version_fields("inbox", self._get_action_form(f"{path}/restore"))

        self.now += 1
        new = self._ingest_preview_text(reader_id, "new-after-ignore", "重新登录后还是看不到记录。")
        latest_path = f"/dashboard/librarian/inbox/{new.seq}"
        for anchor in (path, latest_path):
            with self.subTest(anchor=anchor):
                self._submit_ignore(f"{anchor}/restore", "inbox", "restore-stale", **undo)
                self.assertEqual(
                    {row["seq"]: row["ignored"] for row in self.store.list_librarian_inbox()},
                    {old.seq: True, new.seq: False},
                )

        # The session is only partly ignored, so the current control ignores both messages.
        page = self.client.request("GET", "/dashboard/librarian?view=inbox", headers=self.lib_headers)
        self.assertEqual(page.status_code, 200)
        self.assertNotIn(f'action="{path}/restore"', page.text)
        self.assertNotIn(f'action="{latest_path}/restore"', page.text)
        self._submit_ignore(f"{latest_path}/ignore", "inbox", "inbox-ignored",
                            **self._version_fields("inbox", self._get_action_form(f"{latest_path}/ignore")))
        self.assertEqual(
            {row["seq"]: row["ignored"] for row in self.store.list_librarian_inbox()},
            {old.seq: True, new.seq: True},
        )
        self._submit_ignore(f"{latest_path}/restore", "inbox", "inbox-restored",
                            **self._version_fields("inbox", self._get_action_form(f"{latest_path}/restore")))
        self.assertEqual(
            {row["seq"]: row["ignored"] for row in self.store.list_librarian_inbox()},
            {old.seq: False, new.seq: False},
        )

    def test_session_ignore_requires_confirmation_for_emergency_in_earlier_batch(self) -> None:
        reader_id = "r_emergency_in_earlier_batch"
        earlier = self._ingest_preview_text(reader_id, "earlier-emergency", "借阅系统没有显示借阅记录。")
        assert earlier.batch is not None
        # Force two separate batches, then attach distinct cases to the two messages.
        self.assertIsNotNone(self.store.flush_batch(earlier.batch.batch_id))
        self.now += 1
        latest = self._ingest_preview_text(reader_id, "latest-other-batch", "请问怎样在手机上续借？")
        assert latest.batch is not None
        self.assertNotEqual(earlier.batch.batch_id, latest.batch.batch_id)
        emergency = self.store.create_staff_case(
            account_id="gh_lib", reader_id=reader_id, summary="借阅系统没有显示借阅记录。",
            source_event_seq=earlier.seq, case_kind="emergency",
        )
        ordinary = self.store.create_staff_case(
            account_id="gh_lib", reader_id=reader_id, summary="请问怎样在手机上续借？",
            source_event_seq=latest.seq, case_kind="staff_todo",
        )

        def assert_state(ignored: bool) -> None:
            for case in (emergency, ordinary):
                self.assertEqual(self.store.get_staff_case_target(case.case_id)["status"], "ignored" if ignored else "open")
            self.assertEqual(
                {row["seq"]: row["ignored"] for row in self.store.list_librarian_inbox()},
                {earlier.seq: ignored, latest.seq: ignored},
            )

        path = f"/dashboard/librarian/inbox/{latest.seq}"
        form = self._get_action_form(f"{path}/ignore")
        self.assertIn('<input type="checkbox" name="confirm" value="yes" required>', form)
        version = self._version_fields("inbox", form)
        self._submit_ignore(f"{path}/ignore", "inbox", "invalid", **version)
        assert_state(False)
        self._submit_ignore(f"{path}/ignore", "inbox", "inbox-ignored", confirm="yes", **version)
        assert_state(True)
        undo = self._get_action_form(f"{path}/restore")
        self.assertNotIn('name="confirm"', undo)
        self._submit_ignore(f"{path}/restore", "inbox", "inbox-restored", **self._version_fields("inbox", undo))
        assert_state(False)

        # Access to the latest message is not enough if an earlier case changed departments.
        version = self._version_fields("inbox", self._get_action_form(f"{path}/ignore"))
        self.assertIsNotNone(self.store.transfer_staff_case(
            emergency.case_id, expected_department="circulation", target_department="technology", actor="librarian",
        ))
        page = self.client.request("GET", "/dashboard/librarian?view=inbox", headers=self.lib_headers)
        self.assertEqual(page.status_code, 200)
        self.assertNotIn(f'action="{path}/ignore"', page.text)
        self._submit_ignore(f"{path}/ignore", "inbox", "not-found", confirm="yes", **version)
        assert_state(False)

    def test_session_ignore_does_not_change_case_spanning_separate_sessions(self) -> None:
        reader_id = "r_spanning_case"
        old = self._ingest_preview_text(reader_id, "old-case-message", "借阅系统没有显示借阅记录。")
        assert old.batch is not None
        self.assertIsNotNone(self.store.flush_batch(old.batch.batch_id))
        self.now += 25 * 3600
        latest = self._ingest_preview_text(reader_id, "new-case-message", "重新登录后还是看不到记录。")
        path = f"/dashboard/librarian/inbox/{latest.seq}/ignore"
        version = self._version_fields("inbox", self._get_action_form(path))
        case = self.store.create_staff_case(
            account_id="gh_lib", reader_id=reader_id, summary="借阅记录异常", source_event_seq=old.seq,
        )
        self.assertIsNotNone(self.store.append_followup_to_staff_case(
            case.case_id, merged_text="重新登录后还是看不到记录。", source_event_seq=latest.seq,
        ))
        page = self.client.request("GET", "/dashboard/librarian?view=inbox", headers=self.lib_headers)
        self.assertEqual(page.status_code, 200)
        self.assertNotIn(f'action="{path}"', page.text)
        self.assertNotIn(f'action="/dashboard/librarian/inbox/{old.seq}/ignore"', page.text)
        self._submit_ignore(path, "inbox", "not-found", **version)
        self.assertEqual(self.store.get_staff_case_target(case.case_id)["status"], "open")
        self.assertEqual(
            {row["seq"]: row["ignored"] for row in self.store.list_librarian_inbox()},
            {old.seq: False, latest.seq: False},
        )

        # A closed case no longer needs synchronization across session boundaries.
        self.store.close_staff_case(case.case_id)
        self._submit_ignore(path, "inbox", "inbox-ignored", **self._version_fields("inbox", self._get_action_form(path)))
        self.assertEqual(self.store.get_staff_case_target(case.case_id)["status"], "closed")
        self.assertEqual(
            {row["seq"]: row["ignored"] for row in self.store.list_librarian_inbox()},
            {old.seq: False, latest.seq: True},
        )

    def test_urgent_case_preview_excludes_text_merged_into_native_link(self) -> None:
        reader_id = "r_link_preview"
        earlier = "这个页面打不开"
        title = "图书馆座位预约指南"
        text = self._ingest_preview_text(reader_id, "link-preview-text", earlier)
        assert text.batch is not None
        self.now += 1
        link = self.store.ingest_event(
            {
                "transport": "cloud", "to_user": "gh_lib", "from_user": reader_id,
                "msg_type": "link", "msg_id": "link-preview-card", "content": "",
                "raw_body": (
                    f"<xml><MsgType>link</MsgType><Title>{title}</Title>"
                    "<Url>https://example.com/seat-guide</Url></xml>"
                ),
            },
            classify_message("link", ""),
        )
        outcome = self.store.flush_batch(text.batch.batch_id)
        assert outcome is not None
        self.assertEqual(outcome.event_seqs[-1], link.seq)
        merged = outcome.batch.merged_text or ""
        self.assertIn(earlier, merged)
        case = self.store.create_staff_case(
            account_id="gh_lib", reader_id=reader_id, summary=earlier, latest_message=merged,
            source_batch_id=text.batch.batch_id, source_event_seq=link.seq, case_kind="emergency",
        )
        assert case is not None

        for view, target in (("cases", case.case_id), ("inbox", link.seq)):
            with self.subTest(view=view):
                form = self._get_action_form(f"/dashboard/librarian/{view}/{target}/ignore", view=view)
                self.assertIn(title, form)
                self.assertNotIn(earlier, form)
                if view == "inbox":
                    self.assertIn('<input type="checkbox" name="confirm" value="yes" required>', form)
                    self._version_fields("inbox", form)

    def test_case_preview_without_staff_case_messages_prefers_original_inbox(self) -> None:
        case_id, seq = self._ingest_emergency("r_backup_original")
        summary = "门锁故障，等待维修。"
        backup = self.root / "without-case-messages.db"
        self.store.export_sqlite_backup(backup)
        with sqlite3.connect(backup) as conn:
            conn.execute("DROP TABLE staff_case_messages")
            conn.execute(
                "UPDATE staff_cases SET summary = ?, latest_message = ? WHERE case_id = ?",
                (summary, summary, case_id),
            )
        conn.close()
        self.store.restore_from_sqlite(backup)

        for view, target in (("cases", case_id), ("inbox", seq)):
            with self.subTest(view=view):
                form = self._get_action_form(f"/dashboard/librarian/{view}/{target}/ignore", view=view)
                self.assertIn("我被反锁在三楼了", form)
                self.assertNotIn(summary, form)
                self.assertNotIn("历史工单摘要", form)

    def test_ignore_previews_show_latest_inbox_when_case_message_is_missing(self) -> None:
        reader_id = "r_partial_history"
        case_id, seq = self._ingest_emergency(reader_id)
        self.now += 1
        latest = "后门也打不开，我在三楼西侧。"
        summary = "三楼门锁故障待处理。"
        followup = self._ingest_preview_text(reader_id, "partial-history", latest)
        self.assertIsNotNone(self.store.append_followup_to_staff_case(
            case_id, merged_text=summary, source_event_seq=followup.seq,
        ))
        with self.store._conn:
            removed = self.store._conn.execute(
                "DELETE FROM staff_case_messages WHERE case_id = ? AND event_seq = ?", (case_id, followup.seq),
            )
            self.assertEqual(removed.rowcount, 1)

        for view, target in (("cases", case_id), ("inbox", followup.seq)):
            with self.subTest(view=view):
                form = self._get_action_form(f"/dashboard/librarian/{view}/{target}/ignore", view=view)
                self.assertIn(latest, form)
                self.assertNotIn("我被反锁在三楼了", form)
                self.assertNotIn(summary, form)
                self.assertNotIn("历史工单摘要", form)

    def test_case_preview_without_original_inbox_shows_historical_summary(self) -> None:
        case_id, seq = self._ingest_emergency("r_backup_summary")
        backup = self.root / "summary-only.db"
        self.store.export_sqlite_backup(backup)
        with sqlite3.connect(backup) as conn:
            conn.execute("DROP TABLE staff_case_messages")
            conn.execute("DELETE FROM inbound_events WHERE seq = ?", (seq,))
        conn.close()
        self.store.restore_from_sqlite(backup)

        form = self._get_action_form(f"/dashboard/librarian/cases/{case_id}/ignore", view="cases")
        self.assertIn("历史工单摘要", form)
        self.assertIn("我被反锁在三楼了", form)
        self.assertNotIn("最新读者留言", form)

    def test_case_preview_shows_expired_image_notice(self) -> None:
        reader_id = "r_expired_preview"
        case_id, seq = self._ingest_emergency(reader_id)
        self.now += 1
        image = self.store.ingest_event(
            {
                "transport": "cloud", "to_user": "gh_lib", "from_user": reader_id,
                "msg_type": "image", "msg_id": "expired-preview-image", "content": "",
                "raw_body": '{"MediaId":"expired_preview_image"}',
            },
            classify_message("image", ""),
        )
        assert image.pending_media_attachment_id is not None
        self.assertTrue(self.store.update_media_attachment_fetched(
            image.pending_media_attachment_id, status="expired",
        ))

        for view, target in (("cases", case_id), ("inbox", image.seq)):
            with self.subTest(view=view):
                form = self._get_action_form(f"/dashboard/librarian/{view}/{target}/ignore", view=view)
                self.assertIn("[图片消息]", form)
                self.assertIn("图片已过期或未随备份恢复", form)
                self.assertNotIn("图片加载失败", form)


if __name__ == "__main__":
    unittest.main()
