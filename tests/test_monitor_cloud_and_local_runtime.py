from __future__ import annotations

from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from support_backend.db import SupportStore
from support_backend.filters import classify_message
from support_backend.monitor import HttpProbeResponse, ServiceMonitor

if __package__:
    from tests._monitor_fixtures import (
        _FakePipeline,
        _FakeResponder,
        _ServiceMonitorProbesTestSupport,
        _write_sample_index,
    )
else:
    from _monitor_fixtures import (
        _FakePipeline,
        _FakeResponder,
        _ServiceMonitorProbesTestSupport,
        _write_sample_index,
    )

class ServiceMonitorProbesTestCloudAndLocalRuntime(_ServiceMonitorProbesTestSupport):
    async def test_cloud_activity_and_public_gateway_are_independent(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            store = SupportStore(Path(root) / "support.db")
            self.addCleanup(store.close)
            response = HttpProbeResponse(status_code=423, body=b'{"code":"GATEWAY_ROUTE_DISABLED"}', latency_ms=10)
            monitor = ServiceMonitor(store, env={"WECHAT_CLOUD_HOSTING_URL": "https://cloud.example.com"},
                                     http_request_fn=lambda *args, **kwargs: response)
            with patch.object(store, "now", return_value=1000), patch.object(store, "cloud_activity_epochs") as activity:
                for epochs, expected in [((0, 0), "degraded"), ((820, 0), "ok"), ((819, 700), "ok"),
                                         ((819, 699), "down"), ((0, 1001), "degraded")]:
                    activity.return_value = epochs
                    result = await monitor.probe_one("cloud_hosting")
                    self.assertEqual(result["status"], expected, epochs)
                    self.assertIn("路由已禁用", result["summary"])
                response = HttpProbeResponse(status_code=423, body=b'locked', latency_ms=2)
                self.assertEqual((await monitor.probe_one("cloud_hosting"))["status"], "down")
                activity.return_value = (990, 0)
                self.assertEqual((await monitor.probe_one("cloud_hosting"))["status"], "degraded")
                response = HttpProbeResponse(status_code=200, body=b'ok', latency_ms=2)
                activity.return_value = (810, 0)
                self.assertEqual((await monitor.probe_one("cloud_hosting"))["error_code"], "heartbeat_stale")

    async def test_cloud_hosting_unconfigured_ok_and_503(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = SupportStore(Path(tmpdir) / "support.db")
            try:
                mon_unconf = ServiceMonitor(store, env={})
                r_unconf = await mon_unconf.probe_one("cloud_hosting")
                self.assertEqual(r_unconf["status"], "unconfigured")

                captured_headers: dict[str, str] = {}

                def http_ok(method: str, url: str, *, headers=None, json_body=None, timeout=6.0):
                    self.assertEqual(url, "https://cloud.example.com/healthz")
                    captured_headers.update(headers or {})
                    return HttpProbeResponse(status_code=200, body=b'{"ok":true}', latency_ms=88)

                mon_ok = ServiceMonitor(
                    store,
                    env={"WECHAT_CLOUD_HOSTING_URL": "https://cloud.example.com/"},
                    http_request_fn=http_ok,
                )
                r_ok = await mon_ok.probe_one("cloud_hosting", mode="deep")
                # supports_deep=False normalizes to light
                self.assertEqual(r_ok["probe_mode"], "light")
                self.assertEqual(r_ok["status"], "ok")
                self.assertEqual(r_ok["http_status"], 200)
                self.assertEqual(captured_headers.get("User-Agent"), "WeChatSupportMonitor/1.0")

                def http_503(*args, **kwargs):
                    return HttpProbeResponse(status_code=503, body=b"unavailable", latency_ms=120)

                mon_503 = ServiceMonitor(
                    store,
                    env={"WECHAT_CLOUD_HOSTING_URL": "https://cloud.example.com"},
                    http_request_fn=http_503,
                )
                r_503 = await mon_503.probe_one("cloud_hosting")
                self.assertEqual(r_503["status"], "down")
                self.assertEqual(r_503["http_status"], 503)
                self.assertEqual(r_503["error_code"], "http_503")
            finally:
                store.close()

    async def test_local_capacity_warnings_do_not_remove_history(self) -> None:
        with tempfile.TemporaryDirectory() as root, patch("support_backend.monitor.shutil.disk_usage") as usage:
            store = SupportStore(Path(root) / "support.db")
            try:
                log = Path(root) / "relay.jsonl"
                monitor = ServiceMonitor(store, env={}, relay_log_path=log)
                usage.return_value.free = 512 * 1024 * 1024
                self.assertEqual((await monitor.probe_one("relay_pipeline"))["status"], "ok")
                log.write_bytes(b"{}\n" * 3)
                with patch("support_backend.monitor.MAX_BACKUP_RELAY_BYTES", 10):
                    result = await monitor.probe_one("relay_pipeline")
                    self.assertEqual((result["status"], result["error_code"]), ("degraded", "backup_capacity_low"))
                    self.assertEqual(result["detail"]["relay_log_bytes"], 9)
                with patch("support_backend.monitor.MAX_BACKUP_SQLITE_BYTES", 1):
                    self.assertEqual((await monitor.probe_one("sqlite_store"))["error_code"], "backup_capacity_low")
                usage.return_value.free -= 1
                for key in ("sqlite_store", "relay_pipeline"):
                    result = await monitor.probe_one(key)
                    self.assertEqual((result["status"], result["error_code"]), ("degraded", "disk_space_low"))
                usage.side_effect = OSError
                self.assertEqual((await monitor.probe_one("relay_pipeline"))["error_code"], "disk_usage_unavailable")
                self.assertEqual(log.read_bytes(), b"{}\n" * 3)
            finally:
                store.close()

    def test_sqlite_probe_reports_read_only_as_down(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            with SupportStore(Path(tmpdir) / "support.db") as store:
                store._conn.execute("PRAGMA query_only = ON")
                monitor = ServiceMonitor(store, env={})

                for mode in ("light", "deep"):
                    with self.subTest(mode=mode):
                        result = monitor._run_single_probe("sqlite_store", mode)
                        self.assertEqual(result["status"], "down")
                        self.assertEqual(result["error_code"], "sqlite_OperationalError")

    async def test_local_runtime_probes_sqlite_rag_index_and_relay_pipeline(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            store = SupportStore(tmp_path / "support.db", merge_enabled=True)
            try:
                index_dir = tmp_path / "index_v2"
                _write_sample_index(index_dir, include_vector_store=True)
                relay_log = tmp_path / "relay_events.jsonl"
                relay_log.write_text("", encoding="utf-8")

                responder_ready = _FakeResponder(knowledge_responder=object(), presets=["p1", "p2", "p3"])
                pipeline_running = _FakePipeline(running=True, auto_reply_enabled=True)

                monitor = ServiceMonitor(
                    store,
                    env={},
                    pipeline=pipeline_running,
                    responder=responder_ready,
                    index_dir=index_dir,
                    relay_log_path=relay_log,
                )

                # sqlite_store light & deep
                sql_light = await monitor.probe_one("sqlite_store", mode="light")
                self.assertEqual(sql_light["status"], "ok")
                self.assertEqual(sql_light["detail"]["journal_mode"].lower(), "wal")
                self.assertEqual(sql_light["detail"]["integrity"], "skipped")
                self.assertGreater(sql_light["detail"]["db_size_bytes"], 0)

                sql_deep = await monitor.probe_one("sqlite_store", mode="deep")
                self.assertEqual(sql_deep["status"], "ok")
                self.assertEqual(sql_deep["probe_mode"], "deep")
                self.assertEqual(sql_deep["detail"]["integrity"].lower(), "ok")

                # rag_index ok
                idx_ok = await monitor.probe_one("rag_index")
                self.assertEqual(idx_ok["status"], "ok")
                self.assertEqual(idx_ok["detail"]["doc_count"], 2)
                self.assertEqual(idx_ok["detail"]["chunk_count"], 3)
                self.assertEqual(idx_ok["detail"]["preset_count"], 3)
                self.assertTrue(idx_ok["detail"]["tier2_ready"])

                # rag_index degraded when tier2_ready=False
                monitor_degraded = ServiceMonitor(
                    store,
                    env={},
                    responder=_FakeResponder(knowledge_responder=None, presets=["p1"]),
                    index_dir=index_dir,
                )
                idx_deg = await monitor_degraded.probe_one("rag_index")
                self.assertEqual(idx_deg["status"], "degraded")
                self.assertEqual(idx_deg["error_code"], "tier2_not_loaded")

                # rag_index down when corrupt
                bad_dir = tmp_path / "bad_index"
                bad_dir.mkdir()
                (bad_dir / "docstore.json").write_text("{corrupt json", encoding="utf-8")
                monitor_bad = ServiceMonitor(store, env={}, index_dir=bad_dir)
                idx_bad = await monitor_bad.probe_one("rag_index")
                self.assertEqual(idx_bad["status"], "down")
                self.assertEqual(idx_bad["error_code"], "docstore_corrupt")

                # relay_pipeline ok
                pipe_ok = await monitor.probe_one("relay_pipeline")
                self.assertEqual(pipe_ok["status"], "ok")
                self.assertTrue(pipe_ok["detail"]["scheduler_running"])
                self.assertTrue(pipe_ok["detail"]["auto_reply_enabled"])
                self.assertTrue(pipe_ok["detail"]["relay_log_accessible"])

                # relay_pipeline down when scheduler stopped
                monitor_stopped = ServiceMonitor(
                    store,
                    env={},
                    pipeline=_FakePipeline(running=False, auto_reply_enabled=False),
                )
                pipe_down = await monitor_stopped.probe_one("relay_pipeline")
                self.assertEqual(pipe_down["status"], "down")
                self.assertEqual(pipe_down["error_code"], "scheduler_stopped")

                # relay_pipeline degraded when backlog > 20
                for idx in range(21):
                    payload = {
                        "transport": "direct",
                        "to_user": "gh_test",
                        "from_user": f"reader_{idx}",
                        "msg_type": "text",
                        "event": "",
                        "msg_id": f"msg_{idx}",
                        "create_time": "1700000000",
                        "content": "请问怎么借书",
                        "wx_headers": {},
                        "raw_body": "",
                    }
                    decision = classify_message("text", "请问怎么借书", "")
                    store.ingest_event(payload, decision, client_ip="127.0.0.1")
                pipe_backlog = await monitor.probe_one("relay_pipeline")
                self.assertEqual(pipe_backlog["status"], "degraded")
                self.assertEqual(pipe_backlog["error_code"], "batch_backlog_high")
                self.assertGreater(pipe_backlog["detail"]["backlog_batches"], 20)
            finally:
                store.close()

if __name__ == "__main__":
    unittest.main()
