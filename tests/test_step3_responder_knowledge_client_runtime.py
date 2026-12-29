from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import threading
import unittest
from unittest.mock import patch
from support_backend import SupportResponder, SupportStore, Tier2KnowledgeResponder
from support_backend.knowledge import KnowledgeError

if __package__:
    from tests._step3_responder_fixtures import (
        _PipelineFiltersAndKnowledgeRegressionTestsSupport,
    )
else:
    from _step3_responder_fixtures import (
        _PipelineFiltersAndKnowledgeRegressionTestsSupport,
    )

class PipelineFiltersAndKnowledgeRegressionTestsKnowledgeClientRuntime(_PipelineFiltersAndKnowledgeRegressionTestsSupport):
    def test_rag_embedding_mirror_failover_across_index_build_live_query_and_ssrf_guard(self):
        from support_backend.knowledge import KnowledgeError, Tier2KnowledgeResponder, build_tier2_index
        from support_backend.llm_client import UnifiedModelRouter
        from support_backend.model_config import ModelRegistry, SLOT_RAG_EMBEDDING, SLOT_TIER2_RAG_CHAT

        root = Path(self.tmpdir.name)
        corpus_dir = root / "corpus_failover"
        corpus_dir.mkdir()
        (corpus_dir / "0. 借阅规则.md").write_text(
            "---\ntitle: 借阅规则\nsource: https://www.lib.stu.edu.cn/borrow\n---\n\n"
            "## 书刊借阅\n\n本科生一次最多可借 20 册图书，借期 30 天。\n",
            encoding="utf-8",
        )
        index_dir = root / "index_failover"

        registry = ModelRegistry(root / "models_failover.json", env={})
        registry.upsert_provider(
            provider_id="emb_prov_a",
            name="Mirror A",
            protocol="openai_chat",
            base_url="https://emb-a.example.com/v1",
            api_key="sk-mirror-a",
        )
        registry.upsert_provider(
            provider_id="emb_prov_b",
            name="Mirror B",
            protocol="openai_chat",
            base_url="https://emb-b.example.com/v1",
            api_key="sk-mirror-b",
        )
        registry.upsert_model(
            {
                "id": "emb_mirror_a",
                "provider_id": "emb_prov_a",
                "model_name": "BAAI/bge-m3",
                "capabilities": ["embedding"],
            }
        )
        registry.upsert_model(
            {
                "id": "emb_mirror_b",
                "provider_id": "emb_prov_b",
                "model_name": "BAAI/bge-m3",
                "capabilities": ["embedding"],
            }
        )
        registry.upsert_model(
            {
                "id": "chat_m",
                "provider_id": "emb_prov_b",
                "model_name": "deepseek-chat",
                "capabilities": ["chat"],
            }
        )
        registry.update_slots(
            {
                SLOT_RAG_EMBEDDING: {"primary": "emb_mirror_a", "fallbacks": ["emb_mirror_b"]},
                SLOT_TIER2_RAG_CHAT: {"primary": "chat_m", "fallbacks": []},
            }
        )

        class _StatusErr(Exception):
            def __init__(self, msg: str, status_code: int) -> None:
                super().__init__(msg)
                self.status_code = status_code

        fail_b = {"enabled": False}
        embed_trace: list[str] = []

        def mirror_embed(resolved, texts, *, timeout_seconds):
            embed_trace.append(resolved.id)
            if resolved.id == "emb_mirror_a":
                raise _StatusErr("502 Bad Gateway", 502)
            if fail_b["enabled"]:
                raise TimeoutError("mirror b timed out")
            return [[1.0, 0.0, 0.0, 0.0] for _ in texts]

        def fake_chat(resolved, messages, *, json_mode, temperature, timeout_seconds):
            return json.dumps(
                {
                    "outcome": "answered",
                    "source_index": 1,
                    "short_conclusion": "本科生一次最多可借 20 册图书，借期 30 天。",
                    "answer": "本科生一次最多可借 20 册图书，借期 30 天。",
                },
                ensure_ascii=False,
            )

        router = UnifiedModelRouter(
            registry,
            chat_caller=fake_chat,
            embedding_caller=mirror_embed,
            sleep_fn=lambda _: None,
        )

        # 1) build_tier2_index fails over from failing Mirror A (502) to healthy Mirror B and persists real index
        docs_n, chunks_n = build_tier2_index(
            corpus_dir=corpus_dir,
            index_dir=index_dir,
            env={},
            model_router=router,
        )
        self.assertEqual(docs_n, 1)
        self.assertGreaterEqual(chunks_n, 1)
        self.assertEqual(embed_trace[:2], ["emb_mirror_a", "emb_mirror_b"])

        # 2) Live Tier2KnowledgeResponder.query() fails over from Mirror A (502) to Mirror B and answers with citation
        embed_trace.clear()
        t2 = Tier2KnowledgeResponder(index_dir=index_dir, env={}, model_router=router)
        res = t2.query("本科生一次最多可以借几本书？")
        self.assertEqual(embed_trace, ["emb_mirror_a", "emb_mirror_b"])
        self.assertEqual(res.outcome, "answered")
        self.assertIn("20 册", res.reply_text)
        self.assertEqual(res.source_url, "https://www.lib.stu.edu.cn/borrow")

        # 3) Both mirrors failing retries retryable Mirror A (502) and raises KnowledgeError with detail_code
        embed_trace.clear()
        fail_b["enabled"] = True
        with self.assertRaises(KnowledgeError) as ctx_all:
            t2.query("借期多久？")
        self.assertEqual(ctx_all.exception.code, "embedding_retrieval_failed")
        self.assertEqual(ctx_all.exception.detail_code, "http_502")
        self.assertEqual(ctx_all.exception.full_code, "embedding_retrieval_failed:http_502")
        self.assertEqual(embed_trace, ["emb_mirror_a", "emb_mirror_b", "emb_mirror_a"])
        fail_b["enabled"] = False

        # 4) Invalid SSRF URL on fallback mirror B is rejected on reload_from_dir
        with patch.dict(os.environ, {"SUPPORT_ALLOW_PRIVATE_MODEL_URLS": "1"}, clear=False):
            registry.upsert_provider(
                provider_id="emb_prov_b",
                name="Mirror B Private",
                protocol="openai_chat",
                base_url="http://127.0.0.1:9999/v1",
                api_key="sk-mirror-b",
            )
        with patch.dict(os.environ, {"SUPPORT_ALLOW_PRIVATE_MODEL_URLS": "0"}, clear=False):
            with self.assertRaises(KnowledgeError) as ctx_ssrf:
                t2.reload_from_dir(index_dir)
            self.assertEqual(ctx_ssrf.exception.code, "rag_config_invalid")

    def test_tier2_query_concurrent_embeddings_nonblocking_reload_and_safe_swap(self):
        from concurrent.futures import ThreadPoolExecutor
        from types import SimpleNamespace
        from support_backend.knowledge import KnowledgeError, Tier2KnowledgeResponder, build_tier2_index
        from support_backend.llm_client import ModelRouterError, UnifiedModelRouter
        from support_backend.model_config import ModelRegistry, SLOT_RAG_EMBEDDING, SLOT_TIER2_RAG_CHAT

        root = Path(self.tmpdir.name)
        corpus_dir = root / "corpus_conc"
        corpus_dir.mkdir()
        (corpus_dir / "0. 借阅规则.md").write_text(
            "---\ntitle: 借阅规则\nsource: https://www.lib.stu.edu.cn/borrow\n---\n\n"
            "## 书刊借阅\n\n本科生一次最多可借 20 册图书，借期 30 天。\n",
            encoding="utf-8",
        )
        index_dir = root / "index_conc"

        registry = ModelRegistry(root / "models_conc.json", env={})
        registry.upsert_provider(
            provider_id="emb_p",
            name="Embed Provider",
            protocol="openai_chat",
            base_url="https://emb.example.com/v1",
            api_key="sk-key-v1",
            max_concurrency=4,
        )
        registry.upsert_model(
            {
                "id": "emb_m",
                "provider_id": "emb_p",
                "model_name": "BAAI/bge-m3",
                "capabilities": ["embedding"],
            }
        )
        registry.upsert_model(
            {
                "id": "chat_m",
                "provider_id": "emb_p",
                "model_name": "deepseek-chat",
                "capabilities": ["chat"],
            }
        )
        registry.update_slots(
            {
                SLOT_RAG_EMBEDDING: {"primary": "emb_m", "fallbacks": []},
                SLOT_TIER2_RAG_CHAT: {"primary": "chat_m", "fallbacks": []},
            }
        )

        mode: dict[str, object] = {"kind": "fast"}
        barrier = threading.Barrier(2, timeout=3.0)
        in_embed = threading.Event()
        release_embed = threading.Event()
        seen_keys: list[str] = []

        def embed_caller(resolved, texts, *, timeout_seconds):
            seen_keys.append(resolved.provider.api_key)
            kind = mode["kind"]
            if kind == "barrier":
                barrier.wait()
            elif kind == "hold":
                in_embed.set()
                self.assertTrue(release_embed.wait(timeout=3.0))
            return [[1.0, 0.0, 0.0, 0.0] for _ in texts]

        def chat_caller(resolved, messages, *, json_mode, temperature, timeout_seconds):
            return json.dumps(
                {
                    "outcome": "answered",
                    "source_index": 1,
                    "short_conclusion": "本科生一次最多可借 20 册图书，借期 30 天。",
                    "answer": "本科生一次最多可借 20 册图书，借期 30 天。",
                },
                ensure_ascii=False,
            )

        router = UnifiedModelRouter(
            registry,
            chat_caller=chat_caller,
            embedding_caller=embed_caller,
            sleep_fn=lambda _: None,
        )
        build_tier2_index(corpus_dir=corpus_dir, index_dir=index_dir, env={}, model_router=router)
        t2 = Tier2KnowledgeResponder(index_dir=index_dir, env={}, model_router=router)

        # 1) Two Tier 2 queries overlap concurrently inside embedding retrieval (deadlocks if self._lock held).
        mode["kind"] = "barrier"
        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(t2.query, "借书上限是多少？")
            f2 = pool.submit(t2.query, "借期是几天？")
            r1, r2 = f1.result(timeout=5.0), f2.result(timeout=5.0)
        self.assertEqual(r1.outcome, "answered")
        self.assertEqual(r2.outcome, "answered")

        # 2) Hot-reload completes immediately while an in-flight embedding call is stalled.
        mode["kind"] = "hold"
        in_embed.clear()
        release_embed.clear()
        with ThreadPoolExecutor(max_workers=1) as pool:
            fut = pool.submit(t2.query, "借书规则是什么？")
            self.assertTrue(in_embed.wait(timeout=3.0))
            t2.reload_from_dir(index_dir)  # Must not block on stalled query!
            release_embed.set()
            res_hold = fut.result(timeout=5.0)
        self.assertEqual(res_hold.outcome, "answered")

        # 3) Rotating embed config swaps in a fresh retriever without mutating the previous retriever in place.
        mode["kind"] = "fast"
        old_retriever = t2._retriever
        old_embed = old_retriever._embed_model
        registry.upsert_provider(
            provider_id="emb_p",
            name="Embed Provider",
            protocol="openai_chat",
            base_url="https://emb.example.com/v1",
            api_key="sk-key-v2",
            max_concurrency=4,
        )
        res_rot = t2.query("借期多久？")
        self.assertEqual(res_rot.outcome, "answered")
        self.assertEqual(seen_keys[-1], "sk-key-v2")
        self.assertIsNot(t2._retriever, old_retriever)
        self.assertIs(old_retriever._embed_model, old_embed)
        self.assertIs(t2._retriever._embed_model, t2._embed_model)

        # 4) Stale slot_unconfigured from an older retriever does not clear a newer reloaded retriever.
        in_embed.clear()
        release_embed.clear()
        stale_retriever = t2._retriever

        def _stale_retrieve(q: str):
            in_embed.set()
            self.assertTrue(release_embed.wait(timeout=3.0))
            raise ModelRouterError("slot_unconfigured", "disabled")

        with patch.object(stale_retriever, "retrieve", side_effect=_stale_retrieve):
            with ThreadPoolExecutor(max_workers=1) as pool:
                stale_fut = pool.submit(t2.query, "旧检索器请求")
                self.assertTrue(in_embed.wait(timeout=3.0))
                t2.reload_from_dir(index_dir)
                new_retriever = t2._retriever
                release_embed.set()
                with self.assertRaises(KnowledgeError) as stale_ctx:
                    stale_fut.result(timeout=5.0)
        self.assertEqual(stale_ctx.exception.code, "rag_config_missing")
        self.assertIs(t2._retriever, new_retriever)
        self.assertIsNotNone(t2._embed_model)

        # 5) Legacy non-router mode (router is None) also releases self._lock across llm.chat().
        legacy_barrier = threading.Barrier(2, timeout=3.0)

        class _LegacyStubNode:
            metadata = {
                "doc_title": "借阅规则",
                "section_title": "书刊借阅",
                "source": "https://www.lib.stu.edu.cn/borrow",
                "header_path": "/书刊借阅/",
            }

            def get_content(self) -> str:
                return "本科生一次最多可借 20 册图书。"

        class _LegacyStubRetriever:
            def retrieve(self, q: str):
                return [SimpleNamespace(node=_LegacyStubNode(), score=0.9)]

        class _LegacyStubLLM:
            def chat(self, messages, **kwargs):
                legacy_barrier.wait()
                return SimpleNamespace(
                    message=SimpleNamespace(
                        content=json.dumps(
                            {
                                "outcome": "answered",
                                "source_index": 1,
                                "short_conclusion": "本科生最多借20册。",
                                "answer": "本科生最多借20册。",
                            },
                            ensure_ascii=False,
                        )
                    )
                )

        legacy_t2 = Tier2KnowledgeResponder.__new__(Tier2KnowledgeResponder)
        legacy_t2._lock = threading.Lock()
        legacy_t2._model_router = None
        legacy_t2._index = None
        legacy_t2._retriever = _LegacyStubRetriever()
        legacy_t2._llm = _LegacyStubLLM()
        legacy_t2.top_k = 4
        legacy_t2.min_score = 0.2
        legacy_t2.long_threshold = 220

        with ThreadPoolExecutor(max_workers=2) as pool:
            lf1 = pool.submit(legacy_t2.query, "问题一")
            lf2 = pool.submit(legacy_t2.query, "问题二")
            lr1, lr2 = lf1.result(timeout=5.0), lf2.result(timeout=5.0)
        self.assertEqual(lr1.outcome, "answered")
        self.assertEqual(lr2.outcome, "answered")

    def test_tier2_query_drops_empty_markdown_link_and_non_finite_scores(self):
        from types import SimpleNamespace
        from support_backend.knowledge import Tier2KnowledgeResponder

        class _StubNode:
            def __init__(self, title: str, body: str) -> None:
                self.metadata = {
                    "doc_title": title,
                    "section_title": "测试章节",
                    "source": "https://www.lib.stu.edu.cn/test",
                    "header_path": "/测试章节/",
                }
                self._body = body

            def get_content(self) -> str:
                return self._body

        # 1) Empty Markdown link answer strips to empty -> MUST become outcome='unsupported'.
        class _EmptyLinkLLM:
            def chat(self, messages, **kwargs):
                return SimpleNamespace(
                    message=SimpleNamespace(
                        content=json.dumps(
                            {
                                "outcome": "answered",
                                "source_index": 1,
                                "short_conclusion": "[   ](https://fake.example/1)",
                                "answer": "[ ](https://fake.example/1)",
                            },
                            ensure_ascii=False,
                        )
                    )
                )

        t2 = Tier2KnowledgeResponder.__new__(Tier2KnowledgeResponder)
        t2._lock = threading.Lock()
        t2._model_router = None
        t2._index = None
        t2._retriever = SimpleNamespace(
            retrieve=lambda _q: [SimpleNamespace(node=_StubNode("文档A", "正文内容"), score=0.88)]
        )
        t2._llm = _EmptyLinkLLM()
        t2.top_k = 4
        t2.min_score = 0.2
        t2.long_threshold = 220

        res_empty = t2.query("测试空链接")
        self.assertEqual(res_empty.outcome, "unsupported")
        self.assertEqual(res_empty.reply_text, "")

        # 2) NaN / +Inf / -Inf scores are excluded from selected and recorded as None in debug logs.
        logged_details: list[dict[str, object]] = []

        def _capture_debug(category, event, summary, **kwargs):
            if event == "tier2.retrieved":
                logged_details.append(kwargs["detail"])

        t2._retriever = SimpleNamespace(
            retrieve=lambda _q: [
                SimpleNamespace(node=_StubNode("NaN文档", "坏分数"), score=float("nan")),
                SimpleNamespace(node=_StubNode("Inf文档", "正无穷"), score=float("inf")),
                SimpleNamespace(node=_StubNode("NegInf文档", "负无穷"), score=float("-inf")),
            ]
        )
        with patch("support_backend.knowledge.log_debug", side_effect=_capture_debug):
            res_all_bad = t2.query("测试非有限分数")
        self.assertEqual(res_all_bad.outcome, "unsupported")
        self.assertEqual(len(logged_details), 1)
        self.assertEqual(logged_details[0]["passed_count"], 0)
        for cand in logged_details[0]["candidates"]:
            self.assertIsNone(cand["score"])
            self.assertFalse(cand["passed"])
        # Strict JSON serialization MUST succeed (no NaN/Infinity tokens).
        json.dumps(logged_details[0], allow_nan=False)

        # Mixed finite + non-finite: only the finite score >= min_score enters context.
        seen_prompts: list[str] = []

        class _RecordingLLM:
            def chat(self, messages, **kwargs):
                seen_prompts.append(messages[0].content)
                return SimpleNamespace(
                    message=SimpleNamespace(
                        content=json.dumps(
                            {
                                "outcome": "answered",
                                "source_index": 1,
                                "short_conclusion": "有效答案。",
                                "answer": "有效答案。",
                            },
                            ensure_ascii=False,
                        )
                    )
                )

        t2._llm = _RecordingLLM()
        t2._retriever = SimpleNamespace(
            retrieve=lambda _q: [
                SimpleNamespace(node=_StubNode("Inf文档", "不应进入上下文"), score=float("inf")),
                SimpleNamespace(node=_StubNode("正常文档", "正常正文内容"), score=0.75),
            ]
        )
        logged_details.clear()
        with patch("support_backend.knowledge.log_debug", side_effect=_capture_debug):
            res_mixed = t2.query("测试混合分数")
        self.assertEqual(res_mixed.outcome, "answered")
        self.assertEqual(logged_details[0]["passed_count"], 1)
        self.assertIsNone(logged_details[0]["candidates"][0]["score"])
        self.assertFalse(logged_details[0]["candidates"][0]["passed"])
        self.assertEqual(logged_details[0]["candidates"][1]["score"], 0.75)
        self.assertTrue(logged_details[0]["candidates"][1]["passed"])
        self.assertNotIn("不应进入上下文", seen_prompts[0])
        self.assertIn("正常正文内容", seen_prompts[0])

    def test_legacy_knowledge_clients_use_ssrf_safe_no_redirect_httpx_and_close(self):
        from unittest.mock import MagicMock
        import httpx
        from support_backend.knowledge import KnowledgeApiConfig, Tier2KnowledgeResponder, _build_embed_model
        from support_backend.shared import SSRFBlockedError

        redirect_hits: list[str] = []

        class RedirectHandler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return

            def do_POST(self):
                redirect_hits.append(self.path)
                if "redirect" in self.path:
                    self.send_response(302)
                    self.send_header("Location", f"http://127.0.0.1:{self.server.server_address[1]}/leaked")
                    self.end_headers()
                    return
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"{}")

        server = ThreadingHTTPServer(("127.0.0.1", 0), RedirectHandler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            # 1) _build_embed_model attaches a non-redirecting SSRF-safe httpx.Client.
            cfg_block = KnowledgeApiConfig(
                embedding_api_base=f"http://127.0.0.1:{port}/v1",
                embedding_api_key="sk-test",
                embedding_model="emb-1",
                allow_private=False,
            )
            emb_block = _build_embed_model(cfg_block, timeout_seconds=2.0)
            self.assertIsInstance(emb_block._http_client, httpx.Client)
            self.assertFalse(emb_block._http_client.follow_redirects)
            try:
                with self.assertRaises(SSRFBlockedError):
                    emb_block.get_query_embedding("ssrf test")
                self.assertEqual(redirect_hits, [])
            finally:
                emb_block._http_client.close()

            # 2) Redirects are refused even when allow_private=True.
            cfg_redir = KnowledgeApiConfig(
                embedding_api_base=f"http://127.0.0.1:{port}/redirect",
                embedding_api_key="sk-test",
                embedding_model="emb-1",
                allow_private=True,
            )
            emb_redir = _build_embed_model(cfg_redir, timeout_seconds=2.0)
            try:
                with self.assertRaises(Exception):
                    emb_redir.get_query_embedding("redirect test")
                self.assertEqual(redirect_hits, ["/redirect/embeddings"])
            finally:
                emb_redir._http_client.close()
        finally:
            server.shutdown()
            server.server_close()

        # 3) Legacy Tier2KnowledgeResponder (model_router=None) passes SSRF-safe httpx.Client
        #    to BOTH OpenAILikeEmbedding and OpenAILike, and close() closes both cleanly.
        idx_dir = Path(self.tmpdir.name) / "legacy_idx"
        idx_dir.mkdir()
        (idx_dir / "docstore.json").write_text("{}", encoding="utf-8")
        legacy_env = {
            "RAG_EMBEDDING_API_BASE": "https://embed.example.com/v1",
            "RAG_EMBEDDING_API_KEY": "sk-emb",
            "RAG_EMBEDDING_MODEL": "emb-model",
            "RAG_LLM_API_BASE": "https://llm.example.com/v1",
            "RAG_LLM_API_KEY": "sk-llm",
            "RAG_LLM_MODEL": "llm-model",
        }
        fake_index = MagicMock()
        fake_index.as_retriever.return_value = MagicMock()
        with (
            patch("support_backend.knowledge._configure_nltk_if_present"),
            patch("llama_index.core.StorageContext.from_defaults", return_value=MagicMock()),
            patch("llama_index.core.load_index_from_storage", return_value=fake_index),
        ):
            t2_legacy = Tier2KnowledgeResponder(index_dir=idx_dir, env=legacy_env, model_router=None)
        emb_client = t2_legacy._embed_model._http_client
        llm_client = t2_legacy._llm._http_client
        self.assertIsInstance(emb_client, httpx.Client)
        self.assertIsInstance(llm_client, httpx.Client)
        self.assertFalse(emb_client.follow_redirects)
        self.assertFalse(llm_client.follow_redirects)
        self.assertFalse(emb_client.is_closed)
        self.assertFalse(llm_client.is_closed)
        t2_legacy.close()
        self.assertTrue(emb_client.is_closed)
        self.assertTrue(llm_client.is_closed)

    def test_prepare_nltk_data_cache_populates_empty_or_partial_dir_and_rejects_symlink_or_unowned(self):
        import stat
        from support_backend.knowledge import KnowledgeError, _prepare_nltk_data_cache

        root = Path(self.tmpdir.name) / "nltk_cases"
        root.mkdir()

        # 1) Pre-existing EMPTY dir is populated with both resources and restrictive perms.
        empty_dir = root / "empty_cache"
        empty_dir.mkdir(mode=0o700)
        _prepare_nltk_data_cache(empty_dir)
        self.assertTrue((empty_dir / "corpora/stopwords/english").is_file())
        self.assertTrue((empty_dir / "tokenizers/punkt_tab/english").is_dir())
        self.assertEqual(stat.S_IMODE(empty_dir.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE((empty_dir / "corpora/stopwords/english").stat().st_mode), 0o600)

        # 2) Pre-existing PARTIAL dir (unrelated file + empty punkt_tab subdir) gets missing resources copied.
        partial_dir = root / "partial_cache"
        (partial_dir / "tokenizers/punkt_tab").mkdir(parents=True)
        marker = partial_dir / "keep_me.txt"
        marker.write_text("keep", encoding="utf-8")
        _prepare_nltk_data_cache(partial_dir)
        self.assertTrue(marker.is_file())
        self.assertTrue((partial_dir / "corpora/stopwords/english").is_file())
        self.assertTrue((partial_dir / "tokenizers/punkt_tab/english").is_dir())
        self.assertEqual(stat.S_IMODE((partial_dir / "corpora/stopwords").stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE((partial_dir / "tokenizers/punkt_tab").stat().st_mode), 0o700)

        # 3) Symlink (both valid target and dangling) MUST be rejected with nltk_cache_unowned.
        sym_real = root / "sym_real"
        sym_real.symlink_to(empty_dir)
        with self.assertRaises(KnowledgeError) as ctx_sym1:
            _prepare_nltk_data_cache(sym_real)
        self.assertEqual(ctx_sym1.exception.code, "nltk_cache_unowned")

        sym_dangling = root / "sym_dangling"
        sym_dangling.symlink_to(root / "nonexistent_target")
        with self.assertRaises(KnowledgeError) as ctx_sym2:
            _prepare_nltk_data_cache(sym_dangling)
        self.assertEqual(ctx_sym2.exception.code, "nltk_cache_unowned")

        # 4) Existing directory whose st_uid != os.geteuid() MUST be rejected with nltk_cache_unowned.
        unowned_dir = root / "unowned_empty"
        unowned_dir.mkdir(mode=0o700)
        with patch("support_backend.knowledge.os.geteuid", return_value=os.geteuid() + 1):
            with self.assertRaises(KnowledgeError) as ctx_uid:
                _prepare_nltk_data_cache(unowned_dir)
        self.assertEqual(ctx_uid.exception.code, "nltk_cache_unowned")

    def test_reload_knowledge_index_respects_tier2_enabled_false(self):
        from unittest.mock import MagicMock

        root = Path(self.tmpdir.name)
        baseline_dir = root / "baseline_idx"
        runtime_dir = root / "runtime_idx"
        new_dir = root / "new_idx"
        for d in (baseline_dir, runtime_dir, new_dir):
            d.mkdir()
            (d / "docstore.json").write_text("{}", encoding="utf-8")

        store = SupportStore(self.db_path, merge_enabled=False)
        try:
            # Cold responder (knowledge_responder=None) with tier2_enabled=False
            responder = SupportResponder(
                store=store,
                preset_catalog=self.catalog,
                knowledge_responder=None,
                baseline_index_dir=baseline_dir,
                runtime_index_dir=runtime_dir,
                tier2_enabled=False,
            )
            with patch(
                "support_backend.responder.Tier2KnowledgeResponder",
                side_effect=AssertionError("Tier2KnowledgeResponder must not be constructed when tier2_enabled=False"),
            ):
                # Reloading baseline_dir preserves existing distinct runtime_index_dir.
                self.assertTrue(responder.reload_knowledge_index(baseline_dir))
                self.assertEqual(responder.runtime_index_dir, runtime_dir)
                self.assertIsNone(responder.knowledge_responder)

                # Reloading a new runtime dir updates runtime_index_dir without constructing Tier 2.
                self.assertTrue(responder.reload_knowledge_index(new_dir))
                self.assertEqual(responder.runtime_index_dir, new_dir)
                self.assertIsNone(responder.knowledge_responder)

            # Warm responder (existing stub knowledge_responder) with tier2_enabled=False also skips reload_from_dir.
            stub_t2 = MagicMock()
            responder.knowledge_responder = stub_t2
            self.assertTrue(responder.reload_knowledge_index(runtime_dir))
            self.assertEqual(responder.runtime_index_dir, runtime_dir)
            stub_t2.reload_from_dir.assert_not_called()
        finally:
            store.close()

if __name__ == "__main__":
    unittest.main()
