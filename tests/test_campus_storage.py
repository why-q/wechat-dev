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
