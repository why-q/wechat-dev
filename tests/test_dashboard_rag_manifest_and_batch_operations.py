from __future__ import annotations

import os
import unittest
from unittest.mock import patch
from support_backend.articles import ArticleArchiveStore, normalize_wechat_article_items
from support_backend.dashboard_rag import (
    RAG_DOCS_EXTRA_CSS,
    delete_staged_markdown_file,
    delete_staged_markdown_files,
    load_rag_document_inventory,
    mark_staged_files_promoted,
    save_edited_staged_markdown_file,
    save_uploaded_markdown_files,
    validate_preset_markdown,
)
from support_backend.presets import PresetCatalog

if __package__:
    from tests._dashboard_rag_fixtures import (
        _DashboardRagTestsSupport,
        _PUBLIC_ORIGIN,
        _editor_revision,
        _multipart_body,
    )
else:
    from _dashboard_rag_fixtures import (
        _DashboardRagTestsSupport,
        _PUBLIC_ORIGIN,
        _editor_revision,
        _multipart_body,
    )

class DashboardRagTestsManifestAndBatchOperations(_DashboardRagTestsSupport):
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
