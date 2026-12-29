from __future__ import annotations

import json
import threading
import unittest
from pathlib import Path
from unittest.mock import patch
from support_backend.presets import PresetCatalog
from support_backend.rag_pipeline import RagPromotionManager

if __package__:
    from tests._rag_pipeline_fixtures import (
        _RagPromotionPipelineTestsSupport,
    )
else:
    from _rag_pipeline_fixtures import (
        _RagPromotionPipelineTestsSupport,
    )

class RagPromotionPipelineTestsPublishFailures(_RagPromotionPipelineTestsSupport):
    def test_promote_staged_isolates_malformed_yaml_and_invalid_utf8_files(self):
        (self.staged_dir / "bad_yaml.md").write_text(
            "---\ntitle: [unclosed yaml\n---\n\n坏文件正文\n",
            encoding="utf-8",
        )
        (self.staged_dir / "bad_utf8.md").write_bytes(b"\xff\xfe\xfd invalid utf8")
        (self.staged_dir / "good_doc.md").write_text(
            "---\ntitle: \"有效通知\"\nsource: \"https://www.lib.stu.edu.cn/ok\"\n---\n\n## 正文\n\n这是有效的公开通知。\n",
            encoding="utf-8",
        )

        outcome = self.manager.promote_staged_files(
            ["bad_yaml.md", "bad_utf8.md", "good_doc.md"],
            target="tier2",
            actor="admin",
            synchronous_rebuild=True,
        )
        self.assertTrue(outcome.ok)
        self.assertEqual(outcome.promoted_count, 1)
        self.assertEqual(outcome.skipped_count, 2)
        self.assertTrue(outcome.rebuild_triggered)
        self.assertEqual(len(outcome.errors), 2)
        self.assertEqual(len(self.build_calls), 1)
        self.assertEqual(self.manager.get_rebuild_status().state, "succeeded")
        # Valid file deleted from staged_dir; malformed files remain for operator inspection.
        self.assertFalse((self.staged_dir / "good_doc.md").exists())
        self.assertTrue((self.staged_dir / "bad_yaml.md").exists())
        self.assertTrue((self.staged_dir / "bad_utf8.md").exists())

    def test_rebuild_passes_model_router_to_build_index_fn(self):
        seen_routers: list[object] = []
        sentinel_router = object()

        def router_aware_build(*, corpus_dir: Path, index_dir: Path, dynamic_corpus_dir: Path | None = None, model_router=None):
            seen_routers.append(model_router)
            index_dir.mkdir(parents=True, exist_ok=True)
            (index_dir / "docstore.json").write_text("{}", encoding="utf-8")
            return 1, 1

        mgr = RagPromotionManager(
            corpus_dir=self.corpus_dir,
            dynamic_corpus_dir=self.dynamic_corpus_dir,
            runtime_index_dir=self.runtime_index_dir,
            staged_dir=self.staged_dir,
            build_index_fn=router_aware_build,
            reload_index_fn=lambda _dir: True,
            model_router=sentinel_router,
        )
        status = mgr.trigger_index_rebuild(reason="router_check", synchronous=True)
        self.assertEqual(status.state, "succeeded")
        self.assertEqual(seen_routers, [sentinel_router])

    def test_promote_writes_promoted_tombstone_preflights_corrupt_manifest_and_blocks_title_only_body(self):
        import sqlite3
        from unittest.mock import patch
        from support_backend.articles import ArticleArchiveStore, normalize_wechat_article_items

        # 1) Archive a real article via ArticleArchiveStore, then promote -> manifest state MUST be "promoted" (not "deleted").
        archive = ArticleArchiveStore(self.staged_dir)
        batch = {
            "origin_source": "freepublish",
            "items": [
                {
                    "article_id": "pub-prom-state",
                    "update_time": 1764460800,
                    "content": {
                        "news_item": [
                            {
                                "title": "寒假开馆安排",
                                "content": "<p>寒假期间每周二、四、六 9:00-17:00 开放。</p>",
                                "url": "https://mp.weixin.qq.com/s/winter-hours",
                            },
                            {
                                "title": "纯海报活动通知",
                                "content": "<p><img data-src='https://mmbiz.qpic.cn/poster.jpg'/></p>",
                                "url": "https://mp.weixin.qq.com/s/poster-only",
                            },
                        ]
                    },
                }
            ],
        }
        ingested = archive.ingest_articles(normalize_wechat_article_items(batch))
        self.assertEqual(ingested.created, 2)
        real_fname = ingested.processed[0]["filename"]
        title_only_fname = ingested.processed[1]["filename"]

        # Title-only `# 纯海报活动通知` article MUST NOT promote into `0.*.md`.
        outcome = self.manager.promote_staged_files(
            [real_fname, title_only_fname],
            target="tier2",
            actor="admin",
            synchronous_rebuild=True,
        )
        self.assertTrue(outcome.ok)
        self.assertEqual(outcome.promoted_count, 1)
        self.assertEqual(outcome.skipped_count, 1)
        self.assertTrue(any("空正文" in err for err in outcome.errors))
        self.assertFalse((self.staged_dir / real_fname).exists())
        self.assertTrue((self.staged_dir / title_only_fname).exists())

        manifest = json.loads((self.staged_dir / "manifest.json").read_text(encoding="utf-8"))
        promoted_entry = manifest["articles"]["freepublish:pub-prom-state:0"]
        self.assertEqual(promoted_entry["state"], "promoted")
        self.assertTrue(promoted_entry.get("promoted_at"))

        # Re-sync must NOT resurrect the promoted article.
        resync = archive.ingest_articles(normalize_wechat_article_items(batch))
        self.assertEqual(resync.created, 0)
        self.assertEqual(resync.processed[0]["status"], "skipped_promoted")

        # 2) delete_dynamic_corpus_file MUST still trigger index rebuild even if audit JSONL write raises OSError.
        promoted_doc = outcome.target_files[0]
        builds_before = len(self.build_calls)
        with patch("support_backend.rag_pipeline._append_audit_jsonl", side_effect=OSError("disk full")):
            deleted, rebuilt = self.manager.delete_dynamic_corpus_file(
                promoted_doc,
                actor="admin",
                synchronous_rebuild=True,
            )
        self.assertTrue(deleted)
        self.assertTrue(rebuilt)
        self.assertEqual(len(self.build_calls), builds_before + 1)

        # 3) Preset promotion isolates mid-batch sqlite3.Error without crashing remaining files.
        (self.staged_dir / "preset_a.md").write_text(
            "---\ntitle: \"规则A\"\n---\n\n规则 A 正文内容说明。\n",
            encoding="utf-8",
        )
        (self.staged_dir / "preset_b.md").write_text(
            "---\ntitle: \"规则B\"\n---\n\n规则 B 正文内容说明。\n",
            encoding="utf-8",
        )
        orig_create_draft = self.store.create_preset_draft
        call_idx = [0]

        def flaky_create_draft(**kwargs):
            call_idx[0] += 1
            if call_idx[0] == 1:
                raise sqlite3.OperationalError("database is locked")
            return orig_create_draft(**kwargs)

        with patch.object(self.store, "create_preset_draft", side_effect=flaky_create_draft):
            preset_outcome = self.manager.promote_staged_files(
                ["preset_a.md", "preset_b.md"],
                target="preset",
                actor="admin",
                store=self.store,
                preset_catalog=PresetCatalog(()),
            )
        self.assertTrue(preset_outcome.ok)
        self.assertEqual(preset_outcome.promoted_count, 1)
        self.assertEqual(preset_outcome.skipped_count, 1)
        self.assertEqual(len(preset_outcome.errors), 1)
        self.assertTrue((self.staged_dir / "preset_a.md").exists())
        self.assertFalse((self.staged_dir / "preset_b.md").exists())

        # 4) Corrupt manifest.json fails pre-flight BEFORE writing any 0.*.md or preset drafts.
        corrupt_raw = '{"schema_version": 1, "articles": {BROKEN'
        (self.staged_dir / "manifest.json").write_text(corrupt_raw, encoding="utf-8")
        (self.staged_dir / "should_not_promote.md").write_text(
            "---\ntitle: \"不应分流\"\n---\n\n有效正文内容。\n",
            encoding="utf-8",
        )
        existing_dynamic = set(self.dynamic_corpus_dir.glob("*.md"))
        existing_drafts = len(self.store.list_preset_drafts(status="draft", limit=50))

        with self.assertLogs("support_backend.articles", level="ERROR"):
            corrupt_t2 = self.manager.promote_staged_files(
                ["should_not_promote.md"],
                target="tier2",
                actor="admin",
                synchronous_rebuild=True,
            )
            corrupt_preset = self.manager.promote_staged_files(
                ["should_not_promote.md"],
                target="preset",
                actor="admin",
                store=self.store,
                preset_catalog=PresetCatalog(()),
            )
        self.assertFalse(corrupt_t2.ok)
        self.assertEqual(corrupt_t2.promoted_count, 0)
        self.assertTrue(any("manifest.json" in err for err in corrupt_t2.errors))
        self.assertFalse(corrupt_preset.ok)
        self.assertEqual(corrupt_preset.promoted_count, 0)
        self.assertEqual(set(self.dynamic_corpus_dir.glob("*.md")), existing_dynamic)
        self.assertEqual(len(self.store.list_preset_drafts(status="draft", limit=50)), existing_drafts)
        self.assertTrue((self.staged_dir / "should_not_promote.md").exists())
        self.assertEqual((self.staged_dir / "manifest.json").read_text(encoding="utf-8"), corrupt_raw)

    def test_trigger_index_rebuild_thread_start_failure_resets_running_state(self):
        import threading
        from unittest.mock import patch

        with patch.object(threading.Thread, "start", side_effect=RuntimeError("can't start new thread")):
            with self.assertRaises(RuntimeError):
                self.manager.trigger_index_rebuild(reason="test_start_failure")

        status = self.manager.get_rebuild_status()
        self.assertEqual(status.state, "failed")
        self.assertTrue(status.finished_at)
        self.assertEqual(status.error_message, "后台索引重建线程启动失败")
        self.assertFalse(self.manager._running)
        self.assertIsNone(self.manager._worker_thread)
        self.assertFalse(self.manager._pending_rerun)
        self.assertEqual(self.manager._pending_reason, "")

        # Subsequent rebuild must not be stuck and must succeed cleanly.
        recovered = self.manager.trigger_index_rebuild(reason="after_start_failure", synchronous=True)
        self.assertEqual(recovered.state, "succeeded")

    def test_run_rebuild_loop_base_exception_clears_running_and_marks_failed(self):
        import asyncio
        import threading

        # 1) Synchronous path with BaseException (CancelledError)
        def abort_sync_build(*, corpus_dir: Path, index_dir: Path, dynamic_corpus_dir: Path | None = None):
            raise asyncio.CancelledError("simulated abort")

        orig_build = self.manager._build_index_fn
        self.manager._build_index_fn = abort_sync_build
        try:
            with self.assertRaises(asyncio.CancelledError):
                self.manager.trigger_index_rebuild(reason="sync_abort", synchronous=True)
        finally:
            self.manager._build_index_fn = orig_build

        sync_status = self.manager.get_rebuild_status()
        self.assertEqual(sync_status.state, "failed")
        self.assertFalse(self.manager._running)
        self.assertIsNone(self.manager._worker_thread)
        self.assertFalse(self.manager._pending_rerun)
        self.assertEqual(self.manager._pending_reason, "")

        # 2) Async background thread path with BaseException + pending rerun queued mid-flight
        entered = threading.Event()
        proceed = threading.Event()

        def abort_async_build(*, corpus_dir: Path, index_dir: Path, dynamic_corpus_dir: Path | None = None):
            entered.set()
            proceed.wait(timeout=5.0)
            raise asyncio.CancelledError("background worker interrupted")

        self.manager._build_index_fn = abort_async_build
        try:
            self.manager.trigger_index_rebuild(reason="async_abort")
            self.assertTrue(entered.wait(timeout=5.0))
            # Queue a coalesced rerun while worker is running to verify pending flags reset too.
            queued = self.manager.trigger_index_rebuild(reason="coalesced_while_aborting")
            self.assertTrue(queued.pending_rerun)
            proceed.set()
            final_status = self.manager.wait_for_idle(timeout=5.0)
        finally:
            self.manager._build_index_fn = orig_build

        self.assertEqual(final_status.state, "failed")
        self.assertFalse(self.manager._running)
        self.assertIsNone(self.manager._worker_thread)
        self.assertFalse(self.manager._pending_rerun)
        self.assertEqual(self.manager._pending_reason, "")

        # Manager remains usable for future rebuilds.
        recovered = self.manager.trigger_index_rebuild(reason="post_abort_recovery", synchronous=True)
        self.assertEqual(recovered.state, "succeeded")

if __name__ == "__main__":
    unittest.main()
