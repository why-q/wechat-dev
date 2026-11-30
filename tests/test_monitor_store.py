"""Unit tests for service health check SQLite persistence and monitor aggregation."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from support_backend.db import SupportStore
from support_backend.schema import SCHEMA_VERSION


class ServiceHealthStoreTest(unittest.TestCase):
    def test_record_list_snapshot_and_purge(self) -> None:
        now = 1_764_500_000.0
        with tempfile.TemporaryDirectory() as tmpdir:
            store = SupportStore(Path(tmpdir) / "support.db", clock=lambda: now)
            try:
                self.assertEqual(SCHEMA_VERSION, 6)
                self.assertEqual(store.overview_metrics()["schema_version"], SCHEMA_VERSION)

                first = store.record_service_health_check(
                    service_key="wechat_api",
                    status="ok",
                    probe_mode="light",
                    latency_ms=120,
                    http_status=200,
                    summary="Token 有效，接口域名可达",
                    detail={"ip_count": 4},
                    checked_at_epoch=now - 600,
                )
                self.assertEqual(first.service_key, "wechat_api")
                self.assertEqual(first.latency_ms, 120)
                self.assertEqual(first.detail["ip_count"], 4)

                batch = store.record_service_health_checks(
                    [
                        {
                            "service_key": "wechat_api",
                            "status": "down",
                            "probe_mode": "light",
                            "latency_ms": 5000,
                            "http_status": None,
                            "error_code": "timeout",
                            "summary": "请求超时",
                            "checked_at_epoch": now - 300,
                        },
                        {
                            "service_key": "wechat_api",
                            "status": "ok",
                            "probe_mode": "deep",
                            "latency_ms": 180,
                            "http_status": 200,
                            "summary": "刷新 Token 成功",
                            "checked_at_epoch": now - 60,
                        },
                        {
                            "service_key": "decision_api",
                            "status": "degraded",
                            "probe_mode": "light",
                            "latency_ms": 920,
                            "http_status": 404,
                            "error_code": "models_unsupported",
                            "summary": "网关未开放 /v1/models",
                            "checked_at_epoch": now - 60,
                        },
                        {
                            "service_key": "cloud_hosting",
                            "status": "unconfigured",
                            "probe_mode": "light",
                            "summary": "未配置 WECHAT_CLOUD_HOSTING_URL",
                            "checked_at_epoch": now - 60,
                        },
                        {
                            "service_key": "wechat_api",
                            "status": "ok",
                            "probe_mode": "light",
                            "latency_ms": 95,
                            "http_status": 200,
                            "summary": "15 天前历史记录",
                            "checked_at_epoch": now - 15 * 86400,
                        },
                    ]
                )
                self.assertEqual(len(batch), 5)

                snap = store.dashboard_service_monitor_snapshot(
                    ["wechat_api", "decision_api", "cloud_hosting", "rag_llm_api"],
                    history_limit=10,
                    now_epoch=now,
                )
                self.assertEqual(snap["latest_by_service"]["wechat_api"]["probe_mode"], "deep")
                self.assertEqual(snap["latest_by_service"]["wechat_api"]["status"], "ok")
                self.assertIsNone(snap["latest_by_service"]["rag_llm_api"])

                # History is chronological (oldest -> newest)
                wx_hist = snap["history_by_service"]["wechat_api"]
                self.assertEqual([item["status"] for item in wx_hist], ["ok", "ok", "down", "ok"])

                # 24h stats exclude 15-day-old check; 2 ok + 1 down => 66.67%
                wx_stats = snap["stats_24h_by_service"]["wechat_api"]
                self.assertEqual(wx_stats["active_total"], 3)
                self.assertEqual(wx_stats["ok"], 2)
                self.assertEqual(wx_stats["down"], 1)
                self.assertAlmostEqual(wx_stats["uptime_pct"], 66.67, places=2)
                self.assertEqual(wx_stats["min_latency_ms"], 120)
                self.assertEqual(wx_stats["max_latency_ms"], 5000)

                # Unconfigured has None uptime_pct
                self.assertIsNone(snap["stats_24h_by_service"]["cloud_hosting"]["uptime_pct"])

                # Incidents only include down / degraded
                self.assertEqual(len(snap["recent_incidents"]), 2)
                self.assertEqual(
                    {item["service_key"] for item in snap["recent_incidents"]},
                    {"wechat_api", "decision_api"},
                )

                # SQLite quick_health_check
                hc = store.quick_health_check(deep=True)
                self.assertTrue(hc["ok"])
                self.assertEqual(hc["integrity"].lower(), "ok")
                self.assertEqual(hc["journal_mode"].lower(), "wal")

                # Purge removes only > 14-day-old check
                purged = store.purge_expired_health_checks(now_epoch=now)
                self.assertEqual(purged, 1)
                remaining = store.list_recent_service_health_checks(limit=50)
                self.assertEqual(len(remaining), 5)
            finally:
                store.close()

    def test_validation_rejects_invalid_status_or_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = SupportStore(Path(tmpdir) / "support.db")
            try:
                with self.assertRaises(ValueError):
                    store.record_service_health_check(service_key="wechat_api", status="broken")
                with self.assertRaises(ValueError):
                    store.record_service_health_check(
                        service_key="wechat_api", status="ok", probe_mode="aggressive"
                    )
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
