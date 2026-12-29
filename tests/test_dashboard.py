"""Isolated route tests for the role-protected live dashboard."""

from __future__ import annotations

import asyncio
import hashlib
import os
import threading
import unittest
from unittest import mock
from pathlib import Path
from urllib.parse import urlencode
from fastapi import FastAPI
from support_backend import dashboard as dashboard_module
from support_backend.dashboard import create_dashboard_router

if __package__:
    from tests._dashboard_fixtures import (
        _ASGIClient,
        _DashboardRouteTestsSupport,
        _basic_auth,
    )
else:
    from _dashboard_fixtures import (
        _ASGIClient,
        _DashboardRouteTestsSupport,
        _basic_auth,
    )

class DashboardRouteTests(_DashboardRouteTestsSupport):
    def test_other_requests_can_progress_during_dashboard_analytics(self):
        for role in ("admin", "librarian"):
            method = f"dashboard_{role}_analytics"
            analytics = getattr(self.store, method)
            progressed = threading.Event()

            async def serve(scope, receive, send):
                loop = asyncio.get_running_loop()

                def slow_analytics(*args, **kwargs):
                    loop.call_soon_threadsafe(progressed.set)
                    self.assertTrue(progressed.wait(2), "analytics blocked the request loop")
                    return analytics(*args, **kwargs)

                with mock.patch.object(self.store, method, slow_analytics):
                    await self.app(scope, receive, send)

            with self.subTest(role=role):
                response = _ASGIClient(serve).request(
                    "GET", f"/dashboard/{role}", headers=self._request_headers(role, f"{role}-test-password"),
                )
                self.assertEqual(response.status_code, 200)
                self.assertTrue(progressed.is_set())

    def test_account_management_audits_successful_mutations(self):
        operator = "audit_admin"
        username = "audit_staff"
        operator_password = "audit-admin-password"
        initial_password = "initial-staff-password"
        new_password = "replacement-staff-password"
        self.store.create_dashboard_user(username=operator, password=operator_password, role="admin")
        headers = {
            **self._request_headers(operator, operator_password),
            "content-type": "application/x-www-form-urlencoded",
            "origin": "https://dashboard.example",
        }
        mutations = (
            ("create", {
                "username": username, "password": initial_password, "department": "circulation",
                "perm": "view_workbench",
            }, "created"),
            (f"{username}/update", {"department": "subject", "perm": "reply_reader"}, "updated"),
            (f"{username}/password", {"new_password": new_password}, "pw-updated"),
        )
        for path, form, result in mutations:
            with self.subTest(path=path):
                response = self.client.request(
                    "POST", f"/dashboard/admin/users/{path}", body=urlencode(form).encode(), headers=headers,
                )
                self.assertEqual(response.status_code, 303)
                self.assertEqual(response.headers["location"], f"/dashboard/admin/users?result={result}")

        logs = self.store.query_system_logs(component="dashboard", q="user.", order="asc")["items"]
        identity = {"operator": operator, "username": username}
        self.assertEqual([(log.event, log.detail) for log in logs], [
            ("user.created", {
                **identity, "role": "librarian", "permissions": ["view_workbench"], "department": "circulation",
            }),
            ("user.updated", {
                **identity, "role": "librarian", "permissions": ["reply_reader"], "department": "subject",
                "is_active": True,
            }),
            ("user.password_reset", identity),
        ])
        for password in (operator_password, initial_password, new_password):
            self.assertNotIn(password, repr(logs))

    def test_account_management_does_not_audit_failed_mutations(self):
        headers = {
            **self._request_headers("admin", "admin-test-password"),
            "content-type": "application/x-www-form-urlencoded",
            "origin": "https://dashboard.example",
        }
        self.store.create_dashboard_user(username="existing_staff", password="staff-password")
        self.store.create_dashboard_user(username="deleted_staff", password="staff-password")
        self.store.delete_dashboard_user("deleted_staff", operator="admin", has_bootstrap_admin=True)
        baseline = self.store.query_system_logs(component="dashboard", q="user.")["total"]
        mutations = (
            ("create", {"username": "existing_staff", "password": "staff-password"}, "duplicate"),
            ("create", {"username": "deleted_staff", "password": "staff-password"}, "duplicate"),
            ("missing_staff/update", {"department": "subject"}, "not-found"),
            ("existing_staff/update", {"department": "invalid"}, "invalid"),
            ("missing_staff/password", {"new_password": "replacement-staff-password"}, "not-found"),
            ("existing_staff/password", {"new_password": "x"}, "invalid"),
        )
        for path, form, result in mutations:
            with self.subTest(path=path):
                response = self.client.request(
                    "POST", f"/dashboard/admin/users/{path}", body=urlencode(form).encode(), headers=headers,
                )
                self.assertEqual(response.status_code, 303)
                self.assertEqual(response.headers["location"], f"/dashboard/admin/users?result={result}")
                self.assertEqual(self.store.query_system_logs(component="dashboard", q="user.")["total"], baseline)

    def test_role_permissions_real_summary_and_cache_headers(self):
        librarian = self.client.request(
            "GET",
            "/dashboard/librarian",
            headers=self._request_headers("librarian", "librarian-test-password"),
        )
        self.assertEqual(librarian.status_code, 200)
        self.assertIn("Reader 50 &lt;script&gt;alert(1)&lt;/script&gt;", librarian.text)
        self.assertNotIn("<script>alert(1)</script>", librarian.text)
        self.assertEqual(librarian.text.count('class="badge teal case-state">未回复'), 50)
        self.assertNotIn('href="/dashboard/admin"', librarian.text)
        self.assertEqual(librarian.headers["cache-control"], "no-store")
        self.assertEqual(librarian.headers["referrer-policy"], "strict-origin")
        self.assertEqual(len(self.store.list_librarian_inbox(limit=200)), 51)

        denied = self.client.request(
            "GET",
            "/dashboard/admin",
            headers=self._request_headers("librarian", "librarian-test-password"),
        )
        self.assertEqual(denied.status_code, 403)

        self.store.enroll_allowlist(
            account_id="official-account",
            reader_id="openid-demo-1",
            source="admin",
        )
        admin = self.client.request(
            "GET",
            "/dashboard/admin",
            headers=self._request_headers("admin", "admin-test-password"),
        )
        self.assertEqual(admin.status_code, 200)
        self.assertIn("51", admin.text)
        self.assertIn("影子模式", admin.text)
        self.assertIn("自动回复已关闭", admin.text)
        self.assertIn('href="/dashboard/librarian"', admin.text)
        self.assertIn("实际发送", admin.text)

        insecure = self.client.request(
            "GET",
            "/dashboard/admin",
            headers=self._request_headers("admin", "admin-test-password"),
            scheme="http",
        )
        self.assertEqual(insecure.status_code, 404)

    def test_pagination_and_admin_allowlist_mutations_are_scoped_and_csrf_checked(self):
        older = self.client.request(
            "GET",
            "/dashboard/librarian?before=2",
            headers=self._request_headers("admin", "admin-test-password"),
        )
        self.assertEqual(older.status_code, 200)
        self.assertIn("Reader 0 question", older.text)
        self.assertNotIn("Reader 50", older.text)
        self.assertEqual(older.text.count('class="badge teal case-state">未回复'), 1)

        body = urlencode({"account_id": "account-a", "reader_id": "openid-a"}).encode()
        base_headers = {
            "content-type": "application/x-www-form-urlencoded",
            "origin": "https://dashboard.example",
            "sec-fetch-site": "same-origin",
        }
        librarian_add = self.client.request(
            "POST",
            "/dashboard/admin/allowlist/add",
            body=body,
            headers={**base_headers, **self._request_headers("librarian", "librarian-test-password")},
        )
        self.assertEqual(librarian_add.status_code, 403)
        self.assertFalse(self.store.is_allowlisted("account-a", "openid-a"))

        cross_origin = self.client.request(
            "POST",
            "/dashboard/admin/allowlist/add",
            body=body,
            headers={**base_headers, "origin": "https://attacker.example", **self._request_headers("admin", "admin-test-password")},
        )
        self.assertEqual(cross_origin.status_code, 403)
        self.assertFalse(self.store.is_allowlisted("account-a", "openid-a"))

        added = self.client.request(
            "POST",
            "/dashboard/admin/allowlist/add",
            body=body,
            headers={**base_headers, **self._request_headers("admin", "admin-test-password")},
        )
        self.assertEqual(added.status_code, 303)
        self.assertTrue(self.store.is_allowlisted("account-a", "openid-a"))
        entries = self.store.list_allowlist(limit=200)
        self.assertEqual(entries[0]["source"], "admin")

        self.store.enroll_allowlist(account_id="account-b", reader_id="openid-a", source="keyword")
        remove = self.client.request(
            "POST",
            "/dashboard/admin/allowlist/remove",
            body=urlencode({"account_id": "account-a", "reader_id": "openid-a", "confirm": "yes"}).encode(),
            headers={**base_headers, **self._request_headers("admin", "admin-test-password")},
        )
        self.assertEqual(remove.status_code, 303)
        self.assertFalse(self.store.is_allowlisted("account-a", "openid-a"))
        self.assertTrue(self.store.is_allowlisted("account-b", "openid-a"))

        self.store.enroll_allowlist(account_id="account-b", reader_id="openid-b", source="admin")
        self.store.enroll_allowlist(account_id="account-c", reader_id="openid-c", source="admin")
        batch_body = urlencode(
            [
                ("confirm", "yes"),
                ("item", "account-b\topenid-a"),
                ("item", "account-b\topenid-b"),
            ]
        ).encode()
        batch_denied = self.client.request(
            "POST",
            "/dashboard/admin/allowlist/remove-batch",
            body=batch_body,
            headers={**base_headers, **self._request_headers("librarian", "librarian-test-password")},
        )
        self.assertEqual(batch_denied.status_code, 403)
        batch_ok = self.client.request(
            "POST",
            "/dashboard/admin/allowlist/remove-batch",
            body=batch_body,
            headers={**base_headers, **self._request_headers("admin", "admin-test-password")},
        )
        self.assertEqual(batch_ok.status_code, 303)
        self.assertEqual(batch_ok.headers["location"], "/dashboard/admin?result=batch-removed")
        self.assertFalse(self.store.is_allowlisted("account-b", "openid-a"))
        self.assertFalse(self.store.is_allowlisted("account-b", "openid-b"))
        self.assertTrue(self.store.is_allowlisted("account-c", "openid-c"))

    def test_fixed_font_url_revalidates_after_rebuild(self):
        font_name = "noto-serif-sc-600-subset.woff2"
        first_bytes = b"wOF2-v1"
        rebuilt_bytes = b"wOF2-v2"
        font_path = Path(self.tempdir.name) / font_name
        font_path.write_bytes(first_bytes)

        with mock.patch.object(
            dashboard_module, "_font_candidates", lambda name: (font_path,)
        ):
            first = self.client.request("GET", f"/dashboard/static/fonts/{font_name}")
            self.assertEqual(first.status_code, 200)
            self.assertEqual(first.headers["cache-control"], "public, no-cache")

            first_stat = font_path.stat()
            font_path.write_bytes(rebuilt_bytes)
            os.utime(
                font_path,
                ns=(first_stat.st_atime_ns, first_stat.st_mtime_ns + 1_000_000_000),
            )
            rebuilt = self.client.request("GET", f"/dashboard/static/fonts/{font_name}")
            self.assertEqual(rebuilt.content, rebuilt_bytes)

    def test_self_hosted_font_route_and_preload(self):
        font_name = "noto-serif-sc-600-subset.woff2"
        font_bytes = b"wOF2\x00\x01\x00\x00fake-font-bytes"
        versioned_name = (
            f"noto-serif-sc-600-subset-{hashlib.sha256(font_bytes).hexdigest()}.woff2"
        )
        font_dir = Path(self.tempdir.name) / "fonts"
        font_dir.mkdir()
        (font_dir / font_name).write_bytes(font_bytes)
        (font_dir / versioned_name).write_bytes(font_bytes)
        stylesheet = Path(self.tempdir.name) / "dashboard.css"
        stylesheet.write_text(
            f'@font-face{{src:url("/dashboard/static/fonts/{versioned_name}")}}',
            encoding="utf-8",
        )

        def fake_candidates(name: str) -> tuple[Path, ...]:
            return (font_dir / name,)

        with (
            mock.patch.object(dashboard_module, "_font_candidates", fake_candidates),
            mock.patch.object(dashboard_module, "_find_stylesheet_path", return_value=stylesheet),
        ):
            font = self.client.request("GET", f"/dashboard/static/fonts/{versioned_name}")
            self.assertEqual(font.status_code, 200)
            self.assertEqual(font.content, font_bytes)
            self.assertEqual(font.headers["content-type"], "font/woff2")
            self.assertEqual(font.headers["cache-control"], "public, max-age=2592000, immutable")
            self.assertEqual(font.headers["x-content-type-options"], "nosniff")
            legacy = self.client.request("GET", f"/dashboard/static/fonts/{font_name}")
            self.assertEqual(legacy.headers["cache-control"], "public, no-cache")

            # Plain HTTP / wrong origin stays gated like the stylesheet route.
            insecure = self.client.request(
                "GET", f"/dashboard/static/fonts/{versioned_name}", scheme="http"
            )
            self.assertEqual(insecure.status_code, 404)

            for bad in (
                "/dashboard/static/fonts/other.woff2",
                "/dashboard/static/fonts/..%2Fdashboard.css",
                "/dashboard/static/fonts/..%2F..%2Fsupport_backend%2Fdashboard.py",
                f"/dashboard/static/fonts/{versioned_name}.bak",
                "/dashboard/static/fonts/../dashboard.css",
            ):
                response = self.client.request("GET", bad)
                self.assertEqual(response.status_code, 404, bad)
                self.assertNotIn("immutable", response.headers.get("cache-control", ""), bad)

            preload = (
                f'<link rel="preload" href="/dashboard/static/fonts/{versioned_name}" '
                'as="font" type="font/woff2" crossorigin>'
            )
            login = self.client.request("GET", "/dashboard/login")
            self.assertEqual(login.status_code, 200)
            self.assertIn(preload, login.text)
            self.assertIn("default-src 'self'", login.headers["content-security-policy"])
            librarian = self.client.request(
                "GET",
                "/dashboard/librarian",
                headers=self._request_headers("librarian", "librarian-test-password"),
            )
            self.assertEqual(librarian.status_code, 200)
            self.assertIn(preload, librarian.text)
            head = librarian.text.split("</head>", 1)[0]
            self.assertIn(preload, head)

        missing_dir = Path(self.tempdir.name) / "no-fonts"
        with (
            mock.patch.object(
                dashboard_module, "_font_candidates", lambda name: (missing_dir / name,)
            ),
            mock.patch.object(
                dashboard_module, "_find_stylesheet_path", return_value=stylesheet
            ),
        ):
            missing = self.client.request("GET", f"/dashboard/static/fonts/{versioned_name}")
            self.assertEqual(missing.status_code, 404)
            login = self.client.request("GET", "/dashboard/login")
            self.assertNotIn('rel="preload"', login.text)
            librarian = self.client.request(
                "GET",
                "/dashboard/librarian",
                headers=self._request_headers("librarian", "librarian-test-password"),
            )
            self.assertNotIn('rel="preload"', librarian.text)

    def test_missing_credentials_fail_closed(self):
        app = FastAPI()
        app.include_router(create_dashboard_router(public_origin="https://dashboard.example"))
        client = _ASGIClient(app)
        response = client.request("GET", "/dashboard/admin")
        self.assertEqual(response.status_code, 404)

if __name__ == "__main__":
    from test_dashboard_analytics_and_case_actions import DashboardRouteTestsAnalyticsAndCaseActions as _DashboardRouteTestsAnalyticsAndCaseActions
    from test_dashboard_visual_shell import DashboardRouteTestsVisualShell as _DashboardRouteTestsVisualShell
    from test_dashboard_inbox_routes import DashboardRouteTestsInboxRoutes as _DashboardRouteTestsInboxRoutes
    from test_dashboard_focus_inbox_script import DashboardRouteTestsFocusInboxScript as _DashboardRouteTestsFocusInboxScript
    from test_dashboard_routing_and_limits import DashboardRouteTestsRoutingAndLimits as _DashboardRouteTestsRoutingAndLimits
    from test_dashboard_auto_refresh import DashboardRouteTestsAutoRefresh as _DashboardRouteTestsAutoRefresh
    from test_dashboard_soft_navigation import DashboardRouteTestsSoftNavigation as _DashboardRouteTestsSoftNavigation
    from test_dashboard_soft_navigation_rebind import DashboardRouteTestsSoftNavigationRebind as _DashboardRouteTestsSoftNavigationRebind
    unittest.main()
