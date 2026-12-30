"""End-to-end HTTP route, RBAC, CSRF, and CSP tests for /dashboard/admin/monitor."""

from __future__ import annotations

import base64
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from fastapi import FastAPI

from frontend.dashboard_scripts import _THEME_SWITCH_SCRIPT
from support_backend.dashboard import create_dashboard_router
from frontend.dashboard_monitor import MONITOR_SCRIPT
from support_backend.db import SupportStore
from support_backend.decision_client import DecisionAnswer
from support_backend.monitor import HttpProbeResponse, ServiceMonitor
from support_backend.pipeline import SupportPipeline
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
        response_start = {}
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

        import asyncio

        asyncio.run(self.application(scope, receive, send))
        return response_start["status"], response_start["headers"], bytes(response_body)


class DashboardMonitorRoutesTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmpdir.name)
        self.store = SupportStore(self.tmp / "support.db")
        self.pipeline = SupportPipeline(self.store, auto_reply_enabled=False)
        self.index_dir = self.tmp / "index_v2"
        self.index_dir.mkdir(parents=True, exist_ok=True)
        (self.index_dir / "docstore.json").write_text(
            json.dumps({"docstore/data": {"n1": {"__data__": {"text": "示例文档"}}}}),
            encoding="utf-8",
        )
        (self.index_dir / "default__vector_store.json").write_text("{}", encoding="utf-8")

        self.secret_llm_key = "sk-super-secret-llm-token-999"
        self.secret_wx = "wx-super-secret-appsecret-888"
        self.env = {
            "WECHAT_APP_ID": "wx123456",
            "WECHAT_APP_SECRET": self.secret_wx,
            "SUPPORT_DECISION_BASE_URL": "https://decision.example.test/v1",
            "SUPPORT_DECISION_API_KEY": "sk-decision-secret-777",
            "SUPPORT_DECISION_MODEL": "decision-model-preview",
            "RAG_LLM_API_BASE": "https://llm.example.test/v1",
            "RAG_LLM_API_KEY": self.secret_llm_key,
            "RAG_LLM_MODEL": "deepseek-chat",
            "RAG_EMBEDDING_API_BASE": "https://embed.example.test/v1",
            "RAG_EMBEDDING_API_KEY": "sk-embed-secret-666",
            "RAG_EMBEDDING_MODEL": "text-embedding-v3",
            "WECHAT_CLOUD_HOSTING_URL": "https://cloud.example.test",
        }
        self.fail_cloud = False

        def fake_http(
            method: str,
            url: str,
            *,
            headers: dict[str, str] | None = None,
            json_body: object | None = None,
            timeout: float = 5.0,
        ):
            if "api.weixin.qq.com/cgi-bin/get_api_domain_ip" in url:
                return HttpProbeResponse(200, json.dumps({"ip_list": ["1.2.3.4"]}).encode("utf-8"), latency_ms=85)
            if "decision.example.test/v1/models" in url:
                return HttpProbeResponse(
                    200,
                    json.dumps({"data": [{"id": "decision-model-preview"}]}).encode("utf-8"),
                    latency_ms=140,
                )
            if "llm.example.test/v1/models" in url:
                return HttpProbeResponse(
                    200,
                    json.dumps({"data": [{"id": "deepseek-chat"}]}).encode("utf-8"),
                    latency_ms=190,
                )
            if "llm.example.test/v1/chat/completions" in url:
                return HttpProbeResponse(
                    200,
                    json.dumps({"choices": [{"message": {"content": "pong"}}]}).encode("utf-8"),
                    latency_ms=420,
                )
            if "embed.example.test/v1/models" in url:
                return HttpProbeResponse(
                    200,
                    json.dumps({"data": [{"id": "text-embedding-v3"}]}).encode("utf-8"),
                    latency_ms=155,
                )
            if "embed.example.test/v1/embeddings" in url:
                return HttpProbeResponse(
                    200,
                    json.dumps({"data": [{"embedding": [0.1, 0.2, 0.3, 0.4]}]}).encode("utf-8"),
                    latency_ms=280,
                )
            if "cloud.example.test/healthz" in url:
                if self.fail_cloud:
                    return HttpProbeResponse(503, b"unavailable", latency_ms=310)
                return HttpProbeResponse(200, b"ok", latency_ms=75)
            return HttpProbeResponse(404, b"not found", latency_ms=50)

        def fake_decision_probe(*, base_url: str, api_key: str, model: str, state: str, questions: dict, timeout_seconds: float):
            return ({"route": DecisionAnswer(choice="ok", confidence=0.98)}, 260)

        responder = SimpleNamespace(
            knowledge_responder=SimpleNamespace(index_dir=self.index_dir),
            preset_catalog=SimpleNamespace(presets=[1, 2, 3]),
        )
        self.monitor = ServiceMonitor(
            self.store,
            env=self.env,
            pipeline=None,  # simulate pipeline not running scheduler in sync unit test
            responder=responder,
            index_dir=self.index_dir,
            wechat_token_getter=lambda force_refresh=False: "cached-token-secret",
            enabled=False,
            http_request_fn=fake_http,
            decision_probe_fn=fake_decision_probe,
        )

        self.app = FastAPI()
        self.app.state.support_pipeline = self.pipeline
        self.app.state.support_responder = responder
        self.app.state.service_monitor = self.monitor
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

    def tearDown(self) -> None:
        self.store.close()
        self._tmpdir.cleanup()

    def test_auth_rbac_http_guard_and_csp(self) -> None:
        # Plain HTTP rejected
        status, _, _ = self.client.https_request(
            "GET", "/dashboard/admin/monitor", headers=self.admin_headers, scheme="http"
        )
        self.assertEqual(status, 404)

        # Unauthenticated rejected
        status, _, _ = self.client.https_request("GET", "/dashboard/admin/monitor")
        self.assertEqual(status, 401)

        # Librarian can view monitor page & status (read-only: no probe buttons, POST probe still 403)
        status, _, lib_mon_body = self.client.https_request(
            "GET", "/dashboard/admin/monitor", headers=self.lib_headers
        )
        self.assertEqual(status, 200)
        lib_mon_html = lib_mon_body.decode("utf-8")
        self.assertIn("API 与服务运行监控", lib_mon_html)
        self.assertNotIn('action="/dashboard/admin/monitor/probe"', lib_mon_html)
        status, _, _ = self.client.https_request(
            "GET", "/dashboard/admin/monitor/status", headers=self.lib_headers
        )
        self.assertEqual(status, 200)
        status, _, _ = self.client.https_request(
            "POST",
            "/dashboard/admin/monitor/probe",
            body=b"service_key=all&mode=light",
            headers={
                **self.lib_headers,
                "Origin": _PUBLIC_ORIGIN,
                "Sec-Fetch-Site": "same-origin",
                "Content-Type": "application/x-www-form-urlencoded",
            },
        )
        self.assertEqual(status, 403)

        # Admin gets 200 with strict SHA-256 CSP and probe actions
        status, headers, body = self.client.https_request(
            "GET", "/dashboard/admin/monitor", headers=self.admin_headers
        )
        self.assertEqual(status, 200)
        html_text = body.decode("utf-8")
        self.assertIn("API 与服务运行监控", html_text)
        self.assertIn('action="/dashboard/admin/monitor/probe"', html_text)
        self.assertIn("/dashboard/admin/monitor", html_text)
        self.assertIn("服务监控", html_text)
        theme_sha = base64.b64encode(
            hashlib.sha256(_THEME_SWITCH_SCRIPT.encode("utf-8")).digest()
        ).decode("ascii")
        mon_sha = base64.b64encode(
            hashlib.sha256(MONITOR_SCRIPT.encode("utf-8")).digest()
        ).decode("ascii")
        csp = headers.get("content-security-policy", "")
        self.assertIn(f"'sha256-{theme_sha}'", csp)
        self.assertIn(f"'sha256-{mon_sha}'", csp)

        # Librarian workbench displays monitor nav link
        status, _, lib_body = self.client.https_request(
            "GET", "/dashboard/librarian", headers=self.lib_headers
        )
        self.assertEqual(status, 200)
        self.assertIn("/dashboard/admin/monitor", lib_body.decode("utf-8"))

    def test_probe_post_csrf_all_ai_single_and_status_json(self) -> None:
        # Missing origin -> CSRF 403
        status, _, _ = self.client.https_request(
            "POST",
            "/dashboard/admin/monitor/probe",
            body=b"service_key=all&mode=light",
            headers={**self.admin_headers, "Content-Type": "application/x-www-form-urlencoded"},
        )
        self.assertEqual(status, 403)

        # Probe all (light) with valid Origin
        post_headers = {
            **self.admin_headers,
            "Origin": _PUBLIC_ORIGIN,
            "Sec-Fetch-Site": "same-origin",
            "Content-Type": "application/x-www-form-urlencoded",
        }
        status, headers, _ = self.client.https_request(
            "POST",
            "/dashboard/admin/monitor/probe",
            body=b"service_key=all&mode=light",
            headers=post_headers,
        )
        self.assertEqual(status, 303)
        self.assertIn("result=probed-all", headers["location"])

        # Probe AI deep subset
        status, headers, _ = self.client.https_request(
            "POST",
            "/dashboard/admin/monitor/probe",
            body=b"service_key=ai_all&mode=deep",
            headers=post_headers,
        )
        self.assertEqual(status, 303)
        self.assertIn("result=probed-ai", headers["location"])

        # Probe single service with simulated failure -> probed-warn
        self.fail_cloud = True
        status, headers, _ = self.client.https_request(
            "POST",
            "/dashboard/admin/monitor/probe",
            body=b"service_key=cloud_hosting&mode=light",
            headers=post_headers,
        )
        self.assertEqual(status, 303)
        self.assertIn("result=probed-warn", headers["location"])
        self.assertIn("service=cloud_hosting", headers["location"])

        # Unknown service key rejected cleanly
        status, headers, _ = self.client.https_request(
            "POST",
            "/dashboard/admin/monitor/probe",
            body=b"service_key=http://169.254.169.254&mode=light",
            headers=post_headers,
        )
        self.assertEqual(status, 303)
        self.assertIn("result=invalid-service", headers["location"])

        # JSON status endpoint reflects results without leaking secrets
        status, _, raw_json = self.client.https_request(
            "GET", "/dashboard/admin/monitor/status", headers=self.admin_headers
        )
        self.assertEqual(status, 200)
        text_json = raw_json.decode("utf-8")
        self.assertNotIn(self.secret_llm_key, text_json)
        self.assertNotIn(self.secret_wx, text_json)
        self.assertNotIn("cached-token-secret", text_json)
        data = json.loads(text_json)
        self.assertEqual(data["overall_status"], "down")
        self.assertEqual(len(data["services"]), 8)
        by_key = {s["key"]: s for s in data["services"]}
        self.assertEqual(by_key["rag_llm_api"]["latest"]["probe_mode"], "deep")
        self.assertEqual(by_key["rag_embedding_api"]["latest"]["detail"].get("dimensions"), 4)
        self.assertEqual(by_key["cloud_hosting"]["latest"]["status"], "down")

        # Rendered page shows banner, notice, and zero secrets
        status, _, body = self.client.https_request(
            "GET",
            "/dashboard/admin/monitor",
            query="result=probed-warn&service=cloud_hosting&mode=light",
            headers=self.admin_headers,
        )
        self.assertEqual(status, 200)
        html_text = body.decode("utf-8")
        self.assertNotIn(self.secret_llm_key, html_text)
        self.assertNotIn(self.secret_wx, html_text)
        self.assertIn("微信云托管转发服务", html_text)
        self.assertIn("420 ms", html_text)

    def test_lazy_monitor_init_without_preconfigured_app_state(self) -> None:
        from support_backend.model_config import ModelRegistry

        reg = ModelRegistry(self.tmp / "lazy_models.json", env={})
        responder = SimpleNamespace(
            corpus_dir=self.tmp / "corpus",
            dynamic_corpus_dir=self.tmp / "dyn_corpus",
            dynamic_presets_dir=self.tmp / "dyn_presets",
            runtime_index_dir=self.tmp / "rt_index",
            knowledge_responder=SimpleNamespace(index_dir=self.index_dir),
            preset_catalog=SimpleNamespace(presets=[]),
        )
        lazy_app = FastAPI()
        lazy_app.state.support_pipeline = self.pipeline
        lazy_app.state.support_responder = responder
        lazy_app.state.model_registry = reg
        # Deliberately omit lazy_app.state.service_monitor to test lazy init path.
        lazy_app.include_router(
            create_dashboard_router(
                public_origin=_PUBLIC_ORIGIN,
                admin_password="admin-pass-strong-123",
                librarian_password="lib-pass-strong-456",
            )
        )
        lazy_client = _HttpsASGIClient(lazy_app)

        status, _, body = lazy_client.https_request(
            "GET", "/dashboard/admin/monitor", headers=self.admin_headers
        )
        self.assertEqual(status, 200)
        self.assertIn("API 与服务运行监控", body.decode("utf-8"))

        created_monitor = getattr(lazy_app.state, "service_monitor", None)
        self.assertIsInstance(created_monitor, ServiceMonitor)
        self.assertIs(created_monitor.pipeline, self.pipeline)
        self.assertIs(created_monitor.model_registry, reg)
        self.assertEqual(created_monitor.index_dir, self.index_dir)

        st_code, _, raw_json = lazy_client.https_request(
            "GET", "/dashboard/admin/monitor/status", headers=self.admin_headers
        )
        self.assertEqual(st_code, 200)
        payload = json.loads(raw_json.decode("utf-8"))
        self.assertEqual(len(payload["services"]), 8)


if __name__ == "__main__":
    unittest.main()
