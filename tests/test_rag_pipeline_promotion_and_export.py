from __future__ import annotations

import threading
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlencode
from support_backend import rag_pipeline
from support_backend.dashboard_rag import save_uploaded_markdown_files
from support_backend.rag_pipeline import export_dynamic_corpus

if __package__:
    from tests._rag_pipeline_fixtures import (
        _RagPromotionPipelineTestsSupport,
    )
else:
    from _rag_pipeline_fixtures import (
        _RagPromotionPipelineTestsSupport,
    )

class RagPromotionPipelineTestsPromotionAndExport(_RagPromotionPipelineTestsSupport):
    def test_promote_staged_to_tier2_triggers_async_rebuild_and_hot_reload(self):
        saved = save_uploaded_markdown_files(
            self.staged_dir,
            [
                (
                    "24h.md",
                    b"---\ntitle: \"\xe5\xbc\x80\xe6\x94\xbe24\xe5\xb0\x8f\xe6\x97\xb6\xe9\x98\x85\xe8\xa7\x88\xe5\x8c\xba\"\n"
                    b"source: \"https://mp.weixin.qq.com/s/24h\"\n---\n\n## \xe5\xbc\x80\xe6\x94\xbe\xe6\x97\xb6\xe9\x97\xb4\n\n\xe5\x85\xa8\xe5\xa4\xa9\xe5\xbc\x80\xe6\x94\xbe\xe3\x80\x82\n",
                )
            ],
            clean_obsidian=False,
        )
        fname = saved["files"][0]

        resp = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/staged/promote",
            body=urlencode({"filename": fname, "target": "tier2", "tab": "staged"}).encode("utf-8"),
            headers=self.admin_headers,
        )
        self.assertEqual(resp.status_code, 303)
        self.assertIn("result=promoted-tier2", resp.headers["location"])
        self.assertIn("tab=tier2", resp.headers["location"])

        status = self.manager.wait_for_idle(timeout=5.0)
        self.assertEqual(status.state, "succeeded")
        self.assertEqual(status.doc_count, 2)
        self.assertEqual(len(self.build_calls), 1)
        self.assertEqual(len(self.reload_calls), 1)
        self.assertEqual(list(self.staged_dir.glob("*.md")), [])

        promoted_files = list(self.dynamic_corpus_dir.glob("0.*.md"))
        self.assertEqual(len(promoted_files), 1)

        # Page should now display the dynamic 0. doc and live rebuilt index status.
        page = self.client.https_request(
            "GET",
            "/dashboard/admin/rag",
            query="tab=tier2",
            headers={"authorization": self.admin_headers["authorization"]},
        )
        self.assertEqual(page.status_code, 200)
        self.assertIn("开放24小时阅览区", page.text)
        self.assertIn("动态入库", page.text)
        self.assertIn("向量索引已就绪", page.text)

        # Deleting the dynamic 0. doc removes it and triggers another index rebuild.
        del_resp = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/dynamic/delete",
            body=urlencode({"filename": promoted_files[0].name, "tab": "tier2"}).encode("utf-8"),
            headers=self.admin_headers,
        )
        self.assertEqual(del_resp.status_code, 303)
        self.assertIn("result=dynamic-deleted", del_resp.headers["location"])
        status_after = self.manager.wait_for_idle(timeout=5.0)
        self.assertEqual(status_after.doc_count, 1)
        self.assertEqual(len(self.build_calls), 2)

        # Attempting to delete a static baseline corpus doc must fail safely.
        bad_del = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/dynamic/delete",
            body=urlencode({"filename": "0. 常见问题.md", "tab": "tier2"}).encode("utf-8"),
            headers=self.admin_headers,
        )
        self.assertIn("result=not-found", bad_del.headers["location"])
        self.assertTrue((self.corpus_dir / "0. 常见问题.md").is_file())

    def test_promotion_preserves_sync_update_written_after_staged_snapshot(self):
        from support_backend.articles import ArticleArchiveStore, normalize_wechat_article_items

        archive = ArticleArchiveStore(self.staged_dir)

        def article(body: str) -> dict[str, object]:
            return {
                "article_id": "promotion-sync-race",
                "update_time": 1764460800,
                "content": {
                    "news_item": [
                        {
                            "title": "并发更新公告",
                            "content": f"<p>{body}</p>",
                            "url": "https://mp.weixin.qq.com/s/promotion-sync-race",
                        }
                    ]
                },
            }

        initial = archive.ingest_articles(normalize_wechat_article_items({"items": [article("v1旧版内容")]}))
        filename = initial.processed[0]["filename"]
        snapshot_barrier = threading.Barrier(2)
        update_written_barrier = threading.Barrier(2)
        rendered = rag_pipeline._render_promoted_markdown
        outcomes = []
        failures = []

        def pause_render(**kwargs):
            snapshot_barrier.wait(timeout=5)
            update_written_barrier.wait(timeout=5)
            return rendered(**kwargs)

        def promote():
            try:
                outcomes.append(
                    self.manager.promote_staged_files(
                        [filename],
                        target="tier2",
                        actor="admin",
                        synchronous_rebuild=True,
                    )
                )
            except BaseException as exc:
                failures.append(exc)

        with patch.object(rag_pipeline, "_render_promoted_markdown", side_effect=pause_render):
            worker = threading.Thread(target=promote)
            worker.start()
            snapshot_barrier.wait(timeout=5)
            try:
                updated = archive.ingest_articles(normalize_wechat_article_items({"items": [article("v2新版内容")]}))
                self.assertEqual(updated.updated, 1)
            finally:
                update_written_barrier.wait(timeout=5)
            worker.join(timeout=5)

        self.assertFalse(worker.is_alive())
        self.assertEqual(failures, [])
        self.assertEqual(outcomes[0].promoted_count, 0)
        self.assertIn("v2新版内容", (self.staged_dir / filename).read_text(encoding="utf-8"))
        self.assertFalse(list(self.dynamic_corpus_dir.glob("0.*.md")))
        self.assertEqual(archive.load_manifest()["freepublish:promotion-sync-race:0"]["state"], "staged")

    def test_promotion_preserves_old_target_and_publishes_new_body_version(self):
        from support_backend.articles import ArticleArchiveStore

        def upload(filename: str, body: str) -> str:
            saved = save_uploaded_markdown_files(
                self.staged_dir,
                [
                    (
                        filename,
                        (
                            '---\ntitle: "同名通知"\n'
                            'source: "https://mp.weixin.qq.com/s/shared"\n'
                            f'---\n\n{body}\n'
                        ).encode("utf-8"),
                    )
                ],
                clean_obsidian=False,
            )
            return saved["files"][0]

        first = upload("first.md", "正文甲。")
        first_outcome = self.manager.promote_staged_files(
            [first], target="tier2", actor="admin", synchronous_rebuild=True
        )
        self.assertEqual(first_outcome.promoted_count, 1)
        old_path = self.dynamic_corpus_dir / first_outcome.target_files[0]
        old_content = old_path.read_bytes()

        second = upload("second.md", "正文乙。")
        second_outcome = self.manager.promote_staged_files(
            [second], target="tier2", actor="admin", synchronous_rebuild=True
        )

        self.assertEqual(second_outcome.promoted_count, 1)
        new_path = self.dynamic_corpus_dir / second_outcome.target_files[0]
        self.assertNotEqual(new_path, old_path)
        self.assertEqual(old_path.read_bytes(), old_content)
        self.assertIn("正文乙", new_path.read_text(encoding="utf-8"))
        self.assertNotIn("正文甲", new_path.read_text(encoding="utf-8"))
        self.assertFalse((self.staged_dir / second).exists())
        manifest = ArticleArchiveStore(self.staged_dir).load_manifest()
        self.assertEqual(manifest[f"manual_upload:{first}"]["state"], "promoted")
        self.assertEqual(manifest[f"manual_upload:{second}"]["state"], "promoted")

    def test_promote_to_preset_creates_draft_and_background_skips_rebuild(self):
        saved = save_uploaded_markdown_files(
            self.staged_dir,
            [
                ("card.md", b"---\ntitle: \"\xe5\xad\x98\xe5\x8c\x85\xe6\x9f\x9c\xe4\xbd\xbf\xe7\x94\xa8\"\n---\n\n\xe5\x88\xb7\xe6\xa0\xa1\xe5\x9b\xad\xe5\x8d\xa1\xe5\xad\x98\xe5\x8f\x96\xe3\x80\x82\n"),
                ("history.md", b"---\ntitle: \"\xe9\xa6\x86\xe5\x8f\xb2\xe4\xbb\x8b\xe7\xbb\x8d\"\n---\n\n\xe5\xa7\x8b\xe5\xbb\xba\xe4\xba\x8e1983\xe5\xb9\xb4\xe3\x80\x82\n"),
                ("empty.md", b"---\ntitle: \"\xe7\xba\xaf\xe5\x9b\xbe\"\nempty_content: true\n---\n\n"),
            ],
            clean_obsidian=False,
        )
        card_file, hist_file, empty_file = saved["files"]

        # Promote to 1. preset draft
        r_preset = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/staged/promote",
            body=urlencode({"filename": card_file, "target": "preset", "tab": "staged"}).encode("utf-8"),
            headers=self.admin_headers,
        )
        self.assertEqual(r_preset.status_code, 303)
        self.assertIn("result=promoted-preset", r_preset.headers["location"])
        drafts = self.store.list_preset_drafts(status="draft", limit=10)
        self.assertEqual(len(drafts), 1)
        self.assertIn("存包柜使用", drafts[0]["source_question"])
        self.assertEqual(len(self.build_calls), 0)

        # Batch promote history + empty -> background (empty skipped cleanly, no index rebuild)
        r_bg = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/staged/promote-batch",
            body=urlencode(
                [("target", "background"), ("tab", "staged"), ("filename", hist_file), ("filename", empty_file)]
            ).encode("utf-8"),
            headers=self.admin_headers,
        )
        self.assertEqual(r_bg.status_code, 303)
        self.assertIn("result=promoted-background", r_bg.headers["location"])
        self.assertIn("promoted=1", r_bg.headers["location"])
        self.assertEqual(len(list(self.dynamic_corpus_dir.glob("9.*.md"))), 1)
        self.assertEqual(len(self.build_calls), 0)

        # Export dynamic corpus CLI helper works cleanly
        export_dir = Path(self.tmpdir.name) / "exported"
        exported = export_dynamic_corpus(self.dynamic_corpus_dir, export_dir)
        self.assertEqual(len(exported), 1)

    def test_export_corpus_skips_symlinks_at_source_and_destination(self):
        root = Path(self.tmpdir.name)
        outside = root / "outside.md"
        outside.write_text("private fixture", encoding="utf-8")
        source = self.dynamic_corpus_dir
        (source / "0. document.md").write_text("public corpus", encoding="utf-8")
        (source / "9. existing.md").write_text("new text", encoding="utf-8")
        (source / "9. linked.md").symlink_to(outside)
        (source / "0. blocked.md").write_text("do not copy", encoding="utf-8")
        (source / "0. dangling.md").write_text("do not create", encoding="utf-8")
        target = root / "exported"
        target.mkdir()
        (target / "9. existing.md").write_text("longer old text", encoding="utf-8")
        (target / "0. blocked.md").symlink_to(outside)
        missing = root / "missing.md"
        (target / "0. dangling.md").symlink_to(missing)

        self.assertEqual(
            export_dynamic_corpus(source, target),
            [target / "0. document.md", target / "9. existing.md"],
        )
        self.assertEqual((target / "0. document.md").read_text(encoding="utf-8"), "public corpus")
        self.assertEqual((target / "9. existing.md").read_text(encoding="utf-8"), "new text")
        self.assertFalse((target / "9. linked.md").exists())
        self.assertEqual(outside.read_text(encoding="utf-8"), "private fixture")
        self.assertFalse(missing.exists())

        alias = root / "corpus-alias"
        alias.symlink_to(source, target_is_directory=True)
        self.assertEqual(export_dynamic_corpus(alias, target), [])
        with self.assertRaises(NotADirectoryError):
            export_dynamic_corpus(source, alias / "nested-target")
        self.assertFalse((source / "nested-target").exists())

if __name__ == "__main__":
    unittest.main()
