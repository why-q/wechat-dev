"""Tests for admin RAG document library visualization and `.md` upload endpoints."""

from __future__ import annotations

import base64
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from fastapi import FastAPI

from support_backend.dashboard import create_dashboard_router
from support_backend.dashboard_rag import (
    delete_staged_markdown_file,
    load_rag_document_inventory,
    save_uploaded_markdown_files,
)
from support_backend.db import SupportStore
from support_backend.pipeline import SupportPipeline
from support_backend.presets import PresetCatalog
from test_app import _ASGIClient


_PUBLIC_ORIGIN = "https://dashboard.example.test"


def _basic_header(username: str, password: str) -> str:
    encoded = base64.b64encode(f"{username}:{password}".encode("utf-8")).decode("ascii")
    return f"Basic {encoded}"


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


class DashboardRagTests(unittest.TestCase):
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

    def test_admin_rag_page_enforces_admin_only_and_renders_all_layers(self):
        denied = self.client.https_request("GET", "/dashboard/admin/rag", headers=self.librarian_auth)
        self.assertEqual(denied.status_code, 403)

        ok = self.client.https_request("GET", "/dashboard/admin/rag", headers=self.admin_auth)
        self.assertEqual(ok.status_code, 200)
        html_text = ok.text
        self.assertIn("RAG 文档与知识卡片", html_text)
        self.assertIn("0. 常见问题.md", html_text)
        self.assertIn("/常见问题/借阅规则/", html_text)
        self.assertIn("本科生最多可借 20 册", html_text)
        self.assertIn("开馆时间", html_text)
        self.assertIn("几点开门", html_text)
        self.assertIn("本馆简介", html_text)
        self.assertIn('action="/dashboard/admin/rag/upload"', html_text)
        self.assertIn('href="/dashboard/admin/rag"', html_text)
        self.assertIn('class="rag-source-link" href="https://www.lib.stu.edu.cn/faq"', html_text)
        self.assertNotIn(">https://www.lib.stu.edu.cn/faq</a>", html_text)
        self.assertIn('data-rag-target="chunks"', html_text)
        self.assertIn('data-rag-target="md"', html_text)
        self.assertIn('data-rag-pane="chunks" hidden', html_text)
        self.assertIn('data-rag-pane="md" hidden', html_text)
        self.assertIn("script-src 'sha256-", ok.headers["content-security-policy"])

    def test_upload_markdown_with_obsidian_cleaning_and_delete_staged_file(self):
        sample_md = (
            "---\n"
            'title: "图书馆开放24小时阅览区"\n'
            'source: "http://mp.weixin.qq.com/s/test24h"\n'
            "author:\n"
            "published:\n"
            "created: 2026-11-30\n"
            "---\n"
            "## 通知 | 图书馆开放24小时阅览区\n\n"
            "汕头大学图书馆 *Nov 12, 2026, 2:57 PM*\n\n"
            "期末期间开放24小时自修室，咨询邮箱：o\\_refslib@stu.edu.cn。\n\n"
            "![Image](https://mmecoa.qpic.cn/a.jpg)\n\n"
            "Read more\n"
        ).encode("utf-8")

        body, content_type = _multipart_body(
            {"clean_obsidian": "1", "tab": "staged"},
            [
                ("files", "图书馆开放24小时阅览区.md", sample_md),
                ("files", "ignore.pdf", b"%PDF-1.4"),
            ],
        )

        # Missing Origin header must fail CSRF check.
        csrf_fail = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/upload",
            body=body,
            headers={**self.admin_auth, "content-type": content_type},
        )
        self.assertEqual(csrf_fail.status_code, 403)

        resp = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/upload",
            body=body,
            headers={
                **self.admin_auth,
                "origin": _PUBLIC_ORIGIN,
                "content-type": content_type,
            },
        )
        self.assertEqual(resp.status_code, 303)
        self.assertIn("result=uploaded", resp.headers["location"])
        self.assertIn("saved=1", resp.headers["location"])
        self.assertIn("skipped=1", resp.headers["location"])

        staged_files = list(self.staged_dir.glob("*.md"))
        self.assertEqual(len(staged_files), 1)
        cleaned_text = staged_files[0].read_text(encoding="utf-8")
        self.assertIn("author: 汕头大学图书馆", cleaned_text)
        self.assertIn("published: '2026-11-12'", cleaned_text)
        self.assertIn("https://mp.weixin.qq.com/s/test24h", cleaned_text)
        self.assertIn("o_refslib@stu.edu.cn", cleaned_text)
        self.assertNotIn("![Image]", cleaned_text)
        self.assertNotIn("Read more", cleaned_text)

        # Verify staged file appears on the staged tab and search works.
        page = self.client.https_request(
            "GET",
            "/dashboard/admin/rag",
            query="tab=staged&q=24%E5%B0%8F%E6%97%B6",
            headers=self.admin_auth,
        )
        self.assertEqual(page.status_code, 200)
        self.assertIn("图书馆开放24小时阅览区", page.text)
        self.assertIn("Obsidian 清洗上传", page.text)

        # Traversal delete attempt must be rejected cleanly.
        self.assertFalse(delete_staged_markdown_file(self.staged_dir, "../0. 常见问题.md"))

        # Valid delete removes the file.
        del_resp = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/staged/delete",
            body=f"filename={staged_files[0].name}&tab=staged".encode("utf-8"),
            headers={
                **self.admin_auth,
                "origin": _PUBLIC_ORIGIN,
                "content-type": "application/x-www-form-urlencoded",
            },
        )
        self.assertEqual(del_resp.status_code, 303)
        self.assertIn("result=deleted", del_resp.headers["location"])
        self.assertEqual(list(self.staged_dir.glob("*.md")), [])

    def test_raw_upload_escapes_xss_in_page_render(self):
        malicious = b"---\ntitle: \"<script>alert(1)</script>\"\n---\n\n<img src=x onerror=alert(2)>\n"
        outcome = save_uploaded_markdown_files(
            self.staged_dir,
            [("xss.md", malicious)],
            clean_obsidian=False,
        )
        self.assertEqual(outcome["saved"], 1)

        inv = load_rag_document_inventory(
            corpus_dir=self.corpus_dir,
            dynamic_presets_dir=self.dynamic_presets_dir,
            index_dir=self.index_dir,
            staged_dir=self.staged_dir,
        )
        self.assertEqual(len(inv.staged_docs), 1)

        page = self.client.https_request(
            "GET",
            "/dashboard/admin/rag",
            query="tab=staged",
            headers=self.admin_auth,
        )
        self.assertEqual(page.status_code, 200)
        self.assertNotIn("<script>alert(1)</script>", page.text)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", page.text)

    def test_batch_delete_staged_files_enforces_csrf_and_ignores_traversal(self):
        outcome = save_uploaded_markdown_files(
            self.staged_dir,
            [
                ("a.md", b"---\ntitle: \"A\"\n---\n\nbody A\n"),
                ("b.md", b"---\ntitle: \"B\"\n---\n\nbody B\n"),
                ("c.md", b"---\ntitle: \"C\"\n---\n\nbody C\n"),
            ],
            clean_obsidian=False,
        )
        self.assertEqual(outcome["saved"], 3)
        saved_files = outcome["files"]

        page = self.client.https_request(
            "GET", "/dashboard/admin/rag", query="tab=staged", headers=self.admin_auth
        )
        self.assertEqual(page.status_code, 200)
        self.assertIn('id="rag-staged-select-all"', page.text)
        self.assertIn('action="/dashboard/admin/rag/staged/delete-batch"', page.text)

        from urllib.parse import urlencode

        form_body = urlencode(
            [
                ("tab", "staged"),
                ("filename", saved_files[0]),
                ("filename", saved_files[1]),
                ("filename", "../0. 常见问题.md"),
            ]
        ).encode("utf-8")

        csrf_fail = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/staged/delete-batch",
            body=form_body,
            headers={**self.admin_auth, "content-type": "application/x-www-form-urlencoded"},
        )
        self.assertEqual(csrf_fail.status_code, 403)

        ok = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/staged/delete-batch",
            body=form_body,
            headers={
                **self.admin_auth,
                "origin": _PUBLIC_ORIGIN,
                "content-type": "application/x-www-form-urlencoded",
            },
        )
        self.assertEqual(ok.status_code, 303)
        self.assertIn("result=batch-deleted", ok.headers["location"])
        self.assertIn("deleted=2", ok.headers["location"])

        remaining = [p.name for p in self.staged_dir.glob("*.md")]
        self.assertEqual(remaining, [saved_files[2]])
        # Corpus doc must remain untouched.
        self.assertTrue((self.corpus_dir / "0. 常见问题.md").is_file())
        manifest = json.loads((self.staged_dir / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["count"], 1)


if __name__ == "__main__":
    unittest.main()
