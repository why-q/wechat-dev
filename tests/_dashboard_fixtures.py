from __future__ import annotations

import asyncio
import base64
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit
from fastapi import FastAPI
from support_backend import SupportPipeline, SupportStore
from support_backend.dashboard import create_dashboard_router
from support_backend.filters import FilterDecision

class _ASGIClient:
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
    ) -> SimpleNamespace:
        parsed = urlsplit(target)
        path = parsed.path or "/"
        provided = {name.lower(): value for name, value in (headers or {}).items()}
        raw_headers = []
        if "host" not in provided:
            raw_headers.append((b"host", b"dashboard.example"))
        raw_headers.extend(
            (name.encode("ascii"), value.encode("utf-8"))
            for name, value in provided.items()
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
            "client": ("127.0.0.1", 12345),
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
        response_headers: dict[str, str] = {}
        set_cookies: list[str] = []
        for key, value in response_start.get("headers", []):
            k = key.decode("latin-1").lower()
            v = value.decode("latin-1")
            if k == "set-cookie":
                set_cookies.append(v)
            response_headers[k] = v
        return SimpleNamespace(
            status_code=response_start["status"],
            headers=response_headers,
            set_cookies=set_cookies,
            text=response_body.decode("utf-8", errors="replace"),
            content=bytes(response_body),
        )

def _basic_auth(username: str, password: str) -> str:
    encoded = base64.b64encode(f"{username}:{password}".encode("utf-8")).decode("ascii")
    return f"Basic {encoded}"

class _DashboardRouteTestsSupport(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.store = SupportStore(Path(self.tempdir.name) / "support.sqlite")
        self.store.create_dashboard_user(
            username="librarian", password="librarian-test-password", department="circulation"
        )
        self.pipeline = SupportPipeline(self.store)
        self.app = FastAPI()
        self.app.include_router(
            create_dashboard_router(
                admin_password="admin-test-password",
                librarian_password="librarian-test-password",
                public_origin="https://dashboard.example",
            )
        )
        self.app.state.support_pipeline = self.pipeline
        self.client = _ASGIClient(self.app)
        for index in range(51):
            content = "Reader 50 <script>alert(1)</script>" if index == 50 else f"Reader {index} question"
            self.store.ingest_event(
                {
                    "to_user": "official-account",
                    "from_user": f"reader-{index}",
                    "msg_type": "text",
                    "msg_id": f"message-{index}",
                    "content": content,
                },
                FilterDecision(category="question", reason="test", normalized_text=content),
            )
        self.store.record_outbound_reply(
            account_id="official-account",
            reader_id="reader-0",
            trigger_kind="question",
            trigger_ref_id=1,
            content="sample shadow reply",
            delivery_mode="shadow",
            status="shadow",
        )
        self.store.record_outbound_reply(
            account_id="official-account",
            reader_id="reader-1",
            trigger_kind="question",
            trigger_ref_id=2,
            content="sample sent reply",
            delivery_mode="direct_https",
            status="sent",
        )

    def tearDown(self):
        self.store.close()
        self.tempdir.cleanup()

    def _request_headers(self, role: str, password: str) -> dict[str, str]:
        return {"authorization": _basic_auth(role, password)}
