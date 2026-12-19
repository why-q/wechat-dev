"""Grouped inbox operations keep one delivery and the submitted membership scope."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from fastapi import FastAPI

from support_backend import SupportPipeline, SupportStore
from support_backend.auth import PERM_CLOSE_CASE, PERM_REPLY_READER, PERM_VIEW_WORKBENCH
from support_backend.dashboard import create_dashboard_router
from support_backend.filters import FilterDecision, classify_message


_JPEG = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"


class InboxGroupReplyTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.now = 1_800_000_000.0
        self.event_number = 0
        self.store = SupportStore(
            Path(self.tmp.name) / "support.db", clock=lambda: self.now,
            merge_enabled=True, quiet_seconds=10, max_wait_seconds=60,
        )
        self.sent = []
        self.pipeline = SupportPipeline(self.store, send_text_fn=self.send, auto_reply_enabled=False)
        self.store.create_dashboard_user(
            username="circulation_staff", password="password-123", role="librarian",
            department="circulation", permissions=[PERM_VIEW_WORKBENCH, PERM_REPLY_READER, PERM_CLOSE_CASE],
        )
        app = FastAPI()
        app.state.support_pipeline = self.pipeline
        app.include_router(create_dashboard_router(admin_password="admin-password", public_origin="https://dashboard.example"))
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://dashboard.example",
            auth=("circulation_staff", "password-123"), headers={"origin": "https://dashboard.example"},
        )

    async def asyncTearDown(self):
        await self.client.aclose()
        self.store.close()
        self.tmp.cleanup()

    def send(self, reader, content):
        self.sent.append((reader, content))
        return {"ok": True, "errcode": 0}

    def ingest(self, content="需要帮助", *, account="library", reader="reader", tick=1, **payload):
        self.now += tick
        self.event_number += 1
        return self.store.ingest_event(
            {"to_user": account, "from_user": reader, "msg_type": "text",
             "msg_id": str(self.event_number), "content": content, **payload},
            FilterDecision(category="question", reason="test", normalized_text=content)
            if not payload else classify_message(payload.get("msg_type", "text"), content),
        )

    def group(self):
        first = self.ingest("设备有故障")
        latest = self.ingest("正在二楼自习区")
        self.assertEqual(first.batch.batch_id, latest.batch.batch_id)
        return first, latest

    @staticmethod
    def membership(*events):
        return ",".join(str(event.seq) for event in events)

    async def post(self, event, action, data, *, files=None):
        return await self.client.post(
            f"/dashboard/librarian/inbox/{event.seq}/{action}", data=data, files=files,
            headers={"accept": "application/json"} if action == "reply" else {},
        )

    def ignored_flags(self, *events):
        return [self.store._conn.execute(
            "SELECT ignored_at_epoch FROM inbound_events WHERE seq = ?", (event.seq,),
        ).fetchone()[0] for event in events]

    def ignored_private_ticket(self, first, latest):
        case = self.store.create_staff_case(
            account_id="library", reader_id="reader", summary="设备故障",
            source_batch_id=first.batch.batch_id, source_event_seq=first.seq,
        )
        self.assertIsNotNone(self.store.transfer_staff_case(
            case.case_id, expected_department="circulation", target_department="technology", actor="staff",
        ))
        self.assertIsNotNone(self.store.ignore_staff_case(case.case_id, expected_department="technology"))
        self.assertTrue(all(flag is not None for flag in self.ignored_flags(first, latest)))
        return case.case_id

    async def test_group_reply_sends_once_and_clears_all_member_flags_without_other_department_ticket_write(self):
        first, latest = self.group()
        case_id = self.ignored_private_ticket(first, latest)
        case_before = self.store.get_staff_case_with_messages(case_id)

        response = await self.post(latest, "reply", {
            "batch_seqs": self.membership(first, latest), "reply_text": "我们会处理。",
        })
        self.assertEqual(response.json()["result"], "replied")
        self.assertEqual(self.sent, [("reader", "我们会处理。")])
        self.assertEqual(self.store.get_reader_reply_quota("library", "reader")["sent_in_window"], 1)
        self.assertEqual(self.ignored_flags(first, latest), [None, None])
        self.assertEqual(self.store.get_staff_case_with_messages(case_id), case_before)
        self.assertEqual([row["trigger_ref_id"] for row in self.store.list_outbound_replies()], [latest.seq])

    async def test_group_image_reply_clears_all_members_after_confirmed_send(self):
        first, latest = self.group()
        case_id = self.ignored_private_ticket(first, latest)
        case_before = self.store.get_staff_case_with_messages(case_id)
        sent_images = []

        def send_image(reader, data, filename, mime, *, before_send):
            if not before_send():
                return {"ok": False, "errmsg": "stale_reply_context"}
            sent_images.append((reader, data))
            return {"ok": True, "errcode": 0}

        self.pipeline.send_image_fn = send_image
        response = await self.post(latest, "reply", {"batch_seqs": self.membership(first, latest)},
                                   files=[("reply_image", ("reply.jpg", _JPEG, "image/jpeg"))])
        self.assertEqual(response.json()["result"], "replied")
        self.assertEqual(sent_images, [("reader", _JPEG)])
        self.assertEqual(self.sent, [])
        self.assertEqual(self.store.get_reader_reply_quota("library", "reader")["sent_in_window"], 1)
        self.assertEqual(self.ignored_flags(first, latest), [None, None])
        self.assertEqual(self.store.get_staff_case_with_messages(case_id), case_before)

    async def test_missing_membership_keeps_single_event_reply(self):
        first, latest = self.group()
        self.ignored_private_ticket(first, latest)
        response = await self.post(first, "reply", {"reply_text": "请稍等。"})
        self.assertEqual(response.json()["result"], "replied")
        self.assertEqual(self.sent, [("reader", "请稍等。")])
        self.assertEqual([row["trigger_ref_id"] for row in self.store.list_outbound_replies()], [first.seq])
        first_flag, latest_flag = self.ignored_flags(first, latest)
        self.assertIsNone(first_flag)
        self.assertIsNotNone(latest_flag)

    async def test_stale_invalid_and_foreign_membership_never_sends_or_transfers(self):
        first, latest = self.group()
        current = self.ingest("还有一个问题")
        other_reader = self.ingest(reader="other-reader")
        other_account = self.ingest(account="other-library")
        for anchor, members in (
            (latest, self.membership(first, latest)),  # Group grew after page load.
            (current, self.membership(first, current)),  # Omitted member.
            (other_reader, self.membership(first, other_reader)),
            (other_account, self.membership(first, other_account)),
            (latest, self.membership(latest, first)),
            (latest, self.membership(latest, latest)),
            (latest, str(latest.seq)),
            (latest, ""),
        ):
            with self.subTest(anchor=anchor.seq, members=members):
                response = await self.post(anchor, "reply", {"batch_seqs": members, "reply_text": "回复"})
                self.assertIn(response.json()["result"], ("invalid", "not-found"))
        stale = {"batch_seqs": self.membership(first, latest)}
        transfer = await self.post(latest, "transfer", {
            **stale, "expected_department": "circulation", "expected_version": "0", "target_department": "technology",
        })
        self.assertIn("result=not-found", transfer.headers["location"])
        escalate = await self.post(latest, "to-staff", stale)
        self.assertIn("result=not-found", escalate.headers["location"])
        self.assertIsNone(self.store.transfer_inbox_event(
            latest.seq, expected_department="circulation", target_department="technology", actor="staff",
            batch_seqs=(first.seq, latest.seq),
        ))
        self.assertIsNone(self.store.escalate_inbound_event_to_staff_case(
            latest.seq, expected_department="circulation", batch_seqs=(first.seq, latest.seq),
        ))
        self.assertEqual(self.sent, [])
        self.assertEqual(self.store.list_outbound_replies(), [])
        self.assertEqual(self.store.list_staff_cases(), [])

    async def test_group_reply_rechecks_membership_at_send_reservation(self):
        first, latest = self.group()
        record = self.store.record_outbound_reply

        def ingest_before_reservation(**kwargs):
            self.ingest("刚刚补充的消息")
            return record(**kwargs)

        with patch.object(self.store, "record_outbound_reply", side_effect=ingest_before_reservation):
            response = await self.post(latest, "reply", {
                "batch_seqs": self.membership(first, latest), "reply_text": "回复",
            })
        self.assertEqual(response.json()["result"], "not-found")
        self.assertEqual(self.sent, [])
        self.assertEqual(self.store.list_outbound_replies(), [])

    async def test_new_member_during_text_delivery_blocks_remaining_image_and_keeps_group_unanswered(self):
        first, latest = self.group()
        new_events = []
        sent_images = []

        def send_and_ingest(reader, text):
            new_events.append(self.ingest("再问一个问题", tick=0))
            return self.send(reader, text)

        def send_image(reader, data, filename, mime, *, before_send):
            if not before_send():
                return {"ok": False, "errmsg": "stale_reply_context"}
            sent_images.append((reader, data))
            return {"ok": True, "errcode": 0}

        self.pipeline.send_text_fn = send_and_ingest
        self.pipeline.send_image_fn = send_image
        response = await self.post(latest, "reply", {
            "batch_seqs": self.membership(first, latest), "reply_text": "回复",
        }, files=[("reply_image", ("reply.jpg", _JPEG, "image/jpeg"))])
        self.assertEqual(response.json()["result"], "partial-sent")
        self.assertEqual(self.sent, [("reader", "回复")])
        self.assertEqual(sent_images, [])
        self.assertEqual(new_events[0].batch.batch_id, first.batch.batch_id)
        self.assertEqual(len(self.store.list_outbound_replies()), 1)
        visible = self.store.list_librarian_inbox(inbox_filter="hide_replied", group_batches=True)
        self.assertEqual([(row["seq"], row["message_count"]) for row in visible], [(new_events[0].seq, 3)])

    async def test_group_transfer_creates_one_case_for_all_members(self):
        first, latest = self.group()
        form = {"batch_seqs": self.membership(first, latest), "expected_department": "circulation",
                "expected_version": "0", "target_department": "technology"}
        response = await self.post(latest, "transfer", form)
        self.assertIn("result=transferred", response.headers["location"])
        cases = self.store.list_staff_cases()
        self.assertEqual(len(cases), 1)
        case_id = cases[0]["case_id"]
        for event in (first, latest):
            target = self.store.get_inbox_event_target(event.seq)
            self.assertEqual(target["staff_case_id"], case_id)
            self.assertEqual(target["department"], "technology")
        case = self.store.get_staff_case_target(case_id)
        self.assertEqual(case["transfer_version"], 1)
        self.assertIn("设备有故障", case["latest_message"])
        self.assertIn("正在二楼自习区", case["latest_message"])
        replay = await self.post(latest, "transfer", form)
        self.assertNotIn("result=transferred", replay.headers.get("location", ""))
        self.assertEqual(self.store.get_staff_case_target(case_id), case)

    async def test_group_escalation_includes_later_link_message(self):
        first = self.ingest("这个页面打不开")
        latest = self.ingest("", msg_type="link", title="参考页面", url="https://example.test/help")
        self.assertEqual(first.batch.batch_id, latest.batch.batch_id)
        form = {"batch_seqs": self.membership(first, latest)}
        response = await self.post(latest, "to-staff", form)
        self.assertIn("result=inbox-to-staff", response.headers["location"])
        case_id = self.store.get_inbox_event_target(first.seq)["staff_case_id"]
        self.assertIsNotNone(case_id)
        self.assertEqual(self.store.get_inbox_event_target(latest.seq)["staff_case_id"], case_id)
        case = self.store.get_staff_case_target(case_id)
        self.assertIn("这个页面打不开", case["latest_message"])
        self.assertIn("https://example.test/help", case["latest_message"])
        self.assertEqual(len(self.store.list_staff_cases()), 1)
        duplicate = await self.post(latest, "to-staff", form)
        self.assertIn("result=inbox-already-staff", duplicate.headers["location"])
        self.assertEqual(len(self.store.list_staff_cases()), 1)

    async def test_mixed_ticket_links_reject_group_takeover_but_allow_reader_only_reply(self):
        first, latest = self.group()
        case1 = self.store.create_staff_case(account_id="library", reader_id="reader", summary="问题一", source_event_seq=first.seq)
        case2 = self.store.create_staff_case(account_id="library", reader_id="reader", summary="问题二", source_event_seq=latest.seq)
        before = [self.store.get_staff_case_with_messages(case.case_id) for case in (case1, case2)]
        members = {"batch_seqs": self.membership(first, latest)}
        transfer = await self.post(latest, "transfer", {
            **members, "expected_department": "circulation", "expected_version": "0", "target_department": "technology",
        })
        self.assertIn("result=not-found", transfer.headers["location"])
        escalate = await self.post(latest, "to-staff", members)
        self.assertIn("result=not-found", escalate.headers["location"])
        reply = await self.post(latest, "reply", {**members, "reply_text": "统一回复"})
        self.assertEqual(reply.json()["result"], "replied")
        self.assertEqual(self.sent, [("reader", "统一回复")])
        self.assertEqual([self.store.get_staff_case_with_messages(case.case_id) for case in (case1, case2)], before)

    async def test_escalation_cannot_bypass_emergency_restore_confirmation(self):
        first, latest = self.group()
        case = self.store.create_staff_case(
            account_id="library", reader_id="reader", summary="紧急情况",
            case_kind="emergency", source_batch_id=first.batch.batch_id, source_event_seq=first.seq,
        )
        version = next(row["ignore_version"] for row in self.store.dashboard_librarian_analytics()["open_emergency"]
                       if row["case_id"] == case.case_id)
        self.assertIsNotNone(self.store.ignore_staff_case(case.case_id, ignore_version=version))
        before = self.ignored_flags(first, latest)
        for data in ({"batch_seqs": self.membership(first, latest)}, {"view": "inbox"}):
            response = await self.post(latest, "to-staff", data)
            self.assertIn("result=not-found", response.headers["location"])
        self.assertEqual(self.store.get_staff_case_target(case.case_id)["status"], "ignored")
        self.assertEqual(self.ignored_flags(first, latest), before)

    async def test_shadow_send_accepts_draft_anchored_to_earlier_group_member(self):
        first = self.ingest()
        draft_id = self.store.record_outbound_reply(
            account_id="library", reader_id="reader", trigger_kind="tier2_short",
            trigger_ref_id=first.batch.batch_id, content="参考回复", delivery_mode="shadow", status="shadow",
        )
        latest = self.ingest("补充")
        case_id = self.ignored_private_ticket(first, latest)
        case_before = self.store.get_staff_case_with_messages(case_id)
        self.assertIsNone(self.store.get_inbox_shadow_reply_target(latest.seq, draft_id))
        form = {"batch_seqs": self.membership(first, latest)}
        action = f"shadow/{draft_id}/send"
        unconfirmed = await self.post(latest, action, form)
        self.assertIn("result=invalid", unconfirmed.headers["location"])
        response = await self.post(latest, action, {**form, "confirm": "yes"})
        self.assertIn("result=shadow-sent", response.headers["location"])
        repeated = await self.post(latest, action, {**form, "confirm": "yes"})
        self.assertIn("result=shadow-already-sent", repeated.headers["location"])
        self.assertEqual(self.sent, [("reader", "参考回复")])
        self.assertEqual([row["status"] for row in self.store.list_outbound_replies()], ["sent"])
        self.assertEqual(self.ignored_flags(first, latest), [None, None])
        self.assertEqual(self.store.get_staff_case_with_messages(case_id), case_before)

    async def test_shadow_claim_rejects_membership_change_before_transport(self):
        first, latest = self.group()
        draft_id = self.store.record_outbound_reply(
            account_id="library", reader_id="reader", trigger_kind="tier2_short",
            trigger_ref_id=first.batch.batch_id, content="参考回复", delivery_mode="shadow", status="shadow",
        )
        claim = self.store.claim_shadow_reply

        def ingest_before_claim(*args, **kwargs):
            self.ingest("刚刚补充的消息")
            return claim(*args, **kwargs)

        with patch.object(self.store, "claim_shadow_reply", side_effect=ingest_before_claim):
            response = await self.post(latest, f"shadow/{draft_id}/send", {
                "batch_seqs": self.membership(first, latest), "confirm": "yes",
            })
        self.assertIn("result=not-found", response.headers["location"])
        self.assertEqual(self.sent, [])
        self.assertEqual([row["status"] for row in self.store.list_outbound_replies()], ["shadow"])
