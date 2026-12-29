from __future__ import annotations

import unittest
from urllib.parse import urlencode
from fastapi import FastAPI
from support_backend.dashboard import create_dashboard_router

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

class Step5EndToEndRouteTestsPasswordAndSessionSecurity(_Step5EndToEndRouteTestsSupport):
    def test_env_account_session_invalidated_on_password_rotation_and_logout(self):
        from support_backend.dashboard import _split_session_cookie

        def _make_client(admin_pw: str, lib_pw: str) -> _CookieASGIClient:
            app = FastAPI()
            app.include_router(
                create_dashboard_router(
                    admin_password=admin_pw,
                    librarian_password=lib_pw,
                    public_origin="https://dashboard.example",
                )
            )
            app.state.support_pipeline = self.pipeline
            app.state.support_responder = self.responder
            return _CookieASGIClient(app)

        def _login_on(client: _CookieASGIClient, username: str, password: str) -> str:
            resp = client.request(
                "POST",
                "/dashboard/login",
                body=urlencode({"username": username, "password": password}).encode(),
                headers=self.same_origin,
            )
            self.assertEqual(resp.status_code, 303)
            cookie = _extract_cookie(resp.set_cookies, "library_dashboard_session")
            self.assertTrue(cookie)
            return cookie

        client_v1 = _make_client("admin-pass-v1", "lib-pass-v1")

        # Create a DB-backed librarian to ensure DB sessions stay untagged and survive env rotation
        self.store.create_dashboard_user(
            username="db_librarian",
            password="db-user-pass-123",
            display_name="数据库馆员",
            role="librarian",
            permissions=("view_workbench",),
        )

        admin_cookie_v1 = _login_on(client_v1, "admin", "admin-pass-v1")
        lib_cookie_v1 = _login_on(client_v1, "librarian", "lib-pass-v1")
        db_cookie = _login_on(client_v1, "db_librarian", "db-user-pass-123")

        admin_val_v1 = admin_cookie_v1.split("=", 1)[1]
        lib_val_v1 = lib_cookie_v1.split("=", 1)[1]
        db_val = db_cookie.split("=", 1)[1]
        self.assertIn(".", admin_val_v1)
        self.assertIn(".", lib_val_v1)
        self.assertNotIn(".", db_val)

        # All cookies work before rotation
        self.assertEqual(
            client_v1.request("GET", "/dashboard/admin", headers={"cookie": admin_cookie_v1}).status_code,
            200,
        )
        self.assertEqual(
            client_v1.request("GET", "/dashboard/librarian", headers={"cookie": lib_cookie_v1}).status_code,
            200,
        )
        self.assertEqual(
            client_v1.request("GET", "/dashboard/librarian", headers={"cookie": db_cookie}).status_code,
            200,
        )

        # Logout with tagged env cookie deletes the raw_token row from SQLite
        lib_raw_logout, _ = _split_session_cookie(lib_val_v1)
        self.assertIsNotNone(self.store.get_dashboard_session(lib_raw_logout))
        logout_resp = client_v1.request(
            "POST",
            "/dashboard/logout",
            headers={**self.same_origin, "cookie": lib_cookie_v1},
        )
        self.assertEqual(logout_resp.status_code, 303)
        self.assertIsNone(self.store.get_dashboard_session(lib_raw_logout))
        self.assertEqual(
            client_v1.request("GET", "/dashboard/librarian", headers={"cookie": lib_cookie_v1}).status_code,
            401,
        )

        # Re-login as env librarian, then simulate server restart with rotated env passwords
        lib_cookie_v1_fresh = _login_on(client_v1, "librarian", "lib-pass-v1")
        admin_raw_v1, _ = _split_session_cookie(admin_val_v1)
        lib_raw_v1, _ = _split_session_cookie(lib_cookie_v1_fresh.split("=", 1)[1])

        client_v2 = _make_client("admin-pass-v2", "lib-pass-v2")

        # Old env admin & env librarian cookies immediately fail and purge their DB session rows
        self.assertEqual(
            client_v2.request("GET", "/dashboard/admin", headers={"cookie": admin_cookie_v1}).status_code,
            401,
        )
        self.assertIsNone(self.store.get_dashboard_session(admin_raw_v1))

        self.assertEqual(
            client_v2.request("GET", "/dashboard/librarian", headers={"cookie": lib_cookie_v1_fresh}).status_code,
            401,
        )
        self.assertIsNone(self.store.get_dashboard_session(lib_raw_v1))

        # Untagged raw token for env account is also rejected
        forged_raw = self.store.create_dashboard_session("admin", "admin", ttl_seconds=600)
        self.assertEqual(
            client_v2.request(
                "GET",
                "/dashboard/admin",
                headers={"cookie": f"library_dashboard_session={forged_raw}"},
            ).status_code,
            401,
        )
        self.assertIsNone(self.store.get_dashboard_session(forged_raw))

        # DB-backed user session continues working seamlessly across env password rotation
        self.assertEqual(
            client_v2.request("GET", "/dashboard/librarian", headers={"cookie": db_cookie}).status_code,
            200,
        )

        # Break-glass env_admin when DB 'admin' row is inactive:
        # 1) Old untagged DB admin cookie must NOT be upgraded to env_admin once DB admin is disabled
        self.store.create_dashboard_user(
            username="admin",
            password="db-admin-password-1",
            display_name="DB管理员",
            role="admin",
        )
        db_admin_cookie = _login_on(client_v2, "admin", "db-admin-password-1")
        self.assertNotIn(".", db_admin_cookie.split("=", 1)[1])
        self.store.update_dashboard_user("admin", is_active=False, has_bootstrap_admin=True)
        self.assertEqual(
            client_v2.request("GET", "/dashboard/admin", headers={"cookie": db_admin_cookie}).status_code,
            401,
        )

        # 2) Break-glass login with current env admin_password works, and invalidates when rotated again
        breakglass_cookie_v2 = _login_on(client_v2, "admin", "admin-pass-v2")
        self.assertIn(".", breakglass_cookie_v2.split("=", 1)[1])
        self.assertEqual(
            client_v2.request("GET", "/dashboard/admin", headers={"cookie": breakglass_cookie_v2}).status_code,
            200,
        )
        client_v3 = _make_client("admin-pass-v3", "lib-pass-v2")
        bg_raw_v2, _ = _split_session_cookie(breakglass_cookie_v2.split("=", 1)[1])
        self.assertEqual(
            client_v3.request("GET", "/dashboard/admin", headers={"cookie": breakglass_cookie_v2}).status_code,
            401,
        )
        self.assertIsNone(self.store.get_dashboard_session(bg_raw_v2))

if __name__ == "__main__":
    unittest.main()
