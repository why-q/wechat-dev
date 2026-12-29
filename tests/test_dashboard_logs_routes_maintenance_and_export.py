from __future__ import annotations

import json
import unittest
from urllib.parse import urlencode
from support_backend.filters import FilterDecision
from support_backend.pipeline import SupportPipeline

if __package__:
    from tests._dashboard_logs_routes_fixtures import (
        _DashboardLogsRoutesTestSupport,
        _PUBLIC_ORIGIN,
    )
else:
    from _dashboard_logs_routes_fixtures import (
        _DashboardLogsRoutesTestSupport,
        _PUBLIC_ORIGIN,
    )

class DashboardLogsRoutesTestMaintenanceAndExport(_DashboardLogsRoutesTestSupport):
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
