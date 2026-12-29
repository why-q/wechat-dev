from __future__ import annotations

import unittest
from pathlib import Path
from support_backend import dashboard as dashboard_module

if __package__:
    from tests._dashboard_fixtures import (
        _DashboardRouteTestsSupport,
    )
else:
    from _dashboard_fixtures import (
        _DashboardRouteTestsSupport,
    )

class DashboardRouteTestsRoutingAndLimits(_DashboardRouteTestsSupport):
    def test_explicit_page_size_clears_legacy_dashboard_cookie_path_in_both_routes(self) -> None:
        for path in (
            "/dashboard/librarian?page_size=20",
            "/dashboard/librarian/lists-fragment?page_size=20",
        ):
            with self.subTest(path=path):
                res = self.client.request(
                    "GET",
                    path,
                    headers=self._request_headers("admin", "admin-test-password"),
                )
                self.assertEqual(res.status_code, 200)
                cookies = res.set_cookies
                self.assertTrue(
                    any(
                        c.startswith("library_dashboard_page_size=")
                        and "Path=/dashboard;" in c
                        and ("Max-Age=0" in c or "max-age=0" in c.lower())
                        for c in cookies
                    ),
                    msg=f"expected legacy Path=/dashboard deletion cookie, got {cookies}",
                )
                self.assertTrue(
                    any(
                        c.startswith("library_dashboard_page_size=20;")
                        and "Path=/dashboard/;" in c
                        for c in cookies
                    ),
                    msg=f"expected scoped Path=/dashboard/ cookie, got {cookies}",
                )

    def test_rag_notice_from_params_handles_unicode_digits_and_oversized_ints(self):
        # Superscript "²" has str.isdigit() == True but int("²") raises ValueError;
        # 5000 ASCII digits exceed Python's 4300-digit int conversion limit.
        huge = "9" * 5000
        text_u, kind_u = dashboard_module._rag_notice_from_params(
            {"result": "uploaded", "saved": "²", "skipped": "²"}
        )
        self.assertEqual(kind_u, "success")
        self.assertIn("0 篇", text_u)
        self.assertNotIn("²", text_u)

        text_big, kind_big = dashboard_module._rag_notice_from_params(
            {"result": "uploaded", "saved": huge, "skipped": huge}
        )
        self.assertEqual(kind_big, "success")
        self.assertIn("0 篇", text_big)
        self.assertNotIn("999999", text_big)

        text_warn, kind_warn = dashboard_module._rag_notice_from_params(
            {"result": "uploaded", "saved": "3", "skipped": "2"}
        )
        self.assertEqual(kind_warn, "warn")
        self.assertIn("3 篇", text_warn)
        self.assertIn("跳过 2 个", text_warn)

        for bad in ("²", huge, "1234567890123", "-5", "abc"):
            del_txt, del_kind = dashboard_module._rag_notice_from_params(
                {"result": "batch-deleted", "deleted": bad}
            )
            self.assertEqual(del_kind, "success")
            self.assertIn("0 篇", del_txt)

            for res_key in ("promoted-tier2", "promoted-preset", "promoted-background"):
                p_txt, p_kind = dashboard_module._rag_notice_from_params(
                    {"result": res_key, "promoted": bad}
                )
                self.assertEqual(p_kind, "success")
                self.assertIn("1 篇", p_txt)

        # End-to-end route check: /dashboard/admin/rag does not 500 on superscript or oversized query ints
        resp_unicode = self.client.request(
            "GET",
            "/dashboard/admin/rag?result=uploaded&saved=%C2%B2&skipped=%C2%B2",
            headers=self._request_headers("admin", "admin-test-password"),
        )
        self.assertEqual(resp_unicode.status_code, 200)
        resp_huge = self.client.request(
            "GET",
            f"/dashboard/admin/rag?result=uploaded&saved={huge}&skipped={huge}",
            headers=self._request_headers("admin", "admin-test-password"),
        )
        self.assertEqual(resp_huge.status_code, 200)

    def test_nginx_config_pins_redirect_host_and_rejects_unknown_hosts(self):
        conf_path = Path(__file__).resolve().parents[1] / "deploy" / "nginx-wechat-dev-test.conf"
        text = conf_path.read_text(encoding="utf-8")
        self.assertNotIn("https://$host", text)
        self.assertIn("return 308 https://wechat-dev.997881.xyz$request_uri;", text)
        self.assertIn("return 302 https://wechat-dev.997881.xyz:8443/;", text)
        self.assertIn("listen 80 default_server;", text)
        self.assertIn("listen 443 ssl default_server;", text)
        self.assertIn("server_name _;", text)
        self.assertIn("ssl_reject_handshake on;", text)
        self.assertIn("return 444;", text)

if __name__ == "__main__":
    unittest.main()
