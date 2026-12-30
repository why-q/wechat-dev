from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

from support_backend import SupportPipeline, SupportStore
from support_backend.auth import ALL_LIBRARIAN_PERMISSIONS, PERM_VIEW_WORKBENCH
from support_backend.dashboard import create_dashboard_router
from support_backend.dashboard_inbox_history import format_inbox_history_payload
from support_backend.filters import FilterDecision


HOUR = 3600
DAY = 24 * HOUR
ACCOUNT = "account-private-id"
READER = "reader-private-id"


class SessionHistoryTests(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.now = 1_800_000_000.0
        self.serial = 0
        self.store = self.enterContext(SupportStore(
            Path(temp) / "support.db", clock=lambda: self.now, retention_seconds=7 * DAY,
        ))

    def message(self, text, *, category="question", account=ACCOUNT, reader=READER, flush=True, **fields):
        self.serial += 1
        event = self.store.ingest_event(
            {"to_user": account, "from_user": reader, "msg_id": str(self.serial),
             "msg_type": "text", "content": text, **fields},
            FilterDecision(category=category, reason="test", normalized_text=text),
        )
        if flush and event.batch is not None:
            self.store.flush_batch(event.batch.batch_id)
        return event

    def reply(self, kind, ref, text, *, status="sent", account=ACCOUNT, reader=READER, **fields):
        return self.store.record_outbound_reply(
            account_id=account, reader_id=reader, trigger_kind=kind, trigger_ref_id=ref,
            content=text, status=status, delivery_mode="direct_https", **fields,
        )

    def case(self, event, summary):
        return self.store.create_staff_case(
            account_id=ACCOUNT, reader_id=READER, summary=summary, latest_message=summary,
            source_batch_id=event.batch.batch_id, source_event_seq=event.seq,
        )

    def history(self, event, *, department=None):
        return format_inbox_history_payload(
            self.store.get_inbox_message_history(
                event.seq, scope="session", department=department, include_actions=True,
            ), can_reply=True, can_ignore=True,
        )

    def test_sliding_session_history_and_selected_focus(self):
        first = self.message("哪里可以查论文？", flush=False)
        self.now += 1
        second = self.message("校外能访问吗？")
        self.assertEqual(first.batch.batch_id, second.batch.batch_id)
        self.now += 23 * HOUR
        self.reply("tier2_short", first.batch.batch_id, "可以访问数据库。")
        self.now += DAY  # Exactly 24 hours after the confirmed reply.
        followup = self.message("手机也可以吗？")
        self.now += 1
        link = self.message("", category="unsupported", msg_type="link", raw_body=(
            "<xml><Title>预约指南</Title><Url>https://example.invalid/guide</Url></xml>"
        ))
        self.now += 1
        image = self.message("", category="unsupported", msg_type="image",
                             raw_body='{"MediaId":"wx-test","PicUrl":"https://example.invalid/image"}')
        self.assertIsNotNone(image.pending_media_attachment_id)
        stored = self.store.media_store.save_bytes(bytes.fromhex(
            "47494638396101000100800000ffffff00000021f90401000000002c00000000010001000002024401003b"
        ))
        attachment = self.store.create_outbound_image_attachment(
            account_id=ACCOUNT, reader_id=READER, storage_name=stored.storage_name,
            mime_type=stored.mime_type, byte_size=stored.byte_size, sha256=stored.sha256,
        )
        self.now += 1
        self.reply("staff_dashboard_reply", image.seq, "", msg_type="image", attachment_id=attachment)
        self.now += 1
        private = self.message("test-enrollment-secret", category="gray_enroll")
        self.message("别的公众号", account="branch")
        self.message("别的读者", reader="another-reader")
        self.reply("staff_dashboard_reply", followup.seq, "错误公众号回复", account="branch")
        self.reply("staff_dashboard_reply", followup.seq, "错误读者回复", reader="another-reader")

        events = [first, second, followup, link, image, private]
        changes = self.store._conn.total_changes
        reference = self.history(first)["items"]
        self.assertEqual([item["seq"] for item in reference if item["role"] == "reader"], [e.seq for e in events])
        self.assertEqual([item["content"] for item in reference if item["status"] == "sent"], ["可以访问数据库。", "[图片回复]"])
        self.assertEqual(next(item for item in reference if item["seq"] == link.seq)["link_meta"]["url"], "https://example.invalid/guide")
        self.assertEqual(next(item for item in reference if item["seq"] == image.seq)["attachment"]["attachment_id"], image.pending_media_attachment_id)
        self.assertEqual(next(item for item in reference if item["role"] == "staff")["attachment"]["attachment_id"], attachment)
        public_json = json.dumps(reference, ensure_ascii=False)
        for hidden in (ACCOUNT, READER, "test-enrollment-secret", "别的公众号", "别的读者", "错误公众号回复", "错误读者回复"):
            self.assertNotIn(hidden, public_json)
        for event in events:
            history = self.history(event)
            self.assertEqual(history["topic_kind"], "session")
            self.assertEqual([item["seq"] for item in history["items"] if item["is_current"]], [event.seq])
            self.assertEqual([item["content"] for item in history["items"]], [item["content"] for item in reference])
            self.assertEqual(history["reply"]["action"], f"/dashboard/librarian/inbox/{event.seq}/reply")
        self.assertEqual(self.store._conn.total_changes, changes)

        legacy = self.store.get_inbox_message_history(first.seq)
        self.assertEqual(legacy["topic_kind"], "merged_batch")
        self.assertEqual([item["seq"] for item in legacy["items"] if item["role"] == "reader"], [first.seq, second.seq])

    def test_late_greeting_and_unsent_replies_do_not_join_sessions(self):
        hello = self.message("你好", category="greeting")
        self.assertIsNone(hello.batch)
        self.now += 25 * HOUR
        question = self.message("如何借阅电子书？")
        self.assertEqual(question.batch.batch_id, hello.seq)
        question_time = self.now
        self.now += 2
        self.reply("greeting", hello.seq, "你好，有什么可以帮助您？")
        self.now += 1
        self.reply("staff_dashboard_reply", question.seq, "馆员未送达", status="failed")
        self.now += 1
        self.reply("tier2_short", question.batch.batch_id, "未确认的自动答复", status="unknown")
        self.now += 1
        self.reply("tier2_short", question.batch.batch_id, "影子草稿", status="shadow")
        self.now = question_time + DAY + 1
        later = self.message("新一轮咨询")

        self.assertEqual([item["content"] for item in self.history(hello)["items"]], ["你好", "你好，有什么可以帮助您？"])
        self.assertEqual([(item["content"], item["status"]) for item in self.history(question)["items"]], [
            ("如何借阅电子书？", ""), ("馆员未送达", "failed"), ("未确认的自动答复", "unknown"),
        ])
        self.assertEqual([item["content"] for item in self.history(later)["items"]], ["新一轮咨询"])

    def test_reused_case_does_not_join_sessions_or_copy_internal_messages(self):
        first = self.message("旧咨询")
        case = self.case(first, "旧咨询摘要")
        self.now += 2
        self.reply("staff_case_reply", case.case_id, "旧咨询答复")
        self.store.mark_staff_case_replied(case.case_id, "旧咨询答复")
        self.now += 25 * HOUR
        later = self.message("数日后续问")
        self.store.append_followup_to_staff_case(
            case.case_id, merged_text="数日后续问", source_batch_id=later.batch.batch_id,
            source_event_seq=later.seq,
        )
        self.now += 1
        self.reply("staff_case_reply", case.case_id, "迟到的旧咨询答复", outbox_reader_event_seq=first.seq)
        self.now += 1
        self.reply("staff_case_reply", case.case_id, "新咨询答复", outbox_reader_event_seq=later.seq)
        self.store.append_staff_case_reply(case.case_id, "没有送达凭据的内部记录")
        self.store.close_staff_case(case.case_id, resolution_note="仅内部结案原因", closed_by="internal-closer")

        old = self.history(first)
        new = self.history(later)
        self.assertEqual([item["content"] for item in old["items"]], ["旧咨询", "旧咨询答复", "迟到的旧咨询答复"])
        self.assertEqual([item["content"] for item in new["items"]], ["数日后续问", "新咨询答复"])
        for history in (old, new):
            self.assertEqual(history["case"]["case_id"], case.case_id)
            self.assertNotIn("仅内部结案原因", json.dumps(history, ensure_ascii=False))
            self.assertNotIn("internal-closer", json.dumps(history, ensure_ascii=False))

    def test_session_excludes_expired_case_messages(self):
        first = self.message("过期留言", flush=False)
        self.now += 1
        recent = self.message("保留留言")
        self.case(recent, "过期留言和保留留言")
        self.now += 7 * DAY - 0.5
        self.assertIsNone(self.store.get_inbox_message_history(first.seq, scope="session"))
        self.assertEqual([item["content"] for item in self.history(recent)["items"]], ["保留留言"])

    def test_reply_updates_only_return_new_reader_messages_in_the_open_session(self):
        first = self.message("开馆时间？")
        app = FastAPI()
        app.include_router(create_dashboard_router(admin_password="admin-password", public_origin="https://dashboard.example"))
        app.state.support_pipeline = SupportPipeline(self.store, auto_reply_enabled=False)
        self.store.create_dashboard_user(
            username="circulation_user", password="test-password", display_name="流通馆员",
            role="librarian", department="circulation", permissions=ALL_LIBRARIAN_PERMISSIONS,
        )
        client = self.enterContext(TestClient(app, base_url="https://dashboard.example"))
        client.auth = ("circulation_user", "test-password")

        def poll(after, case_id=None, anchor=first.seq):
            params = {"event_seq": anchor, "after_seq": after}
            if case_id is not None:
                params["case_id"] = case_id
            return client.get("/dashboard/librarian/reply-updates", params=params)

        self.assertEqual(poll(first.seq).status_code, 204)
        self.now += 1
        self.reply("staff_dashboard_reply", first.seq, "馆员回复")
        self.message("别的读者", reader="other")
        self.message("别的公众号", account="other")
        self.assertEqual(poll(first.seq).status_code, 204)
        self.now += 1
        second = self.message("周末呢？")
        private = self.message("enrollment-secret", category="gray_enroll")
        response = poll(first.seq)
        self.assertEqual([i["seq"] for i in response.json()["items"]], [second.seq, private.seq])
        self.assertNotIn("enrollment-secret", response.text)
        self.assertEqual(poll(private.seq).status_code, 204)
        case = self.case(second, "周末开馆")
        self.assertEqual(poll(0, case.case_id, 0).json()["anchor"], second.seq)
        self.store.transfer_staff_case(case.case_id, expected_department="circulation", target_department="subject",
                                       actor="manager", reason="转派")
        self.assertEqual(poll(first.seq, case.case_id).status_code, 404)
        self.now += DAY + 1
        self.message("隔天的新话题")
        self.assertEqual(poll(private.seq).status_code, 204)

    def test_session_endpoint_department_visibility_and_message_scoped_actions(self):
        first = self.message("第一张工单")
        self.now += 1
        second = self.message("第二张工单")
        self.now += 1
        unattached = self.message("独立私信")
        # Create independent cases after the batches have flushed; no active case can absorb another turn.
        case_first = self.case(first, "第一张工单摘要")
        case_second = self.case(second, "第二张工单摘要")
        self.store.transfer_staff_case(
            case_first.case_id, expected_department="circulation", target_department="subject",
            actor="manager", reason="内部转派理由",
        )
        self.now += 1
        self.reply("staff_case_reply", case_first.case_id, "学科部已发送")
        self.reply("staff_case_reply", case_first.case_id, "学科部发送失败", status="failed")
        self.reply("staff_dashboard_reply", first.seq, "学科部私有草稿", status="unknown", outbox_case_id=case_first.case_id)
        self.reply("staff_case_reply", case_second.case_id, "流通部已发送")
        self.reply("staff_case_reply", case_second.case_id, "流通部发送失败", status="failed")
        self.reply("staff_dashboard_reply", unattached.seq, "共享私信发送失败", status="failed")
        self.store.close_staff_case(case_first.case_id, resolution_note="内部结案备注", closed_by="internal-operator")

        app = FastAPI()
        app.include_router(create_dashboard_router(admin_password="admin-password", public_origin="https://dashboard.example"))
        app.state.support_pipeline = SupportPipeline(self.store, auto_reply_enabled=False)
        for username, department, permissions in (
            ("subject_user", "subject", ALL_LIBRARIAN_PERMISSIONS),
            ("circulation_user", "circulation", ALL_LIBRARIAN_PERMISSIONS),
            ("viewer", "circulation", (PERM_VIEW_WORKBENCH,)),
        ):
            self.store.create_dashboard_user(
                username=username, password="test-password", display_name=username,
                role="librarian", department=department, permissions=permissions,
            )
        client = self.enterContext(TestClient(app, base_url="https://dashboard.example"))
        shared = {"学科部已发送", "流通部已发送", "共享私信发送失败"}
        subject = {"学科部发送失败", "学科部私有草稿"}
        circulation = {"流通部发送失败"}
        for username, private_contents in (
            ("admin", subject | circulation), ("subject_user", subject),
            ("circulation_user", circulation), ("viewer", circulation),
        ):
            auth = (username, "admin-password" if username == "admin" else "test-password")
            for event, case_id, allowed in (
                (first, case_first.case_id, username in ("admin", "subject_user")),
                (second, case_second.case_id, username in ("admin", "circulation_user", "viewer")),
                (unattached, None, False),
            ):
                response = client.get(f"/dashboard/librarian/inbox/{event.seq}/history?scope=session", auth=auth)
                self.assertEqual(response.status_code, 200)
                history = response.json()
                self.assertEqual(history["topic_kind"], "session")
                self.assertEqual([item["seq"] for item in history["items"] if item["role"] == "reader"], [first.seq, second.seq, unattached.seq])
                self.assertEqual([item["seq"] for item in history["items"] if item["is_current"]], [event.seq])
                self.assertEqual({item["content"] for item in history["items"] if item["role"] == "staff"}, shared | private_contents)
                self.assertEqual(history["case"]["case_id"] if history["case"] else None, case_id if allowed else None)
                for hidden in ("内部转派理由", "内部结案备注", "internal-operator"):
                    self.assertNotIn(hidden, response.text)
                actions = {item["seq"]: item["inbox_action"] for item in history["items"] if "inbox_action" in item}
                if username == "viewer":
                    self.assertEqual(actions, {})
                    self.assertFalse(history["reply"]["permitted"])
                else:
                    self.assertEqual(actions, {unattached.seq: {
                        "can_ignore": username in ("admin", "circulation_user"), "ignored": False, "can_feedback": True,
                    }})

        raw = self.store.get_inbox_message_history(first.seq, scope="session", department="circulation", include_actions=True)
        self.assertIsNone(raw["case"])
        self.assertNotIn("case_id", raw["case_summary"])
        legacy = client.get(f"/dashboard/librarian/inbox/{first.seq}/history", auth=("admin", "admin-password")).json()
        self.assertEqual(legacy["topic_kind"], "staff_case")
        self.assertEqual(legacy["case"]["resolution_note"], "内部结案备注")
        self.assertEqual([item["seq"] for item in legacy["items"] if item["role"] == "reader"], [first.seq])
