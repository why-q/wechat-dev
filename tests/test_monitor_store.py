"""Unit tests for service health check SQLite persistence and monitor aggregation."""

from __future__ import annotations

from contextlib import closing
import sqlite3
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
                self.assertGreaterEqual(SCHEMA_VERSION, 6)
                self.assertEqual(store.overview_metrics()["schema_version"], SCHEMA_VERSION)

                first = store.record_service_health_checks(
                    [
                        {
                            "service_key": "wechat_api",
                            "status": "ok",
                            "probe_mode": "light",
                            "latency_ms": 120,
                            "http_status": 200,
                            "summary": "Token 有效，接口域名可达",
                            "detail": {"ip_count": 4},
                            "checked_at_epoch": now - 600,
                        }
                    ]
                )[0]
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
                snap_after = store.dashboard_service_monitor_snapshot(
                    ["wechat_api", "decision_api", "cloud_hosting"],
                    recent_limit=50,
                    now_epoch=now,
                )
                self.assertEqual(len(snap_after["recent_checks"]), 5)
            finally:
                store.close()

    def test_quick_health_check_rolls_back_without_leaving_a_write_lock(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            with SupportStore(Path(tmpdir) / "support.db") as store:
                query = "SELECT key, value FROM schema_meta ORDER BY key"
                before = store._conn.execute(query).fetchall()
                for deep in (False, True):
                    with self.subTest(deep=deep):
                        self.assertTrue(store.quick_health_check(deep=deep)["ok"])
                        self.assertEqual(store._conn.execute(query).fetchall(), before)
                        with closing(sqlite3.connect(store.db_path, timeout=0)) as writer:
                            writer.execute("BEGIN IMMEDIATE")
                            writer.rollback()

    def test_quick_health_check_cannot_pass_while_another_writer_holds_the_lock(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            with SupportStore(Path(tmpdir) / "support.db") as store:
                store._conn.execute("PRAGMA busy_timeout = 0")
                with closing(sqlite3.connect(store.db_path)) as writer:
                    writer.execute("BEGIN IMMEDIATE")
                    with self.assertRaisesRegex(sqlite3.OperationalError, "database is locked"):
                        store.quick_health_check()
                self.assertTrue(store.quick_health_check()["ok"])

    def test_validation_rejects_invalid_status_or_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            with SupportStore(Path(tmpdir) / "support.db") as store:
                with self.assertRaises(ValueError):
                    store.record_service_health_checks([{"service_key": "wechat_api", "status": "broken"}])
                with self.assertRaises(ValueError):
                    store.record_service_health_checks(
                        [{"service_key": "wechat_api", "status": "ok", "probe_mode": "aggressive"}]
                    )

    def test_runtime_errors_24h_decision_routes_and_no_double_counting(self) -> None:
        now = 1_764_500_000.0
        with tempfile.TemporaryDirectory() as tmpdir:
            with SupportStore(Path(tmpdir) / "support.db", clock=lambda: now) as store:
                # Dead methods removed
                self.assertFalse(hasattr(store, "record_service_health_check"))
                self.assertFalse(hasattr(store, "list_recent_service_health_checks"))

                # Create a batch so triage_runs FK is satisfied
                from support_backend.filters import classify_message

                ing = store.ingest_event(
                    {
                        "to_user": "gh_lib",
                        "from_user": "o_mon_1",
                        "msg_type": "text",
                        "msg_id": "mon-1",
                        "content": "请问借书规则",
                    },
                    classify_message("text", "请问借书规则"),
                    received_at_epoch=now - 120,
                )
                assert ing.batch is not None
                bid = ing.batch.batch_id

                # 1. Row matching BOTH triage_infra AND decision_error ('timeout') -> counted ONCE in total!
                store.record_triage_run(
                    batch_id=bid,
                    account_id="gh_lib",
                    reader_id="o_mon_1",
                    generation=1,
                    clarified_already=False,
                    stage_path="tier2_error_fallback",
                    decision_route="timeout",
                    now_epoch=now - 100,
                )
                # 2. decision_route='error' (not triage_infra)
                store.record_triage_run(
                    batch_id=bid,
                    account_id="gh_lib",
                    reader_id="o_mon_1",
                    generation=1,
                    clarified_already=False,
                    stage_path="tier2_short",
                    decision_route="error",
                    now_epoch=now - 90,
                )
                # 3. decision_route='error:http_502' (not triage_infra)
                store.record_triage_run(
                    batch_id=bid,
                    account_id="gh_lib",
                    reader_id="o_mon_1",
                    generation=1,
                    clarified_already=False,
                    stage_path="tier2_short",
                    decision_route="error:http_502",
                    now_epoch=now - 80,
                )
                # 4. decision_unknown_fallback must NOT count as infra error!
                store.record_triage_run(
                    batch_id=bid,
                    account_id="gh_lib",
                    reader_id="o_mon_1",
                    generation=1,
                    clarified_already=False,
                    stage_path="decision_unknown_fallback",
                    decision_route="unknown",
                    now_epoch=now - 70,
                )
                # 5. Pure triage_infra row (tier2_unavailable_fallback, normal decision_route)
                store.record_triage_run(
                    batch_id=bid,
                    account_id="gh_lib",
                    reader_id="o_mon_1",
                    generation=1,
                    clarified_already=False,
                    stage_path="tier2_unavailable_fallback",
                    decision_route="public_qa",
                    now_epoch=now - 60,
                )
                # 6. Outbound reply failure
                store.record_outbound_reply(
                    account_id="gh_lib",
                    reader_id="o_mon_1",
                    trigger_kind="triage_reply",
                    trigger_ref_id=bid,
                    content="reply",
                    delivery_mode="direct_https",
                    status="failed",
                    errcode=45015,
                    now_epoch=now - 50,
                )

                snap = store.dashboard_service_monitor_snapshot([], now_epoch=now)
                errs = snap["runtime_errors_24h"]
                self.assertEqual(errs["outbound_failed_24h"], 1)
                self.assertEqual(errs["triage_infra_fallback_24h"], 2)  # row 1 + row 5 (NOT row 4)
                self.assertEqual(errs["decision_errors_24h"], 3)        # row 1 + row 2 + row 3
                # Total = 1 outbound + 4 unique triage error rows (row 1 NOT double-counted!) = 5
                self.assertEqual(errs["total_runtime_errors_24h"], 5)


if __name__ == "__main__":
    unittest.main()
