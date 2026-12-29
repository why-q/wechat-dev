"""Tests for automated staged RAG document routing, dynamic corpus overlay, and hot-reload pipeline."""

from __future__ import annotations

import json
import multiprocessing
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch
from support_backend import rag_pipeline
from support_backend.dashboard_rag import MarkdownEditConflictError, markdown_edit_revision
from support_backend.rag_pipeline import RagPromotionManager

if __package__:
    from tests._rag_pipeline_fixtures import (
        _RagPromotionPipelineTestsSupport,
        _corpus_mutation_exit_before_schedule,
    )
else:
    from _rag_pipeline_fixtures import (
        _RagPromotionPipelineTestsSupport,
        _corpus_mutation_exit_before_schedule,
    )

class RagPromotionPipelineTests(_RagPromotionPipelineTestsSupport):
    def test_stale_editor_cannot_restore_deleted_corpus_override(self):
        filename = "9. 本馆简介.md"
        initial = "---\ntitle: 本馆简介\n---\n\n东海岸校区图书馆已启用。\n"
        seed = self.corpus_dir / filename
        seed.write_text(initial, encoding="utf-8")
        target, _ = self.manager.write_corpus_document(
            filename, initial, actor="test", expected_revision=markdown_edit_revision(initial),
        )
        self.assertEqual(target.read_text(encoding="utf-8"), initial)
        old_revision = markdown_edit_revision(initial, is_dynamic=True)
        deleted, _ = self.manager.delete_dynamic_corpus_file(filename, actor="test")
        self.assertTrue(deleted)

        edited = initial.replace("已启用", "暂未启用")
        with self.assertRaises(MarkdownEditConflictError):
            self.manager.write_corpus_document(filename, edited, actor="test", expected_revision=old_revision)
        self.assertFalse(target.exists())
        self.assertEqual(seed.read_text(encoding="utf-8"), initial)

    def test_corpus_delete_waits_for_overlapping_editor_save(self):
        filename = "9. 本馆简介.md"
        initial = "---\ntitle: 本馆简介\n---\n\n东海岸校区图书馆已启用。\n"
        target, _ = self.manager.write_corpus_document(filename, initial, actor="test")
        revision = markdown_edit_revision(initial, is_dynamic=True)
        edited = initial.replace("已启用", "全天开放")
        ready_to_write = threading.Event()
        resume_write = threading.Event()
        delete_progress = threading.Event()
        thread_role = threading.local()
        original_write = rag_pipeline.atomic_write_text
        original_flock = rag_pipeline.fcntl.flock

        def pause_before_write(path, content, **kwargs):
            ready_to_write.set()
            if not resume_write.wait(5):
                raise TimeoutError("save did not resume")
            return original_write(path, content, **kwargs)

        def observe_delete_lock(fd, operation):
            if getattr(thread_role, "deleting", False) and operation == rag_pipeline.fcntl.LOCK_EX:
                delete_progress.set()
            return original_flock(fd, operation)

        def delete_document():
            thread_role.deleting = True
            try:
                return self.manager.delete_dynamic_corpus_file(filename, actor="test")
            finally:
                delete_progress.set()

        with (
            patch.object(rag_pipeline, "atomic_write_text", pause_before_write),
            patch.object(rag_pipeline.fcntl, "flock", observe_delete_lock),
            ThreadPoolExecutor(max_workers=2) as workers,
        ):
            save = workers.submit(
                self.manager.write_corpus_document,
                filename, edited, actor="test", expected_revision=revision,
            )
            try:
                self.assertTrue(ready_to_write.wait(5))
                delete = workers.submit(delete_document)
                self.assertTrue(delete_progress.wait(5))
            finally:
                resume_write.set()
            save.result(timeout=5)
            self.assertEqual(delete.result(timeout=5), (True, False))
        self.assertFalse(target.exists())

    def test_corpus_writes_rotate_the_promotion_log(self):
        body = "---\ntitle: 测试文章\n---\n\n这是一篇测试文章的正文。\n"
        self.dynamic_corpus_dir.chmod(0o750)
        first, _ = self.manager.write_corpus_document("9. 甲.md", body, actor="test")
        log = self.dynamic_corpus_dir / "promotion-log.jsonl"
        before = log.read_bytes()
        with patch("support_backend.shared._OPERATION_LOG_LIMIT_BYTES", len(before)):
            second, _ = self.manager.write_corpus_document("9. 乙.md", body, actor="test")
        self.assertEqual(log.with_suffix(".jsonl.1").read_bytes(), before)
        self.assertEqual(json.loads(log.read_bytes())["file"], second.name)
        self.assertEqual(first.read_text(encoding="utf-8"), second.read_text(encoding="utf-8"))
        self.assertEqual(self.dynamic_corpus_dir.stat().st_mode & 0o777, 0o750)

    def test_corpus_audit_does_not_follow_a_linked_directory(self):
        alias = self.dynamic_corpus_dir.with_name("corpus-link")
        alias.symlink_to(self.dynamic_corpus_dir, target_is_directory=True)
        self.manager.dynamic_corpus_dir = alias
        body = "---\ntitle: 测试文章\n---\n\n这是一篇测试文章的正文。\n"
        target, _ = self.manager.write_corpus_document("9. 测试.md", body, actor="test")
        self.assertEqual(target.read_text(encoding="utf-8"), body)
        self.assertFalse((self.dynamic_corpus_dir / "promotion-log.jsonl").exists())

    def test_process_exit_after_corpus_mutation_resumes_index_rebuild(self):
        import multiprocessing

        self.manager._build_index_fn(
            corpus_dir=self.corpus_dir,
            index_dir=self.runtime_index_dir,
            dynamic_corpus_dir=self.dynamic_corpus_dir,
        )
        self.manager.db_path = self.store.db_path
        marker = self.store.db_path.with_name(f".{self.store.db_path.name}.corpus-index-dirty")
        for action in ("interrupt", "create", "delete"):
            process = multiprocessing.get_context("fork").Process(
                target=_corpus_mutation_exit_before_schedule,
                args=(self.manager, action),
            )
            process.start()
            process.join(timeout=10)
            self.assertFalse(process.is_alive())
            self.assertEqual(process.exitcode, 0)
            self.assertTrue(marker.is_file())
            self.assertEqual(marker.read_text(encoding="ascii").startswith("!"), action == "interrupt")
            before_restart = self._index_text(self.runtime_index_dir)
            self.assertEqual(action == "delete", "新规则内容" in before_restart)

            restarted_manager = RagPromotionManager(
                corpus_dir=self.corpus_dir,
                dynamic_corpus_dir=self.dynamic_corpus_dir,
                runtime_index_dir=self.runtime_index_dir,
                staged_dir=self.staged_dir,
                build_index_fn=self.manager._build_index_fn,
                reload_index_fn=self.manager._reload_index_fn,
                db_path=self.store.db_path,
            )
            restarted_manager.resume_pending_index_rebuild(reason="test_restart")
            status = restarted_manager.wait_for_idle(timeout=5.0)
            self.assertEqual(status.state, "succeeded")
            indexed = self._index_text(self.runtime_index_dir)
            self.assertEqual(action == "create", "新规则内容" in indexed)
            self.assertFalse(marker.exists())
            restarted_manager.wait_for_idle(timeout=5.0)

    def test_invalid_corpus_index_mutation_marker_is_replaced_for_recovery(self):
        from support_backend.asset_restore import pending_corpus_index_mutation

        self.manager.db_path = self.store.db_path
        marker = self.store.db_path.with_name(f".{self.store.db_path.name}.corpus-index-dirty")
        marker.symlink_to(self.staged_dir / "missing-marker-target")
        request = pending_corpus_index_mutation(self.store.db_path)
        self.assertIsNotNone(request)
        self.assertEqual(len(request or ""), 32)
        self.assertFalse(marker.is_symlink())
        self.assertEqual(marker.read_text(encoding="ascii").strip(), request)

    def test_directory_corpus_index_marker_is_quarantined_and_rebuilt(self):
        from support_backend.asset_restore import pending_corpus_index_mutation, pending_corpus_index_rebuild

        self.manager.db_path = self.store.db_path
        marker = self.store.db_path.with_name(f".{self.store.db_path.name}.corpus-index-dirty")
        marker.mkdir()
        payload = marker / "evidence"
        payload.write_text("preserve", encoding="utf-8")

        request = pending_corpus_index_mutation(self.store.db_path)

        self.assertIsNotNone(request)
        self.assertTrue(marker.is_file())
        self.assertEqual(marker.read_text(encoding="ascii").strip(), request)
        quarantined = list(marker.parent.glob(f"{marker.name}.invalid-*"))
        self.assertEqual(len(quarantined), 1)
        self.assertEqual((quarantined[0] / "evidence").read_text(encoding="utf-8"), "preserve")
        self.assertIsNotNone(pending_corpus_index_rebuild(self.store.db_path))

        self.manager.resume_pending_index_rebuild(reason="test_invalid_directory_marker")
        status = self.manager.wait_for_idle(timeout=5.0)
        self.assertEqual(status.state, "succeeded")
        self.assertFalse(marker.exists())

    def test_startup_recovery_generation_uses_separate_namespace_after_marker_crash(self):
        from support_backend.asset_restore import (
            pending_corpus_index_mutation,
            pending_corpus_index_rebuild,
        )
        from support_backend.knowledge import tier2_index_restore_generation

        self.manager.db_path = self.store.db_path
        self.manager._build_index_fn(
            corpus_dir=self.corpus_dir,
            index_dir=self.runtime_index_dir,
            dynamic_corpus_dir=self.dynamic_corpus_dir,
        )
        generation_file = self.runtime_index_dir / ".corpus-restore-generation"
        generation_file.write_text("1\n", encoding="ascii")
        (self.dynamic_corpus_dir / "0. 新增规则.md").write_text(
            "---\ntitle: 新增规则\n---\n\n待恢复索引内容。\n", encoding="utf-8",
        )
        marker = self.store.db_path.with_name(f".{self.store.db_path.name}.corpus-index-dirty")
        marker.mkdir()
        original_pending_mutation = pending_corpus_index_mutation

        def crash_after_quarantine(db_path, *, published_generation=0):
            original_pending_mutation(db_path, published_generation=published_generation)
            marker.unlink()
            return None

        with patch.object(
            rag_pipeline, "pending_corpus_index_mutation", side_effect=crash_after_quarantine,
        ):
            self.assertIsNone(self.manager.resume_pending_index_rebuild(reason="test_crash_gap"))

        self.assertEqual(pending_corpus_index_rebuild(self.store.db_path), -1)
        restarted = RagPromotionManager(
            corpus_dir=self.corpus_dir,
            dynamic_corpus_dir=self.dynamic_corpus_dir,
            runtime_index_dir=self.runtime_index_dir,
            staged_dir=self.staged_dir,
            build_index_fn=self.manager._build_index_fn,
            reload_index_fn=self.manager._reload_index_fn,
            db_path=self.store.db_path,
        )
        restarted.resume_pending_index_rebuild(reason="test_restart_after_crash_gap")
        self.assertEqual(restarted.wait_for_idle(timeout=5.0).state, "succeeded")
        self.assertEqual(tier2_index_restore_generation(self.runtime_index_dir), -1)
        self.assertIn("待恢复索引内容", self._index_text(self.runtime_index_dir))

    def test_startup_retries_history_request_after_recovery_generation(self):
        from support_backend.asset_restore import pending_corpus_index_rebuild, request_corpus_index_rebuild
        from support_backend.knowledge import tier2_index_restore_generation

        self.manager.db_path = self.store.db_path
        self.manager._build_index_fn(
            corpus_dir=self.corpus_dir,
            index_dir=self.runtime_index_dir,
            dynamic_corpus_dir=self.dynamic_corpus_dir,
        )
        generation_file = self.runtime_index_dir / ".corpus-restore-generation"
        generation_file.write_text("-1\n", encoding="ascii")
        (self.dynamic_corpus_dir / "0. 后续恢复规则.md").write_text(
            "---\ntitle: 后续恢复规则\n---\n\n后续恢复后的新内容。\n", encoding="utf-8",
        )
        request_corpus_index_rebuild(self.store.db_path, 2)

        def fail_build(**kwargs):
            raise RuntimeError("injected rebuild failure")

        failed = RagPromotionManager(
            corpus_dir=self.corpus_dir,
            dynamic_corpus_dir=self.dynamic_corpus_dir,
            runtime_index_dir=self.runtime_index_dir,
            staged_dir=self.staged_dir,
            build_index_fn=fail_build,
            reload_index_fn=self.manager._reload_index_fn,
            db_path=self.store.db_path,
        )
        failed.trigger_index_rebuild(reason="test_history_epoch_collision")
        self.assertEqual(failed.wait_for_idle(timeout=5.0).state, "failed")
        self.assertEqual(pending_corpus_index_rebuild(self.store.db_path), 2)
        self.assertEqual(tier2_index_restore_generation(self.runtime_index_dir), -1)

        restarted = RagPromotionManager(
            corpus_dir=self.corpus_dir,
            dynamic_corpus_dir=self.dynamic_corpus_dir,
            runtime_index_dir=self.runtime_index_dir,
            staged_dir=self.staged_dir,
            build_index_fn=self.manager._build_index_fn,
            reload_index_fn=self.manager._reload_index_fn,
            db_path=self.store.db_path,
        )
        restarted.resume_pending_index_rebuild(reason="test_retry_history_epoch_collision")
        self.assertEqual(restarted.wait_for_idle(timeout=5.0).state, "succeeded")
        self.assertEqual(tier2_index_restore_generation(self.runtime_index_dir), 2)
        self.assertIn("后续恢复后的新内容", self._index_text(self.runtime_index_dir))

    def test_background_corpus_changes_do_not_create_index_request(self):
        self.manager.db_path = self.store.db_path
        marker = self.store.db_path.with_name(f".{self.store.db_path.name}.corpus-index-dirty")
        self.manager.create_corpus_document(
            prefix="9",
            title="背景资料",
            raw_markdown="---\ntitle: 背景资料\n---\n\n背景内容。\n",
            actor="test",
        )
        self.assertFalse(marker.exists())
        self.assertEqual(self.manager.get_rebuild_status().state, "idle")

    def test_failed_build_and_hot_reload_keep_corpus_request(self):
        self.manager.db_path = self.store.db_path
        marker = self.store.db_path.with_name(f".{self.store.db_path.name}.corpus-index-dirty")
        build = self.manager._build_index_fn
        with patch.object(self.manager, "_build_index_fn", side_effect=OSError("build failed")):
            self.manager.create_corpus_document(
                prefix="0",
                title="构建失败保留请求",
                raw_markdown="---\ntitle: 构建失败保留请求\n---\n\n构建失败内容。\n",
                actor="test",
                synchronous_rebuild=True,
            )
        self.assertEqual(self.manager.get_rebuild_status().state, "failed")
        self.assertTrue(marker.is_file())

        self.manager._build_index_fn = build
        with patch.object(self.manager, "_reload_index_fn", return_value=False):
            self.manager.create_corpus_document(
                prefix="0",
                title="热加载失败保留请求",
                raw_markdown="---\ntitle: 热加载失败保留请求\n---\n\n热加载失败内容。\n",
                actor="test",
                synchronous_rebuild=True,
            )
        self.assertEqual(self.manager.get_rebuild_status().state, "failed")
        self.assertTrue(marker.is_file())

if __name__ == "__main__":
    from test_rag_pipeline_promotion_and_export import RagPromotionPipelineTestsPromotionAndExport as _RagPromotionPipelineTestsPromotionAndExport
    from test_rag_pipeline_index_recovery import RagPromotionPipelineTestsIndexRecovery as _RagPromotionPipelineTestsIndexRecovery
    from test_rag_pipeline_publish_failures import RagPromotionPipelineTestsPublishFailures as _RagPromotionPipelineTestsPublishFailures
    from test_rag_pipeline_batch_move_and_delete import RagPromotionPipelineTestsBatchMoveAndDelete as _RagPromotionPipelineTestsBatchMoveAndDelete
    unittest.main()
