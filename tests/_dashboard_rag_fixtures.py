from __future__ import annotations

import base64
import json
import re
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from fastapi import FastAPI
from support_backend.dashboard import create_dashboard_router
from support_backend.db import SupportStore
from support_backend.pipeline import SupportPipeline
from support_backend.presets import PresetCatalog

try:
    from tests.test_app import _ASGIClient
except ImportError:
    from test_app import _ASGIClient

_PUBLIC_ORIGIN = "https://dashboard.example.test"

def _basic_header(username: str, password: str) -> str:
    encoded = base64.b64encode(f"{username}:{password}".encode("utf-8")).decode("ascii")
    return f"Basic {encoded}"

def _editor_revision(html_text: str) -> str:
    found = re.search(r'name="revision" value="([^"]+)"', html_text)
    return found[1] if found else ""

def _multipart_body(
    fields: dict[str, str],
    files: list[tuple[str, str, bytes]],
    *,
    boundary: str = "----RagUploadBoundary7MA4YWxkTrZu0gW",
) -> tuple[bytes, str]:
    chunks: list[bytes] = []
    for key, val in fields.items():
        chunks.append(
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{key}"\r\n\r\n'
            f"{val}\r\n".encode("utf-8")
        )
    for field_name, filename, content in files:
        chunks.append(
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{field_name}"; filename="{filename}"\r\n'
            "Content-Type: text/markdown; charset=utf-8\r\n\r\n".encode("utf-8")
            + content
            + b"\r\n"
        )
    chunks.append(f"--{boundary}--\r\n".encode("utf-8"))
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"

class _HttpsASGIClient(_ASGIClient):
    def https_request(
        self,
        method: str,
        path: str,
        *,
        query: str = "",
        body: bytes = b"",
        headers: dict[str, str] | None = None,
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
            "scheme": "https",
            "path": path,
            "raw_path": path.encode("ascii"),
            "query_string": query.encode("ascii"),
            "root_path": "",
            "headers": req_headers,
            "client": ("127.0.0.1", 12345),
            "server": ("dashboard.example.test", 443),
            "state": {},
        }

        async def receive():
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": body, "more_body": False}
            return {"type": "http.disconnect"}

        async def send(message):
            if message["type"] == "http.response.start":
                response_start.update(message)
            elif message["type"] == "http.response.body":
                response_body.extend(message.get("body", b""))

        import asyncio

        asyncio.run(self.application(scope, receive, send))
        raw_headers = {
            k.decode("latin-1").lower(): v.decode("latin-1")
            for k, v in response_start.get("headers", [])
        }
        return SimpleNamespace(
            status_code=response_start["status"],
            headers=raw_headers,
            text=response_body.decode("utf-8", errors="replace"),
            body=bytes(response_body),
        )

class _DashboardRagTestsSupport(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        root = Path(self.tmpdir.name)
        self.corpus_dir = root / "corpus"
        self.dynamic_presets_dir = root / "presets"
        self.index_dir = root / "index_v2"
        self.staged_dir = root / "articles"
        self.corpus_dir.mkdir()
        self.dynamic_presets_dir.mkdir()
        self.index_dir.mkdir()
        self.staged_dir.mkdir()

        (self.corpus_dir / "0. 常见问题.md").write_text(
            "---\ntitle: \"常见问题\"\nsource: \"https://www.lib.stu.edu.cn/faq\"\n---\n"
            "## 借阅规则\n\n本科生最多可借 20 册。\n",
            encoding="utf-8",
        )
        (self.corpus_dir / "1. 开馆时间.md").write_text(
            "---\nid: opening-hours\ntitle: 开馆时间\naliases:\n  - 几点开门\n  - 开放时间\n"
            "applicability: 询问常规开馆时间\n---\n每天 8:00-22:30 开放。\n",
            encoding="utf-8",
        )
        (self.corpus_dir / "9. 本馆简介.md").write_text(
            "---\ntitle: 本馆简介\nsource: \"https://www.lib.stu.edu.cn/about\"\n---\n"
            "汕头大学图书馆建于 1983 年。\n",
            encoding="utf-8",
        )
        (self.index_dir / "docstore.json").write_text(
            json.dumps(
                {
                    "docstore/data": {
                        "node-1": {
                            "__data__": {
                                "id_": "node-1",
                                "text": "## 借阅规则\n\n本科生最多可借 20 册。",
                                "metadata": {
                                    "doc_title": "常见问题",
                                    "file_name": "0. 常见问题.md",
                                    "source": "https://www.lib.stu.edu.cn/faq",
                                    "header_path": "/常见问题/借阅规则/",
                                    "section_title": "借阅规则",
                                },
                            }
                        }
                    }
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        self.store = SupportStore(root / "support.db")
        self.pipeline = SupportPipeline(self.store)
        self.app = FastAPI()
        self.app.state.support_pipeline = self.pipeline
        self.app.state.support_responder = SimpleNamespace(
            corpus_dir=self.corpus_dir,
            dynamic_presets_dir=self.dynamic_presets_dir,
            preset_catalog=PresetCatalog.from_corpus_dirs(self.corpus_dir, self.dynamic_presets_dir),
            knowledge_responder=SimpleNamespace(index_dir=self.index_dir),
        )
        self.app.state.article_store = SimpleNamespace(root_dir=self.staged_dir)
        self.app.include_router(
            create_dashboard_router(
                admin_password="admin-long-password",
                librarian_password="librarian-long-password",
                public_origin=_PUBLIC_ORIGIN,
            )
        )
        self.client = _HttpsASGIClient(self.app)
        self.admin_auth = {"authorization": _basic_header("admin", "admin-long-password")}
        self.librarian_auth = {"authorization": _basic_header("librarian", "librarian-long-password")}

    def tearDown(self):
        self.store.close()
        self.tmpdir.cleanup()
