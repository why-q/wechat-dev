from __future__ import annotations

import asyncio
import base64
from html.parser import HTMLParser
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from urllib.parse import urlencode, urlsplit
from fastapi import FastAPI
from support_backend import SupportPipeline, SupportStore
from support_backend.auth import PERM_DRAFT_PRESET, PERM_VIEW_WORKBENCH
from support_backend.dashboard import create_dashboard_router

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
        header_pairs = [
            (key.decode("latin-1").lower(), value.decode("latin-1"))
            for key, value in response_start.get("headers", [])
        ]
        response_headers = {k: v for k, v in header_pairs}
        set_cookies = [v for k, v in header_pairs if k == "set-cookie"]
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

def _extract_visible_text(html_doc: str) -> str:
    class _Parser(HTMLParser):
        def __init__(self) -> None:
            super().__init__()
            self._skip = 0
            self.parts: list[str] = []

        def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
            if tag.lower() in ("script", "style"):
                self._skip += 1
                return
            if self._skip == 0:
                for key, val in attrs:
                    if key.lower() in ("title", "placeholder", "aria-label") and val:
                        self.parts.append(val)

        def handle_endtag(self, tag: str) -> None:
            if tag.lower() in ("script", "style") and self._skip > 0:
                self._skip -= 1

        def handle_data(self, data: str) -> None:
            if self._skip == 0 and data.strip():
                self.parts.append(data)

    parser = _Parser()
    parser.feed(html_doc)
    return "\n".join(parser.parts)

def _extract_cookie_pairs(set_cookies: list[str]) -> dict[str, str]:
    pairs: dict[str, str] = {}
    for raw in set_cookies:
        first = raw.split(";", 1)[0].strip()
        if "=" in first:
            k, v = first.split("=", 1)
            pairs[k.strip()] = v.strip()
    return pairs

class _AnnouncementsRoutesTestsSupport(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "support.sqlite"
        self.store = SupportStore(self.db_path)
        self.store.create_dashboard_user(
            username="lib_alice",
            password="alice-password",
            display_name="张馆员",
            role="librarian",
            permissions=(PERM_VIEW_WORKBENCH,),
            is_active=True,
        )
        self.store.create_dashboard_user(
            username="lib_draft",
            password="draft-password",
            display_name="李编目",
            role="librarian",
            permissions=(PERM_DRAFT_PRESET,),
            is_active=True,
        )
        self.store.create_dashboard_user(
            username="admin_two",
            password="admin2-password",
            display_name="王主任",
            role="admin",
            is_active=True,
        )
        self.pipeline = SupportPipeline(self.store)
        app = FastAPI()
        app.state.support_pipeline = self.pipeline
        app.include_router(
            create_dashboard_router(
                admin_password="admin-password",
                librarian_password="lib-password",
                public_origin="https://dashboard.example",
            )
        )
        self.client = _ASGIClient(app)
        self.admin_headers = {"Authorization": _basic_auth("admin", "admin-password")}
        self.admin2_headers = {"Authorization": _basic_auth("admin_two", "admin2-password")}
        self.lib_headers = {"Authorization": _basic_auth("lib_alice", "alice-password")}
        self.draft_lib_headers = {"Authorization": _basic_auth("lib_draft", "draft-password")}

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def _post_form(
        self,
        path: str,
        fields: dict[str, str],
        *,
        auth_headers: dict[str, str] | None = None,
        origin: str | None = "https://dashboard.example",
    ) -> SimpleNamespace:
        headers = {
            **(auth_headers or {}),
            "Content-Type": "application/x-www-form-urlencoded",
        }
        if origin is not None:
            headers["Origin"] = origin
        return self.client.request(
            "POST",
            path,
            body=urlencode(fields).encode("utf-8"),
            headers=headers,
        )
