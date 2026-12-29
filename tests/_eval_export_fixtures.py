from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import sqlite3
import tempfile
import unittest
from support_backend.db import SupportStore

class _ExportEvalCandidatesTestsSupport(unittest.TestCase):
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
