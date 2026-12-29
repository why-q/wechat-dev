from __future__ import annotations

import unittest
from urllib.parse import urlencode
from fastapi import FastAPI
from support_backend.dashboard import create_dashboard_router

if __package__:
    from tests._dashboard_fixtures import (
        _ASGIClient,
        _DashboardRouteTestsSupport,
    )
else:
    from _dashboard_fixtures import (
        _ASGIClient,
        _DashboardRouteTestsSupport,
    )

class DashboardRouteTestsVisualShell(_DashboardRouteTestsSupport):
    def test_collapsible_sidebar_and_mobile_drawer_markup(self) -> None:
        pages = [
            ("/dashboard/librarian", "馆员工作台", "script-src 'sha256-"),
            ("/dashboard/admin", "服务总览", "script-src 'sha256-"),
            ("/dashboard/presets", "模板与词库", "script-src 'sha256-"),
            ("/dashboard/admin/users", "账号权限", "script-src 'sha256-"),
        ]
        for path, active_label, expected_csp in pages:
            resp = self.client.request(
                "GET",
                path,
                headers=self._request_headers("admin", "admin-test-password"),
            )
            self.assertEqual(resp.status_code, 200, msg=path)
            self.assertIn(
                '<input type="checkbox" id="sidebar-toggle" class="sidebar-toggle-input"',
                resp.text,
            )
            self.assertNotIn('id="sidebar-toggle" class="sidebar-toggle-input" checked', resp.text)
            self.assertIn('<label for="sidebar-toggle" class="sidebar-backdrop"', resp.text)
            self.assertIn('<label for="sidebar-toggle" class="sidebar-collapse-btn"', resp.text)
            self.assertIn('<label for="sidebar-toggle" class="sidebar-open-btn"', resp.text)
            self.assertIn(f'<span class="mobile-page-label">{active_label}</span>', resp.text)
            self.assertIn(".sidebar-toggle-input:checked~.sidebar", resp.text)
            if expected_csp is not None:
                self.assertIn(expected_csp, resp.headers["content-security-policy"])

    def test_stu_logo_assets_and_brand_markup(self) -> None:
        for asset_name in ("stu-logo-color.png", "stu-logo-white.png"):
            res = self.client.request(
                "GET",
                f"/dashboard/static/assets/{asset_name}",
                headers={"host": "dashboard.example"},
            )
            self.assertEqual(res.status_code, 200, msg=asset_name)
            self.assertEqual(res.headers["content-type"], "image/png")
            self.assertIn("immutable", res.headers["cache-control"])
            self.assertTrue(res.content.startswith(b"\x89PNG\r\n\x1a\n"))

        missing = self.client.request(
            "GET",
            "/dashboard/static/assets/unknown.png",
            headers={"host": "dashboard.example"},
        )
        self.assertEqual(missing.status_code, 404)

        for path in ("/dashboard/librarian", "/dashboard/admin", "/dashboard/login"):
            headers = (
                {"host": "dashboard.example"}
                if path == "/dashboard/login"
                else self._request_headers("admin", "admin-test-password")
            )
            page = self.client.request("GET", path, headers=headers)
            self.assertEqual(page.status_code, 200, msg=path)
            self.assertIn("/dashboard/static/assets/stu-logo-color.png", page.text)
            self.assertIn("/dashboard/static/assets/stu-logo-white.png", page.text)
            self.assertNotIn('<span class="brand-mark" aria-hidden="true">馆</span>', page.text)

    def test_theme_switcher_modes_cookie_and_csrf(self) -> None:
        bad_origin = self.client.request(
            "POST",
            "/dashboard/theme",
            body=urlencode({"theme": "dark", "next": "/dashboard/admin"}).encode(),
            headers={
                "host": "dashboard.example",
                "content-type": "application/x-www-form-urlencoded",
                "origin": "https://evil.example",
            },
        )
        self.assertEqual(bad_origin.status_code, 403)

        base_post_headers = {
            "host": "dashboard.example",
            "content-type": "application/x-www-form-urlencoded",
            "origin": "https://dashboard.example",
            "sec-fetch-site": "same-origin",
        }
        for mode, expected_scheme in (("dark", "dark"), ("light", "light"), ("system", "light dark")):
            res = self.client.request(
                "POST",
                "/dashboard/theme",
                body=urlencode({"theme": mode, "next": "/dashboard/admin/users"}).encode(),
                headers=base_post_headers,
            )
            self.assertEqual(res.status_code, 303)
            self.assertEqual(res.headers["location"], "/dashboard/admin/users")
            set_cookie = res.headers.get("set-cookie", "")
            self.assertIn(f"library_dashboard_theme={mode}", set_cookie)

            page = self.client.request(
                "GET",
                "/dashboard/admin/users",
                headers={
                    **self._request_headers("admin", "admin-test-password"),
                    "cookie": f"library_dashboard_theme={mode}",
                },
            )
            self.assertEqual(page.status_code, 200)
            self.assertIn(f'<html lang="zh-CN" data-theme="{mode}">', page.text)
            self.assertIn(f'<meta name="color-scheme" content="{expected_scheme}">', page.text)
            self.assertIn(f'name="theme" value="{mode}" aria-pressed="true"', page.text)
            self.assertIn("script-src 'sha256-", page.headers["content-security-policy"])
            self.assertIn("startViewTransition", page.text)

        # Fetch background persistence returns 204 No Content without page reload
        fetch_res = self.client.request(
            "POST",
            "/dashboard/theme",
            body=urlencode({"theme": "dark", "next": "/dashboard/admin/users"}).encode(),
            headers={**base_post_headers, "x-requested-with": "fetch"},
        )
        self.assertEqual(fetch_res.status_code, 204)
        self.assertIn("library_dashboard_theme=dark", fetch_res.headers.get("set-cookie", ""))

        # Invalid theme & unsafe next redirect clamp cleanly
        sanitized = self.client.request(
            "POST",
            "/dashboard/theme",
            body=urlencode({"theme": "neon", "next": "https://evil.example/pwn"}).encode(),
            headers=base_post_headers,
        )
        self.assertEqual(sanitized.status_code, 303)
        self.assertEqual(sanitized.headers["location"], "/dashboard/librarian")
        self.assertIn("library_dashboard_theme=system", sanitized.headers.get("set-cookie", ""))

    def test_root_and_dashboard_entry_redirect_to_login(self) -> None:
        for method, path in (
            ("GET", "/"),
            ("HEAD", "/"),
            ("GET", "/dashboard"),
            ("GET", "/dashboard/"),
        ):
            res = self.client.request(method, path)
            self.assertEqual(res.status_code, 303, f"{method} {path}")
            self.assertEqual(res.headers["location"], "/dashboard/login")
            self.assertEqual(res.headers["cache-control"], "no-store")

        login = self.client.request("GET", "/dashboard/login")
        self.assertEqual(login.status_code, 200)
        self.assertIn('action="/dashboard/login"', login.text)

        insecure = self.client.request("GET", "/", scheme="http")
        self.assertEqual(insecure.status_code, 404)

        wrong_host = self.client.request("GET", "/", headers={"host": "other.example"})
        self.assertEqual(wrong_host.status_code, 404)

        disabled_app = FastAPI()
        disabled_app.include_router(
            create_dashboard_router(
                admin_password="",
                librarian_password="",
                public_origin="https://dashboard.example",
            )
        )
        disabled_res = _ASGIClient(disabled_app).request("GET", "/")
        self.assertEqual(disabled_res.status_code, 404)

if __name__ == "__main__":
    unittest.main()
