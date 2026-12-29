"""End-to-end HTTP route, RBAC, CSRF, CSP, filtering, feed, and purge tests for /dashboard/admin/logs."""

from __future__ import annotations

import base64
import hashlib
import json
import unittest
from urllib.parse import urlencode
from support_backend.dashboard import _THEME_SWITCH_SCRIPT
from support_backend.dashboard_logs import LOGS_SCRIPT
from support_backend.notifications import NOTIFICATION_SCRIPT_SHA256

if __package__:
    from tests._dashboard_logs_routes_fixtures import (
        _DashboardLogsRoutesTestSupport,
    )
else:
    from _dashboard_logs_routes_fixtures import (
        _DashboardLogsRoutesTestSupport,
    )

class DashboardLogsRoutesTest(_DashboardLogsRoutesTestSupport):
    def test_auth_rbac_http_rejection_csp_and_sidebar_visibility(self) -> None:
        # Plain HTTP rejected (404)
        for method, path in (
            ("GET", "/dashboard/admin/logs"),
            ("GET", "/dashboard/admin/logs/feed"),
            ("POST", "/dashboard/admin/logs/purge"),
        ):
            status, _, _ = self.client.https_request(
                method, path, headers=self.admin_headers, scheme="http"
            )
            self.assertEqual(status, 404, f"HTTP should be rejected for {method} {path}")

        # Unauthenticated rejected: 401 for API/non-browser, 303 redirect for HTML browser
        status, _, _ = self.client.https_request("GET", "/dashboard/admin/logs")
        self.assertEqual(status, 401)
        status, headers, _ = self.client.https_request(
            "GET",
            "/dashboard/admin/logs",
            headers={"Accept": "text/html,application/xhtml+xml"},
        )
        self.assertEqual(status, 303)
        self.assertIn("/dashboard/login", headers.get("location", ""))

        status, _, _ = self.client.https_request("GET", "/dashboard/admin/logs/feed")
        self.assertEqual(status, 401)

        # Librarian forbidden (403)
        for method, path in (
            ("GET", "/dashboard/admin/logs"),
            ("GET", "/dashboard/admin/logs/feed"),
            ("POST", "/dashboard/admin/logs/purge"),
        ):
            status, _, _ = self.client.https_request(method, path, headers=self.lib_headers)
            self.assertEqual(status, 403, f"Librarian should get 403 for {method} {path}")

        # Admin gets 200 with exact CSP SHA-256 script hashes & security headers
        status, headers, body = self.client.https_request(
            "GET", "/dashboard/admin/logs", headers=self.admin_headers
        )
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("cache-control"), "no-store")
        self.assertEqual(headers.get("x-frame-options"), "DENY")

        from support_backend.dashboard import _SOFT_NAV_SCRIPT_SHA256
        from support_backend.notifications import NOTICE_TOAST_SCRIPT_SHA256

        theme_sha = base64.b64encode(
            hashlib.sha256(_THEME_SWITCH_SCRIPT.encode("utf-8")).digest()
        ).decode("ascii")
        logs_sha = base64.b64encode(
            hashlib.sha256(LOGS_SCRIPT.encode("utf-8")).digest()
        ).decode("ascii")
        expected_script_src = (
            f"script-src 'sha256-{theme_sha}' 'sha256-{_SOFT_NAV_SCRIPT_SHA256}' "
            f"'sha256-{NOTICE_TOAST_SCRIPT_SHA256}' 'sha256-{NOTIFICATION_SCRIPT_SHA256}' 'sha256-{logs_sha}'"
        )
        csp = headers.get("content-security-policy", "")
        self.assertIn(expected_script_src, csp)

        html_text = body.decode("utf-8")
        self.assertIn("系统运行日志", html_text)
        self.assertIn('href="/dashboard/admin/logs" aria-current="page"', html_text)
        self.assertIn("运行日志", html_text)
        # Sidebar order: logs right after monitor
        mon_pos = html_text.find("/dashboard/admin/monitor")
        logs_pos = html_text.find("/dashboard/admin/logs")
        self.assertGreater(mon_pos, 0)
        self.assertGreater(logs_pos, mon_pos)

        # Librarian workbench should NOT display logs nav link
        status, _, lib_body = self.client.https_request(
            "GET", "/dashboard/librarian", headers=self.lib_headers
        )
        self.assertEqual(status, 200)
        self.assertNotIn("/dashboard/admin/logs", lib_body.decode("utf-8"))

    def test_filtering_by_level_component_q_correlation_and_window(self) -> None:
        self._seed_sample_logs()

        # Level filter: error only
        status, _, body = self.client.https_request(
            "GET", "/dashboard/admin/logs", query="level=error", headers=self.admin_headers
        )
        self.assertEqual(status, 200)
        text = body.decode("utf-8")
        self.assertIn("RAG 合成槽位主备模型全部调用失败", text)
        self.assertNotIn("批次 18 命中开馆时间规则", text)

        # Component filter: outbound
        status, _, body = self.client.https_request(
            "GET", "/dashboard/admin/logs", query="component=outbound", headers=self.admin_headers
        )
        self.assertEqual(status, 200)
        text = body.decode("utf-8")
        self.assertIn("45015", text)
        self.assertNotIn("八天前的入站记录", text)

        # Keyword search `q`
        status, _, body = self.client.https_request(
            "GET",
            "/dashboard/admin/logs",
            query=urlencode({"q": "开馆时间"}),
            headers=self.admin_headers,
        )
        self.assertEqual(status, 200)
        text = body.decode("utf-8")
        self.assertIn("批次 18 命中开馆时间规则", text)
        self.assertNotIn("45015", text)

        # Correlation filter: batch_id=18&order=asc -> shows trace banner & both batch 18 items in asc order
        status, _, body = self.client.https_request(
            "GET",
            "/dashboard/admin/logs",
            query="batch_id=18&order=asc",
            headers=self.admin_headers,
        )
        self.assertEqual(status, 200)
        text = body.decode("utf-8")
        self.assertIn("logs-trace-banner", text)
        self.assertIn("batch #18", text)
        pos_debug = text.find("批次 18 置信度细粒度详情")
        pos_info = text.find("批次 18 命中开馆时间规则")
        self.assertGreater(pos_debug, 0)
        self.assertGreater(pos_info, pos_debug)

        # Correlation filter: seq=502 & case_id=9
        status, _, body = self.client.https_request(
            "GET", "/dashboard/admin/logs", query="seq=502&case_id=9", headers=self.admin_headers
        )
        self.assertEqual(status, 200)
        text = body.decode("utf-8")
        self.assertIn("seq #502", text)
        self.assertIn("case #9", text)
        self.assertIn("45015", text)
        self.assertNotIn("批次 18 命中开馆时间规则", text)

        # Time window filter: 1h includes 30m/10m/2m entries, excludes 2h/4d/8d entries
        status, _, body = self.client.https_request(
            "GET", "/dashboard/admin/logs", query="window=1h", headers=self.admin_headers
        )
        self.assertEqual(status, 200)
        text = body.decode("utf-8")
        self.assertIn("批次 18 命中开馆时间规则", text)
        self.assertIn("45015", text)
        self.assertIn("RAG 合成槽位主备模型全部调用失败", text)
        self.assertNotIn("批次 18 置信度细粒度详情", text)
        self.assertNotIn("八天前的入站记录", text)

    def test_stale_log_page_displays_the_last_matching_page(self) -> None:
        for idx in range(51):
            self.store.record_system_log(
                level="error",
                component="outbound",
                event="outbound.pagination",
                summary=f"分页日志编号 {idx:02d}",
                created_at_epoch=self.now_epoch + idx,
            )
        self.store.record_system_log(
            level="info",
            component="outbound",
            event="outbound.other",
            summary="此条不符合级别筛选",
            created_at_epoch=self.now_epoch + 60,
        )

        status, _, body = self.client.https_request(
            "GET", "/dashboard/admin/logs", query="level=error&page=3", headers=self.admin_headers
        )
        self.assertEqual(status, 200)
        text = body.decode("utf-8")
        self.assertIn("显示第 51–51 条 · 共 51 条 · 第 2 / 2 页", text)
        self.assertIn("分页日志编号 00", text)
        self.assertNotIn("分页日志编号 01", text)
        self.assertNotIn("此条不符合级别筛选", text)

    def test_feed_json_incremental_polling(self) -> None:
        ids = self._seed_sample_logs()

        # Poll after `recent_info` -> should return recent_warn and recent_err in ASC order
        status, headers, raw = self.client.https_request(
            "GET",
            "/dashboard/admin/logs/feed",
            query=f"after_id={ids['recent_info']}",
            headers=self.admin_headers,
        )
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("cache-control"), "no-store")
        payload = json.loads(raw.decode("utf-8"))
        self.assertEqual(payload["latest_log_id"], ids["recent_err"])
        returned_ids = [it["log_id"] for it in payload["items"]]
        self.assertEqual(returned_ids, [ids["recent_warn"], ids["recent_err"]])
        self.assertEqual(payload["counts_by_level"]["all"], 6)
        self.assertEqual(payload["counts_24h"]["all"], 4)
        self.assertEqual(payload["items"][0]["level_badge"], "WARN")
        self.assertEqual(payload["items"][1]["level_badge"], "ERROR")
        self.assertIn("12-01", payload["items"][0]["time_utc8"])

        # Incremental poll filtered by level=error
        status, _, raw = self.client.https_request(
            "GET",
            "/dashboard/admin/logs/feed",
            query=f"after_id={ids['recent_info']}&level=error",
            headers=self.admin_headers,
        )
        self.assertEqual(status, 200)
        payload = json.loads(raw.decode("utf-8"))
        self.assertEqual([it["log_id"] for it in payload["items"]], [ids["recent_err"]])

        # Poll after latest -> empty items
        status, _, raw = self.client.https_request(
            "GET",
            "/dashboard/admin/logs/feed",
            query=f"after_id={ids['recent_err']}",
            headers=self.admin_headers,
        )
        self.assertEqual(status, 200)
        payload = json.loads(raw.decode("utf-8"))
        self.assertEqual(payload["items"], [])

if __name__ == "__main__":
    from test_dashboard_logs_routes_maintenance_and_export import DashboardLogsRoutesTestMaintenanceAndExport as _DashboardLogsRoutesTestMaintenanceAndExport
    unittest.main()
