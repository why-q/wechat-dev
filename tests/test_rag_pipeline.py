"""Tests for automated staged RAG document routing, dynamic corpus overlay, and hot-reload pipeline."""

from __future__ import annotations

import base64
import json
import multiprocessing
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlencode

from fastapi import FastAPI

from support_backend import rag_pipeline
from support_backend.dashboard import create_dashboard_router
from support_backend.dashboard_rag import (
    MarkdownEditConflictError,
    markdown_edit_revision,
    save_uploaded_markdown_files,
)
from support_backend.db import SupportStore
from support_backend.knowledge import list_tier2_source_files
from support_backend.pipeline import SupportPipeline
from support_backend.presets import PresetCatalog
from support_backend.rag_pipeline import RagPromotionManager, export_dynamic_corpus
try:
    from tests.test_dashboard_rag import _HttpsASGIClient, _PUBLIC_ORIGIN, _basic_header
except ImportError:
    from test_dashboard_rag import _HttpsASGIClient, _PUBLIC_ORIGIN, _basic_header


def _tier2_index_process(mode, corpus_dir, index_dir, lock_attempted, ready, resume, done):
    from llama_index.core import Settings
    from llama_index.core.embeddings import MockEmbedding

    from support_backend import knowledge

    def build(**kwargs):
        return knowledge.build_tier2_index(
            corpus_dir=corpus_dir,
            index_dir=index_dir,
            **kwargs,
        )

    original_flock = knowledge.fcntl.flock

    def signal_flock(fd, operation):
        if lock_attempted is not None and operation == knowledge.fcntl.LOCK_EX:
            lock_attempted.set()
        return original_flock(fd, operation)

    try:
        with (
            patch.object(knowledge, "_configure_nltk_if_present"),
            patch.object(knowledge, "_resolve_knowledge_config", return_value=knowledge.KnowledgeApiConfig("", "", "")),
            patch.object(knowledge, "_build_embed_model", return_value=MockEmbedding(embed_dim=3)),
            patch.object(Settings, "_embed_model", None),
            patch.object(knowledge.fcntl, "flock", signal_flock),
        ):
            if mode == "rollback":
                def reject_reload(_index_dir):
                    ready.set()
                    if not resume.wait(15):
                        raise TimeoutError("reload rejection handshake")
                    return False

                try:
                    build(reload_index_fn=reject_reload)
                except knowledge.KnowledgeError as exc:
                    if exc.code != "index_reload_failed":
                        raise
                else:
                    raise AssertionError("reload rejection was ignored")
            elif mode == "publish":
                build()
            elif mode == "pause_publish":
                original_rename = Path.rename
                backup_dir = index_dir.with_name(f".{index_dir.name}.index-prev")

                def pause_after_backup(path, destination):
                    result = original_rename(path, destination)
                    if path == index_dir and destination == backup_dir:
                        ready.set()
                        if not resume.wait(15):
                            raise TimeoutError("publish pause handshake")
                    return result

                with patch.object(Path, "rename", pause_after_backup):
                    build()
            elif mode == "recover":
                ready.set()
                knowledge.recover_tier2_index(index_dir)
            else:
                raise AssertionError(f"unexpected process mode: {mode}")
    finally:
        if done is not None:
            done.set()


def _corpus_mutation_exit_before_schedule(manager, action):
    import os

    manager.trigger_index_rebuild = lambda **kwargs: os._exit(0)
    if action == "interrupt":
        with patch.object(rag_pipeline, "_atomic_create_new_text", side_effect=lambda *args, **kwargs: os._exit(0)):
            manager.create_corpus_document(
                prefix="0",
                title="崩溃后恢复规则",
                raw_markdown="---\ntitle: 崩溃后恢复规则\n---\n\n新规则内容。\n",
                actor="test",
                filename="0. 崩溃后恢复规则.md",
            )
    elif action == "create":
        manager.create_corpus_document(
            prefix="0",
            title="崩溃后恢复规则",
            raw_markdown="---\ntitle: 崩溃后恢复规则\n---\n\n新规则内容。\n",
            actor="test",
            filename="0. 崩溃后恢复规则.md",
        )
    else:
        manager.delete_dynamic_corpus_file("0. 崩溃后恢复规则.md", actor="test")


class RagPromotionPipelineTests(unittest.TestCase):
    def _build_tier2_fixture(self, corpus_dir: Path, index_dir: Path) -> None:
        from llama_index.core import Settings
        from llama_index.core.embeddings import MockEmbedding

        from support_backend import knowledge

        with (
            patch.object(knowledge, "_configure_nltk_if_present"),
            patch.object(knowledge, "_resolve_knowledge_config", return_value=knowledge.KnowledgeApiConfig("", "", "")),
            patch.object(knowledge, "_build_embed_model", return_value=MockEmbedding(embed_dim=3)),
            patch.object(Settings, "_embed_model", None),
        ):
            knowledge.build_tier2_index(corpus_dir=corpus_dir, index_dir=index_dir)

    def _index_text(self, index_dir: Path) -> str:
        store = json.loads((index_dir / "docstore.json").read_text(encoding="utf-8"))
        return "\n".join(item["__data__"]["text"] for item in store["docstore/data"].values())

    def _write_generation_corpus(self, root: Path, name: str) -> Path:
        corpus_dir = root / name
        corpus_dir.mkdir(parents=True)
        (corpus_dir / "0. 进程竞态测试.md").write_text(
            f"## 借阅规则\n\n每人最多借阅 {name} 册。\n",
            encoding="utf-8",
        )
        return corpus_dir

    def _join_index_processes(self, *processes) -> None:
        started = [process for process in processes if process.pid is not None]
        for process in started:
            process.join(timeout=15)
        for process in started:
            if process.is_alive():
                process.terminate()
                process.join(timeout=5)
            self.assertEqual(process.exitcode, 0)

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        root = Path(self.tmpdir.name)
        self.corpus_dir = root / "corpus"
        self.dynamic_corpus_dir = root / "dynamic_corpus"
        self.dynamic_presets_dir = root / "presets"
        self.baseline_index_dir = root / "baseline_index"
        self.runtime_index_dir = root / "runtime_index"
        self.staged_dir = root / "articles"
        for d in (
            self.corpus_dir,
            self.dynamic_corpus_dir,
            self.dynamic_presets_dir,
            self.baseline_index_dir,
            self.staged_dir,
        ):
            d.mkdir(parents=True, exist_ok=True)

        (self.corpus_dir / "0. 常见问题.md").write_text(
            "---\ntitle: 常见问题\nsource: https://www.lib.stu.edu.cn/faq\n---\n\n## 借阅\n\n最多借 20 册。\n",
            encoding="utf-8",
        )
        (self.corpus_dir / "1. 开馆时间.md").write_text(
            "---\nid: opening-hours\ntitle: 开馆时间\naliases:\n  - 几点开门\n---\n\n8:00-22:30。\n",
            encoding="utf-8",
        )

        self.build_calls: list[tuple[Path, Path, Path | None]] = []
        self.reload_calls: list[Path] = []

        def fake_build_index(*, corpus_dir: Path, index_dir: Path, dynamic_corpus_dir: Path | None = None):
            self.build_calls.append((Path(corpus_dir), Path(index_dir), Path(dynamic_corpus_dir) if dynamic_corpus_dir else None))
            files = list_tier2_source_files(corpus_dir, dynamic_corpus_dir=dynamic_corpus_dir)
            index_dir.mkdir(parents=True, exist_ok=True)
            nodes = {}
            for idx, fpath in enumerate(files, start=1):
                nodes[f"n-{idx}"] = {
                    "__data__": {
                        "id_": f"n-{idx}",
                        "text": fpath.read_text(encoding="utf-8"),
                        "metadata": {
                            "doc_title": fpath.stem,
                            "file_name": fpath.name,
                            "source": "https://www.lib.stu.edu.cn/test",
                            "header_path": f"/{fpath.stem}/",
                            "section_title": fpath.stem,
                        },
                    }
                }
            (index_dir / "docstore.json").write_text(
                json.dumps({"docstore/data": nodes}, ensure_ascii=False),
                encoding="utf-8",
            )
            return len(files), len(nodes)

        def fake_reload_index(target_dir: Path) -> bool:
            self.reload_calls.append(Path(target_dir))
            return True

        self.store = SupportStore(root / "support.db")
        self.pipeline = SupportPipeline(self.store)
        self.manager = RagPromotionManager(
            corpus_dir=self.corpus_dir,
            dynamic_corpus_dir=self.dynamic_corpus_dir,
            runtime_index_dir=self.runtime_index_dir,
            staged_dir=self.staged_dir,
            build_index_fn=fake_build_index,
            reload_index_fn=fake_reload_index,
        )

        self.app = FastAPI()
        self.app.state.support_pipeline = self.pipeline
        self.app.state.support_responder = SimpleNamespace(
            corpus_dir=self.corpus_dir,
            dynamic_corpus_dir=self.dynamic_corpus_dir,
            dynamic_presets_dir=self.dynamic_presets_dir,
            runtime_index_dir=self.runtime_index_dir,
            preset_catalog=PresetCatalog.from_corpus_dirs(self.corpus_dir, self.dynamic_presets_dir),
            knowledge_responder=SimpleNamespace(index_dir=self.baseline_index_dir),
            reload_knowledge_index=fake_reload_index,
        )
        self.app.state.article_store = SimpleNamespace(root_dir=self.staged_dir)
        self.app.state.rag_promotion_manager = self.manager
        self.app.include_router(
            create_dashboard_router(
                admin_password="admin-long-password",
                librarian_password="librarian-long-password",
                public_origin=_PUBLIC_ORIGIN,
            )
        )
        self.client = _HttpsASGIClient(self.app)
        self.admin_headers = {
            "authorization": _basic_header("admin", "admin-long-password"),
            "origin": _PUBLIC_ORIGIN,
            "content-type": "application/x-www-form-urlencoded",
        }

    def tearDown(self):
        self.manager.wait_for_idle(timeout=5.0)
        self.store.close()
        self.tmpdir.cleanup()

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

    def test_manual_rebuild_endpoint_requires_csrf_and_rebuilds(self):
        no_csrf = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/index/rebuild",
            body=b"tab=tier2",
            headers={"authorization": self.admin_headers["authorization"], "content-type": "application/x-www-form-urlencoded"},
        )
        self.assertEqual(no_csrf.status_code, 403)

        ok = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/index/rebuild",
            body=b"tab=tier2",
            headers=self.admin_headers,
        )
        self.assertEqual(ok.status_code, 303)
        self.assertIn("result=rebuild-started", ok.headers["location"])
        status = self.manager.wait_for_idle(timeout=5.0)
        self.assertEqual(status.state, "succeeded")
        self.assertEqual(len(self.build_calls), 1)

    def test_last_tier2_document_move_clears_live_and_persisted_answers(self):
        from llama_index.core import Settings
        from llama_index.core.embeddings import MockEmbedding

        from support_backend.assets_migration import mark_category_seeded
        from support_backend.knowledge import KnowledgeApiConfig, Tier2KnowledgeResponder

        mark_category_seeded(self.dynamic_corpus_dir.parent, "corpus")
        filename = "0. 联系方式.md"
        (self.dynamic_corpus_dir / filename).write_text(
            "## 联系方式\n\n- 服务台(东海岸)电话：0754-86500000\n", encoding="utf-8"
        )
        manager = RagPromotionManager(
            corpus_dir=self.corpus_dir,
            dynamic_corpus_dir=self.dynamic_corpus_dir,
            runtime_index_dir=self.runtime_index_dir,
            staged_dir=self.staged_dir,
        )
        with (
            patch("support_backend.knowledge._resolve_knowledge_config", return_value=KnowledgeApiConfig("", "", "")),
            patch("support_backend.knowledge._build_embed_model", return_value=MockEmbedding(embed_dim=3)),
            patch.object(Settings, "_embed_model", None),
        ):
            self.assertEqual(manager.trigger_index_rebuild(synchronous=True).state, "succeeded")
            responder = Tier2KnowledgeResponder(index_dir=self.runtime_index_dir, model_router=object())
            question = "东海岸校区服务台电话是多少？"
            self.assertIn("0754-86500000", responder.query(question).reply_text)
            manager = RagPromotionManager(
                corpus_dir=self.corpus_dir,
                dynamic_corpus_dir=self.dynamic_corpus_dir,
                runtime_index_dir=self.runtime_index_dir,
                staged_dir=self.staged_dir,
                reload_index_fn=responder.reload_from_dir,
            )
            outcome = manager.move_corpus_file(filename, target="background", actor="test", synchronous_rebuild=True)
            self.assertTrue(outcome.ok)
            status = manager.get_rebuild_status()
            self.assertEqual((status.state, status.doc_count, status.chunk_count), ("succeeded", 0, 0))
            self.assertEqual(responder.query(question).outcome, "unsupported")
            restarted = Tier2KnowledgeResponder(index_dir=self.runtime_index_dir, model_router=object())
            self.assertEqual(restarted.query(question).outcome, "unsupported")

    def test_direct_load_and_failed_rebuild_recover_interrupted_index(self):
        from llama_index.core import Settings
        from llama_index.core.embeddings import MockEmbedding

        from support_backend import knowledge

        target = self.runtime_index_dir
        backup = target.with_name(f".{target.name}.index-prev")
        build_kwargs = {"corpus_dir": self.corpus_dir, "index_dir": target}
        with (
            patch.object(knowledge, "_configure_nltk_if_present"),
            patch.object(knowledge, "_resolve_knowledge_config", return_value=knowledge.KnowledgeApiConfig("", "", "")),
            patch.object(knowledge, "_build_embed_model", return_value=MockEmbedding(embed_dim=3)),
            patch.object(Settings, "_embed_model", None),
        ):
            knowledge.build_tier2_index(**build_kwargs)
            target.rename(backup)
            config_error = knowledge.KnowledgeError("rag_config_missing", "缺少 Embedding 配置")
            with (
                patch.object(knowledge, "_resolve_knowledge_config", side_effect=config_error),
                self.assertRaisesRegex(knowledge.KnowledgeError, "rag_config_missing"),
            ):
                knowledge.build_tier2_index(**build_kwargs)

            # A separate reader can find the restored index even though the rebuild failed.
            self.assertTrue((target / "docstore.json").is_file())
            target.rename(backup)
            loaded = knowledge.Tier2KnowledgeResponder(index_dir=target, model_router=object())
            nodes = loaded._retriever.retrieve("借阅")
            self.assertIn("最多借 20 册", nodes[0].node.get_content())

    def test_parallel_publish_waits_for_reload_rollback(self):
        from support_backend import knowledge

        root = Path(self.tmpdir.name) / "parallel-publish"
        root.mkdir()
        older = self._write_generation_corpus(root, "older")
        rejected = self._write_generation_corpus(root, "rejected")
        accepted = self._write_generation_corpus(root, "accepted")
        target = root / "runtime-index"
        self._build_tier2_fixture(older, target)

        context = multiprocessing.get_context("fork")
        reload_started = context.Event()
        reject_reload = context.Event()
        second_lock_attempted = context.Event()
        second_done = context.Event()
        first = context.Process(
            target=_tier2_index_process,
            args=("rollback", rejected, target, None, reload_started, reject_reload, None),
        )
        second = context.Process(
            target=_tier2_index_process,
            args=("publish", accepted, target, second_lock_attempted, None, None, second_done),
        )
        published_early = False
        try:
            first.start()
            self.assertTrue(reload_started.wait(15), "first publisher did not reach reload")
            second.start()
            self.assertTrue(second_lock_attempted.wait(15), "second publisher did not request the process lock")
            published_early = second_done.is_set()
        finally:
            reject_reload.set()
            self._join_index_processes(first, second)

        self.assertFalse(published_early, "second publisher bypassed first publisher's reload rollback")
        self.assertTrue(second_done.is_set())
        self.assertIn("每人最多借阅 accepted 册", self._index_text(target))

    def test_parallel_recovery_waits_for_directory_swap(self):
        root = Path(self.tmpdir.name) / "parallel-recovery"
        root.mkdir()
        older = self._write_generation_corpus(root, "older")
        replacement = self._write_generation_corpus(root, "replacement")
        target = root / "runtime-index"
        self._build_tier2_fixture(older, target)

        context = multiprocessing.get_context("fork")
        backup_created = context.Event()
        finish_publish = context.Event()
        recovery_started = context.Event()
        recovery_lock_attempted = context.Event()
        recovery_done = context.Event()
        publisher = context.Process(
            target=_tier2_index_process,
            args=("pause_publish", replacement, target, None, backup_created, finish_publish, None),
        )
        recovery = context.Process(
            target=_tier2_index_process,
            args=("recover", None, target, recovery_lock_attempted, recovery_started, None, recovery_done),
        )
        recovered_early = False
        try:
            publisher.start()
            self.assertTrue(backup_created.wait(15), "publisher did not reach directory-swap gap")
            recovery.start()
            self.assertTrue(recovery_started.wait(15), "recovery process did not start")
            self.assertTrue(recovery_lock_attempted.wait(15), "recovery did not request the process lock")
            recovered_early = recovery_done.is_set()
        finally:
            finish_publish.set()
            self._join_index_processes(publisher, recovery)

        self.assertFalse(recovered_early, "recovery moved backup while publisher held the swap lock")
        self.assertIn("每人最多借阅 replacement 册", self._index_text(target))

    def test_cold_start_loads_read_only_baseline(self):
        from llama_index.core import Settings
        from llama_index.core.embeddings import MockEmbedding

        from support_backend import knowledge

        corpus_dir = self._write_generation_corpus(Path(self.tmpdir.name), "baseline")
        root = Path(self.tmpdir.name) / "read-only-baseline"
        root.mkdir()
        target = root / "index"
        self._build_tier2_fixture(corpus_dir, target)
        try:
            for path in target.rglob("*"):
                path.chmod(0o555 if path.is_dir() else 0o444)
            target.chmod(0o555)
            root.chmod(0o555)
            with (
                patch.object(knowledge, "_configure_nltk_if_present"),
                patch.object(knowledge, "_resolve_knowledge_config", return_value=knowledge.KnowledgeApiConfig("", "", "")),
                patch.object(knowledge, "_build_embed_model", return_value=MockEmbedding(embed_dim=3)),
                patch.object(Settings, "_embed_model", None),
            ):
                responder = knowledge.Tier2KnowledgeResponder(index_dir=target, model_router=object())
            nodes = responder._retriever.retrieve("借阅")
            self.assertIn("每人最多借阅 baseline 册", nodes[0].node.get_content())
            self.assertFalse(root.joinpath(f".{target.name}.index-lock").exists())
        finally:
            root.chmod(0o700)
            for path in root.rglob("*"):
                if path.is_dir():
                    path.chmod(0o700)

    def test_failed_publish_or_reload_keeps_last_queryable_index(self):
        from llama_index.core import Settings
        from llama_index.core.embeddings import MockEmbedding

        from support_backend import knowledge

        index_dir = self.runtime_index_dir
        source = self.corpus_dir / "0. 常见问题.md"
        build_kwargs = {"corpus_dir": self.corpus_dir, "index_dir": index_dir}
        with (
            patch.object(knowledge, "_configure_nltk_if_present"),
            patch.object(knowledge, "_resolve_knowledge_config", return_value=knowledge.KnowledgeApiConfig("", "", "")),
            patch.object(knowledge, "_build_embed_model", return_value=MockEmbedding(embed_dim=3)),
            patch.object(Settings, "_embed_model", None),
        ):
            knowledge.build_tier2_index(**build_kwargs)
            docstore = index_dir / "docstore.json"
            original_docstore = docstore.read_bytes()
            source.write_text("## 借阅\n\n最多借 30 册。\n", encoding="utf-8")

            rename = Path.rename

            def fail_publish(src, dest):
                if dest == index_dir and src.name.startswith(".index-stage-"):
                    raise OSError("publish failed")
                return rename(src, dest)

            with patch.object(Path, "rename", fail_publish):
                with self.assertRaisesRegex(OSError, "publish failed"):
                    knowledge.build_tier2_index(**build_kwargs)
            self.assertEqual(docstore.read_bytes(), original_docstore)

            def reject_reload(target):
                new_index = knowledge.Tier2KnowledgeResponder(index_dir=target, model_router=object())
                nodes = new_index._retriever.retrieve("借阅")
                self.assertIn("最多借 30 册", nodes[0].node.get_content())
                return False

            manager = RagPromotionManager(
                corpus_dir=self.corpus_dir,
                dynamic_corpus_dir=self.dynamic_corpus_dir,
                runtime_index_dir=index_dir,
                staged_dir=self.staged_dir,
                reload_index_fn=reject_reload,
            )
            status = manager.trigger_index_rebuild(synchronous=True)
            self.assertEqual(status.state, "failed")
            self.assertIn("热加载", status.error_message)
            restarted = knowledge.Tier2KnowledgeResponder(index_dir=index_dir, model_router=object())
            nodes = restarted._retriever.retrieve("借阅")
            self.assertIn("最多借 20 册", nodes[0].node.get_content())
            self.assertEqual(docstore.read_bytes(), original_docstore)

    def test_reload_index_returning_false_marks_rebuild_failed(self):
        fail_manager = RagPromotionManager(
            corpus_dir=self.corpus_dir,
            dynamic_corpus_dir=self.dynamic_corpus_dir,
            runtime_index_dir=self.runtime_index_dir,
            staged_dir=self.staged_dir,
            build_index_fn=self.manager._build_index_fn,
            reload_index_fn=lambda _dir: False,
        )
        status = fail_manager.trigger_index_rebuild(reason="test_reload_false", synchronous=True)
        self.assertEqual(status.state, "failed")
        self.assertIn("热加载", status.error_message)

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

    def test_batch_delete_dynamic_tier2_and_background_coalesces_rebuild_and_renders_controls(self):
        # Seed two dynamic tier2 docs and two dynamic background docs.
        dyn_t2_a = "0. 动态通知A-111111.md"
        dyn_t2_b = "0. 动态通知B-222222.md"
        dyn_bg_a = "9. 动态背景A-333333.md"
        dyn_bg_b = "9. 动态背景B-444444.md"
        for name, title in (
            (dyn_t2_a, "动态通知A"),
            (dyn_t2_b, "动态通知B"),
            (dyn_bg_a, "动态背景A"),
            (dyn_bg_b, "动态背景B"),
        ):
            (self.dynamic_corpus_dir / name).write_text(
                f'---\ntitle: "{title}"\n---\n\n正文内容：{title}。\n',
                encoding="utf-8",
            )

        # Page renders scoped batch controls for both tier2 and background sections.
        page = self.client.https_request(
            "GET",
            "/dashboard/admin/rag",
            query="tab=all",
            headers={"authorization": self.admin_headers["authorization"]},
        )
        self.assertEqual(page.status_code, 200)
        self.assertIn('data-rag-batch-scope="tier2"', page.text)
        self.assertIn('data-rag-batch-scope="background"', page.text)
        self.assertIn('id="rag-tier2-select-all"', page.text)
        self.assertIn('id="rag-background-select-all"', page.text)
        self.assertIn('action="/dashboard/admin/rag/dynamic/delete-batch"', page.text)
        self.assertIn(f'form="rag-tier2-batch-form" name="filename" value="{dyn_t2_a}"', page.text)
        self.assertIn(f'form="rag-background-batch-form" name="filename" value="{dyn_bg_a}"', page.text)
        # Static baseline corpus doc must NOT get a batch checkbox.
        self.assertNotIn('name="filename" value="0. 常见问题.md"', page.text)

        # CSRF & RBAC checks on batch dynamic delete route.
        body_t2 = urlencode(
            [
                ("tab", "tier2"),
                ("filename", dyn_t2_a),
                ("filename", dyn_t2_b),
                ("filename", "0. 常见问题.md"),
                ("filename", "../0. 常见问题.md"),
            ]
        ).encode("utf-8")
        no_csrf = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/dynamic/delete-batch",
            body=body_t2,
            headers={
                "authorization": self.admin_headers["authorization"],
                "content-type": "application/x-www-form-urlencoded",
            },
        )
        self.assertEqual(no_csrf.status_code, 403)

        lib_denied = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/dynamic/delete-batch",
            body=body_t2,
            headers={
                "authorization": _basic_header("librarian", "librarian-long-password"),
                "origin": _PUBLIC_ORIGIN,
                "content-type": "application/x-www-form-urlencoded",
            },
        )
        self.assertEqual(lib_denied.status_code, 403)

        # Empty selection redirects with dynamic-batch-empty.
        empty_resp = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/dynamic/delete-batch",
            body=urlencode({"tab": "tier2"}).encode("utf-8"),
            headers=self.admin_headers,
        )
        self.assertEqual(empty_resp.status_code, 303)
        self.assertIn("result=dynamic-batch-empty", empty_resp.headers["location"])

        # Batch delete 2 dynamic tier2 docs -> deletes both, ignores static/traversal, triggers ONE rebuild.
        del_t2 = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/dynamic/delete-batch",
            body=body_t2,
            headers=self.admin_headers,
        )
        self.assertEqual(del_t2.status_code, 303)
        self.assertIn("result=dynamic-batch-deleted", del_t2.headers["location"])
        self.assertIn("deleted=2", del_t2.headers["location"])
        status = self.manager.wait_for_idle(timeout=5.0)
        self.assertEqual(status.state, "succeeded")
        self.assertEqual(len(self.build_calls), 1)
        self.assertFalse((self.dynamic_corpus_dir / dyn_t2_a).exists())
        self.assertFalse((self.dynamic_corpus_dir / dyn_t2_b).exists())
        self.assertTrue((self.corpus_dir / "0. 常见问题.md").is_file())

        # Batch delete 2 dynamic background docs -> deletes both, does NOT trigger index rebuild.
        body_bg = urlencode(
            [
                ("tab", "background"),
                ("filename", dyn_bg_a),
                ("filename", dyn_bg_b),
            ]
        ).encode("utf-8")
        del_bg = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/dynamic/delete-batch",
            body=body_bg,
            headers=self.admin_headers,
        )
        self.assertEqual(del_bg.status_code, 303)
        self.assertIn("result=dynamic-batch-deleted", del_bg.headers["location"])
        self.assertIn("deleted=2", del_bg.headers["location"])
        self.assertEqual(len(self.build_calls), 1)
        self.assertFalse((self.dynamic_corpus_dir / dyn_bg_a).exists())
        self.assertFalse((self.dynamic_corpus_dir / dyn_bg_b).exists())

        # Notice copy renders cleanly.
        notice_page = self.client.https_request(
            "GET",
            "/dashboard/admin/rag",
            query="tab=tier2&result=dynamic-batch-deleted&deleted=2",
            headers={"authorization": self.admin_headers["authorization"]},
        )
        self.assertEqual(notice_page.status_code, 200)
        self.assertIn("已批量移除 2 篇动态入库文档", notice_page.text)

    def test_bidirectional_corpus_move_single_batch_guards_and_rebuilds(self) -> None:
        bg_doc = "9. 可检索指南-a1b2c3.md"
        t2_doc = "0. 可检索指南-a1b2c3.md"
        orig_text = '---\ntitle: "可检索指南"\nsource: "https://www.lib.stu.edu.cn/guide"\n---\n\n## 说明\n\n全文内容完整保留。\n'
        (self.dynamic_corpus_dir / bg_doc).write_text(orig_text, encoding="utf-8")

        # 1) Page renders move buttons & batch move controls on dynamic docs, NOT on static baseline docs
        page = self.client.https_request(
            "GET",
            "/dashboard/admin/rag",
            query="tab=all",
            headers={"authorization": self.admin_headers["authorization"]},
        )
        self.assertEqual(page.status_code, 200)
        self.assertIn("转向量检索", page.text)
        self.assertIn('action="/dashboard/admin/rag/corpus/move"', page.text)
        self.assertIn('formaction="/dashboard/admin/rag/corpus/move-batch"', page.text)
        self.assertIn("批量转向量检索", page.text)
        self.assertNotIn('name="filename" value="0. 常见问题.md"', page.text)

        # 2) CSRF & RBAC guards on /corpus/move and /corpus/move-batch
        for path in ("/dashboard/admin/rag/corpus/move", "/dashboard/admin/rag/corpus/move-batch"):
            no_csrf = self.client.https_request(
                "POST",
                path,
                body=urlencode({"filename": bg_doc, "target": "tier2", "tab": "background"}).encode("utf-8"),
                headers={
                    "authorization": self.admin_headers["authorization"],
                    "content-type": "application/x-www-form-urlencoded",
                },
            )
            self.assertEqual(no_csrf.status_code, 403)
            lib_denied = self.client.https_request(
                "POST",
                path,
                body=urlencode({"filename": bg_doc, "target": "tier2", "tab": "background"}).encode("utf-8"),
                headers={
                    "authorization": _basic_header("librarian", "librarian-long-password"),
                    "origin": _PUBLIC_ORIGIN,
                    "content-type": "application/x-www-form-urlencoded",
                },
            )
            self.assertEqual(lib_denied.status_code, 403)

        # 3) Move 9.* -> 0.* (tier2) atomically, triggers rebuild, writes audit log, preserves content
        res_to_t2 = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/corpus/move",
            body=urlencode({"filename": bg_doc, "target": "tier2", "tab": "background"}).encode("utf-8"),
            headers=self.admin_headers,
        )
        self.assertEqual(res_to_t2.status_code, 303)
        self.assertIn("result=corpus-moved-tier2", res_to_t2.headers["location"])
        self.assertIn("tab=tier2", res_to_t2.headers["location"])
        self.assertIn("moved=1", res_to_t2.headers["location"])
        self.assertEqual(self.manager.wait_for_idle(timeout=5.0).state, "succeeded")
        self.assertEqual(len(self.build_calls), 1)
        self.assertFalse((self.dynamic_corpus_dir / bg_doc).exists())
        self.assertTrue((self.dynamic_corpus_dir / t2_doc).is_file())
        self.assertEqual((self.dynamic_corpus_dir / t2_doc).read_text(encoding="utf-8"), orig_text)
        audit_lines = (self.dynamic_corpus_dir / "promotion-log.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertTrue(any('"action":"move_corpus_layer"' in ln and '"target":"tier2"' in ln for ln in audit_lines))

        # 4) Move 0.* -> 9.* (background) atomically, triggers rebuild to drop stale chunks
        res_to_bg = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/corpus/move",
            body=urlencode({"filename": t2_doc, "target": "background", "tab": "tier2"}).encode("utf-8"),
            headers=self.admin_headers,
        )
        self.assertEqual(res_to_bg.status_code, 303)
        self.assertIn("result=corpus-moved-background", res_to_bg.headers["location"])
        self.assertIn("tab=background", res_to_bg.headers["location"])
        self.assertEqual(self.manager.wait_for_idle(timeout=5.0).state, "succeeded")
        self.assertEqual(len(self.build_calls), 2)
        self.assertFalse((self.dynamic_corpus_dir / t2_doc).exists())
        self.assertTrue((self.dynamic_corpus_dir / bg_doc).is_file())
        self.assertEqual((self.dynamic_corpus_dir / bg_doc).read_text(encoding="utf-8"), orig_text)

        # 5) Conflict guard: dynamic collision & unseeded static baseline collision never overwrite
        (self.dynamic_corpus_dir / t2_doc).write_text('---\ntitle: "已存在"\n---\n\n保留旧版。\n', encoding="utf-8")
        res_conflict = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/corpus/move",
            body=urlencode({"filename": bg_doc, "target": "tier2", "tab": "background"}).encode("utf-8"),
            headers=self.admin_headers,
        )
        self.assertEqual(res_conflict.status_code, 303)
        self.assertIn("result=corpus-move-conflict", res_conflict.headers["location"])
        self.assertTrue((self.dynamic_corpus_dir / bg_doc).is_file())
        self.assertIn("保留旧版", (self.dynamic_corpus_dir / t2_doc).read_text(encoding="utf-8"))
        self.assertEqual(len(self.build_calls), 2)

        static_collide = "9. 常见问题.md"
        (self.dynamic_corpus_dir / static_collide).write_text('---\ntitle: "同名冲突"\n---\n\n正文。\n', encoding="utf-8")
        res_static_conflict = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/corpus/move",
            body=urlencode({"filename": static_collide, "target": "tier2", "tab": "background"}).encode("utf-8"),
            headers=self.admin_headers,
        )
        self.assertEqual(res_static_conflict.status_code, 303)
        self.assertIn("result=corpus-move-conflict", res_static_conflict.headers["location"])
        self.assertTrue((self.dynamic_corpus_dir / static_collide).is_file())

        # 6) Corrupt YAML 9.* cannot move to tier2, but corrupt 0.* CAN move to background to quarantine it
        bad_bg = "9. 损坏背景.md"
        (self.dynamic_corpus_dir / bad_bg).write_text("---\ntitle: [broken\n---\n\n正文\n", encoding="utf-8")
        res_invalid = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/corpus/move",
            body=urlencode({"filename": bad_bg, "target": "tier2", "tab": "background"}).encode("utf-8"),
            headers=self.admin_headers,
        )
        self.assertEqual(res_invalid.status_code, 303)
        self.assertIn("result=corpus-move-invalid", res_invalid.headers["location"])
        self.assertTrue((self.dynamic_corpus_dir / bad_bg).is_file())
        self.assertEqual(len(self.build_calls), 2)

        bad_t2 = "0. 损坏语料.md"
        (self.dynamic_corpus_dir / bad_t2).write_text("---\ntitle: [broken\n---\n\n正文\n", encoding="utf-8")
        res_quarantine = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/corpus/move",
            body=urlencode({"filename": bad_t2, "target": "background", "tab": "tier2"}).encode("utf-8"),
            headers=self.admin_headers,
        )
        self.assertEqual(res_quarantine.status_code, 303)
        self.assertIn("result=corpus-moved-background", res_quarantine.headers["location"])
        self.assertEqual(self.manager.wait_for_idle(timeout=5.0).state, "succeeded")
        self.assertEqual(len(self.build_calls), 3)
        self.assertTrue((self.dynamic_corpus_dir / "9. 损坏语料.md").is_file())

        # 7) Path traversal, 1.* preset, symlink, and same-layer no-op are safely rejected
        symlink_src = self.dynamic_corpus_dir / "9. 软链测试.md"
        try:
            symlink_src.symlink_to(self.dynamic_corpus_dir / bg_doc)
            has_symlink = True
        except OSError:
            has_symlink = False
        if has_symlink:
            out_sym = self.manager.move_corpus_file("9. 软链测试.md", target="tier2", actor="admin")
            self.assertFalse(out_sym.ok)
            self.assertGreater(out_sym.invalid_count, 0)
        for bad_name, tgt in (("../0. 常见问题.md", "background"), ("1. 开馆时间.md", "background"), (bg_doc, "background")):
            out_bad = self.manager.move_corpus_file(bad_name, target=tgt, actor="admin")
            self.assertFalse(out_bad.ok)
            self.assertEqual(out_bad.moved_count, 0)

        # 8) Batch move coalesces into ONE rebuild + partial skip notice
        batch_bg_a = "9. 批量A.md"
        batch_bg_b = "9. 批量B.md"
        for fname in (batch_bg_a, batch_bg_b):
            (self.dynamic_corpus_dir / fname).write_text(f'---\ntitle: "{fname}"\n---\n\n## 内容\n\n正文。\n', encoding="utf-8")
        res_batch_t2 = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/corpus/move-batch",
            body=urlencode(
                [("tab", "background"), ("target", "tier2"), ("filename", batch_bg_a), ("filename", batch_bg_b), ("filename", bad_bg)]
            ).encode("utf-8"),
            headers=self.admin_headers,
        )
        self.assertEqual(res_batch_t2.status_code, 303)
        self.assertIn("result=corpus-moved-tier2", res_batch_t2.headers["location"])
        self.assertIn("moved=2", res_batch_t2.headers["location"])
        self.assertIn("skipped=1", res_batch_t2.headers["location"])
        self.assertEqual(self.manager.wait_for_idle(timeout=5.0).state, "succeeded")
        self.assertEqual(len(self.build_calls), 4)
        self.assertTrue((self.dynamic_corpus_dir / "0. 批量A.md").is_file())
        self.assertTrue((self.dynamic_corpus_dir / "0. 批量B.md").is_file())

        res_batch_bg = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/corpus/move-batch",
            body=urlencode(
                [("tab", "all"), ("target", "background"), ("filename", "0. 批量A.md"), ("filename", "0. 批量B.md")]
            ).encode("utf-8"),
            headers=self.admin_headers,
        )
        self.assertEqual(res_batch_bg.status_code, 303)
        self.assertIn("result=corpus-moved-background", res_batch_bg.headers["location"])
        self.assertIn("tab=all", res_batch_bg.headers["location"])
        self.assertEqual(self.manager.wait_for_idle(timeout=5.0).state, "succeeded")
        self.assertEqual(len(self.build_calls), 5)

        notice_warn = self.client.https_request(
            "GET",
            "/dashboard/admin/rag",
            query="tab=tier2&result=corpus-moved-tier2&moved=2&skipped=1",
            headers={"authorization": self.admin_headers["authorization"]},
        )
        self.assertEqual(notice_warn.status_code, 200)
        self.assertIn("已转移 2 篇文档至 0. 向量检索语料并启动后台索引重建，跳过 1 篇", notice_warn.text)


if __name__ == "__main__":
    unittest.main()
