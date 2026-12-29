from __future__ import annotations

from contextlib import closing
import csv
import io
import json
import sqlite3
import stat
import unittest
from unittest import mock
from support_backend.db import SupportStore
from support_backend.eval_export import CSV_FIELDNAMES, export_eval_candidates

if __package__:
    from tests._eval_export_fixtures import (
        _ExportEvalCandidatesTestsSupport,
    )
else:
    from _eval_export_fixtures import (
        _ExportEvalCandidatesTestsSupport,
    )

class ExportEvalCandidatesTests(_ExportEvalCandidatesTestsSupport):
    def test_export_jsonl_redaction_dedup_privacy_and_permissions(self) -> None:
        db_path = self._create_full_db()
        self._seed_sample_db(db_path)
        out_path = self.tmp_dir / "nested" / "eval-candidates.jsonl"

        summary = export_eval_candidates(
            db_path=db_path,
            out_path=out_path,
            days=7,
            limit=50,
            min_confidence_threshold=0.75,
            now_epoch=self.now_epoch,
        )

        self.assertEqual(summary["format"], "jsonl")
        self.assertEqual(summary["days"], 7)
        self.assertEqual(summary["exported_count"], 5)
        self.assertEqual(summary["redacted_count"], 1)
        self.assertEqual(summary["deduped_skipped"], 1)
        self.assertEqual(
            summary["source_breakdown"],
            {"triage_runs": 3, "triage_feedback": 0, "staff_cases": 2, "preset_drafts": 1},
        )

        # Enforce 0600 permissions
        mode = stat.S_IMODE(out_path.stat().st_mode)
        self.assertEqual(mode, 0o600)

        raw_output = out_path.read_text(encoding="utf-8")
        # Never leak reader_id, account_id, msg_id, client_ip, or exact timestamps
        for forbidden in (
            "oReaderSecretOpenID1234567890",
            "gh_secret_acct",
            "9988776655443322",
            "10.20.30.40",
            "202310123456",
            "202499887766",
            "13900139000",
            "13811112222",
            "stu@stu.edu.cn",
            "other@stu.edu.cn",
            "oAbCdEfGhIjKlMnOpQrStUvWx",
            "oZyXwVuTsRqPoNmLkJiHgFeDc",
            "T16:30:00",
            "T01:55:00",
            "十天前的旧问题",
            "开馆时间几点",
        ):
            self.assertNotIn(forbidden, raw_output)

        records = [json.loads(line) for line in raw_output.splitlines() if line.strip()]
        self.assertEqual(len(records), 5)

        by_question = {rec["question"]: rec for rec in records}

        # Deduplicated tier2_fallback + staff_cases record
        quiet_pod_q = (
            "静音舱怎么预约？学号[REDACTED_ID] 手机[REDACTED_PHONE] "
            "邮箱[REDACTED_EMAIL] openid:[REDACTED_OPENID] 电话0754-86502958"
        )
        self.assertIn(quiet_pod_q, by_question)
        rec = by_question[quiet_pod_q]
        self.assertEqual(rec["date_bucket"], "2026-11-30")  # UTC+8 rollover verified
        self.assertEqual(rec["suggested_action"], "abstain")
        self.assertEqual(rec["review_status"], "draft")
        self.assertEqual(rec["sources"], ["staff_cases", "triage_runs"])
        self.assertEqual(
            rec["candidate_reasons"],
            ["low_confidence", "staff_case:staff_todo", "tier2_fallback"],
        )
        self.assertEqual(rec["occurrence_count"], 2)
        self.assertEqual(
            rec["redaction_tags"],
            ["email", "long_id", "mobile_phone", "openid"],
        )
        self.assertAlmostEqual(rec["min_confidence"], 0.42)

        # Clarify record
        self.assertEqual(by_question["预约"]["suggested_action"], "clarify")
        # Low-confidence Tier 2 short answer record
        self.assertEqual(by_question["寒假借书怎么算逾期？"]["suggested_action"], "answer")
        self.assertIn("low_confidence", by_question["寒假借书怎么算逾期？"]["candidate_reasons"])
        # Staff case fallback to summary
        self.assertEqual(by_question["我的账户莫名被扣了逾期费"]["suggested_action"], "staff")
        # Preset draft record
        self.assertEqual(by_question["校外访客怎么进馆？"]["suggested_action"], "answer")
        self.assertEqual(by_question["校外访客怎么进馆？"]["sources"], ["preset_drafts"])

    def test_deduplication_preserves_newest_admin_feedback(self) -> None:
        db_path = self._create_full_db()
        self._seed_sample_db(db_path)
        with closing(sqlite3.connect(db_path)) as conn, conn:
            conn.execute("UPDATE merge_batches SET merged_text = '预约' WHERE batch_id = 4")
            run_ids = dict(conn.execute("SELECT batch_id, run_id FROM triage_runs"))
        store = SupportStore(db_path)
        try:
            store.upsert_triage_feedback(
                run_id=run_ids[2], expected_route="staff_action", now_epoch=self.now_epoch - 60
            )
            store.upsert_triage_feedback(
                run_id=run_ids[4], expected_route="tier1_preset", now_epoch=self.now_epoch
            )
        finally:
            store.close()
        out = self.tmp_dir / "feedback.jsonl"
        export_eval_candidates(db_path=db_path, out_path=out, now_epoch=self.now_epoch)
        records = [json.loads(line) for line in out.read_text(encoding="utf-8").splitlines()]
        matching = [rec for rec in records if rec["question"] == "预约"]
        self.assertEqual([rec["suggested_action"] for rec in matching], ["answer"])
        self.assertIn("triage_feedback:staff_action", matching[0]["candidate_reasons"])

    def test_export_csv_format_and_limit(self) -> None:
        db_path = self._create_full_db()
        self._seed_sample_db(db_path)
        out_path = self.tmp_dir / "candidates.CSV"

        summary = export_eval_candidates(
            db_path=db_path,
            out_path=out_path,
            days=7,
            limit=2,
            now_epoch=self.now_epoch,
        )

        self.assertEqual(summary["format"], "csv")
        self.assertEqual(summary["exported_count"], 2)
        self.assertEqual(stat.S_IMODE(out_path.stat().st_mode), 0o600)

        raw = out_path.read_text(encoding="utf-8")
        self.assertFalse(raw.startswith("\ufeff"))
        rows = list(csv.DictReader(io.StringIO(raw)))
        self.assertEqual(len(rows), 2)
        self.assertEqual(tuple(rows[0].keys()), CSV_FIELDNAMES)
        # Most recent two items: preset_draft (now-300), staff_case 2 (now-600)
        self.assertEqual(rows[0]["question"], "校外访客怎么进馆？")
        self.assertEqual(rows[0]["suggested_action"], "answer")
        self.assertEqual(rows[0]["review_status"], "draft")
        self.assertEqual(rows[1]["question"], "我的账户莫名被扣了逾期费")
        self.assertEqual(rows[1]["suggested_action"], "staff")

    def test_small_limit_streams_candidates_without_reading_ignored_history(self) -> None:
        db_path = self._create_full_db()
        self._seed_sample_db(db_path)
        now = self.now_epoch
        with closing(sqlite3.connect(db_path)) as conn, conn:
            conn.execute("UPDATE inbound_events SET ignored_at_epoch = ?, batch_id = 5", (now,))
            conn.execute("UPDATE merge_batches SET merged_text = '　十天前的旧问题 ' WHERE batch_id = 5")
            conn.execute("UPDATE staff_cases SET latest_message = '校外访客怎么进馆?', updated_at_epoch = ? WHERE case_id = 1", (now,))
            conn.execute("UPDATE staff_cases SET updated_at_epoch = ? WHERE case_id = 2", (now - 300,))
            conn.executemany(
                """
                INSERT INTO preset_drafts(source_question, created_at_epoch, created_at_utc,
                                          updated_at_epoch, updated_at_utc)
                VALUES (?, ?, '', ?, '')
                """,
                [("\t十天前的旧问题\n", now, now), ("借书证怎么办", now - 300, now - 300)]
                + [(f"待复核问题 {idx // 2}", now - 400, now - 400) for idx in range(80)],
            )

        statements: list[str] = []
        rows_read = 0
        largest_fetch = 0
        real_connect = sqlite3.connect

        def count_row(cursor: sqlite3.Cursor, values: tuple) -> sqlite3.Row:
            nonlocal rows_read
            rows_read += 1
            return sqlite3.Row(cursor, values)

        class ExportCursor(sqlite3.Cursor):
            def execute(self, sql: str, parameters: tuple = ()) -> sqlite3.Cursor:
                self.is_candidate_query = any(
                    table in sql
                    for table in (
                        "FROM triage_runs AS tr",
                        "FROM triage_feedback AS tf",
                        "FROM staff_cases AS sc",
                        "FROM preset_drafts AS pd",
                    )
                )
                return super().execute(sql, parameters)

            def fetchall(self) -> list:
                nonlocal largest_fetch
                rows = super().fetchall()
                if self.is_candidate_query:
                    largest_fetch = max(largest_fetch, len(rows))
                return rows

            def fetchmany(self, size: int = 1) -> list:
                nonlocal largest_fetch
                if self.is_candidate_query:
                    largest_fetch = max(largest_fetch, size)
                return super().fetchmany(size)

        class ExportConnection(sqlite3.Connection):
            def execute(self, sql: str, parameters: tuple = ()) -> sqlite3.Cursor:
                cursor = self.cursor(factory=ExportCursor)
                cursor.row_factory = count_row
                return cursor.execute(sql, parameters)

        def spy_connect(*args, **kwargs) -> sqlite3.Connection:
            conn = real_connect(*args, **kwargs, factory=ExportConnection)
            conn.set_trace_callback(statements.append)
            return conn

        out_path = self.tmp_dir / "limited.jsonl"
        with mock.patch("support_backend.eval_export.sqlite3.connect", side_effect=spy_connect):
            before_summary = export_eval_candidates(
                db_path=db_path, out_path=out_path, limit=3, now_epoch=now,
            )
        before_output = out_path.read_text(encoding="utf-8")
        before_reads = len(statements), rows_read

        with closing(sqlite3.connect(db_path)) as conn, conn:
            old = now - 10 * 86400
            conn.executemany(
                """
                INSERT INTO merge_batches(batch_id, account_id, reader_id, status,
                    first_received_at_epoch, last_received_at_epoch, quiet_deadline_epoch,
                    max_deadline_epoch, flush_at_epoch, merged_text)
                VALUES (?, 'acct', 'reader', 'flushed', ?, ?, ?, ?, ?, ?)
                """,
                ((idx, old, old, old, old, old, f"无关旧消息 {idx}") for idx in range(100, 164)),
            )
            conn.execute(
                """
                INSERT INTO inbound_events(transport, received_at_epoch, received_at_utc,
                    create_time, account_id, reader_id, msg_type, event, content,
                    filter_category, filter_reason, batch_id, client_ip, wx_headers_json,
                    raw_body, ignored_at_epoch)
                SELECT 'http', first_received_at_epoch, '', '', account_id, reader_id,
                    'text', '', merged_text, 'question', 'text', batch_id, '', '', '', ?
                FROM merge_batches WHERE batch_id >= 100
                """,
                (now,),
            )
            conn.execute(
                """
                INSERT INTO batch_messages(batch_id, event_seq, received_at_epoch, text_content)
                SELECT batch_id, seq, received_at_epoch, content FROM inbound_events WHERE batch_id >= 100
                """,
            )

        statements.clear()
        rows_read = 0
        with mock.patch("support_backend.eval_export.sqlite3.connect", side_effect=spy_connect):
            summary = export_eval_candidates(db_path=db_path, out_path=out_path, limit=3, now_epoch=now)
        output = out_path.read_text(encoding="utf-8")
        self.assertEqual(summary, before_summary)
        self.assertEqual(output, before_output)
        records = [json.loads(line) for line in output.splitlines()]
        self.assertEqual(summary["exported_count"], 3)
        self.assertEqual(summary["deduped_skipped"], 41)
        self.assertEqual(records[0]["question"], "校外访客怎么进馆?")
        self.assertEqual(records[0]["occurrence_count"], 2)
        self.assertEqual(records[0]["sources"], ["preset_drafts", "staff_cases"])
        self.assertEqual({rec["question"] for rec in records[1:]}, {"我的账户莫名被扣了逾期费", "借书证怎么办"})
        self.assertLess(records[1]["candidate_id"], records[2]["candidate_id"])
        with self.subTest("SQL statements do not grow with ignored history"):
            self.assertEqual(len(statements), before_reads[0])
        with self.subTest("unrelated ignored history stays out of Python"):
            self.assertEqual(rows_read, before_reads[1])
        with self.subTest("candidate fetches are bounded by export limit"):
            self.assertEqual(largest_fetch, 3)

if __name__ == "__main__":
    unittest.main()
