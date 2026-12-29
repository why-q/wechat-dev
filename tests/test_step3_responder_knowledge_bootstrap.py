from __future__ import annotations

import asyncio
import os
from pathlib import Path
import unittest
from unittest.mock import patch
from support_backend import SupportPipeline, SupportStore, Tier2KnowledgeResponder
from support_backend.knowledge import KnowledgeError

if __package__:
    from tests._step3_responder_fixtures import (
        _PipelineFiltersAndKnowledgeRegressionTestsSupport,
    )
else:
    from _step3_responder_fixtures import (
        _PipelineFiltersAndKnowledgeRegressionTestsSupport,
    )

class PipelineFiltersAndKnowledgeRegressionTestsKnowledgeBootstrap(_PipelineFiltersAndKnowledgeRegressionTestsSupport):
    def test_knowledge_build_and_reload_use_model_router_embedding_and_url_validation(self):
        from unittest.mock import MagicMock
        from support_backend.knowledge import KnowledgeError, Tier2KnowledgeResponder, build_tier2_index, load_knowledge_api_config
        from support_backend.llm_client import UnifiedModelRouter
        from support_backend.model_config import ModelRegistry, SLOT_RAG_EMBEDDING

        # SSRF URL validation via validate_http_base_url blocks metadata/loopback by default.
        with patch.dict(os.environ, {"SUPPORT_ALLOW_PRIVATE_MODEL_URLS": "0"}, clear=False):
            with self.assertRaises(KnowledgeError):
                load_knowledge_api_config(
                    {
                        "RAG_EMBEDDING_API_BASE": "http://169.254.169.254/latest",
                        "RAG_EMBEDDING_API_KEY": "sk-test",
                        "RAG_EMBEDDING_MODEL": "emb-1",
                    },
                    require_llm=False,
                )

        root = Path(self.tmpdir.name)
        corpus_dir = root / "corpus"
        corpus_dir.mkdir()
        (corpus_dir / "0. 测试.md").write_text(
            "---\ntitle: 测试文档\nsource: https://www.lib.stu.edu.cn/test\n---\n\n## 第一节\n\n测试正文内容。\n",
            encoding="utf-8",
        )
        index_dir = root / "index_v2"
        models_path = root / "models.json"
        registry = ModelRegistry(models_path, env={})
        registry.upsert_provider(
            provider_id="emb_prov",
            name="Embed Provider",
            protocol="openai_chat",
            base_url="https://embed.example.com/v1",
            api_key="sk-emb-v1",
        )
        registry.upsert_model(
            {
                "id": "emb_v1",
                "provider_id": "emb_prov",
                "model_name": "text-embedding-v1",
                "capabilities": ["embedding"],
            }
        )
        registry.update_slots({SLOT_RAG_EMBEDDING: {"primary": "emb_v1", "fallbacks": []}})

        embed_calls: list[dict[str, object]] = []

        def fake_embed_caller(resolved, texts, *, timeout_seconds):
            embed_calls.append(
                {
                    "model_id": resolved.id,
                    "model_name": resolved.model.model_name,
                    "api_key": resolved.provider.api_key,
                    "texts": list(texts),
                }
            )
            return [[0.1] * 8 for _ in texts]

        router = UnifiedModelRouter(registry, embedding_caller=fake_embed_caller)

        def fake_vector_index(nodes, storage_context, embed_model, show_progress=False):
            embed_model.get_text_embedding_batch([n.get_content() for n in nodes])
            idx = MagicMock()
            def persist(persist_dir):
                Path(persist_dir).mkdir(parents=True, exist_ok=True)
                (Path(persist_dir) / "docstore.json").write_text("{}", encoding="utf-8")
            idx.storage_context.persist.side_effect = persist
            return idx

        with (
            patch("support_backend.knowledge._configure_nltk_if_present"),
            patch("llama_index.core.VectorStoreIndex", side_effect=fake_vector_index),
        ):
            docs_n, chunks_n = build_tier2_index(
                corpus_dir=corpus_dir,
                index_dir=index_dir,
                env={},
                model_router=router,
            )
        self.assertEqual(docs_n, 1)
        self.assertGreaterEqual(chunks_n, 1)
        self.assertEqual(embed_calls[-1]["model_name"], "text-embedding-v1")
        self.assertEqual(embed_calls[-1]["api_key"], "sk-emb-v1")

        # Now initialize Tier2KnowledgeResponder and verify reload_from_dir refreshes embedding model after router update!
        loaded_embeds: list[object] = []

        def fake_load_index(storage_context, embed_model):
            loaded_embeds.append(embed_model)
            idx = MagicMock()
            idx.as_retriever.return_value = MagicMock()
            return idx

        with (
            patch("support_backend.knowledge._configure_nltk_if_present"),
            patch("llama_index.core.StorageContext.from_defaults", return_value=MagicMock()),
            patch("llama_index.core.load_index_from_storage", side_effect=fake_load_index),
        ):
            t2 = Tier2KnowledgeResponder(index_dir=index_dir, env={}, model_router=router)
            self.assertEqual(t2._embed_model.model_name, "text-embedding-v1")
            t2._embed_model.get_query_embedding("v1查询")
            self.assertEqual(embed_calls[-1]["model_name"], "text-embedding-v1")

            # Switch SLOT_RAG_EMBEDDING to a new model on disk/registry.
            registry.upsert_model(
                {
                    "id": "emb_v2",
                    "provider_id": "emb_prov",
                    "model_name": "text-embedding-v2",
                    "capabilities": ["embedding"],
                }
            )
            registry.update_slots({SLOT_RAG_EMBEDDING: {"primary": "emb_v2", "fallbacks": []}})

            t2.reload_from_dir(index_dir)
            self.assertEqual(t2._embed_model.model_name, "text-embedding-v2")
            t2._embed_model.get_query_embedding("v2查询")
            self.assertEqual(embed_calls[-1]["model_name"], "text-embedding-v2")
            self.assertIsNot(loaded_embeds[0], loaded_embeds[1])

    def test_pipeline_stop_drains_fast_task_and_cancels_hung_task(self):
        async def scenario():
            now = [1_764_500_000.0]
            store = SupportStore(
                Path(self.tmpdir.name) / "drain.db",
                merge_enabled=False,
                clock=lambda: now[0],
            )
            fast_started = asyncio.Event()
            hung_started = asyncio.Event()
            hung_cancelled = False
            committed_texts: list[str] = []

            async def triage_fn(outcome):
                text = outcome.batch.merged_text or ""
                if "快任务" in text:
                    fast_started.set()
                    await asyncio.sleep(0.05)
                    return "fast_ok"
                hung_started.set()
                nonlocal hung_cancelled
                try:
                    await asyncio.sleep(30.0)
                except asyncio.CancelledError:
                    hung_cancelled = True
                    raise
                return "never"

            async def commit_handler(outcome, triage_result):
                committed_texts.append(f"{outcome.batch.merged_text}:{triage_result}")

            pipeline = SupportPipeline(
                store,
                triage_fn=triage_fn,
                commit_handler=commit_handler,
                purge_interval_seconds=0.0,
            )
            try:
                await pipeline.start()
                p_fast = {
                    "to_user": "gh_lib",
                    "from_user": "o_fast",
                    "msg_type": "text",
                    "msg_id": "drain-fast-1",
                    "content": "这是快任务查询",
                }
                p_hung = {
                    "to_user": "gh_lib",
                    "from_user": "o_hung",
                    "msg_type": "text",
                    "msg_id": "drain-hung-1",
                    "content": "这是卡住任务查询",
                }
                await pipeline.process_ingest_side_effects(pipeline.ingest_sync(p_fast), p_fast)
                await pipeline.process_ingest_side_effects(pipeline.ingest_sync(p_hung), p_hung)
                await asyncio.wait_for(fast_started.wait(), timeout=2.0)
                await asyncio.wait_for(hung_started.wait(), timeout=2.0)

                started_stop = asyncio.get_running_loop().time()
                await pipeline.stop(drain_timeout_seconds=0.25)
                elapsed = asyncio.get_running_loop().time() - started_stop

                self.assertEqual(committed_texts, ["这是快任务查询:fast_ok"])
                self.assertTrue(hung_cancelled)
                self.assertLess(elapsed, 2.0)
                self.assertEqual(pipeline._active_tasks, {})
            finally:
                store.close()

        asyncio.run(scenario())

if __name__ == "__main__":
    unittest.main()
