"""Unit tests for Step 6 M3 read-only redacted evaluation candidate exporter."""

from __future__ import annotations

from contextlib import closing
import csv
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from support_backend.db import SupportStore
from support_backend.eval_export import (
    CSV_FIELDNAMES,
    export_eval_candidates,
    main as eval_export_main,
    redact_eval_text,
)
from support_backend.schema import SCHEMA_SQL


class RedactEvalTextTests(unittest.TestCase):
    def test_scrubs_all_pii_and_preserves_stu_library_phones(self) -> None:
        raw = (
            "你好，我的学号202310123456，手机号13812345678，邮箱202310123456@stu.edu.cn，"
            "openid是oUpF8uMuAJO_M2pxb1Q9zNjWeS6o，请问打0754-86502958或86502999可以咨询吗？"
        )
        redacted, tags = redact_eval_text(raw)

        self.assertNotIn("202310123456", redacted)
        self.assertNotIn("13812345678", redacted)
        self.assertNotIn("202310123456@stu.edu.cn", redacted)
        self.assertNotIn("oUpF8uMuAJO_M2pxb1Q9zNjWeS6o", redacted)
        self.assertIn("[REDACTED_ID]", redacted)
        self.assertIn("[REDACTED_PHONE]", redacted)
        self.assertIn("[REDACTED_EMAIL]", redacted)
        self.assertIn("[REDACTED_OPENID]", redacted)
        self.assertIn("0754-86502958", redacted)
        self.assertIn("86502999", redacted)
        self.assertEqual(tags, ("email", "long_id", "mobile_phone", "openid"))

    def test_preserves_library_phone_variants_and_short_numbers(self) -> None:
        raw = (
            "桑浦山0754-8650 2958，办公室0754―86502021，咨询台8650-3247，"
            "内线882958，3楼借书7天，2026年规定。"
        )
        redacted, tags = redact_eval_text(raw)
        self.assertEqual(redacted, raw)
        self.assertEqual(tags, ())

    def test_mobile_containing_8650_suffix_still_redacted_as_mobile(self) -> None:
        redacted, tags = redact_eval_text("请联系我13886502958")
        self.assertEqual(redacted, "请联系我[REDACTED_PHONE]")
        self.assertEqual(tags, ("mobile_phone",))

    def test_hyphen_and_space_separated_mobiles_redacted_while_preserving_landlines(self) -> None:
        for sample in (
            "电话138-1234-5678",
            "电话138 1234 5678",
            "电话138-86502958",
            "电话138 8650 2958",
        ):
            with self.subTest(sample=sample):
                redacted, tags = redact_eval_text(sample)
                self.assertEqual(redacted, "电话[REDACTED_PHONE]")
                self.assertEqual(tags, ("mobile_phone",))

        mixed = "我的手机138-86502958，想咨询0754-86502958和8650-3247"
        redacted_mixed, tags_mixed = redact_eval_text(mixed)
        self.assertEqual(
            redacted_mixed,
            "我的手机[REDACTED_PHONE]，想咨询0754-86502958和8650-3247",
        )
        self.assertEqual(tags_mixed, ("mobile_phone",))

        # Non-mobile patterns (mixed separators / room + landline / count + year range) are preserved
        for benign in (
            "房间138 86502958",
            "150 2024-2025学年借阅统计",
        ):
            with self.subTest(benign=benign):
                out_text, out_tags = redact_eval_text(benign)
                self.assertEqual(out_text, benign)
                self.assertEqual(out_tags, ())

    def test_chinese_id_with_trailing_x_and_empty_input(self) -> None:
        redacted, tags = redact_eval_text("身份证44050120000101123X办证")
        self.assertEqual(redacted, "身份证[REDACTED_ID]办证")
        self.assertEqual(tags, ("long_id",))
        self.assertEqual(redact_eval_text(""), ("", ()))


class ExportEvalCandidatesTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        # 2026-11-30T10:00:00+08:00 (2026-11-30T02:00:00Z)
        self.now_epoch = datetime(2026, 11, 30, 2, 0, 0, tzinfo=timezone.utc).timestamp()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _create_full_db(self) -> Path:
        db_path = self.tmp_dir / "support.db"
        store = SupportStore(db_path)
        store.close()
        return db_path

    def _seed_sample_db(self, db_path: Path) -> None:
        conn = sqlite3.connect(db_path)
        now = self.now_epoch
        # 2026-11-29T16:30:00Z -> 2026-11-30 in UTC+8!
        utc8_rollover_epoch = datetime(
            2026, 11, 29, 16, 30, 0, tzinfo=timezone.utc
        ).timestamp()
        old_epoch = now - 10 * 86400  # Outside 7-day window

        with conn:
            # Batch 1: tier2_fallback with PII + library phone
            conn.execute(
                """
                INSERT INTO merge_batches(
                    batch_id, account_id, reader_id, status,
                    first_received_at_epoch, last_received_at_epoch,
                    quiet_deadline_epoch, max_deadline_epoch, flush_at_epoch,
                    message_count, merged_text, flushed_at_epoch, route_stage
                ) VALUES (
                    1, 'gh_secret_acct', 'oReaderSecretOpenID1234567890', 'flushed',
                    ?, ?, ?, ?, ?, 1, ?, ?, 'tier2_fallback'
                )
                """,
                (
                    utc8_rollover_epoch,
                    utc8_rollover_epoch,
                    utc8_rollover_epoch,
                    utc8_rollover_epoch,
                    utc8_rollover_epoch,
                    "静音舱怎么预约？学号202310123456 手机13900139000 邮箱stu@stu.edu.cn openid:oAbCdEfGhIjKlMnOpQrStUvWx 电话0754-86502958",
                    utc8_rollover_epoch,
                ),
            )
            conn.execute(
                """
                INSERT INTO triage_runs(
                    batch_id, account_id, reader_id, stage_path,
                    decision_route, decision_confidence, created_at_epoch, created_at_utc
                ) VALUES (
                    1, 'gh_secret_acct', 'oReaderSecretOpenID1234567890', 'tier2_fallback',
                    'tier2', 0.42, ?, '2026-11-29T16:30:00+00:00'
                )
                """,
                (utc8_rollover_epoch,),
            )

            # Batch 2: clarify candidate
            conn.execute(
                """
                INSERT INTO merge_batches(
                    batch_id, account_id, reader_id, status,
                    first_received_at_epoch, last_received_at_epoch,
                    quiet_deadline_epoch, max_deadline_epoch, flush_at_epoch,
                    message_count, merged_text, flushed_at_epoch, route_stage
                ) VALUES (
                    2, 'gh_secret_acct', 'oReaderTwoSecretOpenID123456', 'flushed',
                    ?, ?, ?, ?, ?, 1, '预约', ?, 'decision_clarify'
                )
                """,
                (now - 3600, now - 3600, now - 3600, now - 3600, now - 3600, now - 3600),
            )
            conn.execute(
                """
                INSERT INTO triage_runs(
                    batch_id, account_id, reader_id, stage_path,
                    decision_route, decision_confidence, created_at_epoch, created_at_utc
                ) VALUES (
                    2, 'gh_secret_acct', 'oReaderTwoSecretOpenID123456', 'decision_clarify',
                    'clarify', 0.88, ?, '2026-11-30T01:00:00+00:00'
                )
                """,
                (now - 3600,),
            )

            # Batch 3: high-confidence tier2_short -> should NOT be exported
            conn.execute(
                """
                INSERT INTO merge_batches(
                    batch_id, account_id, reader_id, status,
                    first_received_at_epoch, last_received_at_epoch,
                    quiet_deadline_epoch, max_deadline_epoch, flush_at_epoch,
                    message_count, merged_text, flushed_at_epoch, route_stage
                ) VALUES (
                    3, 'gh_secret_acct', 'oReaderThreeOpenID1234567890', 'flushed',
                    ?, ?, ?, ?, ?, 1, '开馆时间几点', ?, 'tier2_short'
                )
                """,
                (now - 1800, now - 1800, now - 1800, now - 1800, now - 1800, now - 1800),
            )
            conn.execute(
                """
                INSERT INTO triage_runs(
                    batch_id, account_id, reader_id, stage_path,
                    decision_route, decision_confidence, created_at_epoch, created_at_utc
                ) VALUES (
                    3, 'gh_secret_acct', 'oReaderThreeOpenID1234567890', 'tier2_short',
                    'tier2', 0.92, ?, '2026-11-30T01:30:00+00:00'
                )
                """,
                (now - 1800,),
            )

            # Batch 4: low-confidence tier2_short -> SHOULD be exported as suggested_action='answer'
            conn.execute(
                """
                INSERT INTO merge_batches(
                    batch_id, account_id, reader_id, status,
                    first_received_at_epoch, last_received_at_epoch,
                    quiet_deadline_epoch, max_deadline_epoch, flush_at_epoch,
                    message_count, merged_text, flushed_at_epoch, route_stage
                ) VALUES (
                    4, 'gh_secret_acct', 'oReaderFourOpenID12345678901', 'flushed',
                    ?, ?, ?, ?, ?, 1, '寒假借书怎么算逾期？', ?, 'tier2_short'
                )
                """,
                (now - 1200, now - 1200, now - 1200, now - 1200, now - 1200, now - 1200),
            )
            conn.execute(
                """
                INSERT INTO triage_runs(
                    batch_id, account_id, reader_id, stage_path,
                    decision_route, decision_confidence, created_at_epoch, created_at_utc
                ) VALUES (
                    4, 'gh_secret_acct', 'oReaderFourOpenID12345678901', 'tier2_short',
                    'tier2', 0.61, ?, '2026-11-30T01:40:00+00:00'
                )
                """,
                (now - 1200,),
            )

            # Batch 5: old triage_run outside window -> should NOT be exported
            conn.execute(
                """
                INSERT INTO merge_batches(
                    batch_id, account_id, reader_id, status,
                    first_received_at_epoch, last_received_at_epoch,
                    quiet_deadline_epoch, max_deadline_epoch, flush_at_epoch,
                    message_count, merged_text, flushed_at_epoch, route_stage
                ) VALUES (
                    5, 'gh_secret_acct', 'oReaderOldOpenID123456789012', 'flushed',
                    ?, ?, ?, ?, ?, 1, '十天前的旧问题', ?, 'tier2_fallback'
                )
                """,
                (old_epoch, old_epoch, old_epoch, old_epoch, old_epoch, old_epoch),
            )
            conn.execute(
                """
                INSERT INTO triage_runs(
                    batch_id, account_id, reader_id, stage_path,
                    decision_route, decision_confidence, created_at_epoch, created_at_utc
                ) VALUES (
                    5, 'gh_secret_acct', 'oReaderOldOpenID123456789012', 'tier2_fallback',
                    'tier2', 0.30, ?, '2026-11-20T02:00:00+00:00'
                )
                """,
                (old_epoch,),
            )

            # Staff case 1: duplicates Batch 1 after redaction (different student ID & phone -> same scrubbed text!)
            conn.execute(
                """
                INSERT INTO staff_cases(
                    account_id, reader_id, case_kind, status,
                    summary, latest_message,
                    created_at_epoch, created_at_utc, updated_at_epoch, updated_at_utc
                ) VALUES (
                    'gh_secret_acct', 'oReaderSecretOpenID1234567890', 'staff_todo', 'open',
                    '静音舱怎么预约？',
                    '静音舱怎么预约？学号202499887766 手机13811112222 邮箱other@stu.edu.cn openid:oZyXwVuTsRqPoNmLkJiHgFeDc 电话0754-86502958',
                    ?, '2026-11-30T00:00:00+00:00', ?, '2026-11-30T00:00:00+00:00'
                )
                """,
                (now - 7200, now - 7200),
            )

            # Staff case 2: created earlier, updated within window, empty latest_message -> falls back to summary
            conn.execute(
                """
                INSERT INTO staff_cases(
                    account_id, reader_id, case_kind, status,
                    summary, latest_message,
                    created_at_epoch, created_at_utc, updated_at_epoch, updated_at_utc
                ) VALUES (
                    'gh_secret_acct', 'oReaderFiveOpenID12345678901', 'staff_todo', 'replied',
                    '我的账户莫名被扣了逾期费', '',
                    ?, '2026-11-20T02:00:00+00:00', ?, '2026-11-30T01:50:00+00:00'
                )
                """,
                (old_epoch, now - 600),
            )

            # Inbound event with sensitive msg_id and client_ip (must never appear in output)
            conn.execute(
                """
                INSERT INTO inbound_events(
                    dedup_key, transport, received_at_epoch, received_at_utc, create_time,
                    account_id, reader_id, msg_type, event, msg_id, content,
                    filter_category, filter_reason, client_ip, wx_headers_json, raw_body
                ) VALUES (
                    'msg:gh_secret_acct:9988776655443322', 'http', ?, '2026-11-30T01:00:00+00:00', '1796000400',
                    'gh_secret_acct', 'oReaderSecretOpenID1234567890', 'text', '', '9988776655443322', '预约',
                    'question', 'text', '10.20.30.40', '{}', '<xml/>'
                )
                """,
                (now - 3600,),
            )

            # Preset draft within window
            conn.execute(
                """
                INSERT INTO preset_drafts(
                    source_question, staff_reply, status,
                    created_at_epoch, created_at_utc, updated_at_epoch, updated_at_utc
                ) VALUES (
                    '校外访客怎么进馆？', '持身份证预约登记', 'draft',
                    ?, '2026-11-30T01:55:00+00:00', ?, '2026-11-30T01:55:00+00:00'
                )
                """,
                (now - 300, now - 300),
            )
        conn.close()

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

    def test_export_uses_one_snapshot_across_sources(self) -> None:
        db_path = self._create_full_db()
        self._seed_sample_db(db_path)
        out_path = self.tmp_dir / "snapshot.jsonl"
        now = self.now_epoch
        before_summary = export_eval_candidates(db_path=db_path, out_path=out_path, now_epoch=now)
        before_output = out_path.read_text(encoding="utf-8")
        changed = False
        real_connect = sqlite3.connect

        class SnapshotConnection(sqlite3.Connection):
            def execute(self, sql: str, parameters: tuple = ()) -> sqlite3.Cursor:
                nonlocal changed
                cursor = super().execute(sql, parameters)
                if self.in_transaction and cursor.description and not changed:
                    with writer:
                        writer.execute("UPDATE merge_batches SET merged_text = '新问题' WHERE batch_id = 4")
                        writer.execute("UPDATE staff_cases SET status = 'ignored' WHERE case_id = 2")
                    changed = True
                return cursor

        with closing(real_connect(db_path)) as writer:
            writer.execute("PRAGMA journal_mode = WAL")
            with mock.patch(
                "support_backend.eval_export.sqlite3.connect",
                side_effect=lambda *args, **kwargs: real_connect(*args, **kwargs, factory=SnapshotConnection),
            ):
                summary = export_eval_candidates(db_path=db_path, out_path=out_path, now_epoch=now)
        self.assertEqual(summary, before_summary)
        self.assertEqual(out_path.read_text(encoding="utf-8"), before_output)

        after_summary = export_eval_candidates(db_path=db_path, out_path=out_path, now_epoch=now)
        after_output = out_path.read_text(encoding="utf-8")
        self.assertIn("新问题", after_output)
        self.assertNotIn("我的账户莫名被扣了逾期费", after_output)
        self.assertEqual(after_summary["exported_count"], before_summary["exported_count"] - 1)

    def test_read_only_uri_enforcement_and_file_not_found(self) -> None:
        missing_db = self.tmp_dir / "does-not-exist.db"
        with self.assertRaises(FileNotFoundError):
            export_eval_candidates(
                db_path=missing_db,
                out_path=self.tmp_dir / "out.jsonl",
                now_epoch=self.now_epoch,
            )

        db_path = self._create_full_db()
        self._seed_sample_db(db_path)
        # Switch DB to rollback journal & make file read-only (0444) to prove zero writes
        conn = sqlite3.connect(db_path)
        conn.execute("PRAGMA journal_mode=DELETE;")
        conn.close()
        for suffix in ("-wal", "-shm"):
            Path(f"{db_path}{suffix}").unlink(missing_ok=True)
        os.chmod(db_path, 0o444)
        before_bytes = db_path.read_bytes()

        observed_calls: list[tuple[tuple[object, ...], dict[str, object]]] = []
        real_connect = sqlite3.connect

        def spy_connect(*args: object, **kwargs: object) -> sqlite3.Connection:
            observed_calls.append((args, kwargs))
            return real_connect(*args, **kwargs)  # type: ignore[arg-type]

        try:
            with mock.patch("support_backend.eval_export.sqlite3.connect", side_effect=spy_connect):
                summary = export_eval_candidates(
                    db_path=db_path,
                    out_path=self.tmp_dir / "ro-out.jsonl",
                    now_epoch=self.now_epoch,
                )
        finally:
            os.chmod(db_path, 0o600)

        self.assertEqual(summary["exported_count"], 5)
        self.assertEqual(len(observed_calls), 1)
        call_args, call_kwargs = observed_calls[0]
        self.assertEqual(call_args[0], f"{db_path.resolve().as_uri()}?mode=ro")
        self.assertTrue(call_kwargs.get("uri"))
        self.assertEqual(db_path.read_bytes(), before_bytes)
        self.assertFalse(Path(f"{db_path}-wal").exists())

    def test_export_rejects_overwriting_source_database(self) -> None:
        db_path = self._create_full_db()
        original = db_path.read_bytes()
        with self.assertRaisesRegex(ValueError, "output path must differ"):
            export_eval_candidates(db_path=db_path, out_path=db_path, now_epoch=self.now_epoch)
        self.assertEqual(db_path.read_bytes(), original)

    def test_missing_table_resilience(self) -> None:
        # Case 1: legacy DB without preset_drafts table
        legacy_db = self.tmp_dir / "legacy.db"
        conn = sqlite3.connect(legacy_db)
        conn.executescript(SCHEMA_SQL)
        conn.execute("DROP TABLE preset_drafts;")
        conn.execute(
            """
            INSERT INTO staff_cases(
                account_id, reader_id, case_kind, status,
                summary, latest_message,
                created_at_epoch, created_at_utc, updated_at_epoch, updated_at_utc
            ) VALUES (
                'acct', 'oLegacyReaderOpenID1234567890', 'staff_todo', 'open',
                '研讨室怎么预约', '研讨室怎么预约',
                ?, '2026-11-30T01:00:00+00:00', ?, '2026-11-30T01:00:00+00:00'
            )
            """,
            (self.now_epoch - 600, self.now_epoch - 600),
        )
        conn.commit()
        conn.close()

        out_legacy = self.tmp_dir / "legacy.jsonl"
        summary = export_eval_candidates(
            db_path=legacy_db,
            out_path=out_legacy,
            now_epoch=self.now_epoch,
        )
        self.assertEqual(summary["exported_count"], 1)
        self.assertEqual(summary["source_breakdown"]["preset_drafts"], 0)
        self.assertEqual(summary["source_breakdown"]["staff_cases"], 1)

        # Case 2: completely empty SQLite database (no tables at all)
        empty_db = self.tmp_dir / "empty.db"
        sqlite3.connect(empty_db).close()
        out_empty_csv = self.tmp_dir / "empty.csv"
        empty_summary = export_eval_candidates(
            db_path=empty_db,
            out_path=out_empty_csv,
            now_epoch=self.now_epoch,
        )
        self.assertEqual(empty_summary["exported_count"], 0)
        self.assertEqual(empty_summary["format"], "csv")
        self.assertEqual(stat.S_IMODE(out_empty_csv.stat().st_mode), 0o600)
        self.assertEqual(
            out_empty_csv.read_text(encoding="utf-8").strip(),
            ",".join(CSV_FIELDNAMES),
        )

    def test_validation_errors_and_cli_smoke(self) -> None:
        db_path = self._create_full_db()
        with self.assertRaises(ValueError):
            export_eval_candidates(db_path=db_path, out_path=self.tmp_dir / "a.jsonl", days=0)
        with self.assertRaises(ValueError):
            export_eval_candidates(db_path=db_path, out_path=self.tmp_dir / "a.jsonl", limit=0)

        out_cli = self.tmp_dir / "cli.jsonl"
        buf = io.StringIO()
        with mock.patch("sys.stdout", buf):
            rc = eval_export_main(["--db", str(db_path), "--out", str(out_cli), "--days", "7"])
        self.assertEqual(rc, 0)
        parsed = json.loads(buf.getvalue())
        self.assertEqual(parsed["exported_count"], 0)
        self.assertEqual(stat.S_IMODE(out_cli.stat().st_mode), 0o600)

    def test_invalid_cli_leaves_output_unchanged(self) -> None:
        db_path = self._create_full_db()
        missing_db = self.tmp_dir / "missing.db"
        existing_out = self.tmp_dir / "existing.jsonl"
        missing_out = self.tmp_dir / "missing.jsonl"
        original = b'{"question":"keep this"}\n'
        existing_out.write_bytes(original)

        for entry in (("support_backend", "export-eval-candidates"), ("support_backend.eval_export",)):
            for db, options, diagnostic in (
                (db_path, ("--days", "0"), "days must be positive"),
                (db_path, ("--limit", "0"), "limit must be positive"),
                (missing_db, (), f"SQLite database not found: {missing_db}"),
            ):
                for out in (existing_out, missing_out):
                    with self.subTest(entry=entry, db=db, options=options, out=out):
                        result = subprocess.run(
                            [sys.executable, "-B", "-m", *entry, "--db", str(db), "--out", str(out), *options],
                            cwd=Path(__file__).resolve().parents[1],
                            capture_output=True,
                            text=True,
                            timeout=5,
                        )
                        self.assertEqual(existing_out.read_bytes(), original)
                        self.assertFalse(missing_out.exists())
                        self.assertEqual(result.returncode, 2, result.stderr)
                        self.assertIn(f"error: {diagnostic}", result.stderr)
                        self.assertNotIn("Traceback", result.stderr)
                        self.assertEqual(result.stdout, "")

    def test_min_confidence_range_validation(self) -> None:
        db_path = self._create_full_db()
        self._seed_sample_db(db_path)

        for threshold in (-0.01, 1.01, float("nan"), float("-inf"), float("inf")):
            with self.subTest(threshold=threshold), self.assertRaisesRegex(
                ValueError, "between 0 and 1"
            ):
                export_eval_candidates(
                    db_path=db_path,
                    out_path=self.tmp_dir / "invalid-threshold.jsonl",
                    min_confidence_threshold=threshold,
                    now_epoch=self.now_epoch,
                )

        exported_questions: dict[float, set[str]] = {}
        for threshold in (0.0, 1.0):
            out_path = self.tmp_dir / f"threshold-{threshold}.jsonl"
            export_eval_candidates(
                db_path=db_path,
                out_path=out_path,
                min_confidence_threshold=threshold,
                now_epoch=self.now_epoch,
            )
            exported_questions[threshold] = {
                json.loads(line)["question"]
                for line in out_path.read_text(encoding="utf-8").splitlines()
            }

        self.assertNotIn("开馆时间几点", exported_questions[0.0])
        self.assertIn("开馆时间几点", exported_questions[1.0])

    def test_all_six_candidate_stage_paths_and_suggested_actions(self) -> None:
        db_path = self._create_full_db()
        conn = sqlite3.connect(db_path)
        stage_cases = [
            ("tier2_fallback", "静音舱能预约吗", "abstain"),
            ("clarify_limit_fallback", "就是那个系统进不去", "staff"),
            ("tier2_error_fallback", "打印费怎么退", "staff"),
            ("decision_clarify", "读者证", "clarify"),
            ("tier2_clarify", "账号问题", "clarify"),
            ("reopened_closed_case_followup", "之前问的门禁还是刷不开", "staff"),
        ]
        with conn:
            for idx, (stage_path, text, _expected) in enumerate(stage_cases, start=1):
                ts = self.now_epoch - idx * 60
                conn.execute(
                    """
                    INSERT INTO merge_batches(
                        batch_id, account_id, reader_id, status,
                        first_received_at_epoch, last_received_at_epoch,
                        quiet_deadline_epoch, max_deadline_epoch, flush_at_epoch,
                        message_count, merged_text, flushed_at_epoch, route_stage
                    ) VALUES (?, 'acct', ?, 'flushed', ?, ?, ?, ?, ?, 1, ?, ?, ?)
                    """,
                    (idx, f"oUser{idx:024d}", ts, ts, ts, ts, ts, text, ts, stage_path),
                )
                conn.execute(
                    """
                    INSERT INTO triage_runs(
                        batch_id, account_id, reader_id, stage_path,
                        decision_route, decision_confidence, created_at_epoch, created_at_utc
                    ) VALUES (?, 'acct', ?, ?, 'tier2', 0.90, ?, '2026-11-30T01:00:00+00:00')
                    """,
                    (idx, f"oUser{idx:024d}", stage_path, ts),
                )
        conn.close()

        out_path = self.tmp_dir / "stages.jsonl"
        summary = export_eval_candidates(
            db_path=db_path,
            out_path=out_path,
            now_epoch=self.now_epoch,
        )
        self.assertEqual(summary["exported_count"], len(stage_cases))
        records = [json.loads(line) for line in out_path.read_text(encoding="utf-8").splitlines()]
        by_q = {r["question"]: r for r in records}
        for stage_path, text, expected_action in stage_cases:
            self.assertIn(text, by_q)
            self.assertEqual(by_q[text]["suggested_action"], expected_action)
            self.assertIn(stage_path, by_q[text]["candidate_reasons"])
            self.assertEqual(by_q[text]["review_status"], "draft")

    def test_csv_formula_injection_sanitized_and_special_db_path_uri(self) -> None:
        # DB filename containing '#' and spaces requires .as_uri() encoding
        db_path = self.tmp_dir / "prod #1 support.db"
        store = SupportStore(db_path)
        try:
            for idx, payload in enumerate(
                (
                    "=CMD|' /C calc'!A0",
                    "+SUM(1,2)",
                    "-2+3",
                    "@SUM(A1:A2)",
                    "  =HYPERLINK(\"https://evil.example\")",
                    "\n=CMD()",
                    " \r\n+SUM(9,9)",
                ),
                start=1,
            ):
                store.create_staff_case(
                    account_id="acct",
                    reader_id=f"oReaderFormula{idx:012d}",
                    summary=payload,
                    latest_message=payload,
                )
        finally:
            store.close()

        out_csv = self.tmp_dir / "formula.csv"
        summary = export_eval_candidates(
            db_path=db_path,
            out_path=out_csv,
            days=7,
            limit=20,
        )
        self.assertEqual(summary["exported_count"], 7)
        rows = list(csv.DictReader(io.StringIO(out_csv.read_text(encoding="utf-8"))))
        self.assertEqual(len(rows), 7)
        for row in rows:
            self.assertTrue(
                row["question"].startswith("'"),
                msg=f"formula cell was not neutralized: {row['question']!r}",
            )


if __name__ == "__main__":
    unittest.main()
