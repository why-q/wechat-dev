from __future__ import annotations

import asyncio
import json
from pathlib import Path
import tempfile
import unittest
from support_backend.db import SupportStore
from support_backend.decision_client import DecisionAnswer
from support_backend.monitor import (
    AI_DEEP_SERVICE_KEYS,
    BUILTIN_SERVICE_KEYS,
    HttpProbeResponse,
    ServiceMonitor,
)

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

class ServiceMonitorProbesTestPayloadAndStatus(_ServiceMonitorProbesTestSupport):
    async def test_secret_redaction_across_results_and_dashboard_payload(self) -> None:
        secrets = {
            "WECHAT_APP_ID": "wx_public_id",
            "WECHAT_APP_SECRET": "TOP_SECRET_WX_APPSECRET_999",
            "SUPPORT_DECISION_BASE_URL": "https://user:PASS_DEC@decision.example.com/v1?api_key=QUERY_SECRET_111",
            "SUPPORT_DECISION_API_KEY": "TOP_SECRET_DECISION_KEY_888",
            "RAG_LLM_API_BASE": "https://llm.example.com/v1",
            "RAG_LLM_API_KEY": "TOP_SECRET_LLM_KEY_777",
            "RAG_LLM_MODEL": "qwen-max",
            "RAG_EMBEDDING_API_BASE": "https://embed.example.com/v1",
            "RAG_EMBEDDING_API_KEY": "TOP_SECRET_EMBED_KEY_666",
            "RAG_EMBEDDING_MODEL": "bge-m3",
            "WECHAT_CLOUD_HOSTING_URL": "https://cloud.example.com/healthz?token=CLOUD_QUERY_SECRET_444",
        }
        token_secret = "TOP_SECRET_ACCESS_TOKEN_555"

        def leaky_http(method: str, url: str, *, headers=None, json_body=None, timeout=6.0):
            if "api.weixin.qq.com" in url:
                return HttpProbeResponse(
                    status_code=200,
                    body=json.dumps(
                        {
                            "errcode": 40013,
                            "errmsg": f"bad secret TOP_SECRET_WX_APPSECRET_999 token {token_secret}",
                        }
                    ).encode(),
                    latency_ms=30,
                )
            return HttpProbeResponse(
                status_code=401,
                body=f"invalid Authorization: Bearer {secrets['RAG_LLM_API_KEY']}".encode(),
                latency_ms=25,
            )

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            store = SupportStore(tmp_path / "support.db", merge_enabled=True)
            try:
                index_dir = tmp_path / "index_v2"
                _write_sample_index(index_dir)
                monitor = ServiceMonitor(
                    store,
                    env=secrets,
                    wechat_token_getter=lambda force_refresh=False: token_secret,
                    http_request_fn=leaky_http,
                    index_dir=index_dir,
                    pipeline=_FakePipeline(running=True),
                    responder=_FakeResponder(knowledge_responder=object(), presets=["p1"]),
                )
                results = await monitor.probe_all(mode="light")
                payload = monitor.get_dashboard_payload()
                serialized = json.dumps({"results": results, "payload": payload}, ensure_ascii=False)

                forbidden_substrings = [
                    "TOP_SECRET_WX_APPSECRET_999",
                    "TOP_SECRET_DECISION_KEY_888",
                    "TOP_SECRET_LLM_KEY_777",
                    "TOP_SECRET_EMBED_KEY_666",
                    token_secret,
                    "PASS_DEC",
                    "QUERY_SECRET_111",
                    "CLOUD_QUERY_SECRET_444",
                    "access_token=",
                ]
                for secret in forbidden_substrings:
                    self.assertNotIn(secret, serialized)
            finally:
                store.close()

    async def test_probe_all_dashboard_payload_and_background_scheduler(self) -> None:
        now = 1_764_600_000.0
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            store = SupportStore(tmp_path / "support.db", clock=lambda: now)
            try:
                # Insert an expired record (>14 days old) to verify full-cycle pruning
                store.record_service_health_checks(
                    [
                        {
                            "service_key": "wechat_api",
                            "status": "ok",
                            "latency_ms": 100,
                            "checked_at_epoch": now - 16 * 86400,
                        }
                    ]
                )

                index_dir = tmp_path / "index_v2"
                _write_sample_index(index_dir)

                env = {
                    "WECHAT_APP_ID": "wx_app",
                    "WECHAT_APP_SECRET": "wx_sec",
                    "SUPPORT_DECISION_BASE_URL": "https://decision.example.com",
                    "SUPPORT_DECISION_API_KEY": "dec_key",
                    "RAG_LLM_API_BASE": "https://llm.example.com/v1",
                    "RAG_LLM_API_KEY": "llm_key",
                    "RAG_LLM_MODEL": "qwen-plus",
                    "RAG_EMBEDDING_API_BASE": "https://embed.example.com/v1",
                    "RAG_EMBEDDING_API_KEY": "embed_key",
                    "RAG_EMBEDDING_MODEL": "bge-m3",
                    # cloud_hosting intentionally left unconfigured
                }

                def ok_http(method: str, url: str, *, headers=None, json_body=None, timeout=6.0):
                    if "get_api_domain_ip" in url:
                        return HttpProbeResponse(
                            status_code=200,
                            body=json.dumps({"ip_list": ["10.0.0.1"]}).encode(),
                            latency_ms=100,
                        )
                    if "decision.example.com" in url:
                        return HttpProbeResponse(
                            status_code=200,
                            body=json.dumps({"data": [{"id": "decision-model-preview"}]}).encode(),
                            latency_ms=200,
                        )
                    if "llm.example.com" in url:
                        return HttpProbeResponse(
                            status_code=200,
                            body=json.dumps({"data": [{"id": "qwen-plus"}]}).encode(),
                            latency_ms=300,
                        )
                    if "embed.example.com" in url:
                        return HttpProbeResponse(
                            status_code=200,
                            body=json.dumps({"data": [{"id": "bge-m3"}]}).encode(),
                            latency_ms=400,
                        )
                    raise AssertionError(f"Unexpected URL: {url}")

                monitor = ServiceMonitor(
                    store,
                    env=env,
                    pipeline=_FakePipeline(running=True),
                    responder=_FakeResponder(knowledge_responder=object(), presets=["p1", "p2"]),
                    index_dir=index_dir,
                    wechat_token_getter=lambda force_refresh=False: "tok_ok",
                    interval_seconds=0.05,
                    initial_delay_seconds=0.01,
                    http_request_fn=ok_http,
                )

                # Before any cycle
                initial_payload = monitor.get_dashboard_payload()
                self.assertIsNone(initial_payload["last_cycle_at_utc"])
                self.assertFalse(initial_payload["scheduler_running"])
                self.assertEqual(initial_payload["summary_counts"]["total"], 8)
                self.assertEqual(initial_payload["summary_counts"]["configured"], 7)
                self.assertEqual(initial_payload["summary_counts"]["unconfigured"], 1)

                # Run full probe_all
                all_results = await monitor.probe_all(mode="light")
                self.assertEqual(len(all_results), 8)
                self.assertEqual([r["service_key"] for r in all_results], list(BUILTIN_SERVICE_KEYS))
                self.assertFalse(monitor.probe_in_progress)

                payload = monitor.get_dashboard_payload()
                self.assertIsNotNone(payload["last_cycle_at_utc"])
                self.assertEqual(payload["overall_status"], "ok")
                self.assertEqual(payload["summary_counts"]["ok"], 7)
                self.assertEqual(payload["summary_counts"]["unconfigured"], 1)
                self.assertEqual(payload["summary_counts"]["down"], 0)
                self.assertEqual(payload["summary_counts"]["degraded"], 0)
                self.assertAlmostEqual(payload["overall_uptime_24h_pct"], 100.0, places=2)
                # External configured APIs latencies: 100, 200, 300, 400 -> avg 250
                self.assertEqual(payload["external_avg_latency_ms"], 250)
                self.assertEqual([s["key"] for s in payload["services"]], list(BUILTIN_SERVICE_KEYS))
                self.assertIn("runtime_errors_24h", payload)

                # Expired 16-day-old check was pruned during full cycle
                wx_service = next(s for s in payload["services"] if s["key"] == "wechat_api")
                self.assertEqual(len(wx_service["history"]), 1)

                # Test validation of unknown service key
                with self.assertRaises(ValueError):
                    await monitor.probe_one("nonexistent_service")

                # Test background start() / stop() lifecycle
                await monitor.start()
                self.assertTrue(monitor.scheduler_running)
                await asyncio.sleep(0.08)
                await monitor.stop()
                self.assertFalse(monitor.scheduler_running)

                after_bg = monitor.get_dashboard_payload()
                wx_after = next(s for s in after_bg["services"] if s["key"] == "wechat_api")
                self.assertGreaterEqual(len(wx_after["history"]), 2)
            finally:
                store.close()

    async def test_overall_status_stays_unknown_after_one_successful_probe(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            with SupportStore(Path(tmpdir) / "support.db") as store:
                monitor = ServiceMonitor(store, env={})
                self.assertEqual(monitor.get_dashboard_payload()["overall_status"], "unknown")
                self.assertEqual((await monitor.probe_one("sqlite_store"))["status"], "ok")

                payload = monitor.get_dashboard_payload()
                self.assertEqual(payload["overall_status"], "unknown")
                counts = payload["summary_counts"]
                self.assertEqual((counts["ok"], counts["unknown"], counts["unconfigured"]), (1, 2, 5))

    async def test_overall_status_degraded_down_and_ai_subset_deep_probe(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            store = SupportStore(tmp_path / "support.db")
            try:
                env = {
                    "SUPPORT_DECISION_BASE_URL": "https://decision.example.com",
                    "SUPPORT_DECISION_API_KEY": "dec_key",
                    "RAG_LLM_API_BASE": "https://llm.example.com/v1",
                    "RAG_LLM_API_KEY": "llm_key",
                    "RAG_LLM_MODEL": "qwen-plus",
                    "RAG_EMBEDDING_API_BASE": "https://embed.example.com/v1",
                    "RAG_EMBEDDING_API_KEY": "embed_key",
                    "RAG_EMBEDDING_MODEL": "bge-m3",
                }
                index_dir = tmp_path / "index_v2"
                _write_sample_index(index_dir)

                def http_degraded(method: str, url: str, *, headers=None, json_body=None, timeout=6.0):
                    if url.endswith("/chat/completions"):
                        return HttpProbeResponse(
                            status_code=200,
                            body=json.dumps({"choices": [{"message": {"content": "ok"}}]}).encode(),
                            latency_ms=6500,
                        )
                    if url.endswith("/embeddings"):
                        return HttpProbeResponse(
                            status_code=200,
                            body=json.dumps({"data": [{"embedding": [0.5, 0.5]}]}).encode(),
                            latency_ms=100,
                        )
                    return HttpProbeResponse(status_code=404, body=b"not found", latency_ms=20)

                monitor = ServiceMonitor(
                    store,
                    env=env,
                    index_dir=index_dir,
                    pipeline=_FakePipeline(running=True),
                    responder=_FakeResponder(knowledge_responder=object()),
                    http_request_fn=http_degraded,
                    decision_probe_fn=lambda **kw: ({"route": DecisionAnswer(choice="ok")}, 150),
                )
                ai_results = await monitor.probe_all(mode="deep", service_keys=AI_DEEP_SERVICE_KEYS)
                self.assertEqual([r["service_key"] for r in ai_results], list(AI_DEEP_SERVICE_KEYS))
                self.assertEqual(ai_results[0]["status"], "ok")
                self.assertEqual(ai_results[1]["status"], "degraded")  # >6000ms
                self.assertEqual(ai_results[2]["status"], "ok")

                payload_deg = monitor.get_dashboard_payload()
                self.assertEqual(payload_deg["overall_status"], "degraded")
                self.assertEqual(payload_deg["summary_counts"]["degraded"], 1)

                # Now record a down check -> overall_status becomes down
                store.record_service_health_checks(
                    [{"service_key": "rag_llm_api", "status": "down", "error_code": "timeout"}]
                )
                payload_down = monitor.get_dashboard_payload()
                self.assertEqual(payload_down["overall_status"], "down")
                self.assertEqual(payload_down["summary_counts"]["down"], 1)
            finally:
                store.close()

if __name__ == "__main__":
    unittest.main()
