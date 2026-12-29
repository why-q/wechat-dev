from __future__ import annotations

import stat
import tempfile
import unittest
from pathlib import Path
from support_backend import SupportStore, classify_message

if __package__:
    from tests._support_backend_fixtures import (
        FakeClock,
    )
else:
    from _support_backend_fixtures import (
        FakeClock,
    )

class SupportStoreAndMergeTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "state" / "support.db"
        self.clock = FakeClock()
        self.store = SupportStore(
            self.db_path,
            quiet_seconds=3.0,
            max_wait_seconds=10.0,
            merge_enabled=True,
            clock=self.clock,
        )

    def tearDown(self):
        self.store.close()
        self.tmpdir.cleanup()

    def _msg(self, msg_id: str | None, content: str, *, msg_type: str = "text", event: str = "", reader: str = "o_reader_1", account: str = "gh_lib"):
        payload = {
            "transport": "cloud",
            "msg_type": msg_type,
            "event": event,
            "msg_id": msg_id,
            "from_user": reader,
            "to_user": account,
            "content": content,
            "create_time": str(int(self.clock.now)),
        }
        decision = classify_message(msg_type=msg_type, content=content, event=event)
        return payload, self.store.ingest_event(payload, decision, client_ip="127.0.0.1")

    def test_wal_commits_are_synchronous_for_acknowledged_callbacks(self):
        self.assertEqual(self.store._conn.execute("PRAGMA journal_mode").fetchone()[0], "wal")
        self.assertEqual(self.store._conn.execute("PRAGMA synchronous").fetchone()[0], 2)

    def test_restrictive_permissions_and_account_scoped_dedup(self):
        self.assertEqual(stat.S_IMODE(self.db_path.parent.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(self.db_path.stat().st_mode), 0o600)

        _, first = self._msg("m-1", "续借怎么操作", account="gh_a")
        self.clock.advance(2.0)
        _, dup = self._msg("m-1", "续借怎么操作", account="gh_a")
        _, other_acc = self._msg("m-1", "续借怎么操作", account="gh_b")

        self.assertFalse(first.duplicate)
        self.assertTrue(dup.duplicate)
        self.assertEqual(dup.seq, first.seq)
        # Duplicate retry must NOT reset the 3s quiet timer.
        self.assertEqual(dup.batch.quiet_deadline_epoch, first.batch.quiet_deadline_epoch)
        self.assertFalse(other_acc.duplicate)
        self.assertNotEqual(other_acc.batch.batch_id, first.batch.batch_id)

    def test_book_question_and_continuous_burst(self):
        self.store.close()
        self.store = SupportStore(self.db_path, clock=self.clock)
        start = self.clock.now
        self._msg("book", "《继述堂祖谱》")
        self.clock.advance(4.72)
        self._msg("ask", "请问有没有这一本书？")
        self.clock.advance(4.99)
        self.assertEqual(self.store.flush_due_batches(), [])
        self.clock.now = start + 9.72
        outcome, = self.store.flush_due_batches()
        self.assertEqual(outcome.batch.merged_text, "《继述堂祖谱》\n请问有没有这一本书？")

        start = self.clock.now
        for i in range(4):
            self.clock.now = start + 4 * i
            self._msg(f"part{i}", f"第{i}册")
        self.clock.now = start + 14.99
        self.assertEqual(self.store.flush_due_batches(), [])
        self.clock.now = start + 15
        outcome, = self.store.flush_due_batches()
        self.assertEqual(outcome.batch.merged_text, "第0册\n第1册\n第2册\n第3册")

    def test_quiet_3s_reset_and_10s_hard_cap(self):
        t0 = self.clock.now
        _, r1 = self._msg("q1", "你好，我借的书快到期了")
        self.assertEqual(r1.batch.flush_at_epoch, t0 + 3.0)

        # Arrival at +2s extends flush_at to +5s.
        self.clock.advance(2.0)
        _, r2 = self._msg("q2", "但是在微信里点续借")
        self.assertEqual(r2.batch.batch_id, r1.batch.batch_id)
        self.assertEqual(r2.batch.message_count, 2)
        self.assertEqual(r2.batch.flush_at_epoch, t0 + 5.0)

        # Unrelated VIEW event and greeting noise do NOT enter batch or push deadline.
        self.clock.advance(0.5)
        self._msg(None, "", msg_type="event", event="VIEW")
        self._msg("inv1", "你好")
        batch_still = self.store.get_batch(r1.batch.batch_id)
        self.assertEqual(batch_still.message_count, 2)
        self.assertEqual(batch_still.flush_at_epoch, t0 + 5.0)

        # Burst at +4.5s -> +7.5s, then +7.0s -> +10.0s, then +8.5s -> still capped at t0 + 10.0s!
        self.clock.advance(2.0)  # +4.5s
        self._msg("q3", "提示不能续借")
        self.clock.advance(2.5)  # +7.0s
        self._msg("q4", "请问是不是有人预约了")
        self.clock.advance(1.5)  # +8.5s
        _, r5 = self._msg("q5", "书名是深度学习")
        self.assertEqual(r5.batch.quiet_deadline_epoch, t0 + 11.5)
        self.assertEqual(r5.batch.max_deadline_epoch, t0 + 10.0)
        self.assertEqual(r5.batch.flush_at_epoch, t0 + 10.0)

        # Before t0 + 10.0s, nothing flushes.
        self.clock.advance(1.4)  # +9.9s
        self.assertEqual(self.store.flush_due_batches(), [])

        # At t0 + 10.0s, batch flushes all 5 in exact receipt order.
        self.clock.advance(0.1)  # +10.0s
        outcomes = self.store.flush_due_batches()
        self.assertEqual(len(outcomes), 1)
        self.assertEqual(
            outcomes[0].batch.merged_text,
            "你好，我借的书快到期了\n但是在微信里点续借\n提示不能续借\n请问是不是有人预约了\n书名是深度学习",
        )
        self.assertEqual(outcomes[0].route_stage, "ready_for_triage")

    def test_overdue_open_batch_auto_flushes_before_accepting_new_question(self):
        _, r1 = self._msg("a1", "第一批消息")
        self.clock.advance(3.5)
        _, r2 = self._msg("a2", "第二批消息")
        self.assertEqual(len(r2.pre_flushed), 1)
        self.assertEqual(r2.pre_flushed[0].batch.batch_id, r1.batch.batch_id)
        self.assertEqual(r2.pre_flushed[0].batch.merged_text, "第一批消息")
        self.assertNotEqual(r2.batch.batch_id, r1.batch.batch_id)
        self.assertEqual(r2.batch.message_count, 1)

    def test_same_unresolved_staff_case_appends_until_closed(self):
        case = self.store.create_staff_case(
            account_id="gh_lib",
            reader_id="o_reader_1",
            summary="读者储物柜人脸识别无法打开",
            latest_message="储物柜扫不了我的人脸",
        )
        # Follow-up appends to unresolved case.
        _, f1 = self._msg("s1", "试过了还是扫不了人脸")
        self.clock.advance(3.0)
        out1 = self.store.flush_due_batches()
        self.assertEqual(len(out1), 1)
        self.assertEqual(out1[0].route_stage, "staff_case_appended")
        self.assertEqual(out1[0].staff_case_id, case.case_id)

        cases = self.store.list_staff_cases(status="open")
        self.assertEqual(cases[0]["latest_message"], "试过了还是扫不了人脸")
        self.assertEqual(len(cases[0]["messages"]), 2)

        # Clearly distinct new topic still routes normally.
        _, f2 = self._msg("s2", "请问图书馆几点关门？")
        self.clock.advance(3.0)
        out2 = self.store.flush_due_batches()
        self.assertEqual(out2[0].route_stage, "ready_for_triage")
        self.assertIsNone(out2[0].staff_case_id)

        # Closing the staff case allows subsequent questions to take normal flow.
        closed = self.store.close_staff_case(case.case_id, resolution_note="已在后台联系馆员人工开柜")
        self.assertEqual(closed.status, "closed")
        _, f3 = self._msg("s3", "试过了还是不行")
        self.clock.advance(3.0)
        out3 = self.store.flush_due_batches()
        self.assertEqual(out3[0].route_stage, "ready_for_triage")

if __name__ == "__main__":
    unittest.main()
