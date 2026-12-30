import tempfile
import unittest
from pathlib import Path

from support_backend.dashboard_inbox_history import format_inbox_history_payload
from frontend.dashboard_inbox import render_inbox
from frontend.dashboard_librarian import render_librarian_workbench
from support_backend.db import SupportStore
from support_backend.filters import FilterDecision


class ReplyOperatorIdentityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.now = 1_800_000_000.0
        self.store = SupportStore(Path(self.tmp.name) / "support.db", clock=lambda: self.now)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def create_operator(self, username="reply_op", display_name="林晓雨", department="technology"):
        return self.store.create_dashboard_user(
            username=username,
            password="identity-test-password",
            display_name=display_name,
            department=department,
        )

    def ingest(self, reader_id, content):
        return self.store.ingest_event(
            {
                "transport": "cloud",
                "msg_type": "text",
                "event": "",
                "msg_id": f"{reader_id}-message",
                "from_user": reader_id,
                "to_user": "library",
                "content": content,
                "create_time": str(int(self.now)),
            },
            FilterDecision(category="question", reason="question", normalized_text=content),
            client_ip="",
        )

    def record_staff_reply(self, reader_id, seq, content, operator_username):
        return self.store.record_outbound_reply(
            account_id="library",
            reader_id=reader_id,
            trigger_kind="staff_dashboard_reply",
            trigger_ref_id=seq,
            content=content,
            delivery_mode="live",
            status="sent",
            operator_username=operator_username,
            now_epoch=self.now,
        )

    def test_inbox_and_history_show_profile_without_changing_content_or_raw_username(self):
        self.create_operator()
        event = self.ingest("reader-text", "请问现在开放吗")
        reply = "<b>人工回复</b>"
        self.record_staff_reply("reader-text", event.seq, reply, "reply_op")

        inbox_html = render_inbox(self.store, can_reply=False, active_view="inbox")
        self.assertIn("林晓雨（reply_op） · 技术部", inbox_html)
        self.assertIn("&lt;b&gt;人工回复&lt;/b&gt;", inbox_html)
        self.assertNotIn("<b>人工回复</b>", inbox_html)
        inbox_row = self.store.list_librarian_inbox()[0]
        self.assertEqual(inbox_row["staff_replies"][0]["operator_username"], "reply_op")

        raw_history = self.store.get_inbox_message_history(event.seq)
        self.assertIsNotNone(raw_history)
        history = format_inbox_history_payload(raw_history or {})
        staff_item = next(item for item in history["items"] if item["role"] == "staff")
        self.assertEqual(staff_item["operator_username"], "reply_op")
        self.assertEqual(staff_item["role_label"], "馆员（林晓雨（reply_op） · 技术部）")
        self.assertEqual(staff_item["content"], reply)

    def test_human_confirmed_draft_keeps_auto_label_and_outbound_text(self):
        self.create_operator()
        event = self.ingest("reader-draft", "闭馆时间是几点？")
        self.assertIsNotNone(event.batch)
        reply_id = self.store.record_outbound_reply(
            account_id="library",
            reader_id="reader-draft",
            trigger_kind="preset_exact",
            trigger_ref_id=event.batch.batch_id,
            content="闭馆时间为 22:00。",
            delivery_mode="shadow",
            status="shadow",
            now_epoch=self.now,
        )
        self.assertTrue(
            self.store.mark_shadow_reply_sent(
                reply_id,
                delivery_mode="direct_https",
                errcode=0,
                operator_username="reply_op",
                now_epoch=self.now + 1,
            )
        )

        inbox_html = render_inbox(self.store, can_reply=False, active_view="inbox")
        self.assertIn("智能客服（林晓雨（reply_op） · 技术部 确认发送） · 常用模板", inbox_html)
        self.assertIn("闭馆时间为 22:00。", inbox_html)

        raw_history = self.store.get_inbox_message_history(event.seq)
        self.assertIsNotNone(raw_history)
        history = format_inbox_history_payload(raw_history or {})
        auto_item = next(item for item in history["items"] if item["role"] == "auto")
        self.assertTrue(auto_item["role_label"].startswith("智能客服（林晓雨（reply_op） · 技术部 确认发送）"))
        self.assertEqual(auto_item["content"], "闭馆时间为 22:00。")

    def test_workbench_image_reply_shows_operator_identity(self):
        self.create_operator()
        case = self.store.create_staff_case(
            account_id="library",
            reader_id="reader-image",
            summary="需要查看图片",
            latest_message="请看附件",
        )
        attachment_id = self.store.create_outbound_image_attachment(
            account_id="library",
            reader_id="reader-image",
            mime_type="image/png",
            byte_size=4,
            storage_name="reply.png",
            sha256="a" * 64,
            case_id=case.case_id,
            now_epoch=self.now,
        )
        self.assertTrue(
            self.store.mark_staff_case_replied(
                case.case_id,
                operator_username="reply_op",
                attachment_id=attachment_id,
                now_epoch=self.now,
            )
        )

        analytics = self.store.dashboard_librarian_analytics(include_closed=True)
        workbench_html = render_librarian_workbench(
            analytics,
            inbox_html="",
            active_view="cases",
            show_closed=True,
        )
        self.assertIn("林晓雨（reply_op） · 技术部", workbench_html)
        self.assertIn(f'src="/dashboard/media/{attachment_id}"', workbench_html)

    def test_deleted_unassigned_and_legacy_accounts_use_safe_fallbacks(self):
        self.create_operator(username="unassigned", display_name="待分配馆员", department=None)
        self.create_operator(username="former_staff", display_name="离职馆员", department="office")
        self.assertEqual(
            self.store.delete_dashboard_user(
                "former_staff", operator="admin", has_bootstrap_admin=True
            ),
            "deleted",
        )
        for index, username in enumerate(("unassigned", "former_staff", "legacy_staff")):
            reader_id = f"reader-fallback-{index}"
            event = self.ingest(reader_id, "请人工协助")
            self.record_staff_reply(reader_id, event.seq, "已处理", username)

        inbox_html = render_inbox(self.store, can_reply=False, active_view="inbox")
        self.assertIn("待分配馆员（unassigned） · 部门未分配", inbox_html)
        self.assertIn("离职馆员（former_staff）（账号已删除） · 办公室", inbox_html)
        self.assertIn("已回复（legacy_staff ", inbox_html)
        self.assertNotIn("legacy_staff ·", inbox_html)
