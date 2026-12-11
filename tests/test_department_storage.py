import tempfile
import unittest
from pathlib import Path

from support_backend.db import SupportStore
from support_backend.filters import FilterDecision


class DepartmentStorageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = SupportStore(Path(self.tmp.name) / "support.db", clock=lambda: 1800000000.0)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_explicit_department_and_account_session(self):
        user = self.store.create_dashboard_user(username="test_librarian", password="password123")
        self.assertIsNone(user["department"])
        self.assertIsNone(self.store.verify_dashboard_user("test_librarian", "password123").department)
        self.store.update_dashboard_user("test_librarian", department="technology")
        self.assertEqual(self.store.verify_dashboard_user("test_librarian", "password123").department, "technology")
        with self.assertRaises(ValueError):
            self.store.update_dashboard_user("test_librarian", department="unknown")
        self.store.update_dashboard_user("test_librarian", department="")
        self.assertIsNone(self.store.get_dashboard_user("test_librarian")["department"])

    def test_transfer_preserves_case_and_rejects_stale_or_lateral(self):
        case = self.store.create_staff_case(account_id="library", reader_id="reader", summary="问题")
        moved = self.store.transfer_staff_case(case.case_id, expected_department="circulation", target_department="technology", actor="alice")
        self.assertEqual(moved["to_department"], "technology")
        self.assertIsNone(self.store.transfer_staff_case(case.case_id, expected_department="circulation", target_department="office", actor="alice"))
        self.assertIsNone(self.store.transfer_staff_case(case.case_id, expected_department="technology", target_department="office", actor="bob"))
        self.assertIsNone(self.store.transfer_staff_case(case.case_id, expected_department="technology", target_department="circulation", actor="bob"))
        self.assertIsNotNone(self.store.transfer_staff_case(case.case_id, expected_department="technology", target_department="circulation", actor="bob", reason="需要进一步核实"))
        self.assertEqual(self.store.get_staff_case_with_messages(case.case_id)["status"], "open")
        records = self.store._conn.execute("SELECT from_department, to_department, actor, reason FROM staff_case_transfers ORDER BY transfer_id").fetchall()
        self.assertEqual([tuple(row) for row in records], [("circulation", "technology", "alice", ""), ("technology", "circulation", "bob", "需要进一步核实")])

    def test_inflight_event_transfer_links_once_and_preempts_batch(self):
        event = self.store.ingest_event(
            {"to_user": "library", "from_user": "reader", "msg_type": "text", "msg_id": "12", "content": "需要帮助"},
            FilterDecision(category="question", reason="question", normalized_text="需要帮助"),
        )
        original_generation = event.batch.generation
        moved = self.store.transfer_inbox_event(event.seq, expected_department="circulation", target_department="technology", actor="alice")
        self.assertIsNotNone(moved)
        self.assertIsNone(self.store.transfer_inbox_event(event.seq, expected_department="circulation", target_department="office", actor="alice"))
        self.assertEqual(len(self.store.list_staff_cases()), 1)
        self.assertTrue(self.store.can_access_inbox_event(event.seq, "circulation"))
        self.assertFalse(self.store.can_access_inbox_event(event.seq, "circulation", write=True))
        self.assertTrue(self.store.can_access_case(moved["case_id"], "technology"))
        batch = self.store.get_batch(event.batch.batch_id)
        self.assertEqual(batch.staff_case_id, moved["case_id"])
        self.assertEqual(batch.route_stage, "staff_case_appended")
        self.assertNotEqual(batch.generation, original_generation)
