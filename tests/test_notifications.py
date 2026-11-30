"""Unit, store, responder-fallback, and route tests for browser notifications & manual-reply alerts."""

from __future__ import annotations

import asyncio
import base64
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from urllib.parse import urlsplit

from fastapi import FastAPI

from support_backend import SupportPipeline, SupportStore
from support_backend.auth import PERM_REVIEW_PRESET, PERM_VIEW_WORKBENCH
from support_backend.dashboard import create_dashboard_router
from support_backend.filters import FilterDecision
from support_backend.notifications import (
    FALLBACK_STAGE_PATHS,
    FOLLOWUP_STAGE_PATHS,
    NOTIFICATION_SCRIPT,
    NOTIFICATION_SCRIPT_SHA256,
    STAFF_ACTION_STAGE_PATHS,
    classify_notification_reason,
)
from support_backend.presets import PresetCatalog
from support_backend.responder import SupportResponder


class _ASGIClient:
    def __init__(self, app: FastAPI):
        self.app = app

    def request(
        self,
        method: str,
        target: str,
        *,
        body: bytes = b"",
        headers: dict[str, str] | None = None,
        scheme: str = "https",
    ) -> SimpleNamespace:
        parsed = urlsplit(target)
        path = parsed.path or "/"
        provided = {name.lower(): value for name, value in (headers or {}).items()}
        raw_headers = []
        if "host" not in provided:
            raw_headers.append((b"host", b"dashboard.example"))
        raw_headers.extend(
            (name.encode("ascii"), value.encode("utf-8"))
            for name, value in provided.items()
        )
        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "method": method,
            "scheme": scheme,
            "path": path,
            "raw_path": path.encode("ascii"),
            "query_string": parsed.query.encode("ascii"),
            "root_path": "",
            "headers": raw_headers,
            "client": ("127.0.0.1", 12345),
            "server": ("dashboard.example", 443 if scheme == "https" else 80),
            "state": {},
        }
        response_start: dict[str, object] = {}
        response_body = bytearray()
        delivered = False

        async def receive():
            nonlocal delivered
            if not delivered:
                delivered = True
                return {"type": "http.request", "body": body, "more_body": False}
            return {"type": "http.disconnect"}

        async def send(message):
            if message["type"] == "http.response.start":
                response_start.update(message)
            elif message["type"] == "http.response.body":
                response_body.extend(message.get("body", b""))

        asyncio.run(self.app(scope, receive, send))
        response_headers = {
            key.decode("latin-1").lower(): value.decode("latin-1")
            for key, value in response_start.get("headers", [])
        }
        return SimpleNamespace(
            status_code=response_start["status"],
            headers=response_headers,
            text=response_body.decode("utf-8", errors="replace"),
            content=bytes(response_body),
        )


def _basic_auth(username: str, password: str) -> str:
    encoded = base64.b64encode(f"{username}:{password}".encode("utf-8")).decode("ascii")
    return f"Basic {encoded}"


class NotificationClassificationTests(unittest.TestCase):
    def test_reason_classification_covers_all_manual_reply_paths(self):
        code, label, _ = classify_notification_reason(case_kind="emergency", stage_path="tier2_fallback")
        self.assertEqual((code, label), ("emergency", "紧急事项"))

        for stage in FALLBACK_STAGE_PATHS:
            code, label, _ = classify_notification_reason(case_kind="staff_todo", stage_path=stage)
            self.assertEqual((code, label), ("fallback", "智能客服兜底"), msg=stage)

        for stage in STAFF_ACTION_STAGE_PATHS:
            code, label, _ = classify_notification_reason(case_kind="staff_todo", stage_path=stage)
            self.assertEqual((code, label), ("staff_action", "需人工跟进"), msg=stage)

        for stage in FOLLOWUP_STAGE_PATHS:
            code, label, _ = classify_notification_reason(case_kind="staff_todo", stage_path=stage)
            self.assertEqual((code, label), ("followup", "读者追问"), msg=stage)

        code, label, _ = classify_notification_reason(case_kind="staff_todo", stage_path="", reader_msg_index=2)
        self.assertEqual((code, label), ("followup", "读者追问"))

        code, label, _ = classify_notification_reason(case_kind="staff_todo", stage_path="", reader_msg_index=1)
        self.assertEqual((code, label), ("staff_todo", "待人工回复"))


class NotificationStoreAndResponderTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.store = SupportStore(Path(self.tempdir.name) / "support.sqlite")

    def tearDown(self):
        self.store.close()
        self.tempdir.cleanup()

    def test_incremental_poll_fallback_emergency_followup_and_ack_exclusion(self):
        # Initial empty poll
        init = self.store.poll_manual_reply_notifications(after_id=None)
        self.assertEqual(init["latest_id"], 0)
        self.assertEqual(init["open_count"], 0)
        self.assertEqual(init["items"], [])

        # Historical case before client connects
        old_case = self.store.create_staff_case(
            account_id="acct-1",
            reader_id="secret-openid-old",
            summary="历史遗留问题",
            latest_message="历史遗留问题详情",
        )
        # Bootstrap without after_id should not flood historical items
        boot = self.store.poll_manual_reply_notifications(after_id=None)
        self.assertGreater(boot["latest_id"], 0)
        self.assertEqual(boot["open_count"], 1)
        self.assertEqual(boot["todo_count"], 1)
        self.assertEqual(boot["emergency_count"], 0)
        self.assertEqual(boot["items"], [])
        cursor = boot["latest_id"]

        # New fallback case via triage_runs + staff_cases
        ing = self.store.ingest_event(
            {
                "to_user": "acct-1",
                "from_user": "secret-openid-fallback",
                "msg_type": "text",
                "msg_id": "msg-fb-1",
                "content": "静音舱为什么预约不了？一直报错 500",
            },
            FilterDecision(category="question", reason="normal", normalized_text="静音舱为什么预约不了？一直报错 500"),
        )
        assert ing.batch is not None
        fb_case = self.store.create_staff_case(
            account_id="acct-1",
            reader_id="secret-openid-fallback",
            summary="静音舱预约报错",
            latest_message="静音舱为什么预约不了？一直报错 500",
            source_batch_id=ing.batch.batch_id,
            source_event_seq=ing.seq,
        )
        self.store.record_triage_run(
            batch_id=ing.batch.batch_id,
            account_id="acct-1",
            reader_id="secret-openid-fallback",
            generation=1,
            clarified_already=False,
            stage_path="tier2_fallback",
            reply_preview="已转人工处理",
            staff_case_id=fb_case.case_id,
        )

        # New emergency case
        self.store.ingest_event(
            {
                "to_user": "acct-1",
                "from_user": "secret-openid-emg",
                "msg_type": "text",
                "msg_id": "msg-emg-1",
                "content": "四楼电梯突然卡住了，请立刻派人来！",
            },
            FilterDecision(category="emergency", reason="emergency_keyword", normalized_text="四楼电梯突然卡住了，请立刻派人来！"),
        )

        # Mark old_case as replied, then auto-close via reader ack -> MUST NOT trigger alert
        self.store.mark_staff_case_replied(old_case.case_id, reply_content="已处理完毕", operator_username="admin")
        self.store.close_replied_staff_case_on_ack(old_case.case_id, ack_text="谢谢老师")

        polled = self.store.poll_manual_reply_notifications(after_id=cursor)
        self.assertEqual(polled["open_count"], 2)
        self.assertEqual(polled["emergency_count"], 1)
        self.assertEqual(polled["todo_count"], 1)
        self.assertEqual(len(polled["items"]), 2)

        fb_item, emg_item = polled["items"]
        self.assertEqual(fb_item["case_id"], fb_case.case_id)
        self.assertEqual(fb_item["reason_code"], "fallback")
        self.assertEqual(fb_item["reason_label"], "智能客服兜底")
        self.assertEqual(fb_item["stage_path"], "tier2_fallback")
        self.assertEqual(fb_item["target_url"], f"/dashboard/librarian?view=cases#case-{fb_case.case_id}")
        self.assertIn("静音舱", fb_item["message_preview"])

        self.assertEqual(emg_item["reason_code"], "emergency")
        self.assertEqual(emg_item["reason_label"], "紧急事项")

        # Strict PII check: never expose reader_id or account_id anywhere in payload
        serialized = json.dumps(polled, ensure_ascii=False)
        self.assertNotIn("secret-openid", serialized)
        self.assertNotIn("acct-1", serialized)

        # Advance cursor -> empty on repeat poll
        cursor = polled["latest_id"]
        again = self.store.poll_manual_reply_notifications(after_id=cursor)
        self.assertEqual(again["items"], [])

        # Staff replies to fb_case (status -> replied), then reader follows up (status -> open)
        self.store.mark_staff_case_replied(fb_case.case_id, reply_content="请提供学号", operator_username="admin")
        self.store.append_followup_to_staff_case(
            fb_case.case_id,
            merged_text="我的学号是 20240001，现在还是进不去",
        )
        followup_poll = self.store.poll_manual_reply_notifications(after_id=cursor)
        self.assertEqual(len(followup_poll["items"]), 1)
        fu_item = followup_poll["items"][0]
        self.assertEqual(fu_item["case_id"], fb_case.case_id)
        self.assertEqual(fu_item["reason_code"], "followup")
        self.assertEqual(fu_item["reason_label"], "读者追问")

    def test_responder_tier2_fallback_produces_notification(self):
        boot = self.store.poll_manual_reply_notifications(after_id=None)
        cursor = boot["latest_id"]

        responder = SupportResponder(
            store=self.store,
            preset_catalog=PresetCatalog([]),
            decision_client=None,
            knowledge_responder=None,
        )
        pipeline = SupportPipeline(
            self.store,
            auto_reply_enabled=False,
            triage_fn=responder.triage,
        )
        pipeline.commit_handler = lambda outcome, plan: responder.apply_committed_plan(
            outcome,
            plan,
            deliver_reply_fn=pipeline.deliver_reply,
        )

        async def _run():
            await pipeline.start()
            try:
                res = pipeline.ingest_sync(
                    {
                        "to_user": "acct-live",
                        "from_user": "openid-reader-99",
                        "msg_type": "text",
                        "msg_id": "msg-fallback-e2e",
                        "content": "我想咨询一个语料里没有的新设备预约流程",
                    }
                )
                await pipeline.process_ingest_side_effects(res, {"to_user": "acct-live", "from_user": "openid-reader-99"})
                await asyncio.sleep(0.05)
            finally:
                await pipeline.stop()

        asyncio.run(_run())

        polled = self.store.poll_manual_reply_notifications(after_id=cursor)
        self.assertEqual(polled["open_count"], 1)
        self.assertEqual(len(polled["items"]), 1)
        self.assertEqual(polled["items"][0]["reason_code"], "fallback")
        self.assertEqual(polled["items"][0]["reason_label"], "智能客服兜底")
        self.assertNotIn("openid-reader-99", json.dumps(polled, ensure_ascii=False))


class NotificationRouteAndCSPTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.store = SupportStore(Path(self.tempdir.name) / "support.sqlite")
        self.pipeline = SupportPipeline(self.store)
        self.app = FastAPI()
        self.app.include_router(
            create_dashboard_router(
                admin_password="admin-test-password",
                librarian_password="librarian-test-password",
                public_origin="https://dashboard.example",
            )
        )
        self.app.state.support_pipeline = self.pipeline
        self.client = _ASGIClient(self.app)
        self.store.create_dashboard_user(
            username="reviewer_only",
            password="reviewer-password",
            display_name="模板审核员",
            role="librarian",
            permissions=(PERM_REVIEW_PRESET,),
        )
        self.store.create_dashboard_user(
            username="duty_staff",
            password="duty-password",
            display_name="值班馆员",
            role="librarian",
            permissions=(PERM_VIEW_WORKBENCH,),
        )

    def tearDown(self):
        self.store.close()
        self.tempdir.cleanup()

    def test_poll_endpoint_auth_rbac_validation_and_headers(self):
        # Unauthenticated -> 401
        unauth = self.client.request("GET", "/dashboard/notifications/poll")
        self.assertEqual(unauth.status_code, 401)

        # Insecure HTTP -> 404
        http_resp = self.client.request(
            "GET",
            "/dashboard/notifications/poll",
            headers={"authorization": _basic_auth("admin", "admin-test-password")},
            scheme="http",
        )
        self.assertEqual(http_resp.status_code, 404)

        # Reviewer without view_workbench -> 403
        denied = self.client.request(
            "GET",
            "/dashboard/notifications/poll",
            headers={"authorization": _basic_auth("reviewer_only", "reviewer-password")},
        )
        self.assertEqual(denied.status_code, 403)

        # Invalid cursor -> 400
        bad_cursor = self.client.request(
            "GET",
            "/dashboard/notifications/poll?after_id=-1",
            headers={"authorization": _basic_auth("admin", "admin-test-password")},
        )
        self.assertEqual(bad_cursor.status_code, 400)

        bad_str = self.client.request(
            "GET",
            "/dashboard/notifications/poll?after_id=abc",
            headers={"authorization": _basic_auth("admin", "admin-test-password")},
        )
        self.assertEqual(bad_str.status_code, 400)

        # Create one open fallback case and verify admin & duty_staff can poll
        case = self.store.create_staff_case(
            account_id="acct-1",
            reader_id="openid-secret-xyz",
            summary="无法续借古籍",
            latest_message="古籍续借系统提示权限不足",
        )
        ok_admin = self.client.request(
            "GET",
            "/dashboard/notifications/poll?after_id=0",
            headers={"authorization": _basic_auth("admin", "admin-test-password")},
        )
        self.assertEqual(ok_admin.status_code, 200)
        self.assertEqual(ok_admin.headers["cache-control"], "no-store")
        self.assertEqual(ok_admin.headers["x-content-type-options"], "nosniff")
        data = json.loads(ok_admin.text)
        self.assertEqual(data["open_count"], 1)
        self.assertEqual(len(data["items"]), 1)
        self.assertEqual(data["items"][0]["case_id"], case.case_id)
        self.assertNotIn("openid-secret-xyz", ok_admin.text)

        ok_staff = self.client.request(
            "GET",
            "/dashboard/notifications/poll?after_id=0",
            headers={"authorization": _basic_auth("duty_staff", "duty-password")},
        )
        self.assertEqual(ok_staff.status_code, 200)

    def test_dashboard_pages_embed_notification_ui_case_anchors_and_strict_csp(self):
        case = self.store.create_staff_case(
            account_id="acct-1",
            reader_id="openid-anchor-1",
            summary="研讨间空调故障",
            latest_message="三楼研讨间 302 空调不制冷",
        )
        expected_hash = f"'sha256-{NOTIFICATION_SCRIPT_SHA256}'"

        for path in ("/dashboard/admin", "/dashboard/librarian", "/dashboard/admin/users"):
            resp = self.client.request(
                "GET",
                path,
                headers={"authorization": _basic_auth("admin", "admin-test-password")},
            )
            self.assertEqual(resp.status_code, 200, msg=path)
            self.assertIn('id="dashboard-notif-bar"', resp.text, msg=path)
            self.assertIn('id="dashboard-notif-toggle"', resp.text, msg=path)
            self.assertIn('id="dashboard-notif-test"', resp.text, msg=path)
            self.assertIn('id="dashboard-notif-toasts"', resp.text, msg=path)
            self.assertIn('data-notif-open-badge', resp.text, msg=path)
            self.assertIn(NOTIFICATION_SCRIPT, resp.text, msg=path)
            self.assertIn(expected_hash, resp.headers["content-security-policy"], msg=path)

        # Verify case anchor ID exists on librarian workbench
        lib_page = self.client.request(
            "GET",
            "/dashboard/librarian",
            headers={"authorization": _basic_auth("admin", "admin-test-password")},
        )
        self.assertIn(f'id="case-{case.case_id}"', lib_page.text)

        # Reviewer-only user on /dashboard/presets does NOT receive notification UI/script
        presets_page = self.client.request(
            "GET",
            "/dashboard/presets",
            headers={"authorization": _basic_auth("reviewer_only", "reviewer-password")},
        )
        self.assertEqual(presets_page.status_code, 200)
        self.assertNotIn('id="dashboard-notif-bar"', presets_page.text)
        self.assertNotIn(NOTIFICATION_SCRIPT, presets_page.text)

        # Login page does NOT include notification bar or script
        login_page = self.client.request("GET", "/dashboard/login")
        self.assertEqual(login_page.status_code, 200)
        self.assertNotIn('id="dashboard-notif-bar"', login_page.text)
        self.assertNotIn(NOTIFICATION_SCRIPT, login_page.text)


if __name__ == "__main__":
    unittest.main()
