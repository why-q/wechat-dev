"""Unit tests for built-in service health probing engine and background scheduler."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import io
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import MagicMock, patch
from typing import Any
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

from support_backend.db import SupportStore
from support_backend.decision_client import DecisionAnswer, DecisionClientError
from support_backend.filters import classify_message
from support_backend.model_config import (
    ModelRegistry,
    SLOT_RAG_EMBEDDING,
    SLOT_TIER1_DECISION,
    SLOT_TIER2_RAG_CHAT,
)
from support_backend.monitor import (
    AI_DEEP_SERVICE_KEYS,
    BUILTIN_SERVICE_KEYS,
    DEFAULT_DEEP_PROBE_TIMEOUT_SECONDS,
    DEFAULT_MONITOR_INTERVAL_SECONDS,
    DEFAULT_MONITOR_RETENTION_DAYS,
    DEFAULT_PROBE_TIMEOUT_SECONDS,
    HttpProbeResponse,
    ServiceMonitor,
    ServiceSpec,
    _MAX_HTTP_RESPONSE_BYTES,
    _NO_REDIRECT_OPENER,
    _default_http_request,
    sanitize_endpoint_url,
)
from support_backend.shared import (
    SSRFBlockedError,
    _NoRedirectHandler as SharedNoRedirectHandler,
    _SSRFSafeHTTPHandler,
    _SSRFSafeHTTPSHandler,
)


@dataclass
class _FakePresetCatalog:
    presets: list[str]


class _FakeResponder:
    def __init__(self, *, knowledge_responder: object | None, presets: list[str] | None = None) -> None:
        self.knowledge_responder = knowledge_responder
        self.preset_catalog = _FakePresetCatalog(presets=presets or [])


class _FakeTask:
    def __init__(self, *, done: bool) -> None:
        self._done = done

    def done(self) -> bool:
        return self._done


class _FakePipeline:
    def __init__(self, *, running: bool = True, auto_reply_enabled: bool = True) -> None:
        self._scheduler_task = _FakeTask(done=not running)
        self.auto_reply_enabled = auto_reply_enabled


def _write_sample_index(index_dir: Path, *, include_vector_store: bool = True) -> None:
    index_dir.mkdir(parents=True, exist_ok=True)
    docstore = {
        "docstore/data": {
            "n1": {
                "__data__": {
                    "id_": "n1",
                    "text": "桑浦山校区图书馆开放时间 8:00-22:30",
                    "metadata": {"file_name": "0.开馆时间.md", "doc_title": "开馆时间"},
                }
            },
            "n2": {
                "__data__": {
                    "id_": "n2",
                    "text": "东海岸校区图书馆开放时间 8:00-22:30",
                    "metadata": {"file_name": "0.开馆时间.md", "doc_title": "开馆时间"},
                }
            },
            "n3": {
                "__data__": {
                    "id_": "n3",
                    "text": "借阅规则说明",
                    "metadata": {"file_name": "0.借阅规则.md", "doc_title": "借阅规则"},
                }
            },
        }
    }
    (index_dir / "docstore.json").write_text(json.dumps(docstore, ensure_ascii=False), encoding="utf-8")
    if include_vector_store:
        (index_dir / "default__vector_store.json").write_text("{}", encoding="utf-8")


class SanitizeEndpointUrlTest(unittest.TestCase):
    def test_strips_userinfo_query_and_fragment(self) -> None:
        self.assertEqual(
            sanitize_endpoint_url("https://user:pass@api.example.com:8443/v1/models?api_key=sk-123#frag"),
            "https://api.example.com:8443/v1/models",
        )
        self.assertEqual(
            sanitize_endpoint_url("HTTP://API.WEIXIN.QQ.COM/cgi-bin/token?secret=topsecret"),
            "http://api.weixin.qq.com/cgi-bin/token",
        )
        self.assertEqual(sanitize_endpoint_url("not-a-url"), "")
        self.assertEqual(sanitize_endpoint_url("ftp://example.com/file"), "")
        self.assertEqual(sanitize_endpoint_url("https://bad host/v1"), "")

    def test_constants_and_specs(self) -> None:
        self.assertEqual(DEFAULT_MONITOR_INTERVAL_SECONDS, 300.0)
        self.assertEqual(DEFAULT_MONITOR_RETENTION_DAYS, 14)
        self.assertEqual(DEFAULT_PROBE_TIMEOUT_SECONDS, 6.0)
        self.assertEqual(DEFAULT_DEEP_PROBE_TIMEOUT_SECONDS, 12.0)
        self.assertEqual(len(BUILTIN_SERVICE_KEYS), 8)
        self.assertEqual(AI_DEEP_SERVICE_KEYS, ("decision_api", "rag_llm_api", "rag_embedding_api"))
        spec = ServiceSpec(key="x", name="X", group="external_api", description="desc", supports_deep=True)
        self.assertTrue(spec.supports_deep)


class ServiceMonitorProbesTest(unittest.IsolatedAsyncioTestCase):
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

    async def test_rag_index_docstore_reuses_counts_until_replaced_or_modified(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            index_dir = Path(tmpdir)
            path = index_dir / "docstore.json"
            vector_path = index_dir / "default__vector_store.json"
            vector_path.write_text("{}", encoding="utf-8")

            def write_docstore(target: Path, count: int) -> None:
                payload = {
                    "docstore/data": {str(i): {} for i in range(count)},
                    "docstore/ref_doc_info": {str(i): {} for i in range(count)},
                }
                target.write_text(json.dumps(payload).ljust(128), encoding="utf-8")

            write_docstore(path, 1)
            original = path.stat()
            store = SupportStore(index_dir / "support.db", merge_enabled=True)
            self.addCleanup(store.close)
            monitor = ServiceMonitor(store, env={}, index_dir=index_dir)

            with patch("support_backend.monitor.json", wraps=json) as parser:
                first = await monitor.probe_one("rag_index")
                repeat = await monitor.probe_one("rag_index")
                self.assertEqual((first["status"], repeat["status"]), ("ok", "ok"))
                self.assertEqual(repeat["detail"], first["detail"])
                parser.load.assert_called_once()

                vector_path.write_text("", encoding="utf-8")
                result = await monitor.probe_one("rag_index")
                self.assertEqual(result["error_code"], "vector_store_missing")
                parser.load.assert_called_once()
                vector_path.write_text("{}", encoding="utf-8")

                replacement = index_dir / "replacement.json"
                write_docstore(replacement, 2)
                os.utime(replacement, ns=(original.st_atime_ns, original.st_mtime_ns))
                replacement.replace(path)
                result = await monitor.probe_one("rag_index")
                self.assertEqual(result["status"], "ok")
                self.assertEqual((result["detail"]["doc_count"], result["detail"]["chunk_count"]), (2, 2))

                write_docstore(path, 3)
                os.utime(path, ns=(original.st_atime_ns, original.st_mtime_ns))
                result = await monitor.probe_one("rag_index")
                self.assertEqual(result["status"], "ok")
                self.assertEqual((result["detail"]["doc_count"], result["detail"]["chunk_count"]), (3, 3))
                self.assertEqual(parser.load.call_count, 3)

    async def test_rag_index_docstore_reports_errors_after_caching_counts(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            index_dir = Path(tmpdir)
            _write_sample_index(index_dir)
            path = index_dir / "docstore.json"
            store = SupportStore(index_dir / "support.db", merge_enabled=True)
            self.addCleanup(store.close)
            monitor = ServiceMonitor(store, env={}, index_dir=index_dir)

            async def assert_down(code: str, summary: str, *, exists: bool = True) -> None:
                result = await monitor.probe_one("rag_index")
                self.assertEqual((result["status"], result["error_code"], result["summary"]), ("down", code, summary))
                self.assertEqual(result["detail"]["docstore_exists"], exists)
                self.assertEqual((result["detail"]["doc_count"], result["detail"]["chunk_count"]), (0, 0))

            original_open = Path.open

            def deny_docstore_open(target: Path, *args: Any, **kwargs: Any) -> Any:
                if target == path:
                    raise PermissionError(target)
                return original_open(target, *args, **kwargs)

            parse_error = "docstore.json 解析失败或文件损坏"
            self.assertEqual((await monitor.probe_one("rag_index"))["status"], "ok")
            with patch.object(Path, "open", autospec=True, side_effect=deny_docstore_open):
                await assert_down("docstore_corrupt", parse_error)
            self.assertEqual((await monitor.probe_one("rag_index"))["status"], "ok")

            path.write_text("{", encoding="utf-8")
            await assert_down("docstore_corrupt", parse_error)
            path.write_text('{"docstore/data":[]}', encoding="utf-8")
            await assert_down("docstore_corrupt", "docstore.json 缺少有效的 docstore/data 结构")
            path.unlink()
            await assert_down("docstore_missing", "索引目录缺少 docstore.json", exists=False)

            _write_sample_index(index_dir)
            replacement = index_dir / "replacement.json"
            replacement.write_text('{"docstore/data":{"n1":{}}}', encoding="utf-8")

            def replace_during_read(docstore: Any) -> Any:
                payload = json.load(docstore)
                replacement.replace(path)
                return payload

            with patch("support_backend.monitor.json", wraps=json) as parser:
                parser.load.side_effect = replace_during_read
                await assert_down("docstore_corrupt", parse_error)
            result = await monitor.probe_one("rag_index")
            self.assertEqual(result["status"], "ok")
            self.assertEqual(result["detail"]["chunk_count"], 1)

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
