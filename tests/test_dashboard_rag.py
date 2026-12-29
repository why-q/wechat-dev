"""Tests for admin RAG document library visualization and `.md` upload endpoints."""

from __future__ import annotations

import json
import unittest
from pathlib import Path
from unittest.mock import patch
from support_backend.articles import ArticleArchiveStore, normalize_wechat_article_items
from support_backend.dashboard_rag import (
    delete_staged_markdown_file,
    load_rag_document_inventory,
    save_edited_staged_markdown_file,
    save_uploaded_markdown_files,
    validate_staged_markdown,
)
from support_backend.obsidian_cleaner import (
    clean_obsidian_clipper_markdown,
    safe_obsidian_output_filename,
)

if __package__:
    from tests._dashboard_rag_fixtures import (
        _DashboardRagTestsSupport,
        _HttpsASGIClient,
        _PUBLIC_ORIGIN,
        _basic_header,
        _editor_revision,
        _multipart_body,
    )
else:
    from _dashboard_rag_fixtures import (
        _DashboardRagTestsSupport,
        _HttpsASGIClient,
        _PUBLIC_ORIGIN,
        _basic_header,
        _editor_revision,
        _multipart_body,
    )

class DashboardRagTests(_DashboardRagTestsSupport):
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

if __name__ == "__main__":
    from test_dashboard_rag_preset_and_validation import DashboardRagTestsPresetAndValidation as _DashboardRagTestsPresetAndValidation
    from test_dashboard_rag_manifest_and_batch_operations import DashboardRagTestsManifestAndBatchOperations as _DashboardRagTestsManifestAndBatchOperations
    unittest.main()
