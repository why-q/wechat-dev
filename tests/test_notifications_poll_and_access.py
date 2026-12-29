from __future__ import annotations

import json
import re
import unittest
from support_backend.auth import PERM_VIEW_WORKBENCH
from support_backend.filters import FilterDecision
from support_backend.notifications import NOTIFICATION_SCRIPT, NOTIFICATION_SCRIPT_SHA256

if __package__:
    from tests._notifications_fixtures import (
        _NotificationRouteAndCSPTestsSupport,
        _basic_auth,
    )
else:
    from _notifications_fixtures import (
        _NotificationRouteAndCSPTestsSupport,
        _basic_auth,
    )

class NotificationRouteAndCSPTests(_NotificationRouteAndCSPTestsSupport):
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

if __name__ == "__main__":
    unittest.main()
