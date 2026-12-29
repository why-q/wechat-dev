from __future__ import annotations

import unittest
from urllib.parse import urlencode
from fastapi import FastAPI
from support_backend.dashboard import create_dashboard_router
from support_backend.filters import FilterDecision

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

class Step5EndToEndRouteTestsDirectReplyAndQuota(_Step5EndToEndRouteTestsSupport):
    def test_direct_reply_open_closed_inbox_and_dual_review_preset_hot_reload(self):
        # Seed a reader inbound message (opens 48h window) and a staff case
        ev = self.store.ingest_event(
            {
                "to_user": "gh_lib",
                "from_user": "o_reader_live_1",
                "msg_type": "text",
                "msg_id": "m_live_1",
                "content": "静音舱怎么预约呀？",
            },
            FilterDecision(category="question", reason="q", normalized_text="静音舱怎么预约呀"),
        )
        case = self.store.create_staff_case(
            account_id="gh_lib",
            reader_id="o_reader_live_1",
            summary="静音舱预约咨询",
            latest_message="静音舱怎么预约呀？",
            source_event_seq=ev.seq,
        )

        admin_cookie = self._login("admin", "admin-secret-password")
        # Create a frontline librarian with reply + close + draft_preset (NO review_preset)
        self.store.create_dashboard_user(
            username="bob_staff",
            password="bob-password-123",
            display_name="鲍勃",
            department="circulation",
            role="librarian",
            permissions=("view_workbench", "reply_reader", "close_case", "draft_preset"),
        )
        bob_cookie = self._login("bob_staff", "bob-password-123")

        # 1) Send failure must NOT change case status
        self.send_should_fail = True
        fail_resp = self.client.request(
            "POST",
            f"/dashboard/librarian/cases/{case.case_id}/reply",
            body=urlencode({"reply_text": "先回复试试", "reader_event_snapshot": ev.seq}).encode(),
            headers={**self.same_origin, "cookie": bob_cookie},
        )
        self.assertEqual(fail_resp.status_code, 303)
        self.assertIn("result=send-failed", fail_resp.headers["location"])
        self.assertEqual(len(self.store.list_staff_cases(status="open")), 1)

        # 2) Successful single-button reply marks case as `replied` and auto-scans preset draft in background
        self.send_should_fail = False
        ok_resp = self.client.request(
            "POST",
            f"/dashboard/librarian/cases/{case.case_id}/reply",
            body=urlencode(
                {
                    "reply_text": "同学您好，静音舱可以通过预约系统提前一天预约，每次两小时。",
                    "reader_event_snapshot": ev.seq,
                }
            ).encode(),
            headers={**self.same_origin, "cookie": bob_cookie},
        )
        self.assertEqual(ok_resp.status_code, 303)
        self.assertIn("result=replied", ok_resp.headers["location"])
        self.assertEqual(len(self.sent_messages), 1)
        self.assertEqual(self.sent_messages[0][0], "o_reader_live_1")
        self.assertEqual(len(self.store.list_staff_cases(status="open")), 0)
        self.assertEqual(len(self.store.list_staff_cases(status="replied")), 1)

        # 3) Default librarian view hides replied/closed cases; ?show=all reveals it with 「已处理 · 等待读者」
        default_view = self.client.request("GET", "/dashboard/librarian?view=cases", headers={"cookie": bob_cookie})
        self.assertNotIn(f'id="case-{case.case_id}"', default_view.text)
        all_view = self.client.request("GET", "/dashboard/librarian?view=cases&show=all", headers={"cookie": bob_cookie})
        self.assertIn("静音舱预约咨询", all_view.text)
        self.assertIn("已处理 · 等待读者", all_view.text)
        self.assertIn(f'data-case-history="{ev.seq}"', all_view.text)
        self.assertIn(f'data-inbox-history-seq="{ev.seq}"', all_view.text)
        self.assertNotIn("o_reader_live_1", all_view.text)

        # Follow-up reply on a `replied` case also succeeds within 48h window without duplicating active draft
        followup = self.client.request(
            "POST",
            f"/dashboard/librarian/cases/{case.case_id}/reply",
            body=urlencode({"reply_text": "补充说明：请提前10分钟签到。", "show": "all", "reader_event_snapshot": ev.seq}).encode(),
            headers={**self.same_origin, "cookie": bob_cookie},
        )
        self.assertEqual(followup.status_code, 303)
        self.assertIn("result=replied", followup.headers["location"])
        self.assertEqual(len(self.sent_messages), 2)

        # Replying directly on 48h inbox event also works (and does not duplicate active case draft)
        inbox_reply = self.client.request(
            "POST",
            f"/dashboard/librarian/inbox/{ev.seq}/reply",
            body=urlencode({"reply_text": "私信直接补答测试"}).encode(),
            headers={**self.same_origin, "cookie": bob_cookie},
        )
        self.assertEqual(inbox_reply.status_code, 303)
        self.assertIn("result=replied", inbox_reply.headers["location"])
        self.assertEqual(len(self.sent_messages), 3)

        # 4) Preset draft workflow: Bob cannot publish (403); Admin AI-rejected first, then passes & hot-reloads!
        drafts = self.store.list_preset_drafts(status="draft")
        self.assertEqual(len(drafts), 1)
        draft = drafts[0]
        did = draft["draft_id"]

        publish_payload = urlencode(
            {
                "mode": "create",
                "target_preset_id": "",
                "preset_id": "preset_silent_pod",
                "title": "静音舱预约",
                "aliases": "静音舱\n静音舱怎么预约",
                "applicability": "适用于读者咨询图书馆静音舱预约规则与使用时长，不适用于设备故障报修。",
                "body": "静音舱可通过图书馆预约系统提前 1 天预约，每次最长使用 2 小时。",
                "intent": "publish",
            }
        ).encode()
        bob_pub = self.client.request(
            "POST",
            f"/dashboard/presets/drafts/{did}/save",
            body=publish_payload,
            headers={**self.same_origin, "cookie": bob_cookie},
        )
        self.assertEqual(bob_pub.status_code, 403)

        # Deterministic PII rejection blocks publish even for admin
        pii_payload = urlencode(
            {
                "mode": "create",
                "target_preset_id": "",
                "preset_id": "preset_silent_pod",
                "title": "静音舱预约",
                "aliases": "静音舱\n静音舱怎么预约",
                "applicability": "适用于静音舱预约咨询。",
                "body": "已帮您预约成功，请联系手机号 13800138000。",
                "intent": "publish",
            }
        ).encode()
        pii_rej = self.client.request(
            "POST",
            f"/dashboard/presets/drafts/{did}/save",
            body=pii_payload,
            headers={**self.same_origin, "cookie": admin_cookie},
        )
        self.assertEqual(pii_rej.status_code, 303)
        self.assertIn("result=ai-rejected", pii_rej.headers["location"])
        self.assertIsNone(self.responder.preset_catalog.match_exact("静音舱"))

        # Independent AI review rejection blocks publish too
        self.ai_audit_pass = False
        ai_rej = self.client.request(
            "POST",
            f"/dashboard/presets/drafts/{did}/save",
            body=publish_payload,
            headers={**self.same_origin, "cookie": admin_cookie},
        )
        self.assertEqual(ai_rej.status_code, 303)
        self.assertIn("result=ai-rejected", ai_rej.headers["location"])
        self.assertIsNone(self.responder.preset_catalog.match_exact("静音舱"))

        # AI review passes -> dynamic file written & PresetCatalog hot-reloaded!
        self.ai_audit_pass = True
        pub_ok = self.client.request(
            "POST",
            f"/dashboard/presets/drafts/{did}/save",
            body=publish_payload,
            headers={**self.same_origin, "cookie": admin_cookie},
        )
        self.assertEqual(pub_ok.status_code, 303)
        self.assertIn("result=published", pub_ok.headers["location"])

        hit = self.responder.preset_catalog.match_exact("静音舱怎么预约？")
        self.assertIsNotNone(hit)
        self.assertEqual(hit.preset_id, "preset_silent_pod")
        self.assertTrue(hit.is_dynamic)

        # 5) 49h later: old 12h session expired (401), and after re-login 48h window blocks replies
        self.now[0] += 49 * 3600
        self.assertEqual(
            self.client.request("GET", "/dashboard/librarian", headers={"cookie": bob_cookie}).status_code,
            401,
        )
        bob_cookie = self._login("bob_staff", "bob-password-123")
        expired = self.client.request(
            "POST",
            f"/dashboard/librarian/cases/{case.case_id}/reply",
            body=urlencode({"reply_text": "超时回复", "reader_event_snapshot": ev.seq}).encode(),
            headers={**self.same_origin, "cookie": bob_cookie},
        )
        self.assertEqual(expired.status_code, 303)
        self.assertIn("result=quota-blocked", expired.headers["location"])
        self.assertEqual(len(self.sent_messages), 3)

    def test_logout_password_reset_reserved_self_last_admin_and_redirect_clamps(self):
        admin_cookie = self._login("admin", "admin-secret-password")

        # 1) Reserved bootstrap usernames (admin, librarian) cannot be created via dashboard
        for reserved in ("admin", "librarian", "Admin"):
            r_res = self.client.request(
                "POST",
                "/dashboard/admin/users/create",
                body=urlencode(
                    {
                        "username": reserved,
                        "display_name": "保留名",
                        "password": "password-123",
                        "role": "librarian",
                    }
                ).encode(),
                headers={**self.same_origin, "cookie": admin_cookie},
            )
            self.assertEqual(r_res.status_code, 303, msg=reserved)
            self.assertIn("result=reserved", r_res.headers["location"], msg=reserved)

        # 2) Even if a legacy disabled DB `admin` row exists, env bootstrap admin does NOT loop
        self.store.create_dashboard_user(
            username="admin",
            password="legacy-db-password",
            display_name="Legacy Admin",
            role="admin",
            is_active=False,
        )
        env_admin_cookie = self._login("admin", "admin-secret-password")
        env_admin_page = self.client.request(
            "GET", "/dashboard/admin", headers={"cookie": env_admin_cookie}
        )
        self.assertEqual(env_admin_page.status_code, 200)

        # 3) Create librarian user, verify password reset invalidates active sessions
        self.store.create_dashboard_user(
            username="carol_lib",
            password="old-password-123",
            display_name="卡罗尔",
            role="librarian",
            permissions=("view_workbench",),
        )
        carol_cookie = self._login("carol_lib", "old-password-123")
        self.assertEqual(
            self.client.request("GET", "/dashboard/librarian", headers={"cookie": carol_cookie}).status_code,
            200,
        )
        pw_reset = self.client.request(
            "POST",
            "/dashboard/admin/users/carol_lib/password",
            body=urlencode({"new_password": "new-password-456"}).encode(),
            headers={**self.same_origin, "cookie": env_admin_cookie},
        )
        self.assertEqual(pw_reset.status_code, 303)
        self.assertIn("result=pw-updated", pw_reset.headers["location"])
        # Old cookie immediately invalidated, old password fails, new password works
        self.assertEqual(
            self.client.request("GET", "/dashboard/librarian", headers={"cookie": carol_cookie}).status_code,
            401,
        )
        bad_old = self.client.request(
            "POST",
            "/dashboard/login",
            body=urlencode({"username": "carol_lib", "password": "old-password-123"}).encode(),
            headers=self.same_origin,
        )
        self.assertEqual(bad_old.status_code, 401)
        carol_new_cookie = self._login("carol_lib", "new-password-456")

        monitor_page = "/dashboard/admin/monitor?filter=abnormal"
        monitor_login = self.client.request(
            "GET", "/dashboard/login?" + urlencode({"next": monitor_page}),
            headers={"cookie": carol_new_cookie},
        )
        self.assertEqual(monitor_login.status_code, 303)
        self.assertEqual(monitor_login.headers["location"], monitor_page)

        # 4) Non-admin next=/dashboard/eval is clamped to /dashboard/librarian on POST & GET login
        eval_login = self.client.request(
            "POST",
            "/dashboard/login",
            body=urlencode(
                {
                    "username": "carol_lib",
                    "password": "new-password-456",
                    "next": "/dashboard/eval?tab=cases",
                }
            ).encode(),
            headers=self.same_origin,
        )
        self.assertEqual(eval_login.status_code, 303)
        self.assertEqual(eval_login.headers["location"], "/dashboard/librarian")

        eval_get_login = self.client.request(
            "GET",
            "/dashboard/login?next=/dashboard/eval",
            headers={"cookie": carol_new_cookie},
        )
        self.assertEqual(eval_get_login.status_code, 303)
        self.assertEqual(eval_get_login.headers["location"], "/dashboard/librarian")

        # 5) POST /dashboard/logout enforces CSRF, revokes session, and clears cookie
        bad_logout = self.client.request(
            "POST",
            "/dashboard/logout",
            headers={"origin": "https://evil.example", "cookie": carol_new_cookie},
        )
        self.assertEqual(bad_logout.status_code, 403)

        ok_logout = self.client.request(
            "POST",
            "/dashboard/logout",
            headers={**self.same_origin, "cookie": carol_new_cookie},
        )
        self.assertEqual(ok_logout.status_code, 303)
        self.assertEqual(ok_logout.headers["location"], "/dashboard/login")
        self.assertTrue(
            any("library_dashboard_session=" in c and "Max-Age=0" in c for c in ok_logout.set_cookies)
            or any("library_dashboard_session=\"\"" in c for c in ok_logout.set_cookies)
        )
        self.assertEqual(
            self.client.request("GET", "/dashboard/librarian", headers={"cookie": carol_new_cookie}).status_code,
            401,
        )

        # 6) reviewer_only user lands on /dashboard/presets and brand home links to /dashboard/presets
        self.store.create_dashboard_user(
            username="rev_only",
            password="rev-password-123",
            display_name="审核员",
            role="librarian",
            permissions=("review_preset",),
        )
        rev_login = self.client.request(
            "POST",
            "/dashboard/login",
            body=urlencode(
                {
                    "username": "rev_only",
                    "password": "rev-password-123",
                    "next": "/dashboard/librarian",
                }
            ).encode(),
            headers=self.same_origin,
        )
        self.assertEqual(rev_login.status_code, 303)
        self.assertEqual(rev_login.headers["location"], "/dashboard/presets")
        rev_cookie = _extract_cookie(rev_login.set_cookies, "library_dashboard_session")
        rev_already = self.client.request("GET", "/dashboard/login", headers={"cookie": rev_cookie})
        self.assertEqual(rev_already.status_code, 303)
        self.assertEqual(rev_already.headers["location"], "/dashboard/presets")
        rev_page = self.client.request("GET", "/dashboard/presets", headers={"cookie": rev_cookie})
        self.assertEqual(rev_page.status_code, 200)
        self.assertIn('class="brand" href="/dashboard/presets"', rev_page.text)

        # 7) Self-disable / self-demote & last-active-admin protection when env admin_password is empty
        db_only_app = FastAPI()
        db_only_app.include_router(
            create_dashboard_router(
                admin_password="",
                librarian_password="lib-only-password",
                public_origin="https://dashboard.example",
            )
        )
        db_only_app.state.support_pipeline = self.pipeline
        db_only_app.state.support_responder = self.responder
        db_client = _CookieASGIClient(db_only_app)
        self.store.create_dashboard_user(
            username="sole_admin",
            password="sole-admin-pass",
            display_name="唯一管理员",
            role="admin",
        )
        sole_login = db_client.request(
            "POST",
            "/dashboard/login",
            body=urlencode({"username": "sole_admin", "password": "sole-admin-pass"}).encode(),
            headers=self.same_origin,
        )
        self.assertEqual(sole_login.status_code, 303)
        sole_cookie = _extract_cookie(sole_login.set_cookies, "library_dashboard_session")

        # Cannot disable or demote self
        self_disable = db_client.request(
            "POST",
            "/dashboard/admin/users/sole_admin/update",
            body=urlencode({"display_name": "唯一管理员", "role": "admin", "is_active": "0"}).encode(),
            headers={**self.same_origin, "cookie": sole_cookie},
        )
        self.assertEqual(self_disable.status_code, 303)
        self.assertIn("result=self-protected", self_disable.headers["location"])

        self_demote = db_client.request(
            "POST",
            "/dashboard/admin/users/sole_admin/update",
            body=urlencode({"display_name": "唯一管理员", "role": "librarian", "is_active": "1"}).encode(),
            headers={**self.same_origin, "cookie": sole_cookie},
        )
        self.assertEqual(self_demote.status_code, 303)
        self.assertIn("result=self-protected", self_demote.headers["location"])
        self.assertTrue(self.store.get_dashboard_user("sole_admin")["is_active"])
        self.assertEqual(self.store.get_dashboard_user("sole_admin")["role"], "admin")

if __name__ == "__main__":
    unittest.main()
