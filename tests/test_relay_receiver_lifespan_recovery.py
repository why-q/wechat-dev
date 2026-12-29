from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import stat
import subprocess
import sys
import unittest
from pathlib import Path
from textwrap import dedent
from unittest.mock import patch
import relay_receiver

if __package__:
    from tests._relay_receiver_fixtures import (
        _RelayReceiverTestsSupport,
    )
else:
    from _relay_receiver_fixtures import (
        _RelayReceiverTestsSupport,
    )

class RelayReceiverTestsLifespanRecovery(_RelayReceiverTestsSupport):
    def test_lifespan_finally_clears_all_app_state_attributes(self):
        db_path = Path(self.tmpdir.name) / "relay" / "lifespan.db"

        async def run_lifespan():
            with (
                patch.object(relay_receiver, "_AUTH_TOKEN", "lifespan-token"),
                patch.object(relay_receiver, "_INGEST_TOKEN", ""),
                patch.object(relay_receiver, "_ADMIN_TOKEN", ""),
                patch.object(relay_receiver, "_LOG_PATH", self.log_path),
                patch.object(relay_receiver, "_SUPPORT_DB_PATH_RAW", str(db_path)),
                patch.object(relay_receiver, "_SUPPORT_TIER2_ENABLED", False),
                patch.object(relay_receiver, "_SUPPORT_MONITOR_ENABLED", False),
            ):
                async with relay_receiver._lifespan(relay_receiver.app):
                    relay_receiver.app.state.eval_workspace = object()
                    self.assertIsNotNone(relay_receiver.app.state.article_store)
                    self.assertIsNotNone(relay_receiver.app.state.relay_store)
                    self.assertIsNotNone(relay_receiver.app.state.rag_promotion_manager)

        asyncio.run(run_lifespan())
        for attr in (
            "article_store",
            "relay_store",
            "rag_promotion_manager",
            "service_monitor",
            "model_registry",
            "model_router",
            "eval_workspace",
            "support_responder",
            "support_pipeline",
        ):
            self.assertIsNone(getattr(relay_receiver.app.state, attr, None), msg=f"{attr} not cleared")

    def test_articles_list_returns_503_on_corrupt_manifest(self):
        articles_dir = Path(self.tmpdir.name) / "corrupt-articles"
        articles_dir.mkdir(parents=True, exist_ok=True)
        (articles_dir / "manifest.json").write_text("{not-valid-json", encoding="utf-8")
        relay_receiver.app.state.article_store = relay_receiver.ArticleArchiveStore(articles_dir)
        auth = {"authorization": "Bearer admin-tok"}
        with patch.object(relay_receiver, "_ADMIN_TOKEN", "admin-tok"):
            list_res = self.client.request("GET", "/relay/articles", headers=auth)
        self.assertEqual(list_res.status_code, 503)
        self.assertEqual(json.loads(list_res.text), {"detail": "article manifest corrupt"})

    def test_shutdown_closes_database_after_stop_failure(self):
        async def exercise(component):
            stop = component.stop

            async def fail_after_stop(instance):
                await stop(instance)
                raise RuntimeError("stop failed")

            with (
                patch.object(relay_receiver, "_AUTH_TOKEN", "lifespan-token"),
                patch.object(relay_receiver, "_LOG_PATH", self.log_path),
                patch.object(relay_receiver, "_SUPPORT_DB_PATH_RAW", str(self.log_path.with_suffix(".db"))),
                patch.object(relay_receiver, "_SUPPORT_TIER2_ENABLED", False),
                patch.object(relay_receiver, "_SUPPORT_MONITOR_ENABLED", False),
                patch.object(component, "stop", fail_after_stop),
                self.assertRaisesRegex(RuntimeError, "stop failed"),
            ):
                async with relay_receiver._lifespan(relay_receiver.app):
                    connection = relay_receiver.app.state.support_pipeline.store._conn
            with self.assertRaises(sqlite3.ProgrammingError):
                connection.execute("SELECT 1")
            self.assertIsNone(relay_receiver.app.state.support_pipeline)

        for component in (relay_receiver.ServiceMonitor, relay_receiver.SupportPipeline):
            with self.subTest(component=component):
                asyncio.run(exercise(component))

    def test_lifespan_cleans_up_on_partial_startup_failure(self):
        db_path = Path(self.tmpdir.name) / "relay" / "partial-fail.db"
        stop_called = False
        orig_stop = relay_receiver.SupportPipeline.stop

        async def tracked_stop(self_pipeline, *args, **kwargs):
            nonlocal stop_called
            stop_called = True
            return await orig_stop(self_pipeline, *args, **kwargs)

        async def run_partial_fail():
            with (
                patch.object(relay_receiver, "_AUTH_TOKEN", "lifespan-token"),
                patch.object(relay_receiver, "_INGEST_TOKEN", ""),
                patch.object(relay_receiver, "_ADMIN_TOKEN", ""),
                patch.object(relay_receiver, "_LOG_PATH", self.log_path),
                patch.object(relay_receiver, "_SUPPORT_DB_PATH_RAW", str(db_path)),
                patch.object(relay_receiver, "_SUPPORT_TIER2_ENABLED", False),
                patch.object(relay_receiver, "_SUPPORT_MONITOR_ENABLED", False),
                patch.object(relay_receiver.SupportPipeline, "stop", tracked_stop),
                patch.object(
                    relay_receiver.ServiceMonitor,
                    "start",
                    side_effect=RuntimeError("monitor boom"),
                ),
            ):
                with self.assertRaisesRegex(RuntimeError, "monitor boom"):
                    async with relay_receiver._lifespan(relay_receiver.app):
                        pass

        asyncio.run(run_partial_fail())
        self.assertTrue(stop_called)
        self.assertIsNone(getattr(relay_receiver.app.state, "support_pipeline", None))
        self.assertIsNone(getattr(relay_receiver.app.state, "service_monitor", None))
        self.assertIsNone(getattr(relay_receiver.app.state, "relay_store", None))

    def test_lifespan_recovers_runtime_index_after_interrupted_publish(self):
        from llama_index.core import Settings
        from llama_index.core.embeddings import MockEmbedding

        from support_backend import knowledge, rag_pipeline

        root = Path(self.tmpdir.name) / "recovery"
        corpus_dir = root / "sources"
        corpus_dir.mkdir(parents=True)
        source = corpus_dir / "0. 借阅.md"
        source.write_text("## 借阅规则\n\n每人可以借 20 册。\n", encoding="utf-8")
        runtime_dir = root / "runtime-index"
        baseline_dir = root / "bundled-index"
        baseline_dir.mkdir()
        (baseline_dir / "docstore.json").write_text("{}", encoding="utf-8")

        with (
            patch.object(knowledge, "_configure_nltk_if_present"),
            patch.object(knowledge, "_resolve_knowledge_config", return_value=knowledge.KnowledgeApiConfig("", "", "")),
            patch.object(knowledge, "_build_embed_model", return_value=MockEmbedding(embed_dim=3)),
            patch.object(Settings, "_embed_model", None),
        ):
            knowledge.build_tier2_index(corpus_dir=corpus_dir, index_dir=runtime_dir)
            source.write_text("## 借阅规则\n\n每人可以借 30 册。\n", encoding="utf-8")
            crash = subprocess.run(
                [sys.executable, "-B", "-c", dedent("""\
                    import os
                    import sys
                    from pathlib import Path
                    from unittest.mock import patch
                    from llama_index.core.embeddings import MockEmbedding
                    from support_backend import knowledge

                    corpus, target = map(Path, sys.argv[1:])
                    rename = Path.rename

                    def interrupt_publish(src, dest):
                        if Path(dest) == target and src.name.startswith('.index-stage-'):
                            os._exit(73)
                        return rename(src, dest)

                    with (
                        patch.object(knowledge, '_configure_nltk_if_present'),
                        patch.object(knowledge, '_resolve_knowledge_config', return_value=knowledge.KnowledgeApiConfig('', '', '')),
                        patch.object(knowledge, '_build_embed_model', return_value=MockEmbedding(embed_dim=3)),
                        patch.object(Path, 'rename', interrupt_publish),
                    ):
                        knowledge.build_tier2_index(corpus_dir=corpus, index_dir=target)
                """), str(corpus_dir), str(runtime_dir)],
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(crash.returncode, 73, crash.stderr)
            self.assertFalse(runtime_dir.exists())

            async def restart():
                async with relay_receiver._lifespan(relay_receiver.app):
                    loaded = relay_receiver.app.state.support_responder.knowledge_responder
                    self.assertIsNotNone(loaded)
                    self.assertEqual(loaded.index_dir, runtime_dir)
                    nodes = loaded._retriever.retrieve("借阅规则")
                    self.assertIn("每人可以借 20 册", nodes[0].node.get_content())
                    self.assertEqual(stat.S_IMODE(runtime_dir.stat().st_mode), 0o700)

            with (
                patch.dict(os.environ, {"SUPPORT_RUNTIME_INDEX_DIR": str(runtime_dir)}),
                patch.object(relay_receiver, "_AUTH_TOKEN", "lifespan-token"),
                patch.object(relay_receiver, "_INGEST_TOKEN", ""),
                patch.object(relay_receiver, "_ADMIN_TOKEN", ""),
                patch.object(relay_receiver, "_LOG_PATH", self.log_path),
                patch.object(relay_receiver, "_SUPPORT_DB_PATH_RAW", str(root / "support.db")),
                patch.object(relay_receiver, "_SUPPORT_CORPUS_DIR_RAW", str(corpus_dir)),
                patch.object(relay_receiver, "_SUPPORT_INDEX_DIR_RAW", str(baseline_dir)),
                patch.object(relay_receiver, "_SUPPORT_TIER2_ENABLED", True),
                patch.object(relay_receiver, "_SUPPORT_MONITOR_ENABLED", False),
                patch.object(rag_pipeline, "build_tier2_index") as rebuild,
            ):
                asyncio.run(restart())
                legacy_backup = runtime_dir.rename(root / ".index-prev-123-456")
                asyncio.run(restart())
                self.assertFalse(legacy_backup.exists())
                rebuild.assert_not_called()

    def test_lifespan_retains_baseline_index_dir_and_tier2_enabled_after_cold_start_skip(self):
        root = Path(self.tmpdir.name) / "cold-tier2"
        db_path = root / "support.db"
        baseline_dir = root / "bundled-index"
        baseline_dir.mkdir(parents=True, exist_ok=True)
        (baseline_dir / "docstore.json").write_text("{}", encoding="utf-8")
        models_path = root / "models.json"
        models_path.write_text('{"version": 1, "providers": [], "models": [], "slots": {}}', encoding="utf-8")
        captured: dict[str, object] = {}

        async def run_cold_start():
            with (
                patch.dict(os.environ, {"SUPPORT_MODELS_CONFIG_PATH": str(models_path)}),
                patch.object(relay_receiver, "_AUTH_TOKEN", "lifespan-token"),
                patch.object(relay_receiver, "_INGEST_TOKEN", ""),
                patch.object(relay_receiver, "_ADMIN_TOKEN", ""),
                patch.object(relay_receiver, "_LOG_PATH", self.log_path),
                patch.object(relay_receiver, "_SUPPORT_DB_PATH_RAW", str(db_path)),
                patch.object(relay_receiver, "_SUPPORT_INDEX_DIR_RAW", str(baseline_dir)),
                patch.object(relay_receiver, "_SUPPORT_TIER2_ENABLED", True),
                patch.object(relay_receiver, "_SUPPORT_MONITOR_ENABLED", False),
            ):
                async with relay_receiver._lifespan(relay_receiver.app):
                    resp = relay_receiver.app.state.support_responder
                    captured["knowledge_responder"] = resp.knowledge_responder
                    captured["baseline_index_dir"] = resp.baseline_index_dir
                    captured["runtime_index_dir"] = resp.runtime_index_dir
                    captured["tier2_enabled"] = resp.tier2_enabled

        asyncio.run(run_cold_start())
        self.assertIsNone(captured["knowledge_responder"])
        self.assertEqual(captured["baseline_index_dir"], baseline_dir)
        self.assertEqual(captured["runtime_index_dir"], db_path.parent / "index_v2")
        self.assertTrue(captured["tier2_enabled"])

if __name__ == "__main__":
    unittest.main()
