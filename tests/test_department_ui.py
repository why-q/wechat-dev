import tempfile
import unittest
from pathlib import Path

from support_backend.dashboard_inbox import render_inbox
from support_backend.dashboard_librarian import (
    render_librarian_emergency_banners, render_librarian_queue_panel, render_librarian_workbench,
)
from support_backend.dashboard_pages import render_admin_users_page
from support_backend.db import SupportStore
from support_backend.filters import FilterDecision


class DepartmentUITests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = SupportStore(Path(self.tmp.name) / "support.db", clock=lambda: 1800000000.0)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_scoped_queue_has_campus_return_and_internal_history(self):
        case = self.store.create_campus_case(account_id="library", reader_id="reader", summary="馆内太热")
        self.store.transfer_staff_case(case.case_id, expected_department="circulation", target_department="technology", actor="alice", reason="需要检查")
        analytics = self.store.dashboard_librarian_analytics(department="technology")
        html = render_librarian_workbench(analytics, inbox_html="shared inbox", department="technology")
        self.assertIn("校区待确认", html)
        self.assertIn("退回流通部", html)
        self.assertIn("内部流转记录", html)
        self.assertIn("需要检查", html)
        self.assertIn('name="reason" maxlength="500" required', html)
        self.assertIn("shared inbox", html)
        self.assertIn('id="inbox"', html)
        self.assertIn('id="feedback"', html)

        cases = render_librarian_workbench(
            analytics, inbox_html="secret inbox", department="technology", active_view="cases"
        )
        self.assertIn('class="panel panel--span-12 panel--queue-main"', cases)
        self.assertNotIn("dashboard-grid--workbench", cases)
        self.assertNotIn("secret inbox", cases)

    def test_inbox_shows_transferred_event_with_shared_reply_only(self):
        event = self.store.ingest_event(
            {"to_user": "library", "from_user": "reader", "msg_type": "text", "msg_id": "22", "content": "原始私信"},
            FilterDecision(category="question", reason="question", normalized_text="原始私信"),
        )
        self.store.transfer_inbox_event(event.seq, expected_department="circulation", target_department="office", actor="alice")
        html = render_inbox(self.store, department="circulation", can_reply=True, can_ignore=True)
        self.assertIn("原始私信", html)
        self.assertNotIn(f"/inbox/{event.seq}/transfer", html)
        self.assertNotIn(f"/inbox/{event.seq}/ignore", html)
        self.assertIn('data-history-reply', html)
        self.assertIn(f'data-inbox-history-seq="{event.seq}"', html)
        self.assertNotIn(f"/inbox/{event.seq}/to-feedback", html)

    def test_retained_case_keeps_its_messages_after_inbox_history_expires(self):
        now = 1_800_000_000.0
        retention = 7 * 86400
        with SupportStore(Path(self.tmp.name) / "expiring.db", clock=lambda: now, retention_seconds=retention) as store:
            event = store.ingest_event(
                {"to_user": "library", "from_user": "reader", "msg_type": "text", "msg_id": "25", "content": "书架在哪里"},
                FilterDecision(category="question", reason="question", normalized_text="书架在哪里"),
            )
            store.create_staff_case(
                account_id="library", reader_id="reader", summary="找书", latest_message="书架在哪里", source_event_seq=event.seq,
            )
            active = store.dashboard_librarian_analytics()
            self.assertEqual(active["open_todo"][0]["history_seq"], event.seq)
            expired = store.dashboard_librarian_analytics(now_epoch=now + retention + 1)
            self.assertIsNone(expired["open_todo"][0]["history_seq"])
            self.assertIn("书架在哪里", render_librarian_queue_panel(expired))

    def test_admin_can_assign_any_fixed_department(self):
        html = render_admin_users_page([{"username": "alice", "department": "technology"}], current_username="admin")
        for label in ("采编部", "流通部", "学科部", "特藏部", "技术部", "办公室"):
            self.assertIn(label, html)
        self.assertIn('<option value="technology" selected>', html)
        self.assertIn('<option value="">未分配</option>', html)

    def test_scoped_emergency_requires_false_alarm_confirmation(self):
        self.store.create_staff_case(
            account_id="library", reader_id="reader", summary="紧急求助", case_kind="emergency"
        )
        analytics = self.store.dashboard_librarian_analytics(department="circulation")
        html = render_librarian_workbench(analytics, inbox_html="", department="circulation")
        self.assertIn("忽略误报", html)
        self.assertIn('name="confirm"', html)
        self.assertIn(">紧急</span>", html)
        self.assertIn('id="case-1"', render_librarian_emergency_banners(analytics, department="circulation"))
        self.assertNotIn('id="case-1"', render_librarian_queue_panel(analytics, department="circulation"))

    def test_feedback_remains_available_to_unassigned_members(self):
        self.store.ingest_event(
            {"to_user": "library", "from_user": "reader", "msg_type": "text", "msg_id": "feedback", "content": "建议延长开放时间"},
            FilterDecision(category="feedback", reason="feedback", normalized_text="建议延长开放时间"),
        )
        circulation = self.store.dashboard_librarian_analytics(department="circulation")
        unassigned = self.store.dashboard_librarian_analytics(department="")
        self.assertIn("建议延长开放时间", str(circulation))
        html = render_librarian_workbench(unassigned, inbox_html="", department="", active_view="feedback")
        self.assertIn("建议延长开放时间", html)
