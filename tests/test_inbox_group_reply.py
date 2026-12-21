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

    async def compose_snapshot(self, event):
        response = await self.client.get(f"/dashboard/librarian/inbox/{event.seq}/history?scope=session")
        self.assertEqual(response.status_code, 200)
        return response.json()["reply"]["reader_event_snapshot"]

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

    async def test_only_reply_accepts_complete_original_membership_after_a_batch_grows(self):
        first, latest = self.group()
        current = self.ingest("还有一个问题")
        other_reader = self.ingest(reader="other-reader")
        other_account = self.ingest(account="other-library")
        for anchor, members in (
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

        reply = await self.post(latest, "reply", {**stale, "reply_text": "回复"})
        self.assertEqual(reply.json()["result"], "replied")
        self.assertEqual(self.sent, [("reader", "回复")])
        row = next(row for row in self.store.list_librarian_inbox(group_sessions=True) if row["seq"] == current.seq)
        self.assertEqual([(msg["seq"], msg["staff_replied"]) for msg in row["messages"]], [
            (first.seq, True), (latest.seq, True), (current.seq, False),
        ])

    async def test_group_reply_accepts_compose_snapshot_without_clearing_new_members(self):
        first, latest = self.group()
        boundary = await self.compose_snapshot(latest)
        appended = self.ingest("馆员编辑时补充的消息", tick=0)
        other = self.ingest("另一位读者的问题", reader="other-reader")
        record = self.store.record_outbound_reply
        for target, members, snapshot in (
            (latest, self.membership(first, latest), other.seq),
            (appended, self.membership(first, appended), appended.seq),
        ):
            response = await self.post(target, "reply", {
                "batch_seqs": members, "reader_event_snapshot": str(snapshot), "reply_text": "回复",
            })
            self.assertEqual(response.json()["result"], "not-found")
        self.assertEqual(self.sent, [])

        admitted = []

        def ingest_before_reservation(**kwargs):
            admitted.append(self.ingest("刚刚补充的消息", tick=0))
            return record(**kwargs)

        with patch.object(self.store, "record_outbound_reply", side_effect=ingest_before_reservation):
            response = await self.post(latest, "reply", {
                "batch_seqs": self.membership(first, latest), "reply_text": "回复",
                "reader_event_snapshot": boundary,
            })
        self.assertEqual(response.json()["result"], "replied")
        self.assertEqual(self.sent, [("reader", "回复")])
        rows = self.store.list_librarian_inbox(group_sessions=True, inbox_filter="hide_replied")
        row = next(row for row in rows if row["seq"] == admitted[0].seq)
        self.assertEqual([(item["seq"], item["staff_replied"]) for item in row["messages"]], [
            (first.seq, True), (latest.seq, True), (appended.seq, False), (admitted[0].seq, False),
        ])

    async def test_new_member_during_text_delivery_does_not_block_image_or_clear_new_work(self):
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
        self.assertEqual(response.json()["result"], "replied")
        self.assertEqual(self.sent, [("reader", "回复")])
        self.assertEqual(sent_images, [("reader", _JPEG)])
        self.assertEqual(new_events[0].batch.batch_id, first.batch.batch_id)
        self.assertEqual(len(self.store.list_outbound_replies()), 2)
        [session] = self.store.list_librarian_inbox(inbox_filter="hide_replied", group_sessions=True)
        self.assertEqual([(msg["seq"], msg["staff_replied"]) for msg in session["messages"]], [
            (first.seq, True), (latest.seq, True), (new_events[0].seq, False),
        ])

    async def test_singleton_compose_snapshot_covers_only_seen_session_messages_and_never_updates_tickets(self):
        first = self.ingest("借书证怎么补办？")
        self.store.flush_batch(first.batch.batch_id)
        case = self.store.create_staff_case(
            account_id="library", reader_id="reader", summary="借书证问题", source_event_seq=first.seq,
        )
        before = self.store.get_staff_case_with_messages(case.case_id)
        visible = self.ingest("请问周末可以来吗？")
        boundary = await self.compose_snapshot(first)
        self.assertEqual(boundary, str(visible.seq))
        self.store.flush_batch(visible.batch.batch_id)
        unseen = self.ingest("需要预约吗？", tick=0)

        sent = await self.post(first, "reply", {"reader_event_snapshot": boundary, "reply_text": "周末有工作人员。"})
        self.assertEqual(sent.json()["result"], "replied")
        self.assertEqual(self.sent, [("reader", "周末有工作人员。")])
        self.assertEqual(self.store.get_staff_case_with_messages(case.case_id), before)
        [row] = self.store.list_librarian_inbox(group_sessions=True, inbox_filter="hide_replied")
        self.assertEqual(row["seq"], unseen.seq)
        self.assertFalse(row["staff_replied"])
        self.assertEqual([(batch["seq"], batch["staff_replied"]) for batch in row["previous_batches"]], [
            (first.seq, True), (visible.seq, True),
        ])

    async def test_legacy_case_form_must_refresh_before_replying_to_a_new_followup(self):
        first = self.ingest("校园卡无法进馆")
        case = self.store.create_staff_case(
            account_id="library", reader_id="reader", summary="进馆问题", source_event_seq=first.seq,
        )
        latest = self.ingest("现在还在门口")
        self.store.append_followup_to_staff_case(case.case_id, merged_text="现在还在门口", source_event_seq=latest.seq)
        url = f"/dashboard/librarian/cases/{case.case_id}/reply"
        data = {"reply_text": "请到服务台。"}
        before = self.store.get_staff_case_with_messages(case.case_id)
        response = await self.client.post(url, data=data, headers={"accept": "application/json"})
        self.assertEqual(response.status_code, 409)
        self.assertIn("刷新页面", response.json()["message"])
        redirect = await self.client.post(url, data=data)
        self.assertEqual(redirect.status_code, 303)
        self.assertIn("result=reply-stale", redirect.headers["location"])
        self.assertEqual(self.sent, [])
        self.assertEqual(self.store.get_staff_case_with_messages(case.case_id), before)
        self.assertEqual(self.store.get_reader_reply_quota("library", "reader")["sent_in_window"], 0)
        [row] = self.store.list_librarian_inbox(group_sessions=True, inbox_filter="hide_replied")
        self.assertEqual(row["seq"], latest.seq)

        data["reader_event_snapshot"] = await self.compose_snapshot(first)
        sent = await self.client.post(url, data=data, headers={"accept": "application/json"})
        self.assertEqual(sent.json()["result"], "replied")
        self.assertEqual(self.sent, [("reader", "请到服务台。")])
        self.assertEqual(self.store.list_librarian_inbox(group_sessions=True, inbox_filter="hide_replied"), [])

    async def test_case_only_snapshot_zero_does_not_cover_first_unseen_message(self):
        case = self.store.create_staff_case(account_id="library", reader_id="reader", summary="进馆问题")
        latest = self.ingest("正在闸机旁边等")
        self.store.append_followup_to_staff_case(case.case_id, merged_text="正在闸机旁边等", source_event_seq=latest.seq)
        response = await self.client.post(
            f"/dashboard/librarian/cases/{case.case_id}/reply",
            data={"reader_event_snapshot": "0", "reply_text": "请出示校园卡。"}, headers={"accept": "application/json"},
        )
        self.assertEqual(response.json()["result"], "reply-sent-followup")
        self.assertEqual(self.sent, [("reader", "请出示校园卡。")])
        [row] = self.store.list_librarian_inbox(group_sessions=True, inbox_filter="hide_replied")
        self.assertEqual(row["seq"], latest.seq)

    async def test_case_reply_covers_seen_messages_but_updates_only_its_ticket(self):
        first = self.ingest("借书证问题")
        self.store.flush_batch(first.batch.batch_id)
        visible = self.ingest("校园网问题")
        self.store.flush_batch(visible.batch.batch_id)
        case, other = [self.store.create_staff_case(
            account_id="library", reader_id="reader", summary="人工处理", source_event_seq=event.seq,
        ) for event in (first, visible)]
        other_before = self.store.get_staff_case_with_messages(other.case_id)
        boundary = await self.compose_snapshot(first)
        followup = self.ingest("原工单的新追问", tick=0)
        self.store.append_followup_to_staff_case(case.case_id, merged_text="原工单的新追问", source_event_seq=followup.seq)
        response = await self.client.post(
            f"/dashboard/librarian/cases/{case.case_id}/reply",
            data={"reader_event_snapshot": boundary, "reply_text": "旧工单答复"}, headers={"accept": "application/json"},
        )
        self.assertEqual(response.json()["result"], "reply-sent-followup")
        self.assertEqual(self.sent, [("reader", "旧工单答复")])
        [row] = self.store.list_librarian_inbox(group_sessions=True, inbox_filter="hide_replied")
        self.assertEqual(row["seq"], followup.seq)
        self.assertEqual([(batch["seq"], batch["staff_replied"]) for batch in row["previous_batches"]], [
            (first.seq, True), (visible.seq, True),
        ])
        self.assertEqual(self.store.get_staff_case_with_messages(other.case_id), other_before)
        case_after = self.store.get_staff_case_with_messages(case.case_id)
        self.assertEqual(case_after["status"], "open")
        self.assertEqual([msg["content"] for msg in case_after["messages"] if msg["sender_role"] == "staff"], ["旧工单答复"])
        self.assertEqual(row["staff_replies"], [])

        fresh = await self.client.post(
            f"/dashboard/librarian/cases/{case.case_id}/reply",
            data={"reader_event_snapshot": await self.compose_snapshot(followup), "reply_text": "追问答复"},
            headers={"accept": "application/json"},
        )
        self.assertEqual(fresh.json()["result"], "replied")
        self.assertEqual(self.store.get_staff_case_target(case.case_id)["status"], "replied")
        self.assertEqual(self.store.get_staff_case_with_messages(other.case_id), other_before)
        self.assertEqual(self.store.list_librarian_inbox(group_sessions=True, inbox_filter="hide_replied"), [])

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

    async def test_shadow_send_rejects_draft_for_earlier_same_tick_member(self):
        first = self.ingest()
        draft_id = self.store.record_outbound_reply(
            account_id="library", reader_id="reader", trigger_kind="tier2_short",
            trigger_ref_id=first.batch.batch_id, content="参考回复", delivery_mode="shadow", status="shadow",
        )
        latest = self.ingest("补充", tick=0)
        case_id = self.ignored_private_ticket(first, latest)
        case_before = self.store.get_staff_case_with_messages(case_id)
        self.assertIsNone(self.store.get_inbox_shadow_reply_target(latest.seq, draft_id))
        form = {"batch_seqs": self.membership(first, latest)}
        action = f"shadow/{draft_id}/send"
        unconfirmed = await self.post(latest, action, form)
        self.assertIn("result=invalid", unconfirmed.headers["location"])
        response = await self.post(latest, action, {**form, "confirm": "yes"})
        self.assertIn("result=shadow-stale", response.headers["location"])
        self.assertEqual(self.sent, [])
        self.assertEqual([row["status"] for row in self.store.list_outbound_replies()], ["shadow"])
        self.assertTrue(all(flag is not None for flag in self.ignored_flags(first, latest)))
        self.assertEqual(self.store.get_staff_case_with_messages(case_id), case_before)

    async def test_singleton_shadow_claim_rejects_new_consultation_in_separate_batch(self):
        first = self.ingest()
        self.store.flush_batch(first.batch.batch_id)
        draft_id = self.store.record_outbound_reply(
            account_id="library", reader_id="reader", trigger_kind="tier2_short", outbox_event_seq=first.seq,
            trigger_ref_id=first.batch.batch_id, content="参考回复", delivery_mode="shadow", status="shadow",
        )
        claim = self.store.claim_shadow_reply

        def ingest_before_claim(*args, **kwargs):
            new = self.ingest("还有一个问题", tick=0)
            self.assertNotEqual(new.batch.batch_id, first.batch.batch_id)
            return claim(*args, **kwargs)

        with patch.object(self.store, "claim_shadow_reply", side_effect=ingest_before_claim):
            response = await self.post(first, f"shadow/{draft_id}/send", {"confirm": "yes"})
        self.assertIn("result=shadow-stale", response.headers["location"])
        self.assertEqual(self.sent, [])
        self.assertEqual([row["status"] for row in self.store.list_outbound_replies()], ["shadow"])

    async def test_shadow_claim_rejects_answer_already_covered_by_staff(self):
        first = self.ingest()
        draft_id = self.store.record_outbound_reply(
            account_id="library", reader_id="reader", trigger_kind="tier2_short", outbox_event_seq=first.seq,
            trigger_ref_id=first.batch.batch_id, content="参考回复", delivery_mode="shadow", status="shadow",
        )
        self.store.record_outbound_reply(
            account_id="library", reader_id="reader", trigger_kind="staff_dashboard_reply",
            trigger_ref_id=first.seq, content="馆员已答复。", delivery_mode="direct_https", status="sent",
        )
        response = await self.post(first, f"shadow/{draft_id}/send", {"confirm": "yes"})
        self.assertIn("result=shadow-stale", response.headers["location"])
        self.assertEqual(self.sent, [])
        self.assertEqual(self.store.get_reader_reply_quota("library", "reader")["sent_in_window"], 1)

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
