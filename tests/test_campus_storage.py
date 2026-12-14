import tempfile
import unittest
from pathlib import Path

from support_backend.db import SupportStore
from support_backend.filters import FilterDecision


class CampusStorageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.now = 1800000000.0
        self.store = SupportStore(Path(self.tmp.name) / "support.db", clock=lambda: self.now)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_followup_and_correction_stay_on_original_case(self):
        case = self.store.create_campus_case(
            account_id="library", reader_id="reader", summary="馆内太热", needs_campus=True,
        )
        self.assertIsNotNone(case)
        self.assertEqual(case.department, "circulation")
        self.assertIsNone(case.campus)
        self.assertIsNone(case.campus_asked_at_epoch)
        self.store.set_campus_reply_parser(
            lambda text, existing, summary: {"桑浦山三楼": "sangpushan", "更正东海岸": "east_coast"}.get(text)
        )
        for number, (text, campus) in enumerate((("桑浦山三楼", "sangpushan"), ("更正东海岸", "east_coast"))):
            self.now += 1
            result = self.store.ingest_event(
                {"to_user": "library", "from_user": "reader", "msg_type": "text", "msg_id": str(number), "content": text},
                FilterDecision(category="question", reason="question", normalized_text=text),
            )
            self.assertEqual(result.staff_case_id, case.case_id)
            self.assertIsNone(result.batch)
            saved = self.store.get_staff_case_with_messages(case.case_id)
            self.assertEqual(saved["campus"], campus)
            self.assertEqual(saved["messages"][-1]["content"], text)
            self.assertEqual(saved["department"], "circulation")
        self.now += 1801
        self.assertIsNone(self.store.get_recent_campus_case("library", "reader"))

    def test_new_topic_and_explicit_handoff_not_hijacked(self):
        case = self.store.create_campus_case(account_id="library", reader_id="reader", summary="太热")
        self.now += 1
        self.store.create_staff_case(account_id="library", reader_id="reader", summary="新问题")
        self.assertIsNone(self.store.get_recent_campus_case("library", "reader"))
        self.assertIsNone(self.store.append_campus_followup(
            case.case_id, account_id="library", reader_id="reader", merged_text="东海岸", campus="east_coast"
        ))
        self.assertIsNone(self.store.append_campus_followup(
            case.case_id, account_id="library", reader_id="other", merged_text="东海岸", campus="east_coast"
        ))

    def test_new_unlinked_topic_blocks_old_campus_followup(self):
        case = self.store.create_campus_case(account_id="library", reader_id="reader", summary="太热")
        self.store.set_campus_reply_parser(lambda text, existing, summary: "east_coast" if text == "东海岸" else None)
        for number, text in enumerate(("开馆时间是什么时候？", "东海岸")):
            self.now += 1
            result = self.store.ingest_event(
                {"to_user": "library", "from_user": "reader", "msg_type": "text", "msg_id": str(number), "content": text},
                FilterDecision(category="question", reason="question", normalized_text=text),
            )
        self.assertIsNone(result.staff_case_id)
        self.assertIsNotNone(result.batch)
        self.assertIsNone(self.store.get_staff_case_with_messages(case.case_id)["campus"])

    def _ingest(self, text):
        self.now += 1
        return self.store.ingest_event(
            {"to_user": "library", "from_user": "reader", "msg_type": "text", "msg_id": str(self.now), "content": text},
            FilterDecision(category="question", reason="question", normalized_text=text),
        )

    def _campus_case_with_source(self):
        self.store.defer_case_routing_to_triage = True
        self.store.merge_enabled = True
        original = self._ingest("阅览室太热")
        source = self.store.flush_batch(original.batch.batch_id)
        self.case_source_seq = source.event_seqs[-1]
        return self.store.create_campus_case(
            account_id="library", reader_id="reader", summary="阅览室太热",
            source_batch_id=source.batch.batch_id, source_event_seq=self.case_source_seq,
        )

    def _append_committed(self, case, outcome, **overrides):
        kwargs = dict(
            account_id="library", reader_id="reader", merged_text=outcome.batch.merged_text,
            campus=None, source_batch_id=outcome.batch.batch_id, source_event_seq=outcome.event_seqs[-1],
            expected_generation=outcome.batch.generation,
        )
        return self.store.append_campus_followup(case.case_id, **(kwargs | overrides))

    def test_ai_followup_links_entire_batch_and_preserves_campus_on_retry(self):
        case = self._campus_case_with_source()
        first = self._ingest("二楼")
        self._ingest("靠窗")
        batch_id = first.batch.batch_id
        pending = self.store.get_pending_campus_case("library", "reader", batch_id=batch_id)
        self.assertEqual(pending, self.store.get_recent_campus_case("library", "reader"))
        self.assertEqual(pending["case_id"], case.case_id)
        self.assertIsNone(self.store.get_pending_campus_case("other", "reader", batch_id=batch_id))
        self.assertIsNone(self.store.get_pending_campus_case("library", "other", batch_id=batch_id))

        outcome = self.store.flush_batch(batch_id)
        self.assertEqual(len(outcome.event_seqs), 2)
        self.assertIsNone(self._append_committed(case, outcome).campus)
        self.assertIsNone(self._append_committed(case, outcome).campus)
        for seq in outcome.event_seqs:
            linked = self.store._conn.execute(
                "SELECT staff_case_id, filter_reason FROM inbound_events WHERE seq = ?", (seq,),
            ).fetchone()
            self.assertEqual(tuple(linked), (case.case_id, "campus_followup"))

        campus_message = self._ingest("桑埔山")
        outcome = self.store.flush_batch(campus_message.batch.batch_id)
        self.assertEqual(self._append_committed(case, outcome, campus="sangpushan").campus, "sangpushan")
        self.assertEqual(self._append_committed(case, outcome).campus, "sangpushan")
        saved = self.store.get_staff_case_with_messages(case.case_id)
        self.assertEqual([message["content"] for message in saved["messages"]], ["阅览室太热", "二楼\n靠窗", "桑埔山"])

        unrelated = self._ingest("东海岸")
        outcome = self.store.flush_batch(unrelated.batch.batch_id)
        self.assertIsNone(self.store.get_pending_campus_case("library", "reader", batch_id=outcome.batch.batch_id))
        self.assertIsNone(self._append_committed(case, outcome, campus="east_coast"))
        self.assertEqual(self.store.get_staff_case_target(case.case_id)["campus"], "sangpushan")

    def test_ai_pending_requires_previous_link_and_recent_active_case(self):
        case = self.store.create_campus_case(account_id="library", reader_id="reader", summary="太热")
        unlinked = self._ingest("校区在哪？")
        self.assertIsNone(self.store.get_pending_campus_case("library", "reader", batch_id=unlinked.batch.batch_id))
        self.store.flush_batch(unlinked.batch.batch_id)
        self.store.close_staff_case(case.case_id)

        self._campus_case_with_source()
        self.now += 1801
        expired = self._ingest("二楼")
        self.assertIsNone(self.store.get_pending_campus_case("library", "reader", batch_id=expired.batch.batch_id))
        self.store.flush_batch(expired.batch.batch_id)

        case = self._campus_case_with_source()
        topic = self._ingest("几点开馆？")
        self.store.flush_batch(topic.batch.batch_id)
        followup = self._ingest("东海岸")
        outcome = self.store.flush_batch(followup.batch.batch_id)
        self.assertIsNone(self.store.get_pending_campus_case("library", "reader", batch_id=outcome.batch.batch_id))
        self.assertIsNone(self._append_committed(case, outcome, campus="east_coast"))

    def test_ai_append_rechecks_generation_source_and_ignored_batch_members(self):
        case = self._campus_case_with_source()
        first = self._ingest("二楼")
        self._ingest("靠窗")
        batch_id = first.batch.batch_id
        self.assertIsNotNone(self.store.get_pending_campus_case("library", "reader", batch_id=batch_id))
        self.assertIsNone(self.store.append_campus_followup(
            case.case_id, account_id="library", reader_id="reader", merged_text="二楼", campus=None,
            source_batch_id=batch_id, expected_generation=first.batch.generation,
        ))
        outcome = self.store.flush_batch(batch_id)
        self.assertIsNone(self._append_committed(case, outcome, account_id="other"))
        self.assertIsNone(self._append_committed(case, outcome, expected_generation=outcome.batch.generation + 1))
        self.assertIsNone(self._append_committed(case, outcome, source_event_seq=self.case_source_seq))
        self.store.ignore_inbox_event(outcome.event_seqs[0])
        self.assertIsNone(self._append_committed(case, outcome))
        self.assertEqual(self.store.get_staff_case_target(case.case_id)["latest_message"], "阅览室太热")

    def test_question_delivery_marker_is_explicit(self):
        case = self.store.create_campus_case(account_id="library", reader_id="reader", summary="太热")
        self.assertIsNone(self.store.get_recent_campus_case("library", "reader")["campus_asked_at_epoch"])
        self.assertTrue(self.store.mark_campus_question_sent(case.case_id))
        self.assertFalse(self.store.mark_campus_question_sent(case.case_id))
        self.assertEqual(self.store.get_recent_campus_case("library", "reader")["campus_asked_at_epoch"], self.now)

    def test_unknown_campus_stays_open_until_manually_closed(self):
        case = self.store.create_campus_case(account_id="library", reader_id="reader", summary="太热")
        self.store.mark_staff_case_replied(case.case_id, "请问是哪个校区？")
        self.assertEqual(self.store.get_staff_case_target(case.case_id)["status"], "open")
        target = self.store.get_staff_case_target(case.case_id)
        self.assertTrue(target["needs_campus"])
        self.assertIsNone(target["campus"])
        self.assertIsNone(self.store.close_replied_staff_case_on_ack(case.case_id, ack_text="谢谢"))
        with self.store._conn:
            self.store._conn.execute("UPDATE staff_cases SET status = 'replied' WHERE case_id = ?", (case.case_id,))
        self.now += 90000
        self.assertEqual(self.store.auto_close_stale_replied_cases(), 0)
        self.assertEqual(self.store.get_staff_case_target(case.case_id)["status"], "replied")
        self.assertEqual(self.store.close_staff_case(case.case_id).status, "closed")

    def test_known_campus_keeps_normal_reply_lifecycle(self):
        case = self.store.create_campus_case(
            account_id="library", reader_id="reader", summary="太热", campus="east_coast"
        )
        self.store.mark_staff_case_replied(case.case_id, "已联系处理")
        self.assertEqual(self.store.get_staff_case_target(case.case_id)["status"], "replied")
        self.now += 90000
        self.assertEqual(self.store.auto_close_stale_replied_cases(), 1)
