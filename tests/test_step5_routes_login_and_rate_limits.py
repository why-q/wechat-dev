from __future__ import annotations

import base64
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlencode
from fastapi import FastAPI
from support_backend import SupportStore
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

class Step5EndToEndRouteTestsLoginAndRateLimits(_Step5EndToEndRouteTestsSupport):
    def test_login_rejects_stale_verified_credential(self):
        username = "race_user"
        old_password = "old-password"
        new_password = "new-password"
        self.store.create_dashboard_user(username=username, password=old_password)
        create_session = self.store.create_dashboard_session

        with SupportStore(self.root / "support.db", clock=lambda: self.now[0]) as writer:
            def reset_then_create(*args, **kwargs):
                self.assertTrue(writer.set_dashboard_user_password(username, new_password))
                return create_session(*args, **kwargs)

            with patch.object(self.store, "create_dashboard_session", side_effect=reset_then_create):
                response = self.client.request(
                    "POST", "/dashboard/login",
                    body=urlencode({"username": username, "password": old_password}).encode(),
                    headers=self.same_origin,
                )

        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.set_cookies, [])
        cookie = self._login(username, new_password)
        self.assertEqual(
            self.client.request("GET", "/dashboard/account/password", headers={"cookie": cookie}).status_code,
            200,
        )

    def test_auth_attempt_reserves_before_verify(self):
        username = "race_user"
        self.store.create_dashboard_user(username=username, password="current-password")
        cookie = self._login(username, "current-password")

        def request(
            kind: str, password: str, client_ip: str, *, new_password: str = "new-password"
        ) -> SimpleNamespace:
            if kind == "login":
                return self.client.request(
                    "POST", "/dashboard/login",
                    body=urlencode({"username": username, "password": password}).encode(),
                    headers=self.same_origin,
                    client_ip=client_ip,
                )
            if kind == "basic":
                credentials = base64.b64encode(f"{username}:{password}".encode()).decode("ascii")
                return self.client.request(
                    "GET", "/dashboard/account/password",
                    headers={"authorization": f"Basic {credentials}"},
                    client_ip=client_ip,
                )
            return self.client.request(
                "POST", "/dashboard/account/password",
                body=urlencode({
                    "current_password": password,
                    "new_password": new_password,
                    "confirm_password": new_password,
                }).encode(),
                headers={**self.same_origin, "cookie": cookie},
                client_ip=client_ip,
            )

        for index, (kind, blocked_kind, limit) in enumerate((
            ("login", "basic", 10), ("basic", "login", 10), ("change", "change", 5),
        )):
            with self.subTest(kind=kind):
                client_ip = f"198.51.100.{index + 1}"
                entered, resume = threading.Event(), threading.Event()

                def verify(password: str, _stored_hash: str) -> bool:
                    self.assertNotEqual(password, "blocked-password")
                    if password == "pending-password":
                        entered.set()
                        self.assertTrue(resume.wait(5))
                    return password == "current-password"

                def assert_failed(response: SimpleNamespace) -> None:
                    if kind == "change":
                        self.assertEqual(response.status_code, 303)
                        self.assertIn("result=wrong-current", response.headers["location"])
                    else:
                        self.assertEqual(response.status_code, 401)

                with (
                    patch("support_backend.db.verify_password", side_effect=verify),
                    ThreadPoolExecutor(max_workers=1) as pool,
                ):
                    for _ in range(limit - 2):
                        assert_failed(request(kind, "wrong-password", client_ip))

                    pending = pool.submit(request, kind, "pending-password", client_ip)
                    try:
                        self.assertTrue(entered.wait(5))
                        success = request(
                            blocked_kind, "current-password", client_ip, new_password="current-password"
                        )
                        self.assertEqual(success.status_code, 200 if blocked_kind == "basic" else 303)
                        if kind == "change":
                            self.assertIn("result=same", success.headers["location"])

                        assert_failed(request(kind, "wrong-password", client_ip))
                        blocked = request(blocked_kind, "blocked-password", client_ip)
                        if kind == "change":
                            self.assertEqual(blocked.status_code, 303)
                            self.assertIn("result=rate-limited", blocked.headers["location"])
                        else:
                            self.assertEqual(blocked.status_code, 429)
                            self.assertEqual(blocked.headers.get("retry-after"), "300")
                    finally:
                        resume.set()
                    assert_failed(pending.result(timeout=5))

    def test_success_releases_only_its_reservation(self):
        from support_backend.dashboard import _LoginRateLimiter

        limiter = _LoginRateLimiter(max_failures=3)
        key = {"client_ip": "", "username": "race_user"}
        limiter.record_failure(**key, now=10.0)
        successful = limiter.reserve_attempt(**key, now=10.0)
        concurrent = limiter.reserve_attempt(**key, now=10.0)
        self.assertIsNotNone(successful)
        self.assertIsNotNone(concurrent)
        self.assertIsNone(limiter.reserve_attempt(**key, now=10.0))

        limiter.record_success(**key, reservation=successful)
        self.assertIsNotNone(limiter.reserve_attempt(**key, now=10.0))
        self.assertIsNotNone(limiter.reserve_attempt(**key, now=10.0))
        self.assertIsNone(limiter.reserve_attempt(**key, now=10.0))
        self.assertIsNotNone(limiter.reserve_attempt(**key, now=310.0))

    def test_active_auth_reservations_survive_limiter_capacity_pressure(self):
        from support_backend.dashboard import _LoginRateLimiter

        limiter = _LoginRateLimiter(max_failures=1, max_keys=64)
        for index in range(32):
            self.assertIsNotNone(limiter.reserve_attempt(
                client_ip=f"198.51.100.{index + 1}", username="race_user", now=10.0
            ))
        self.assertIsNone(limiter.reserve_attempt(
            client_ip="198.51.100.33", username="race_user", now=10.0
        ))
        self.assertIsNone(limiter.reserve_attempt(
            client_ip="198.51.100.1", username="other_user", now=10.0
        ))
        self.assertIsNotNone(limiter.reserve_attempt(
            client_ip="198.51.100.33", username="race_user", now=310.0
        ))

    def test_login_and_basic_auth_rate_limiting_per_router(self):
        import base64
        from support_backend.dashboard import _LoginRateLimiter

        # 1) 10 failed form logins from IP A -> 11th returns 429 with Retry-After: 300
        for idx in range(10):
            r = self.client.request(
                "POST",
                "/dashboard/login",
                body=urlencode({"username": "admin", "password": f"wrong-{idx}"}).encode(),
                headers=self.same_origin,
                client_ip="198.51.100.10",
            )
            self.assertEqual(r.status_code, 401, msg=f"attempt {idx + 1}")

        blocked = self.client.request(
            "POST",
            "/dashboard/login",
            body=urlencode({"username": "admin", "password": "admin-secret-password"}).encode(),
            headers=self.same_origin,
            client_ip="198.51.100.10",
        )
        self.assertEqual(blocked.status_code, 429)
        self.assertEqual(blocked.headers.get("retry-after"), "300")
        self.assertIn("登录失败次数过多", blocked.text)

        # 1b) Cross-IP isolation: external IP A failing 10x as admin CANNOT DoS real admin from IP B
        real_admin_ok = self.client.request(
            "POST",
            "/dashboard/login",
            body=urlencode({"username": "admin", "password": "admin-secret-password"}).encode(),
            headers=self.same_origin,
            client_ip="203.0.113.20",
        )
        self.assertEqual(real_admin_ok.status_code, 303)

        # 2) Separate router instance has clean buckets; Basic Auth enforces 10-failure limit + Retry-After: 300
        fresh_app = FastAPI()
        fresh_app.include_router(
            create_dashboard_router(
                admin_password="admin-secret-password",
                librarian_password="lib-secret-password",
                public_origin="https://dashboard.example",
            )
        )
        fresh_app.state.support_pipeline = self.pipeline
        fresh_client = _CookieASGIClient(fresh_app)

        # record_success clears ip_user:<ip>:<user> ONLY, NEVER clearing ip:<ip> across users!
        for idx in range(9):
            r = fresh_client.request(
                "POST",
                "/dashboard/login",
                body=urlencode({"username": "admin", "password": f"bad-{idx}"}).encode(),
                headers=self.same_origin,
                client_ip="198.51.100.30",
            )
            self.assertEqual(r.status_code, 401)
        ok_lib = fresh_client.request(
            "POST",
            "/dashboard/login",
            body=urlencode({"username": "librarian", "password": "lib-secret-password"}).encode(),
            headers=self.same_origin,
            client_ip="198.51.100.30",
        )
        self.assertEqual(ok_lib.status_code, 303)
        # 1 more failure on IP 198.51.100.30 brings ip:198.51.100.30 to 10 -> next attempt gets 429
        tenth = fresh_client.request(
            "POST",
            "/dashboard/login",
            body=urlencode({"username": "admin", "password": "bad-10"}).encode(),
            headers=self.same_origin,
            client_ip="198.51.100.30",
        )
        self.assertEqual(tenth.status_code, 401)
        blocked_after_lib = fresh_client.request(
            "POST",
            "/dashboard/login",
            body=urlencode({"username": "admin", "password": "admin-secret-password"}).encode(),
            headers=self.same_origin,
            client_ip="198.51.100.30",
        )
        self.assertEqual(blocked_after_lib.status_code, 429)
        self.assertEqual(blocked_after_lib.headers.get("retry-after"), "300")

        # Basic Auth on a clean IP also enforces 10-failure rate limit -> 11th returns 429 + Retry-After: 300
        bad_basic = "Basic " + base64.b64encode(b"admin:wrong-pass").decode("ascii")
        for idx in range(10):
            rb = fresh_client.request(
                "GET",
                "/dashboard/admin",
                headers={"authorization": bad_basic},
                client_ip="198.51.100.40",
            )
            self.assertEqual(rb.status_code, 401, msg=f"basic attempt {idx + 1}")
        blocked_basic = fresh_client.request(
            "GET",
            "/dashboard/admin",
            headers={"authorization": bad_basic},
            client_ip="198.51.100.40",
        )
        self.assertEqual(blocked_basic.status_code, 429)
        self.assertEqual(blocked_basic.headers.get("retry-after"), "300")

        # 3) _LoginRateLimiter eviction preserves active bans instead of calling clear() at max_keys
        lim = _LoginRateLimiter(max_failures=3, window_seconds=300.0, max_keys=64)
        for step in range(3):
            lim.record_failure(client_ip="198.51.100.99", username="admin", now=100.0 + step)
        self.assertTrue(lim.is_limited(client_ip="198.51.100.99", username="admin", now=105.0))
        # Flood > max_keys distinct non-banned IPs; active ban MUST remain intact!
        for idx in range(80):
            lim.record_failure(client_ip=f"192.0.2.{idx}", username=f"u{idx}", now=110.0 + idx)
        self.assertTrue(lim.is_limited(client_ip="198.51.100.99", username="admin", now=200.0))
        self.assertFalse(lim.is_limited(client_ip="203.0.113.77", username="admin", now=200.0))
        self.assertLessEqual(len(lim._buckets), 64)
        # record_success clears ONLY ip_user bucket, never ip bucket
        lim2 = _LoginRateLimiter(max_failures=2, window_seconds=300.0)
        lim2.record_failure(client_ip="", username="admin", now=10.0)
        lim2.record_failure(client_ip="", username="admin", now=11.0)
        self.assertTrue(lim2.is_limited(client_ip="", username="admin", now=12.0))
        lim2.record_success(client_ip="", username="admin")
        self.assertFalse(lim2.is_limited(client_ip="", username="admin", now=13.0))

    def test_admin_password_validation_and_value_error_redirect_invalid_not_500(self):
        from unittest import mock

        admin_cookie = self._login("admin", "admin-secret-password")
        self.store.create_dashboard_user(
            username="pw_check_user",
            password="valid-initial-pw",
            display_name="密码校验测试",
            role="librarian",
            permissions=("view_workbench",),
        )

        # Whitespace-only (>=6 chars) and >256-byte passwords redirect to result=invalid on create & reset
        for bad_pw in ("      ", "\t  \n  ", "a" * 300, "中" * 90):
            with self.subTest(bad_pw_len=len(bad_pw)):
                r_create = self.client.request(
                    "POST",
                    "/dashboard/admin/users/create",
                    body=urlencode(
                        {
                            "username": "bad_pw_new_user",
                            "display_name": "测试",
                            "password": bad_pw,
                            "role": "librarian",
                        }
                    ).encode(),
                    headers={**self.same_origin, "cookie": admin_cookie},
                )
                self.assertEqual(r_create.status_code, 303)
                self.assertIn("result=invalid", r_create.headers["location"])
                self.assertIsNone(self.store.get_dashboard_user("bad_pw_new_user"))

                r_reset = self.client.request(
                    "POST",
                    "/dashboard/admin/users/pw_check_user/password",
                    body=urlencode({"new_password": bad_pw}).encode(),
                    headers={**self.same_origin, "cookie": admin_cookie},
                )
                self.assertEqual(r_reset.status_code, 303)
                self.assertIn("result=invalid", r_reset.headers["location"])

        # Even if store.set_dashboard_user_password raises ValueError directly, route redirects invalid (not 500)
        with mock.patch.object(
            self.store, "set_dashboard_user_password", side_effect=ValueError("bad password")
        ):
            r_val_err = self.client.request(
                "POST",
                "/dashboard/admin/users/pw_check_user/password",
                body=urlencode({"new_password": "normal-valid-pass"}).encode(),
                headers={**self.same_origin, "cookie": admin_cookie},
            )
        self.assertEqual(r_val_err.status_code, 303)
        self.assertIn("result=invalid", r_val_err.headers["location"])
        self.assertIsNotNone(self.store.verify_dashboard_user("pw_check_user", "valid-initial-pw"))

if __name__ == "__main__":
    unittest.main()
