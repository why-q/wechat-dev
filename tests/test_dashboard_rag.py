"""Tests for admin RAG document library visualization and `.md` upload endpoints."""

from __future__ import annotations

import base64
import json
import os
import re
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import FastAPI

from support_backend.articles import ArticleArchiveStore, normalize_wechat_article_items
from support_backend.dashboard import create_dashboard_router
from support_backend.dashboard_rag import (
    RAG_DOCS_EXTRA_CSS,
    delete_staged_markdown_file,
    delete_staged_markdown_files,
    load_rag_document_inventory,
    mark_staged_files_promoted,
    save_edited_staged_markdown_file,
    save_uploaded_markdown_files,
    validate_preset_markdown,
    validate_staged_markdown,
)
from support_backend.db import SupportStore
from support_backend.obsidian_cleaner import clean_obsidian_clipper_markdown, safe_obsidian_output_filename
from support_backend.pipeline import SupportPipeline
from support_backend.policies import PolicyCatalog, render_policy_markdown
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
        self.assertNotIn("适用条件：询问常规开馆时间", html_text)
        self.assertNotIn("查看直返正文与原始 Markdown", html_text)
        self.assertIn("查看原始 Markdown", html_text)
        self.assertIn("本馆简介", html_text)
        self.assertIn('action="/dashboard/admin/rag/upload"', html_text)
        self.assertIn('href="/dashboard/admin/rag"', html_text)
        self.assertIn('class="rag-source-link" href="https://www.lib.stu.edu.cn/faq"', html_text)
        self.assertNotIn(">https://www.lib.stu.edu.cn/faq</a>", html_text)
        for key in ("chunks", "md"):
            self.assertIn(f'aria-controls="rag-tier2-0-{key}"', html_text)
            self.assertIn(f'<dialog class="action-dialog" id="rag-tier2-0-{key}"', html_text)
        self.assertIn("script-src 'sha256-", ok.headers["content-security-policy"])

    def test_staged_article_metadata_list_opens_only_selected_detail(self):
        from urllib.parse import urlencode

        archive = ArticleArchiveStore(self.staged_dir)
        articles = normalize_wechat_article_items({"articles": [{
            "article_id": "detail",
            "title": "保存的通知",
            "author": "馆员甲",
            "content": "<h2>详细内容</h2><p>只在详情中出现的正文。</p>",
        }]})
        filename = archive.ingest_articles(articles).processed[0]["filename"]
        legacy = self.staged_dir / "legacy.md"
        legacy.write_text("另一篇旧归档的独立正文。\n", encoding="utf-8")
        opened = []
        real_open = Path.open

        def track_staged_reads(path, *args, **kwargs):
            if path.parent == self.staged_dir and path.suffix == ".md":
                opened.append(path.name)
            return real_open(path, *args, **kwargs)

        with patch.object(Path, "open", track_staged_reads):
            for tab in ("all", "staged"):
                page = self.client.https_request(
                    "GET", "/dashboard/admin/rag", query=f"tab={tab}", headers=self.admin_auth,
                )
                self.assertEqual(page.status_code, 200)
                self.assertIn("保存的通知", page.text)
                self.assertIn("馆员甲", page.text)
                self.assertIn(legacy.name, page.text)
                self.assertNotIn("只在详情中出现的正文", page.text)
                self.assertNotIn("另一篇旧归档的独立正文", page.text)
            self.assertEqual(opened, [])

            detail = self.client.https_request(
                "GET", "/dashboard/admin/rag/staged/edit",
                query=urlencode({"filename": filename}), headers=self.admin_auth,
            )
            self.assertEqual(detail.status_code, 200)
            self.assertEqual(opened, [filename])
            self.assertIn("只在详情中出现的正文", detail.text)
            self.assertIn("模拟切块预览", detail.text)
            self.assertNotIn("另一篇旧归档的独立正文", detail.text)

    def test_staged_article_quota_applies_to_sync_upload_and_edit(self):
        archive = ArticleArchiveStore(self.staged_dir)
        articles = normalize_wechat_article_items({"articles": [{
            "article_id": "old",
            "title": "Existing article",
            "content": "<p>The existing article is still readable.</p>",
        }]})
        archived = self.staged_dir / archive.ingest_articles(articles).processed[0]["filename"]
        archived_bytes = archived.read_bytes()
        first = b"---\ntitle: Guide\n---\n\nRead the library guide.\n"
        second = b"---\ntitle: Hours\n---\n\nOpen on weekdays.\n"
        body, content_type = _multipart_body({}, [("files", "guide.md", first), ("files", "hours.md", second)])
        with patch("support_backend.articles.MAX_STAGED_ARCHIVE_FILES", 2):
            response = self.client.https_request(
                "POST", "/dashboard/admin/rag/upload", body=body,
                headers={**self.admin_auth, "origin": _PUBLIC_ORIGIN, "content-type": content_type},
            )
        self.assertEqual(response.status_code, 303)
        location = response.headers["location"]
        self.assertIn("result=upload-archive-full", location)
        page = self.client.https_request(
            "GET", "/dashboard/admin/rag", query=location.partition("?")[2], headers=self.admin_auth,
        )
        self.assertEqual(page.status_code, 200)
        self.assertIn("已导入 1 个 Markdown 文件，跳过 1 个文件。", page.text)
        self.assertIn("暂存目录已达容量上限", page.text)
        [target] = set(self.staged_dir.glob("*.md")) - {archived}
        self.assertEqual(target.read_bytes(), first)

        with patch("support_backend.articles.MAX_STAGED_ARCHIVE_BYTES", len(first) + len(archived_bytes)):
            saved, validation = save_edited_staged_markdown_file(
                self.staged_dir, target.name, first.decode() + "\nNew instructions for visitors.\n",
            )
        self.assertFalse(saved)
        self.assertIn("暂存目录已达容量上限", validation.errors[0])
        self.assertEqual(target.read_bytes(), first)
        self.assertEqual(archived.read_bytes(), archived_bytes)

    def test_staged_upload_rolls_back_replacement_and_new_file_when_manifest_save_fails(self):
        original = b"---\ntitle: Guide\n---\n\nRead the library guide.\n"
        upload = ("guide.md", original)
        outcome = save_uploaded_markdown_files(self.staged_dir, [upload], clean_obsidian=False)
        [filename] = outcome["files"]
        edited = original.decode("utf-8") + "\nKeep the revised instructions.\n"
        saved, validation = save_edited_staged_markdown_file(self.staged_dir, filename, edited)
        self.assertTrue(saved, validation)
        before = {path.name: path.read_bytes() for path in self.staged_dir.iterdir()}
        another = ("hours.md", b"---\ntitle: Hours\n---\n\nOpen on weekdays.\n")

        with patch.object(ArticleArchiveStore, "_save_manifest_unlocked", side_effect=OSError("manifest write failed")):
            with self.assertRaisesRegex(OSError, "manifest write failed"):
                save_uploaded_markdown_files(self.staged_dir, [upload, another], clean_obsidian=False)

        self.assertEqual({path.name: path.read_bytes() for path in self.staged_dir.iterdir()}, before)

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

    def test_obsidian_upload_preserves_versions_and_deduplicates_batch(self):
        header = (
            '---\ntitle: "阅览室安排"\nsource: "https://mp.weixin.qq.com/s/room"\n'
            "published: 2026-11-30\n---\n"
        )
        first = (header + "第一版：阅览室在上午开放。\n").encode()
        second = (header + "第二版：阅览室在下午开放。\n").encode()
        body, content_type = _multipart_body(
            {"clean_obsidian": "1", "tab": "staged"},
            [("files", "first.md", first), ("files", "second.md", second), ("files", "copy.md", first)],
        )
        response = self.client.https_request(
            "POST", "/dashboard/admin/rag/upload", body=body,
            headers={**self.admin_auth, "origin": _PUBLIC_ORIGIN, "content-type": content_type},
        )
        self.assertEqual(response.status_code, 303)
        self.assertIn("saved=2", response.headers["location"])
        self.assertIn("skipped=1", response.headers["location"])

        staged = {p.name: p.read_text(encoding="utf-8") for p in self.staged_dir.glob("*.md")}
        self.assertEqual(len(staged), 2)
        first_name, = [name for name, text in staged.items() if "第一版：阅览室在上午开放。" in text]
        second_name, = [name for name, text in staged.items() if "第二版：阅览室在下午开放。" in text]
        self.assertNotEqual(first_name, second_name)
        store = ArticleArchiveStore(self.staged_dir)
        self.assertCountEqual([e["filename"] for e in store.load_manifest().values()], staged)

        edited, validation = save_edited_staged_markdown_file(
            self.staged_dir, first_name, staged[first_name] + "\n馆员补充：节假日暂停开放。\n",
        )
        self.assertTrue(edited, validation)
        outcome = save_uploaded_markdown_files(self.staged_dir, [("reupload.md", first)])
        self.assertEqual((outcome["saved"], outcome["skipped"], outcome["files"]), (1, 0, [first_name]))
        self.assertEqual(
            {p.name: p.read_text(encoding="utf-8") for p in self.staged_dir.glob("*.md")}, staged,
        )
        self.assertCountEqual(
            [(e["filename"], e["state"]) for e in store.load_manifest().values()],
            [(first_name, "staged"), (second_name, "staged")],
        )

    def test_obsidian_reupload_restores_tombstoned_legacy_filename(self):
        raw = (
            '---\ntitle: "旧版阅览室安排"\nsource: "https://mp.weixin.qq.com/s/old-room"\n'
            "published: 2026-11-30\n---\n旧版安排：只在工作日开放。\n"
        )
        cleaned = clean_obsidian_clipper_markdown(raw)
        filename = safe_obsidian_output_filename(cleaned)
        doc_key = f"obsidian_clipper:{filename}"
        store = ArticleArchiveStore(self.staged_dir)
        for state in ("deleted", "promoted"):
            with self.subTest(state=state):
                path = self.staged_dir / filename
                path.unlink(missing_ok=True)
                store.upsert_staged_entries({doc_key: {
                    "doc_key": doc_key,
                    "filename": filename,
                    "origin_source": "obsidian_clipper",
                    "content_sha256": cleaned.content_sha256,
                    "state": state,
                }})

                outcome = save_uploaded_markdown_files(self.staged_dir, [("reupload.md", raw.encode())])
                self.assertEqual((outcome["saved"], outcome["skipped"], outcome["files"]), (1, 0, [filename]))
                self.assertEqual(list(self.staged_dir.glob("*.md")), [path])
                self.assertEqual(path.read_text(encoding="utf-8"), cleaned.markdown_text)
                manifest = store.load_manifest()
                self.assertEqual(list(manifest), [doc_key])
                self.assertEqual(manifest[doc_key]["state"], "staged")

    def test_raw_upload_deduplicates_and_can_reject_duplicate_targets_before_write(self):
        raw = "---\ntitle: \"同名上传\"\n---\n\n相同内容。\n".encode("utf-8")
        duplicate_batch = [("same.md", raw), ("same.md", raw)]

        outcome = save_uploaded_markdown_files(self.staged_dir, duplicate_batch, clean_obsidian=False)
        self.assertEqual((outcome["saved"], outcome["skipped"]), (1, 1))
        files_before = {p.name: p.read_bytes() for p in self.staged_dir.glob("*.md")}
        manifest_before = ArticleArchiveStore(self.staged_dir).load_manifest()

        rejected = save_uploaded_markdown_files(
            self.staged_dir,
            duplicate_batch,
            clean_obsidian=False,
            reject_duplicate_targets=True,
        )
        self.assertEqual((rejected["saved"], rejected["skipped"], rejected["conflict"]), (0, 2, True))
        self.assertEqual({p.name: p.read_bytes() for p in self.staged_dir.glob("*.md")}, files_before)
        self.assertEqual(ArticleArchiveStore(self.staged_dir).load_manifest(), manifest_before)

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

    def test_empty_header_cannot_take_metadata_from_body(self):
        body = "title: 正文示例\n---\n这里是正文。"
        result = validate_staged_markdown("---\n---\n" + body)
        self.assertFalse(result.ok)
        self.assertEqual(result.title, "")
        self.assertEqual(result.char_count, len(body))

    def test_staged_stale_editor_cannot_overwrite_saved_changes(self):
        from urllib.parse import urlencode

        self.store.create_dashboard_user(username="second-admin", password="second-admin-password", role="admin")
        second_auth = {"authorization": _basic_header("second-admin", "second-admin-password")}
        original = '---\ntitle: 借阅须知\n---\n\n图书可续借一次。\n'
        first = original.replace("一次", "两次")
        second = original.replace("一次", "三次")
        uploaded = save_uploaded_markdown_files(
            self.staged_dir, [("guide.md", original.encode())], clean_obsidian=False,
        )
        filename = uploaded["files"][0]
        target = self.staged_dir / filename
        manifest = self.staged_dir / "manifest.json"
        path = "/dashboard/admin/rag/staged/edit"
        query = urlencode({"filename": filename})

        def open_editor(auth):
            response = self.client.https_request("GET", path, query=query, headers=auth)
            self.assertEqual(response.status_code, 200)
            return response

        def submit(auth, revision, content, action="save"):
            return self.client.https_request(
                "POST", path,
                body=urlencode({
                    "filename": filename, "action": action, "revision": revision, "markdown_content": content,
                }).encode(),
                headers={**auth, "origin": _PUBLIC_ORIGIN, "content-type": "application/x-www-form-urlencoded"},
            )

        editor_a = open_editor(self.admin_auth)
        editor_b = open_editor(second_auth)
        saved = submit(self.admin_auth, _editor_revision(editor_a.text), first)
        self.assertEqual(saved.status_code, 303)
        self.assertIn("result=edited", saved.headers["location"])
        self.assertIn("图书可续借两次。", target.read_text(encoding="utf-8"))
        saved_manifest = manifest.read_bytes()

        preview = submit(second_auth, _editor_revision(editor_b.text), second, action="validate")
        self.assertEqual(preview.status_code, 200)
        self.assertIn("格式校验通过", preview.text)
        conflict = submit(second_auth, _editor_revision(preview.text), second)
        self.assertEqual(conflict.status_code, 409)
        self.assertIn("保存冲突", conflict.text)
        self.assertIn("图书可续借三次。", conflict.text)
        self.assertIn("图书可续借两次。", target.read_text(encoding="utf-8"))
        self.assertEqual(manifest.read_bytes(), saved_manifest)

        missing_revision = submit(second_auth, "", second)
        self.assertEqual(missing_revision.status_code, 409)
        refreshed = open_editor(second_auth)
        self.assertIn("图书可续借两次。", refreshed.text)
        retry = submit(second_auth, _editor_revision(refreshed.text), second)
        self.assertEqual(retry.status_code, 303)
        self.assertIn("result=edited", retry.headers["location"])
        self.assertIn("图书可续借三次。", target.read_text(encoding="utf-8"))

        before_delete = open_editor(second_auth)
        self.assertTrue(delete_staged_markdown_file(self.staged_dir, filename))
        deleted_conflict = submit(second_auth, _editor_revision(before_delete.text), first)
        self.assertEqual(deleted_conflict.status_code, 409)
        self.assertIn("图书可续借两次。", deleted_conflict.text)
        self.assertFalse(target.exists())

    def test_staged_markdown_validation_rules(self):
        # Missing frontmatter
        res_no_fm = validate_staged_markdown("## 只有正文没有头部\n\n内容。\n")
        self.assertFalse(res_no_fm.ok)
        self.assertTrue(any("Frontmatter" in e for e in res_no_fm.errors))

        # Unclosed frontmatter
        res_unclosed = validate_staged_markdown("---\ntitle: 测试\n\n没有结束分隔线\n")
        self.assertFalse(res_unclosed.ok)
        self.assertTrue(any("结束分隔线" in e for e in res_unclosed.errors))

        # Bad YAML syntax
        res_bad_yaml = validate_staged_markdown("---\ntitle: [broken\n---\n\n正文内容。\n")
        self.assertFalse(res_bad_yaml.ok)
        self.assertTrue(any("YAML" in e for e in res_bad_yaml.errors))

        # Missing title & invalid source URL
        res_bad_meta = validate_staged_markdown(
            "---\nsource: javascript:alert(1)\n---\n\n正文内容。\n"
        )
        self.assertFalse(res_bad_meta.ok)
        self.assertTrue(any("title" in e for e in res_bad_meta.errors))
        self.assertTrue(any("source" in e for e in res_bad_meta.errors))

        # Empty body
        res_empty_body = validate_staged_markdown("---\ntitle: 仅头部\n---\n\n   \n")
        self.assertFalse(res_empty_body.ok)
        self.assertTrue(any("正文为空" in e for e in res_empty_body.errors))

        # Unclosed code fence
        res_fence = validate_staged_markdown(
            "---\ntitle: 未闭合代码\n---\n\n## 章节\n\n```python\nprint(1)\n"
        )
        self.assertFalse(res_fence.ok)
        self.assertTrue(any("未闭合" in e for e in res_fence.errors))

        # Valid markdown with warning (no source, heading missing space)
        res_ok = validate_staged_markdown(
            "---\ntitle: \"读者指南\"\n---\n\n##入馆须知\n\n请刷一卡通进馆。\n"
        )
        self.assertTrue(res_ok.ok)
        self.assertEqual(res_ok.title, "读者指南")
        self.assertGreaterEqual(len(res_ok.preview_chunks), 1)
        self.assertTrue(any("缺少空格" in w for w in res_ok.warnings))
        self.assertTrue(any("source" in w for w in res_ok.warnings))

    def test_staged_markdown_editor_validate_and_save_flow(self):
        from urllib.parse import quote, urlencode

        initial_md = "---\ntitle: \"初始标题\"\nsource: \"https://www.lib.stu.edu.cn/init\"\n---\n\n## 初始章节\n\n初始正文内容。\n"
        outcome = save_uploaded_markdown_files(
            self.staged_dir,
            [("guide.md", initial_md.encode("utf-8"))],
            clean_obsidian=False,
        )
        self.assertEqual(outcome["saved"], 1)
        filename = outcome["files"][0]

        # 1) Staged list links to the selected Markdown editor.
        list_page = self.client.https_request(
            "GET", "/dashboard/admin/rag", query="tab=staged", headers=self.admin_auth
        )
        self.assertEqual(list_page.status_code, 200)
        self.assertIn('aria-label="编辑此文档"', list_page.text)
        self.assertIn(f"/dashboard/admin/rag/staged/edit?filename={quote(filename, safe='')}&tab=staged", list_page.text)

        # 2) Access control & traversal checks
        denied_get = self.client.https_request(
            "GET",
            "/dashboard/admin/rag/staged/edit",
            query=f"filename={quote(filename, safe='')}",
            headers=self.librarian_auth,
        )
        self.assertEqual(denied_get.status_code, 403)

        traversal = self.client.https_request(
            "GET",
            "/dashboard/admin/rag/staged/edit",
            query="filename=..%2F0.%20%E5%B8%B8%E8%A7%81%E9%97%AE%E9%A2%98.md",
            headers=self.admin_auth,
        )
        self.assertEqual(traversal.status_code, 303)
        self.assertIn("result=not-found", traversal.headers["location"])

        # 3) Open editor page
        edit_page = self.client.https_request(
            "GET",
            "/dashboard/admin/rag/staged/edit",
            query=f"filename={quote(filename, safe='')}&tab=staged",
            headers=self.admin_auth,
        )
        self.assertEqual(edit_page.status_code, 200)
        self.assertIn("编辑暂存 Markdown", edit_page.text)
        self.assertIn("初始正文内容。", edit_page.text)
        self.assertIn("校验格式", edit_page.text)

        # 4) CSRF check on POST
        valid_edited_md = (
            "---\n"
            'title: "更新后标题"\n'
            'source: "https://www.lib.stu.edu.cn/updated"\n'
            'published: "2026-11-30"\n'
            "---\n\n"
            "## 新章节\n\n"
            "更新后的图书馆服务说明。\n"
        )
        validate_body = urlencode(
            {
                "filename": filename,
                "tab": "staged",
                "action": "validate",
                "revision": _editor_revision(edit_page.text),
                "markdown_content": valid_edited_md,
            }
        ).encode("utf-8")
        csrf_fail = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/staged/edit",
            body=validate_body,
            headers={**self.admin_auth, "content-type": "application/x-www-form-urlencoded"},
        )
        self.assertEqual(csrf_fail.status_code, 403)

        # 5) Validate step passes and previews chunks WITHOUT saving to disk yet
        val_resp = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/staged/edit",
            body=validate_body,
            headers={
                **self.admin_auth,
                "origin": _PUBLIC_ORIGIN,
                "content-type": "application/x-www-form-urlencoded",
            },
        )
        self.assertEqual(val_resp.status_code, 200)
        self.assertIn("格式校验通过", val_resp.text)
        self.assertIn("确认保存", val_resp.text)
        self.assertIn("模拟切块预览", val_resp.text)
        # Disk still holds initial content!
        self.assertIn("初始正文内容。", (self.staged_dir / filename).read_text(encoding="utf-8"))

        # 6) Attempting to save invalid Markdown is blocked and preserves user draft
        invalid_body = urlencode(
            {
                "filename": filename,
                "tab": "staged",
                "action": "save",
                "revision": _editor_revision(edit_page.text),
                "markdown_content": "---\ntitle: \"\"\n---\n\n```python\nunclosed\n",
            }
        ).encode("utf-8")
        bad_save = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/staged/edit",
            body=invalid_body,
            headers={
                **self.admin_auth,
                "origin": _PUBLIC_ORIGIN,
                "content-type": "application/x-www-form-urlencoded",
            },
        )
        self.assertEqual(bad_save.status_code, 200)
        self.assertIn("格式校验未通过，未保存更改", bad_save.text)
        self.assertIn("title", bad_save.text)
        self.assertIn("未闭合", bad_save.text)
        self.assertIn("unclosed", bad_save.text)
        # Disk STILL holds initial content!
        self.assertIn("初始正文内容。", (self.staged_dir / filename).read_text(encoding="utf-8"))

        # 7) Saving valid Markdown writes atomically and updates manifest.json
        save_body = urlencode(
            {
                "filename": filename,
                "tab": "staged",
                "action": "save",
                "revision": _editor_revision(val_resp.text),
                "markdown_content": valid_edited_md,
            }
        ).encode("utf-8")
        ok_save = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/staged/edit",
            body=save_body,
            headers={
                **self.admin_auth,
                "origin": _PUBLIC_ORIGIN,
                "content-type": "application/x-www-form-urlencoded",
            },
        )
        self.assertEqual(ok_save.status_code, 303)
        self.assertIn("result=edited", ok_save.headers["location"])
        self.assertIn("tab=staged", ok_save.headers["location"])

        saved_disk = (self.staged_dir / filename).read_text(encoding="utf-8")
        self.assertIn("更新后的图书馆服务说明。", saved_disk)
        manifest = json.loads((self.staged_dir / "manifest.json").read_text(encoding="utf-8"))
        article_meta = next(iter(manifest["articles"].values()))
        self.assertEqual(article_meta["title"], "更新后标题")
        self.assertEqual(article_meta["source"], "https://www.lib.stu.edu.cn/updated")

        after_page = self.client.https_request(
            "GET",
            "/dashboard/admin/rag",
            query="tab=staged&result=edited",
            headers=self.admin_auth,
        )
        self.assertEqual(after_page.status_code, 200)
        self.assertIn("格式校验通过，已保存暂存 Markdown 文档。", after_page.text)
        self.assertIn("更新后标题", after_page.text)

    def test_validate_preset_markdown_strict_rules(self):
        # Add a second preset to test cross-preset alias collision.
        (self.corpus_dir / "1. 图书续借.md").write_text(
            "---\nid: book-renewal\ntitle: 图书续借\naliases:\n  - 怎么续借\n"
            "applicability: 图书续借\n---\n在线续借一次 15 天。\n",
            encoding="utf-8",
        )
        catalog = PresetCatalog.from_corpus_dirs(self.corpus_dir, self.dynamic_presets_dir)

        valid_md = (
            "---\n"
            'id: "opening-hours"\n'
            'title: "开馆时间"\n'
            "aliases:\n"
            '  - "几点开门"\n'
            '  - "周末开馆时间"\n'
            'applicability: "常规开闭馆时间咨询"\n'
            "---\n"
            "## 日常开放\n\n"
            "每天 **8:00-22:30** 开放，详情见 [图书馆官网](https://www.lib.stu.edu.cn/)。\n\n"
            "| 区域 | 时间 |\n"
            "| --- | --- |\n"
            "| 主馆 | 8:00-22:30 |\n"
        )
        ok_res = validate_preset_markdown(
            valid_md,
            expected_preset_id="opening-hours",
            catalog=catalog,
        )
        self.assertTrue(ok_res.ok, ok_res.errors)
        self.assertEqual(ok_res.title, "开馆时间")
        self.assertEqual(ok_res.aliases, ("几点开门", "周末开馆时间"))

        # Every built-in production 1.*.md preset must pass strict validation.
        repo_corpus = Path(__file__).resolve().parent.parent / "rag-poc" / "corpus"
        if repo_corpus.is_dir():
            prod_catalog = PresetCatalog.from_corpus_dir(repo_corpus)
            for preset in prod_catalog.presets:
                raw_text = preset.source_path.read_text(encoding="utf-8")
                res = validate_preset_markdown(
                    raw_text,
                    expected_preset_id=preset.preset_id,
                    catalog=prod_catalog,
                )
                self.assertTrue(res.ok, f"{preset.preset_id} failed: {res.errors}")

        # Mismatched id + alias collision + multiple Markdown syntax errors must all be caught.
        bad_md = (
            "---\n"
            'id: "hijacked-id"\n'
            'title: "开馆时间"\n'
            "aliases:\n"
            '  - "怎么续借"\n'
            'applicability: "测试"\n'
            "---\n"
            "#无空格标题\n"
            "####### 超深标题\n"
            "行内代码 `未闭合\n"
            "未闭合 **加粗\n"
            "空链接 [点击]() 和 [危险](javascript:alert(1))\n"
            "<script>alert(1)</script>\n"
            "| A | B |\n"
            "| --- | --- |\n"
            "| 只有一列 |\n"
            "```text\n未闭合围栏\n"
        )
        bad_res = validate_preset_markdown(
            bad_md,
            expected_preset_id="opening-hours",
            catalog=catalog,
        )
        self.assertFalse(bad_res.ok)
        joined = "\n".join(bad_res.errors)
        self.assertIn("不允许篡改卡片 ID", joined)
        self.assertIn("冲突", joined)
        self.assertIn("缺少空格", joined)
        self.assertIn("超过 6 级", joined)
        self.assertIn("反引号", joined)
        self.assertIn("加粗标记", joined)
        self.assertIn("空目标", joined)
        self.assertIn("javascript:", joined)
        self.assertIn("原始 HTML", joined)
        self.assertIn("表格列数", joined)
        self.assertIn("围栏", joined)

        # Bad YAML syntax fails cleanly with line/column.
        bad_yaml = "---\nid: opening-hours\ntitle: [unclosed\n---\n正文内容。\n"
        yaml_res = validate_preset_markdown(
            bad_yaml,
            expected_preset_id="opening-hours",
            catalog=catalog,
        )
        self.assertFalse(yaml_res.ok)
        self.assertTrue(any("YAML" in err for err in yaml_res.errors))

        # Non-blocking warnings: image + duplicate alias + empty applicability (<= 1800 B).
        warn_md = (
            "---\n"
            'id: "opening-hours"\n'
            'title: "开馆时间"\n'
            "aliases:\n"
            '  - "几点开门"\n'
            '  - "几点开门？"\n'
            'applicability: ""\n'
            "---\n"
            "![示意图](https://www.lib.stu.edu.cn/pic.png)\n\n"
            "每天 8:00-22:30 开放，欢迎到馆自习。\n"
        )
        warn_res = validate_preset_markdown(
            warn_md,
            expected_preset_id="opening-hours",
            catalog=catalog,
        )
        self.assertTrue(warn_res.ok, warn_res.errors)
        self.assertEqual(warn_res.aliases, ("几点开门",))
        warn_joined = "\n".join(warn_res.warnings)
        self.assertIn("图片", warn_joined)
        self.assertIn("applicability", warn_joined)

        # Exceeding 1800 UTF-8 bytes, PII (phone/email/long digits), and one-off phrasing must block.
        oversized_md = (
            "---\n"
            'id: "opening-hours"\n'
            'title: "开馆时间"\n'
            "aliases:\n"
            '  - "几点开门"\n'
            'applicability: "常规开闭馆时间咨询"\n'
            "---\n"
            + ("馆藏开放时间说明" * 120)
            + "\n"
        )
        oversized_res = validate_preset_markdown(
            oversized_md,
            expected_preset_id="opening-hours",
            catalog=catalog,
        )
        self.assertFalse(oversized_res.ok)
        self.assertIn("1800", "\n".join(oversized_res.errors))

        policy_cat = PolicyCatalog.default()
        for label, bad_guard_md, expected_substr in (
            (
                "mobile",
                '---\nid: "opening-hours"\ntitle: "开馆时间"\naliases:\n  - "几点开门"\n'
                'applicability: "常规开闭馆时间咨询"\n---\n请联系管理员 13812345678。\n',
                "手机号",
            ),
            (
                "email",
                '---\nid: "opening-hours"\ntitle: "开馆时间"\naliases:\n  - "几点开门"\n'
                'applicability: "常规开闭馆时间咨询"\n---\n请发邮件至 reader@example.com 咨询。\n',
                "邮箱",
            ),
            (
                "long_digits",
                '---\nid: "opening-hours"\ntitle: "开馆时间"\naliases:\n  - "几点开门"\n'
                'applicability: "常规开闭馆时间咨询"\n---\n请核对学号 2024123456 信息。\n',
                "学号",
            ),
            (
                "one_off",
                '---\nid: "opening-hours"\ntitle: "开馆时间"\naliases:\n  - "几点开门"\n'
                'applicability: "常规开闭馆时间咨询"\n---\n已为您办理开放预约登记。\n',
                "一次性",
            ),
        ):
            guard_res = validate_preset_markdown(
                bad_guard_md,
                expected_preset_id="opening-hours",
                catalog=catalog,
                policy_catalog=policy_cat,
            )
            self.assertFalse(guard_res.ok, f"expected {label} to fail")
            self.assertIn(expected_substr, "\n".join(guard_res.errors), f"missing {label} msg")

        # Allowlisted official STU library email & phone pass PII guardrails cleanly.
        official_ok_md = (
            "---\n"
            'id: "opening-hours"\n'
            'title: "开馆时间"\n'
            "aliases:\n"
            '  - "几点开门"\n'
            'applicability: "常规开闭馆时间咨询"\n'
            "---\n"
            "如有疑问请致电 0754-86503212 或发邮件至 library@stu.edu.cn 咨询。\n"
        )
        official_res = validate_preset_markdown(
            official_ok_md,
            expected_preset_id="opening-hours",
            catalog=catalog,
            policy_catalog=policy_cat,
        )
        self.assertTrue(official_res.ok, official_res.errors)

    def test_preset_manual_edit_readonly_validate_save_and_hot_reload(self):
        from urllib.parse import urlencode

        reload_calls: list[int] = []

        def _reload_presets():
            reload_calls.append(1)
            self.app.state.support_responder.preset_catalog = PresetCatalog.from_corpus_dirs(
                self.corpus_dir,
                self.dynamic_presets_dir,
            )

        self.app.state.support_responder.reload_presets = _reload_presets

        # 1) The list links to the editor but does not expose the preset body for editing.
        list_resp = self.client.https_request(
            "GET",
            "/dashboard/admin/rag",
            query="tab=presets",
            headers=self.admin_auth,
        )
        self.assertEqual(list_resp.status_code, 200)
        self.assertNotIn('name="markdown_content"', list_resp.text)
        self.assertIn(
            "/dashboard/admin/rag/presets/edit?preset_id=opening-hours&tab=presets",
            list_resp.text,
        )

        # 2) Librarian cannot access preset editor.
        lib_resp = self.client.https_request(
            "GET",
            "/dashboard/admin/rag/presets/edit",
            query="preset_id=opening-hours",
            headers=self.librarian_auth,
        )
        self.assertEqual(lib_resp.status_code, 403)

        # 3) Admin opens preset editor with existing Markdown prefilled.
        edit_get = self.client.https_request(
            "GET",
            "/dashboard/admin/rag/presets/edit",
            query="preset_id=opening-hours&tab=presets",
            headers=self.admin_auth,
        )
        self.assertEqual(edit_get.status_code, 200)
        self.assertIn('name="markdown_content"', edit_get.text)
        self.assertIn("每天 8:00-22:30 开放。", edit_get.text)

        # 4) Missing Origin header fails CSRF check.
        csrf_fail = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/presets/edit",
            body=urlencode(
                {
                    "preset_id": "opening-hours",
                    "tab": "presets",
                    "action": "save",
                    "markdown_content": "invalid",
                }
            ).encode("utf-8"),
            headers={
                **self.admin_auth,
                "content-type": "application/x-www-form-urlencoded",
            },
        )
        self.assertEqual(csrf_fail.status_code, 403)

        # 5) Attempting to save invalid Markdown returns 422, refuses disk write, keeps user draft.
        invalid_md = (
            "---\n"
            "id: opening-hours\n"
            "title: 开馆时间\n"
            "aliases:\n"
            "  - 几点开门\n"
            "applicability: 常规开馆\n"
            "---\n"
            "#缺少空格\n"
            "未闭合 **加粗文本\n"
        )
        bad_save = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/presets/edit",
            body=urlencode(
                {
                    "preset_id": "opening-hours",
                    "tab": "presets",
                    "action": "save",
                    "revision": _editor_revision(edit_get.text),
                    "markdown_content": invalid_md,
                }
            ).encode("utf-8"),
            headers={
                **self.admin_auth,
                "origin": _PUBLIC_ORIGIN,
                "content-type": "application/x-www-form-urlencoded",
            },
        )
        self.assertEqual(bad_save.status_code, 422)
        self.assertIn("Markdown 格式校验未通过，未保存更改", bad_save.text)
        self.assertIn("缺少空格", bad_save.text)
        self.assertIn("加粗标记", bad_save.text)
        self.assertIn("未闭合 **加粗文本", bad_save.text)
        self.assertEqual(list(self.dynamic_presets_dir.glob("1.*.md")), [])
        self.assertEqual(reload_calls, [])

        # 6) Validate-only passes (200) without touching disk or reloading.
        valid_md = (
            "---\n"
            'id: "opening-hours"\n'
            'title: "开馆时间"\n'
            "aliases:\n"
            '  - "几点开门"\n'
            '  - "周日几点开馆"\n'
            'applicability: "常规开闭馆时间咨询"\n'
            "---\n"
            "## 日常开放时间\n\n"
            "每天 **7:30-22:30** 开放（手工修订版）。\n"
        )
        val_ok = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/presets/edit",
            body=urlencode(
                {
                    "preset_id": "opening-hours",
                    "tab": "presets",
                    "action": "validate",
                    "revision": _editor_revision(edit_get.text),
                    "markdown_content": valid_md,
                }
            ).encode("utf-8"),
            headers={
                **self.admin_auth,
                "origin": _PUBLIC_ORIGIN,
                "content-type": "application/x-www-form-urlencoded",
            },
        )
        self.assertEqual(val_ok.status_code, 200)
        self.assertIn("Markdown 与 Frontmatter 校验通过", val_ok.text)
        self.assertIn("周日几点开馆", val_ok.text)
        self.assertEqual(list(self.dynamic_presets_dir.glob("1.*.md")), [])
        self.assertEqual(reload_calls, [])

        # 7) Valid save writes dynamic overlay, hot-reloads catalog, leaves static file untouched.
        static_before = (self.corpus_dir / "1. 开馆时间.md").read_text(encoding="utf-8")
        save_ok = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/presets/edit",
            body=urlencode(
                {
                    "preset_id": "opening-hours",
                    "tab": "presets",
                    "action": "save",
                    "revision": _editor_revision(val_ok.text),
                    "markdown_content": valid_md,
                }
            ).encode("utf-8"),
            headers={
                **self.admin_auth,
                "origin": _PUBLIC_ORIGIN,
                "content-type": "application/x-www-form-urlencoded",
            },
        )
        self.assertEqual(save_ok.status_code, 303)
        self.assertIn("result=preset-saved", save_ok.headers["location"])
        self.assertIn("tab=presets", save_ok.headers["location"])
        self.assertEqual(len(reload_calls), 1)
        self.assertEqual((self.corpus_dir / "1. 开馆时间.md").read_text(encoding="utf-8"), static_before)

        dyn_files = list(self.dynamic_presets_dir.glob("1.*.md"))
        self.assertEqual(len(dyn_files), 1)
        self.assertIn("手工修订版", dyn_files[0].read_text(encoding="utf-8"))

        reloaded_hit = self.app.state.support_responder.preset_catalog.match_exact("周日几点开馆")
        self.assertIsNotNone(reloaded_hit)
        assert reloaded_hit is not None
        self.assertIn("手工修订版", reloaded_hit.body)

        after_list = self.client.https_request(
            "GET",
            "/dashboard/admin/rag",
            query="tab=presets&result=preset-saved",
            headers=self.admin_auth,
        )
        self.assertEqual(after_list.status_code, 200)
        self.assertIn("固定答案卡片已通过 Markdown 校验并保存，已热重载生效。", after_list.text)
        self.assertIn("动态热更", after_list.text)
        self.assertIn("周日几点开馆", after_list.text)

    def test_preset_manual_edit_blocks_1800_bytes_pii_and_oneoff_with_policy_allowlist(self):
        from urllib.parse import urlencode

        reload_calls: list[int] = []
        self.app.state.support_responder.reload_presets = lambda: reload_calls.append(1)

        # Configure dynamic PolicyCatalog with a custom official email domain & phone regex.
        policies_dir = Path(self.tmpdir.name) / "policies"
        policies_dir.mkdir(exist_ok=True)
        (policies_dir / "preset_and_redaction_guardrails.md").write_text(
            render_policy_markdown(
                policy_id="preset_and_redaction_guardrails",
                title="预设防泄漏与官方白名单",
                slot="preset_and_redaction_guardrails",
                required=True,
                enabled=True,
                config={
                    "official_phone_patterns": [r"0754-8650\d{4}"],
                    "eval_preserve_phone_patterns": [r"0754-8650\d{4}"],
                    "official_emails": ["libdesk@example.edu.cn"],
                    "official_email_domains": [],
                    "official_email_domain_prefixes": [],
                    "one_off_phrases": ["已为您办理"],
                },
            ),
            encoding="utf-8",
        )
        self.app.state.support_responder.policy_catalog = PolicyCatalog.from_dir(policies_dir)
        editor = self.client.https_request(
            "GET", "/dashboard/admin/rag/presets/edit", query="preset_id=opening-hours", headers=self.admin_auth
        )
        revision = _editor_revision(editor.text)

        blocked_cases = (
            (
                "over_1800b",
                '---\nid: "opening-hours"\ntitle: "开馆时间"\naliases:\n  - "几点开门"\n'
                'applicability: "常规开闭馆时间咨询"\n---\n' + ("开馆说明" * 300) + "\n",
                "1800",
            ),
            (
                "mobile",
                '---\nid: "opening-hours"\ntitle: "开馆时间"\naliases:\n  - "几点开门"\n'
                'applicability: "常规开闭馆时间咨询"\n---\n请联系 13900139000。\n',
                "手机号",
            ),
            (
                "email",
                '---\nid: "opening-hours"\ntitle: "开馆时间"\naliases:\n  - "几点开门"\n'
                'applicability: "常规开闭馆时间咨询"\n---\n请发邮件到 reader@gmail.com。\n',
                "邮箱",
            ),
            (
                "long_digits",
                '---\nid: "opening-hours"\ntitle: "开馆时间"\naliases:\n  - "几点开门"\n'
                'applicability: "常规开闭馆时间咨询"\n---\n工号 2024998877。\n',
                "学号",
            ),
            (
                "one_off",
                '---\nid: "opening-hours"\ntitle: "开馆时间"\naliases:\n  - "几点开门"\n'
                'applicability: "常规开闭馆时间咨询"\n---\n已为您办理加急登记。\n',
                "一次性",
            ),
        )
        for label, bad_md, expected_msg in blocked_cases:
            for action in ("validate", "save"):
                resp = self.client.https_request(
                    "POST",
                    "/dashboard/admin/rag/presets/edit",
                    body=urlencode(
                        {
                            "mode": "edit",
                            "preset_id": "opening-hours",
                            "tab": "presets",
                            "action": action,
                            "revision": revision,
                            "markdown_content": bad_md,
                        }
                    ).encode("utf-8"),
                    headers={
                        **self.admin_auth,
                        "origin": _PUBLIC_ORIGIN,
                        "content-type": "application/x-www-form-urlencoded",
                    },
                )
                self.assertEqual(resp.status_code, 422, f"{label}/{action} expected 422")
                self.assertIn(expected_msg, resp.text, f"{label}/{action} missing hint")
        self.assertEqual(list(self.dynamic_presets_dir.glob("1.*.md")), [])
        self.assertEqual(reload_calls, [])

        # Dynamic PolicyCatalog allowlisted email & phone must be accepted when saving edit.
        allowlisted_md = (
            "---\n"
            'id: "opening-hours"\n'
            'title: "开馆时间"\n'
            "aliases:\n"
            '  - "几点开门"\n'
            'applicability: "常规开闭馆时间咨询"\n'
            "---\n"
            "总服务台电话 0754-86503212，咨询邮箱 libdesk@example.edu.cn。\n"
        )
        save_resp = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/presets/edit",
            body=urlencode(
                {
                    "mode": "edit",
                    "preset_id": "opening-hours",
                    "tab": "presets",
                    "action": "save",
                    "revision": revision,
                    "markdown_content": allowlisted_md,
                }
            ).encode("utf-8"),
            headers={
                **self.admin_auth,
                "origin": _PUBLIC_ORIGIN,
                "content-type": "application/x-www-form-urlencoded",
            },
        )
        self.assertEqual(save_resp.status_code, 303)
        self.assertIn("result=preset-saved", save_resp.headers["location"])
        self.assertEqual(len(reload_calls), 1)

    def test_malformed_yaml_and_non_utf8_md_do_not_crash_rag_listing(self):
        # Write broken YAML and invalid UTF-8 files across Tier 2, Preset, Background, and Staged.
        (self.corpus_dir / "0. 坏掉的语料.md").write_text(
            "---\ntitle: [unclosed\n---\n\n正文。\n",
            encoding="utf-8",
        )
        (self.corpus_dir / "0. 非UTF8语料.md").write_bytes(b"\xff\xfe\x80\x81invalid")
        (self.corpus_dir / "1. 坏掉的卡片.md").write_text(
            "---\nid: broken-card\ntitle: [unclosed\n---\n\n正文。\n",
            encoding="utf-8",
        )
        (self.corpus_dir / "9. 非UTF8背景.md").write_bytes(b"\x80\x81\x82")
        (self.staged_dir / "2026-11-30_bad_yaml.md").write_text(
            "---\ntitle: [broken\n---\n\n正文。\n",
            encoding="utf-8",
        )
        (self.staged_dir / "2026-11-30_bad_utf8.md").write_bytes(b"\xff\xfe\x00\x80")

        # Raw upload with malformed YAML frontmatter must also not crash.
        raw_bad = save_uploaded_markdown_files(
            self.staged_dir,
            [("bad_upload.md", b"---\ntitle: [broken\n---\n\nbody text\n")],
            clean_obsidian=False,
        )
        self.assertEqual(raw_bad["saved"], 1)

        resp = self.client.https_request("GET", "/dashboard/admin/rag", headers=self.admin_auth)
        self.assertEqual(resp.status_code, 200)
        # Healthy documents still render cleanly.
        self.assertIn("0. 常见问题.md", resp.text)
        self.assertIn("开馆时间", resp.text)
        self.assertIn("本馆简介", resp.text)
        # Broken documents render with safe error badges instead of crashing 500.
        self.assertIn("YAML Frontmatter 解析失败", resp.text)
        self.assertIn("非 UTF-8 编码，无法读取", resp.text)
        self.assertIn("0. 坏掉的语料.md", resp.text)
        self.assertIn("1. 坏掉的卡片.md", resp.text)
        self.assertIn("2026-11-30_bad_utf8.md", resp.text)

    def test_editing_empty_content_staged_article_clears_flag_makes_promotable_and_resists_resync(self):
        store = ArticleArchiveStore(self.staged_dir)
        batch = {
            "origin_source": "freepublish",
            "items": [
                {
                    "article_id": "pub-poster-1",
                    "update_time": 1764460800,
                    "content": {
                        "news_item": [
                            {
                                "title": "讲座海报通知",
                                "author": "汕大图书馆",
                                "content": "<p><img data-src='https://mmbiz.qpic.cn/p.png'/></p>",
                                "url": "https://mp.weixin.qq.com/s/poster-edit",
                            }
                        ]
                    },
                }
            ],
        }
        summary = store.ingest_articles(normalize_wechat_article_items(batch))
        fname = summary.processed[0]["filename"]

        # Before editing: marked empty_content=True, not promotable.
        inv_before = load_rag_document_inventory(
            corpus_dir=self.corpus_dir,
            dynamic_presets_dir=self.dynamic_presets_dir,
            index_dir=self.index_dir,
            staged_dir=self.staged_dir,
        )
        self.assertEqual(len(inv_before.staged_docs), 1)
        self.assertTrue(inv_before.staged_docs[0].empty_content)

        # Librarian appends real body text without manually touching `empty_content: true`.
        original_md = (self.staged_dir / fname).read_text(encoding="utf-8")
        self.assertIn("empty_content: true", original_md)
        edited_md = original_md + "\n## 讲座安排\n\n本周五下午 3 点在图书馆报告厅举行。\n"
        ok, validation = save_edited_staged_markdown_file(self.staged_dir, fname, edited_md)
        self.assertTrue(ok)
        self.assertIsNotNone(validation)

        # Frontmatter on disk must now have empty_content: false, and article is promotable.
        updated_disk = (self.staged_dir / fname).read_text(encoding="utf-8")
        self.assertIn("empty_content: false", updated_disk)
        self.assertNotIn("empty_content: true", updated_disk)

        inv_after = load_rag_document_inventory(
            corpus_dir=self.corpus_dir,
            dynamic_presets_dir=self.dynamic_presets_dir,
            index_dir=self.index_dir,
            staged_dir=self.staged_dir,
        )
        self.assertFalse(inv_after.staged_docs[0].empty_content)

        page = self.client.https_request(
            "GET", "/dashboard/admin/rag", query="tab=staged", headers=self.admin_auth
        )
        self.assertEqual(page.status_code, 200)
        self.assertIn('action="/dashboard/admin/rag/staged/promote"', page.text)

        # Subsequent WeChat re-sync must NOT overwrite the librarian's edits.
        resync = store.ingest_articles(normalize_wechat_article_items(batch))
        self.assertEqual((resync.created, resync.updated, resync.skipped), (0, 0, 1))
        self.assertIn("本周五下午 3 点在图书馆报告厅举行", (self.staged_dir / fname).read_text(encoding="utf-8"))

        # Deleting via dashboard writes a deleted tombstone so re-sync does not resurrect it.
        self.assertTrue(delete_staged_markdown_file(self.staged_dir, fname))
        resync_after_del = store.ingest_articles(normalize_wechat_article_items(batch))
        self.assertEqual((resync_after_del.created, resync_after_del.updated, resync_after_del.skipped), (0, 0, 1))
        self.assertEqual(list(self.staged_dir.glob("*.md")), [])

    def test_staged_edit_rolls_back_when_manifest_replace_fails(self):
        from urllib.parse import urlencode

        archive = ArticleArchiveStore(self.staged_dir)
        article = {"article_id": "guide", "title": "借阅须知", "content": "<p>上游原正文</p>"}
        batch = {"articles": [article]}
        filename = archive.ingest_articles(normalize_wechat_article_items(batch)).processed[0]["filename"]
        target = self.staged_dir / filename
        before = {file.name: file.read_bytes() for file in self.staged_dir.iterdir()}
        path = "/dashboard/admin/rag/staged/edit"

        def open_editor():
            response = self.client.https_request(
                "GET", path, query=urlencode({"filename": filename}), headers=self.admin_auth,
            )
            self.assertEqual(response.status_code, 200)
            return _editor_revision(response.text)

        def submit(revision, markdown):
            return self.client.https_request(
                "POST", path,
                body=urlencode({
                    "filename": filename, "action": "save", "revision": revision, "markdown_content": markdown,
                }).encode(),
                headers={
                    **self.admin_auth, "origin": _PUBLIC_ORIGIN, "content-type": "application/x-www-form-urlencoded",
                },
            )

        real_replace = os.replace

        def fail_manifest_replace(source, target):
            if target == archive.manifest_path:
                raise OSError("manifest replace failed")
            return real_replace(source, target)

        revision = open_editor()
        draft = before[filename].decode("utf-8").replace("上游原正文", "馆员编辑正文")
        with patch("support_backend.shared.os.replace", side_effect=fail_manifest_replace):
            failed = submit(revision, draft)

        self.assertEqual({file.name: file.read_bytes() for file in self.staged_dir.iterdir()}, before)
        self.assertEqual(failed.status_code, 500)
        self.assertIn("保存失败", failed.text)
        self.assertIn("馆员编辑正文", failed.text)
        self.assertEqual(_editor_revision(failed.text), revision)

        article["content"] = "<p>上游更新正文</p>"
        self.assertEqual(archive.ingest_articles(normalize_wechat_article_items(batch)).updated, 1)
        updated = target.read_text(encoding="utf-8")
        self.assertIn("上游更新正文", updated)

        saved = submit(open_editor(), updated.replace("上游更新正文", "馆员编辑正文"))
        self.assertEqual(saved.status_code, 303)
        self.assertIn("result=edited", saved.headers["location"])
        after_save = target.read_bytes()
        self.assertIn("馆员编辑正文".encode("utf-8"), after_save)

        article["content"] = "<p>上游再次更新正文</p>"
        resync = archive.ingest_articles(normalize_wechat_article_items(batch))
        self.assertEqual(resync.processed[0]["status"], "skipped_edited")
        self.assertEqual(target.read_bytes(), after_save)

    def test_staged_removal_restores_the_batch_when_manifest_replace_fails(self):
        batch = {"articles": [
            {"article_id": "first", "title": "入馆须知", "content": "<p>原正文一</p>"},
            {"article_id": "second", "title": "借阅通知", "content": "<p>原正文二</p>"},
        ]}
        real_replace = os.replace
        for remove, state in (
            (delete_staged_markdown_files, "deleted"),
            (mark_staged_files_promoted, "promoted"),
        ):
            with self.subTest(state=state):
                root = self.staged_dir / state
                archive = ArticleArchiveStore(root)
                records = normalize_wechat_article_items(batch)
                names = [row["filename"] for row in archive.ingest_articles(records).processed]
                before = {path.name: path.read_bytes() for path in root.iterdir()}

                def fail_manifest_replace(source, target):
                    if target == archive.manifest_path:
                        raise OSError("manifest replace failed")
                    return real_replace(source, target)

                with patch("support_backend.shared.os.replace", side_effect=fail_manifest_replace):
                    with self.assertRaisesRegex(OSError, "manifest replace failed"):
                        remove(root, names)

                self.assertEqual({path.name: path.read_bytes() for path in root.iterdir()}, before)
                self.assertEqual(archive.ingest_articles(records).unchanged, 2)

                self.assertEqual(remove(root, [*names, names[0], "missing.md"]), 2)
                resync = archive.ingest_articles(records)
                self.assertEqual([row["status"] for row in resync.processed], [f"skipped_{state}"] * 2)
                self.assertEqual({path.name for path in root.iterdir()}, {"manifest.json", "sync-runs.jsonl"})

    def test_batch_delete_keeps_failed_file_and_tombstones_successful_file(self):
        archive = ArticleArchiveStore(self.staged_dir)
        batch = {"articles": [
            {"article_id": "remove", "title": "入馆须知", "content": "<p>可删除正文</p>"},
            {"article_id": "keep", "title": "借阅通知", "content": "<p>应保留正文</p>"},
        ]}
        records = normalize_wechat_article_items(batch)
        removed, kept = (self.staged_dir / row["filename"] for row in archive.ingest_articles(records).processed)
        kept_contents = kept.read_bytes()
        real_rename = os.rename

        def fail_one_rename(source, target):
            if source == kept:
                raise PermissionError("cannot move staged file")
            return real_rename(source, target)

        with patch("support_backend.dashboard_rag.os.rename", side_effect=fail_one_rename):
            self.assertEqual(delete_staged_markdown_files(self.staged_dir, [removed.name, kept.name]), 1)

        resync = archive.ingest_articles(records)
        self.assertEqual([row["status"] for row in resync.processed], ["skipped_deleted", "unchanged"])
        self.assertFalse(removed.exists())
        self.assertEqual(kept.read_bytes(), kept_contents)

    def test_validate_preset_markdown_allows_hr_and_numeric_ref_blocks_js_autolink_and_dead_css_removed(self):
        catalog = PresetCatalog.from_corpus_dirs(self.corpus_dir, self.dynamic_presets_dir)
        valid_md = (
            "---\n"
            'id: "opening-hours"\n'
            'title: "开馆时间"\n'
            "aliases:\n"
            '  - "几点开门"\n'
            'applicability: "常规开馆时间"\n'
            "---\n"
            "#102 自习室开放时间为 8:00-22:30。\n\n"
            "***\n\n"
            "请前往 #102 或二楼阅览区。\n"
        )
        ok_res = validate_preset_markdown(valid_md, expected_preset_id="opening-hours", catalog=catalog)
        self.assertTrue(ok_res.ok, ok_res.errors)

        js_autolink_md = (
            "---\n"
            'id: "opening-hours"\n'
            'title: "开馆时间"\n'
            "aliases:\n"
            '  - "几点开门"\n'
            'applicability: "测试"\n'
            "---\n"
            "点击 <javascript:alert(1)> 查看详情。\n"
            "或 [点此](<javascript:alert(2)>)\n"
        )
        bad_res = validate_preset_markdown(js_autolink_md, expected_preset_id="opening-hours", catalog=catalog)
        self.assertFalse(bad_res.ok)
        self.assertTrue(any("javascript:" in err for err in bad_res.errors))

        self.assertNotIn(".rag-doc-meta", RAG_DOCS_EXTRA_CSS)
        self.assertNotIn(".rag-applicability", RAG_DOCS_EXTRA_CSS)

    def test_raw_markdown_is_complete_in_corpus_dialogs_and_selected_staged_detail(self):
        from urllib.parse import urlencode

        long_tier2_body = (
            "## 第一节 借阅指南\n\n"
            + ("桑浦山与东海岸馆区借阅规定详情说明。" * 45)
            + "\n\n## 第二节 尾部补充\n\nTIER2_TAIL_MARKER_9876\n"
        )
        (self.corpus_dir / "0. 长篇制度汇编.md").write_text(
            '---\ntitle: "长篇制度汇编"\nsource: "https://www.lib.stu.edu.cn/rules"\n---\n\n'
            + long_tier2_body,
            encoding="utf-8",
        )
        long_bg_body = ("本馆馆史沿革背景资料。" * 450) + "\nBG_TAIL_MARKER_1111\n"
        (self.corpus_dir / "9. 长篇馆史.md").write_text(
            '---\ntitle: "长篇馆史"\n---\n\n' + long_bg_body,
            encoding="utf-8",
        )
        long_staged_md = (
            '---\ntitle: "长篇暂存推文"\nsource: "https://mp.weixin.qq.com/s/long-staged"\n---\n\n'
            "## 活动详情\n\n"
            + ("图书馆专题展览与学术沙龙活动详细介绍内容。" * 40)
            + "\n\n## 报名方式\n\nSTAGED_TAIL_MARKER_5432\n"
        ).encode("utf-8")
        outcome = save_uploaded_markdown_files(
            self.staged_dir,
            [("long_staged.md", long_staged_md)],
            clean_obsidian=False,
        )
        self.assertEqual(outcome["saved"], 1)

        page = self.client.https_request("GET", "/dashboard/admin/rag", headers=self.admin_auth)
        self.assertEqual(page.status_code, 200)
        html_text = page.text

        raw_panes = [part.split("</pre>", 1)[0] for part in html_text.split('<pre class="rag-md-pre">')[1:]]
        for body in (long_tier2_body, long_bg_body):
            self.assertTrue(any(body.rstrip() in pane for pane in raw_panes))
        self.assertNotIn("STAGED_TAIL_MARKER_5432", html_text)
        self.assertNotIn("仅预览前段，已省略", html_text)

        selected = self.client.https_request(
            "GET", "/dashboard/admin/rag/staged/edit",
            query=urlencode({"filename": outcome["files"][0]}), headers=self.admin_auth,
        )
        self.assertEqual(selected.status_code, 200)
        self.assertIn("## 报名方式\n\nSTAGED_TAIL_MARKER_5432", selected.text)
        self.assertNotIn("仅预览前段，已省略", selected.text)

        searched = self.client.https_request(
            "GET",
            "/dashboard/admin/rag",
            query="tab=tier2&q=TIER2_TAIL_MARKER_9876",
            headers=self.admin_auth,
        )
        self.assertEqual(searched.status_code, 200)
        self.assertIn("长篇制度汇编", searched.text)
        self.assertNotIn("0. 常见问题.md", searched.text)
        self.assertIn(
            "TIER2_TAIL_MARKER_9876",
            "".join(
                seg.split("</pre>", 1)[0]
                for seg in searched.text.split('<pre class="rag-md-pre">')[1:]
            ),
        )

    def test_corrupt_manifest_redirects_manifest_corrupt_across_all_6_rag_post_routes(self):
        from urllib.parse import urlencode

        staged_name = "2026-12-01_corrupt_test.md"
        staged_md = "---\ntitle: 测试暂存文档\n---\n\n这是暂存正文内容，长度足够通过分流检查。\n"
        (self.staged_dir / staged_name).write_text(staged_md, encoding="utf-8")
        # Corrupt manifest.json so ArticleArchiveStore raises ArticleArchiveError
        (self.staged_dir / "manifest.json").write_text("{corrupt-json", encoding="utf-8")

        post_headers = {
            **self.admin_auth,
            "origin": "https://dashboard.example.test",
            "content-type": "application/x-www-form-urlencoded",
        }

        # 1) /dashboard/admin/rag/upload
        mp_body, mp_ct = _multipart_body(
            fields={"clean_obsidian": "0"},
            files=[("files", "new_doc.md", b"---\ntitle: New\n---\n\nBody text.\n")],
        )
        r_upload = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/upload",
            body=mp_body,
            headers={**self.admin_auth, "origin": "https://dashboard.example.test", "content-type": mp_ct},
        )
        self.assertEqual(r_upload.status_code, 303)
        self.assertIn("result=manifest-corrupt", r_upload.headers["location"])

        # 2) /dashboard/admin/rag/staged/delete
        r_del = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/staged/delete",
            body=urlencode({"filename": staged_name, "tab": "staged"}).encode(),
            headers=post_headers,
        )
        self.assertEqual(r_del.status_code, 303)
        self.assertIn("result=manifest-corrupt", r_del.headers["location"])

        # 3) /dashboard/admin/rag/staged/delete-batch
        r_del_batch = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/staged/delete-batch",
            body=urlencode({"filename": staged_name, "tab": "staged"}).encode(),
            headers=post_headers,
        )
        self.assertEqual(r_del_batch.status_code, 303)
        self.assertIn("result=manifest-corrupt", r_del_batch.headers["location"])

        # 4) /dashboard/admin/rag/staged/edit (action=save)
        r_edit = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/staged/edit",
            body=urlencode(
                {
                    "filename": staged_name,
                    "tab": "staged",
                    "action": "save",
                    "markdown_content": staged_md + "\n补充内容。\n",
                }
            ).encode(),
            headers=post_headers,
        )
        self.assertEqual(r_edit.status_code, 303)
        self.assertIn("result=manifest-corrupt", r_edit.headers["location"])

        # 5) /dashboard/admin/rag/staged/promote
        r_prom = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/staged/promote",
            body=urlencode({"filename": staged_name, "target": "background", "tab": "staged"}).encode(),
            headers=post_headers,
        )
        self.assertEqual(r_prom.status_code, 303)
        self.assertIn("result=manifest-corrupt", r_prom.headers["location"])

        # 6) /dashboard/admin/rag/staged/promote-batch
        r_prom_batch = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/staged/promote-batch",
            body=urlencode({"filename": staged_name, "target": "background", "tab": "staged"}).encode(),
            headers=post_headers,
        )
        self.assertEqual(r_prom_batch.status_code, 303)
        self.assertIn("result=manifest-corrupt", r_prom_batch.headers["location"])

        # Notice page renders clear Chinese error message for result=manifest-corrupt
        notice_page = self.client.https_request(
            "GET",
            "/dashboard/admin/rag",
            query="tab=staged&result=manifest-corrupt",
            headers=self.admin_auth,
        )
        self.assertEqual(notice_page.status_code, 200)
        self.assertIn("manifest.json", notice_page.text)
        self.assertIn("损坏", notice_page.text)

    def test_crlf_frontmatter_and_alias_conflict_error_card_raw_markdown(self):
        from support_backend.dashboard_rag import _clear_empty_content_frontmatter

        crlf_md = (
            "---\r\n"
            'title: "Windows CRLF 制度文档"\r\n'
            "empty_content: true\r\n"
            'source: "https://www.lib.stu.edu.cn/crlf"\r\n'
            "---\r\n\r\n"
            + ("这是 Windows 换行符正文内容。" * 40)
            + "\r\nCRLF_TAIL_MARKER\r\n"
        )
        cleared_md, changed = _clear_empty_content_frontmatter(crlf_md, title="Windows CRLF 制度文档")
        self.assertTrue(changed)
        self.assertIn("empty_content: false", cleared_md)

        # 2) Alias-conflict preset error card populates raw_markdown from doc.source_path
        conflict_content = (
            "---\n"
            'id: "conflict-hours"\n'
            'title: "冲突开馆时间"\n'
            "aliases:\n"
            '  - "几点开门"\n'
            'applicability: "测试别名冲突"\n'
            "---\n"
            "这是别名冲突卡片的原始正文内容。\n"
        )
        (self.corpus_dir / "1. 冲突开馆时间.md").write_text(conflict_content, encoding="utf-8")
        inv = load_rag_document_inventory(
            corpus_dir=self.corpus_dir,
            dynamic_presets_dir=self.dynamic_presets_dir,
        )
        conflict_cards = [p for p in inv.preset_cards if p.parse_error]
        self.assertEqual(len(conflict_cards), 1)
        self.assertIn("冲突", conflict_cards[0].parse_error)
        expected_raw = (self.corpus_dir / conflict_cards[0].file_name).read_text(encoding="utf-8")
        self.assertTrue(conflict_cards[0].raw_markdown)
        self.assertEqual(conflict_cards[0].raw_markdown, expected_raw)

    def test_save_edited_staged_file_blocks_toctou_resurrection_and_tombstone_clobber(self):
        from unittest.mock import patch
        import support_backend.dashboard_rag as dashboard_rag_mod

        archive = ArticleArchiveStore(self.staged_dir)
        fname = "2026-12-02_toctou_race.md"
        original_md = (
            "---\n"
            'title: "并发删除竞态测试"\n'
            'source: "https://mp.weixin.qq.com/s/toctou1"\n'
            "---\n\n"
            "原始正文内容。\n"
        )
        edited_md = (
            "---\n"
            'title: "并发删除竞态测试（修订）"\n'
            'source: "https://mp.weixin.qq.com/s/toctou1"\n'
            "---\n\n"
            "修订后的正文内容。\n"
        )
        (self.staged_dir / fname).write_text(original_md, encoding="utf-8")
        archive.upsert_staged_entries(
            {
                "freepublish:toctou1:0": {
                    "doc_key": "freepublish:toctou1:0",
                    "title": "并发删除竞态测试",
                    "filename": fname,
                    "state": "staged",
                }
            }
        )

        # 1) Simulate concurrent delete happening after pre-lock validation and before acquiring store.locked()
        real_validate = dashboard_rag_mod.validate_staged_markdown

        def validate_then_concurrent_delete(raw_markdown: str, *, filename: str = ""):
            result = real_validate(raw_markdown, filename=filename)
            self.assertTrue(delete_staged_markdown_file(self.staged_dir, fname))
            return result

        with patch.object(
            dashboard_rag_mod,
            "validate_staged_markdown",
            side_effect=validate_then_concurrent_delete,
        ):
            ok, validation = save_edited_staged_markdown_file(self.staged_dir, fname, edited_md)

        self.assertFalse(ok)
        self.assertIsNone(validation)
        # File must NOT be resurrected on disk and tombstone must stay "deleted".
        self.assertFalse((self.staged_dir / fname).exists())
        manifest_after = archive.load_manifest()
        self.assertEqual(manifest_after["freepublish:toctou1:0"]["state"], "deleted")

        # 2) Even if a file still exists on disk while manifest holds a promoted/deleted tombstone,
        # save_edited_staged_markdown_file must refuse without overwriting file or clobbering tombstone.
        for tombstone_state in ("promoted", "deleted"):
            t_fname = f"2026-12-02_tombstone_{tombstone_state}.md"
            t_key = f"freepublish:{tombstone_state}_doc:0"
            (self.staged_dir / t_fname).write_text(original_md, encoding="utf-8")
            archive.upsert_staged_entries(
                {
                    t_key: {
                        "doc_key": t_key,
                        "title": "墓碑文档",
                        "filename": t_fname,
                        "state": tombstone_state,
                    }
                }
            )
            ok2, val2 = save_edited_staged_markdown_file(self.staged_dir, t_fname, edited_md)
            self.assertFalse(ok2)
            self.assertIsNone(val2)
            self.assertEqual((self.staged_dir / t_fname).read_text(encoding="utf-8"), original_md)
            self.assertEqual(archive.load_manifest()[t_key]["state"], tombstone_state)

    def test_rag_remove_buttons_unified_far_right_layout_and_staged_batch_scope(self):
        outcome = save_uploaded_markdown_files(
            self.staged_dir,
            [("right_align.md", b"---\ntitle: \"\xe5\x8f\xb3\xe5\xaf\xb9\xe9\xbd\x90\xe6\xb5\x8b\xe8\xaf\x95\"\n---\n\n\xe6\xad\xa3\xe6\x96\x87\xe5\x86\x85\xe5\xae\xb9\xe3\x80\x82\n")],
            clean_obsidian=False,
        )
        self.assertEqual(outcome["saved"], 1)

        page = self.client.https_request(
            "GET", "/dashboard/admin/rag", query="tab=staged", headers=self.admin_auth
        )
        self.assertEqual(page.status_code, 200)
        self.assertIn('data-rag-batch-scope="staged"', page.text)
        self.assertIn("<summary aria-label=\"移除\"", page.text)
        self.assertIn("<summary>批量移除<span", page.text)
        # Remove button is the rightmost element inside .rag-row-actions (after promote menu).
        promote_pos = page.text.index('class="rag-promote-menu"')
        row_remove_pos = page.text.index("<summary aria-label=\"移除\"")
        self.assertLess(promote_pos, row_remove_pos)
        # CSS pins .rag-row-actions to the far right and styles remove trigger as red-bordered xs button.
        self.assertIn("margin-left: auto;", RAG_DOCS_EXTRA_CSS)
        self.assertIn("justify-content: flex-end;", RAG_DOCS_EXTRA_CSS)
        self.assertIn("flex: 1 1 0;", RAG_DOCS_EXTRA_CSS)
        self.assertIn("border: 1px solid var(--rust-border);", RAG_DOCS_EXTRA_CSS)
        self.assertIn("min-height: 28px;", RAG_DOCS_EXTRA_CSS)


if __name__ == "__main__":
    unittest.main()
