import sqlite3
import tempfile
import unittest
from pathlib import Path

from support_backend.db import IgnoreConfirmationRequired, StaleIgnoreConfirmation, SupportStore
from support_backend.filters import FilterDecision, classify_message


class InboxGroupActionTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.now = 1_800_000_000.0

    def _store(self, name="support", **kwargs):
        store = SupportStore(self.root / f"{name}.sqlite", clock=lambda: self.now, **kwargs)
        self.addCleanup(store.close)
        return store

    def _message(self, store, msg_id, content, *, account="library", reader="reader"):
        return store.ingest_event({
            "to_user": account, "from_user": reader, "msg_type": "text",
            "msg_id": msg_id, "content": content,
        }, FilterDecision(category="question", reason="question", normalized_text=content))

    def _batch(self, store):
        first = self._message(store, "first", "请问阅览室在哪一层？")
        last = self._message(store, "last", "还有周末开放时间。")
        self.assertEqual(first.batch.batch_id, last.batch.batch_id)
        return first, last

    def _events(self, store):
        return [tuple(row) for row in store._conn.execute(
            "SELECT seq, batch_id, ignored_at_epoch, ignored_by, feedback_id FROM inbound_events ORDER BY seq"
        )]

    def _batch_links(self, store, batch_id):
        return tuple(row[0] for row in store._conn.execute(
            "SELECT event_seq FROM batch_messages WHERE batch_id = ? ORDER BY event_seq", (batch_id,)
        ))

    def test_ignore_restore_preserve_members_and_stop_unfinished_batch(self):
        for merge_enabled in (True, False):
            with self.subTest(merge_enabled=merge_enabled):
                store = self._store(str(merge_enabled), merge_enabled=merge_enabled)
                first, last = self._batch(store)
                seqs = (first.seq, last.seq)
                original = last.batch
                ignored = store.ignore_inbox_event(last.seq, batch_seqs=seqs, ignored_by="alice")
                self.assertFalse(ignored["already_ignored"])
                self.assertEqual(self._events(store), [
                    (seq, original.batch_id, self.now, "alice", None) for seq in seqs
                ])
                self.assertEqual(self._batch_links(store, original.batch_id), seqs)
                closed = store.get_batch(original.batch_id)
                self.assertEqual((closed.status, closed.route_stage, closed.generation, closed.message_count),
                                 ("flushed", "ignored_only", original.generation + 1, 2))
                self.assertTrue(store.ignore_inbox_event(last.seq, batch_seqs=seqs)["already_ignored"])
                restored = store.restore_ignored_inbox_event(last.seq, batch_seqs=seqs)
                self.assertTrue(restored["was_ignored"])
                self.assertEqual(self._events(store), [
                    (seq, original.batch_id, None, "", None) for seq in seqs
                ])
                self.assertEqual(self._batch_links(store, original.batch_id), seqs)
                self.assertEqual(store.get_batch(original.batch_id), closed)
                self.assertIsNone(store.prepare_immediate_generation(original.batch_id, original.generation))
                self.now += 20
                self.assertEqual(store.flush_due_batches(), [])
                self.assertEqual(store.recover_uncommitted_flushed_batches(), [])

    def test_restore_does_not_revive_pending_automatic_reply(self):
        store = self._store(merge_enabled=True)
        first, last = self._batch(store)
        seqs = (first.seq, last.seq)
        batch = store.flush_batch(last.batch.batch_id).batch
        run_id = store.record_triage_run(
            batch_id=batch.batch_id, account_id=batch.account_id, reader_id=batch.reader_id,
            generation=batch.generation, clarified_already=False, stage_path="tier1_preset",
            reply_preview="旧答案", outbound=("preset_exact", batch.batch_id, last.seq),
        )
        self.assertIsNotNone(store.ignore_inbox_event(last.seq, batch_seqs=seqs))
        self.assertIsNotNone(store.restore_ignored_inbox_event(last.seq, batch_seqs=seqs))
        self.assertEqual(store.claim_triage_reply(run_id, store.maintenance_epoch, recovering=False, shadow=False), 0)
        self.assertEqual([reply["status"] for reply in store.list_outbound_replies()], ["cancelled"])
        self.assertEqual(self._batch_links(store, batch.batch_id), seqs)

    def test_stale_invalid_or_foreign_members_fail_without_mutation(self):
        store = self._store(merge_enabled=True)
        first, second = self._batch(store)
        last = self._message(store, "third", "可以提供地图吗？")
        foreign = self._message(store, "foreign", "非同账号消息", account="other")
        seqs = (first.seq, second.seq, last.seq)
        before = self._events(store)
        batch = store.get_batch(last.batch.batch_id)
        invalid_groups = [
            (second.seq, seqs[:2]), (last.seq, (first.seq, last.seq)),
            (last.seq, (second.seq, first.seq, last.seq)), (second.seq, seqs),
            (last.seq, (first.seq, first.seq, second.seq, last.seq)),
            (foreign.seq, (*seqs, foreign.seq)), (last.seq, ()),
        ]
        for anchor, submitted in invalid_groups:
            with self.subTest(anchor=anchor, submitted=submitted):
                self.assertIsNone(store.ignore_inbox_event(anchor, batch_seqs=submitted))
                self.assertIsNone(store.restore_ignored_inbox_event(anchor, batch_seqs=submitted))
                self.assertIsNone(store.convert_inbound_event_to_feedback(anchor, batch_seqs=submitted, receipt_text="谢谢"))
        self.assertEqual(self._events(store), before)
        self.assertEqual(store.get_batch(batch.batch_id), batch)
        self.assertEqual(store.list_feedbacks(), [])
        self.assertEqual(store.list_outbound_replies(), [])
        self.assertIsNotNone(store.ignore_inbox_event(last.seq, batch_seqs=seqs))
        ignored = self._events(store)
        self.assertIsNone(store.restore_ignored_inbox_event(last.seq, batch_seqs=(first.seq, last.seq)))
        self.assertEqual(self._events(store), ignored)

    def test_foreign_batch_links_fail_closed_even_with_exact_submitted_owner(self):
        for table in ("inbound_events", "batch_messages"):
            with self.subTest(table=table):
                store = self._store(table, merge_enabled=True)
                first, last = self._batch(store)
                foreign = self._message(store, "foreign", "其他读者消息", reader="other")
                seqs = (first.seq, last.seq)
                column = "seq" if table == "inbound_events" else "event_seq"
                with store._conn:
                    store._conn.execute(f"UPDATE {table} SET batch_id = ? WHERE {column} = ?",
                                        (last.batch.batch_id, foreign.seq))
                before = self._events(store)
                self.assertIsNone(store.ignore_inbox_event(last.seq, batch_seqs=seqs))
                self.assertIsNone(store.restore_ignored_inbox_event(last.seq, batch_seqs=seqs))
                self.assertIsNone(store.convert_inbound_event_to_feedback(last.seq, batch_seqs=seqs))
                self.assertEqual(self._events(store), before)
                self.assertEqual(store.list_feedbacks(), [])

    def test_expired_member_invalidates_stale_scope(self):
        store = self._store(merge_enabled=True)
        first, second = self._batch(store)
        last = self._message(store, "third", "还需要借阅规则。")
        seqs = (first.seq, second.seq, last.seq)
        with store._conn:
            store._conn.execute("UPDATE inbound_events SET expires_at_epoch = ? WHERE seq = ?", (self.now, first.seq))
        before = self._events(store)
        self.assertIsNone(store.ignore_inbox_event(last.seq, batch_seqs=seqs))
        self.assertIsNone(store.convert_inbound_event_to_feedback(last.seq, batch_seqs=seqs))
        self.assertEqual(self._events(store), before)
        self.assertIsNotNone(store.ignore_inbox_event(last.seq, batch_seqs=seqs[1:]))
        self.assertEqual([row[2] for row in self._events(store)], [None, self.now, self.now])

    def test_older_emergency_member_requires_confirmation_and_department_access(self):
        store = self._store(merge_enabled=True)
        first, last = self._batch(store)
        seqs = (first.seq, last.seq)
        case = store.create_staff_case(
            account_id="library", reader_id="reader", summary="需要帮助", case_kind="emergency",
            source_event_seq=first.seq,
        )
        store.transfer_staff_case(case.case_id, expected_department="circulation",
                                  target_department="technology", actor="alice")
        version = next(row["ignore_version"] for row in store.list_librarian_inbox() if row["ignore_version"])
        before = self._events(store)
        self.assertIsNone(store.ignore_inbox_event(last.seq, batch_seqs=seqs,
                                                   expected_department="circulation", ignore_version=version))
        with self.assertRaises(IgnoreConfirmationRequired):
            store.ignore_inbox_event(last.seq, batch_seqs=seqs)
        self.assertIsNone(store.convert_inbound_event_to_feedback(last.seq, batch_seqs=seqs, receipt_text="谢谢"))
        self.assertEqual(self._events(store), before)
        result = store.ignore_inbox_event(last.seq, batch_seqs=seqs, ignore_version=version)
        self.assertEqual(result["ignored_case_id"], case.case_id)
        self.assertEqual(store.get_staff_case_target(case.case_id)["status"], "ignored")
        with self.assertRaises(StaleIgnoreConfirmation):
            store.restore_ignored_inbox_event(last.seq, batch_seqs=seqs, ignore_version=version)
        fresh_version = next(row["ignore_version"] for row in store.list_librarian_inbox() if row["ignore_version"])
        result = store.restore_ignored_inbox_event(last.seq, batch_seqs=seqs, ignore_version=fresh_version)
        self.assertEqual(result["restored_case_id"], case.case_id)
        self.assertEqual(store.get_staff_case_target(case.case_id)["status"], "open")
        self.assertTrue(all(row[2] is None for row in self._events(store)))

    def test_conflicting_case_links_reject_group_ignore_even_if_one_case_is_closed(self):
        store = self._store(merge_enabled=True)
        first, last = self._batch(store)
        open_case = store.create_staff_case(account_id="library", reader_id="reader", summary="一",
                                            source_event_seq=first.seq)
        closed_case = store.create_staff_case(account_id="library", reader_id="reader", summary="二",
                                              source_event_seq=last.seq)
        store.close_staff_case(closed_case.case_id)
        before = self._events(store)
        self.assertIsNone(store.ignore_inbox_event(last.seq, batch_seqs=(first.seq, last.seq)))
        self.assertEqual(store.get_staff_case_target(open_case.case_id)["status"], "open")
        self.assertEqual(store.get_staff_case_target(closed_case.case_id)["status"], "closed")
        self.assertEqual(self._events(store), before)

    def test_case_update_failure_rolls_back_group_ignore_and_restore(self):
        for restore in (False, True):
            with self.subTest(restore=restore):
                store = self._store(f"rollback-{restore}", merge_enabled=True)
                first, last = self._batch(store)
                seqs = (first.seq, last.seq)
                case = store.create_staff_case(account_id="library", reader_id="reader", summary="问题",
                                               source_event_seq=first.seq)
                if restore:
                    self.assertIsNotNone(store.ignore_inbox_event(last.seq, batch_seqs=seqs))
                before = self._events(store)
                batch = store.get_batch(last.batch.batch_id)
                case_before = store.get_staff_case_target(case.case_id)
                with store._conn:
                    store._conn.execute("""CREATE TRIGGER stop_case_update BEFORE UPDATE ON staff_cases
                        BEGIN SELECT RAISE(ABORT, 'case interrupted'); END""")
                action = store.restore_ignored_inbox_event if restore else store.ignore_inbox_event
                with self.assertRaisesRegex(sqlite3.IntegrityError, "case interrupted"):
                    action(last.seq, batch_seqs=seqs)
                self.assertEqual(self._events(store), before)
                self.assertEqual(store.get_batch(batch.batch_id), batch)
                self.assertEqual(store.get_staff_case_target(case.case_id), case_before)

    def test_group_link_context_is_ignored_with_text_but_not_converted_to_feedback(self):
        store = self._store(merge_enabled=True, context_media_window_seconds=180)
        link = store.ingest_event({
            "to_user": "library", "from_user": "reader", "msg_type": "link", "msg_id": "context", "content": "",
            "raw_body": ("<xml><MsgType>link</MsgType><Title>访问指南</Title>"
                         "<Url>https://example.org/guide</Url><Description>说明</Description></xml>"),
        }, classify_message("link", ""))
        question = self._message(store, "question", "请问如何访问？")
        seqs = (link.seq, question.seq)
        before = self._events(store)
        self.assertEqual([row[1] for row in before], [question.batch.batch_id] * 2)
        self.assertIsNone(store.convert_inbound_event_to_feedback(question.seq, batch_seqs=seqs, receipt_text="谢谢"))
        self.assertEqual(store.list_feedbacks(), [])
        self.assertEqual(store.list_outbound_replies(), [])
        self.assertEqual(self._events(store), before)
        self.assertIsNotNone(store.ignore_inbox_event(question.seq, batch_seqs=seqs))
        self.assertEqual([row[2] for row in self._events(store)], [self.now, self.now])
        self.assertEqual(self._batch_links(store, question.batch.batch_id), (question.seq,))

    def test_history_single_action_rejects_new_case_link(self):
        store = self._store(merge_enabled=True)
        first, last = self._batch(store)
        case = store.create_staff_case(account_id="library", reader_id="reader", summary="问题", source_event_seq=first.seq)
        self.assertIsNone(store.ignore_inbox_event(first.seq, require_unlinked=True))
        self.assertEqual(store.get_staff_case_target(case.case_id)["status"], "open")
        self.assertIsNotNone(store.ignore_inbox_event(first.seq))
        self.assertIsNone(store.restore_ignored_inbox_event(first.seq, require_unlinked=True))
        self.assertEqual(store.get_staff_case_target(case.case_id)["status"], "ignored")
        self.assertEqual([row[2] for row in self._events(store)], [self.now, None])

    def test_group_feedback_creates_one_record_and_receipt_with_all_original_links(self):
        store = self._store(merge_enabled=True)
        first, last = self._batch(store)
        seqs = (first.seq, last.seq)
        original = last.batch
        result = store.convert_inbound_event_to_feedback(last.seq, batch_seqs=seqs, receipt_text="谢谢反馈。")
        self.assertFalse(result["already_existed"])
        repeated = store.convert_inbound_event_to_feedback(last.seq, batch_seqs=seqs, receipt_text="谢谢反馈。")
        self.assertTrue(repeated["already_existed"])
        self.assertEqual(repeated["feedback_id"], result["feedback_id"])
        self.assertEqual(repeated["receipt_reply_id"], result["receipt_reply_id"])
        single = store.convert_inbound_event_to_feedback(first.seq, receipt_text="谢谢反馈。")
        self.assertEqual(single["feedback_id"], result["feedback_id"])
        self.assertEqual(single["receipt_reply_id"], result["receipt_reply_id"])
        feedbacks = store.list_feedbacks()
        self.assertEqual([(row["event_seq"], row["content"]) for row in feedbacks], [
            (last.seq, "请问阅览室在哪一层？\n还有周末开放时间。")
        ])
        self.assertEqual(self._events(store), [
            (seq, original.batch_id, None, "", result["feedback_id"]) for seq in seqs
        ])
        self.assertEqual(self._batch_links(store, original.batch_id), seqs)
        self.assertEqual([(row["content"], row["status"]) for row in store.list_outbound_replies()], [("谢谢反馈。", "pending")])
        closed = store.get_batch(original.batch_id)
        self.assertEqual((closed.status, closed.route_stage, closed.generation, closed.message_count),
                         ("flushed", "feedback_only", original.generation + 1, 2))
        self.assertEqual(store.recover_uncommitted_flushed_batches(), [])

    def test_shared_feedback_receipt_reused_across_member_actions_but_not_other_records(self):
        store = self._store(merge_enabled=True)
        first, last = self._batch(store)
        seqs = (first.seq, last.seq)
        grouped = store.convert_inbound_event_to_feedback(last.seq, batch_seqs=seqs)
        receipt = store.convert_inbound_event_to_feedback(first.seq, receipt_text="收到反馈。")
        duplicate = store.convert_inbound_event_to_feedback(last.seq, receipt_text="收到反馈。")
        self.assertEqual((receipt["feedback_id"], duplicate["feedback_id"]), (grouped["feedback_id"],) * 2)
        self.assertEqual(duplicate["receipt_reply_id"], receipt["receipt_reply_id"])
        other = self._message(store, "independent", "另一个问题")
        other_feedback = store.convert_inbound_event_to_feedback(other.seq, receipt_text="另一个回执。")
        self.assertNotEqual(other_feedback["feedback_id"], grouped["feedback_id"])
        self.assertNotEqual(other_feedback["receipt_reply_id"], receipt["receipt_reply_id"])
        self.assertEqual([row["content"] for row in store.list_outbound_replies()], ["另一个回执。", "收到反馈。"])

    def test_group_conversion_does_not_overwrite_existing_partial_feedback(self):
        store = self._store(merge_enabled=True)
        first, last = self._batch(store)
        store.create_feedback_record(account_id="library", reader_id="reader", content="已有反馈", event_seq=first.seq)
        before = self._events(store)
        feedbacks = store.list_feedbacks()
        self.assertIsNone(store.convert_inbound_event_to_feedback(last.seq, batch_seqs=(first.seq, last.seq), receipt_text="谢谢"))
        self.assertEqual(self._events(store), before)
        self.assertEqual(store.list_feedbacks(), feedbacks)
        self.assertEqual(store.list_outbound_replies(), [])

    def test_receipt_failure_rolls_back_entire_feedback_group(self):
        store = self._store(merge_enabled=True)
        first, last = self._batch(store)
        before = self._events(store)
        batch = store.get_batch(last.batch.batch_id)
        with store._conn:
            store._conn.execute("""CREATE TRIGGER stop_receipt BEFORE INSERT ON outbound_replies
                WHEN NEW.trigger_kind = 'staff_feedback_receipt' BEGIN SELECT RAISE(ABORT, 'receipt interrupted'); END""")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "receipt interrupted"):
            store.convert_inbound_event_to_feedback(last.seq, batch_seqs=(first.seq, last.seq), receipt_text="谢谢反馈。")
        self.assertEqual(store.list_feedbacks(), [])
        self.assertEqual(store.list_outbound_replies(), [])
        self.assertEqual(self._events(store), before)
        self.assertEqual(store.get_batch(batch.batch_id), batch)
        self.assertEqual(self._batch_links(store, batch.batch_id), (first.seq, last.seq))
