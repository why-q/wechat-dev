"""Synthetic route tests for department ownership and handoff."""

import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import FastAPI

from support_backend import SupportPipeline, SupportStore
from support_backend.auth import ALL_LIBRARIAN_PERMISSIONS, DEPARTMENT_LABELS
from support_backend.dashboard import create_dashboard_router
from support_backend.filters import FilterDecision


class DepartmentAuthorizationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = SupportStore(Path(self.tmp.name) / "support.sqlite")
        self.pipeline = SupportPipeline(self.store)
        self.department, self.other = [d for d in DEPARTMENT_LABELS if d != "circulation"][:2]
        for username, department in (("circulation_user", "circulation"), ("department_user", self.department), ("other_user", self.other), ("unassigned_user", None)):
            self.store.create_dashboard_user(
                username=username, password="password-123", display_name=username,
                role="librarian", permissions=ALL_LIBRARIAN_PERMISSIONS,
                department=department, is_active=True,
            )
        app = FastAPI()
        app.include_router(create_dashboard_router(admin_password="admin-password", public_origin="https://dashboard.example"))
        app.state.support_pipeline = self.pipeline
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://dashboard.example",
            headers={"origin": "https://dashboard.example"},
        )
        self.event = self.store.ingest_event(
            {"to_user": "library", "from_user": "reader-1", "msg_type": "text", "msg_id": "one", "content": "private-reader-one"},
            FilterDecision(category="question", reason="test", normalized_text="private-reader-one"),
        )
        self.case = self.store.create_campus_case(
            account_id="library", reader_id="reader-1", summary="private-reader-one",
            latest_message="private-reader-one", source_event_seq=self.event.seq,
        )
        self.assertIsNotNone(self.case)

    async def asyncTearDown(self):
        await self.client.aclose()
        self.store.close()
        self.tmp.cleanup()

    async def request(self, username, method, path, **kwargs):
        password = "admin-password" if username == "admin" else "password-123"
        return await self.client.request(method, path, auth=(username, password), **kwargs)

    async def transfer(self, username, target, reason=""):
        current = self.store.get_staff_case_target(self.case.case_id)
        return await self.request(username, "POST", f"/dashboard/librarian/cases/{self.case.case_id}/transfer", data={
            "target_department": target, "reason": reason, "expected_department": current["department"],
            "expected_version": str(current["transfer_version"]),
        })

    async def test_scoped_workbench_notifications_and_personal_pages(self):
        await self.transfer("circulation_user", self.department)
        assigned = await self.request("department_user", "GET", "/dashboard/librarian")
        self.assertEqual(assigned.status_code, 200)
        self.assertIn("private-reader-one", assigned.text)
        for username in ("circulation_user", "other_user", "unassigned_user"):
            response = await self.request(username, "GET", "/dashboard/librarian?view=cases")
            self.assertNotIn("private-reader-one", response.text)
        for username in ("circulation_user", "other_user", "unassigned_user", "department_user", "admin"):
            for path in ("/dashboard/librarian?view=inbox", "/dashboard/librarian/inbox-fragment", "/dashboard/librarian/lists-fragment?only=inbox"):
                response = await self.request(username, "GET", path)
                self.assertEqual(response.status_code, 200)
                self.assertIn("private-reader-one", response.text)
            history = (await self.request(username, "GET", f"/dashboard/librarian/inbox/{self.event.seq}/history")).json()
            self.assertEqual(history["case"] is not None, username in ("department_user", "admin"))
            poll = (await self.request(username, "GET", "/dashboard/notifications/poll?after_id=0&after_inbound_id=0")).json()
            self.assertEqual(bool(poll["items"]), username in ("department_user", "admin"))
            self.assertEqual(bool(poll["inbound_items"]), username in ("department_user", "admin"))
        self.assertEqual((await self.request("unassigned_user", "GET", "/dashboard/flow")).status_code, 200)
        self.assertEqual((await self.request("unassigned_user", "GET", "/dashboard/account/password")).status_code, 200)
        self.assertEqual((await self.request("unassigned_user", "GET", "/dashboard/staff-feedback")).status_code, 200)

    async def test_shared_inbox_status_keeps_closure_details_private(self):
        await self.transfer("circulation_user", self.department, "private-transfer")
        self.store.close_staff_case(self.case.case_id, resolution_note="private-note", closed_by="private-closer")
        label = f"{DEPARTMENT_LABELS[self.department]} · 已结案"
        for username in ("admin", "department_user", "circulation_user", "unassigned_user"):
            page = await self.request(username, "GET", "/dashboard/librarian?view=inbox")
            self.assertIn(label, page.text)
            response = await self.request(username, "GET", f"/dashboard/librarian/inbox/{self.event.seq}/history")
            history = response.json()
            self.assertEqual(history["case_badge"], {"status_label": label, "status_tone": "muted"})
            if username in ("admin", "department_user"):
                self.assertEqual(history["case"]["resolution_note"], "private-note")
            else:
                self.assertIsNone(history["case"])
                self.assertNotIn("工单 #", history["topic_label"])
                for private in ("private-closer", "private-note", "private-transfer"):
                    self.assertNotIn(private, response.text)
                    self.assertNotIn(private, page.text)

    async def test_handoff_requires_owner_and_return_reason(self):
        initial = self.store.get_staff_case_target(self.case.case_id)["status"]
        await self.transfer("circulation_user", self.department)
        self.assertEqual(self.store.get_staff_case_target(self.case.case_id)["department"], self.department)
        await self.transfer("department_user", self.other, "wrong department")
        await self.transfer("department_user", "circulation")
        await self.transfer("other_user", "circulation", "wrong owner")
        self.assertEqual(self.store.get_staff_case_target(self.case.case_id)["department"], self.department)
        result = await self.transfer("department_user", "circulation", "需要流通核实")
        self.assertIn("transferred", result.headers["location"])
        target = self.store.get_staff_case_target(self.case.case_id)
        self.assertEqual(target["department"], "circulation")
        self.assertEqual(target["status"], initial)
        stale = await self.request("circulation_user", "POST", f"/dashboard/librarian/cases/{self.case.case_id}/transfer", data={
            "target_department": self.other, "expected_department": "circulation", "expected_version": "0",
        })
        self.assertIn("not-found", stale.headers["location"])
        self.assertEqual(self.store.get_staff_case_target(self.case.case_id)["department"], "circulation")
        admin = await self.request("admin", "POST", f"/dashboard/librarian/cases/{self.case.case_id}/transfer", data={
            "target_department": self.other, "expected_department": "circulation",
            "expected_version": str(self.store.get_staff_case_target(self.case.case_id)["transfer_version"]),
        })
        self.assertIn("transferred", admin.headers["location"])
        self.assertEqual(self.store.get_staff_case_target(self.case.case_id)["department"], self.other)

    async def test_unassigned_reply_and_feedback_do_not_mutate_transferred_case(self):
        await self.transfer("circulation_user", self.department)
        case_before = self.store.get_staff_case_with_messages(self.case.case_id)
        sent = []
        self.pipeline.send_text_fn = lambda reader, text: sent.append((reader, text)) or {"ok": True, "errcode": 0}
        path = f"/dashboard/librarian/inbox/{self.event.seq}"
        result = await self.request("unassigned_user", "POST", f"{path}/reply", data={"reply_text": "synthetic shared reply"}, headers={"accept": "application/json"})
        self.assertEqual(result.json()["result"], "replied")
        self.assertEqual(sent, [("reader-1", "synthetic shared reply")])
        history = await self.request("department_user", "GET", f"{path}/history")
        self.assertIn("synthetic shared reply", history.text)
        for action in ("ignore", "restore", "to-staff"):
            result = await self.request("unassigned_user", "POST", f"{path}/{action}", data={"view": "inbox"})
            self.assertEqual(result.status_code, 404, action)
        result = await self.request("unassigned_user", "POST", f"{path}/to-feedback", data={"view": "inbox"})
        self.assertIn("result=inbox-to-feedback", result.headers["location"])
        for url in ("/dashboard/librarian?view=feedback", "/dashboard/feedback/export"):
            feedback = await self.request("other_user", "GET", url)
            self.assertEqual(feedback.status_code, 200)
            self.assertIn("private-reader-one", feedback.text)
        self.assertEqual(self.store.get_staff_case_with_messages(self.case.case_id), case_before)

    async def test_case_notes_follow_owner_in_shared_history(self):
        await self.transfer("circulation_user", self.department)
        self.store.close_staff_case(self.case.case_id, resolution_note="internal resolution", closed_by="department_user")
        path = f"/dashboard/librarian/inbox/{self.event.seq}/history"
        for username in ("other_user", "unassigned_user", "circulation_user", "department_user", "admin"):
            response = await self.request(username, "GET", path)
            self.assertEqual(response.status_code, 200)
            self.assertIn("private-reader-one", response.text)
            self.assertEqual("internal resolution" in response.text, username in ("department_user", "admin"))

    async def test_unsent_case_replies_are_private_in_shared_history(self):
        await self.transfer("circulation_user", self.department)
        image = bytes.fromhex("47494638396101000100800000ffffff00000021f90401000000002c00000000010001000002024401003b")
        stored = self.store.media_store.save_bytes(image)
        failed_attachment = self.store.create_outbound_image_attachment(
            account_id="library", reader_id="reader-1",
            mime_type=stored.mime_type, byte_size=stored.byte_size,
            storage_name=stored.storage_name, sha256=stored.sha256,
        )
        inbox_attachment = self.store.create_outbound_image_attachment(
            account_id="library", reader_id="reader-1", mime_type=stored.mime_type,
            byte_size=stored.byte_size, storage_name=stored.storage_name, sha256=stored.sha256,
        )
        private_replies = {f"case reply {status}": status for status in ("failed", "sending", "unknown")}
        inbox_replies = {"inbox reply sent": "sent", "inbox reply failed": "failed"}
        for kind, ref_id, operator, replies in (
            ("staff_case_reply", self.case.case_id, "department_user",
             {"case reply sent": "sent", "case reply shadow": "shadow", **private_replies}),
            ("staff_dashboard_reply", self.event.seq, "unassigned_user", inbox_replies),
        ):
            for content, status in replies.items():
                self.store.record_outbound_reply(
                    account_id="library", reader_id="reader-1", trigger_kind=kind,
                    trigger_ref_id=ref_id, content=content, delivery_mode="direct_https",
                    status=status, operator_username=operator,
                    attachment_id=(
                        failed_attachment if content == "case reply failed"
                        else inbox_attachment if content == "inbox reply failed" else None
                    ),
                )

        shared_replies = {"case reply sent": "sent", **inbox_replies}
        path = f"/dashboard/librarian/inbox/{self.event.seq}/history"
        for username in ("other_user", "unassigned_user", "circulation_user", "department_user", "admin"):
            with self.subTest(username=username):
                response = await self.request(username, "GET", path)
                self.assertEqual(response.status_code, 200)
                expected = shared_replies
                if username in ("department_user", "admin"):
                    expected = {**expected, **private_replies}
                staff_items = [item for item in response.json()["items"] if item["role"] == "staff"]
                self.assertEqual({item["content"]: item["status"] for item in staff_items}, expected)
                failed_item = next((item for item in staff_items if item["content"] == "case reply failed"), None)
                self.assertEqual(
                    failed_item["attachment"]["attachment_id"] if failed_item else None,
                    failed_attachment if username in ("department_user", "admin") else None,
                )
                media = await self.request(username, "GET", f"/dashboard/media/{failed_attachment}")
                if username in ("department_user", "admin"):
                    self.assertEqual(media.content, image)
                else:
                    self.assertEqual(media.status_code, 404)
                inbox_media = await self.request(username, "GET", f"/dashboard/media/{inbox_attachment}")
                self.assertEqual(inbox_media.content, image)

    async def test_unattached_inbox_transfer_creates_one_case(self):
        event = self.store.ingest_event(
            {"to_user": "library", "from_user": "reader-2", "msg_type": "text", "msg_id": "two", "content": "unattached message"},
            FilterDecision(category="question", reason="test", normalized_text="unattached message"),
        )
        path = f"/dashboard/librarian/inbox/{event.seq}/transfer"
        result = await self.request("circulation_user", "POST", path, data={
            "target_department": self.department, "expected_department": "circulation", "expected_version": "0",
        })
        self.assertIn("transferred", result.headers["location"])
        linked = self.store.get_inbox_event_target(event.seq)["staff_case_id"]
        self.assertIsNotNone(linked)
        self.assertEqual(self.store.get_staff_case_target(linked)["department"], self.department)
        await self.request("circulation_user", "POST", path, data={
            "target_department": self.other, "expected_department": "circulation", "expected_version": "0",
        })
        self.assertEqual(self.store.get_inbox_event_target(event.seq)["staff_case_id"], linked)
        self.assertEqual(self.store.get_staff_case_target(linked)["department"], self.department)

    async def test_reply_notice_tracks_pending_campus_for_case_and_inbox(self):
        with patch.object(self.pipeline, "send_text_fn", return_value={"ok": True, "errcode": 0}):
            reply = await self.request(
                "circulation_user", "POST", f"/dashboard/librarian/cases/{self.case.case_id}/reply",
                data={"reply_text": "synthetic reply"}, headers={"accept": "application/json"},
            )
            self.assertEqual(reply.status_code, 200)
            self.assertTrue(reply.json()["ok"])
            self.assertIn("仍待校区确认", reply.json()["message"])
            self.assertEqual(self.store.get_staff_case_target(self.case.case_id)["status"], "open")
            inbox_reply = await self.request(
                "circulation_user", "POST", f"/dashboard/librarian/inbox/{self.event.seq}/reply",
                data={"reply_text": "another synthetic reply"},
            )
            self.assertIn("result=replied-campus-pending", inbox_reply.headers["location"])
            page = await self.request("circulation_user", "GET", inbox_reply.headers["location"])
            self.assertIn("仍待校区确认", page.text)
            self.store.ingest_event(
                {"to_user": "library", "from_user": "reader-1", "msg_type": "text", "msg_id": "campus-answer", "content": "东海岸"},
                FilterDecision(category="question", reason="test", normalized_text="东海岸"),
            )
            resolved = await self.request(
                "circulation_user", "POST", f"/dashboard/librarian/cases/{self.case.case_id}/reply",
                data={"reply_text": "confirmed"}, headers={"accept": "application/json"},
            )
            self.assertEqual(resolved.json()["result"], "replied")
            self.assertEqual(self.store.get_staff_case_target(self.case.case_id)["status"], "replied")

    async def test_unconfirmed_reply_keeps_case_open_and_requests_manual_check(self):
        for target in (f"cases/{self.case.case_id}", f"inbox/{self.event.seq}"):
            with self.subTest(target=target), patch.object(self.pipeline, "send_text_fn", side_effect=TimeoutError) as send:
                response = await self.request(
                    "circulation_user", "POST", f"/dashboard/librarian/{target}/reply",
                    data={"reply_text": "正在确认"}, headers={"accept": "application/json"},
                )
                self.assertEqual(response.status_code, 502)
                self.assertEqual(response.json()["result"], "send-unknown")
                self.assertIn("核对微信", response.json()["message"])
                self.assertEqual(self.store.get_staff_case_target(self.case.case_id)["status"], "open")
                self.assertEqual(self.store.list_outbound_replies(limit=1)[0]["status"], "unknown")
                send.assert_called_once()

    async def test_account_department_change_revokes_existing_session(self):
        response = await self.client.post("/dashboard/login", data={"username": "unassigned_user", "password": "password-123"})
        self.assertEqual(response.status_code, 303)
        self.assertIn("private-reader-one", (await self.client.get("/dashboard/librarian?view=inbox")).text)
        self.assertNotIn("private-reader-one", (await self.client.get("/dashboard/librarian?view=cases")).text)
        page = await self.request("admin", "GET", "/dashboard/admin/users")
        self.assertIn("采编部", page.text)
        result = await self.request("admin", "POST", "/dashboard/admin/users/unassigned_user/update", data={
            "role": "librarian", "department": "circulation", "is_active": "1",
            "perm": list(ALL_LIBRARIAN_PERMISSIONS),
        })
        self.assertIn("updated", result.headers["location"])
        self.assertEqual((await self.client.get("/dashboard/librarian")).status_code, 401)
        await self.client.post("/dashboard/login", data={"username": "unassigned_user", "password": "password-123"})
        self.assertIn("private-reader-one", (await self.client.get("/dashboard/librarian")).text)
        await self.request("admin", "POST", "/dashboard/admin/users/unassigned_user/update", data={
            "role": "librarian", "department": "", "is_active": "1",
            "perm": list(ALL_LIBRARIAN_PERMISSIONS),
        })
        self.assertEqual((await self.client.get("/dashboard/librarian")).status_code, 401)
        await self.client.post("/dashboard/login", data={"username": "unassigned_user", "password": "password-123"})
        self.assertIn("private-reader-one", (await self.client.get("/dashboard/librarian?view=inbox")).text)
        self.assertNotIn("private-reader-one", (await self.client.get("/dashboard/librarian?view=cases")).text)

    async def test_attachment_access_follows_current_owner(self):
        image = b"GIF89a\x01\x00\x01\x00\x80\x00\x00\xff\xff\xff\x00\x00\x00!\xf9\x04\x01\x00\x00\x00\x00,\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02D\x01\x00;"
        stored = self.store.media_store.save_bytes(image)
        attachment = self.store.create_outbound_image_attachment(
            account_id="library", reader_id="reader-1", case_id=self.case.case_id,
            mime_type=stored.mime_type, byte_size=stored.byte_size,
            storage_name=stored.storage_name, sha256=stored.sha256,
        )
        path = f"/dashboard/media/{attachment}"
        before = await self.request("circulation_user", "GET", path)
        self.assertEqual(before.status_code, 200)
        self.assertIn("no-store", before.headers["cache-control"])
        self.assertEqual((await self.request("department_user", "GET", path)).status_code, 404)
        await self.transfer("circulation_user", self.department)
        self.assertEqual((await self.request("circulation_user", "GET", path)).status_code, 404)
        self.assertEqual((await self.request("department_user", "GET", path)).content, image)
        self.assertEqual((await self.request("unassigned_user", "GET", path)).status_code, 404)

        self.store.record_outbound_reply(
            account_id="library", reader_id="reader-1", trigger_kind="staff_case_reply",
            trigger_ref_id=self.case.case_id, content="[图片回复]", msg_type="image",
            delivery_mode="direct_https", status="sent", attachment_id=attachment,
        )
        for username in ("circulation_user", "department_user", "unassigned_user"):
            self.assertEqual((await self.request(username, "GET", path)).content, image)

    async def test_case_owner_can_create_preset_draft_but_global_history_is_private(self):
        self.store.mark_staff_case_replied(self.case.case_id, "synthetic staff reply", operator_username="circulation_user")
        await self.transfer("circulation_user", self.department)
        path = f"/dashboard/librarian/cases/{self.case.case_id}/draft-preset"
        with patch("support_backend.dashboard.generate_preset_proposal") as generate:
            generate.return_value.mode = "create"
            generate.return_value.target_preset_id = ""
            generate.return_value.preset_id = "synthetic_draft"
            generate.return_value.title = "Synthetic"
            generate.return_value.aliases = ()
            generate.return_value.applicability = "Synthetic"
            generate.return_value.body = "Synthetic"
            generate.return_value.note = ""
            denied = await self.request("other_user", "POST", path, data={"view": "cases"})
            self.assertIn("not-found", denied.headers["location"])
            allowed = await self.request("department_user", "POST", path, data={"view": "cases"})
            self.assertIn("draft-created", allowed.headers["location"])
        self.assertEqual(len(self.store.list_preset_drafts(status="draft")), 1)
        self.assertEqual((await self.request("department_user", "GET", "/dashboard/presets?tab=draft")).status_code, 403)
        self.assertEqual((await self.request("department_user", "GET", "/dashboard/presets?tab=active")).status_code, 200)

    async def test_transfer_waits_for_inflight_reply(self):
        started = asyncio.Event()
        release = asyncio.Event()

        async def send(**kwargs):
            started.set()
            await release.wait()
            return {"ok": True}

        with patch.object(self.pipeline, "deliver_staff_reply", new=AsyncMock(side_effect=send)):
            reply = asyncio.create_task(self.request("circulation_user", "POST", f"/dashboard/librarian/cases/{self.case.case_id}/reply", data={"reply_text": "synthetic reply"}))
            await asyncio.wait_for(started.wait(), 5)
            transfer = asyncio.create_task(self.transfer("circulation_user", self.department))
            await asyncio.sleep(0.1)
            self.assertFalse(transfer.done())
            release.set()
            await asyncio.wait_for(reply, 5)
            result = await asyncio.wait_for(transfer, 5)
        self.assertIn("transferred", result.headers["location"])
        self.assertEqual(self.store.get_staff_case_target(self.case.case_id)["department"], self.department)
