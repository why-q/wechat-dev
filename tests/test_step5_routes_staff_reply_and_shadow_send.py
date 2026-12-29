from __future__ import annotations

import asyncio
import threading
import unittest
from urllib.parse import urlencode
from fastapi import FastAPI
from support_backend import SupportPipeline
from support_backend.dashboard import create_dashboard_router
from support_backend.filters import FilterDecision, classify_message

if __package__:
    from tests._step5_routes_fixtures import (
        _CookieASGIClient,
        _Step5EndToEndRouteTestsSupport,
        _extract_cookie,
    )
else:
    from _step5_routes_fixtures import (
        _CookieASGIClient,
        _Step5EndToEndRouteTestsSupport,
        _extract_cookie,
    )

class Step5EndToEndRouteTestsStaffReplyAndShadowSend(_Step5EndToEndRouteTestsSupport):
    def test_concurrent_staff_replies_serialized_per_reader_against_quota(self):
        import threading
        from support_backend.pipeline import _ReaderReplyLockPool

        # Seed reader A with an inbox message, an open staff case, and 4 prior sent replies (1 slot left of 5)
        ev_a = self.store.ingest_event(
            {
                "to_user": "gh_lib",
                "from_user": "o_reader_race_a",
                "msg_type": "text",
                "msg_id": "m_race_a",
                "content": "请问静音舱怎么预约？",
            },
            FilterDecision(category="question", reason="q", normalized_text="请问静音舱怎么预约"),
        )
        case_a = self.store.create_staff_case(
            account_id="gh_lib",
            reader_id="o_reader_race_a",
            summary="静音舱咨询",
            latest_message="请问静音舱怎么预约？",
            source_event_seq=ev_a.seq,
        )
        for i in range(4):
            self.store.record_outbound_reply(
                account_id="gh_lib",
                reader_id="o_reader_race_a",
                trigger_kind="staff_case_reply",
                trigger_ref_id=case_a.case_id,
                content=f"历史回复 {i}",
                delivery_mode="direct_https",
                status="sent",
            )
        self.assertEqual(
            self.store.get_reader_reply_quota("gh_lib", "o_reader_race_a")["quota_remaining"],
            1,
        )

        # Seed reader B to verify different readers are NOT blocked by reader A's lock
        ev_b = self.store.ingest_event(
            {
                "to_user": "gh_lib",
                "from_user": "o_reader_race_b",
                "msg_type": "text",
                "msg_id": "m_race_b",
                "content": "请问借书证怎么补办？",
            },
            FilterDecision(category="question", reason="q", normalized_text="请问借书证怎么补办"),
        )
        case_b = self.store.create_staff_case(
            account_id="gh_lib",
            reader_id="o_reader_race_b",
            summary="借书证补办",
            latest_message="请问借书证怎么补办？",
            source_event_seq=ev_b.seq,
        )

        sent_calls: list[tuple[str, str]] = []
        sent_lock = threading.Lock()
        reader_a_entered = threading.Event()
        allow_reader_a_finish = threading.Event()

        def gated_send(to_user: str, content: str) -> dict[str, object]:
            with sent_lock:
                sent_calls.append((to_user, content))
            if to_user == "o_reader_race_a":
                reader_a_entered.set()
                allow_reader_a_finish.wait(timeout=3.0)
            return {"ok": True, "errcode": 0, "errmsg": "ok", "duration_ms": 10}

        race_pipeline = SupportPipeline(
            self.store,
            send_text_fn=gated_send,
            auto_reply_enabled=False,
        )
        race_app = FastAPI()
        race_app.include_router(
            create_dashboard_router(
                admin_password="admin-secret-password",
                public_origin="https://dashboard.example",
            )
        )
        race_app.state.support_pipeline = race_pipeline
        race_app.state.support_responder = self.responder

        race_client = _CookieASGIClient(race_app)
        login_resp = race_client.request(
            "POST",
            "/dashboard/login",
            body=urlencode({"username": "admin", "password": "admin-secret-password"}).encode(),
            headers=self.same_origin,
        )
        admin_cookie = _extract_cookie(login_resp.set_cookies, "library_dashboard_session")

        async def _post_async(path: str, reply_text: str, seq: int) -> tuple[int, dict[str, str]]:
            body = urlencode({"reply_text": reply_text, "reader_event_snapshot": seq}).encode()
            raw_headers = [
                (b"host", b"dashboard.example"),
                *[
                    (k.lower().encode("ascii"), v.encode("utf-8"))
                    for k, v in {**self.same_origin, "cookie": admin_cookie}.items()
                ],
            ]
            scope = {
                "type": "http",
                "asgi": {"version": "3.0", "spec_version": "2.3"},
                "http_version": "1.1",
                "method": "POST",
                "scheme": "https",
                "path": path,
                "raw_path": path.encode("ascii"),
                "query_string": b"",
                "root_path": "",
                "headers": raw_headers,
                "client": ("127.0.0.1", 12345),
                "server": ("dashboard.example", 443),
                "state": {},
            }
            delivered = False
            resp_start: dict[str, object] = {}

            async def receive():
                nonlocal delivered
                if not delivered:
                    delivered = True
                    return {"type": "http.request", "body": body, "more_body": False}
                return {"type": "http.disconnect"}

            async def send(message):
                if message["type"] == "http.response.start":
                    resp_start.update(message)

            await race_app(scope, receive, send)
            hdrs = {
                k.decode("latin-1").lower(): v.decode("latin-1")
                for k, v in resp_start.get("headers", [])
            }
            return int(resp_start["status"]), hdrs

        async def _scenario():
            # Launch first reply to reader A (case route) and wait until it enters send_text_fn
            t_a1 = asyncio.create_task(
                _post_async(f"/dashboard/librarian/cases/{case_a.case_id}/reply", "回复A-1", ev_a.seq)
            )
            entered = await asyncio.to_thread(reader_a_entered.wait, 3.0)
            self.assertTrue(entered)

            # Concurrently launch inbox reply + second case reply for the SAME reader A
            t_a2 = asyncio.create_task(
                _post_async(f"/dashboard/librarian/inbox/{ev_a.seq}/reply", "回复A-2", ev_a.seq)
            )
            t_a3 = asyncio.create_task(
                _post_async(f"/dashboard/librarian/cases/{case_a.case_id}/reply", "回复A-3", ev_a.seq)
            )

            # Reply to reader B MUST complete immediately even while reader A's lock is held
            status_b, hdrs_b = await _post_async(
                f"/dashboard/librarian/cases/{case_b.case_id}/reply",
                "回复B-1",
                ev_b.seq,
            )
            self.assertEqual(status_b, 303)
            self.assertIn("result=replied", hdrs_b.get("location", ""))

            # Give t_a2 and t_a3 several ticks to confirm neither bypassed reader A's lock
            for _ in range(5):
                await asyncio.sleep(0.01)
            with sent_lock:
                a_calls_while_locked = [c for c in sent_calls if c[0] == "o_reader_race_a"]
            self.assertEqual(len(a_calls_while_locked), 1)

            allow_reader_a_finish.set()
            r1, r2, r3 = await asyncio.gather(t_a1, t_a2, t_a3)
            return r1, r2, r3

        (s1, h1), (s2, h2), (s3, h3) = asyncio.run(_scenario())
        self.assertEqual((s1, s2, s3), (303, 303, 303))
        self.assertIn("result=replied", h1.get("location", ""))
        self.assertIn("result=quota-blocked", h2.get("location", ""))
        self.assertIn("result=quota-blocked", h3.get("location", ""))

        # Strictly 1 outbound send for reader A (quota never exceeded) and 1 for reader B
        a_sent = [c for c in sent_calls if c[0] == "o_reader_race_a"]
        b_sent = [c for c in sent_calls if c[0] == "o_reader_race_b"]
        self.assertEqual(len(a_sent), 1)
        self.assertEqual(len(b_sent), 1)
        self.assertEqual(
            self.store.get_reader_reply_quota("gh_lib", "o_reader_race_a")["quota_remaining"],
            0,
        )

        # Verify _ReaderReplyLockPool drops entries back to 0 when no coroutines hold/wait on them
        async def _verify_pool_cleanup():
            pool = _ReaderReplyLockPool()
            async with pool.acquire("gh_lib", "r1"):
                self.assertEqual(len(pool._entries), 1)
            self.assertEqual(len(pool._entries), 0)

        asyncio.run(_verify_pool_cleanup())

    def test_send_shadow_reply_route_rbac_csrf_idempotency_quota_and_failure(self):
        # Create a view-only librarian (no reply_reader) and a replying librarian
        self.store.create_dashboard_user(
            username="shadow_viewer",
            display_name="只读馆员",
            password="ViewerPassword#123",
            role="librarian",
            department="circulation",
            permissions=["view_workbench"],
        )
        self.store.create_dashboard_user(
            username="shadow_sender",
            display_name="发信馆员",
            password="SenderPassword#123",
            role="librarian",
            department="circulation",
            permissions=["view_workbench", "reply_reader"],
        )
        viewer_cookie = self._login("shadow_viewer", "ViewerPassword#123")
        sender_cookie = self._login("shadow_sender", "SenderPassword#123")

        # Keep auto_reply_enabled=False to prove shadow release bypasses auto-reply gating
        self.pipeline.auto_reply_enabled = False

        ev_a = self.store.ingest_event(
            {
                "transport": "cloud",
                "msg_type": "text",
                "event": "",
                "msg_id": "sh-route-a",
                "from_user": "o_reader_shadow_a",
                "to_user": "gh_lib",
                "content": "请问图书馆几点闭馆？",
                "create_time": str(int(self.now[0])),
            },
            classify_message(msg_type="text", content="请问图书馆几点闭馆？"),
            client_ip="",
        )
        assert ev_a.batch is not None
        shadow_id = self.store.record_outbound_reply(
            account_id="gh_lib",
            reader_id="o_reader_shadow_a",
            trigger_kind="preset_exact",
            trigger_ref_id=ev_a.batch.batch_id,
            content="图书馆每日 22:00 闭馆。",
            delivery_mode="shadow",
            status="shadow",
            now_epoch=self.now[0] + 1,
        )

        ev_b = self.store.ingest_event(
            {
                "transport": "cloud",
                "msg_type": "text",
                "event": "",
                "msg_id": "sh-route-b",
                "from_user": "o_reader_shadow_b",
                "to_user": "gh_lib",
                "content": "另一个读者的问题",
                "create_time": str(int(self.now[0])),
            },
            classify_message(msg_type="text", content="另一个读者的问题"),
            client_ip="",
        )

        send_url = f"/dashboard/librarian/inbox/{ev_a.seq}/shadow/{shadow_id}/send"
        unconfirmed_body = urlencode({"view": "inbox", "show": "open", "inbox_filter": "all"}).encode()
        form_body = urlencode(
            {"view": "inbox", "show": "open", "inbox_filter": "all", "confirm": "yes"}
        ).encode()

        # 1) Librarian page shows shadow buttons & fill-shadow JS handler for sender, hides for viewer
        sender_page = self.client.request(
            "GET", "/dashboard/librarian?view=inbox", headers={"cookie": sender_cookie}
        )
        self.assertEqual(sender_page.status_code, 200)
        self.assertIn(send_url, sender_page.text)
        self.assertIn('class="shadow-send-details"', sender_page.text)
        self.assertIn("采用并发送", sender_page.text)
        self.assertIn("确认发送", sender_page.text)
        self.assertIn('data-fill-shadow="1"', sender_page.text)
        self.assertIn("button[data-fill-shadow]", sender_page.text)

        # 1b) Missing confirm=yes is rejected as invalid without sending
        missing_confirm = self.client.request(
            "POST", send_url, body=unconfirmed_body, headers={**self.same_origin, "cookie": sender_cookie}
        )
        self.assertEqual(missing_confirm.status_code, 303)
        self.assertIn("result=invalid", missing_confirm.headers["location"])
        self.assertEqual(len(self.sent_messages), 0)

        viewer_page = self.client.request(
            "GET", "/dashboard/librarian?view=inbox", headers={"cookie": viewer_cookie}
        )
        self.assertEqual(viewer_page.status_code, 200)
        self.assertNotIn(send_url, viewer_page.text)
        self.assertNotIn("采用并发送", viewer_page.text)

        # 2) RBAC: viewer without reply_reader is denied (403)
        denied = self.client.request(
            "POST", send_url, body=form_body, headers={**self.same_origin, "cookie": viewer_cookie}
        )
        self.assertEqual(denied.status_code, 403)

        # 3) CSRF: cross-origin request is rejected (403)
        csrf_bad = self.client.request(
            "POST",
            send_url,
            body=form_body,
            headers={
                "origin": "https://evil.example",
                "content-type": "application/x-www-form-urlencoded",
                "cookie": sender_cookie,
            },
        )
        self.assertEqual(csrf_bad.status_code, 403)

        # 4) Cross-event tampering (ev_b.seq + ev_a's shadow_id) returns not-found without sending
        mismatch = self.client.request(
            "POST",
            f"/dashboard/librarian/inbox/{ev_b.seq}/shadow/{shadow_id}/send",
            body=form_body,
            headers={**self.same_origin, "cookie": sender_cookie},
        )
        self.assertEqual(mismatch.status_code, 303)
        self.assertIn("result=not-found", mismatch.headers["location"])
        self.assertEqual(len(self.sent_messages), 0)

        # 5) Failed WeChat send leaves DB row in 'shadow' so librarian can retry
        orig_send_fn = self.pipeline.send_text_fn
        self.pipeline.send_text_fn = lambda to_user, text: {
            "ok": False,
            "errcode": 45015,
            "errmsg": "response out of time limit",
            "duration_ms": 15,
            "mode": "direct_https",
        }
        try:
            failed = self.client.request(
                "POST", send_url, body=form_body, headers={**self.same_origin, "cookie": sender_cookie}
            )
            self.assertEqual(failed.status_code, 303)
            self.assertIn("result=send-failed", failed.headers["location"])
            target_after_fail = self.store.get_inbox_shadow_reply_target(ev_a.seq, shadow_id)
            assert target_after_fail is not None
            self.assertEqual(target_after_fail["status"], "shadow")
        finally:
            self.pipeline.send_text_fn = orig_send_fn

        # 6) Successful send delivers text, promotes row to sent, records operator, and consumes 1 quota
        self.now[0] += 60
        ok_resp = self.client.request(
            "POST", send_url, body=form_body, headers={**self.same_origin, "cookie": sender_cookie}
        )
        self.assertEqual(ok_resp.status_code, 303)
        self.assertIn("result=shadow-sent", ok_resp.headers["location"])
        self.assertEqual(len(self.sent_messages), 1)
        self.assertEqual(self.sent_messages[0], ("o_reader_shadow_a", "图书馆每日 22:00 闭馆。"))
        self.assertEqual(
            self.store.get_reader_reply_quota("gh_lib", "o_reader_shadow_a")["sent_in_window"],
            1,
        )
        target_after_send = self.store.get_inbox_shadow_reply_target(ev_a.seq, shadow_id)
        assert target_after_send is not None
        self.assertEqual(target_after_send["status"], "sent")

        # Librarian inbox now shows operator confirmation and hides shadow send controls
        after_page = self.client.request(
            "GET", "/dashboard/librarian?view=inbox&result=shadow-sent", headers={"cookie": sender_cookie}
        )
        self.assertEqual(after_page.status_code, 200)
        self.assertIn("已将智能客服的参考回复通过微信发送给读者", after_page.text)
        self.assertIn("智能客服（发信馆员（shadow_sender） · 流通部 确认发送）", after_page.text)
        self.assertNotIn(send_url, after_page.text)

        # 7) Re-posting same shadow URL is idempotent and does NOT double-send
        dup_resp = self.client.request(
            "POST", send_url, body=form_body, headers={**self.same_origin, "cookie": sender_cookie}
        )
        self.assertEqual(dup_resp.status_code, 303)
        self.assertIn("result=shadow-already-sent", dup_resp.headers["location"])
        self.assertEqual(len(self.sent_messages), 1)

        # 8) Exhausted 5/5 quota blocks sending another shadow reply
        ev_c = self.store.ingest_event(
            {
                "transport": "cloud",
                "msg_type": "text",
                "event": "",
                "msg_id": "sh-route-c",
                "from_user": "o_reader_shadow_quota",
                "to_user": "gh_lib",
                "content": "额度用尽测试",
                "create_time": str(int(self.now[0])),
            },
            classify_message(msg_type="text", content="额度用尽测试"),
            client_ip="",
        )
        assert ev_c.batch is not None
        for idx in range(5):
            self.store.record_outbound_reply(
                account_id="gh_lib",
                reader_id="o_reader_shadow_quota",
                trigger_kind="staff_dashboard_reply",
                trigger_ref_id=ev_c.seq,
                content=f"已发 {idx}",
                delivery_mode="direct_https",
                status="sent",
                now_epoch=self.now[0] + idx + 1,
            )
        shadow_quota_id = self.store.record_outbound_reply(
            account_id="gh_lib",
            reader_id="o_reader_shadow_quota",
            trigger_kind="preset_exact",
            trigger_ref_id=ev_c.batch.batch_id,
            content="额度已满时的影子草稿。",
            delivery_mode="shadow",
            status="shadow",
            now_epoch=self.now[0] + 10,
        )
        quota_resp = self.client.request(
            "POST",
            f"/dashboard/librarian/inbox/{ev_c.seq}/shadow/{shadow_quota_id}/send",
            body=form_body,
            headers={**self.same_origin, "cookie": sender_cookie},
        )
        self.assertEqual(quota_resp.status_code, 303)
        self.assertIn("result=quota-blocked", quota_resp.headers["location"])
        self.assertEqual(len(self.sent_messages), 1)

        # 9) Ignored messages retain the collapsed draft; confirming shadow-send un-ignores them
        self.now[0] += 10
        ev_d = self.store.ingest_event(
            {
                "transport": "cloud",
                "msg_type": "text",
                "event": "",
                "msg_id": "sh-route-d",
                "from_user": "o_reader_shadow_ignore",
                "to_user": "gh_lib",
                "content": "忽略后隐藏草稿测试",
                "create_time": str(int(self.now[0])),
            },
            classify_message(msg_type="text", content="忽略后隐藏草稿测试"),
            client_ip="",
        )
        assert ev_d.batch is not None
        shadow_d_id = self.store.record_outbound_reply(
            account_id="gh_lib",
            reader_id="o_reader_shadow_ignore",
            trigger_kind="preset_exact",
            trigger_ref_id=ev_d.batch.batch_id,
            content="忽略消息对应的参考草稿。",
            delivery_mode="shadow",
            status="shadow",
            now_epoch=self.now[0] + 1,
        )
        self.assertIsNotNone(self.store.ignore_inbox_event(ev_d.seq, ignored_by="shadow_sender"))
        ignored_page = self.client.request(
            "GET", "/dashboard/librarian?view=inbox", headers={"cookie": sender_cookie}
        )
        self.assertEqual(ignored_page.status_code, 200)
        self.assertIn(f'data-inbox-toggle-key="auto-{ev_d.seq}"', ignored_page.text)
        self.assertIn('inbox-reply-toggle">智能客服参考草稿</summary>', ignored_page.text)

        send_d_resp = self.client.request(
            "POST",
            f"/dashboard/librarian/inbox/{ev_d.seq}/shadow/{shadow_d_id}/send",
            body=form_body,
            headers={**self.same_origin, "cookie": sender_cookie},
        )
        self.assertEqual(send_d_resp.status_code, 303)
        self.assertIn("result=shadow-sent", send_d_resp.headers["location"])
        inbox_after_d = {row["seq"]: row for row in self.store.list_librarian_inbox(limit=20)}
        self.assertFalse(inbox_after_d[ev_d.seq]["ignored"])

if __name__ == "__main__":
    unittest.main()
