"""Unit, store, responder-fallback, and route tests for browser notifications & manual-reply alerts."""

from __future__ import annotations

import asyncio
import base64
import json
from pathlib import Path
import re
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
    DEFAULT_NOTIFICATION_LEVEL,
    FALLBACK_STAGE_PATHS,
    FOLLOWUP_STAGE_PATHS,
    NOTICE_TOAST_SCRIPT,
    NOTICE_TOAST_SCRIPT_SHA256,
    NOTIFICATION_LEVEL_ALL,
    NOTIFICATION_LEVEL_EMERGENCY,
    NOTIFICATION_LEVEL_MANUAL,
    NOTIFICATION_SCRIPT,
    NOTIFICATION_SCRIPT_SHA256,
    STAFF_ACTION_STAGE_PATHS,
    build_inbox_target_url,
    classify_inbound_notification,
    classify_notification_reason,
    normalize_notification_level,
    should_notify_for_level,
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
            self.assertEqual((code, label), ("fallback", "需人工解答"), msg=stage)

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

    def test_notification_level_helpers_and_inbound_classification(self):
        self.assertEqual(DEFAULT_NOTIFICATION_LEVEL, 2)
        self.assertEqual(normalize_notification_level("1"), NOTIFICATION_LEVEL_ALL)
        self.assertEqual(normalize_notification_level(2), NOTIFICATION_LEVEL_MANUAL)
        self.assertEqual(normalize_notification_level(" 3 "), NOTIFICATION_LEVEL_EMERGENCY)
        for invalid in (None, "", "0", "4", "abc", -1):
            self.assertEqual(normalize_notification_level(invalid), DEFAULT_NOTIFICATION_LEVEL, msg=str(invalid))

        # Level 1: everything notifies
        self.assertTrue(should_notify_for_level(level=1, item_kind="inbound_message"))
        self.assertTrue(should_notify_for_level(level=1, item_kind="manual_reply", reason_code="fallback"))
        self.assertTrue(should_notify_for_level(level=1, item_kind="manual_reply", reason_code="emergency"))
        self.assertTrue(should_notify_for_level(level=1, item_kind="monitor_alert"))

        # Level 2 (default): manual replies + emergency + monitor alerts; NOT ordinary inbound messages
        self.assertFalse(should_notify_for_level(level=2, item_kind="inbound_message"))
        self.assertTrue(should_notify_for_level(level=2, item_kind="manual_reply", reason_code="fallback"))
        self.assertTrue(should_notify_for_level(level=2, item_kind="manual_reply", reason_code="staff_todo"))
        self.assertTrue(should_notify_for_level(level=2, item_kind="manual_reply", reason_code="emergency"))
        self.assertTrue(should_notify_for_level(level=2, item_kind="monitor_alert"))

        # Level 3: ONLY emergency manual replies + monitor alerts
        self.assertFalse(should_notify_for_level(level=3, item_kind="inbound_message"))
        self.assertFalse(should_notify_for_level(level=3, item_kind="manual_reply", reason_code="fallback"))
        self.assertFalse(should_notify_for_level(level=3, item_kind="manual_reply", reason_code="staff_action"))
        self.assertFalse(should_notify_for_level(level=3, item_kind="manual_reply", reason_code="followup"))
        self.assertFalse(should_notify_for_level(level=3, item_kind="manual_reply", reason_code="staff_todo"))
        self.assertTrue(should_notify_for_level(level=3, item_kind="manual_reply", reason_code="emergency"))
        self.assertTrue(should_notify_for_level(level=3, item_kind="monitor_alert"))

        # Inbound classification + passphrase masking + non-text labels
        self.assertEqual(
            classify_inbound_notification(msg_type="text", filter_category="gray_enroll", content="SECRET_KEYWORD_999"),
            ("gray_enroll", "测试名单", "测试名单口令消息，内容不展示"),
        )
        self.assertEqual(
            classify_inbound_notification(msg_type="text", filter_category="emergency", content="电梯停电"),
            ("emergency", "紧急私信", "电梯停电"),
        )
        self.assertEqual(
            classify_inbound_notification(msg_type="text", filter_category="feedback", content="建议延长开放时间"),
            ("feedback", "意见反馈", "建议延长开放时间"),
        )
        self.assertEqual(
            classify_inbound_notification(msg_type="image", filter_category="unsupported", content=""),
            ("media", "图片消息", "[图片消息]"),
        )
        self.assertEqual(
            classify_inbound_notification(msg_type="text", filter_category="greeting", content="你好"),
            ("greeting", "读者问候", "你好"),
        )
        self.assertEqual(
            classify_inbound_notification(msg_type="text", filter_category="question", content="几点开馆"),
            ("inbound", "新私信", "几点开馆"),
        )
        self.assertEqual(build_inbox_target_url(88), "/dashboard/librarian?view=inbox#inbox-88")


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
        self.assertEqual(fb_item["reason_label"], "需人工解答")
        self.assertEqual(fb_item["stage_path"], "tier2_fallback")
        self.assertIn(
            fb_item["target_url"],
            (
                f"/dashboard/librarian?view=cases#case-{fb_case.case_id}",
                f"/dashboard/librarian?view=cases&focus_case={fb_case.case_id}#case-{fb_case.case_id}",
            ),
        )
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
        self.store.merge_enabled = False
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
                await pipeline.wait_for_idle()
            finally:
                await pipeline.stop()

        asyncio.run(_run())

        polled = self.store.poll_manual_reply_notifications(after_id=cursor)
        self.assertEqual(polled["open_count"], 1)
        self.assertEqual(len(polled["items"]), 1)
        self.assertEqual(polled["items"][0]["reason_code"], "fallback")
        self.assertEqual(polled["items"][0]["reason_label"], "需人工解答")
        self.assertNotIn("openid-reader-99", json.dumps(polled, ensure_ascii=False))

    def test_inbound_message_poll_filters_events_masks_gray_enroll_and_paginates(self):
        init = self.store.poll_inbound_message_notifications(after_seq=None)
        self.assertEqual(init["latest_seq"], 0)
        self.assertEqual(init["items"], [])
        self.assertFalse(init["has_more"])

        # An old reader message still sets the bootstrap cursor after a week of inactivity.
        historical_epoch = 1_700_000_000.0
        historical = self.store.ingest_event(
            {
                "to_user": "acct-1",
                "from_user": "secret-openid-hist",
                "msg_type": "text",
                "msg_id": "msg-hist-1",
                "content": "历史消息",
            },
            FilterDecision(category="question", reason="normal", normalized_text="历史消息"),
            received_at_epoch=historical_epoch,
        )
        self.store.ingest_event(
            {
                "to_user": "acct-1",
                "from_user": "secret-openid-hist",
                "msg_type": "event",
                "event": "VIEW",
                "content": "",
            },
            FilterDecision(category="event", reason="event_push", normalized_text=""),
        )
        boot = self.store.poll_inbound_message_notifications(after_seq=None, now_epoch=historical_epoch + 8 * 86400)
        self.assertEqual(boot["latest_seq"], historical.seq)
        self.assertEqual(boot["items"], [])
        cursor = boot["latest_seq"]

        # New WeChat menu event -> MUST be excluded
        self.store.ingest_event(
            {
                "to_user": "acct-1",
                "from_user": "secret-openid-menu",
                "msg_type": "event",
                "event": "VIEW",
                "content": "",
            },
            FilterDecision(category="event", reason="event_push", normalized_text=""),
        )
        # 1) Regular text question
        q_ing = self.store.ingest_event(
            {
                "to_user": "acct-1",
                "from_user": "secret-openid-q",
                "msg_type": "text",
                "msg_id": "msg-inb-1",
                "content": "请问图书馆周末几点闭馆？",
            },
            FilterDecision(category="question", reason="normal", normalized_text="请问图书馆周末几点闭馆？"),
        )
        # 2) Gray enroll secret -> content MUST be masked
        self.store.ingest_event(
            {
                "to_user": "acct-1",
                "from_user": "secret-openid-gray",
                "msg_type": "text",
                "msg_id": "msg-inb-2",
                "content": "TOP_SECRET_GRAY_PASSPHRASE_2026",
            },
            FilterDecision(category="gray_enroll", reason="gray_enroll_keyword", normalized_text=""),
        )
        # 3) Non-text image message
        self.store.ingest_event(
            {
                "to_user": "acct-1",
                "from_user": "secret-openid-img",
                "msg_type": "image",
                "msg_id": "msg-inb-3",
                "content": "",
            },
            FilterDecision(category="unsupported", reason="non_text", normalized_text=""),
        )
        # 4) Emergency message (creates staff_case atomically)
        emg_ing = self.store.ingest_event(
            {
                "to_user": "acct-1",
                "from_user": "secret-openid-emg",
                "msg_type": "text",
                "msg_id": "msg-inb-4",
                "content": "三楼漏水了请尽快处理",
            },
            FilterDecision(category="emergency", reason="emergency_keyword", normalized_text="三楼漏水了请尽快处理"),
        )

        # Paginate 2 at a time
        page1 = self.store.poll_inbound_message_notifications(after_seq=cursor, limit=2)
        self.assertTrue(page1["has_more"])
        self.assertEqual(len(page1["items"]), 2)
        self.assertEqual(page1["latest_seq"], page1["items"][-1]["seq"])

        page2 = self.store.poll_inbound_message_notifications(after_seq=page1["latest_seq"], limit=2)
        self.assertFalse(page2["has_more"])
        self.assertEqual(len(page2["items"]), 2)

        all_items = page1["items"] + page2["items"]
        self.assertEqual(
            [(it["reason_code"], it["reason_label"]) for it in all_items],
            [
                ("inbound", "新私信"),
                ("gray_enroll", "测试名单"),
                ("media", "图片消息"),
                ("emergency", "紧急私信"),
            ],
        )
        self.assertEqual(all_items[0]["target_url"], f"/dashboard/librarian?view=inbox#inbox-{q_ing.seq}")
        self.assertEqual(all_items[1]["message_preview"], "测试名单口令消息，内容不展示")
        self.assertEqual(all_items[2]["message_preview"], "[图片消息]")
        self.assertEqual(all_items[3]["staff_case_id"], emg_ing.staff_case_id)
        self.assertEqual(
            all_items[3]["target_url"],
            f"/dashboard/librarian?view=cases&focus_case={emg_ing.staff_case_id}#case-{emg_ing.staff_case_id}",
        )

        # Strict PII & secret redaction check
        serialized = json.dumps({"p1": page1, "p2": page2}, ensure_ascii=False)
        self.assertNotIn("secret-openid", serialized)
        self.assertNotIn("acct-1", serialized)
        self.assertNotIn("TOP_SECRET_GRAY_PASSPHRASE_2026", serialized)

        # Next poll after page2 is empty
        empty_next = self.store.poll_inbound_message_notifications(after_seq=page2["latest_seq"])
        self.assertEqual(empty_next["items"], [])
        self.assertFalse(empty_next["has_more"])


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
            department="circulation",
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

        for bad_inb_url in (
            "/dashboard/notifications/poll?after_inbound_id=-1",
            "/dashboard/notifications/poll?after_inbound_id=abc",
            "/dashboard/notifications/poll?after_inbound_id=0&after_inbound_id=1",
        ):
            bad_inb = self.client.request(
                "GET",
                bad_inb_url,
                headers={"authorization": _basic_auth("admin", "admin-test-password")},
            )
            self.assertEqual(bad_inb.status_code, 400, msg=bad_inb_url)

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
        self.assertEqual(
            data["items"][0]["target_url"],
            f"/dashboard/librarian?view=cases&focus_case={case.case_id}#case-{case.case_id}",
        )
        self.assertNotIn("openid-secret-xyz", ok_admin.text)

        ok_staff = self.client.request(
            "GET",
            "/dashboard/notifications/poll?after_id=0",
            headers={"authorization": _basic_auth("duty_staff", "duty-password")},
        )
        self.assertEqual(ok_staff.status_code, 200)

        # Inbound message stream via after_inbound_id=0 with PII & passphrase redaction
        inb_msg = self.store.ingest_event(
            {
                "to_user": "acct-1",
                "from_user": "openid-inb-secret",
                "msg_type": "text",
                "msg_id": "msg-route-inb-1",
                "content": "请问如何续借图书？",
            },
            FilterDecision(category="question", reason="normal", normalized_text="请问如何续借图书？"),
        )
        self.store.ingest_event(
            {
                "to_user": "acct-1",
                "from_user": "openid-inb-secret",
                "msg_type": "text",
                "msg_id": "msg-route-inb-gray",
                "content": "SECRET_GRAY_CODE_XYZ",
            },
            FilterDecision(category="gray_enroll", reason="gray_enroll_keyword", normalized_text=""),
        )
        inb_resp = self.client.request(
            "GET",
            "/dashboard/notifications/poll?after_inbound_id=0",
            headers={"authorization": _basic_auth("duty_staff", "duty-password")},
        )
        self.assertEqual(inb_resp.status_code, 200)
        inb_data = json.loads(inb_resp.text)
        self.assertEqual(inb_data["inbound_has_more"], False)
        self.assertEqual(len(inb_data["inbound_items"]), 2)
        self.assertEqual(inb_data["inbound_items"][0]["seq"], inb_msg.seq)
        self.assertEqual(
            inb_data["inbound_items"][0]["target_url"],
            f"/dashboard/librarian?view=inbox#inbox-{inb_msg.seq}",
        )
        self.assertEqual(inb_data["inbound_items"][1]["message_preview"], "测试名单口令消息，内容不展示")
        self.assertNotIn("openid-inb-secret", inb_resp.text)
        self.assertNotIn("SECRET_GRAY_CODE_XYZ", inb_resp.text)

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
            self.assertIn('id="dashboard-notif-levels"', resp.text, msg=path)
            self.assertIn('data-notif-level="1"', resp.text, msg=path)
            self.assertIn('data-notif-level="2"', resp.text, msg=path)
            self.assertIn('data-notif-level="3"', resp.text, msg=path)
            self.assertIn('id="dashboard-notif-toasts"', resp.text, msg=path)
            self.assertIn('data-notif-open-badge', resp.text, msg=path)
            self.assertIn(NOTIFICATION_SCRIPT, resp.text, msg=path)
            self.assertIn(expected_hash, resp.headers["content-security-policy"], msg=path)

        # Verify case anchor ID and inbox anchor ID exist on librarian workbench
        inb_anchor = self.store.ingest_event(
            {
                "to_user": "acct-1",
                "from_user": "openid-anchor-inb",
                "msg_type": "text",
                "msg_id": "msg-anchor-inb-1",
                "content": "测试私信锚点定位",
            },
            FilterDecision(category="question", reason="normal", normalized_text="测试私信锚点定位"),
        )
        lib_page = self.client.request(
            "GET",
            "/dashboard/librarian",
            headers={"authorization": _basic_auth("admin", "admin-test-password")},
        )
        self.assertIn(f'id="case-{case.case_id}"', lib_page.text)
        self.assertIn(f'id="inbox-{inb_anchor.seq}"', lib_page.text)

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

    def test_stale_notification_tab_cannot_poll_under_another_account_or_department(self):
        staff_auth = {"authorization": _basic_auth("duty_staff", "duty-password")}
        self.store.create_dashboard_user(
            username="duty_peer", password="peer-password", display_name="另一位馆员",
            role="librarian", permissions=(PERM_VIEW_WORKBENCH,), department="circulation",
        )
        peer_auth = {"authorization": _basic_auth("duty_peer", "peer-password")}
        review_auth = {"authorization": _basic_auth("reviewer_only", "reviewer-password")}

        def page_scope(auth, path="/dashboard/librarian"):
            page = self.client.request("GET", path, headers=auth)
            self.assertEqual(page.status_code, 200)
            attr = re.search(r' data-notification-scope="([^"]+)"', page.text)
            self.assertIsNotNone(attr)
            return attr[1]

        def poll(auth, scope, path="/dashboard/notifications/poll"):
            return self.client.request("GET", path, headers={**auth, "X-Dashboard-Notification-Scope": scope})

        staff_scope = page_scope(staff_auth)
        peer_scope = page_scope(peer_auth)
        self.assertEqual(poll(staff_auth, staff_scope).status_code, 200)
        self.assertEqual(poll(peer_auth, staff_scope).status_code, 403)

        announcement = self.store.create_announcement(
            title="合成公告", content="仅供通知测试", author_username="admin",
        )
        receipt = self.client.request(
            "POST", "/dashboard/announcements/read",
            headers={**staff_auth, "origin": "https://dashboard.example", "content-type": "application/x-www-form-urlencoded"},
            body=f"publish_seqs={announcement['publish_seq']}".encode(),
        )
        self.assertEqual(receipt.status_code, 200)
        self.assertEqual(json.loads(poll(staff_auth, staff_scope).text)["announcement_unread_count"], 0)
        self.assertEqual(json.loads(poll(peer_auth, peer_scope).text)["announcement_unread_count"], 1)

        self.store.update_dashboard_user("duty_staff", department="subject")
        self.assertEqual(poll(staff_auth, staff_scope).status_code, 403)
        self.assertEqual(poll(staff_auth, page_scope(staff_auth)).status_code, 200)

        feedback_scope = page_scope(review_auth, "/dashboard/staff-feedback")
        feedback_path = "/dashboard/staff-feedback/updates"
        self.assertEqual(poll(review_auth, feedback_scope, feedback_path).status_code, 200)
        self.assertEqual(poll(peer_auth, feedback_scope, feedback_path).status_code, 403)

    def test_notification_client_js_burst_pagination_and_db_reset_cursor(self):
        import shutil
        import subprocess

        node_bin = shutil.which("node")
        self.assertIsNotNone(node_bin, "node is required to execute NOTIFICATION_SCRIPT cursor test")

        harness = r"""
const fs = require('fs');
const scriptSrc = fs.readFileSync(0, 'utf8');

function runScenario(initialCursor, responses, { storage = {}, scope = null } = {}) {
  if (initialCursor !== null) {
    storage['library_dashboard_notif_cursor_v1'] = String(initialCursor);
  }
  const fetchedUrls = [];
  const fetchedScopes = [];
  const nativeCalls = [];
  let respIdx = 0;
  let scheduledCallback = null;

  function makeEl(attrs) {
    const el = {
      attributes: Object.assign({}, attrs || {}),
      children: [],
      get firstChild() { return this.children[0] || null; },
      textContent: '',
      hidden: false,
      disabled: false,
      title: '',
      className: '',
      href: '',
      classList: { toggle() {}, add() {}, remove() {} },
      getAttribute(k) { return k in this.attributes ? this.attributes[k] : null; },
      setAttribute(k, v) { this.attributes[k] = String(v); },
      addEventListener() {},
      appendChild(c) { c.parentNode = this; this.children.push(c); return c; },
      removeChild(c) { const i = this.children.indexOf(c); if (i >= 0) this.children.splice(i, 1); },
      querySelector() { return null; },
    };
    return el;
  }

  const bar = makeEl({
    'data-poll-url': '/dashboard/notifications/poll',
    'data-icon-url': '/icon.png',
    'data-initial-open': '0',
    'data-initial-emergency': '0',
    'data-notification-scope': scope,
  });
  const elements = {
    'dashboard-notif-bar': bar,
    'dashboard-notif-toggle': makeEl(),
    'dashboard-notif-label': makeEl(),
    'dashboard-notif-test': makeEl(),
    'dashboard-notif-toasts': makeEl(),
  };

  function FakeNotification(title, opts) {
    nativeCalls.push({ title, body: opts && opts.body, tag: opts && opts.tag });
  }
  FakeNotification.permission = 'granted';
  FakeNotification.requestPermission = () => Promise.resolve('granted');

  global.window = {
    Notification: FakeNotification,
    isSecureContext: true,
    localStorage: {
      getItem(k) { return Object.prototype.hasOwnProperty.call(storage, k) ? storage[k] : null; },
      setItem(k, v) { storage[k] = String(v); },
    },
    location: { href: 'https://dashboard.example/dashboard/librarian', pathname: '/dashboard/librarian', hash: '' },
    addEventListener() {},
    focus() {},
  };
  global.document = {
    title: 'Dashboard',
    hidden: false,
    getElementById(id) { return elements[id] || null; },
    querySelector() { return makeEl(); },
    createElement() { return makeEl(); },
    addEventListener() {},
  };
  global.setTimeout = (fn, ms) => {
    if (ms === 5000 || ms >= 10000) scheduledCallback = fn;
    return 1;
  };
  global.clearTimeout = () => {};
  global.fetch = (url, options) => {
    fetchedUrls.push(url);
    fetchedScopes.push(options.headers['X-Dashboard-Notification-Scope']);
    const payload = responses[respIdx++];
    if (payload === null) return Promise.resolve({ ok: false, status: 403 });
    return Promise.resolve({
      ok: true,
      status: 200,
      json: () => Promise.resolve(payload),
    });
  };

  eval(scriptSrc);

  return (async () => {
    // Wait microtasks for initial pollOnce()
    for (let i = 0; i < 10; i++) await Promise.resolve();
    while (respIdx < responses.length && scheduledCallback) {
      const fn = scheduledCallback;
      scheduledCallback = null;
      fn();
      for (let i = 0; i < 10; i++) await Promise.resolve();
    }
    return {
      fetchedUrls,
      fetchedScopes,
      nativeCalls,
      toastBodies: elements['dashboard-notif-toasts'].children.flatMap((card) =>
        card.children.filter((el) => el.className === 'notif-toast-body').map((el) => el.textContent)),
      finalCursor: storage['library_dashboard_notif_cursor_v1'],
    };
  })();
}

(async () => {
  // Scenario 1: >20 burst (25 items: first page 101..120 with latest_id=125, second page 121..125)
  const page1 = [];
  for (let i = 101; i <= 120; i++) {
    page1.push({ notification_id: i, case_id: i, reason_code: 'staff_todo', reason_label: '待人工回复', message_preview: 'msg ' + i });
  }
  const page2 = [];
  for (let i = 121; i <= 125; i++) {
    page2.push({ notification_id: i, case_id: i, reason_code: 'staff_todo', reason_label: '待人工回复', message_preview: 'msg ' + i });
  }
  const burst = await runScenario(100, [
    { latest_id: 125, open_count: 25, emergency_count: 0, items: page1 },
    { latest_id: 125, open_count: 25, emergency_count: 0, items: page2 },
  ]);

  // Scenario 2: has_more=true with smaller page size
  const hasMore = await runScenario(10, [
    { latest_id: 30, has_more: true, open_count: 2, emergency_count: 0, items: [
      { notification_id: 11, case_id: 11, reason_code: 'fallback', reason_label: '智能客服兜底', message_preview: 'a' },
      { notification_id: 12, case_id: 12, reason_code: 'fallback', reason_label: '智能客服兜底', message_preview: 'b' },
    ]},
    { latest_id: 30, has_more: false, open_count: 2, emergency_count: 0, items: [
      { notification_id: 30, case_id: 30, reason_code: 'fallback', reason_label: '智能客服兜底', message_preview: 'c' },
    ]},
  ]);

  // Scenario 3: DB reset (client cursor=500, server latest_id=3 -> resets to 3, then receives item 4)
  const dbReset = await runScenario(500, [
    { latest_id: 3, open_count: 0, emergency_count: 0, items: [] },
    { latest_id: 4, open_count: 1, emergency_count: 0, items: [
      { notification_id: 4, case_id: 4, reason_code: 'emergency', reason_label: '紧急事项', message_preview: 'after reset' },
    ]},
  ]);

  // Scenario 4: Multi-tab race where another tab advances localStorage cursor to 100 while this tab
  // receives a truncated (has_more=true) older page with latest_id=25 < 100 -> MUST NOT rewind cursor!
  const multiTabNoRewind = await (async () => {
    const store = {
      library_dashboard_notif_enabled_v1: '1',
      library_dashboard_notif_cursor_v1: '10',
    };
    const fetchedUrls = [];
    const nativeCalls = [];
    function mkEl(attrs) {
      return {
        attributes: Object.assign({}, attrs || {}),
        textContent: '',
        hidden: false,
        disabled: false,
        title: '',
        className: '',
        classList: { toggle() {}, add() {}, remove() {} },
        getAttribute(k) { return k in this.attributes ? this.attributes[k] : null; },
        setAttribute(k, v) { this.attributes[k] = String(v); },
        addEventListener() {},
        appendChild(c) { c.parentNode = this; return c; },
        removeChild() {},
        querySelector() { return null; },
      };
    }
    const bar = mkEl({
      'data-poll-url': '/dashboard/notifications/poll',
      'data-icon-url': '/icon.png',
      'data-initial-open': '0',
      'data-initial-emergency': '0',
    });
    const elems = {
      'dashboard-notif-bar': bar,
      'dashboard-notif-toggle': mkEl(),
      'dashboard-notif-label': mkEl(),
      'dashboard-notif-test': mkEl(),
      'dashboard-notif-toasts': mkEl(),
    };
    function FakeNotif(title, opts) { nativeCalls.push({ title, opts }); }
    FakeNotif.permission = 'granted';
    global.window = {
      Notification: FakeNotif,
      isSecureContext: true,
      localStorage: {
        getItem(k) { return Object.prototype.hasOwnProperty.call(store, k) ? store[k] : null; },
        setItem(k, v) { store[k] = String(v); },
      },
      location: { href: 'https://dashboard.example/dashboard/librarian', pathname: '/dashboard/librarian', hash: '' },
      addEventListener() {},
      focus() {},
    };
    global.document = {
      title: 'Test',
      hidden: false,
      getElementById(id) { return elems[id] || null; },
      querySelector() { return mkEl(); },
      createElement() { return mkEl(); },
      addEventListener() {},
    };
    global.setTimeout = () => 1;
    global.clearTimeout = () => {};
    global.fetch = (url) => {
      fetchedUrls.push(url);
      // Simulate another tab advancing localStorage cursor to 100 while fetch is in flight
      store.library_dashboard_notif_cursor_v1 = '100';
      return Promise.resolve({
        ok: true,
        status: 200,
        json: () => Promise.resolve({
          latest_id: 25,
          has_more: true,
          open_count: 5,
          emergency_count: 0,
          items: [
            { notification_id: 11, case_id: 11, reason_code: 'fallback', reason_label: '智能客服兜底', message_preview: 'old' },
          ],
        }),
      });
    };
    eval(scriptSrc);
    for (let j = 0; j < 10; j++) await Promise.resolve();
    return { fetchedUrls, nativeCalls, finalCursor: store.library_dashboard_notif_cursor_v1 };
  })();

  // Old shared storage and another account's later polls must not skip this department's event.
  const storage = { library_dashboard_notif_cursor_v1: '999', library_dashboard_notif_level_v1: '1' };
  const staff = { storage, scope: 'staff-circulation' };
  const other = { storage, scope: 'admin-all' };
  const newDepartment = { storage, scope: 'staff-subject' };
  const bootstrap = {
    latest_id: 10, inbound_latest_id: 11, monitor_latest_id: 12,
    announcement_latest_seq: 13, staff_feedback_latest_id: 14,
  };
  const delta = {
    latest_id: 100, inbound_latest_id: 101, monitor_latest_id: 102,
    announcement_latest_seq: 103, staff_feedback_latest_id: 104,
    items: [{ notification_id: 15, case_id: 7, reason_code: 'staff_todo', message_preview: '合成部门待办' }],
  };
  const staffFirst = await runScenario(null, [bootstrap], staff);
  const otherAccount = await runScenario(null, [bootstrap, delta], other);
  const staffReturn = await runScenario(null, [delta], staff);
  const sameScopeTab = await runScenario(null, [delta], staff);
  const moved = await runScenario(null, [delta], newDepartment);
  const staleTab = await runScenario(null, [null, delta], staff);
  console.log(JSON.stringify({ burst, hasMore, dbReset, multiTabNoRewind,
    staffFirst, otherAccount, staffReturn, sameScopeTab, moved, staleTab }));
})();
"""
        proc = subprocess.run(
            [node_bin, "-e", harness],
            input=NOTIFICATION_SCRIPT,
            text=True,
            capture_output=True,
            check=True,
            timeout=10,
        )
        out = json.loads(proc.stdout)

        # Burst: first poll advances to 120 (not 125!), second poll requests after_id=120 and catches 121..125
        self.assertEqual(
            out["burst"]["fetchedUrls"],
            [
                "/dashboard/notifications/poll?after_id=100",
                "/dashboard/notifications/poll?after_id=120",
            ],
        )
        self.assertEqual(out["burst"]["finalCursor"], "125")
        self.assertEqual(len(out["burst"]["nativeCalls"]), 2)
        self.assertIn("20 条", out["burst"]["nativeCalls"][0]["title"])
        self.assertIn("5 条", out["burst"]["nativeCalls"][1]["title"])

        # Explicit has_more=true: advances only to max item ID (12), then polls after_id=12
        self.assertEqual(
            out["hasMore"]["fetchedUrls"],
            [
                "/dashboard/notifications/poll?after_id=10",
                "/dashboard/notifications/poll?after_id=12",
            ],
        )
        self.assertEqual(out["hasMore"]["finalCursor"], "30")
        self.assertEqual(len(out["hasMore"]["nativeCalls"]), 2)

        # DB reset: cursor=500 with latest_id=3 resets to 3, next poll requests after_id=3 and notifies item 4
        self.assertEqual(
            out["dbReset"]["fetchedUrls"],
            [
                "/dashboard/notifications/poll?after_id=500",
                "/dashboard/notifications/poll?after_id=3",
            ],
        )
        self.assertEqual(out["dbReset"]["finalCursor"], "4")
        self.assertEqual(len(out["dbReset"]["nativeCalls"]), 1)
        self.assertIn("紧急事项", out["dbReset"]["nativeCalls"][0]["title"])

        # Multi-tab truncated page: cursor stays at 100 (NOT rewound to 25) and no duplicate alerts fire
        self.assertEqual(out["multiTabNoRewind"]["finalCursor"], "100")
        self.assertEqual(out["multiTabNoRewind"]["nativeCalls"], [])

        poll_path = "/dashboard/notifications/poll"
        baseline_poll = f"{poll_path}?after_id=10&after_monitor_id=12&after_inbound_id=11&after_announcement_seq=13&after_staff_feedback_id=14"
        self.assertEqual(out["staffFirst"]["fetchedUrls"], [poll_path])
        self.assertEqual(out["otherAccount"]["fetchedUrls"], [poll_path, baseline_poll])
        self.assertEqual(out["staffReturn"]["fetchedUrls"], [baseline_poll])
        self.assertEqual(out["staffReturn"]["fetchedScopes"], ["staff-circulation"])
        staff_call, = out["staffReturn"]["nativeCalls"]
        other_call, = out["otherAccount"]["nativeCalls"]
        self.assertNotIn("合成部门待办", staff_call["body"])
        self.assertEqual(out["staffReturn"]["toastBodies"], ["合成部门待办"])
        self.assertNotEqual(staff_call["tag"], other_call["tag"])
        self.assertEqual(out["sameScopeTab"]["fetchedUrls"], [
            f"{poll_path}?after_id=100&after_monitor_id=102&after_inbound_id=101&after_announcement_seq=103&after_staff_feedback_id=104",
        ])
        self.assertEqual(out["sameScopeTab"]["nativeCalls"], [])
        self.assertEqual(out["moved"]["fetchedUrls"], [poll_path])
        self.assertEqual(out["staleTab"]["fetchedScopes"], ["staff-circulation"])
        self.assertEqual(out["staleTab"]["nativeCalls"], [])

    def test_notification_url_helper_and_client_js_focus_case_normalization(self):
        import shutil
        import subprocess
        from support_backend.notifications import build_case_target_url

        self.assertEqual(
            build_case_target_url(42),
            "/dashboard/librarian?view=cases&focus_case=42#case-42",
        )
        node_bin = shutil.which("node")
        self.assertIsNotNone(node_bin)
        harness = r"""
const fs = require('fs');
const scriptSrc = fs.readFileSync(0, 'utf8');
const toastHrefs = [];
const clickNavUrls = [];
function makeEl(attrs) {
  const listeners = {};
  return {
    attributes: Object.assign({}, attrs || {}),
    children: [],
    textContent: '',
    hidden: false,
    disabled: false,
    title: '',
    className: '',
    href: '',
    classList: { toggle() {}, add() {}, remove() {} },
    getAttribute(k) { return k in this.attributes ? this.attributes[k] : null; },
    setAttribute(k, v) { this.attributes[k] = String(v); },
    addEventListener(ev, fn) { listeners[ev] = fn; },
    trigger(ev, e) { if (listeners[ev]) listeners[ev](e); },
    appendChild(c) { c.parentNode = this; this.children.push(c); return c; },
    removeChild(c) { const i = this.children.indexOf(c); if (i >= 0) this.children.splice(i, 1); },
    querySelector() { return null; },
  };
}
const toasts = makeEl();
const bar = makeEl({
  'data-poll-url': '/dashboard/notifications/poll',
  'data-icon-url': '/icon.png',
  'data-initial-open': '0',
  'data-initial-emergency': '0',
});
const elements = {
  'dashboard-notif-bar': bar,
  'dashboard-notif-toggle': makeEl(),
  'dashboard-notif-label': makeEl(),
  'dashboard-notif-test': makeEl(),
  'dashboard-notif-toasts': toasts,
};
const createdLinks = [];
function FakeNotification(title, opts) {}
FakeNotification.permission = 'granted';
const loc = {
  _href: 'https://dashboard.example/dashboard/admin',
  get href() { return this._href; },
  set href(v) { this._href = v; clickNavUrls.push(v); },
  pathname: '/dashboard/admin',
  hash: '',
};
global.window = {
  Notification: FakeNotification,
  isSecureContext: true,
  localStorage: {
    _s: { library_dashboard_notif_cursor_v1: '10' },
    getItem(k) { return Object.prototype.hasOwnProperty.call(this._s, k) ? this._s[k] : null; },
    setItem(k, v) { this._s[k] = String(v); },
  },
  location: loc,
  addEventListener() {},
  focus() {},
};
global.document = {
  title: 'Admin',
  hidden: false,
  getElementById(id) { return elements[id] || null; },
  querySelector() { return makeEl(); },
  createElement(tag) {
    const el = makeEl();
    if (tag === 'a') createdLinks.push(el);
    return el;
  },
  addEventListener() {},
};
global.setTimeout = () => 1;
global.clearTimeout = () => {};
global.fetch = () => Promise.resolve({
  ok: true,
  status: 200,
  json: () => Promise.resolve({
    latest_id: 11,
    open_count: 1,
    emergency_count: 0,
    items: [{
      notification_id: 11,
      case_id: 77,
      reason_code: 'fallback',
      reason_label: '智能客服兜底',
      message_preview: '测试翻页定位',
      target_url: '/dashboard/librarian?view=cases#case-77',
    }],
  }),
});
eval(scriptSrc);
(async () => {
  for (let i = 0; i < 10; i++) await Promise.resolve();
  createdLinks.forEach((a) => {
    toastHrefs.push(a.href);
    a.trigger('click', { preventDefault() {} });
  });
  console.log(JSON.stringify({ toastHrefs, clickNavUrls }));
})();
"""
        proc = subprocess.run(
            [node_bin, "-e", harness],
            input=NOTIFICATION_SCRIPT,
            text=True,
            capture_output=True,
            check=True,
            timeout=10,
        )
        out = json.loads(proc.stdout)
        self.assertEqual(out["toastHrefs"], ["/dashboard/librarian?view=cases&focus_case=77#case-77"])
        self.assertEqual(
            out["clickNavUrls"],
            ["https://dashboard.example/dashboard/librarian?view=cases&focus_case=77#case-77"],
        )

    def test_notice_toast_script_injected_and_csp_hashed_for_all_authenticated_pages(self):
        notice_hash = f"'sha256-{NOTICE_TOAST_SCRIPT_SHA256}'"
        for path in ("/dashboard/admin", "/dashboard/librarian", "/dashboard/presets", "/dashboard/admin/models"):
            resp = self.client.request(
                "GET",
                path,
                headers={"authorization": _basic_auth("admin", "admin-test-password")},
            )
            self.assertEqual(resp.status_code, 200, msg=path)
            self.assertIn('id="dashboard-notif-toasts"', resp.text, msg=path)
            self.assertIn(NOTICE_TOAST_SCRIPT, resp.text, msg=path)
            self.assertIn(notice_hash, resp.headers["content-security-policy"], msg=path)

        # Reviewer-only user also receives the in-page notice toast region & script (without polling script)
        presets_page = self.client.request(
            "GET",
            "/dashboard/presets",
            headers={"authorization": _basic_auth("reviewer_only", "reviewer-password")},
        )
        self.assertEqual(presets_page.status_code, 200)
        self.assertIn('id="dashboard-notif-toasts"', presets_page.text)
        self.assertIn(NOTICE_TOAST_SCRIPT, presets_page.text)
        self.assertIn(notice_hash, presets_page.headers["content-security-policy"])
        self.assertNotIn(NOTIFICATION_SCRIPT, presets_page.text)

        # Login page keeps inline form error without notice toast script
        login_page = self.client.request("GET", "/dashboard/login")
        self.assertEqual(login_page.status_code, 200)
        self.assertNotIn(NOTICE_TOAST_SCRIPT, login_page.text)

    def test_notice_toast_client_js_promotes_page_notices_without_browser_notification(self):
        import shutil
        import subprocess

        node_bin = shutil.which("node")
        self.assertIsNotNone(node_bin, "node is required to execute NOTICE_TOAST_SCRIPT test")

        harness = r"""
const fs = require('fs');
const scriptSrc = fs.readFileSync(0, 'utf8');

function mkEl(tag) {
  const attrs = {};
  const listeners = {};
  const el = {
    tagName: (tag || 'div').toUpperCase(),
    id: '',
    className: '',
    textContent: '',
    value: '',
    type: '',
    href: '',
    style: {},
    hidden: false,
    open: false,
    focused: false,
    children: [],
    parentNode: null,
    get firstChild() { return this.children[0] || null; },
    appendChild(c) { c.parentNode = this; this.children.push(c); return c; },
    removeChild(c) {
      const idx = this.children.indexOf(c);
      if (idx >= 0) this.children.splice(idx, 1);
      c.parentNode = null;
      return c;
    },
    setAttribute(k, v) { attrs[k] = String(v); if (k === 'id') this.id = String(v); },
    getAttribute(k) { return k in attrs ? attrs[k] : null; },
    hasAttribute(k) { return k in attrs; },
    removeAttribute(k) { delete attrs[k]; },
    addEventListener(ev, fn) { (listeners[ev] = listeners[ev] || []).push(fn); },
    trigger(ev, payload) {
      const evt = Object.assign({ target: this, defaultPrevented: false, preventDefault() { this.defaultPrevented = true; } }, payload || {});
      (listeners[ev] || []).forEach((fn) => fn(evt));
      return evt;
    },
    showModal() { this.open = true; this.setAttribute('open', ''); },
    close() { this.open = false; this.removeAttribute('open'); },
    focus() { this.focused = true; },
    classList: {
      contains(cls) { return el.className.split(/\s+/).includes(cls); },
    },
  };
  return el;
}

function mkNotice(classes, role, text, insideCard, extraAttrs) {
  const el = mkEl('p');
  el.className = classes.join(' ');
  el.textContent = text;
  if (role) el.setAttribute('role', role);
  if (extraAttrs) {
    Object.keys(extraAttrs).forEach((k) => el.setAttribute(k, extraAttrs[k]));
  }
  el.closest = (sel) => (insideCard ? { tagName: 'SECTION' } : null);
  return el;
}

const okNotice = mkNotice(['form-notice'], 'status', '模型配置已保存并立即热生效。', false);
const warnNotice = mkNotice(['form-notice', 'form-notice--warn'], 'status', '部分字段已使用默认值。', false);
const errNotice = mkNotice(
  ['form-notice', 'form-notice--error'],
  'alert',
  '发布被驳回：未通过 AI 双审校验。',
  false,
  {
    'data-feedback-title': 'AI 终审未通过',
    'data-feedback-details': JSON.stringify(['包含隐私字段', '修改建议：删除学号后重试']),
  }
);
const inlineCardNotice = mkNotice(['form-notice', 'form-notice--error'], 'alert', '语料缺口提示', true);
const keepModalCard = mkNotice(
  ['models-probe-card', 'models-probe-card--ok'],
  'status',
  '卡片原文',
  true,
  {
    'data-feedback-modal': '1',
    'data-feedback-keep': '1',
    'data-feedback-kind': 'success',
    'data-feedback-title': '模型连通测试成功',
    'data-feedback-message': '目标模型连通正常',
    'data-feedback-details': JSON.stringify(['deepseek-chat · 耗时 412 ms']),
  }
);

const body = mkEl('body');
const themeNextInput = mkEl('input');
themeNextInput.value = '/dashboard/presets?tab=draft&result=ai-rejected&draft_id=9';
const mainEl = {
  querySelectorAll(sel) {
    if (sel.includes('.form-notice')) return [okNotice, warnNotice, errNotice, inlineCardNotice, keepModalCard];
    return [];
  },
};

let nativeNotifCalls = 0;
const replacedUrls = [];
const winListeners = {};

global.URL = URL;
global.location = { href: 'https://dashboard.example/dashboard/presets?tab=draft&result=ai-rejected&draft_id=9', pathname: '/dashboard/presets' };
global.history = {
  state: null,
  replaceState(st, t, url) { replacedUrls.push(url); },
};
global.window = {
  Notification: function () { nativeNotifCalls += 1; },
  addEventListener(ev, fn) { (winListeners[ev] = winListeners[ev] || []).push(fn); },
};
global.document = {
  body,
  documentElement: body,
  activeElement: null,
  getElementById(id) {
    if (id === 'main-content') return mainEl;
    if (id === 'dashboard-feedback-dialog') {
      return body.children.find((c) => c.id === id) || null;
    }
    return null;
  },
  querySelector(sel) {
    if (sel.includes('theme-switcher')) return themeNextInput;
    return null;
  },
  querySelectorAll() { return []; },
  createElement(tag) { return mkEl(tag); },
  createElementNS(ns, tag) { return mkEl(tag); },
  addEventListener() {},
};

eval(scriptSrc);

const dlg = body.children.find((c) => c.id === 'dashboard-feedback-dialog');
function snapshot() {
  const shell = dlg.children[0];
  const head = shell.children[0];
  const dBody = shell.children[1];
  const foot = shell.children[2];
  return {
    open: dlg.open,
    className: dlg.className,
    role: dlg.getAttribute('role'),
    title: head.children[1].children[0].textContent,
    message: dBody.children[0].textContent,
    detailsHidden: dBody.children[1].hidden,
    details: dBody.children[1].children[0].children.map((li) => li.textContent),
    queueNote: foot.children[0].textContent,
    okLabel: foot.children[1].textContent,
  };
}

const steps = [];
steps.push(snapshot());
const okBtn = dlg.children[0].children[2].children[1];
okBtn.trigger('click');
steps.push(snapshot());
okBtn.trigger('click');
steps.push(snapshot());
okBtn.trigger('click');
steps.push(snapshot());
okBtn.trigger('click');
const closedAfterAll = !dlg.open;

console.log(JSON.stringify({
  nativeNotifCalls,
  steps,
  closedAfterAll,
  replacedUrls,
  themeNextAfter: themeNextInput.value,
  promotedFlags: [
    okNotice.hidden && okNotice.getAttribute('data-promoted-toast') === '1',
    warnNotice.hidden && warnNotice.getAttribute('data-promoted-toast') === '1',
    errNotice.hidden && errNotice.getAttribute('data-promoted-toast') === '1',
  ],
  keepCardStillVisible: !keepModalCard.hidden && keepModalCard.getAttribute('data-promoted-toast') === '1',
  inlineCardUntouched: !inlineCardNotice.hidden && inlineCardNotice.getAttribute('data-promoted-toast') === null,
}));
"""
        proc = subprocess.run(
            [node_bin, "-e", harness],
            input=NOTICE_TOAST_SCRIPT,
            text=True,
            capture_output=True,
            check=True,
            timeout=10,
        )
        out = json.loads(proc.stdout)
        self.assertEqual(out["nativeNotifCalls"], 0)
        self.assertEqual(len(out["steps"]), 4)
        # 1) success
        self.assertTrue(out["steps"][0]["open"])
        self.assertEqual(out["steps"][0]["className"], "feedback-dialog feedback-dialog--success")
        self.assertEqual(out["steps"][0]["role"], "dialog")
        self.assertEqual(out["steps"][0]["title"], "操作成功")
        self.assertEqual(out["steps"][0]["message"], "模型配置已保存并立即热生效。")
        self.assertEqual(out["steps"][0]["okLabel"], "下一条")
        # 2) warn
        self.assertEqual(out["steps"][1]["className"], "feedback-dialog feedback-dialog--warn")
        self.assertEqual(out["steps"][1]["title"], "操作提示")
        # 3) error with custom title + details
        self.assertEqual(out["steps"][2]["className"], "feedback-dialog feedback-dialog--error feedback-dialog--rich")
        self.assertEqual(out["steps"][2]["role"], "alertdialog")
        self.assertEqual(out["steps"][2]["title"], "AI 终审未通过")
        self.assertFalse(out["steps"][2]["detailsHidden"])
        self.assertEqual(out["steps"][2]["details"], ["包含隐私字段", "修改建议：删除学号后重试"])
        # 4) explicit data-feedback-modal card kept visible on page
        self.assertEqual(out["steps"][3]["title"], "模型连通测试成功")
        self.assertEqual(out["steps"][3]["details"], ["deepseek-chat · 耗时 412 ms"])
        self.assertEqual(out["steps"][3]["okLabel"], "知道了")
        self.assertTrue(out["closedAfterAll"])
        self.assertEqual(out["promotedFlags"], [True, True, True])
        self.assertTrue(out["keepCardStillVisible"])
        self.assertTrue(out["inlineCardUntouched"])
        # Transient result/draft_id params stripped while tab=draft preserved
        self.assertEqual(out["replacedUrls"], ["/dashboard/presets?tab=draft"])
        self.assertEqual(out["themeNextAfter"], "/dashboard/presets?tab=draft")

    def test_feedback_modal_loading_progress_and_form_interception_in_node(self):
        import shutil
        import subprocess

        node_bin = shutil.which("node")
        self.assertIsNotNone(node_bin, "node is required to execute NOTICE_TOAST_SCRIPT loading test")

        harness = r"""
const fs = require('fs');
const scriptSrc = fs.readFileSync(0, 'utf8');

function mkEl(tag) {
  const attrs = {};
  const listeners = {};
  const el = {
    tagName: (tag || 'div').toUpperCase(),
    id: '',
    className: '',
    textContent: '',
    value: '',
    type: '',
    href: '',
    disabled: false,
    style: {},
    hidden: false,
    open: false,
    children: [],
    parentNode: null,
    get firstChild() { return this.children[0] || null; },
    appendChild(c) { c.parentNode = this; this.children.push(c); return c; },
    removeChild(c) {
      const idx = this.children.indexOf(c);
      if (idx >= 0) this.children.splice(idx, 1);
      c.parentNode = null;
      return c;
    },
    setAttribute(k, v) { attrs[k] = String(v); if (k === 'id') this.id = String(v); },
    getAttribute(k) { return k in attrs ? attrs[k] : null; },
    hasAttribute(k) { return k in attrs; },
    removeAttribute(k) { delete attrs[k]; },
    addEventListener(ev, fn) { (listeners[ev] = listeners[ev] || []).push(fn); },
    trigger(ev, payload) {
      const evt = Object.assign({ target: this, defaultPrevented: false, preventDefault() { this.defaultPrevented = true; } }, payload || {});
      (listeners[ev] || []).forEach((fn) => fn(evt));
      return evt;
    },
    showModal() { this.open = true; this.setAttribute('open', ''); },
    close() { this.open = false; this.removeAttribute('open'); },
    focus() {},
    click() { el.clicked = true; },
    classList: {
      contains(cls) { return el.className.split(/\s+/).includes(cls); },
    },
  };
  return el;
}

const body = mkEl('body');
const winListeners = {};
const timeouts = [];
const intervals = [];
const allForms = [];
let nowMs = 1000;
const origDateNow = Date.now;
Date.now = () => nowMs;

const downloaded = [];
global.setTimeout = (fn, ms) => { const id = timeouts.length + 1; timeouts.push({ id, fn, ms, cleared: false }); return id; };
global.clearTimeout = (id) => { const t = timeouts.find((x) => x.id === id); if (t) t.cleared = true; };
global.setInterval = (fn, ms) => { const id = intervals.length + 1; intervals.push({ id, fn, ms, cleared: false }); return id; };
global.clearInterval = (id) => { const t = intervals.find((x) => x.id === id); if (t) t.cleared = true; };
global.location = { href: 'https://dashboard.example/dashboard/presets?tab=draft', pathname: '/dashboard/presets' };
global.history = { state: null, replaceState() {} };

let nextFetchResponse = null;
global.window = {
  URL: {
    createObjectURL(blob) { return 'blob:mock-1'; },
    revokeObjectURL() {},
  },
  Blob: function MockBlob() {},
  FormData: function MockFormData() {
    this.forEach = (cb) => cb('yes', 'include_media');
  },
  URLSearchParams: URLSearchParams,
  fetch(url, opts) { return Promise.resolve(nextFetchResponse); },
  addEventListener(ev, fn) { (winListeners[ev] = winListeners[ev] || []).push(fn); },
};
global.document = {
  body,
  documentElement: body,
  activeElement: null,
  getElementById(id) {
    if (id === 'main-content') return { querySelectorAll() { return []; } };
    if (id === 'dashboard-feedback-dialog') return body.children.find((c) => c.id === id) || null;
    return null;
  },
  querySelectorAll(sel) {
    if (sel.includes('data-feedback-submitting')) {
      return allForms.filter((f) => f.getAttribute('data-feedback-submitting') === '1');
    }
    return [];
  },
  createElement(tag) {
    const el = mkEl(tag);
    if (tag === 'a') {
      el.click = () => downloaded.push({ href: el.href, download: el.getAttribute('download') });
    }
    return el;
  },
  createElementNS(ns, tag) { return mkEl(tag); },
  addEventListener() {},
};

eval(scriptSrc);

function dispatchWin(ev, payload) {
  const evt = Object.assign({ defaultPrevented: false, preventDefault() { this.defaultPrevented = true; } }, payload || {});
  (winListeners[ev] || []).forEach((fn) => fn(evt));
  return evt;
}

// 1) Slow submit (AI 终审并发布生效) opens loading modal immediately, blocks cancel & duplicate submit, does NOT disable submitter
const slowForm = mkEl('form');
slowForm.setAttribute('method', 'post');
slowForm.setAttribute('action', '/dashboard/presets/drafts/5/save');
allForms.push(slowForm);
const publishBtn = mkEl('button');
publishBtn.textContent = 'AI 终审并发布生效';
publishBtn.setAttribute('data-pending-immediate', '1');
publishBtn.setAttribute('data-pending-title', '正在进行 AI 终审并发布');
publishBtn.setAttribute('data-pending-desc', '正在调用 AI 审核模型校验，请耐心等待。');
publishBtn.form = slowForm;

const ev1 = dispatchWin('submit', { target: slowForm, submitter: publishBtn });
const dlg = body.children.find((c) => c.id === 'dashboard-feedback-dialog');
const shell = dlg.children[0];
const head = shell.children[0];
const dBody = shell.children[1];
const foot = shell.children[2];

// Advance clock 2.5s and tick interval
nowMs = 3500;
intervals[intervals.length - 1].fn();
const elapsedText25 = head.children[1].children[1].textContent;

// Try Escape cancel while loading -> must be prevented & stay open
const cancelEv = dlg.trigger('cancel');
const stillOpenAfterCancel = dlg.open;

// Try duplicate submit -> prevented!
const dupEv = dispatchWin('submit', { target: slowForm, submitter: publishBtn });

// Non-persisted initial pageshow must NOT close an active loading modal; bfcache pageshow (persisted: true) MUST reset
dispatchWin('pageshow', { persisted: false });
const stillOpenAfterInitialPageshow = dlg.open;
dispatchWin('pageshow', { persisted: true });
const closedAfterPageshow = !dlg.open;
const submittingCleared = slowForm.getAttribute('data-feedback-submitting') === null;

// 2) Fast POST form waits 220ms before opening loading modal
const fastForm = mkEl('form');
fastForm.setAttribute('method', 'post');
allForms.push(fastForm);
const saveBtn = mkEl('button');
saveBtn.textContent = '保存修改';
saveBtn.form = fastForm;
dispatchWin('submit', { target: fastForm, submitter: saveBtn });
const openBeforeDelay = dlg.open;
const lastTimeout = timeouts[timeouts.length - 1];
lastTimeout.fn();
const openAfterDelay = dlg.open;
const fastTitle = head.children[1].children[0].textContent;
dispatchWin('pageshow', { persisted: true });

// 3) Theme switcher & defaultPrevented submit must NOT open modal
const themeForm = mkEl('form');
themeForm.className = 'theme-switcher';
themeForm.setAttribute('method', 'post');
dispatchWin('submit', { target: themeForm });
const openAfterTheme = dlg.open;

const preventedForm = mkEl('form');
preventedForm.setAttribute('method', 'post');
dispatchWin('submit', { target: preventedForm, defaultPrevented: true });
const openAfterPrevented = dlg.open;

// 4) Download form (history/backup) uses fetch, triggers blob download, and reflects X-Backup-Media-Truncated
const backupForm = mkEl('form');
backupForm.setAttribute('method', 'post');
backupForm.setAttribute('action', '/dashboard/admin/history/backup');
backupForm.setAttribute('data-download-submit', '1');
backupForm.setAttribute('data-pending-immediate', '1');
backupForm.setAttribute('data-pending-title', '正在打包历史数据备份');
allForms.push(backupForm);

function makeHeaders(map) {
  const lowered = {};
  Object.keys(map).forEach((k) => { lowered[k.toLowerCase()] = map[k]; });
  return { get: (k) => (Object.prototype.hasOwnProperty.call(lowered, String(k).toLowerCase()) ? lowered[String(k).toLowerCase()] : null) };
}

function flushDownload() {
  return Promise.resolve().then(() => new Promise((r) => origDateNow && setImmediate(r)));
}

(async () => {
  // 4a) X-Backup-Media-Truncated: 0 -> normal green success modal
  nextFetchResponse = {
    ok: true,
    status: 200,
    headers: makeHeaders({
      'Content-Disposition': 'attachment; filename="backup-2026.zip"',
      'X-Backup-Media-Truncated': '0',
    }),
    blob: () => Promise.resolve({ size: 128 }),
  };
  const dlEv = dispatchWin('submit', { target: backupForm });
  await flushDownload();
  const afterDl = {
    prevented: dlEv.defaultPrevented,
    downloaded: downloaded.slice(),
    title: head.children[1].children[0].textContent,
    message: dBody.children[0].textContent,
    className: dlg.className,
    submittingCleared: backupForm.getAttribute('data-feedback-submitting') === null,
  };

  // 4b) X-Backup-Media-Truncated: 3 -> warn modal reporting omitted images before history clear
  nextFetchResponse = {
    ok: true,
    status: 200,
    headers: makeHeaders({
      'Content-Disposition': 'attachment; filename="backup-partial-2026.zip"',
      'X-Backup-Media-Truncated': '3',
    }),
    blob: () => Promise.resolve({ size: 256 }),
  };
  const dlTruncEv = dispatchWin('submit', { target: backupForm });
  await flushDownload();
  const afterDlTruncated = {
    prevented: dlTruncEv.defaultPrevented,
    downloaded: downloaded.slice(-1),
    title: head.children[1].children[0].textContent,
    message: dBody.children[0].textContent,
    className: dlg.className,
    submittingCleared: backupForm.getAttribute('data-feedback-submitting') === null,
  };

  // 4c) Unknown counts still allow downloads, but must not imply all images were saved.
  const afterDlInvalidHdr = [];
  for (const value of [null, '-2', '3x', '9007199254740993']) {
    const fields = {'Content-Disposition': 'attachment; filename="backup-invalid-hdr.zip"'};
    if (value !== null) fields['X-Backup-Media-Truncated'] = value;
    nextFetchResponse = {
      ok: true, status: 200, headers: makeHeaders(fields),
      blob: () => Promise.resolve({ size: 64 }),
    };
    const before = downloaded.length;
    dispatchWin('submit', { target: backupForm });
    await flushDownload();
    afterDlInvalidHdr.push({
      value, downloaded: downloaded.slice(before),
      message: dBody.children[0].textContent,
      className: dlg.className,
    });
  }

  const conflict = '无法恢复「presets/1. ' + 'long-name-'.repeat(15) + 'guide.md」。请检查文件内容。';
  nextFetchResponse = {ok: false, status: 409, text: () => Promise.resolve(conflict)};
  const beforeConflict = downloaded.length;
  dispatchWin('submit', { target: backupForm });
  await flushDownload();
  const conflictResult = {
    message: dBody.children[0].textContent,
    role: dlg.getAttribute('role'),
    retry: backupForm.getAttribute('data-feedback-submitting') === null,
    downloaded: downloaded.slice(beforeConflict),
  };

  // 5) Public API: loading -> error transition
  window.__dashboardFeedback.showLoading('正在发送微信回复', '请稍候');
  const apiLoadingBusy = dlg.getAttribute('aria-busy') === 'true';
  window.__dashboardFeedback.showError('发送失败', '微信接口返回超时');
  const apiErrorRole = dlg.getAttribute('role');
  const apiErrorMsg = dBody.children[0].textContent;

  console.log(JSON.stringify({
    firstSubmitAllowed: !ev1.defaultPrevented,
    submitterRemainedEnabled: !publishBtn.disabled,
    loadingClass: 'feedback-dialog feedback-dialog--loading',
    elapsedText25,
    cancelBlocked: cancelEv.defaultPrevented && stillOpenAfterCancel,
    duplicateBlocked: dupEv.defaultPrevented,
    stillOpenAfterInitialPageshow,
    closedAfterPageshow,
    submittingCleared,
    openBeforeDelay,
    delayMs: lastTimeout.ms,
    openAfterDelay,
    fastTitle,
    openAfterTheme,
    openAfterPrevented,
    afterDl,
    afterDlTruncated,
    afterDlInvalidHdr,
    conflictResult,
    apiLoadingBusy,
    apiErrorRole,
    apiErrorMsg,
  }));
})();
"""
        proc = subprocess.run(
            [node_bin, "-e", harness],
            input=NOTICE_TOAST_SCRIPT,
            text=True,
            capture_output=True,
            check=True,
            timeout=10,
        )
        out = json.loads(proc.stdout)
        self.assertTrue(out["firstSubmitAllowed"])
        self.assertTrue(out["submitterRemainedEnabled"])
        self.assertEqual(out["elapsedText25"], "已等待 2.5 秒")
        self.assertTrue(out["cancelBlocked"])
        self.assertTrue(out["duplicateBlocked"])
        self.assertTrue(out["stillOpenAfterInitialPageshow"])
        self.assertTrue(out["closedAfterPageshow"])
        self.assertTrue(out["submittingCleared"])
        self.assertFalse(out["openBeforeDelay"])
        self.assertEqual(out["delayMs"], 220)
        self.assertTrue(out["openAfterDelay"])
        self.assertEqual(out["fastTitle"], "正在执行：保存修改")
        self.assertFalse(out["openAfterTheme"])
        self.assertFalse(out["openAfterPrevented"])
        self.assertTrue(out["afterDl"]["prevented"])
        self.assertEqual(out["afterDl"]["downloaded"], [{"href": "blob:mock-1", "download": "backup-2026.zip"}])
        self.assertEqual(out["afterDl"]["title"], "备份已打包并开始下载")
        self.assertIn("backup-2026.zip", out["afterDl"]["message"])
        self.assertEqual(out["afterDl"]["className"], "feedback-dialog feedback-dialog--success")
        self.assertTrue(out["afterDl"]["submittingCleared"])
        self.assertTrue(out["afterDlTruncated"]["prevented"])
        self.assertEqual(
            out["afterDlTruncated"]["downloaded"],
            [{"href": "blob:mock-1", "download": "backup-partial-2026.zip"}],
        )
        self.assertEqual(out["afterDlTruncated"]["title"], "备份已下载（部分图片已略过）")
        self.assertEqual(out["afterDlTruncated"]["className"], "feedback-dialog feedback-dialog--warn")
        self.assertIn("backup-partial-2026.zip", out["afterDlTruncated"]["message"])
        warning = out["afterDlTruncated"]["message"]
        self.assertIn("3 张图片未打包", warning)
        self.assertIn("64 MB", warning)
        self.assertIn("文件不可读", warning)
        self.assertIn("历史发生变更", warning)
        self.assertIn("清空历史前", warning)
        self.assertTrue(out["afterDlTruncated"]["submittingCleared"])
        self.assertEqual(len(out["afterDlInvalidHdr"]), 4)
        for result in out["afterDlInvalidHdr"]:
            with self.subTest(header=result["value"]):
                self.assertEqual([f["download"] for f in result["downloaded"]], ["backup-invalid-hdr.zip"])
                self.assertEqual(result["className"], "feedback-dialog feedback-dialog--warn")
                self.assertIn("无法确认", result["message"])
                self.assertIn("backup-manifest.json", result["message"])
                self.assertIn("清空历史前", result["message"])
        self.assertIn("presets/1. " + "long-name-" * 15 + "guide.md", out["conflictResult"]["message"])
        self.assertEqual(out["conflictResult"]["role"], "alertdialog")
        self.assertTrue(out["conflictResult"]["retry"])
        self.assertEqual(out["conflictResult"]["downloaded"], [])
        self.assertTrue(out["apiLoadingBusy"])
        self.assertEqual(out["apiErrorRole"], "alertdialog")
        self.assertEqual(out["apiErrorMsg"], "微信接口返回超时")

    def test_feedback_modal_server_markup_for_ai_review_learned_backup_and_probe(self):
        from support_backend.dashboard_models import _render_probe_result_card

        draft = self.store.create_preset_draft(
            mode="create",
            preset_id="preset_test_modal",
            title="测试模板",
            aliases=("测试提问",),
            applicability="通用咨询",
            body="测试回复内容",
            created_by="admin",
        )
        did = int(draft["draft_id"])
        self.store.set_preset_draft_review(
            did,
            ai_review_status="rejected",
            reasons=("内容疑似包含个案信息", "未说明适用范围"),
            suggestion="请改为通用规则并删除个案细节",
            reviewed_by="admin",
        )

        auth_hdr = {"authorization": _basic_auth("admin", "admin-test-password")}
        rejected_page = self.client.request(
            "GET",
            f"/dashboard/presets?tab=draft&result=ai-rejected&draft_id={did}",
            headers=auth_hdr,
        )
        self.assertEqual(rejected_page.status_code, 200)
        self.assertIn('data-feedback-title="AI 终审未通过"', rejected_page.text)
        self.assertIn("内容疑似包含个案信息", rejected_page.text)
        self.assertIn("修改建议：请改为通用规则并删除个案细节", rejected_page.text)
        self.assertIn('data-pending-immediate="1"', rejected_page.text)
        self.assertIn('data-pending-title="正在进行 AI 终审并发布"', rejected_page.text)

        published_page = self.client.request(
            "GET",
            "/dashboard/presets?tab=published&result=published",
            headers=auth_hdr,
        )
        self.assertEqual(published_page.status_code, 200)
        self.assertIn('data-feedback-title="AI 终审通过并已发布"', published_page.text)

        learned_page = self.client.request(
            "GET",
            "/dashboard/presets?tab=learned&result=approved",
            headers=auth_hdr,
        )
        self.assertEqual(learned_page.status_code, 200)
        self.assertIn('<p class="form-notice" role="status">规则已批准并立即生效。</p>', learned_page.text)

        admin_page = self.client.request("GET", "/dashboard/admin", headers=auth_hdr)
        self.assertEqual(admin_page.status_code, 200)
        self.assertIn('data-download-submit="1"', admin_page.text)
        self.assertIn('data-pending-title="正在打包历史数据备份"', admin_page.text)

        probe_html = _render_probe_result_card(
            {
                "ok": False,
                "model_id": "deepseek-main",
                "model_name": "deepseek-chat",
                "protocol": "openai_chat",
                "duration_ms": 1240,
                "message": "连接超时",
            }
        )
        self.assertIn('data-feedback-modal="1"', probe_html)
        self.assertIn('data-feedback-keep="1"', probe_html)
        self.assertIn('data-feedback-kind="error"', probe_html)
        self.assertIn('data-feedback-title="模型连通测试失败"', probe_html)

    def test_service_down_notifications_skip_degraded_fallback_and_dedupe(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = SupportStore(Path(tmpdir) / "support.db")
            try:
                # 1) Initial ok & degraded -> cursor init returns no items
                store.record_service_health_checks([
                    {"service_key": "cloud_hosting", "status": "ok", "summary": "ok"},
                    {"service_key": "rag_llm_api", "status": "degraded", "summary": "slow"},
                ])
                init = store.poll_service_down_notifications(after_check_id=None)
                self.assertEqual(init["items"], [])
                cur = init["latest_check_id"]
                self.assertGreater(cur, 0)

                # 2) Degraded + down-with-fallback -> NO alert
                store.record_service_health_checks([
                    {"service_key": "wechat_api", "status": "degraded", "summary": "slow"},
                    {
                        "service_key": "rag_llm_api",
                        "status": "down",
                        "error_code": "http_502",
                        "summary": "primary down",
                        "detail": {"has_fallback": True},
                    },
                ])
                r1 = store.poll_service_down_notifications(after_check_id=cur)
                self.assertEqual(r1["items"], [])
                cur = r1["latest_check_id"]

                # 3) Truly down (no fallback) -> triggers 1 alert
                store.record_service_health_checks([
                    {
                        "service_key": "cloud_hosting",
                        "status": "down",
                        "error_code": "http_503",
                        "summary": "cloud 503",
                    },
                ])
                r2 = store.poll_service_down_notifications(after_check_id=cur)
                self.assertEqual(len(r2["items"]), 1)
                self.assertEqual(r2["items"][0]["service_key"], "cloud_hosting")
                self.assertEqual(r2["items"][0]["target_url"], "/dashboard/admin/monitor")
                cur = r2["latest_check_id"]

                # 4) Consecutive down for same service -> deduplicated (0 alerts)
                store.record_service_health_checks([
                    {
                        "service_key": "cloud_hosting",
                        "status": "down",
                        "error_code": "http_503",
                        "summary": "still down",
                    },
                ])
                r3 = store.poll_service_down_notifications(after_check_id=cur)
                self.assertEqual(r3["items"], [])
                cur = r3["latest_check_id"]

                # 5) Recovery (ok) then down again -> triggers new alert
                store.record_service_health_checks([
                    {"service_key": "cloud_hosting", "status": "ok", "summary": "recovered"},
                    {"service_key": "cloud_hosting", "status": "down", "error_code": "timeout", "summary": "down again"},
                ])
                r4 = store.poll_service_down_notifications(after_check_id=cur)
                self.assertEqual(len(r4["items"]), 1)
                self.assertEqual(r4["items"][0]["error_code"], "timeout")
                self.assertFalse(r4["has_more"])
            finally:
                store.close()

    def test_service_down_notifications_do_not_drop_after_many_suppressed_downs_and_paginate(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = SupportStore(Path(tmpdir) / "support.db")
            try:
                # Baseline: services start healthy, except relay_pipeline starts already down
                store.record_service_health_checks([
                    {"service_key": "rag_llm_api", "status": "ok", "summary": "ok"},
                    {"service_key": "wechat_api", "status": "ok", "summary": "ok"},
                    {"service_key": "cloud_hosting", "status": "ok", "summary": "ok"},
                    {"service_key": "sqlite_store", "status": "ok", "summary": "ok"},
                    {"service_key": "relay_pipeline", "status": "down", "error_code": "pre_down", "summary": "already down"},
                ])
                cur = store.poll_service_down_notifications(after_check_id=None)["latest_check_id"]

                # Insert >30 suppressed down checks (20 fallback-covered + 20 consecutive down = 40 suppressed)
                suppressed = []
                for idx in range(20):
                    suppressed.append({
                        "service_key": "rag_llm_api",
                        "status": "down",
                        "error_code": f"fb_{idx}",
                        "summary": "primary down with fallback",
                        "detail": {"has_fallback": True},
                    })
                    suppressed.append({
                        "service_key": "relay_pipeline",
                        "status": "down",
                        "error_code": f"dup_{idx}",
                        "summary": "still down",
                    })
                store.record_service_health_checks(suppressed)

                # Then a fresh critical no-fallback ok -> down transition occurs after all 40 suppressed rows
                store.record_service_health_checks([
                    {
                        "service_key": "wechat_api",
                        "status": "down",
                        "error_code": "wx_503",
                        "summary": "微信接口不可用",
                    },
                    {"service_key": "cloud_hosting", "status": "ok", "summary": "healthy"},
                ])
                polled = store.poll_service_down_notifications(after_check_id=cur, limit=10)
                self.assertFalse(polled["has_more"])
                self.assertEqual([it["service_key"] for it in polled["items"]], ["wechat_api"])
                self.assertEqual(polled["items"][0]["error_code"], "wx_503")
                cur = polled["latest_check_id"]

                # Next poll sees no new alerts
                self.assertEqual(store.poll_service_down_notifications(after_check_id=cur)["items"], [])

                # Paginate five ongoing outages interleaved with suppressed downs, limit=2.
                burst = []
                service_keys = ("cloud_hosting", "sqlite_store", "decision_api", "rag_embedding_api", "rag_index")
                for round_i, service_key in enumerate(service_keys):
                    burst.append({
                        "service_key": "rag_llm_api",
                        "status": "down",
                        "error_code": "fb_noise",
                        "summary": "fallback noise",
                        "detail": {"has_fallback": True},
                    })
                    burst.append({
                        "service_key": service_key,
                        "status": "down",
                        "error_code": f"outage_{round_i}",
                        "summary": f"outage #{round_i}",
                    })
                    burst.append({
                        "service_key": service_key,
                        "status": "down",
                        "error_code": f"outage_{round_i}_dup",
                        "summary": "consecutive down",
                    })
                burst.append({"service_key": "wechat_api", "status": "ok", "summary": "trailing ok"})
                saved_burst = store.record_service_health_checks(burst)
                global_max = saved_burst[-1].check_id

                collected: list[str] = []
                page_cur = cur
                p1 = store.poll_service_down_notifications(after_check_id=page_cur, limit=2)
                self.assertTrue(p1["has_more"])
                self.assertEqual(len(p1["items"]), 2)
                self.assertEqual(p1["latest_check_id"], p1["items"][-1]["check_id"])
                self.assertLess(p1["latest_check_id"], global_max)
                collected.extend(it["error_code"] for it in p1["items"])

                p2 = store.poll_service_down_notifications(after_check_id=p1["latest_check_id"], limit=2)
                self.assertTrue(p2["has_more"])
                self.assertEqual(len(p2["items"]), 2)
                self.assertEqual(p2["latest_check_id"], p2["items"][-1]["check_id"])
                collected.extend(it["error_code"] for it in p2["items"])

                p3 = store.poll_service_down_notifications(after_check_id=p2["latest_check_id"], limit=2)
                self.assertFalse(p3["has_more"])
                self.assertEqual(len(p3["items"]), 1)
                self.assertEqual(p3["latest_check_id"], global_max)
                collected.extend(it["error_code"] for it in p3["items"])

                self.assertEqual(collected, [f"outage_{i}" for i in range(5)])
            finally:
                store.close()

    def test_monitor_poll_skips_outages_that_ended_before_delivery(self) -> None:
        rows = self.store.record_service_health_checks([
            {"service_key": "wechat_api", "status": "ok"},
            {"service_key": "wechat_api", "status": "down", "error_code": "timeout"},
            {"service_key": "decision_api", "status": "down", "error_code": "timeout"},
            {"service_key": "rag_llm_api", "status": "down", "error_code": "http_503"},
            {"service_key": "wechat_api", "status": "ok"},
            {"service_key": "decision_api", "status": "degraded"},
            {"service_key": "rag_llm_api", "status": "down", "detail": {"has_fallback": True}},
        ])
        response = self.client.request(
            "GET",
            f"/dashboard/notifications/poll?after_id=0&after_monitor_id={rows[0].check_id}",
            headers={"authorization": _basic_auth("admin", "admin-test-password")},
        )
        self.assertEqual(response.status_code, 200)
        body = json.loads(response.text)
        self.assertEqual(body["monitor_alerts"], [])
        self.assertEqual(body["monitor_latest_id"], rows[-1].check_id)
        self.assertFalse(body["monitor_has_more"])

    def test_monitor_cursor_endpoint_and_client_js_pagination_and_no_rewind(self) -> None:
        import shutil
        import subprocess

        # Verify HTTP endpoint exposes monitor_has_more alongside monitor_latest_id and monitor_alerts
        self.store.record_service_health_checks([
            {"service_key": "wechat_api", "status": "ok", "summary": "ok"},
            {"service_key": "wechat_api", "status": "down", "error_code": "err_1", "summary": "down"},
        ])
        resp = self.client.request(
            "GET",
            "/dashboard/notifications/poll?after_id=0&after_monitor_id=0",
            headers={"authorization": _basic_auth("admin", "admin-test-password")},
        )
        self.assertEqual(resp.status_code, 200)
        body = json.loads(resp.text)
        self.assertIn("monitor_has_more", body)
        self.assertFalse(body["monitor_has_more"])
        self.assertEqual(len(body["monitor_alerts"]), 1)

        node_bin = shutil.which("node")
        self.assertIsNotNone(node_bin, "node is required to execute NOTIFICATION_SCRIPT monitor cursor test")

        harness = r"""
const fs = require('fs');
const scriptSrc = fs.readFileSync(0, 'utf8');

function runMonScenario(initialMon, responses, onFetch) {
  const storage = { library_dashboard_notif_cursor_v1: '0' };
  if (initialMon !== null) storage['library_dashboard_monitor_cursor_v1'] = String(initialMon);
  const fetchedUrls = [];
  const nativeCalls = [];
  let idx = 0;
  let scheduled = null;
  function mkEl(attrs) {
    return {
      attributes: Object.assign({}, attrs || {}),
      children: [],
      get firstChild() { return this.children[0] || null; },
      textContent: '',
      hidden: false,
      disabled: false,
      title: '',
      className: '',
      href: '',
      classList: { toggle() {}, add() {}, remove() {} },
      getAttribute(k) { return k in this.attributes ? this.attributes[k] : null; },
      setAttribute(k, v) { this.attributes[k] = String(v); },
      addEventListener() {},
      appendChild(c) { c.parentNode = this; this.children.push(c); return c; },
      removeChild() {},
      querySelector() { return null; },
    };
  }
  const bar = mkEl({
    'data-poll-url': '/dashboard/notifications/poll',
    'data-icon-url': '/icon.png',
    'data-initial-open': '0',
    'data-initial-emergency': '0',
  });
  const elems = {
    'dashboard-notif-bar': bar,
    'dashboard-notif-toggle': mkEl(),
    'dashboard-notif-label': mkEl(),
    'dashboard-notif-test': mkEl(),
    'dashboard-notif-toasts': mkEl(),
  };
  function FakeNotif(title, opts) { nativeCalls.push({ title, body: opts && opts.body, tag: opts && opts.tag }); }
  FakeNotif.permission = 'granted';
  global.window = {
    Notification: FakeNotif,
    isSecureContext: true,
    localStorage: {
      getItem(k) { return Object.prototype.hasOwnProperty.call(storage, k) ? storage[k] : null; },
      setItem(k, v) { storage[k] = String(v); },
    },
    location: { href: 'https://dashboard.example/dashboard/admin', pathname: '/dashboard/admin', hash: '' },
    addEventListener() {},
    focus() {},
  };
  global.document = {
    title: 'Admin',
    hidden: false,
    getElementById(id) { return elems[id] || null; },
    querySelector() { return mkEl(); },
    createElement() { return mkEl(); },
    addEventListener() {},
  };
  global.setTimeout = (fn, ms) => { if (ms === 5000) scheduled = fn; return 1; };
  global.clearTimeout = () => {};
  global.fetch = (url) => {
    fetchedUrls.push(url);
    if (onFetch) onFetch(storage, idx);
    const payload = responses[idx++];
    return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve(payload) });
  };
  eval(scriptSrc);
  return (async () => {
    for (let i = 0; i < 10; i++) await Promise.resolve();
    while (idx < responses.length && scheduled) {
      const fn = scheduled;
      scheduled = null;
      fn();
      for (let i = 0; i < 10; i++) await Promise.resolve();
    }
    return { fetchedUrls, nativeCalls, finalMonCursor: storage['library_dashboard_monitor_cursor_v1'] };
  })();
}

(async () => {
  // 1) Paginated monitor_has_more=true advances only to last returned check_id, then catches next page
  const paged = await runMonScenario(10, [
    {
      latest_id: 0, open_count: 0, emergency_count: 0, items: [],
      monitor_latest_id: 20, monitor_has_more: true,
      monitor_alerts: [
        { check_id: 15, service_key: 'wechat_api', service_name: '微信公众平台 API', summary: 'down 1' },
        { check_id: 20, service_key: 'cloud_hosting', service_name: '微信云托管转发服务', summary: 'down 2' },
      ],
    },
    {
      latest_id: 0, open_count: 0, emergency_count: 0, items: [],
      monitor_latest_id: 50, monitor_has_more: false,
      monitor_alerts: [
        { check_id: 35, service_key: 'sqlite_store', service_name: 'SQLite 存储', summary: 'down 3' },
      ],
    },
  ]);

  // 2) Multi-tab race: another tab advances monCursor to 100 while truncated page (latest=20, has_more=true) returns
  const multiTab = await runMonScenario(10, [
    {
      latest_id: 0, open_count: 0, emergency_count: 0, items: [],
      monitor_latest_id: 20, monitor_has_more: true,
      monitor_alerts: [
        { check_id: 15, service_key: 'wechat_api', service_name: '微信公众平台 API', summary: 'old' },
      ],
    },
  ], (storage) => { storage['library_dashboard_monitor_cursor_v1'] = '100'; });

  // 3) DB reset (has_more=false, monitor_latest_id < effMon) still resets monCursor cleanly
  const reset = await runMonScenario(500, [
    { latest_id: 0, open_count: 0, emergency_count: 0, items: [], monitor_latest_id: 3, monitor_has_more: false, monitor_alerts: [] },
  ]);

  console.log(JSON.stringify({ paged, multiTab, reset }));
})();
"""
        proc = subprocess.run(
            [node_bin, "-e", harness],
            input=NOTIFICATION_SCRIPT,
            text=True,
            capture_output=True,
            check=True,
            timeout=10,
        )
        out = json.loads(proc.stdout)
        self.assertEqual(
            out["paged"]["fetchedUrls"],
            [
                "/dashboard/notifications/poll?after_id=0&after_monitor_id=10",
                "/dashboard/notifications/poll?after_id=0&after_monitor_id=20",
            ],
        )
        self.assertEqual(out["paged"]["finalMonCursor"], "50")
        self.assertEqual(len(out["paged"]["nativeCalls"]), 2)
        self.assertEqual(out["multiTab"]["finalMonCursor"], "100")
        self.assertEqual(out["multiTab"]["nativeCalls"], [])
        self.assertEqual(out["reset"]["finalMonCursor"], "3")

    def test_service_down_notifications_interleaved_streaks_and_bounded_prev_queries(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = SupportStore(Path(tmpdir) / "support.db")
            try:
                # Seed baseline: relay_pipeline already down, cloud_hosting & wechat_api ok
                store.record_service_health_checks([
                    {"service_key": "relay_pipeline", "status": "down", "error_code": "init_down", "summary": "down"},
                    {"service_key": "cloud_hosting", "status": "ok", "summary": "ok"},
                    {"service_key": "wechat_api", "status": "ok", "summary": "ok"},
                ])
                cur = store.poll_service_down_notifications(after_check_id=None)["latest_check_id"]

                # Build >600 rows (>1 scan batch of 500) combining long consecutive down streaks,
                # fallback-covered downs, and interleaved ok -> down -> down -> ok -> down transitions.
                records = []
                for idx in range(300):
                    records.append({
                        "service_key": "relay_pipeline",
                        "status": "down",
                        "error_code": f"still_down_{idx}",
                        "summary": "still down",
                    })
                    records.append({
                        "service_key": "rag_llm_api",
                        "status": "down",
                        "error_code": f"fb_down_{idx}",
                        "summary": "down with fallback",
                        "detail": {"has_fallback": True},
                    })
                # Interleaved transitions across cloud_hosting and wechat_api
                records.extend([
                    {"service_key": "cloud_hosting", "status": "down", "error_code": "ch_1", "summary": "cloud down 1"},
                    {"service_key": "cloud_hosting", "status": "down", "error_code": "ch_1_dup", "summary": "dup"},
                    {"service_key": "wechat_api", "status": "degraded", "summary": "slow"},
                    {"service_key": "wechat_api", "status": "down", "error_code": "wx_1", "summary": "wx down 1"},
                    {"service_key": "cloud_hosting", "status": "ok", "summary": "recovered"},
                    {"service_key": "cloud_hosting", "status": "down", "error_code": "ch_2", "summary": "cloud down 2"},
                    {"service_key": "relay_pipeline", "status": "ok", "summary": "recovered"},
                    {"service_key": "relay_pipeline", "status": "down", "error_code": "rp_2", "summary": "relay down 2"},
                    {"service_key": "relay_pipeline", "status": "down", "error_code": "rp_2_dup", "summary": "dup"},
                ])
                store.record_service_health_checks(records)

                prev_lookups: list[str] = []

                def _trace(sql: str) -> None:
                    if "WHERE service_key =" in sql and "check_id <" in sql:
                        prev_lookups.append(sql)

                store._conn.set_trace_callback(_trace)
                try:
                    res = store.poll_service_down_notifications(after_check_id=cur, limit=10)
                finally:
                    store._conn.set_trace_callback(None)

                self.assertFalse(res["has_more"])
                self.assertEqual(
                    [(it["service_key"], it["error_code"]) for it in res["items"]],
                    [
                        ("wechat_api", "wx_1"),
                        ("cloud_hosting", "ch_2"),
                        ("relay_pipeline", "rp_2"),
                    ],
                )
                # At most 1 prior-status seed query per distinct service_key seen first as 'down'
                # (relay_pipeline, rag_llm_api, cloud_hosting = 3; wechat_api saw 'degraded' first = 0)
                self.assertLessEqual(len(prev_lookups), 3)
            finally:
                store.close()

    def test_service_down_notifications_alert_when_fallback_removed_during_outage(self) -> None:
        # 1) Same-poll transition: down(has_fallback=True) -> down(no fallback) -> down(no fallback)
        self.store.record_service_health_checks([
            {"service_key": "rag_llm_api", "status": "ok", "summary": "ok"},
            {"service_key": "decision_api", "status": "ok", "summary": "ok"},
        ])
        cur = self.store.poll_service_down_notifications(after_check_id=None)["latest_check_id"]

        self.store.record_service_health_checks([
            {
                "service_key": "rag_llm_api",
                "status": "down",
                "error_code": "fb_covered",
                "summary": "primary down with fallback",
                "detail": {"has_fallback": True},
            },
            {
                "service_key": "rag_llm_api",
                "status": "down",
                "error_code": "uncovered_same_poll",
                "summary": "fallback removed",
            },
            {
                "service_key": "rag_llm_api",
                "status": "down",
                "error_code": "uncovered_same_poll_dup",
                "summary": "still uncovered",
            },
        ])
        same_poll = self.store.poll_service_down_notifications(after_check_id=cur)
        self.assertEqual(
            [(it["service_key"], it["error_code"]) for it in same_poll["items"]],
            [("rag_llm_api", "uncovered_same_poll")],
        )
        cur = same_poll["latest_check_id"]

        # 2) Cross-poll transition: poll #1 sees down(has_fallback=True), poll #2 sees down(no fallback),
        #    poll #3 sees consecutive down(no fallback) -> deduplicated.
        self.store.record_service_health_checks([
            {
                "service_key": "decision_api",
                "status": "down",
                "error_code": "fb_covered_1",
                "summary": "primary down with fallback",
                "detail": {"has_fallback": True},
            },
        ])
        r1 = self.store.poll_service_down_notifications(after_check_id=cur)
        self.assertEqual(r1["items"], [])
        cur = r1["latest_check_id"]

        self.store.record_service_health_checks([
            {
                "service_key": "decision_api",
                "status": "down",
                "error_code": "uncovered_cross_poll",
                "summary": "fallback disabled during outage",
            },
        ])
        r2 = self.store.poll_service_down_notifications(after_check_id=cur)
        self.assertEqual(
            [(it["service_key"], it["error_code"]) for it in r2["items"]],
            [("decision_api", "uncovered_cross_poll")],
        )
        cur = r2["latest_check_id"]

        self.store.record_service_health_checks([
            {
                "service_key": "decision_api",
                "status": "down",
                "error_code": "uncovered_cross_poll_dup",
                "summary": "still down without fallback",
            },
        ])
        r3 = self.store.poll_service_down_notifications(after_check_id=cur)
        self.assertEqual(r3["items"], [])
        cur = r3["latest_check_id"]

        # 3) Fallback re-enabled then removed again during ongoing outage -> alerts on new uncovered transition
        self.store.record_service_health_checks([
            {
                "service_key": "decision_api",
                "status": "down",
                "error_code": "fb_restored",
                "summary": "fallback re-enabled",
                "detail": {"has_fallback": True},
            },
        ])
        r4 = self.store.poll_service_down_notifications(after_check_id=cur)
        self.assertEqual(r4["items"], [])
        cur = r4["latest_check_id"]

        self.store.record_service_health_checks([
            {
                "service_key": "decision_api",
                "status": "down",
                "error_code": "uncovered_again",
                "summary": "fallback removed again",
            },
        ])
        r5 = self.store.poll_service_down_notifications(after_check_id=cur)
        self.assertEqual(
            [(it["service_key"], it["error_code"]) for it in r5["items"]],
            [("decision_api", "uncovered_again")],
        )

    def test_l3_silences_announcements_and_staff_feedback_without_hiding_unread(self):
        import shutil
        import subprocess

        node_bin = shutil.which("node")
        self.assertIsNotNone(node_bin, "node is required to execute NOTIFICATION_SCRIPT level tests")
        harness = r"""
const vm = require('node:vm');
const script = require('node:fs').readFileSync(0, 'utf8');
const levelKey = 'library_dashboard_notif_level_v1';
const flush = () => new Promise(resolve => setImmediate(resolve));
const element = () => ({
  children: [], getAttribute() { return null; }, setAttribute() {}, addEventListener() {},
  appendChild(child) { this.children.push(child); },
});

async function poll(level, admin) {
  const storage = new Map([
    [levelKey, level],
    ['library_dashboard_notif_announcement_cursor_v1', '1'],
    ['library_dashboard_staff_fb_cursor_v1', '1'],
  ]);
  const bar = element(), toasts = element(), badge = element();
  const notifications = [], unread = [];
  const payload = admin ? {
    announcement_latest_seq: 2, announcement_unread_count: 1, announcement_total_count: 2,
    announcement_items: [{ announcement_id: 2, publish_seq: 2, title: '合成公告', is_pinned: true }],
    staff_feedback_latest_id: 2, staff_feedback_open_count: 2,
    staff_feedback_items: [{ feedback_id: 2, category: 'bug', title: '合成反馈' }],
  } : { staff_feedback_revision: 2, staff_feedback_unread_reply_count: 3 };
  const Notification = function(title, opts) { notifications.push(opts.tag); };
  Notification.permission = 'granted';
  let nextPoll;
  vm.runInNewContext(script, {
    window: {
      Notification,
      localStorage: { getItem: k => storage.get(k) ?? null, setItem: (k, v) => storage.set(k, v) },
      addEventListener() {},
      dispatchEvent(ev) { if (ev.type === 'dashboard:announcement-state') unread.push(ev.detail); },
    },
    document: {
      getElementById: id => ({ 'dashboard-notif-bar': bar, 'dashboard-notif-toasts': toasts })[id],
      querySelector: sel => sel === '[data-notif-staff-feedback-badge]' ? badge : null,
      addEventListener() {}, createElement: element,
    },
    fetch: async () => ({ ok: true, json: async () => payload }),
    setTimeout(fn, delay) { if (delay === 5000) nextPoll = fn; },
    clearTimeout() {},
    CustomEvent: function(type, opts) { this.type = type; this.detail = opts?.detail; },
  });
  await flush();
  storage.set(levelKey, '2');
  nextPoll();
  await flush();
  return { notifications, unread, badge: badge.textContent, toasts: toasts.children.length };
}

(async () => {
  const results = {};
  for (const level of ['1', '2', '3']) {
    results[level] = [await poll(level, true), await poll(level, false)];
  }
  console.log(JSON.stringify(results));
})();
"""
        proc = subprocess.run(
            [node_bin, "-e", harness], input=NOTIFICATION_SCRIPT, text=True,
            capture_output=True, check=True, timeout=10,
        )
        for level, (admin, staff) in json.loads(proc.stdout).items():
            with self.subTest(level=level):
                enabled = level != "3"
                for kind in ("announcement", "staff_feedback"):
                    self.assertEqual(should_notify_for_level(level=level, item_kind=kind), enabled)
                self.assertEqual(admin["notifications"], ["library-announcement-2-2", "library-staff-fb-2"] if enabled else [])
                self.assertEqual(staff["notifications"], ["library_feedback_update_null"] if enabled else [])
                self.assertEqual((admin["toasts"], staff["toasts"]), (2, 1) if enabled else (0, 0))
                self.assertEqual((admin["badge"], staff["badge"]), ("2", "3"))
                self.assertEqual([state["unreadCount"] for state in admin["unread"]], [1, 1])
                self.assertEqual([state["hasNew"] for state in admin["unread"]], [True, False])

    def test_notification_client_js_levels_filtering_dedup_and_switching(self) -> None:
        import shutil
        import subprocess

        node_bin = shutil.which("node")
        self.assertIsNotNone(node_bin, "node is required to execute NOTIFICATION_SCRIPT level tests")

        harness = r"""
const fs = require('fs');
const scriptSrc = fs.readFileSync(0, 'utf8');

function runLevelScenario(initialStorage, responses, opts) {
  const storage = Object.assign({}, initialStorage || {});
  const fetchedUrls = [];
  const nativeCalls = [];
  const nativeNotifications = [];
  const toastCards = [];
  let newMsgEvents = 0;
  let storageHandler = null;
  let respIdx = 0;
  let scheduled = null;

  function mkEl(attrs) {
    const listeners = {};
    return {
      attributes: Object.assign({}, attrs || {}),
      children: [],
      get firstChild() { return this.children[0] || null; },
      textContent: '',
      hidden: false,
      disabled: false,
      title: '',
      className: '',
      href: '',
      classList: { toggle() {}, add() {}, remove() {} },
      getAttribute(k) { return k in this.attributes ? this.attributes[k] : null; },
      setAttribute(k, v) { this.attributes[k] = String(v); },
      addEventListener(ev, fn) { listeners[ev] = fn; },
      click() { if (listeners.click) listeners.click({ preventDefault() {} }); },
      appendChild(c) { c.parentNode = this; this.children.push(c); return c; },
      removeChild(c) { const i = this.children.indexOf(c); if (i >= 0) this.children.splice(i, 1); },
      querySelector() { return null; },
      querySelectorAll() { return []; },
    };
  }

  const lvBtn1 = mkEl({ 'data-notif-level': '1', 'aria-pressed': 'false' });
  const lvBtn2 = mkEl({ 'data-notif-level': '2', 'aria-pressed': 'true' });
  const lvBtn3 = mkEl({ 'data-notif-level': '3', 'aria-pressed': 'false' });
  const levelsBox = mkEl();
  levelsBox.querySelectorAll = (sel) => (sel === '[data-notif-level]' ? [lvBtn1, lvBtn2, lvBtn3] : []);

  const toasts = mkEl();
  const origAppend = toasts.appendChild.bind(toasts);
  toasts.appendChild = (card) => {
    toastCards.push(card);
    return origAppend(card);
  };

  const bar = mkEl({
    'data-poll-url': '/dashboard/notifications/poll',
    'data-icon-url': '/icon.png',
    'data-initial-open': '0',
    'data-initial-emergency': '0',
    'data-level': '2',
  });
  const elems = {
    'dashboard-notif-bar': bar,
    'dashboard-notif-toggle': mkEl(),
    'dashboard-notif-label': mkEl(),
    'dashboard-notif-test': mkEl(),
    'dashboard-notif-levels': levelsBox,
    'dashboard-notif-toasts': toasts,
  };

  function FakeNotif(title, nOpts) {
    nativeCalls.push({ ...nOpts, title });
    nativeNotifications.push(this);
  }
  FakeNotif.permission = 'granted';
  FakeNotif.requestPermission = () => Promise.resolve('granted');

  global.CustomEvent = function(type) { this.type = type; };
  global.window = {
    Notification: FakeNotif,
    isSecureContext: true,
    localStorage: {
      getItem(k) { return Object.prototype.hasOwnProperty.call(storage, k) ? storage[k] : null; },
      setItem(k, v) { storage[k] = String(v); },
      removeItem(k) { delete storage[k]; },
    },
    location: { href: 'https://dashboard.example/dashboard/admin', pathname: '/dashboard/admin', hash: '' },
    addEventListener(ev, fn) { if (ev === 'storage') storageHandler = fn; },
    dispatchEvent(ev) { if (ev && ev.type === 'dashboard:new-messages') newMsgEvents++; },
    focus() {},
  };
  global.document = {
    title: 'Dashboard',
    hidden: false,
    getElementById(id) { return elems[id] || null; },
    querySelector() { return mkEl(); },
    createElement() { return mkEl(); },
    addEventListener() {},
  };
  global.setTimeout = (fn, ms) => { if (ms === 5000) scheduled = fn; return 1; };
  global.clearTimeout = () => {};
  global.fetch = (url) => {
    fetchedUrls.push(url);
    if (opts && opts.onFetch) opts.onFetch(storage, respIdx);
    const payload = responses[respIdx++];
    return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve(payload) });
  };

  eval(scriptSrc);

  async function flush() {
    for (let i = 0; i < 12; i++) await Promise.resolve();
  }
  async function tick() {
    if (scheduled) {
      const fn = scheduled;
      scheduled = null;
      fn();
      await flush();
    }
  }

  return (async () => {
    await flush();
    if (opts && opts.scripted) {
      await opts.scripted({ lvBtn1, lvBtn2, lvBtn3, tick, flush, storage, triggerStorage: (e) => storageHandler && storageHandler(e) });
    } else {
      while (respIdx < responses.length && scheduled) {
        await tick();
      }
    }
    return {
      fetchedUrls,
      nativeCalls,
      clickNavUrls: nativeNotifications.map((notification) => {
        notification.onclick();
        return window.location.href;
      }),
      toastBodies: toastCards.filter((card) => card.children.some((el) => el.className === 'notif-toast-foot'))
        .map((card) => card.children.find((el) => el.className === 'notif-toast-body')?.textContent),
      toastCount: toastCards.length,
      newMsgEvents,
      barLevel: bar.getAttribute('data-level'),
      pressed: [lvBtn1.getAttribute('aria-pressed'), lvBtn2.getAttribute('aria-pressed'), lvBtn3.getAttribute('aria-pressed')],
      storage: Object.assign({}, storage),
    };
  })();
}

(async () => {
  // 1) Level 1: notifies ordinary inbound message, deduplicates same-poll manual fallback case, paginates inbound
  const level1 = await runLevelScenario(
    {
      library_dashboard_notif_level_v1: '1',
      library_dashboard_notif_cursor_v1: '10',
      library_dashboard_notif_inbound_cursor_v1: '100',
    },
    [
      {
        latest_id: 11, open_count: 1, emergency_count: 0,
        items: [
          { notification_id: 11, case_id: 50, event_seq: 101, reason_code: 'fallback', reason_label: '智能客服兜底', message_preview: '静音舱报错' },
        ],
        inbound_latest_id: 102, inbound_has_more: true,
        inbound_items: [
          { seq: 101, staff_case_id: 50, reason_code: 'inbound', reason_label: '新私信', message_preview: '静音舱报错' },
          { seq: 102, staff_case_id: null, reason_code: 'inbound', reason_label: '新私信', message_preview: '几点开馆' },
        ],
      },
      {
        latest_id: 11, open_count: 1, emergency_count: 0,
        items: [],
        inbound_latest_id: 103, inbound_has_more: false,
        inbound_items: [
          { seq: 103, staff_case_id: null, reason_code: 'media', reason_label: '图片消息', message_preview: '[图片消息]' },
        ],
      },
    ],
  );

  // 2) Level 2 (default): does NOT send after_inbound_id, ignores ordinary inbound, notifies manual reply
  const level2 = await runLevelScenario(
    { library_dashboard_notif_cursor_v1: '10' },
    [
      {
        latest_id: 11, open_count: 1, emergency_count: 0,
        items: [
          { notification_id: 11, case_id: 60, reason_code: 'staff_action', reason_label: '需人工跟进', message_preview: '查借阅记录' },
        ],
        inbound_latest_id: 250, inbound_has_more: false, inbound_items: [],
      },
    ],
  );

  // 3) Level 3: suppresses non-emergency manual replies, notifies ONLY emergency + monitor_alerts
  const level3 = await runLevelScenario(
    {
      library_dashboard_notif_level_v1: '3',
      library_dashboard_notif_cursor_v1: '10',
      library_dashboard_monitor_cursor_v1: '5',
    },
    [
      {
        latest_id: 12, open_count: 2, emergency_count: 0,
        items: [
          { notification_id: 11, case_id: 70, reason_code: 'fallback', reason_label: '智能客服兜底', message_preview: '普通兜底' },
          { notification_id: 12, case_id: 71, reason_code: 'followup', reason_label: '读者追问', message_preview: '普通追问' },
        ],
        monitor_latest_id: 5, monitor_has_more: false, monitor_alerts: [],
        inbound_latest_id: 300, inbound_has_more: false, inbound_items: [],
      },
      {
        latest_id: 13, open_count: 3, emergency_count: 1,
        items: [
          { notification_id: 13, case_id: 72, reason_code: 'emergency', reason_label: '紧急事项', message_preview: '停电求助' },
        ],
        monitor_latest_id: 6, monitor_has_more: false,
        monitor_alerts: [
          { check_id: 6, service_key: 'wechat_api', service_name: '微信公众平台 API', summary: '超时' },
        ],
        inbound_latest_id: 301, inbound_has_more: false, inbound_items: [],
      },
    ],
  );

  // 4) Runtime switching: L2 -> L1 re-anchors inbound cursor cleanly without historical flood;
  //    then L3 -> L2 absorbs L3-era non-emergency item silently and alerts only after switch.
  const switching = await runLevelScenario(
    { library_dashboard_notif_cursor_v1: '10', library_dashboard_notif_inbound_cursor_v1: '50' },
    [
      // Initial poll on L2
      { latest_id: 10, open_count: 0, emergency_count: 0, items: [], inbound_latest_id: 50, inbound_has_more: false, inbound_items: [] },
      // Immediate sync poll after clicking L1 (no after_inbound_id -> anchors at 200 with zero flood!)
      { latest_id: 10, open_count: 0, emergency_count: 0, items: [], inbound_latest_id: 200, inbound_has_more: false, inbound_items: [] },
      // Next poll on L1 catches seq=201
      {
        latest_id: 10, open_count: 0, emergency_count: 0, items: [],
        inbound_latest_id: 201, inbound_has_more: false,
        inbound_items: [{ seq: 201, staff_case_id: null, reason_code: 'inbound', reason_label: '新私信', message_preview: '切换后新消息' }],
      },
      // Sync poll after L3 -> L2 absorbs non-emergency id=11 silently
      {
        latest_id: 11, open_count: 1, emergency_count: 0,
        items: [{ notification_id: 11, case_id: 80, reason_code: 'fallback', reason_label: '智能客服兜底', message_preview: 'L3期间旧兜底' }],
        inbound_latest_id: 202, inbound_has_more: false, inbound_items: [],
      },
      // Subsequent poll on L2 alerts on new id=12
      {
        latest_id: 12, open_count: 2, emergency_count: 0,
        items: [{ notification_id: 12, case_id: 81, reason_code: 'staff_todo', reason_label: '待人工回复', message_preview: 'L2切回后新工单' }],
        inbound_latest_id: 203, inbound_has_more: false, inbound_items: [],
      },
    ],
    {
      scripted: async ({ lvBtn1, lvBtn2, lvBtn3, tick, flush, storage, triggerStorage }) => {
        lvBtn1.click();
        await flush(); // runs sync poll #2 (bootstrap inbound cursor to 200)
        await tick();  // runs poll #3 (catches seq 201)
        lvBtn3.click();
        await flush();
        lvBtn2.click();
        await flush(); // runs sync poll #4 (absorbs L3-era item 11)
        await tick();  // runs poll #5 (alerts on item 12)
        // Cross-tab storage sync to level 3
        storage['library_dashboard_notif_level_v1'] = '3';
        triggerStorage({ key: 'library_dashboard_notif_level_v1' });
      },
    },
  );

  // 5) Multi-tab no-rewind on truncated inbound page
  const inbMultiTab = await runLevelScenario(
    {
      library_dashboard_notif_level_v1: '1',
      library_dashboard_notif_cursor_v1: '10',
      library_dashboard_notif_inbound_cursor_v1: '100',
    },
    [
      {
        latest_id: 10, open_count: 0, emergency_count: 0, items: [],
        inbound_latest_id: 120, inbound_has_more: true,
        inbound_items: [{ seq: 105, staff_case_id: null, reason_code: 'inbound', reason_label: '新私信', message_preview: 'old' }],
      },
    ],
    {
      onFetch: (storage) => { storage['library_dashboard_notif_inbound_cursor_v1'] = '500'; },
    },
  );

  const privacy = await runLevelScenario(
    {
      library_dashboard_notif_level_v1: '1',
      library_dashboard_notif_cursor_v1: '10',
      library_dashboard_notif_inbound_cursor_v1: '100',
    },
    [
      {
        latest_id: 12,
        items: [
          { notification_id: 11, case_id: 91 },
          { notification_id: 12, case_id: 92, summary: '普通工单批次摘要' },
        ],
        inbound_latest_id: 102,
        inbound_items: [{ seq: 101 }, { seq: 102, message_preview: '普通私信批次正文' }],
      },
      {
        latest_id: 15,
        items: [
          { notification_id: 13, case_id: 93, reason_code: 'emergency', message_preview: '首条紧急工单正文' },
          { notification_id: 14, case_id: 94, reason_code: 'emergency', message_preview: '第二条紧急工单正文' },
          { notification_id: 15, case_id: 95, message_preview: '同批普通工单正文' },
        ],
        inbound_latest_id: 105,
        inbound_items: [
          { seq: 103, reason_code: 'emergency', message_preview: '首条紧急私信正文' },
          { seq: 104, reason_code: 'emergency', message_preview: '第二条紧急私信正文' },
          { seq: 105, message_preview: '同批普通私信正文' },
        ],
      },
      {
        latest_id: 16,
        items: [{ notification_id: 16, case_id: 96, summary: '单条工单摘要' }],
        inbound_latest_id: 106,
        inbound_items: [{ seq: 106, reason_code: 'emergency', reason_label: '紧急私信', message_preview: '单条紧急私信正文' }],
      },
    ],
  );

  console.log(JSON.stringify({ level1, level2, level3, switching, inbMultiTab, privacy }));
})();
"""
        proc = subprocess.run(
            [node_bin, "-e", harness],
            input=NOTIFICATION_SCRIPT,
            text=True,
            capture_output=True,
            check=True,
            timeout=10,
        )
        out = json.loads(proc.stdout)

        # Level 1 assertions
        l1 = out["level1"]
        self.assertEqual(l1["barLevel"], "1")
        self.assertEqual(l1["pressed"], ["true", "false", "false"])
        self.assertEqual(
            l1["fetchedUrls"],
            [
                "/dashboard/notifications/poll?after_id=10&after_inbound_id=100",
                "/dashboard/notifications/poll?after_id=11&after_inbound_id=102",
            ],
        )
        # Poll 1: fallback(case 50) + inbound(seq 102) [seq 101 deduped!]; Poll 2: inbound media(seq 103)
        self.assertEqual(len(l1["nativeCalls"]), 3)
        self.assertIn("智能客服兜底", l1["nativeCalls"][0]["title"])
        self.assertIn("新私信", l1["nativeCalls"][1]["title"])
        for idx, preview in enumerate(("静音舱报错", "几点开馆", "[图片消息]")):
            self.assertNotIn(preview, json.dumps(l1["nativeCalls"][idx], ensure_ascii=False))
            self.assertEqual(l1["toastBodies"][idx], preview)
        self.assertIn("图片消息", l1["nativeCalls"][2]["title"])
        self.assertEqual(l1["storage"]["library_dashboard_notif_inbound_cursor_v1"], "103")
        self.assertEqual(l1["newMsgEvents"], 2)

        # Level 2 (default) assertions
        l2 = out["level2"]
        self.assertEqual(l2["barLevel"], "2")
        self.assertEqual(l2["pressed"], ["false", "true", "false"])
        self.assertEqual(l2["fetchedUrls"], ["/dashboard/notifications/poll?after_id=10"])
        self.assertEqual(len(l2["nativeCalls"]), 1)
        self.assertIn("需人工跟进", l2["nativeCalls"][0]["title"])
        self.assertEqual(l2["storage"]["library_dashboard_notif_inbound_cursor_v1"], "250")

        # Level 3 assertions
        l3 = out["level3"]
        self.assertEqual(l3["barLevel"], "3")
        self.assertEqual(l3["pressed"], ["false", "false", "true"])
        self.assertEqual(len(l3["nativeCalls"]), 2)
        self.assertIn("服务不可用", l3["nativeCalls"][0]["title"])
        self.assertIn("紧急事项", l3["nativeCalls"][1]["title"])
        self.assertTrue(l3["nativeCalls"][1]["requireInteraction"])
        self.assertNotIn("停电求助", json.dumps(l3["nativeCalls"][1], ensure_ascii=False))
        self.assertEqual(l3["toastBodies"][1], "停电求助")
        self.assertEqual(l3["toastCount"], 2)  # Poll 1 non-emergency toasts suppressed!
        self.assertEqual(l3["newMsgEvents"], 2)  # Workbench auto-refresh still fires silently on poll 1 & poll 2
        self.assertEqual(l3["storage"]["library_dashboard_notif_cursor_v1"], "13")

        # Runtime switching assertions
        sw = out["switching"]
        self.assertEqual(
            sw["fetchedUrls"],
            [
                "/dashboard/notifications/poll?after_id=10",
                "/dashboard/notifications/poll?after_id=10",  # L1 bootstrap omits after_inbound_id!
                "/dashboard/notifications/poll?after_id=10&after_inbound_id=200",
                "/dashboard/notifications/poll?after_id=10",  # L3->L2 sync poll absorbs item 11
                "/dashboard/notifications/poll?after_id=11",  # L2 catches item 12
            ],
        )
        self.assertEqual(len(sw["nativeCalls"]), 2)
        self.assertEqual(sw["toastBodies"], ["切换后新消息", "L2切回后新工单"])
        self.assertNotIn("切换后新消息", sw["nativeCalls"][0]["body"])
        self.assertNotIn("L2切回后新工单", sw["nativeCalls"][1]["body"])
        self.assertEqual(sw["barLevel"], "3")
        self.assertEqual(sw["pressed"], ["false", "false", "true"])

        # Multi-tab no-rewind on inbound cursor
        self.assertEqual(out["inbMultiTab"]["storage"]["library_dashboard_notif_inbound_cursor_v1"], "500")
        self.assertEqual(out["inbMultiTab"]["nativeCalls"], [])

        # System notifications keep the category and destination; only the workbench shows the preview.
        privacy = out["privacy"]
        cases = (
            ("2 条需人工回复私信", "普通工单批次摘要", "?view=cases&focus_case=92#case-92", False),
            ("2 条读者新消息", "普通私信批次正文", "?view=inbox#inbox-102", False),
            ("【含紧急】收到 3 条需人工回复私信", "第二条紧急工单正文", "?view=cases&focus_case=94#case-94", True),
            ("【含紧急】收到 3 条读者新消息", "第二条紧急私信正文", "?view=inbox#inbox-104", True),
            ("待人工回复", "单条工单摘要", "?view=cases&focus_case=96#case-96", False),
            ("紧急私信", "单条紧急私信正文", "?view=inbox#inbox-106", True),
        )
        self.assertEqual(len(privacy["nativeCalls"]), len(cases))
        for idx, (title, preview, target, urgent) in enumerate(cases):
            with self.subTest(title=title):
                native = privacy["nativeCalls"][idx]
                self.assertIn(title, native["title"])
                self.assertIn("馆员工作台", native["body"])
                self.assertNotIn(preview, json.dumps(native, ensure_ascii=False))
                self.assertIs(native["requireInteraction"], urgent)
                self.assertIn(preview, privacy["toastBodies"][idx])
                self.assertEqual(privacy["clickNavUrls"][idx], "https://dashboard.example/dashboard/librarian" + target)


if __name__ == "__main__":
    unittest.main()
