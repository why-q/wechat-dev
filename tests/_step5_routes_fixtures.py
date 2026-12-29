from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlencode, urlsplit
from fastapi import FastAPI
from support_backend import PresetCatalog, SupportPipeline, SupportResponder, SupportStore
from support_backend.dashboard import create_dashboard_router

try:
    from tests.test_dashboard_rag import _editor_revision
except ImportError:
    from test_dashboard_rag import _editor_revision

class _CookieASGIClient:
    def __init__(self, app: FastAPI):
        self.app = app

    def request(
        self,
        method: str,
        target: str,
        *,
        body: bytes = b"",
        headers: dict[str, str] | None = None,
        scheme: str = "https",
        client_ip: str = "127.0.0.1",
    ) -> SimpleNamespace:
        parsed = urlsplit(target)
        path = parsed.path or "/"
        raw_headers = [(b"host", b"dashboard.example")]
        raw_headers.extend(
            (name.lower().encode("ascii"), value.encode("utf-8"))
            for name, value in (headers or {}).items()
        )
        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "method": method,
            "scheme": scheme,
            "path": path,
            "raw_path": path.encode("ascii"),
            "query_string": parsed.query.encode("ascii"),
            "root_path": "",
            "headers": raw_headers,
            "client": (client_ip, 12345),
            "server": ("dashboard.example", 443 if scheme == "https" else 80),
            "state": {},
        }
        response_start: dict[str, object] = {}
        response_body = bytearray()
        delivered = False

        async def receive():
            nonlocal delivered
            if not delivered:
                delivered = True
                return {"type": "http.request", "body": body, "more_body": False}
            return {"type": "http.disconnect"}

        async def send(message):
            if message["type"] == "http.response.start":
                response_start.update(message)
            elif message["type"] == "http.response.body":
                response_body.extend(message.get("body", b""))

        asyncio.run(self.app(scope, receive, send))
        raw_hdrs = response_start.get("headers", [])
        response_headers: dict[str, str] = {}
        set_cookies: list[str] = []
        for k, v in raw_hdrs:
            key = k.decode("latin-1").lower()
            val = v.decode("latin-1")
            if key == "set-cookie":
                set_cookies.append(val)
            response_headers[key] = val
        return SimpleNamespace(
            status_code=response_start["status"],
            headers=response_headers,
            set_cookies=set_cookies,
            text=response_body.decode("utf-8"),
        )

def _extract_cookie(set_cookies: list[str], name: str) -> str:
    prefix = f"{name}="
    for raw in set_cookies:
        if raw.startswith(prefix):
            return raw.split(";", 1)[0]
    return ""

class _Step5EndToEndRouteTestsSupport(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name)
        self.static_corpus = self.root / "static_corpus"
        self.dynamic_presets = self.root / "dynamic_presets"
        self.static_corpus.mkdir()
        (self.static_corpus / "1. 开馆时间.md").write_text(
            '---\nid: "preset_hours"\ntitle: "开馆时间"\naliases:\n  - "开馆时间"\napplicability: "查询开馆时间。"\n---\n每日 08:00-22:30 开放。\n',
            encoding="utf-8",
        )

        self.now = [1_800_000_000.0]
        self.store = SupportStore(self.root / "support.db", clock=lambda: self.now[0])
        self.sent_messages: list[tuple[str, str]] = []
        self.send_should_fail = False

        def fake_send(to_user: str, content: str) -> dict[str, object]:
            if self.send_should_fail:
                return {"ok": False, "errcode": 45015, "errmsg": "response time out", "duration_ms": 12}
            self.sent_messages.append((to_user, content))
            return {"ok": True, "errcode": 0, "errmsg": "ok", "duration_ms": 15}

        self.catalog = PresetCatalog.from_corpus_dirs(self.static_corpus, self.dynamic_presets)
        self.responder = SupportResponder(
            store=self.store,
            preset_catalog=self.catalog,
            corpus_dir=self.static_corpus,
            dynamic_presets_dir=self.dynamic_presets,
        )
        self.pipeline = SupportPipeline(
            self.store,
            send_text_fn=fake_send,
            auto_reply_enabled=False,  # Ensure staff direct reply bypasses auto-reply flag
        )

        self.ai_audit_pass = True

        def fake_generator(sys_p: str, user_p: str) -> dict[str, object]:
            return {
                "should_create_draft": True,
                "mode": "create",
                "target_preset_id": "",
                "preset_id": "preset_silent_pod",
                "title": "静音舱预约",
                "aliases": ["静音舱", "静音舱怎么预约"],
                "applicability": "适用于读者咨询图书馆静音舱预约规则与使用时长，不适用于设备故障报修。",
                "body": "静音舱可通过图书馆预约系统提前 1 天预约，每次最长使用 2 小时。",
                "note": "已脱敏整理为通用静音舱预约规范。",
            }

        def fake_auditor(sys_p: str, user_p: str) -> dict[str, object]:
            if not self.ai_audit_pass:
                return {
                    "passed": False,
                    "reasons": ["该内容与已有模板范畴重合，建议并入。"],
                    "suggestion": "请将模式改为并入现有模板。",
                    "suggested_mode": "merge",
                    "suggested_target_id": "preset_hours",
                }
            return {
                "passed": True,
                "reasons": [],
                "suggestion": "",
                "suggested_mode": "",
                "suggested_target_id": "",
            }

        self.app = FastAPI()
        self.app.include_router(
            create_dashboard_router(
                admin_password="admin-secret-password",
                librarian_password="",
                public_origin="https://dashboard.example",
                preset_generator_llm_fn=fake_generator,
                preset_auditor_llm_fn=fake_auditor,
            )
        )
        self.app.state.support_pipeline = self.pipeline
        self.app.state.support_responder = self.responder
        self.client = _CookieASGIClient(self.app)
        self.same_origin = {
            "content-type": "application/x-www-form-urlencoded",
            "origin": "https://dashboard.example",
            "sec-fetch-site": "same-origin",
        }

    def tearDown(self):
        self.store.close()
        self.tempdir.cleanup()

    def _login(self, username: str, password: str) -> str:
        resp = self.client.request(
            "POST",
            "/dashboard/login",
            body=urlencode({"username": username, "password": password}).encode(),
            headers=self.same_origin,
        )
        self.assertEqual(resp.status_code, 303)
        cookie = _extract_cookie(resp.set_cookies, "library_dashboard_session")
        self.assertTrue(cookie)
        return cookie
