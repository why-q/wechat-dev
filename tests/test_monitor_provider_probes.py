from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest
from typing import Any
from urllib.parse import parse_qs, urlsplit
from support_backend.db import SupportStore
from support_backend.decision_client import DecisionAnswer, DecisionClientError
from support_backend.monitor import HttpProbeResponse, ServiceMonitor

if __package__:
    from tests._monitor_fixtures import (
        _ServiceMonitorProbesTestSupport,
    )
else:
    from _monitor_fixtures import (
        _ServiceMonitorProbesTestSupport,
    )

class ServiceMonitorProbesTest(_ServiceMonitorProbesTestSupport):
    async def test_wechat_api_probes_light_retry_40001_deep_and_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = SupportStore(Path(tmpdir) / "support.db")
            try:
                # 1. Unconfigured
                monitor_unconf = ServiceMonitor(store, env={})
                res = await monitor_unconf.probe_one("wechat_api")
                self.assertEqual(res["status"], "unconfigured")
                self.assertEqual(res["summary"], "未配置 WECHAT_APP_ID / WECHAT_APP_SECRET")

                # 2. Light mode with 40001 retry via wechat_token_getter
                token_calls: list[bool] = []

                def fake_token_getter(force_refresh: bool = False) -> str:
                    token_calls.append(force_refresh)
                    return "fresh_tok_2" if force_refresh else "stale_tok_1"

                http_calls: list[str] = []

                def fake_http(method: str, url: str, *, headers=None, json_body=None, timeout=6.0):
                    http_calls.append(url)
                    qs = parse_qs(urlsplit(url).query)
                    tok = qs.get("access_token", [""])[0]
                    if tok == "stale_tok_1":
                        return HttpProbeResponse(
                            status_code=200,
                            body=json.dumps({"errcode": 40001, "errmsg": "invalid credential"}).encode(),
                            latency_ms=45,
                        )
                    return HttpProbeResponse(
                        status_code=200,
                        body=json.dumps({"ip_list": ["101.226.103.0/25", "140.207.54.0/25"]}).encode(),
                        latency_ms=60,
                    )

                monitor = ServiceMonitor(
                    store,
                    env={"WECHAT_APP_ID": "wx123456", "WECHAT_APP_SECRET": "wx_secret_abc"},
                    wechat_token_getter=fake_token_getter,
                    http_request_fn=fake_http,
                )
                light_res = await monitor.probe_one("wechat_api", mode="light")
                self.assertEqual(light_res["status"], "ok")
                self.assertEqual(light_res["probe_mode"], "light")
                self.assertEqual(token_calls, [False, True])
                self.assertTrue(light_res["detail"]["token_retried"])
                self.assertEqual(light_res["detail"]["ip_count"], 2)

                # 3. Deep mode forces token refresh immediately
                token_calls.clear()
                deep_res = await monitor.probe_one("wechat_api", mode="deep")
                self.assertEqual(deep_res["status"], "ok")
                self.assertEqual(deep_res["probe_mode"], "deep")
                self.assertEqual(token_calls, [True])
                self.assertTrue(deep_res["detail"]["token_refreshed"])

                # 4. High latency (>3000ms) -> degraded
                def slow_http(method: str, url: str, *, headers=None, json_body=None, timeout=6.0):
                    return HttpProbeResponse(
                        status_code=200,
                        body=json.dumps({"ip_list": ["1.2.3.4"]}).encode(),
                        latency_ms=3500,
                    )

                monitor_slow = ServiceMonitor(
                    store,
                    env={"WECHAT_APP_ID": "wx123", "WECHAT_APP_SECRET": "sec_12345"},
                    wechat_token_getter=lambda force_refresh=False: "ok_tok",
                    http_request_fn=slow_http,
                )
                slow_res = await monitor_slow.probe_one("wechat_api")
                self.assertEqual(slow_res["status"], "degraded")
                self.assertEqual(slow_res["error_code"], "high_latency")

                # 5. Built-in token fetch + errcode error + timeout + HTTP 502
                def errcode_http(method: str, url: str, *, headers=None, json_body=None, timeout=6.0):
                    if "/cgi-bin/token" in url:
                        return HttpProbeResponse(
                            status_code=200,
                            body=json.dumps({"access_token": "tok_builtin_999", "expires_in": 7200}).encode(),
                        )
                    return HttpProbeResponse(
                        status_code=200,
                        body=json.dumps({"errcode": 40164, "errmsg": "invalid ip rid: monitor-request-123"}).encode(),
                    )

                monitor_err = ServiceMonitor(
                    store,
                    env={"WECHAT_APP_ID": "wx123", "WECHAT_APP_SECRET": "sec_12345"},
                    http_request_fn=errcode_http,
                )
                err_res = await monitor_err.probe_one("wechat_api")
                self.assertEqual(err_res["status"], "down")
                self.assertEqual(err_res["error_code"], "wechat_errcode_40164")
                self.assertEqual(err_res["detail"]["errcode"], 40164)
                self.assertNotIn("monitor-request-123", json.dumps(monitor_err.get_dashboard_payload()))

                for code, reason in ((40013, "wechat_errcode_40013"), ("monitor-request-123", "invalid_errcode")):
                    with self.subTest(token_error_code=code):
                        monitor_token_error = ServiceMonitor(
                            store,
                            env={"WECHAT_APP_ID": "wx123", "WECHAT_APP_SECRET": "sec_12345"},
                            http_request_fn=lambda *args, **kwargs: HttpProbeResponse(
                                status_code=200,
                                body=json.dumps({"errcode": code, "errmsg": "rid: monitor-request-123"}).encode(),
                            ),
                        )
                        token_error = await monitor_token_error.probe_one("wechat_api")
                        self.assertEqual(token_error["error_code"], reason)
                        self.assertEqual(token_error["detail"].get("errcode"), code if type(code) is int else None)
                        self.assertNotIn("monitor-request-123", json.dumps(monitor_token_error.get_dashboard_payload()))

                def timeout_http(*args, **kwargs):
                    raise TimeoutError("timed out")

                monitor_to = ServiceMonitor(
                    store,
                    env={"WECHAT_APP_ID": "wx123", "WECHAT_APP_SECRET": "sec_12345"},
                    wechat_token_getter=lambda force_refresh=False: "tok_to",
                    http_request_fn=timeout_http,
                )
                to_res = await monitor_to.probe_one("wechat_api")
                self.assertEqual(to_res["status"], "down")
                self.assertEqual(to_res["error_code"], "timeout")

                def http_502(*args, **kwargs):
                    return HttpProbeResponse(status_code=502, body=b"bad gateway", latency_ms=20)

                monitor_502 = ServiceMonitor(
                    store,
                    env={"WECHAT_APP_ID": "wx123", "WECHAT_APP_SECRET": "sec_12345"},
                    wechat_token_getter=lambda force_refresh=False: "tok_502",
                    http_request_fn=http_502,
                )
                res_502 = await monitor_502.probe_one("wechat_api")
                self.assertEqual(res_502["status"], "down")
                self.assertEqual(res_502["http_status"], 502)
                self.assertEqual(res_502["error_code"], "http_502")
            finally:
                store.close()

    async def test_decision_api_light_and_deep(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = SupportStore(Path(tmpdir) / "support.db")
            try:
                base_env = {
                    "SUPPORT_DECISION_BASE_URL": "https://decision.example.com/v1",
                    "SUPPORT_DECISION_API_KEY": "dec-key-secret-123",
                    "SUPPORT_DECISION_MODEL": "decision-model-preview",
                }

                # 1. Light 200 with model listed
                def http_models_ok(method: str, url: str, *, headers=None, json_body=None, timeout=6.0):
                    self.assertEqual(method, "GET")
                    self.assertEqual(url, "https://decision.example.com/v1/models")
                    self.assertEqual(headers["Authorization"], "Bearer dec-key-secret-123")
                    return HttpProbeResponse(
                        status_code=200,
                        body=json.dumps({"data": [{"id": "decision-model-preview"}]}).encode(),
                        latency_ms=110,
                    )

                mon_ok = ServiceMonitor(store, env=base_env, http_request_fn=http_models_ok)
                r1 = await mon_ok.probe_one("decision_api", mode="light")
                self.assertEqual(r1["status"], "ok")
                self.assertEqual(r1["http_status"], 200)
                self.assertTrue(r1["detail"]["model_listed"])

                # 2. SystemOne light 200 with model omitted from /models -> ok (gateways like OpenRouter omit decision models)
                def http_models_missing(*args, **kwargs):
                    return HttpProbeResponse(
                        status_code=200,
                        body=json.dumps({"data": [{"id": "other-model"}]}).encode(),
                        latency_ms=80,
                    )

                mon_missing = ServiceMonitor(store, env=base_env, http_request_fn=http_models_missing)
                r2 = await mon_missing.probe_one("decision_api", mode="light")
                self.assertEqual(r2["status"], "ok")
                self.assertEqual(r2["error_code"], "")
                self.assertFalse(r2["detail"]["model_listed"])

                # 3. Light 404 -> degraded models_endpoint_unsupported
                def http_404(*args, **kwargs):
                    return HttpProbeResponse(status_code=404, body=b"not found", latency_ms=50)

                mon_404 = ServiceMonitor(store, env=base_env, http_request_fn=http_404)
                r3 = await mon_404.probe_one("decision_api", mode="light")
                self.assertEqual(r3["status"], "degraded")
                self.assertEqual(r3["http_status"], 404)
                self.assertEqual(r3["error_code"], "models_endpoint_unsupported")
                self.assertIn("深度验证", r3["summary"])

                # 4. Light 401 -> down auth_failed
                def http_401(*args, **kwargs):
                    return HttpProbeResponse(status_code=401, body=b"unauthorized", latency_ms=40)

                mon_401 = ServiceMonitor(store, env=base_env, http_request_fn=http_401)
                r4 = await mon_401.probe_one("decision_api", mode="light")
                self.assertEqual(r4["status"], "down")
                self.assertEqual(r4["error_code"], "auth_failed")

                # 5. Deep mode via decision_probe_fn
                captured_args: dict[str, Any] = {}

                def fake_decision_probe(**kwargs: Any):
                    captured_args.update(kwargs)
                    return {"route": DecisionAnswer(choice="ok", confidence=0.95)}, 210

                mon_deep = ServiceMonitor(store, env=base_env, decision_probe_fn=fake_decision_probe)
                r5 = await mon_deep.probe_one("decision_api", mode="deep")
                self.assertEqual(r5["status"], "ok")
                self.assertEqual(r5["probe_mode"], "deep")
                self.assertEqual(r5["latency_ms"], 210)
                self.assertEqual(r5["detail"]["choice"], "ok")
                self.assertEqual(captured_args["state"], "开馆时间")
                self.assertIn("route", captured_args["questions"])

                # 6. Deep mode failure -> down
                def fail_decision_probe(**kwargs: Any):
                    raise DecisionClientError("http_503", status_code=503)

                mon_deep_fail = ServiceMonitor(store, env=base_env, decision_probe_fn=fail_decision_probe)
                r6 = await mon_deep_fail.probe_one("decision_api", mode="deep")
                self.assertEqual(r6["status"], "down")
                self.assertEqual(r6["http_status"], 503)
                self.assertEqual(r6["error_code"], "http_503")

                # 7. Invalid URL -> down invalid_url
                mon_bad_url = ServiceMonitor(
                    store,
                    env={
                        "SUPPORT_DECISION_BASE_URL": "ftp://bad.example.com",
                        "SUPPORT_DECISION_API_KEY": "dec-key",
                    },
                )
                r7 = await mon_bad_url.probe_one("decision_api", mode="light")
                self.assertEqual(r7["status"], "down")
                self.assertEqual(r7["error_code"], "invalid_url")
            finally:
                store.close()

    async def test_rag_llm_and_embedding_light_and_deep(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = SupportStore(Path(tmpdir) / "support.db")
            try:
                env = {
                    "RAG_LLM_API_BASE": "https://llm.example.com/v1/",
                    "RAG_LLM_API_KEY": "llm-secret-xyz",
                    "RAG_LLM_MODEL": "qwen-plus",
                    "RAG_EMBEDDING_API_BASE": "https://embed.example.com/v1",
                    "RAG_EMBEDDING_API_KEY": "embed-secret-xyz",
                    "RAG_EMBEDDING_MODEL": "text-embedding-v3",
                }
                seen_requests: list[tuple[str, str, Any]] = []

                def fake_http(method: str, url: str, *, headers=None, json_body=None, timeout=6.0):
                    seen_requests.append((method, url, json_body))
                    if url == "https://llm.example.com/v1/models":
                        return HttpProbeResponse(
                            status_code=200,
                            body=json.dumps({"data": [{"id": "qwen-plus"}]}).encode(),
                            latency_ms=130,
                        )
                    if url == "https://llm.example.com/v1/chat/completions":
                        return HttpProbeResponse(
                            status_code=200,
                            body=json.dumps({"choices": [{"message": {"content": "pong"}}]}).encode(),
                            latency_ms=420,
                        )
                    if url == "https://embed.example.com/v1/models":
                        return HttpProbeResponse(
                            status_code=200,
                            body=json.dumps({"data": [{"id": "text-embedding-v3"}]}).encode(),
                            latency_ms=95,
                        )
                    if url == "https://embed.example.com/v1/embeddings":
                        return HttpProbeResponse(
                            status_code=200,
                            body=json.dumps({"data": [{"embedding": [0.1, 0.2, 0.3, 0.4]}]}).encode(),
                            latency_ms=260,
                        )
                    raise AssertionError(f"Unexpected URL: {url}")

                monitor = ServiceMonitor(store, env=env, http_request_fn=fake_http)
                llm_light = await monitor.probe_one("rag_llm_api", mode="light")
                self.assertEqual(llm_light["status"], "ok")
                self.assertEqual(llm_light["latency_ms"], 130)

                llm_deep = await monitor.probe_one("rag_llm_api", mode="deep")
                self.assertEqual(llm_deep["status"], "ok")
                self.assertEqual(llm_deep["probe_mode"], "deep")
                self.assertEqual(llm_deep["detail"]["choice_count"], 1)

                emb_light = await monitor.probe_one("rag_embedding_api", mode="light")
                self.assertEqual(emb_light["status"], "ok")

                emb_deep = await monitor.probe_one("rag_embedding_api", mode="deep")
                self.assertEqual(emb_deep["status"], "ok")
                self.assertEqual(emb_deep["probe_mode"], "deep")
                self.assertEqual(emb_deep["detail"]["dimensions"], 4)

                # Verify request payloads
                chat_req = [b for m, u, b in seen_requests if u.endswith("/chat/completions")][0]
                self.assertEqual(chat_req["max_tokens"], 4)
                self.assertEqual(chat_req["temperature"], 0)
                emb_req = [b for m, u, b in seen_requests if u.endswith("/embeddings")][0]
                self.assertEqual(emb_req["input"], "健康检查")
            finally:
                store.close()

if __name__ == "__main__":
    unittest.main()
