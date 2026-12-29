from __future__ import annotations

import asyncio
import os
from pathlib import Path
import unittest
from unittest.mock import patch
from support_backend import (
    SupportPipeline,
    SupportResponder,
    SupportStore,
    Tier2KnowledgeResponder,
)
from support_backend.knowledge import KnowledgeError

if __package__:
    from tests._step3_responder_fixtures import (
        _PipelineFiltersAndKnowledgeRegressionTestsSupport,
    )
else:
    from _step3_responder_fixtures import (
        _PipelineFiltersAndKnowledgeRegressionTestsSupport,
    )

class PipelineFiltersAndKnowledgeRegressionTestsModelAndEmbeddingConfig(_PipelineFiltersAndKnowledgeRegressionTestsSupport):
    def test_knowledge_query_rotates_embedding_key_reload_propagates_invalid_url_and_cold_reload_thresholds(self):
        from unittest.mock import MagicMock
        from llama_index.core.embeddings import MockEmbedding
        from support_backend.knowledge import KnowledgeError, Tier2KnowledgeResponder
        from support_backend.llm_client import UnifiedModelRouter
        from support_backend.model_config import ModelRegistry, SLOT_RAG_EMBEDDING, SLOT_TIER2_RAG_CHAT

        root = Path(self.tmpdir.name)
        index_dir = root / "index_rot"
        index_dir.mkdir()
        (index_dir / "docstore.json").write_text("{}", encoding="utf-8")

        registry = ModelRegistry(root / "models_rot.json", env={})
        registry.upsert_provider(
            provider_id="emb_p",
            name="Embed Provider",
            protocol="openai_chat",
            base_url="https://embed.example.com/v1",
            api_key="sk-key-old",
        )
        registry.upsert_model(
            {
                "id": "emb_m",
                "provider_id": "emb_p",
                "model_name": "text-embedding-v1",
                "capabilities": ["embedding"],
            }
        )
        registry.upsert_model(
            {
                "id": "chat_m",
                "provider_id": "emb_p",
                "model_name": "chat-v1",
                "capabilities": ["chat"],
            }
        )
        registry.update_slots(
            {
                SLOT_RAG_EMBEDDING: {"primary": "emb_m", "fallbacks": []},
                SLOT_TIER2_RAG_CHAT: {"primary": "chat_m", "fallbacks": []},
            }
        )
        embed_calls: list[dict[str, object]] = []

        def fake_embed_caller(resolved, texts, *, timeout_seconds):
            embed_calls.append({"api_key": resolved.provider.api_key, "texts": list(texts)})
            return [[0.1] * 8 for _ in texts]

        router = UnifiedModelRouter(registry, embedding_caller=fake_embed_caller)

        fake_retriever = MagicMock()
        fake_retriever._embed_model = None

        def _fake_retrieve(q):
            fake_retriever._embed_model.get_query_embedding(q)
            return []

        fake_retriever.retrieve.side_effect = _fake_retrieve

        def fake_load_index(storage_context, embed_model):
            fake_retriever._embed_model = embed_model
            idx = MagicMock()
            idx.as_retriever.return_value = fake_retriever
            return idx

        with (
            patch("support_backend.knowledge._configure_nltk_if_present"),
            patch("llama_index.core.StorageContext.from_defaults", return_value=MagicMock()),
            patch("llama_index.core.load_index_from_storage", side_effect=fake_load_index),
        ):
            t2 = Tier2KnowledgeResponder(index_dir=index_dir, env={}, model_router=router)
            t2._embed_model.get_query_embedding("init")
            self.assertEqual(embed_calls[-1]["api_key"], "sk-key-old")
            old_embed = t2._embed_model

            # Rotate API key in ModelRegistry (no index rebuild, no reload_from_dir).
            registry.upsert_provider(
                provider_id="emb_p",
                name="Embed Provider",
                protocol="openai_chat",
                base_url="https://embed.example.com/v1",
                api_key="sk-key-rotated",
            )
            res = t2.query("图书馆几点关门")
            self.assertEqual(res.outcome, "unsupported")
            self.assertEqual(embed_calls[-1]["api_key"], "sk-key-rotated")
            self.assertIsNot(t2._embed_model, old_embed)
            self.assertIs(fake_retriever._embed_model, t2._embed_model)
            self.assertEqual(t2._router_version, registry.version)

            # Invalid SSRF URL on reload_from_dir() MUST raise KnowledgeError(rag_config_invalid), not silently swallow!
            with patch.dict(os.environ, {"SUPPORT_ALLOW_PRIVATE_MODEL_URLS": "1"}, clear=False):
                registry.upsert_provider(
                    provider_id="emb_p",
                    name="Embed Provider",
                    protocol="openai_chat",
                    base_url="http://127.0.0.1:9999/v1",
                    api_key="sk-key-bad",
                )
            with patch.dict(os.environ, {"SUPPORT_ALLOW_PRIVATE_MODEL_URLS": "0"}, clear=False):
                with self.assertRaises(KnowledgeError) as ctx:
                    t2.reload_from_dir(index_dir)
                self.assertEqual(ctx.exception.code, "rag_config_invalid")

        # Cold reload on SupportResponder preserves startup top_k / min_score / long_threshold and logs warning on error.
        store = SupportStore(self.db_path, merge_enabled=False)
        try:
            responder = SupportResponder(
                store=store,
                preset_catalog=self.catalog,
                knowledge_responder=None,
                tier2_top_k=7,
                tier2_min_score=0.42,
                tier2_long_threshold=310,
                model_router=router,
            )
            seen_init_kwargs: list[dict[str, object]] = []

            def fake_t2_ctor(**kwargs):
                seen_init_kwargs.append(kwargs)
                obj = MagicMock()
                obj.generate_clarify_question = lambda q, p: "clarify"
                return obj

            with patch("support_backend.responder.Tier2KnowledgeResponder", side_effect=fake_t2_ctor):
                self.assertTrue(responder.reload_knowledge_index(index_dir))
            self.assertEqual(seen_init_kwargs[-1]["top_k"], 7)
            self.assertAlmostEqual(seen_init_kwargs[-1]["min_score"], 0.42)
            self.assertEqual(seen_init_kwargs[-1]["long_threshold"], 310)

            responder.knowledge_responder = None
            with (
                patch(
                    "support_backend.responder.Tier2KnowledgeResponder",
                    side_effect=KnowledgeError("rag_config_invalid", "bad url"),
                ),
                self.assertLogs("uvicorn.error", level="WARNING") as logs,
            ):
                self.assertFalse(responder.reload_knowledge_index(index_dir))
            self.assertTrue(any("cold-init reload failed" in msg for msg in logs.output))
        finally:
            store.close()

    def test_disabled_models_json_embedding_blocks_env_fallback_and_clears_stale_client(self):
        from unittest.mock import MagicMock
        from llama_index.core.embeddings import MockEmbedding
        from support_backend.knowledge import KnowledgeError, Tier2KnowledgeResponder, build_tier2_index
        from support_backend.llm_client import UnifiedModelRouter
        from support_backend.model_config import ModelRegistry, SLOT_RAG_EMBEDDING, SLOT_TIER2_RAG_CHAT

        root = Path(self.tmpdir.name)
        corpus_dir = root / "corpus_dis"
        corpus_dir.mkdir()
        (corpus_dir / "0. 测试.md").write_text(
            "---\ntitle: 测试\nsource: https://www.lib.stu.edu.cn/test\n---\n\n## 规则\n\n测试正文。\n",
            encoding="utf-8",
        )
        index_dir = root / "index_dis"
        index_dir.mkdir()
        (index_dir / "docstore.json").write_text("{}", encoding="utf-8")

        legacy_env = {
            "RAG_EMBEDDING_API_BASE": "https://legacy-emb.example.com/v1",
            "RAG_EMBEDDING_API_KEY": "sk-legacy-emb",
            "RAG_EMBEDDING_MODEL": "legacy-emb-model",
        }
        registry = ModelRegistry(root / "models_dis.json", env={})
        registry.upsert_provider(
            provider_id="emb_p",
            name="Embed Provider",
            protocol="openai_chat",
            base_url="https://embed.example.com/v1",
            api_key="sk-key-active",
        )
        registry.upsert_model(
            {
                "id": "emb_m",
                "provider_id": "emb_p",
                "model_name": "text-embedding-v1",
                "capabilities": ["embedding"],
            }
        )
        registry.upsert_model(
            {
                "id": "chat_m",
                "provider_id": "emb_p",
                "model_name": "chat-v1",
                "capabilities": ["chat"],
            }
        )
        registry.update_slots(
            {
                SLOT_RAG_EMBEDDING: {"primary": "emb_m", "fallbacks": []},
                SLOT_TIER2_RAG_CHAT: {"primary": "chat_m", "fallbacks": []},
            }
        )
        embed_calls: list[dict[str, object]] = []

        def fake_embed_caller(resolved, texts, *, timeout_seconds):
            embed_calls.append({"api_key": resolved.provider.api_key, "texts": list(texts)})
            return [[0.1] * 8 for _ in texts]

        router = UnifiedModelRouter(registry, embedding_caller=fake_embed_caller)

        fake_retriever = MagicMock()
        fake_retriever._embed_model = None

        def _fake_retrieve(q):
            fake_retriever._embed_model.get_query_embedding(q)
            return []

        fake_retriever.retrieve.side_effect = _fake_retrieve

        def fake_load_index(storage_context, embed_model):
            fake_retriever._embed_model = embed_model
            idx = MagicMock()
            idx.as_retriever.return_value = fake_retriever
            return idx

        with (
            patch("support_backend.knowledge._configure_nltk_if_present"),
            patch("llama_index.core.StorageContext.from_defaults", return_value=MagicMock()),
            patch("llama_index.core.load_index_from_storage", side_effect=fake_load_index),
        ):
            t2 = Tier2KnowledgeResponder(index_dir=index_dir, env=legacy_env, model_router=router)
            t2._embed_model.get_query_embedding("init")
            self.assertEqual(embed_calls[-1]["api_key"], "sk-key-active")

            # Disable provider in models.json while legacy .env still holds RAG_EMBEDDING_*.
            registry.upsert_provider(
                provider_id="emb_p",
                name="Embed Provider",
                protocol="openai_chat",
                base_url="https://embed.example.com/v1",
                api_key="sk-key-active",
                enabled=False,
            )

            # 1) build_tier2_index must fail closed with rag_config_missing (never use legacy .env)
            with self.assertRaises(KnowledgeError) as build_ctx:
                build_tier2_index(
                    corpus_dir=corpus_dir,
                    index_dir=root / "index_out",
                    env=legacy_env,
                    model_router=router,
                )
            self.assertEqual(build_ctx.exception.code, "rag_config_missing")

            # 2) query() must propagate rag_config_missing, drop stale embed client, and never invoke retriever
            for _ in range(2):
                with self.assertRaises(KnowledgeError) as query_ctx:
                    t2.query("图书馆几点关门")
                self.assertEqual(query_ctx.exception.code, "rag_config_missing")
            fake_retriever.retrieve.assert_not_called()
            self.assertIsNone(t2._embed_model)
            self.assertIsNone(fake_retriever._embed_model)

            # 3) reload_from_dir() must also propagate rag_config_missing
            with self.assertRaises(KnowledgeError) as reload_ctx:
                t2.reload_from_dir(index_dir)
            self.assertEqual(reload_ctx.exception.code, "rag_config_missing")

            # 4) Re-enabling provider with rotated key transparently recovers live query()
            registry.upsert_provider(
                provider_id="emb_p",
                name="Embed Provider",
                protocol="openai_chat",
                base_url="https://embed.example.com/v1",
                api_key="sk-key-reenabled",
                enabled=True,
            )
            res = t2.query("图书馆几点关门")
            self.assertEqual(res.outcome, "unsupported")
            self.assertEqual(embed_calls[-1]["api_key"], "sk-key-reenabled")
            self.assertIsNotNone(t2._embed_model)
            self.assertIs(fake_retriever._embed_model, t2._embed_model)
            fake_retriever.retrieve.assert_called_once()

    def test_restart_recovers_orphaned_flushed_batches_in_merge_and_immediate_modes(self):
        from support_backend.filters import classify_message

        async def scenario():
            root = Path(self.tmpdir.name)

            # 1) Merge mode: two due batches but only one slot; stop() cancels batch #1 mid-triage.
            # Batch #2 must stay `open` (not prematurely marked flushed), and restart must recover both once.
            now_m = [1_765_000_000.0]
            merge_db = root / "recover_merge.db"
            store_m1 = SupportStore(
                merge_db,
                quiet_seconds=1.0,
                max_wait_seconds=3.0,
                merge_enabled=True,
                defer_case_routing_to_triage=True,
                clock=lambda: now_m[0],
            )
            try:
                b1_started = asyncio.Event()
                b1_cancelled = False

                async def hanging_merge_triage(_outcome):
                    nonlocal b1_cancelled
                    b1_started.set()
                    try:
                        await asyncio.sleep(30.0)
                    except asyncio.CancelledError:
                        b1_cancelled = True
                        raise

                responder_m1 = SupportResponder(store=store_m1, preset_catalog=self.catalog)
                pipe_m1 = SupportPipeline(
                    store_m1,
                    triage_fn=hanging_merge_triage,
                    max_concurrent_triage=1,
                    purge_interval_seconds=0.0,
                    poll_interval_seconds=0.02,
                )
                pipe_m1.commit_handler = lambda out, plan: responder_m1.apply_committed_plan(
                    out, plan, deliver_reply_fn=pipe_m1.deliver_reply
                )
                await pipe_m1.start()

                pm1 = {"to_user": "gh_lib", "from_user": "o_m1", "msg_type": "text", "msg_id": "rm1", "content": "开馆时间"}
                pm2 = {"to_user": "gh_lib", "from_user": "o_m2", "msg_type": "text", "msg_id": "rm2", "content": "开馆时间"}
                rm1 = pipe_m1.ingest_sync(pm1)
                rm2 = pipe_m1.ingest_sync(pm2)
                now_m[0] += 5.0
                pipe_m1.notify_scheduler()
                await asyncio.wait_for(b1_started.wait(), timeout=2.0)

                await pipe_m1.stop(drain_timeout_seconds=0.1)
                self.assertTrue(b1_cancelled)
                self.assertEqual(store_m1.get_batch(rm1.batch.batch_id).status, "flushed")
                self.assertEqual(store_m1.get_batch(rm2.batch.batch_id).status, "open")
                self.assertEqual(store_m1.list_triage_runs(limit=10), [])
            finally:
                store_m1.close()

            # Simulate restart: start() must recover orphaned flushed batch #1 AND open batch #2.
            store_m2 = SupportStore(
                merge_db,
                quiet_seconds=1.0,
                max_wait_seconds=3.0,
                merge_enabled=True,
                defer_case_routing_to_triage=True,
                clock=lambda: now_m[0],
            )
            try:
                responder_m2 = SupportResponder(store=store_m2, preset_catalog=self.catalog)
                pipe_m2 = SupportPipeline(
                    store_m2,
                    triage_fn=responder_m2.triage,
                    purge_interval_seconds=0.0,
                )
                pipe_m2.commit_handler = lambda out, plan: responder_m2.apply_committed_plan(
                    out, plan, deliver_reply_fn=pipe_m2.deliver_reply
                )
                recovered_m2 = await pipe_m2.start()
                await pipe_m2.stop()

                self.assertEqual([o.batch.batch_id for o in recovered_m2], [rm1.batch.batch_id, rm2.batch.batch_id])
                runs_m = store_m2.list_triage_runs(limit=10)
                self.assertEqual({r["batch_id"] for r in runs_m}, {rm1.batch.batch_id, rm2.batch.batch_id})
                self.assertEqual(store_m2.overview_metrics()["open_batches"], 0)

                # Subsequent restart must be idempotent (no duplicate replay).
                pipe_m3 = SupportPipeline(
                    store_m2,
                    triage_fn=responder_m2.triage,
                    purge_interval_seconds=0.0,
                )
                pipe_m3.commit_handler = lambda out, plan: responder_m2.apply_committed_plan(
                    out, plan, deliver_reply_fn=pipe_m3.deliver_reply
                )
                recovered_m3 = await pipe_m3.start()
                await pipe_m3.stop()
                self.assertEqual(recovered_m3, [])
                self.assertEqual(len(store_m2.list_triage_runs(limit=10)), 2)
            finally:
                store_m2.close()

            # 2) Immediate mode: commit_batch_generation marks status='flushed', then commit_handler
            # is cancelled during stop() before writing triage_runs/staff_cases -> restart must recover it.
            now_i = [1_765_100_000.0]
            imm_db = root / "recover_immediate.db"
            store_i1 = SupportStore(
                imm_db,
                merge_enabled=False,
                defer_case_routing_to_triage=True,
                clock=lambda: now_i[0],
            )
            try:
                commit_entered = asyncio.Event()
                commit_cancelled = False

                async def hanging_commit(_outcome, _plan):
                    nonlocal commit_cancelled
                    commit_entered.set()
                    try:
                        await asyncio.sleep(30.0)
                    except asyncio.CancelledError:
                        commit_cancelled = True
                        raise

                responder_i1 = SupportResponder(store=store_i1, preset_catalog=self.catalog)
                pipe_i1 = SupportPipeline(
                    store_i1,
                    triage_fn=responder_i1.triage,
                    commit_handler=hanging_commit,
                    purge_interval_seconds=0.0,
                )
                await pipe_i1.start()
                pi1 = {"to_user": "gh_lib", "from_user": "o_i1", "msg_type": "text", "msg_id": "ri1", "content": "开馆时间"}
                ri1 = pipe_i1.ingest_sync(pi1)
                await pipe_i1.process_ingest_side_effects(ri1, pi1)
                await asyncio.wait_for(commit_entered.wait(), timeout=2.0)

                await pipe_i1.stop(drain_timeout_seconds=0.1)
                self.assertTrue(commit_cancelled)
                self.assertEqual(store_i1.get_batch(ri1.batch.batch_id).status, "flushed")
                self.assertEqual(store_i1.list_triage_runs(limit=10), [])
            finally:
                store_i1.close()

            store_i2 = SupportStore(
                imm_db,
                merge_enabled=False,
                defer_case_routing_to_triage=True,
                clock=lambda: now_i[0],
            )
            try:
                responder_i2 = SupportResponder(store=store_i2, preset_catalog=self.catalog)
                pipe_i2 = SupportPipeline(
                    store_i2,
                    triage_fn=responder_i2.triage,
                    purge_interval_seconds=0.0,
                )
                pipe_i2.commit_handler = lambda out, plan: responder_i2.apply_committed_plan(
                    out, plan, deliver_reply_fn=pipe_i2.deliver_reply
                )
                recovered_i2 = await pipe_i2.start()
                await pipe_i2.stop()

                self.assertEqual([o.batch.batch_id for o in recovered_i2], [ri1.batch.batch_id])
                runs_i = store_i2.list_triage_runs(limit=10)
                self.assertEqual(len(runs_i), 1)
                self.assertEqual(runs_i[0]["batch_id"], ri1.batch.batch_id)
                self.assertEqual(runs_i[0]["stage_path"], "exact_alias")

                # Subsequent restart must not replay already-committed batch.
                pipe_i3 = SupportPipeline(
                    store_i2,
                    triage_fn=responder_i2.triage,
                    purge_interval_seconds=0.0,
                )
                pipe_i3.commit_handler = lambda out, plan: responder_i2.apply_committed_plan(
                    out, plan, deliver_reply_fn=pipe_i3.deliver_reply
                )
                self.assertEqual(await pipe_i3.start(), [])
                await pipe_i3.stop()
            finally:
                store_i2.close()

            # 3) Promoted queued batch preserves per-reader causal ordering (Batch #1 commits before
            # Batch #2 runs triage and Batch #2 observes Batch #1's committed state) AND still spawns
            # even when Batch #1's commit_handler fails.
            store_p = SupportStore(root / "promoted_spawn.db", merge_enabled=False, max_preempts=0)
            try:
                triage1_entered = asyncio.Event()
                release_triage1 = asyncio.Event()
                dispatch1_entered = asyncio.Event()
                release_dispatch1 = asyncio.Event()
                batch2_triage_entered = asyncio.Event()
                batch2_observed_case_id: list[int | None] = []
                committed_order: list[str] = []

                async def staged_triage(outcome):
                    text = outcome.batch.merged_text or ""
                    if text == "第一条消息":
                        triage1_entered.set()
                        await release_triage1.wait()
                    elif text == "第二条排队消息":
                        batch2_triage_entered.set()
                        active_case = store_p.get_latest_active_staff_case("gh_lib", "o_prom")
                        batch2_observed_case_id.append(
                            int(active_case["case_id"]) if active_case is not None else None
                        )
                    return text

                async def staged_commit(outcome, plan):
                    if plan == "第一条消息":
                        dispatch1_entered.set()
                        await release_dispatch1.wait()
                        store_p.create_staff_case(
                            account_id="gh_lib",
                            reader_id="o_prom",
                            summary="第一条消息工单",
                            latest_message="第一条消息",
                            source_batch_id=outcome.batch.batch_id,
                        )
                    store_p.record_triage_run(
                        batch_id=outcome.batch.batch_id,
                        account_id=outcome.batch.account_id,
                        reader_id=outcome.batch.reader_id,
                        generation=outcome.batch.generation,
                        clarified_already=False,
                        stage_path="exact_alias",
                    )
                    committed_order.append(str(plan))

                pipe_p = SupportPipeline(
                    store_p,
                    triage_fn=staged_triage,
                    commit_handler=staged_commit,
                    purge_interval_seconds=0.0,
                )
                await pipe_p.start()
                try:
                    q1 = {"to_user": "gh_lib", "from_user": "o_prom", "msg_type": "text", "msg_id": "pr1", "content": "第一条消息"}
                    q2 = {"to_user": "gh_lib", "from_user": "o_prom", "msg_type": "text", "msg_id": "pr2", "content": "第二条排队消息"}
                    rq1 = pipe_p.ingest_sync(q1)
                    await pipe_p.process_ingest_side_effects(rq1, q1)
                    await asyncio.wait_for(triage1_entered.wait(), timeout=2.0)

                    rq2 = pipe_p.ingest_sync(q2)
                    self.assertEqual(rq2.batch.status, "queued")
                    await pipe_p.process_ingest_side_effects(rq2, q2)

                    release_triage1.set()
                    await asyncio.wait_for(dispatch1_entered.wait(), timeout=2.0)
                    # While Batch #1 is still committing, Batch #2 MUST NOT start triage concurrently.
                    await asyncio.sleep(0.04)
                    self.assertFalse(batch2_triage_entered.is_set())

                    release_dispatch1.set()
                    await pipe_p.wait_for_idle(timeout=2.0)
                    self.assertEqual(committed_order, ["第一条消息", "第二条排队消息"])
                    self.assertEqual(len(batch2_observed_case_id), 1)
                    self.assertIsNotNone(batch2_observed_case_id[0])
                finally:
                    await pipe_p.stop()

                # Also verify promoted batch still spawns when Batch #1's commit_handler raises an error.
                fail_triage1_entered = asyncio.Event()
                fail_release_triage1 = asyncio.Event()
                fail_committed: list[str] = []

                async def failing_batch1_triage(outcome):
                    text = outcome.batch.merged_text or ""
                    if text == "异常第一条":
                        fail_triage1_entered.set()
                        await fail_release_triage1.wait()
                    return text

                async def failing_batch1_commit(_outcome, plan):
                    if plan == "异常第一条":
                        raise RuntimeError("commit handler boom")
                    fail_committed.append(str(plan))

                pipe_pf = SupportPipeline(
                    store_p,
                    triage_fn=failing_batch1_triage,
                    commit_handler=failing_batch1_commit,
                    purge_interval_seconds=0.0,
                )
                await pipe_pf.start()
                try:
                    fq1 = {"to_user": "gh_lib", "from_user": "o_prom_fail", "msg_type": "text", "msg_id": "pf1", "content": "异常第一条"}
                    fq2 = {"to_user": "gh_lib", "from_user": "o_prom_fail", "msg_type": "text", "msg_id": "pf2", "content": "后续第二条"}
                    rfq1 = pipe_pf.ingest_sync(fq1)
                    await pipe_pf.process_ingest_side_effects(rfq1, fq1)
                    await asyncio.wait_for(fail_triage1_entered.wait(), timeout=2.0)

                    rfq2 = pipe_pf.ingest_sync(fq2)
                    self.assertEqual(rfq2.batch.status, "queued")
                    await pipe_pf.process_ingest_side_effects(rfq2, fq2)

                    fail_release_triage1.set()
                    await pipe_pf.wait_for_idle(timeout=2.0)
                    self.assertEqual(fail_committed, ["后续第二条"])
                    self.assertEqual(store_p.get_batch(rfq2.batch.batch_id).status, "flushed")
                finally:
                    await pipe_pf.stop()
            finally:
                store_p.close()

            # 4) Recency cutoff: recover_uncommitted_flushed_batches skips stale (>48h or >retention_seconds)
            # historical flushed batches while still recovering recent orphaned flushed batches.
            now_age = [1_765_200_000.0]
            age_db = root / "recover_recency.db"
            store_age = SupportStore(
                age_db,
                merge_enabled=False,
                defer_case_routing_to_triage=True,
                clock=lambda: now_age[0],
            )
            try:
                r_old = store_age.ingest_event(
                    {"to_user": "gh_lib", "from_user": "o_old", "msg_type": "text", "msg_id": "old1", "content": "开馆时间"},
                    classify_message("text", "开馆时间"),
                )
                old_committed, _ = store_age.commit_batch_generation(
                    r_old.batch.batch_id, r_old.batch.generation, route_stage="ready_for_triage"
                )
                assert old_committed is not None

                # Advance past the 48h WeChat interaction window and create a recent orphaned flushed batch.
                now_age[0] += (48 * 3600) + 120.0
                r_new = store_age.ingest_event(
                    {"to_user": "gh_lib", "from_user": "o_new", "msg_type": "text", "msg_id": "new1", "content": "开馆时间"},
                    classify_message("text", "开馆时间"),
                )
                new_committed, _ = store_age.commit_batch_generation(
                    r_new.batch.batch_id, r_new.batch.generation, route_stage="ready_for_triage"
                )
                assert new_committed is not None

                responder_age = SupportResponder(store=store_age, preset_catalog=self.catalog)
                pipe_age = SupportPipeline(
                    store_age,
                    triage_fn=responder_age.triage,
                    purge_interval_seconds=0.0,
                )
                pipe_age.commit_handler = lambda out, plan: responder_age.apply_committed_plan(
                    out, plan, deliver_reply_fn=pipe_age.deliver_reply
                )
                recovered_age = await pipe_age.start()
                await pipe_age.stop()

                self.assertEqual([o.batch.batch_id for o in recovered_age], [r_new.batch.batch_id])
                runs_age = store_age.list_triage_runs(limit=10)
                self.assertEqual([r["batch_id"] for r in runs_age], [r_new.batch.batch_id])
                self.assertIsNone(store_age.get_batch(r_old.batch.batch_id).staff_case_id)
            finally:
                store_age.close()

            # Retention cap: shorter retention_seconds (< 48h) further bounds recovery window.
            now_ret = [1_765_300_000.0]
            store_ret = SupportStore(
                root / "recover_retention_cap.db",
                merge_enabled=False,
                retention_seconds=600.0,
                defer_case_routing_to_triage=True,
                clock=lambda: now_ret[0],
            )
            try:
                r_exp = store_ret.ingest_event(
                    {"to_user": "gh_lib", "from_user": "o_rexp", "msg_type": "text", "msg_id": "rexp1", "content": "开馆时间"},
                    classify_message("text", "开馆时间"),
                )
                store_ret.commit_batch_generation(
                    r_exp.batch.batch_id, r_exp.batch.generation, route_stage="ready_for_triage"
                )
                now_ret[0] += 700.0  # > retention_seconds (600s), < 48h
                r_fresh = store_ret.ingest_event(
                    {"to_user": "gh_lib", "from_user": "o_rfresh", "msg_type": "text", "msg_id": "rfresh1", "content": "开馆时间"},
                    classify_message("text", "开馆时间"),
                )
                store_ret.commit_batch_generation(
                    r_fresh.batch.batch_id, r_fresh.batch.generation, route_stage="ready_for_triage"
                )
                recovered_ret = store_ret.recover_uncommitted_flushed_batches()
                self.assertEqual([o.batch.batch_id for o in recovered_ret], [r_fresh.batch.batch_id])
            finally:
                store_ret.close()

        asyncio.run(scenario())

if __name__ == "__main__":
    unittest.main()
