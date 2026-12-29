from __future__ import annotations

import unittest
from urllib.parse import urlencode
from fastapi import FastAPI
from support_backend.dashboard import create_dashboard_router

if __package__:
    from tests._step5_routes_fixtures import (
        _CookieASGIClient,
        _Step5EndToEndRouteTestsSupport,
    )
else:
    from _step5_routes_fixtures import (
        _CookieASGIClient,
        _Step5EndToEndRouteTestsSupport,
    )

class Step5EndToEndRouteTestsSelfServicePassword(_Step5EndToEndRouteTestsSupport):
    def test_self_service_password_change_librarian_admin_and_guards(self):
        # 1) Unauthenticated access: HTML redirects to login with next, non-HTML returns 401
        unauth_html = self.client.request(
            "GET", "/dashboard/account/password", headers={"accept": "text/html"}
        )
        self.assertEqual(unauth_html.status_code, 303)
        self.assertEqual(
            unauth_html.headers["location"],
            "/dashboard/login?next=/dashboard/account/password",
        )
        unauth_api = self.client.request("GET", "/dashboard/account/password")
        self.assertEqual(unauth_api.status_code, 401)

        # Seed DB librarian (zero permissions), DB admin, and a bystander DB user
        self.store.create_dashboard_user(
            username="lib_self",
            password="LibOldPassword#1",
            display_name="自助馆员",
            role="librarian",
            permissions=(),
        )
        self.store.create_dashboard_user(
            username="admin_self",
            password="AdmOldPassword#1",
            display_name="自助管理员",
            role="admin",
        )
        self.store.create_dashboard_user(
            username="bystander_u",
            password="KeepBystander#1",
            display_name="旁观馆员",
            role="librarian",
            permissions=("view_workbench",),
        )

        # 2) DB librarian (even with zero permissions) sees page + sidebar link and can change own password
        lib_cookie_a = self._login("lib_self", "LibOldPassword#1")
        lib_cookie_b = self._login("lib_self", "LibOldPassword#1")
        lib_page = self.client.request(
            "GET", "/dashboard/account/password", headers={"cookie": lib_cookie_a}
        )
        self.assertEqual(lib_page.status_code, 200)
        self.assertIn('action="/dashboard/account/password"', lib_page.text)
        self.assertIn('href="/dashboard/account/password" aria-current="page"', lib_page.text)

        # Cross-origin CSRF blocked
        csrf_bad = self.client.request(
            "POST",
            "/dashboard/account/password",
            body=urlencode(
                {
                    "current_password": "LibOldPassword#1",
                    "new_password": "LibNewPassword#2",
                    "confirm_password": "LibNewPassword#2",
                }
            ).encode(),
            headers={"origin": "https://evil.example.com", "cookie": lib_cookie_a},
        )
        self.assertEqual(csrf_bad.status_code, 403)

        # Validation guards: mismatch, invalid policy, wrong current, same password
        mismatch = self.client.request(
            "POST",
            "/dashboard/account/password",
            body=urlencode(
                {
                    "current_password": "LibOldPassword#1",
                    "new_password": "LibNewPassword#2",
                    "confirm_password": "DifferentPass#2",
                }
            ).encode(),
            headers={**self.same_origin, "cookie": lib_cookie_a},
        )
        self.assertEqual(mismatch.status_code, 303)
        self.assertIn("result=mismatch", mismatch.headers["location"])

        short_pw = self.client.request(
            "POST",
            "/dashboard/account/password",
            body=urlencode(
                {
                    "current_password": "LibOldPassword#1",
                    "new_password": "12345",
                    "confirm_password": "12345",
                }
            ).encode(),
            headers={**self.same_origin, "cookie": lib_cookie_a},
        )
        self.assertEqual(short_pw.status_code, 303)
        self.assertIn("result=invalid", short_pw.headers["location"])

        wrong_cur = self.client.request(
            "POST",
            "/dashboard/account/password",
            body=urlencode(
                {
                    "current_password": "WrongOldPassword",
                    "new_password": "LibNewPassword#2",
                    "confirm_password": "LibNewPassword#2",
                }
            ).encode(),
            headers={**self.same_origin, "cookie": lib_cookie_a},
        )
        self.assertEqual(wrong_cur.status_code, 303)
        self.assertIn("result=wrong-current", wrong_cur.headers["location"])

        same_pw = self.client.request(
            "POST",
            "/dashboard/account/password",
            body=urlencode(
                {
                    "current_password": "LibOldPassword#1",
                    "new_password": "LibOldPassword#1",
                    "confirm_password": "LibOldPassword#1",
                }
            ).encode(),
            headers={**self.same_origin, "cookie": lib_cookie_a},
        )
        self.assertEqual(same_pw.status_code, 303)
        self.assertIn("result=same", same_pw.headers["location"])

        # Successful change ignores spoofed `username` field, revokes all sessions, clears cookie, redirects to login notice
        ok_lib = self.client.request(
            "POST",
            "/dashboard/account/password",
            body=urlencode(
                {
                    "username": "bystander_u",
                    "current_password": "LibOldPassword#1",
                    "new_password": "LibNewPassword#2",
                    "confirm_password": "LibNewPassword#2",
                }
            ).encode(),
            headers={**self.same_origin, "cookie": lib_cookie_a},
        )
        self.assertEqual(ok_lib.status_code, 303)
        self.assertEqual(ok_lib.headers["location"], "/dashboard/login?notice=pw-changed")
        self.assertIn("Max-Age=0", ok_lib.headers.get("set-cookie", ""))

        # Both old librarian sessions immediately fail
        self.assertEqual(
            self.client.request("GET", "/dashboard/account/password", headers={"cookie": lib_cookie_a}).status_code,
            401,
        )
        self.assertEqual(
            self.client.request("GET", "/dashboard/account/password", headers={"cookie": lib_cookie_b}).status_code,
            401,
        )
        # Login page shows friendly confirmation banner
        login_notice_page = self.client.request("GET", "/dashboard/login?notice=pw-changed")
        self.assertEqual(login_notice_page.status_code, 200)
        self.assertIn("密码已修改，请使用新密码重新登录。", login_notice_page.text)
        # Old password rejected, new password works, bystander unaffected
        self.assertEqual(
            self.client.request(
                "POST",
                "/dashboard/login",
                body=urlencode({"username": "lib_self", "password": "LibOldPassword#1"}).encode(),
                headers=self.same_origin,
            ).status_code,
            401,
        )
        self._login("lib_self", "LibNewPassword#2")
        self._login("bystander_u", "KeepBystander#1")

        # 3) DB admin also sees sidebar link and can self-service change own password
        admin_cookie_a = self._login("admin_self", "AdmOldPassword#1")
        admin_cookie_b = self._login("admin_self", "AdmOldPassword#1")
        admin_overview = self.client.request(
            "GET", "/dashboard/admin", headers={"cookie": admin_cookie_a}
        )
        self.assertEqual(admin_overview.status_code, 200)
        self.assertIn('href="/dashboard/account/password"', admin_overview.text)

        ok_admin = self.client.request(
            "POST",
            "/dashboard/account/password",
            body=urlencode(
                {
                    "current_password": "AdmOldPassword#1",
                    "new_password": "AdmNewPassword#2",
                    "confirm_password": "AdmNewPassword#2",
                }
            ).encode(),
            headers={**self.same_origin, "cookie": admin_cookie_a},
        )
        self.assertEqual(ok_admin.status_code, 303)
        self.assertEqual(ok_admin.headers["location"], "/dashboard/login?notice=pw-changed")
        self.assertEqual(
            self.client.request("GET", "/dashboard/admin", headers={"cookie": admin_cookie_a}).status_code,
            401,
        )
        self.assertEqual(
            self.client.request("GET", "/dashboard/admin", headers={"cookie": admin_cookie_b}).status_code,
            401,
        )
        new_admin_cookie = self._login("admin_self", "AdmNewPassword#2")
        self.assertEqual(
            self.client.request("GET", "/dashboard/admin", headers={"cookie": new_admin_cookie}).status_code,
            200,
        )

        # 4) Rate limiting after repeated wrong current password attempts (5 per 5m per IP/account; 1 already recorded for lib_self on this IP)
        for _ in range(4):
            r_fail = self.client.request(
                "POST",
                "/dashboard/account/password",
                body=urlencode(
                    {
                        "current_password": "WrongAgain#123",
                        "new_password": "AdmNewPassword#3",
                        "confirm_password": "AdmNewPassword#3",
                    }
                ).encode(),
                headers={**self.same_origin, "cookie": new_admin_cookie},
            )
            self.assertEqual(r_fail.status_code, 303)
            self.assertIn("result=wrong-current", r_fail.headers["location"])
        r_limited = self.client.request(
            "POST",
            "/dashboard/account/password",
            body=urlencode(
                {
                    "current_password": "AdmNewPassword#2",
                    "new_password": "AdmNewPassword#3",
                    "confirm_password": "AdmNewPassword#3",
                }
            ).encode(),
            headers={**self.same_origin, "cookie": new_admin_cookie},
        )
        self.assertEqual(r_limited.status_code, 303)
        self.assertIn("result=rate-limited", r_limited.headers["location"])

        # 5) Env bootstrap admin & librarian see read-only guidance and POST returns env-managed without creating DB rows
        env_admin_cookie = self._login("admin", "admin-secret-password")
        env_admin_get = self.client.request(
            "GET", "/dashboard/account/password", headers={"cookie": env_admin_cookie}
        )
        self.assertEqual(env_admin_get.status_code, 200)
        self.assertNotIn('action="/dashboard/account/password"', env_admin_get.text)
        self.assertIn("SUPPORT_DASHBOARD_ADMIN_PASSWORD", env_admin_get.text)
        env_admin_post = self.client.request(
            "POST",
            "/dashboard/account/password",
            body=urlencode(
                {
                    "current_password": "admin-secret-password",
                    "new_password": "TryOverride#123",
                    "confirm_password": "TryOverride#123",
                }
            ).encode(),
            headers={**self.same_origin, "cookie": env_admin_cookie},
        )
        self.assertEqual(env_admin_post.status_code, 303)
        self.assertIn("result=env-managed", env_admin_post.headers["location"])
        self.assertIsNone(self.store.get_dashboard_user("admin"))

        env_lib_app = FastAPI()
        env_lib_app.include_router(
            create_dashboard_router(
                admin_password="admin-secret-password",
                librarian_password="librarian-secret-password",
                public_origin="https://dashboard.example",
            )
        )
        env_lib_app.state.support_pipeline = self.pipeline
        env_lib_app.state.support_responder = self.responder
        env_lib_client = _CookieASGIClient(env_lib_app)
        env_lib_login = env_lib_client.request(
            "POST",
            "/dashboard/login",
            body=urlencode(
                {"username": "librarian", "password": "librarian-secret-password"}
            ).encode(),
            headers=self.same_origin,
        )
        self.assertEqual(env_lib_login.status_code, 303)
        env_lib_cookie = env_lib_login.headers["set-cookie"].split(";", 1)[0]
        env_lib_get = env_lib_client.request(
            "GET", "/dashboard/account/password", headers={"cookie": env_lib_cookie}
        )
        self.assertEqual(env_lib_get.status_code, 200)
        self.assertNotIn('action="/dashboard/account/password"', env_lib_get.text)
        self.assertIn("系统内置的公共馆员账号", env_lib_get.text)
        self.assertNotIn("SUPPORT_DASHBOARD_LIBRARIAN_PASSWORD", env_lib_get.text)
        self.assertNotIn("环境变量", env_lib_get.text)
        env_lib_post = env_lib_client.request(
            "POST",
            "/dashboard/account/password",
            body=urlencode(
                {
                    "current_password": "librarian-secret-password",
                    "new_password": "TryOverride#123",
                    "confirm_password": "TryOverride#123",
                }
            ).encode(),
            headers={**self.same_origin, "cookie": env_lib_cookie},
        )
        self.assertEqual(env_lib_post.status_code, 303)
        self.assertIn("result=env-managed", env_lib_post.headers["location"])
        self.assertIsNone(self.store.get_dashboard_user("librarian"))

if __name__ == "__main__":
    unittest.main()
