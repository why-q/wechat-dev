from __future__ import annotations

import asyncio
import base64
from html import unescape
from pathlib import Path
import re
import tempfile
from types import SimpleNamespace
import unittest
from urllib.parse import urlencode, urlsplit
from fastapi import FastAPI
from support_backend import SupportPipeline, SupportStore
from support_backend.dashboard import create_dashboard_router
from support_backend.filters import classify_message
from support_backend.schema import IngestResult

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
        for key, value in response_start.get("headers", []):
            response_headers[key.decode("latin-1").lower()] = value.decode("latin-1")
        return SimpleNamespace(
            status_code=response_start["status"],
            headers=response_headers,
            text=response_body.decode("utf-8", errors="replace"),
        )

def _basic_auth(username: str, password: str) -> dict[str, str]:
    token = base64.b64encode(f"{username}:{password}".encode("utf-8")).decode("ascii")
    return {"authorization": f"Basic {token}"}

class _IgnoreDashboardRouteTestsSupport(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name)
        self.now = 1_800_000_000.0
        self.store = SupportStore(self.root / "routes.db", clock=lambda: self.now)
        self.store.create_dashboard_user(
            username="librarian", password="librarian-test-password", department="circulation"
        )
        self.pipeline = SupportPipeline(self.store)
        self.app = FastAPI()
        self.app.state.support_pipeline = self.pipeline
        self.app.include_router(
            create_dashboard_router(
                admin_password="admin-test-password",
                librarian_password="librarian-test-password",
                public_origin="https://dashboard.example",
            )
        )
        self.client = _ASGIClient(self.app)
        self.csrf_headers = {
            "content-type": "application/x-www-form-urlencoded",
            "origin": "https://dashboard.example",
            "sec-fetch-site": "same-origin",
        }
        self.lib_headers = {**self.csrf_headers, **_basic_auth("librarian", "librarian-test-password")}

    def tearDown(self) -> None:
        self.store.close()
        self.tempdir.cleanup()

    def _ingest_emergency(self, reader_id: str) -> tuple[int, int]:
        content = "我被反锁在三楼了"
        ing = self.store.ingest_event(
            {
                "transport": "cloud",
                "to_user": "gh_lib",
                "from_user": reader_id,
                "msg_type": "text",
                "msg_id": reader_id,
                "content": content,
            },
            classify_message("text", content),
        )
        assert ing.staff_case_id is not None
        return ing.staff_case_id, ing.seq

    def _get_action_form(self, path: str, *, view: str = "inbox") -> str:
        page = self.client.request("GET", f"/dashboard/librarian?view={view}", headers=self.lib_headers)
        self.assertEqual(page.status_code, 200)
        form = re.search(rf'<form\b[^>]*action="{re.escape(path)}"[^>]*>(.*?)</form>', page.text, re.DOTALL)
        self.assertIsNotNone(form, path)
        return form.group(1)

    def _ignore_version(self, form: str) -> str:
        return self._version_fields("cases", form)["ignore_version"]

    def _version_fields(self, view: str, form: str) -> dict[str, str]:
        field = "session_version" if view == "inbox" else "ignore_version"
        if view == "inbox":
            for legacy_field in ("ignore_version", "batch_seqs", "history_single"):
                self.assertNotIn(f'name="{legacy_field}"', form)
        match = re.search(rf'<input type="hidden" name="{field}" value="([^"]+)"', form)
        self.assertIsNotNone(match, f"missing {field} in GET form")
        return {field: unescape(match.group(1))}

    def _submit_ignore(self, path: str, view: str, result: str, **fields: str) -> None:
        response = self.client.request(
            "POST", path, body=urlencode({"view": view, **fields}).encode(), headers=self.lib_headers,
        )
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["location"], f"/dashboard/librarian?view={view}&result={result}")

    def _get_emergency_ignore_forms(self, case_id: int, seq: int) -> dict[str, tuple[str, dict[str, str]]]:
        forms = {}
        for view, target in (("cases", case_id), ("inbox", seq)):
            path = f"/dashboard/librarian/{view}/{target}/ignore"
            forms[view] = (path, self._version_fields(view, self._get_action_form(path, view=view)))
        return forms

    def _assert_ignore_forms_stale(self, forms: dict[str, tuple[str, dict[str, str]]]) -> None:
        for view, (path, version) in forms.items():
            self._submit_ignore(path, view, "ignore-stale", confirm="yes", **version)

    def _ingest_preview_text(
        self, reader_id: str, msg_id: str, text: str, *, account_id: str = "gh_lib",
    ) -> IngestResult:
        return self.store.ingest_event(
            {
                "transport": "cloud", "to_user": account_id, "from_user": reader_id,
                "msg_type": "text", "msg_id": msg_id, "content": text,
            },
            classify_message("text", text),
        )
