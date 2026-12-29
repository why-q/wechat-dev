"""End-to-end route tests for Step 5: Session/RBAC auth, direct staff replies, and dual-reviewed presets."""

from __future__ import annotations

import json
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

if __package__:
    from tests._step5_routes_fixtures import (
        _Step5EndToEndRouteTestsSupport,
    )
else:
    from _step5_routes_fixtures import (
        _Step5EndToEndRouteTestsSupport,
    )

class Step5EndToEndRouteTests(_Step5EndToEndRouteTestsSupport):
    def test_workbench_chat_is_private_and_requires_view_permission_and_origin(self):
        path = "/dashboard/librarian/chat"
        body = urlencode({"question": "开馆时间"}).encode()
        self.assertEqual(self.client.request("POST", path, headers=self.same_origin, body=body).status_code, 401)
        for user, permission in (("draft_user", "draft_preset"), ("view_user", "view_workbench")):
            self.store.create_dashboard_user(username=user, password="test-password", permissions=[permission])
            headers = {**self.same_origin, "cookie": self._login(user, "test-password")}
            response = self.client.request("POST", path, headers=headers, body=body)
            if permission == "draft_preset":
                self.assertEqual(response.status_code, 403)
                continue
            self.assertEqual(response.status_code, 200)
            self.assertEqual(json.loads(response.text)["answer"], "每日 08:00-22:30 开放。")
            self.assertEqual(response.headers["cache-control"], "no-store")
            foreign = {**headers, "origin": "https://other.example"}
            self.assertEqual(self.client.request("POST", path, headers=foreign, body=body).status_code, 403)
            handoff = self.client.request("POST", path, headers=headers, body=urlencode({"question": "转人工"}).encode())
            self.assertEqual(handoff.status_code, 200)
        self.assertEqual(self.store.count_librarian_inbox(), 0)
        self.assertEqual(self.store.get_open_case_counts()["open_count"], 0)
        self.assertEqual(self.sent_messages, [])

    def test_workbench_chat_limits_history_and_hides_upstream_errors(self):
        headers = {**self.same_origin, "cookie": self._login("admin", "admin-secret-password")}

        def ask(**fields):
            return self.client.request(
                "POST", "/dashboard/librarian/chat", headers=headers, body=urlencode(fields, doseq=True).encode(),
            )

        for fields in (
            {"question": " \n"}, {"question": "问" * 1001}, {"question": ["问题一", "问题二"]},
            {"question": "追问", "history": ["单条"]}, {"question": "追问", "history": ["问", "答"] * 4},
            {"question": "追问", "history": ["问", "答" * 1001]}, {"question": "追问", "reader_id": "other"},
        ):
            with self.subTest(keys=fields.keys()):
                self.assertEqual(ask(**fields).status_code, 400)
        with patch.object(self.responder, "answer_staff_chat", side_effect=RuntimeError("private upstream detail")):
            failed = ask(question="追问", history=["问", "答"] * 3)
            self.assertEqual(failed.status_code, 503)
            self.assertNotIn("private upstream detail", failed.text)

if __name__ == "__main__":
    from test_step5_routes_user_admin_routes import Step5EndToEndRouteTestsUserAdminRoutes as _Step5EndToEndRouteTestsUserAdminRoutes
    from test_step5_routes_direct_reply_and_quota import Step5EndToEndRouteTestsDirectReplyAndQuota as _Step5EndToEndRouteTestsDirectReplyAndQuota
    from test_step5_routes_preset_draft_editing import Step5EndToEndRouteTestsPresetDraftEditing as _Step5EndToEndRouteTestsPresetDraftEditing
    from test_step5_routes_login_and_rate_limits import Step5EndToEndRouteTestsLoginAndRateLimits as _Step5EndToEndRouteTestsLoginAndRateLimits
    from test_step5_routes_preset_publish_and_review import Step5EndToEndRouteTestsPresetPublishAndReview as _Step5EndToEndRouteTestsPresetPublishAndReview
    from test_step5_routes_password_and_session_security import Step5EndToEndRouteTestsPasswordAndSessionSecurity as _Step5EndToEndRouteTestsPasswordAndSessionSecurity
    from test_step5_routes_staff_reply_and_shadow_send import Step5EndToEndRouteTestsStaffReplyAndShadowSend as _Step5EndToEndRouteTestsStaffReplyAndShadowSend
    from test_step5_routes_self_service_password import Step5EndToEndRouteTestsSelfServicePassword as _Step5EndToEndRouteTestsSelfServicePassword
    from test_step5_routes_librarian_ui_copy import Step5EndToEndRouteTestsLibrarianUiCopy as _Step5EndToEndRouteTestsLibrarianUiCopy
    unittest.main()
