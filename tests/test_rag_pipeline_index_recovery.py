from __future__ import annotations

import multiprocessing
import unittest
from pathlib import Path
from unittest.mock import patch
from support_backend.rag_pipeline import RagPromotionManager

if __package__:
    from tests._rag_pipeline_fixtures import (
        _RagPromotionPipelineTestsSupport,
        _tier2_index_process,
    )
else:
    from _rag_pipeline_fixtures import (
        _RagPromotionPipelineTestsSupport,
        _tier2_index_process,
    )

class RagPromotionPipelineTestsIndexRecovery(_RagPromotionPipelineTestsSupport):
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

if __name__ == "__main__":
    unittest.main()
