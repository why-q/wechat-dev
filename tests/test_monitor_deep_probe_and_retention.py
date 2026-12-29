from __future__ import annotations

import io
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import MagicMock, patch
from typing import Any
from urllib.error import HTTPError
from support_backend.db import SupportStore
from support_backend.decision_client import DecisionAnswer
from support_backend.model_config import ModelRegistry, SLOT_TIER2_RAG_CHAT
from support_backend.monitor import (
    AI_DEEP_SERVICE_KEYS,
    HttpProbeResponse,
    ServiceMonitor,
    _MAX_HTTP_RESPONSE_BYTES,
    _NO_REDIRECT_OPENER,
    _default_http_request,
)
from support_backend.shared import (
    SSRFBlockedError,
    _NoRedirectHandler as SharedNoRedirectHandler,
    _SSRFSafeHTTPHandler,
    _SSRFSafeHTTPSHandler,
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

class ServiceMonitorProbesTestDeepProbeAndRetention(_ServiceMonitorProbesTestSupport):
    async def test_systemone_deep_probe_uses_real_schema_end_to_end(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = SupportStore(Path(tmpdir) / "support.db")
            captured_payloads: list[dict[str, Any]] = []

            class _FakeResp:
                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    return False

                def read(self) -> bytes:
                    return json.dumps(
                        {"answers": {"route": {"choice": "ok", "confidence": 0.99}}}
                    ).encode("utf-8")

            def fake_urlopen(req, timeout=3.0):
                captured_payloads.append(json.loads(req.data.decode("utf-8")))
                return _FakeResp()

            try:
                monitor = ServiceMonitor(
                    store,
                    env={
                        "SUPPORT_DECISION_BASE_URL": "https://decision.example.com/v1",
                        "SUPPORT_DECISION_API_KEY": "dec-key-secret",
                        "SUPPORT_DECISION_MODEL": "decision-model-preview",
                    },
                )
                with patch("support_backend.decision_client._NO_REDIRECT_OPENER.open", side_effect=fake_urlopen):
                    res = await monitor.probe_one("decision_api", mode="deep")
                self.assertEqual(res["status"], "ok")
                self.assertEqual(res["detail"]["choice"], "ok")
                self.assertEqual(len(captured_payloads), 1)
                route_q = captured_payloads[0]["questions"]["route"]
                self.assertEqual(
                    route_q,
                    {
                        "type": "choice",
                        "instructions": "健康检查，任选 ok 或 other。",
                        "criteria": {"ok": "正常健康检查", "other": "其他"},
                    },
                )
            finally:
                await monitor.stop()
                store.close()

    async def test_ssrf_blocking_no_redirect_httperror_close_and_large_models_payload(self) -> None:
        # 1. Shared SSRF-safe no-redirect opener is wired in and closes HTTPError
        handler_types = tuple(type(h) for h in _NO_REDIRECT_OPENER.handlers)
        self.assertIn(SharedNoRedirectHandler, handler_types)
        self.assertIn(_SSRFSafeHTTPHandler, handler_types)
        self.assertIn(_SSRFSafeHTTPSHandler, handler_types)

        fake_fp = io.BytesIO(b"redirected")
        err_302 = HTTPError(
            "https://api.example.com/v1/models",
            302,
            "Found",
            hdrs={"Location": "https://evil.example/steal"},
            fp=fake_fp,
        )
        err_302.close = MagicMock(wraps=err_302.close)  # type: ignore[method-assign]
        with patch("support_backend.monitor._NO_REDIRECT_OPENER.open", side_effect=err_302):
            resp = _default_http_request(
                "GET",
                "https://api.example.com/v1/models",
                headers={"Authorization": "Bearer topsecret"},
            )
        self.assertEqual(resp.status_code, 302)
        self.assertTrue(err_302.close.called)

        # 2. Large /models response (>256KB) is not truncated
        self.assertGreaterEqual(_MAX_HTTP_RESPONSE_BYTES, 2 * 1024 * 1024)
        big_models = {"data": [{"id": f"model-{i:04d}-" + ("x" * 120)} for i in range(2500)]}
        big_models["data"].append({"id": "target-model"})
        big_bytes = json.dumps(big_models).encode("utf-8")
        self.assertGreater(len(big_bytes), 300 * 1024)

        class _BigResp:
            status = 200
            headers: dict[str, str] = {}

            def getcode(self) -> int:
                return 200

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self, n: int = -1) -> bytes:
                return big_bytes[:n] if n >= 0 else big_bytes

        with patch("support_backend.monitor._NO_REDIRECT_OPENER.open", return_value=_BigResp()):
            big_resp = _default_http_request("GET", "https://api.example.com/v1/models")
        self.assertEqual(len(big_resp.body), len(big_bytes))
        self.assertEqual(json.loads(big_resp.body.decode("utf-8"))["data"][-1]["id"], "target-model")

        # 3. SSRF blocking across all URL probes + _perform_http closes HTTPError
        with tempfile.TemporaryDirectory() as tmpdir:
            store = SupportStore(Path(tmpdir) / "support.db")
            try:
                ssrf_env = {
                    "SUPPORT_DECISION_BASE_URL": "http://169.254.169.254/latest",
                    "SUPPORT_DECISION_API_KEY": "k1",
                    "RAG_LLM_API_BASE": "http://127.0.0.1:8000/v1",
                    "RAG_LLM_API_KEY": "k2",
                    "RAG_LLM_MODEL": "m2",
                    "RAG_EMBEDDING_API_BASE": "http://localhost:8001/v1",
                    "RAG_EMBEDDING_API_KEY": "k3",
                    "RAG_EMBEDDING_MODEL": "m3",
                    "WECHAT_CLOUD_HOSTING_URL": "http://10.0.0.5:8080",
                }
                mon = ServiceMonitor(store, env=ssrf_env)
                for key in ("decision_api", "rag_llm_api", "rag_embedding_api", "cloud_hosting"):
                    r = await mon.probe_one(key, mode="light")
                    self.assertEqual(r["status"], "down", msg=f"{key} should reject SSRF URL")
                    self.assertEqual(r["error_code"], "invalid_url")

                # _perform_http closes HTTPError raised by custom http_request_fn
                err_500 = HTTPError(
                    "https://cloud.example.com/healthz",
                    500,
                    "Internal Server Error",
                    hdrs={},
                    fp=io.BytesIO(b"boom"),
                )
                err_500.close = MagicMock(wraps=err_500.close)  # type: ignore[method-assign]
                mon_err = ServiceMonitor(
                    store,
                    env={"WECHAT_CLOUD_HOSTING_URL": "https://cloud.example.com"},
                    http_request_fn=lambda *a, **kw: (_ for _ in ()).throw(err_500),
                )
                r_500 = await mon_err.probe_one("cloud_hosting")
                self.assertEqual(r_500["http_status"], 500)
                self.assertTrue(err_500.close.called)
                await mon.stop()
                await mon_err.stop()
            finally:
                store.close()

    async def test_vector_store_missing_live_index_dir_explicit_models_json_and_executor(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            store = SupportStore(tmp_path / "support.db")
            try:
                # 1. vector_store_missing when absent or 0 bytes
                no_vec_dir = tmp_path / "no_vec"
                _write_sample_index(no_vec_dir, include_vector_store=False)
                mon_no_vec = ServiceMonitor(store, env={}, index_dir=no_vec_dir)
                r_no_vec = await mon_no_vec.probe_one("rag_index")
                self.assertEqual(r_no_vec["status"], "down")
                self.assertEqual(r_no_vec["error_code"], "vector_store_missing")

                empty_vec_dir = tmp_path / "empty_vec"
                _write_sample_index(empty_vec_dir, include_vector_store=False)
                (empty_vec_dir / "default__vector_store.json").write_text("", encoding="utf-8")
                mon_empty_vec = ServiceMonitor(store, env={}, index_dir=empty_vec_dir)
                r_empty_vec = await mon_empty_vec.probe_one("rag_index")
                self.assertEqual(r_empty_vec["status"], "down")
                self.assertEqual(r_empty_vec["error_code"], "vector_store_missing")

                # 2. _resolve_index_dir prefers live knowledge_responder.index_dir, then runtime_index_dir, then self.index_dir
                stale_dir = tmp_path / "stale_idx"
                rt_dir = tmp_path / "runtime_idx"
                live_dir = tmp_path / "live_idx"
                _write_sample_index(stale_dir)
                _write_sample_index(rt_dir)
                _write_sample_index(live_dir)

                class _FakeKR:
                    def __init__(self, idx: Path) -> None:
                        self.index_dir = idx

                resp_rt = _FakeResponder(knowledge_responder=None, presets=["p1"])
                resp_rt.runtime_index_dir = rt_dir  # type: ignore[attr-defined]
                mon_rt = ServiceMonitor(store, env={}, responder=resp_rt, index_dir=stale_dir)
                self.assertEqual(mon_rt._resolve_index_dir(), rt_dir)

                resp_live = _FakeResponder(knowledge_responder=_FakeKR(live_dir), presets=["p1"])
                resp_live.runtime_index_dir = rt_dir  # type: ignore[attr-defined]
                mon_live = ServiceMonitor(store, env={}, responder=resp_live, index_dir=stale_dir)
                self.assertEqual(mon_live._resolve_index_dir(), live_dir)

                # 3. Explicit models.json with unbound slots MUST NOT fall back to legacy .env vars
                models_path = tmp_path / "models.json"
                models_path.write_text(
                    json.dumps({"version": 1, "providers": [], "models": [], "slots": {}}),
                    encoding="utf-8",
                )
                reg = ModelRegistry(models_path, env={})
                legacy_env = {
                    "SUPPORT_DECISION_BASE_URL": "https://legacy-dec.example.com/v1",
                    "SUPPORT_DECISION_API_KEY": "legacy-dec-key",
                    "RAG_LLM_API_BASE": "https://legacy-llm.example.com/v1",
                    "RAG_LLM_API_KEY": "legacy-llm-key",
                    "RAG_LLM_MODEL": "legacy-llm",
                    "RAG_EMBEDDING_API_BASE": "https://legacy-emb.example.com/v1",
                    "RAG_EMBEDDING_API_KEY": "legacy-emb-key",
                    "RAG_EMBEDDING_MODEL": "legacy-emb",
                }
                mon_reg = ServiceMonitor(store, env=legacy_env, model_registry=reg)
                payload = mon_reg.get_dashboard_payload()
                by_key = {s["key"]: s for s in payload["services"]}
                for key in ("decision_api", "rag_llm_api", "rag_embedding_api"):
                    self.assertFalse(by_key[key]["configured"], msg=f"{key} should be unconfigured")
                    probe_res = await mon_reg.probe_one(key, mode="light")
                    self.assertEqual(probe_res["status"], "unconfigured")

                # 4. Lazy bounded monitor-probe ThreadPoolExecutor created on first probe and cleaned up on stop()
                probe_threads: list[str] = []

                def track_http(method: str, url: str, *, headers=None, json_body=None, timeout=6.0):
                    probe_threads.append(threading.current_thread().name)
                    return HttpProbeResponse(status_code=200, body=b'{"ok":true}', latency_ms=10)

                mon_exec = ServiceMonitor(
                    store,
                    env={"WECHAT_CLOUD_HOSTING_URL": "https://cloud.example.com"},
                    http_request_fn=track_http,
                )
                # Lazy creation: unprobed instance allocates no ThreadPoolExecutor threads
                self.assertIsNone(mon_exec._executor)
                await mon_exec.probe_one("cloud_hosting")
                self.assertIsNotNone(mon_exec._executor)
                self.assertTrue(
                    probe_threads and probe_threads[0].startswith("monitor-probe"),
                    msg=f"expected monitor-probe thread, got {probe_threads}",
                )
                await mon_exec.stop()
                self.assertIsNone(mon_exec._executor)

                # 5. DB write uses asyncio.to_thread so shutting down probe executor mid-probe does not raise RuntimeError
                mon_stop_race: list[ServiceMonitor] = []

                def shutdown_during_probe(method: str, url: str, *, headers=None, json_body=None, timeout=6.0):
                    m = mon_stop_race[0]
                    with m._executor_lock:
                        ex = m._executor
                        m._executor = None
                    if ex is not None:
                        ex.shutdown(wait=False, cancel_futures=True)
                    return HttpProbeResponse(status_code=200, body=b'{"ok":true}', latency_ms=12)

                mon_race = ServiceMonitor(
                    store,
                    env={"WECHAT_CLOUD_HOSTING_URL": "https://cloud.example.com"},
                    http_request_fn=shutdown_during_probe,
                )
                mon_stop_race.append(mon_race)
                res_one = await mon_race.probe_one("cloud_hosting")
                self.assertEqual(res_one["status"], "ok")
                res_all = await mon_race.probe_all(mode="light", service_keys=("cloud_hosting",))
                self.assertEqual(len(res_all), 1)
                self.assertEqual(res_all[0]["status"], "ok")
                await mon_race.stop()

                for m in (mon_no_vec, mon_empty_vec, mon_rt, mon_live, mon_reg):
                    await m.stop()
            finally:
                store.close()

    async def test_last_cycle_at_utc_full_cycle_only_and_persists_across_restart(self) -> None:
        clock_now = [1_764_610_000.0]
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            store = SupportStore(tmp_path / "support.db", clock=lambda: clock_now[0])
            try:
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
                }

                def ok_http(method: str, url: str, *, headers=None, json_body=None, timeout=6.0):
                    if "get_api_domain_ip" in url:
                        return HttpProbeResponse(status_code=200, body=json.dumps({"ip_list": ["10.0.0.1"]}).encode(), latency_ms=20)
                    if url.endswith("/chat/completions"):
                        return HttpProbeResponse(status_code=200, body=json.dumps({"choices": [{"message": {"content": "ok"}}]}).encode(), latency_ms=40)
                    if url.endswith("/embeddings"):
                        return HttpProbeResponse(status_code=200, body=json.dumps({"data": [{"embedding": [0.1, 0.2]}]}).encode(), latency_ms=30)
                    if "decision.example.com" in url:
                        return HttpProbeResponse(status_code=200, body=json.dumps({"data": [{"id": "decision-model-preview"}]}).encode(), latency_ms=25)
                    if "llm.example.com" in url:
                        return HttpProbeResponse(status_code=200, body=json.dumps({"data": [{"id": "qwen-plus"}]}).encode(), latency_ms=25)
                    if "embed.example.com" in url:
                        return HttpProbeResponse(status_code=200, body=json.dumps({"data": [{"id": "bge-m3"}]}).encode(), latency_ms=25)
                    raise AssertionError(f"Unexpected URL: {url}")

                def make_monitor() -> ServiceMonitor:
                    return ServiceMonitor(
                        store,
                        env=env,
                        pipeline=_FakePipeline(running=True),
                        responder=_FakeResponder(knowledge_responder=object(), presets=["p1"]),
                        index_dir=index_dir,
                        wechat_token_getter=lambda force_refresh=False: "tok_ok",
                        http_request_fn=ok_http,
                        decision_probe_fn=lambda **kw: ({"route": DecisionAnswer(choice="ok")}, 20),
                    )

                mon1 = make_monitor()
                try:
                    # 1. Empty DB -> last_cycle_at_utc is None
                    self.assertIsNone(mon1.get_dashboard_payload()["last_cycle_at_utc"])

                    # 2. Partial AI_DEEP_SERVICE_KEYS probe before any full cycle does NOT set last_cycle_at_utc
                    await mon1.probe_all(mode="deep", service_keys=AI_DEEP_SERVICE_KEYS)
                    self.assertIsNone(mon1.last_cycle_at_utc)
                    self.assertIsNone(mon1.get_dashboard_payload()["last_cycle_at_utc"])

                    # 3. Full cycle sets last_cycle_at_utc
                    clock_now[0] = 1_764_610_300.0
                    await mon1.probe_all(mode="light")
                    full_cycle_utc = mon1.last_cycle_at_utc
                    self.assertIsNotNone(full_cycle_utc)
                    self.assertEqual(mon1.get_dashboard_payload()["last_cycle_at_utc"], full_cycle_utc)

                    # 4. Subsequent partial AI_DEEP_SERVICE_KEYS probe does NOT overwrite last_cycle_at_utc
                    clock_now[0] = 1_764_610_900.0
                    await mon1.probe_all(mode="deep", service_keys=AI_DEEP_SERVICE_KEYS)
                    self.assertEqual(mon1.last_cycle_at_utc, full_cycle_utc)
                    self.assertEqual(mon1.get_dashboard_payload()["last_cycle_at_utc"], full_cycle_utc)
                finally:
                    await mon1.stop()

                # 5. Restarted ServiceMonitor (fresh instance, in-memory _last_cycle_at_utc=None)
                # falls back to DB full-cycle timestamp instead of None or the later partial probe.
                mon2 = make_monitor()
                try:
                    self.assertIsNone(mon2.last_cycle_at_utc)
                    restarted_payload = mon2.get_dashboard_payload()
                    self.assertEqual(restarted_payload["last_cycle_at_utc"], full_cycle_utc)
                finally:
                    await mon2.stop()
            finally:
                store.close()

    async def test_default_http_request_blocks_dns_rebinding_and_refuses_loopback_redirect(self) -> None:
        import os as _os
        import socket as _socket
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from urllib.error import URLError

        fake_loopback = [(_socket.AF_INET, _socket.SOCK_STREAM, 6, "", ("127.0.0.1", 80))]
        fake_metadata = [(_socket.AF_INET, _socket.SOCK_STREAM, 6, "", ("169.254.169.254", 80))]

        with patch.dict(_os.environ, {}, clear=False):
            _os.environ.pop("SUPPORT_ALLOW_PRIVATE_MODEL_URLS", None)
            with patch("socket.getaddrinfo", return_value=fake_loopback):
                with self.assertRaises(URLError) as ctx_lb:
                    _default_http_request("GET", "https://rebind.example.com/v1/models", timeout=2.0)
                self.assertIsInstance(ctx_lb.exception.reason, SSRFBlockedError)

        # Metadata IP stays blocked even when allow_private=True
        with patch("socket.getaddrinfo", return_value=fake_metadata):
            with self.assertRaises(URLError) as ctx_meta:
                _default_http_request(
                    "GET",
                    "https://rebind.example.com/v1/models",
                    timeout=2.0,
                    allow_private=True,
                )
            self.assertIsInstance(ctx_meta.exception.reason, SSRFBlockedError)

        # Real loopback redirect is refused without following Location
        followed: list[str] = []

        class _RedirHandler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return

            def do_GET(self):
                if self.path == "/v1/models":
                    self.send_response(302)
                    self.send_header("Location", "/steal")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                followed.append(self.path)
                self.send_response(200)
                self.end_headers()

        server = ThreadingHTTPServer(("127.0.0.1", 0), _RedirHandler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            resp = _default_http_request(
                "GET",
                f"http://127.0.0.1:{port}/v1/models",
                timeout=2.0,
                allow_private=True,
            )
            self.assertEqual(resp.status_code, 302)
            self.assertEqual(followed, [])
        finally:
            server.shutdown()
            server.server_close()

    async def test_periodic_purge_runs_on_probe_one_and_partial_probe_when_background_disabled(self) -> None:
        clock_now = [1_764_700_000.0]
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            store = SupportStore(tmp_path / "support.db", clock=lambda: clock_now[0])
            try:
                index_dir = tmp_path / "index_v2"
                _write_sample_index(index_dir)

                def ok_http(method: str, url: str, *, headers=None, json_body=None, timeout=6.0):
                    return HttpProbeResponse(status_code=200, body=b'{"ok":true}', latency_ms=10)

                mon = ServiceMonitor(
                    store,
                    env={"WECHAT_CLOUD_HOSTING_URL": "https://cloud.example.com"},
                    pipeline=_FakePipeline(running=True),
                    responder=_FakeResponder(knowledge_responder=object(), presets=["p1"]),
                    index_dir=index_dir,
                    enabled=False,
                    retention_days=14,
                    http_request_fn=ok_http,
                )

                def _insert_expired(service_key: str, age_days: float = 20.0) -> None:
                    store.record_service_health_checks(
                        [
                            {
                                "service_key": service_key,
                                "status": "ok",
                                "latency_ms": 15,
                                "checked_at_epoch": clock_now[0] - age_days * 86400.0,
                            }
                        ]
                    )

                def _count_rows(service_key: str) -> int:
                    snap = store.dashboard_service_monitor_snapshot([service_key], history_limit=50, recent_limit=50)
                    return len(snap["history_by_service"].get(service_key, []))

                try:
                    # 1) First probe_one purges expired rows even when background scheduler is disabled
                    _insert_expired("wechat_api")
                    self.assertEqual(_count_rows("wechat_api"), 1)
                    await mon.probe_one("cloud_hosting")
                    self.assertEqual(_count_rows("wechat_api"), 0)
                    self.assertEqual(mon._last_purge_at_epoch, clock_now[0])

                    # 2) Within 3600s, probe_one and partial probe_all skip purge
                    _insert_expired("wechat_api")
                    clock_now[0] += 1800.0
                    await mon.probe_one("cloud_hosting")
                    self.assertEqual(_count_rows("wechat_api"), 1)
                    await mon.probe_all(mode="light", service_keys=("cloud_hosting",))
                    self.assertEqual(_count_rows("wechat_api"), 1)

                    # 3) Once >= 3600s elapses, probe_one purges expired rows again
                    clock_now[0] += 1900.0
                    await mon.probe_one("cloud_hosting")
                    self.assertEqual(_count_rows("wechat_api"), 0)
                    self.assertEqual(mon._last_purge_at_epoch, clock_now[0])

                    # 4) Full probe_all forces immediate purge even within 3600s
                    _insert_expired("wechat_api")
                    clock_now[0] += 60.0
                    await mon.probe_all(mode="light")
                    # wechat_api gets 1 fresh unconfigured check from full cycle; expired row is gone
                    snap_after = store.dashboard_service_monitor_snapshot(["wechat_api"], history_limit=50, recent_limit=50)
                    wx_hist = snap_after["history_by_service"]["wechat_api"]
                    self.assertEqual(len(wx_hist), 1)
                    self.assertGreaterEqual(wx_hist[0]["checked_at_epoch"], clock_now[0] - 5.0)
                finally:
                    await mon.stop()
            finally:
                store.close()

    async def test_openai_chat_deep_probe_reasoning_model_param_compat_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = SupportStore(Path(tmpdir) / "support.db")
            try:
                env = {
                    "RAG_LLM_API_BASE": "https://reasoning.example.com/v1",
                    "RAG_LLM_API_KEY": "sk-reason-1234",
                    "RAG_LLM_MODEL": "o3-mini",
                }

                # 1) HTTP 400 rejecting max_tokens / temperature retries ONCE with bare payload and succeeds
                sent_payloads: list[dict[str, Any]] = []

                def compat_http(method: str, url: str, *, headers=None, json_body=None, timeout=6.0):
                    sent_payloads.append(dict(json_body or {}))
                    if len(sent_payloads) == 1:
                        return HttpProbeResponse(
                            status_code=400,
                            body=json.dumps(
                                {
                                    "error": {
                                        "message": "Unsupported parameter: 'max_tokens' is not supported with this model. Use 'max_completion_tokens' instead.",
                                        "code": "unsupported_parameter",
                                    }
                                }
                            ).encode("utf-8"),
                            latency_ms=80,
                        )
                    return HttpProbeResponse(
                        status_code=200,
                        body=json.dumps({"choices": [{"message": {"content": "pong"}}]}).encode("utf-8"),
                        latency_ms=150,
                    )

                mon_ok = ServiceMonitor(store, env=env, http_request_fn=compat_http)
                res_ok = await mon_ok.probe_one("rag_llm_api", mode="deep")
                self.assertEqual(res_ok["status"], "ok")
                self.assertEqual(len(sent_payloads), 2)
                self.assertIn("max_tokens", sent_payloads[0])
                self.assertIn("temperature", sent_payloads[0])
                self.assertEqual(
                    sent_payloads[1],
                    {"model": "o3-mini", "messages": [{"role": "user", "content": "ping"}]},
                )

                # 2) HTTP 422 with Chinese '不支持' message also retries once with bare payload
                sent_422: list[dict[str, Any]] = []

                def compat_422_http(method: str, url: str, *, headers=None, json_body=None, timeout=6.0):
                    sent_422.append(dict(json_body or {}))
                    if len(sent_422) == 1:
                        return HttpProbeResponse(
                            status_code=422,
                            body="该推理模型不支持 temperature 参数".encode("utf-8"),
                            latency_ms=60,
                        )
                    return HttpProbeResponse(
                        status_code=200,
                        body=json.dumps({"choices": [{"message": {"content": "ok"}}]}).encode("utf-8"),
                        latency_ms=110,
                    )

                mon_422 = ServiceMonitor(store, env=env, http_request_fn=compat_422_http)
                res_422 = await mon_422.probe_one("rag_llm_api", mode="deep")
                self.assertEqual(res_422["status"], "ok")
                self.assertEqual(len(sent_422), 2)

                # 3) Unrelated HTTP 400 (not param-related) does NOT retry
                unrelated_calls: list[dict[str, Any]] = []

                def unrelated_400_http(method: str, url: str, *, headers=None, json_body=None, timeout=6.0):
                    unrelated_calls.append(dict(json_body or {}))
                    return HttpProbeResponse(
                        status_code=400,
                        body=json.dumps({"error": {"message": "model_not_found"}}).encode("utf-8"),
                        latency_ms=40,
                    )

                mon_400 = ServiceMonitor(store, env=env, http_request_fn=unrelated_400_http)
                res_400 = await mon_400.probe_one("rag_llm_api", mode="deep")
                self.assertEqual(res_400["status"], "down")
                self.assertEqual(res_400["error_code"], "http_400")
                self.assertEqual(len(unrelated_calls), 1)

                # 4) Persistent param 400 retries strictly ONCE (2 calls total), then marks down
                always_400_calls: list[dict[str, Any]] = []

                def always_param_400(method: str, url: str, *, headers=None, json_body=None, timeout=6.0):
                    always_400_calls.append(dict(json_body or {}))
                    return HttpProbeResponse(
                        status_code=400,
                        body=b'{"error": "unsupported_value: temperature"}',
                        latency_ms=45,
                    )

                mon_retry_fail = ServiceMonitor(store, env=env, http_request_fn=always_param_400)
                res_rf = await mon_retry_fail.probe_one("rag_llm_api", mode="deep")
                self.assertEqual(res_rf["status"], "down")
                self.assertEqual(res_rf["error_code"], "http_400")
                self.assertEqual(len(always_400_calls), 2)

                # 5) openai_responses does not use the chat bare-body retry
                models_path = Path(tmpdir) / "models_resp.json"
                reg = ModelRegistry(models_path, env={})
                reg.upsert_provider(
                    provider_id="p_resp",
                    name="Resp GW",
                    protocol="openai_responses",
                    base_url="https://resp.example.com/v1",
                    api_key="sk-resp-1234",
                )
                reg.upsert_model(
                    {
                        "id": "m_resp",
                        "provider_id": "p_resp",
                        "model_name": "gpt-5-mini",
                        "capabilities": ["chat"],
                    }
                )
                reg.update_slots({SLOT_TIER2_RAG_CHAT: {"primary": "m_resp", "fallbacks": []}})
                resp_calls: list[tuple[str, dict[str, Any]]] = []

                def resp_400_http(method: str, url: str, *, headers=None, json_body=None, timeout=6.0):
                    resp_calls.append((url, dict(json_body or {})))
                    return HttpProbeResponse(
                        status_code=400,
                        body=b'{"error": "unsupported_parameter: max_output_tokens"}',
                        latency_ms=50,
                    )

                mon_resp = ServiceMonitor(store, env={}, model_registry=reg, http_request_fn=resp_400_http)
                res_resp = await mon_resp.probe_one("rag_llm_api", mode="deep")
                self.assertEqual(res_resp["status"], "down")
                self.assertEqual(len(resp_calls), 1)
                self.assertTrue(resp_calls[0][0].endswith("/responses"))
                self.assertIs(resp_calls[0][1]["store"], False)

                for m in (mon_ok, mon_422, mon_400, mon_retry_fail, mon_resp):
                    await m.stop()
            finally:
                store.close()

if __name__ == "__main__":
    unittest.main()
