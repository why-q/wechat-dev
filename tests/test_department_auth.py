"""Synthetic route tests for department ownership and handoff."""

import asyncio
from contextlib import asynccontextmanager
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import FastAPI

from support_backend import PresetCatalog, SupportPipeline, SupportStore
from support_backend.auth import ALL_LIBRARIAN_PERMISSIONS, DEPARTMENT_LABELS
from support_backend.dashboard import create_dashboard_router
from support_backend.filters import FilterDecision


class DepartmentAuthorizationTests(unittest.IsolatedAsyncioTestCase):
    inbox_users = ("other_user", "unassigned_user", "circulation_user", "department_user", "admin")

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
        self.app = FastAPI()
        self.app.include_router(create_dashboard_router(admin_password="admin-password", public_origin="https://dashboard.example"))
        self.app.state.support_pipeline = self.pipeline
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app), base_url="https://dashboard.example",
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
        await self.transfer("department_user", "circulation", "private-return")
        await self.transfer("circulation_user", self.department, "private-reassign")
        self.store.append_staff_case_reply(self.case.case_id, "private-processing-record", operator_username="department_user")
        self.store.close_staff_case(self.case.case_id, resolution_note="private-note", closed_by="private-closer")
        label = f"{DEPARTMENT_LABELS[self.department]} · 已结案"
        private = ("private-closer", "private-note", "private-transfer", "private-return", "private-reassign", "private-processing-record")
        for username in ("admin", "department_user", "circulation_user", "other_user", "unassigned_user"):
            inbox = await self.request(username, "GET", "/dashboard/librarian?view=inbox")
            response = await self.request(username, "GET", f"/dashboard/librarian/inbox/{self.event.seq}/history")
            self.assertEqual(response.status_code, 200)
            self.assertIn("private-reader-one", response.text)
            history = response.json()
            self.assertEqual(inbox.status_code, 200)
            self.assertIn(label, inbox.text)
            self.assertIn("private-reader-one", inbox.text)
            self.assertEqual(history["case_badge"], {"status_label": label, "status_tone": "muted"})
            is_owner = username in ("admin", "department_user")
            self.assertEqual(history["case"] is not None, is_owner)
            case_page = await self.request(username, "GET", f"/dashboard/librarian?view=cases&show=all&focus_case={self.case.case_id}")
            if is_owner:
                self.assertEqual(history["case"]["resolution_note"], "private-note")
                self.assertIn("private-processing-record", response.text)
                self.assertTrue(all(value in case_page.text for value in private[:-1]))
            else:
                self.assertNotIn("工单 #", history["topic_label"])
                text = response.text + inbox.text + case_page.text
                self.assertFalse(any(value in text for value in private))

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
        self.assertIn("result=not-found", result.headers["location"])
        self.assertNotIn(self.event.seq, [item["event_seq"] for item in self.store.list_feedbacks()])
        for url in ("/dashboard/librarian?view=feedback", "/dashboard/feedback/export"):
            feedback = await self.request("other_user", "GET", url)
            self.assertEqual(feedback.status_code, 200)
            self.assertNotIn("private-reader-one", feedback.text)
        self.assertEqual(self.store.get_staff_case_with_messages(self.case.case_id), case_before)

    def record_inbox_reply_matrix(self):
        image = bytes.fromhex("47494638396101000100800000ffffff00000021f90401000000002c00000000010001000002024401003b")
        stored = self.store.media_store.save_bytes(image)
        shared_replies = {}
        private_replies = {}
        case_id = self.case.case_id
        seq = self.event.seq
        ticket_statuses = ("failed", "sending", "unknown", "sent")
        for label, kind, ref_id, outbox_case_id, statuses in (
            ("direct ticket", "staff_case_reply", case_id, None, (*ticket_statuses, "shadow")),
            ("outbox ticket", "staff_case_reply", case_id, case_id, ("failed",)),
            ("linked dashboard", "staff_dashboard_reply", seq, case_id, ticket_statuses),
            ("ordinary inbox", "staff_dashboard_reply", seq, None, ("failed", "sent")),
        ):
            is_ticket_reply = kind == "staff_case_reply" or outbox_case_id is not None
            for status in statuses:
                content = f"{label} reply {status}"
                attachment_id = None
                if status in ("failed", "sent"):
                    # Exercise the outbox link without relying on a case ID on the attachment.
                    attachment_id = self.store.create_outbound_image_attachment(
                        account_id="library", reader_id="reader-1", mime_type=stored.mime_type,
                        byte_size=stored.byte_size, storage_name=stored.storage_name, sha256=stored.sha256,
                    )
                self.store.record_outbound_reply(
                    account_id="library", reader_id="reader-1", trigger_kind=kind,
                    trigger_ref_id=ref_id, content=content, delivery_mode="direct_https",
                    status=status, operator_username="circulation_user" if is_ticket_reply else "unassigned_user",
                    attachment_id=attachment_id, msg_type="image" if attachment_id else "text",
                    outbox_case_id=outbox_case_id,
                    outbox_expected_department="circulation" if outbox_case_id is not None else None,
                )
                if status != "shadow":
                    replies = private_replies if is_ticket_reply and status != "sent" else shared_replies
                    replies[content] = (status, attachment_id)
        return shared_replies, private_replies, image

    async def transfer_inbox_reply_case(self):
        response = await self.transfer("circulation_user", self.department)
        self.assertIn("result=transferred", response.headers["location"])

    def assert_inbox_reply_log(self, html, shared_replies, private_replies, can_view_private):
        self.assertIn("private-reader-one", html)
        for content in shared_replies:
            self.assertTrue(content in html, content)
        for content in private_replies:
            self.assertEqual(content in html, can_view_private, content)

    async def assert_inbox_reply_history(self, username, expected):
        path = f"/dashboard/librarian/inbox/{self.event.seq}/history"
        response = await self.request(username, "GET", path)
        self.assertEqual(response.status_code, 200)
        self.assertIn("private-reader-one", response.text)
        actual = {
            item["content"]: (item["status"], item["attachment"]["attachment_id"] if item["attachment"] else None)
            for item in response.json()["items"] if item["role"] == "staff"
        }
        self.assertEqual(actual, expected)

    async def test_shared_inbox_filters_unsent_ticket_replies(self):
        shared, private, _ = self.record_inbox_reply_matrix()
        await self.transfer_inbox_reply_case()
        for username in self.inbox_users:
            with self.subTest(username=username):
                response = await self.request(username, "GET", "/dashboard/librarian?view=inbox")
                self.assertEqual(response.status_code, 200)
                self.assert_inbox_reply_log(response.text, shared, private, username in ("department_user", "admin"))

    async def test_shared_inbox_fragment_filters_unsent_ticket_replies(self):
        shared, private, _ = self.record_inbox_reply_matrix()
        await self.transfer_inbox_reply_case()
        cursor = self.event.seq + 1
        for username in self.inbox_users:
            for path in (
                f"/dashboard/librarian/inbox-fragment?view=inbox&before={cursor}",
                "/dashboard/librarian/lists-fragment?view=inbox&only=inbox",
            ):
                with self.subTest(username=username, path=path):
                    response = await self.request(username, "GET", path)
                    self.assertEqual(response.status_code, 200)
                    html = response.json()["inbox_html"] if "only=inbox" in path else response.text
                    self.assert_inbox_reply_log(html, shared, private, username in ("department_user", "admin"))

    async def test_inbox_history_filters_unsent_ticket_replies(self):
        shared, private, _ = self.record_inbox_reply_matrix()
        await self.transfer_inbox_reply_case()
        for username in self.inbox_users:
            with self.subTest(username=username):
                expected = {**shared, **private} if username in ("department_user", "admin") else shared
                await self.assert_inbox_reply_history(username, expected)

    async def test_inbox_media_authorizes_unsent_ticket_replies(self):
        shared, private, image = self.record_inbox_reply_matrix()
        await self.transfer_inbox_reply_case()
        for username in self.inbox_users:
            for content, (_, attachment_id) in {**shared, **private}.items():
                if attachment_id is None:
                    continue
                with self.subTest(username=username, reply=content):
                    response = await self.request(username, "GET", f"/dashboard/media/{attachment_id}")
                    if content in shared or username in ("department_user", "admin"):
                        self.assertEqual(response.status_code, 200)
                        self.assertEqual(response.content, image)
                    else:
                        self.assertEqual(response.status_code, 404)

    async def test_transfer_moves_unsent_ticket_reply_access(self):
        shared, private, image = self.record_inbox_reply_matrix()
        _, attachment_id = private["linked dashboard reply failed"]
        for owner in ("circulation_user", "department_user"):
            if owner == "department_user":
                await self.transfer_inbox_reply_case()
            for username in ("circulation_user", "department_user", "admin"):
                with self.subTest(owner=owner, username=username):
                    can_view_private = username in (owner, "admin")
                    response = await self.request(username, "GET", "/dashboard/librarian?view=inbox")
                    self.assertEqual(response.status_code, 200)
                    self.assert_inbox_reply_log(response.text, shared, private, can_view_private)
                    await self.assert_inbox_reply_history(username, {**shared, **private} if can_view_private else shared)
                    media = await self.request(username, "GET", f"/dashboard/media/{attachment_id}")
                    self.assertEqual(media.status_code, 200 if can_view_private else 404)
                    if can_view_private:
                        self.assertEqual(media.content, image)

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

    async def test_only_case_reply_reports_pending_campus(self):
        with patch.object(self.pipeline, "send_text_fn", return_value={"ok": True, "errcode": 0}):
            reply = await self.request(
                "circulation_user", "POST", f"/dashboard/librarian/cases/{self.case.case_id}/reply",
                data={"reply_text": "synthetic reply", "reader_event_snapshot": str(self.event.seq)},
                headers={"accept": "application/json"},
            )
            self.assertEqual(reply.status_code, 200)
            self.assertTrue(reply.json()["ok"])
            self.assertIn("仍待校区确认", reply.json()["message"])
            self.assertEqual(self.store.get_staff_case_target(self.case.case_id)["status"], "open")
            before = self.store.get_staff_case_with_messages(self.case.case_id)
            inbox_reply = await self.request(
                "circulation_user", "POST", f"/dashboard/librarian/inbox/{self.event.seq}/reply",
                data={"reply_text": "another synthetic reply"}, headers={"accept": "application/json"},
            )
            self.assertEqual(inbox_reply.json()["result"], "replied")
            self.assertNotIn("仍待校区确认", inbox_reply.json()["message"])
            self.assertEqual(self.store.get_staff_case_with_messages(self.case.case_id), before)
            followup = self.store.ingest_event(
                {"to_user": "library", "from_user": "reader-1", "msg_type": "text", "msg_id": "campus-answer", "content": "东海岸"},
                FilterDecision(category="question", reason="test", normalized_text="东海岸"),
            )
            resolved = await self.request(
                "circulation_user", "POST", f"/dashboard/librarian/cases/{self.case.case_id}/reply",
                data={"reply_text": "confirmed", "reader_event_snapshot": str(followup.seq)},
                headers={"accept": "application/json"},
            )
            self.assertEqual(resolved.json()["result"], "replied")
            self.assertEqual(self.store.get_staff_case_target(self.case.case_id)["status"], "replied")

    async def test_unconfirmed_reply_keeps_case_open_and_requests_manual_check(self):
        for target, data in (
            (f"cases/{self.case.case_id}", {"reply_text": "正在确认", "reader_event_snapshot": str(self.event.seq)}),
            (f"inbox/{self.event.seq}", {"reply_text": "正在确认"}),
        ):
            with self.subTest(target=target), patch.object(self.pipeline, "send_text_fn", side_effect=TimeoutError) as send:
                response = await self.request(
                    "circulation_user", "POST", f"/dashboard/librarian/{target}/reply",
                    data=data, headers={"accept": "application/json"},
                )
                self.assertEqual(response.status_code, 502)
                self.assertEqual(response.json()["result"], "send-unknown")
                self.assertIn("核对微信", response.json()["message"])
                self.assertEqual(self.store.get_staff_case_target(self.case.case_id)["status"], "open")
                self.assertEqual(self.store.list_outbound_replies(limit=1)[0]["status"], "unknown")
                send.assert_called_once()

    async def test_account_department_change_revokes_existing_session(self):
        self.store.update_dashboard_user("unassigned_user", sso_username="campus_staff")
        _, sso_token = self.store.create_dashboard_sso_session("campus_staff", ttl_seconds=3600)
        response = await self.client.post("/dashboard/login", data={"username": "unassigned_user", "password": "password-123"})
        self.assertEqual(response.status_code, 303)
        self.assertIn("private-reader-one", (await self.client.get("/dashboard/librarian?view=inbox")).text)
        self.assertNotIn("private-reader-one", (await self.client.get("/dashboard/librarian?view=cases")).text)
        # Admin Basic requests must not inherit the staff session from this client's cookie jar.
        admin_headers = {"cookie": ""}
        page = await self.request("admin", "GET", "/dashboard/admin/users", headers=admin_headers)
        self.assertIn("采编部", page.text)
        result = await self.request("admin", "POST", "/dashboard/admin/users/unassigned_user/update", headers=admin_headers, data={
            "role": "librarian", "department": "circulation", "is_active": "1",
            "perm": list(ALL_LIBRARIAN_PERMISSIONS),
        })
        self.assertIn("updated", result.headers["location"])
        self.assertIsNone(self.store.get_dashboard_session(sso_token))
        self.assertEqual(self.store.get_dashboard_user("unassigned_user")["sso_username"], "campus_staff")
        self.assertEqual((await self.client.get("/dashboard/librarian")).status_code, 401)
        await self.client.post("/dashboard/login", data={"username": "unassigned_user", "password": "password-123"})
        self.assertIn("private-reader-one", (await self.client.get("/dashboard/librarian")).text)
        await self.request("admin", "POST", "/dashboard/admin/users/unassigned_user/update", headers=admin_headers, data={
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

    async def test_internal_note_alone_cannot_generate_preset(self):
        self.store.close_staff_case(self.case.case_id, resolution_note="private note", closed_by="admin")
        path = f"/dashboard/librarian/cases/{self.case.case_id}/draft-preset"
        page = await self.request("admin", "GET", "/dashboard/librarian?view=cases&show=all")
        self.assertIn("private note", page.text)
        self.assertNotIn(path, page.text)
        with patch("support_backend.dashboard_routes_librarian.generate_preset_proposal") as generate:
            response = await self.request("admin", "POST", path, data={"view": "cases"})
            self.assertIn("result=invalid", response.headers["location"])
            generate.assert_not_called()

    async def test_case_owner_can_create_preset_draft_but_global_history_is_private(self):
        active_dir = Path(self.tmp.name) / "presets"
        active_dir.mkdir()
        (active_dir / "1. 开馆时间.md").write_text(
            '---\nid: "preset_opening_hours"\ntitle: "开馆时间"\naliases:\n  - "开馆时间"\napplicability: "常规开馆时间查询。"\n---\n每日 08:00-22:30 开放。\n',
            encoding="utf-8",
        )
        catalog = PresetCatalog.from_dir(active_dir)
        self.app.state.support_responder = SimpleNamespace(preset_catalog=catalog, dynamic_presets_dir=active_dir)
        fixed_match = catalog.match_exact("开馆时间")
        self.assertIsNotNone(fixed_match)
        self.assertTrue(fixed_match.body)
        fixed_body = fixed_match.body
        files_before = {p.name: p.read_bytes() for p in active_dir.glob("1.*.md")}
        case = self.store.create_staff_case(
            account_id="library", reader_id="draft-reader", summary="静音舱怎么预约？", latest_message="静音舱怎么预约？",
        )
        self.store.transfer_staff_case(
            case.case_id, expected_department="circulation", target_department=self.department, actor="circulation_user")
        reply = "读者可通过图书馆空间预约系统预约静音舱。"
        self.store.mark_staff_case_replied(case.case_id, reply, operator_username="department_user")
        self.store.record_outbound_reply(
            account_id="library", reader_id="draft-reader", trigger_kind="staff_case_reply",
            trigger_ref_id=case.case_id, content=reply, status="sent", delivery_mode="live")
        path = f"/dashboard/librarian/cases/{case.case_id}/draft-preset"

        def fake_llm(_system, _user):
            return {
                "mode": "create", "target_preset_id": "", "preset_id": "preset_silent_room",
                "title": "静音舱预约", "aliases": ["静音舱怎么预约"],
                "applicability": "适用于咨询图书馆静音舱的常规预约流程。",
                "body": "读者可通过图书馆空间预约系统预约静音舱。", "note": "已整理为通用规则。",
            }

        with patch("support_backend.dashboard_routes_librarian._resolve_preset_llm_fn", return_value=fake_llm):
            denied = await self.request("other_user", "POST", path, data={"view": "cases"})
            self.assertIn("not-found", denied.headers["location"])
            for expected_status, count in (("replied", 1), ("closed", 2)):
                self.assertEqual(self.store.get_staff_case_target(case.case_id)["status"], expected_status)
                allowed = await self.request("department_user", "POST", path, data={"view": "cases"})
                self.assertIn("draft-created", allowed.headers["location"])
                active_catalog = self.app.state.support_responder.preset_catalog
                self.assertIsNone(active_catalog.match_exact("静音舱怎么预约"))
                fixed_after = active_catalog.match_exact("开馆时间")
                self.assertIsNotNone(fixed_after)
                self.assertTrue(fixed_after.body)
                self.assertEqual(fixed_after.body, fixed_body)
                self.assertEqual(len(self.store.list_preset_drafts(status="draft")), count)
                self.assertEqual(self.store.list_preset_drafts(status="published"), [])
                if expected_status == "replied":
                    self.store.close_staff_case(case.case_id, resolution_note="private note", closed_by="department_user",
                                                expected_department=self.department)
        self.assertEqual(files_before, {p.name: p.read_bytes() for p in active_dir.glob("1.*.md")})
        reloaded_catalog = PresetCatalog.from_dir(active_dir)
        self.assertEqual(reloaded_catalog.match_exact("开馆时间"), fixed_match)
        self.assertIsNone(reloaded_catalog.match_exact("静音舱怎么预约"))
        self.assertEqual({draft["staff_reply"] for draft in self.store.list_preset_drafts(status="draft")}, {reply})
        self.assertEqual((await self.request("department_user", "GET", "/dashboard/presets?tab=draft")).status_code, 403)
        self.assertEqual((await self.request("department_user", "GET", "/dashboard/presets?tab=active")).status_code, 200)

    def campus_shadow(self):
        content = "请问是桑浦山校区还是东海岸校区？"
        reply_id = self.store.record_outbound_reply(
            account_id="library", reader_id="reader-1", trigger_kind="campus_clarify",
            trigger_ref_id=self.case.case_id, content=content, status="shadow", delivery_mode="shadow",
        )
        return reply_id, f"/dashboard/librarian/inbox/{self.event.seq}/shadow/{reply_id}/send", content

    async def test_transferred_campus_shadow_send_requires_current_owner_or_admin(self):
        reply_id, path, content = self.campus_shadow()
        inbox = "/dashboard/librarian?view=inbox"
        action = f'action="{path}"'
        page = await self.request("circulation_user", "GET", inbox)
        self.assertIn(action, page.text)
        self.assertIn("result=transferred", (await self.transfer("circulation_user", self.department)).headers["location"])
        case_before = self.store.get_staff_case_with_messages(self.case.case_id)
        sent = []
        self.pipeline.send_text_fn = lambda reader, text: sent.append((reader, text)) or {"ok": True}
        for username in ("circulation_user", "other_user", "unassigned_user"):
            with self.subTest(username=username):
                page = await self.request(username, "GET", inbox)
                self.assertNotIn(action, page.text)
                self.assertIn(f'data-inbox-history-seq="{self.event.seq}" data-history-reply', page.text)
                denied = await self.request(username, "POST", path, data={"confirm": "yes"})
                self.assertEqual(denied.status_code, 403)
        self.assertEqual(sent, [])
        self.assertEqual(self.store.get_staff_case_with_messages(self.case.case_id), case_before)
        self.assertEqual(self.store.get_inbox_shadow_reply_target(self.event.seq, reply_id)["status"], "shadow")
        for username in ("department_user", "admin"):
            page = await self.request(username, "GET", inbox)
            self.assertIn(action, page.text)
        allowed = await self.request("admin", "POST", path, data={"confirm": "yes"})
        self.assertIn("result=shadow-sent", allowed.headers["location"])
        self.assertEqual(sent, [("reader-1", content)])
        self.assertIsNotNone(self.store.get_staff_case_with_messages(self.case.case_id)["campus_asked_at_epoch"])

    async def test_campus_shadow_claim_rechecks_department_after_transfer(self):
        reply_id, path, content = self.campus_shadow()
        claim = self.store.claim_shadow_reply

        def transfer_before_claim(*args, **kwargs):
            self.assertIsNotNone(self.store.transfer_staff_case(
                self.case.case_id, expected_department="circulation", target_department=self.department,
                actor="circulation_user",
            ))
            return claim(*args, **kwargs)

        sent = []
        self.pipeline.send_text_fn = lambda reader, text: sent.append((reader, text)) or {"ok": True}
        with patch.object(self.store, "claim_shadow_reply", side_effect=transfer_before_claim):
            denied = await self.request("circulation_user", "POST", path, data={"confirm": "yes"})
        self.assertEqual(denied.status_code, 403)
        self.assertEqual(sent, [])
        case = self.store.get_staff_case_with_messages(self.case.case_id)
        self.assertEqual(case["department"], self.department)
        self.assertIsNone(case["campus_asked_at_epoch"])
        self.assertEqual(self.store.get_inbox_shadow_reply_target(self.event.seq, reply_id)["status"], "shadow")

        with patch.object(self.pipeline, "send_text_fn", return_value={"ok": False, "errcode": 45015}):
            rejected = await self.request("department_user", "POST", path, data={"confirm": "yes"})
        self.assertIn("result=send-failed", rejected.headers["location"])
        self.assertIsNone(self.store.get_staff_case_with_messages(self.case.case_id)["campus_asked_at_epoch"])
        allowed = await self.request("department_user", "POST", path, data={"confirm": "yes"})
        self.assertIn("result=shadow-sent", allowed.headers["location"])
        self.assertEqual(sent, [("reader-1", content)])

    async def test_campus_shadow_send_blocks_transfer_until_settled(self):
        _, path, _ = self.campus_shadow()
        loop = asyncio.get_running_loop()
        started = asyncio.Event()
        release = threading.Event()

        def send(reader, text):
            loop.call_soon_threadsafe(started.set)
            if not release.wait(3):
                raise TimeoutError("test did not release the sender")
            return {"ok": True}

        self.pipeline.send_text_fn = send
        reply = asyncio.create_task(self.request("circulation_user", "POST", path, data={"confirm": "yes"}))
        try:
            await asyncio.wait_for(started.wait(), 2)
            self.assertIsNone(self.store.transfer_staff_case(
                self.case.case_id, expected_department="circulation", target_department=self.department,
                actor="circulation_user",
            ))
            self.assertIsNone(self.store.get_staff_case_with_messages(self.case.case_id)["campus_asked_at_epoch"])
        finally:
            release.set()
            sent = await asyncio.wait_for(reply, 2)
        self.assertIn("result=shadow-sent", sent.headers["location"])
        self.assertIsNotNone(self.store.get_staff_case_with_messages(self.case.case_id)["campus_asked_at_epoch"])
        moved = await self.transfer("circulation_user", self.department)
        self.assertIn("result=transferred", moved.headers["location"])

    async def test_cancelled_campus_shadow_send_blocks_transfer_until_transport_finishes(self):
        reply_id, path, _ = self.campus_shadow()
        loop = asyncio.get_running_loop()
        started = asyncio.Event()
        settled = asyncio.Event()
        release = threading.Event()
        finish = self.store.finish_unsent_shadow_reply

        def send(reader, text):
            loop.call_soon_threadsafe(started.set)
            if not release.wait(3):
                raise TimeoutError("test did not release the sender")
            return {"ok": True}

        def observe_settlement(*args, **kwargs):
            result = finish(*args, **kwargs)
            settled.set()
            return result

        self.pipeline.send_text_fn = send
        with patch.object(self.store, "finish_unsent_shadow_reply", side_effect=observe_settlement):
            reply = asyncio.create_task(self.request("circulation_user", "POST", path, data={"confirm": "yes"}))
            try:
                await asyncio.wait_for(started.wait(), 2)
                reply.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await reply
                self.assertIsNone(self.store.transfer_staff_case(
                    self.case.case_id, expected_department="circulation", target_department=self.department,
                    actor="circulation_user",
                ))
            finally:
                release.set()
                await asyncio.gather(reply, return_exceptions=True)
            await asyncio.wait_for(settled.wait(), 2)
        self.assertEqual(self.store.get_inbox_shadow_reply_target(self.event.seq, reply_id)["status"], "unknown")
        self.assertIsNone(self.store.get_staff_case_with_messages(self.case.case_id)["campus_asked_at_epoch"])
        moved = await self.transfer("circulation_user", self.department)
        self.assertIn("result=transferred", moved.headers["location"])

    async def test_cancelled_campus_shadow_send_recovers_after_shutdown(self):
        reply_id, path, _ = self.campus_shadow()
        loop = asyncio.get_running_loop()
        started = asyncio.Event()
        release = threading.Event()
        errors = []

        def send(*_):
            loop.call_soon_threadsafe(started.set)
            if not release.wait(3):
                raise TimeoutError("test did not release the sender")
            return {"ok": True}

        self.pipeline.send_text_fn = send
        previous_handler = loop.get_exception_handler()
        loop.set_exception_handler(lambda _loop, context: errors.append(context))
        reply = asyncio.create_task(self.request("circulation_user", "POST", path, data={"confirm": "yes"}))
        try:
            await asyncio.wait_for(started.wait(), 2)
            reply.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await reply
            completion, = self.pipeline._pending_staff_sends
            await self.pipeline.stop()
            self.store.close()
            release.set()
            await asyncio.wait_for(asyncio.wrap_future(completion), 2)
        finally:
            release.set()
            await asyncio.gather(reply, return_exceptions=True)
            loop.set_exception_handler(previous_handler)
        self.assertEqual(errors, [])
        with SupportStore(self.store.db_path) as restored:
            restored.recover_pending_outbound_replies()
            self.assertEqual(restored.get_inbox_shadow_reply_target(self.event.seq, reply_id)["status"], "unknown")
            self.assertIsNone(restored.get_staff_case_with_messages(self.case.case_id)["campus_asked_at_epoch"])
            self.assertIsNotNone(restored.transfer_staff_case(
                self.case.case_id, expected_department="circulation", target_department=self.department,
                actor="circulation_user",
            ))

    async def test_cancelled_auto_draft_keeps_reader_until_worker_finishes(self):
        loop = asyncio.get_running_loop()
        started = asyncio.Event()
        release = threading.Event()
        owners = []

        def scan(**kwargs):
            loop.call_soon_threadsafe(started.set)
            if not release.wait(5):
                raise TimeoutError("scan did not resume")
            owners.append(self.store.get_staff_case_target(self.case.case_id)["department"])

        self.pipeline.send_text_fn = lambda reader, text: {"ok": True}
        with patch("support_backend.dashboard._auto_scan_preset_draft_sync", scan):
            reply = asyncio.create_task(self.request(
                "admin", "POST", f"/dashboard/librarian/cases/{self.case.case_id}/reply",
                data={"reply_text": "synthetic staff reply", "reader_event_snapshot": str(self.event.seq)},
            ))
            try:
                await asyncio.wait_for(started.wait(), 2)
                reply.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await reply
                waiting = asyncio.Event()
                acquire = self.pipeline.reader_reply_locks.acquire

                @asynccontextmanager
                async def observe(*args):
                    waiting.set()
                    async with acquire(*args):
                        yield

                with patch.object(self.pipeline.reader_reply_locks, "acquire", observe):
                    transfer = asyncio.create_task(self.transfer("admin", self.department))
                    await asyncio.wait_for(waiting.wait(), 2)
            finally:
                release.set()
            result = await asyncio.wait_for(transfer, 2)
            self.assertIn("result=transferred", result.headers["location"])
            self.assertEqual(owners, ["circulation"])

    async def test_admin_draft_cannot_import_old_content_after_restore(self):
        run_id = self.store.record_triage_run(
            batch_id=self.event.batch.batch_id, account_id="library", reader_id="reader-1",
            generation=1, clarified_already=False, stage_path="tier2_error_fallback",
            reply_preview="old reply", staff_case_id=self.case.case_id,
        )
        backup = Path(self.tmp.name) / "triage.sqlite"
        self.store.export_sqlite_backup(backup)
        from support_backend.preset_workflow import generate_preset_proposal

        def restore_during_generation(**kwargs):
            self.store.restore_from_sqlite(backup)
            return generate_preset_proposal(**kwargs)

        path = f"/dashboard/admin/triage/{run_id}/draft-preset"
        with patch("support_backend.dashboard_routes_triage.generate_preset_proposal", restore_during_generation):
            stale = await self.request("admin", "POST", path)
        self.assertIn("result=not-found", stale.headers["location"])
        self.assertEqual(self.store.list_preset_drafts(status="draft"), [])
        fresh = await self.request("admin", "POST", path)
        self.assertIn("result=saved", fresh.headers["location"])
        self.assertEqual(self.store.list_preset_drafts(status="draft")[0]["staff_reply"], "old reply")

    async def test_queued_case_actions_expire_when_history_is_restored(self):
        self.store.mark_staff_case_replied(self.case.case_id, "reply before backup", operator_username="admin")
        event = self.pipeline.ingest_sync({"to_user": "library", "from_user": "reader-2", "msg_type": "text",
                                           "msg_id": "later", "content": "预约系统怎么用？"})
        backup = Path(self.tmp.name) / "history.sqlite"
        self.store.export_sqlite_backup(backup)
        acquire = self.pipeline.reader_reply_locks.acquire
        transfer = {"target_department": self.department, "expected_department": "circulation", "expected_version": "0"}
        for route, data in (
            (f"cases/{self.case.case_id}/transfer", transfer),
            (f"inbox/{event.seq}/transfer", transfer),
            (f"inbox/{event.seq}/to-staff", {"view": "inbox"}),
            (f"cases/{self.case.case_id}/draft-preset", {"view": "cases"}),
        ):
            with self.subTest(route=route):
                queued = asyncio.Event()

                @asynccontextmanager
                async def observe(*args):
                    queued.set()
                    async with acquire(*args):
                        yield

                reader = "reader-1" if route.startswith("cases/") else "reader-2"
                async with acquire("library", reader):
                    with patch.object(self.pipeline.reader_reply_locks, "acquire", observe):
                        pending = asyncio.create_task(self.request("admin", "POST", f"/dashboard/librarian/{route}", data=data))
                        await asyncio.wait_for(queued.wait(), 2)
                        await asyncio.wait_for(self.pipeline.restore_from_sqlite(backup), 2)
                result = await asyncio.wait_for(pending, 2)
                self.assertIn("result=not-found", result.headers["location"])
                self.assertEqual(self.store.get_staff_case_target(self.case.case_id)["department"], "circulation")
                self.assertIsNone(self.store.get_inbox_event_target(event.seq)["staff_case_id"])
                self.assertEqual(self.store.list_preset_drafts(status="draft"), [])

    async def test_status_actions_expire_during_form_read_when_history_is_restored(self):
        from support_backend.dashboard import _read_form

        case_id = self.case.case_id
        event_seq = self.event.seq
        opened = Path(self.tmp.name) / "open.sqlite"
        ignored = Path(self.tmp.name) / "ignored.sqlite"
        self.store.export_sqlite_backup(opened)
        self.store.ignore_inbox_event(event_seq)
        self.store.ignore_staff_case(case_id)
        self.store.export_sqlite_backup(ignored)

        for action, backup, status in (
            (f"cases/{case_id}/close", opened, "open"),
            (f"cases/{case_id}/ignore", opened, "open"),
            (f"inbox/{event_seq}/ignore", opened, "open"),
            (f"cases/{case_id}/restore", ignored, "ignored"),
            (f"inbox/{event_seq}/restore", ignored, "ignored"),
        ):
            with self.subTest(action=action):
                async def read_after_restore(*args, **kwargs):
                    await self.pipeline.restore_from_sqlite(backup)
                    return await _read_form(*args, **kwargs)

                with patch("support_backend.dashboard._read_form", read_after_restore):
                    response = await self.request("admin", "POST", f"/dashboard/librarian/{action}", data={"confirm": "yes"})
                self.assertIn("result=not-found", response.headers["location"])
                self.assertEqual(self.store.get_staff_case_target(case_id)["status"], status)

    async def test_transfer_waits_for_inflight_reply(self):
        started = asyncio.Event()
        release = asyncio.Event()

        async def send(**kwargs):
            started.set()
            await release.wait()
            return {"ok": True}

        with patch.object(self.pipeline, "deliver_staff_reply", new=AsyncMock(side_effect=send)):
            reply = asyncio.create_task(self.request(
                "circulation_user", "POST", f"/dashboard/librarian/cases/{self.case.case_id}/reply",
                data={"reply_text": "synthetic reply", "reader_event_snapshot": str(self.event.seq)},
            ))
            await asyncio.wait_for(started.wait(), 5)
            transfer = asyncio.create_task(self.transfer("circulation_user", self.department))
            await asyncio.sleep(0.1)
            self.assertFalse(transfer.done())
            release.set()
            await asyncio.wait_for(reply, 5)
            result = await asyncio.wait_for(transfer, 5)
        self.assertIn("transferred", result.headers["location"])
        self.assertEqual(self.store.get_staff_case_target(self.case.case_id)["department"], self.department)
