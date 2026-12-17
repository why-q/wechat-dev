"""End-to-end HTTP route, RBAC, CSRF, CSP, filtering, feed, and purge tests for /dashboard/admin/logs."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from urllib.parse import urlencode

from fastapi import FastAPI

from support_backend.dashboard import _THEME_SWITCH_SCRIPT, create_dashboard_router
from support_backend.dashboard_logs import LOGS_SCRIPT
from support_backend.db import SupportStore
from support_backend.filters import FilterDecision
from support_backend.notifications import NOTIFICATION_SCRIPT_SHA256
from support_backend.pipeline import SupportPipeline
try:
    from tests.test_app import _ASGIClient
except ImportError:
    from test_app import _ASGIClient


_PUBLIC_ORIGIN = "https://dashboard.example.test"


def _basic_header(username: str, password: str) -> str:
    encoded = base64.b64encode(f"{username}:{password}".encode("utf-8")).decode("ascii")
    return f"Basic {encoded}"


class _HttpsASGIClient(_ASGIClient):
    def https_request(
        self,
        method: str,
        path: str,
        *,
        query: str = "",
        body: bytes = b"",
        headers: dict[str, str] | None = None,
        scheme: str = "https",
    ):
        response_start: dict = {}
        response_body = bytearray()
        sent = False
        req_headers = [
            (b"host", b"dashboard.example.test"),
            *[(k.lower().encode("ascii"), v.encode("utf-8")) for k, v in (headers or {}).items()],
        ]
        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "method": method,
            "scheme": scheme,
            "path": path,
            "raw_path": path.encode("ascii"),
            "query_string": query.encode("ascii"),
            "root_path": "",
            "headers": req_headers,
            "client": ("127.0.0.1", 12345),
            "server": ("dashboard.example.test", 443 if scheme == "https" else 80),
            "state": {},
        }

        async def receive():
            nonlocal sent
            if sent:
                return {"type": "http.disconnect"}
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}

        async def send(message):
            if message["type"] == "http.response.start":
                response_start["status"] = message["status"]
                response_start["headers"] = {
                    k.decode("latin1").lower(): v.decode("latin1")
                    for k, v in message["headers"]
                }
            elif message["type"] == "http.response.body":
                response_body.extend(message.get("body", b""))

        asyncio.run(self.application(scope, receive, send))
        return response_start["status"], response_start["headers"], bytes(response_body)


class DashboardLogsRoutesTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmpdir.name)
        self.now_epoch = 1_796_100_000.0
        self.store = SupportStore(self.tmp / "support.db", clock=lambda: self.now_epoch)
        self.pipeline = SupportPipeline(self.store, auto_reply_enabled=False)

        self.app = FastAPI()
        self.app.state.support_pipeline = self.pipeline
        self.app.include_router(
            create_dashboard_router(
                public_origin=_PUBLIC_ORIGIN,
                admin_password="admin-pass-strong-123",
                librarian_password="lib-pass-strong-456",
            )
        )
        self.client = _HttpsASGIClient(self.app)
        self.admin_headers = {"Authorization": _basic_header("admin", "admin-pass-strong-123")}
        self.lib_headers = {"Authorization": _basic_header("librarian", "lib-pass-strong-456")}
        self.admin_post_headers = {
            **self.admin_headers,
            "Origin": _PUBLIC_ORIGIN,
            "Sec-Fetch-Site": "same-origin",
            "Content-Type": "application/x-www-form-urlencoded",
        }

    def tearDown(self) -> None:
        self.store.close()
        self._tmpdir.cleanup()

    def _seed_sample_logs(self) -> dict[str, int]:
        # 1. Old (> 8 days) info log
        old_info = self.store.record_system_log(
            level="info",
            component="relay",
            event="relay.old_msg",
            flow_stage="微信入站 → 历史留存",
            summary="八天前的入站记录",
            created_at_epoch=self.now_epoch - 8 * 24 * 3600.0,
        )
        # 2. Old (> 4 days) debug log (expired under 3d debug retention)
        old_debug = self.store.record_system_log(
            level="debug",
            component="tier2",
            event="tier2.old_chunks",
            flow_stage="Tier 2 检索 → 召回详情",
            summary="四天前的调试详情",
            detail={"chunks": 5},
            created_at_epoch=self.now_epoch - 4 * 24 * 3600.0,
        )
        # 3. Recent (2h ago) debug log for batch 18
        recent_debug = self.store.record_system_log(
            level="debug",
            component="tier1",
            event="tier1.scores",
            flow_stage="Tier 1b 决策 → 置信度细节",
            summary="批次 18 置信度细粒度详情",
            detail={"confidence": 0.41},
            seq=501,
            batch_id=18,
            trace_id="batch:18",
            duration_ms=22,
            created_at_epoch=self.now_epoch - 2 * 3600.0,
        )
        # 4. Recent (30m ago) info log for batch 18
        recent_info = self.store.record_system_log(
            level="info",
            component="tier2",
            event="tier2.rag_ok",
            flow_stage="Tier 1b 决策 → Tier 2 RAG",
            summary="批次 18 命中开馆时间规则",
            detail={"doc": "0.开馆时间.md", "hits": 2},
            seq=501,
            batch_id=18,
            trace_id="batch:18",
            duration_ms=145,
            created_at_epoch=self.now_epoch - 1800.0,
        )
        # 5. Recent (10m ago) warning log
        recent_warn = self.store.record_system_log(
            level="warning",
            component="outbound",
            event="outbound.rejected",
            flow_stage="自动回复 → 微信拒收",
            summary="微信客服接口返回 45015 超出 48h 交互窗口",
            detail={"errcode": 45015},
            seq=502,
            case_id=9,
            reply_id=77,
            trace_id="case:9",
            duration_ms=98,
            created_at_epoch=self.now_epoch - 600.0,
        )
        # 6. Recent (2m ago) error log
        recent_err = self.store.record_system_log(
            level="error",
            component="llm",
            event="llm.all_failed",
            flow_stage="模型路由 → 候选耗尽",
            summary="RAG 合成槽位主备模型全部调用失败",
            detail={"slot": "rag_llm", "attempts": 3},
            seq=503,
            batch_id=19,
            case_id=10,
            trace_id="batch:19",
            duration_ms=4200,
            created_at_epoch=self.now_epoch - 120.0,
        )
        return {
            "old_info": old_info.log_id,
            "old_debug": old_debug.log_id,
            "recent_debug": recent_debug.log_id,
            "recent_info": recent_info.log_id,
            "recent_warn": recent_warn.log_id,
            "recent_err": recent_err.log_id,
        }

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

    def test_purge_csrf_expired_and_debug(self) -> None:
        self._seed_sample_logs()

        # Missing Origin -> CSRF 403
        status, _, _ = self.client.https_request(
            "POST",
            "/dashboard/admin/logs/purge",
            body=b"action=expired",
            headers={**self.admin_headers, "Content-Type": "application/x-www-form-urlencoded"},
        )
        self.assertEqual(status, 403)

        # Invalid action -> 303 invalid-action
        status, headers, _ = self.client.https_request(
            "POST",
            "/dashboard/admin/logs/purge",
            body=b"action=drop_all",
            headers=self.admin_post_headers,
        )
        self.assertEqual(status, 303)
        self.assertIn("result=invalid-action", headers.get("location", ""))

        # Purge expired -> removes old_info (>7d) and old_debug (>3d) = 2 rows, logs audit entry
        status, headers, _ = self.client.https_request(
            "POST",
            "/dashboard/admin/logs/purge",
            body=b"action=expired",
            headers=self.admin_post_headers,
        )
        self.assertEqual(status, 303)
        loc = headers.get("location", "")
        self.assertIn("result=purged-expired", loc)
        self.assertIn("deleted=2", loc)

        after_expired = self.store.query_system_logs(limit=50)
        events = [item.event for item in after_expired["items"]]
        self.assertNotIn("relay.old_msg", events)
        self.assertNotIn("tier2.old_chunks", events)
        self.assertIn("tier1.scores", events)
        self.assertIn("logs.purged", events)

        # Render redirected notice
        status, _, body = self.client.https_request(
            "GET",
            "/dashboard/admin/logs",
            query="result=purged-expired&deleted=2",
            headers=self.admin_headers,
        )
        self.assertEqual(status, 200)
        self.assertIn("已按留存策略清理 2 条过期或超限运行日志", body.decode("utf-8"))

        # Purge debug -> removes remaining debug row(s), preserves info/warning/error
        status, headers, _ = self.client.https_request(
            "POST",
            "/dashboard/admin/logs/purge",
            body=b"action=debug",
            headers=self.admin_post_headers,
        )
        self.assertEqual(status, 303)
        loc = headers.get("location", "")
        self.assertIn("result=purged-debug", loc)
        self.assertIn("deleted=1", loc)

        after_debug = self.store.query_system_logs(limit=50)
        self.assertEqual(after_debug["counts_by_level"]["debug"], 0)
        self.assertGreater(after_debug["counts_by_level"]["info"], 0)
        self.assertEqual(after_debug["counts_by_level"]["warning"], 1)
        self.assertEqual(after_debug["counts_by_level"]["error"], 1)

    def test_dashboard_actions_emit_structured_logs_with_redaction(self) -> None:
        # 1. Login failure + login success
        post_no_auth = {
            "Origin": _PUBLIC_ORIGIN,
            "Sec-Fetch-Site": "same-origin",
            "Content-Type": "application/x-www-form-urlencoded",
        }
        status, _, _ = self.client.https_request(
            "POST",
            "/dashboard/login",
            body=b"username=admin&password=wrong-password",
            headers=post_no_auth,
        )
        self.assertEqual(status, 401)

        status, _, _ = self.client.https_request(
            "POST",
            "/dashboard/login",
            body=b"username=admin&password=admin-pass-strong-123",
            headers=post_no_auth,
        )
        self.assertEqual(status, 303)

        # 2. Allowlist add/remove must log masked reader_id (never plaintext OpenID)
        secret_openid = "oRawSecretOpenID_987654321"
        status, _, _ = self.client.https_request(
            "POST",
            "/dashboard/admin/allowlist/add",
            body=urlencode({"account_id": "gh_lib", "reader_id": secret_openid}).encode("utf-8"),
            headers=self.admin_post_headers,
        )
        self.assertEqual(status, 303)

        # 3. Manual case close emits case.manual_closed
        ing = self.store.ingest_event(
            {
                "transport": "relay",
                "to_user": "gh_lib",
                "from_user": secret_openid,
                "msg_type": "text",
                "msg_id": "m-case-1",
                "content": "紧急求助：门禁故障",
            },
            FilterDecision(category="emergency", reason="keyword", normalized_text="紧急求助：门禁故障"),
        )
        assert ing.staff_case_id is not None
        status, _, _ = self.client.https_request(
            "POST",
            f"/dashboard/librarian/cases/{ing.staff_case_id}/close",
            body=b"confirm=yes&resolution_note=done",
            headers=self.admin_post_headers,
        )
        self.assertEqual(status, 303)

        # Inspect persisted structured logs
        res = self.store.query_system_logs(limit=50)
        by_event = {item.event: item for item in res["items"]}
        self.assertIn("auth.login_failed", by_event)
        self.assertEqual(by_event["auth.login_failed"].level, "warning")
        self.assertEqual(by_event["auth.login_failed"].flow_stage, "后台鉴权 → 登录失败")

        self.assertIn("auth.login_ok", by_event)
        self.assertEqual(by_event["auth.login_ok"].level, "info")
        self.assertEqual(by_event["auth.login_ok"].flow_stage, "后台鉴权 → 登录成功")

        self.assertIn("allowlist.updated", by_event)
        self.assertEqual(by_event["allowlist.updated"].flow_stage, "灰度名单 → 管理员更新")
        # Plaintext OpenID must NEVER appear in summary or detail
        self.assertNotIn(secret_openid, by_event["allowlist.updated"].summary)
        self.assertNotIn(secret_openid, json.dumps(by_event["allowlist.updated"].detail))
        self.assertTrue(str(by_event["allowlist.updated"].detail.get("reader_id", "")).startswith("r#"))

        self.assertIn("case.manual_closed", by_event)
        self.assertEqual(by_event["case.manual_closed"].case_id, ing.staff_case_id)
        self.assertEqual(by_event["case.manual_closed"].flow_stage, "馆员面板 → 手动结案")

    def test_export_route_rbac_formats_filters_truncation_and_audit(self) -> None:
        import csv
        import io

        self._seed_sample_logs()

        # 1. RBAC & cross-site protection
        status, _, _ = self.client.https_request("GET", "/dashboard/admin/logs/export")
        self.assertEqual(status, 401)
        status, _, _ = self.client.https_request(
            "GET", "/dashboard/admin/logs/export", headers=self.lib_headers
        )
        self.assertEqual(status, 403)
        status, _, _ = self.client.https_request(
            "GET",
            "/dashboard/admin/logs/export",
            headers={**self.admin_headers, "Sec-Fetch-Site": "cross-site"},
        )
        self.assertEqual(status, 403)

        # 2. Invalid format -> 400
        status, _, _ = self.client.https_request(
            "GET",
            "/dashboard/admin/logs/export",
            query="format=xml",
            headers=self.admin_headers,
        )
        self.assertEqual(status, 400)

        # 3. JSONL export with trace filter & asc order (ignores page/page_size)
        status, headers, body = self.client.https_request(
            "GET",
            "/dashboard/admin/logs/export",
            query="format=jsonl&batch_id=18&order=asc&page=2&page_size=1",
            headers=self.admin_headers,
        )
        self.assertEqual(status, 200)
        self.assertIn("application/x-ndjson", headers["content-type"])
        self.assertEqual(headers["cache-control"], "no-store")
        self.assertEqual(headers["x-content-type-options"], "nosniff")
        self.assertIn('attachment; filename="system-logs-', headers["content-disposition"])
        self.assertIn("batch18.jsonl\"", headers["content-disposition"])
        self.assertEqual(headers["x-export-truncated"], "false")
        exported_jsonl = [json.loads(line) for line in body.decode("utf-8").splitlines()]
        self.assertEqual(int(headers["x-export-count"]), len(exported_jsonl))
        self.assertGreaterEqual(len(exported_jsonl), 2)
        self.assertTrue(all(item["batch_id"] == 18 for item in exported_jsonl))
        # Audit log `logs.exported` MUST NOT appear inside the export that triggered it
        self.assertTrue(all(item["event"] != "logs.exported" for item in exported_jsonl))
        # Ascending order preserved
        self.assertEqual(
            [item["log_id"] for item in exported_jsonl],
            sorted(item["log_id"] for item in exported_jsonl),
        )

        # Audit entry WAS written to DB after export
        audit_res = self.store.query_system_logs(q="logs.exported", limit=10)
        self.assertGreaterEqual(audit_res["total"], 1)
        self.assertEqual(audit_res["items"][0].event, "logs.exported")
        self.assertEqual(audit_res["items"][0].detail["format"], "jsonl")

        # 4. CSV export with level filter + limit truncation
        status, headers, body = self.client.https_request(
            "GET",
            "/dashboard/admin/logs/export",
            query="format=csv&limit=2",
            headers=self.admin_headers,
        )
        self.assertEqual(status, 200)
        self.assertIn("text/csv", headers["content-type"])
        self.assertIn('.csv"', headers["content-disposition"])
        self.assertEqual(headers["x-export-count"], "2")
        self.assertEqual(headers["x-export-truncated"], "true")
        self.assertEqual(headers["x-export-limit"], "2")
        csv_text = body.decode("utf-8")
        self.assertTrue(csv_text.startswith("\ufeff"))
        csv_rows = list(csv.DictReader(io.StringIO(csv_text.lstrip("\ufeff"))))
        self.assertEqual(len(csv_rows), 2)

        # 5. TXT export filtered to errors only
        status, headers, body = self.client.https_request(
            "GET",
            "/dashboard/admin/logs/export",
            query="format=txt&level=error",
            headers=self.admin_headers,
        )
        self.assertEqual(status, 200)
        self.assertIn("text/plain", headers["content-type"])
        self.assertIn("-error.txt\"", headers["content-disposition"])
        txt_lines = body.decode("utf-8").splitlines()
        self.assertEqual(int(headers["x-export-count"]), len(txt_lines))
        self.assertGreaterEqual(len(txt_lines), 1)
        self.assertTrue(all("[ERROR]" in line for line in txt_lines))

    def test_admin_log_routes_hide_legacy_wechat_error_text(self) -> None:
        old = self.store.record_system_log(
            level="warning",
            component="outbound",
            event="outbound.rejected",
            summary="WeChat rejected request with errcode=45015",
            detail={"errcode": 45015, "errmsg": "request echoed legacy-reader-123"},
            reply_id=77,
        )

        status, _, body = self.client.https_request(
            "GET", "/dashboard/admin/logs/feed", query="reply_id=77", headers=self.admin_headers,
        )
        self.assertEqual(status, 200)
        self.assertNotIn(b"legacy-reader-123", body)
        (item,) = json.loads(body)["items"]
        self.assertEqual(item["log_id"], old.log_id)
        self.assertEqual(item["detail"], {"errcode": 45015, "reason": "wechat_api_rejected"})

        status, headers, body = self.client.https_request(
            "GET", "/dashboard/admin/logs/export",
            query="reply_id=77&format=jsonl", headers=self.admin_headers,
        )
        self.assertEqual(status, 200)
        self.assertEqual(headers["x-export-count"], "1")
        self.assertNotIn(b"legacy-reader-123", body)
        self.assertEqual(json.loads(body)["detail"], item["detail"])

    def test_feed_burst_over_50_returns_has_more_and_catches_up_without_drops(self) -> None:
        base = self.store.record_system_log(
            level="info",
            component="relay",
            event="relay.base",
            summary="baseline log",
            created_at_epoch=self.now_epoch - 60.0,
        )
        expected_ids: list[int] = []
        for idx in range(80):
            snap = self.store.record_system_log(
                level="info",
                component="relay",
                event=f"relay.burst_{idx}",
                summary=f"burst message {idx}",
                created_at_epoch=self.now_epoch - 30.0 + idx * 0.01,
            )
            expected_ids.append(snap.log_id)

        # Page 1: after_id=base -> 50 rows, has_more=True, latest_log_id=expected_ids[-1]
        status, _, raw1 = self.client.https_request(
            "GET",
            "/dashboard/admin/logs/feed",
            query=f"after_id={base.log_id}",
            headers=self.admin_headers,
        )
        self.assertEqual(status, 200)
        p1 = json.loads(raw1.decode("utf-8"))
        self.assertTrue(p1["has_more"])
        self.assertEqual(p1["total"], 80)
        self.assertEqual(p1["latest_log_id"], expected_ids[-1])
        page1_ids = [it["log_id"] for it in p1["items"]]
        self.assertEqual(page1_ids, expected_ids[:50])

        # Page 2: resume from last received item ID (NOT latest_log_id) -> remaining 30 rows
        status, _, raw2 = self.client.https_request(
            "GET",
            "/dashboard/admin/logs/feed",
            query=f"after_id={page1_ids[-1]}",
            headers=self.admin_headers,
        )
        self.assertEqual(status, 200)
        p2 = json.loads(raw2.decode("utf-8"))
        self.assertFalse(p2["has_more"])
        self.assertEqual(p2["total"], 30)
        self.assertEqual(p2["latest_log_id"], expected_ids[-1])
        page2_ids = [it["log_id"] for it in p2["items"]]
        self.assertEqual(page2_ids, expected_ids[50:])
        self.assertEqual(page1_ids + page2_ids, expected_ids)

    def test_purge_expired_respects_configured_pipeline_retention_and_page_copy(self) -> None:
        from types import SimpleNamespace

        custom_pipeline = SupportPipeline(
            self.store,
            auto_reply_enabled=False,
            log_retention_seconds=30 * 86400.0,
            log_debug_retention_seconds=14 * 86400.0,
            log_max_rows=120,
        )
        self.app.state.support_pipeline = custom_pipeline

        # Seed logs spanning default (7d/3d) and custom (30d/14d) boundaries
        self.store.record_system_log(
            level="info",
            component="relay",
            event="info.35d_expired",
            summary="35 days old info",
            created_at_epoch=self.now_epoch - 35 * 86400.0,
        )
        self.store.record_system_log(
            level="info",
            component="relay",
            event="info.10d_retained",
            summary="10 days old info (must survive 30d retention)",
            created_at_epoch=self.now_epoch - 10 * 86400.0,
        )
        self.store.record_system_log(
            level="debug",
            component="tier2",
            event="debug.20d_expired",
            summary="20 days old debug",
            created_at_epoch=self.now_epoch - 20 * 86400.0,
        )
        self.store.record_system_log(
            level="debug",
            component="tier2",
            event="debug.5d_retained",
            summary="5 days old debug (must survive 14d debug retention)",
            created_at_epoch=self.now_epoch - 5 * 86400.0,
        )

        # Page UI must reflect configured retention policy, not hardcoded 7d/3d
        status, _, body = self.client.https_request(
            "GET", "/dashboard/admin/logs", headers=self.admin_headers
        )
        self.assertEqual(status, 200)
        html_text = body.decode("utf-8")
        self.assertIn("常规 30 天 / DEBUG 14 天", html_text)
        self.assertIn("120 条", html_text)
        self.assertNotIn("常规 7 天 / DEBUG 3 天", html_text)

        # Manual expired purge must delete ONLY the 35d info and 20d debug (2 rows)
        status, headers, _ = self.client.https_request(
            "POST",
            "/dashboard/admin/logs/purge",
            body=b"action=expired",
            headers=self.admin_post_headers,
        )
        self.assertEqual(status, 303)
        loc = headers.get("location", "")
        self.assertIn("result=purged-expired", loc)
        self.assertIn("deleted=2", loc)

        remaining = self.store.query_system_logs(limit=50)
        events = [item.event for item in remaining["items"]]
        self.assertNotIn("info.35d_expired", events)
        self.assertNotIn("debug.20d_expired", events)
        self.assertIn("info.10d_retained", events)
        self.assertIn("debug.5d_retained", events)
        purge_audit = [item for item in remaining["items"] if item.event == "logs.purged"][0]
        self.assertEqual(purge_audit.detail["retention_seconds"], 30 * 86400.0)
        self.assertEqual(purge_audit.detail["debug_retention_seconds"], 14 * 86400.0)
        self.assertEqual(purge_audit.detail["max_rows"], 120)

        # Custom max_rows=120 must also be enforced by manual purge
        for idx in range(130):
            self.store.record_system_log(
                level="info",
                component="relay",
                event=f"fresh.cap_{idx}",
                summary=f"fresh row {idx}",
                created_at_epoch=self.now_epoch - 60.0 + idx * 0.01,
            )
        before_cap_total = self.store.query_system_logs(limit=1)["total"]
        self.assertGreater(before_cap_total, 120)
        status, headers, _ = self.client.https_request(
            "POST",
            "/dashboard/admin/logs/purge",
            body=b"action=expired",
            headers=self.admin_post_headers,
        )
        self.assertEqual(status, 303)
        expected_deleted = before_cap_total - 120
        self.assertIn(f"deleted={expected_deleted}", headers.get("location", ""))
        # 120 retained + 1 newly recorded logs.purged audit row = 121
        self.assertEqual(self.store.query_system_logs(limit=1)["total"], 121)

        # Minimal pipeline wrapper without retention attrs falls back cleanly to store defaults
        self.app.state.support_pipeline = SimpleNamespace(store=self.store)
        status, _, fallback_body = self.client.https_request(
            "GET", "/dashboard/admin/logs", headers=self.admin_headers
        )
        self.assertEqual(status, 200)
        self.assertIn("常规 7 天 / DEBUG 3 天", fallback_body.decode("utf-8"))
        self.assertIn("50,000 条", fallback_body.decode("utf-8"))

    def test_feed_returns_200_with_non_finite_and_legacy_nan_logs(self) -> None:
        recorded = self.store.record_system_log(
            level="warning",
            component="tier2",
            event="tier2.nan_recorded",
            summary="recorded non-finite detail",
            detail={"score": float("nan"), "inf": float("inf"), "ok": 1.5},
            duration_ms=float("nan"),  # type: ignore[arg-type]
            created_at_epoch=self.now_epoch - 30.0,
        )
        # Also inject a legacy row with unquoted NaN / Infinity directly in SQLite
        with self.store._conn:
            cur = self.store._conn.execute(
                """
                INSERT INTO system_logs (
                    level, component, event, flow_stage, summary, detail_json,
                    created_at_epoch, created_at_utc
                ) VALUES ('error', 'tier2', 'tier2.legacy_nan', '', 'legacy NaN json row',
                          '{"score": NaN, "limit": Infinity, "neg": -Infinity, "ok": true}',
                          ?, '2026-12-01T04:39:40+00:00')
                """,
                (self.now_epoch - 20.0,),
            )
            legacy_id = int(cur.lastrowid)

        status, _, raw = self.client.https_request(
            "GET",
            "/dashboard/admin/logs/feed",
            query="after_id=0",
            headers=self.admin_headers,
        )
        self.assertEqual(status, 200)

        def _reject_non_finite(token: str) -> None:
            raise ValueError(f"unexpected non-finite JSON token: {token}")

        payload = json.loads(raw.decode("utf-8"), parse_constant=_reject_non_finite)
        by_id = {item["log_id"]: item for item in payload["items"]}
        self.assertIn(recorded.log_id, by_id)
        self.assertIn(legacy_id, by_id)
        self.assertEqual(by_id[recorded.log_id]["detail"], {"score": None, "inf": None, "ok": 1.5})
        self.assertEqual(
            by_id[legacy_id]["detail"],
            {"score": None, "limit": None, "neg": None, "ok": True},
        )

        # Page render and JSONL export also succeed cleanly with HTTP 200
        page_status, _, _ = self.client.https_request(
            "GET", "/dashboard/admin/logs", headers=self.admin_headers
        )
        self.assertEqual(page_status, 200)
        exp_status, _, exp_raw = self.client.https_request(
            "GET",
            "/dashboard/admin/logs/export",
            query="format=jsonl",
            headers=self.admin_headers,
        )
        self.assertEqual(exp_status, 200)
        for line in exp_raw.decode("utf-8").splitlines():
            json.loads(line, parse_constant=_reject_non_finite)


if __name__ == "__main__":
    unittest.main()
