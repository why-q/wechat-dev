from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import MagicMock, patch
from support_backend.decision_client import DecisionAnswer
from support_backend.llm_client import (
    ModelRouterError,
    UnifiedModelRouter,
    _default_openai_embedding_caller,
)
from support_backend.model_config import (
    SLOT_RAG_EMBEDDING,
    SLOT_TIER1_DECISION,
    SLOT_TIER2_RAG_CHAT,
    ModelRegistry,
    ProviderConfig,
    bootstrap_config_from_env,
)

if __package__:
    from tests._model_config_and_router_fixtures import (
        _TestUnifiedModelRouterSupport,
    )
else:
    from _model_config_and_router_fixtures import (
        _TestUnifiedModelRouterSupport,
    )

class TestUnifiedModelRouterEmbeddingAndConcurrency(_TestUnifiedModelRouterSupport):
    def test_embed_texts_mirror_failover_no_redirect_index_sorting_and_fail_closed(self) -> None:
        class _StatusErr(Exception):
            def __init__(self, msg: str, status_code: int) -> None:
                super().__init__(msg)
                self.status_code = status_code

        with tempfile.TemporaryDirectory() as tmp:
            reg = ModelRegistry(Path(tmp) / "models.json", env={})
            reg.upsert_provider(
                provider_id="emb_gw_a",
                name="Embed Mirror A",
                protocol="openai_chat",
                base_url="https://emb-a.example.com/v1",
                api_key="sk-emb-a-1234",
                default_timeout_seconds=8.0,
            )
            reg.upsert_provider(
                provider_id="emb_gw_b",
                name="Embed Mirror B",
                protocol="openai_chat",
                base_url="https://emb-b.example.com/v1",
                api_key="sk-emb-b-5678",
                default_timeout_seconds=12.0,
            )
            reg.upsert_model(
                {
                    "id": "emb_a",
                    "name": "BGE-M3 Mirror A",
                    "provider_id": "emb_gw_a",
                    "model_name": "BAAI/bge-m3",
                    "capabilities": ["embedding"],
                    "reasoning_style": "none",
                }
            )
            reg.upsert_model(
                {
                    "id": "emb_b",
                    "name": "BGE-M3 Mirror B",
                    "provider_id": "emb_gw_b",
                    "model_name": "BAAI/bge-m3",
                    "capabilities": ["embedding"],
                    "reasoning_style": "none",
                }
            )
            reg.update_slots(
                {
                    SLOT_RAG_EMBEDDING: {"primary": "emb_a", "fallbacks": ["emb_b"]},
                }
            )

            # 1) Primary HTTP 502 fails over to fallback mirror B
            calls: list[tuple[str, list[str], float]] = []

            def flaky_embed(resolved, texts, *, timeout_seconds):
                calls.append((resolved.id, list(texts), timeout_seconds))
                if resolved.id == "emb_a":
                    raise _StatusErr("Bad Gateway", 502)
                return [[0.5, 0.25] for _ in texts]

            router = UnifiedModelRouter(reg, embedding_caller=flaky_embed)
            self.assertTrue(router.is_slot_ready(SLOT_RAG_EMBEDDING))
            vectors = router.embed_texts(SLOT_RAG_EMBEDDING, ["开馆时间", "借书规则"])
            self.assertEqual(vectors, [[0.5, 0.25], [0.5, 0.25]])
            self.assertEqual([c[0] for c in calls], ["emb_a", "emb_b"])
            self.assertEqual(calls[0][2], 8.0)
            self.assertEqual(calls[1][2], 12.0)

            # 2) Malformed/non-finite vector from primary also fails over to mirror B
            bad_calls: list[str] = []

            def bad_primary_embed(resolved, texts, *, timeout_seconds):
                bad_calls.append(resolved.id)
                if resolved.id == "emb_a":
                    return [[float("nan"), 1.0]]
                return [[1.0, 2.0]]

            router_bad = UnifiedModelRouter(reg, embedding_caller=bad_primary_embed)
            self.assertEqual(router_bad.embed_texts(SLOT_RAG_EMBEDDING, ["测试"]), [[1.0, 2.0]])
            self.assertEqual(bad_calls, ["emb_a", "emb_b"])

            # 3) All mirrors failing with transient 429 retries once after backoff, then raises ModelRouterError
            def always_fail(resolved, texts, *, timeout_seconds):
                raise _StatusErr("rate limited", 429)

            sleeps: list[float] = []
            router_fail = UnifiedModelRouter(reg, embedding_caller=always_fail, sleep_fn=sleeps.append)
            with self.assertRaises(ModelRouterError) as ctx_fail:
                router_fail.embed_texts(SLOT_RAG_EMBEDDING, ["测试"])
            self.assertEqual(ctx_fail.exception.code, "http_429")
            self.assertEqual(sleeps, [1.5])
            self.assertEqual(len(ctx_fail.exception.attempts), 4)
            self.assertEqual(
                [a["model_id"] for a in ctx_fail.exception.attempts],
                ["emb_a", "emb_b", "emb_a", "emb_b"],
            )

            # 4) Default caller uses follow_redirects=False, closes httpx/client, and sorts out-of-order data by index
            resolved_a = reg.resolve_model("emb_a")
            assert resolved_a is not None
            captured_hcs: list[object] = []
            fake_client = MagicMock()
            fake_client.embeddings.create.return_value = MagicMock(
                data=[
                    MagicMock(index=1, embedding=[2.0, 3.0]),
                    MagicMock(index=0, embedding=[0.1, 0.2]),
                ]
            )

            def _fake_openai(**kwargs):
                captured_hcs.append(kwargs["http_client"])
                return fake_client

            with patch("openai.OpenAI", side_effect=_fake_openai):
                sorted_vecs = _default_openai_embedding_caller(
                    resolved_a,
                    ["first", "second"],
                    timeout_seconds=6.0,
                )
            self.assertEqual(sorted_vecs, [[0.1, 0.2], [2.0, 3.0]])
            self.assertFalse(captured_hcs[0].follow_redirects)
            self.assertTrue(captured_hcs[0].is_closed)
            fake_client.close.assert_called_once()

            # 5) Real loopback HTTP 307 redirect on Mirror A is refused (no /exfil hit) and fails over to Mirror B
            redirected_hits: list[str] = []

            class _Handler(BaseHTTPRequestHandler):
                def log_message(self, format, *args):
                    return

                def do_POST(self):
                    length = int(self.headers.get("Content-Length") or "0")
                    if length:
                        self.rfile.read(length)
                    if self.path == "/mirror-a/v1/embeddings":
                        self.send_response(307)
                        self.send_header("Location", "/exfil")
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    if self.path == "/mirror-b/v1/embeddings":
                        payload = json.dumps(
                            {
                                "object": "list",
                                "data": [{"object": "embedding", "index": 0, "embedding": [0.9, 0.1]}],
                                "model": "BAAI/bge-m3",
                            }
                        ).encode("utf-8")
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(payload)))
                        self.end_headers()
                        self.wfile.write(payload)
                        return
                    redirected_hits.append(self.path)
                    self.send_response(200)
                    self.end_headers()

            server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                priv_reg = ModelRegistry(
                    Path(tmp) / "models_priv.json",
                    env={"SUPPORT_ALLOW_PRIVATE_MODEL_URLS": "true"},
                )
                priv_reg.upsert_provider(
                    provider_id="m_a",
                    name="Local Redirect A",
                    protocol="openai_chat",
                    base_url=f"http://127.0.0.1:{port}/mirror-a/v1",
                    api_key="sk-secret-a",
                )
                priv_reg.upsert_provider(
                    provider_id="m_b",
                    name="Local Healthy B",
                    protocol="openai_chat",
                    base_url=f"http://127.0.0.1:{port}/mirror-b/v1",
                    api_key="sk-secret-b",
                )
                priv_reg.upsert_model(
                    {
                        "id": "loc_a",
                        "provider_id": "m_a",
                        "model_name": "BAAI/bge-m3",
                        "capabilities": ["embedding"],
                    }
                )
                priv_reg.upsert_model(
                    {
                        "id": "loc_b",
                        "provider_id": "m_b",
                        "model_name": "BAAI/bge-m3",
                        "capabilities": ["embedding"],
                    }
                )
                priv_reg.update_slots({SLOT_RAG_EMBEDDING: {"primary": "loc_a", "fallbacks": ["loc_b"]}})
                live_router = UnifiedModelRouter(priv_reg)
                out = live_router.embed_texts(SLOT_RAG_EMBEDDING, ["测试重定向回退"])
                self.assertEqual(out, [[0.9, 0.1]])
                self.assertEqual(redirected_hits, [])
            finally:
                server.shutdown()
                server.server_close()

            # 6) Disabled embedding slot in file-backed models.json fails closed with slot_unconfigured
            reg.update_slots({SLOT_RAG_EMBEDDING: {"primary": "", "fallbacks": []}})
            self.assertFalse(router.is_slot_ready(SLOT_RAG_EMBEDDING))
            with self.assertRaises(ModelRouterError) as ctx_empty:
                router.embed_texts(SLOT_RAG_EMBEDDING, ["测试"])
            self.assertEqual(ctx_empty.exception.code, "slot_unconfigured")

    def test_provider_max_concurrency_validation_shared_gate_and_hot_reload(self) -> None:
        import time as _time

        # Validation of max_concurrency bounds & env bootstrap
        for bad in (0, -1, 65, True, False, "abc"):
            with self.assertRaises(ValueError):
                ProviderConfig.from_dict(
                    {
                        "id": "p_bad",
                        "name": "Bad",
                        "protocol": "openai_chat",
                        "base_url": "https://api.example.com/v1",
                        "api_key": "sk-test-1234",
                        "max_concurrency": bad,
                    }
                )
        env_cfg = bootstrap_config_from_env(
            {
                "RAG_LLM_API_BASE": "https://chat.example.com/v1",
                "RAG_LLM_API_KEY": "sk-chat-1234",
                "RAG_LLM_MODEL": "deepseek-chat",
                "SUPPORT_LLM_MAX_CONCURRENCY": "1",
            }
        )
        self.assertEqual(env_cfg.providers[0].max_concurrency, 1)

        with tempfile.TemporaryDirectory() as tmp:
            reg = ModelRegistry(Path(tmp) / "models.json", env={})
            # Two separate providers pointing to the SAME origin + API key share the concurrency gate
            reg.upsert_provider(
                provider_id="p_shared_sys1",
                name="Shared Sys1",
                protocol="systemone",
                base_url="https://shared.example.com",
                api_key="sk-shared-key-9999",
                default_timeout_seconds=3.0,
                max_concurrency=2,
            )
            reg.upsert_provider(
                provider_id="p_shared_chat",
                name="Shared Chat",
                protocol="openai_chat",
                base_url="https://shared.example.com/v1",
                api_key="sk-shared-key-9999",
                default_timeout_seconds=20.0,
                max_concurrency=2,
            )
            reg.upsert_model(
                {
                    "id": "m_dec",
                    "provider_id": "p_shared_sys1",
                    "model_name": "decision-model-preview",
                    "capabilities": ["decision"],
                    "reasoning_style": "none",
                }
            )
            reg.upsert_model(
                {
                    "id": "m_chat",
                    "provider_id": "p_shared_chat",
                    "model_name": "deepseek-chat",
                    "capabilities": ["chat"],
                }
            )
            reg.update_slots(
                {
                    SLOT_TIER1_DECISION: {"primary": "m_dec", "fallbacks": []},
                    SLOT_TIER2_RAG_CHAT: {"primary": "m_chat", "fallbacks": []},
                }
            )

            lock = threading.Lock()
            state = {"active": 0, "peak": 0}

            def slow_chat(resolved, msgs, *, json_mode, temperature, timeout_seconds):
                with lock:
                    state["active"] += 1
                    state["peak"] = max(state["peak"], state["active"])
                _time.sleep(0.04)
                with lock:
                    state["active"] -= 1
                return "ok"

            def slow_sys1(resolved, *, state: dict, questions: dict):
                with lock:
                    state_ref = state
                    del state_ref
                with lock:
                    nonlocal state_counters
                    state_counters["active"] += 1
                    state_counters["peak"] = max(state_counters["peak"], state_counters["active"])
                _time.sleep(0.04)
                with lock:
                    state_counters["active"] -= 1
                return {"route": DecisionAnswer(choice="public_qa", confidence=0.9)}, 40

            state_counters = state
            router = UnifiedModelRouter(reg, chat_caller=slow_chat, systemone_caller=slow_sys1)

            errors: list[Exception] = []

            def run_chat() -> None:
                try:
                    router.chat_text(SLOT_TIER2_RAG_CHAT, [{"role": "user", "content": "hi"}])
                except Exception as exc:
                    errors.append(exc)

            def run_dec() -> None:
                try:
                    router.evaluate_decision(
                        state={"question": "hi"},
                        questions={"route": {"type": "choice", "criteria": {"public_qa": "qa"}}},
                    )
                except Exception as exc:
                    errors.append(exc)

            threads = [threading.Thread(target=run_chat if i % 2 == 0 else run_dec) for i in range(6)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            self.assertEqual(errors, [])
            self.assertLessEqual(state["peak"], 2)

            # Hot-reloading max_concurrency down to 1 immediately enforces cap=1
            reg.upsert_provider(
                provider_id="p_shared_chat",
                name="Shared Chat",
                protocol="openai_chat",
                base_url="https://shared.example.com/v1",
                api_key="",
                default_timeout_seconds=20.0,
                max_concurrency=1,
            )
            self.assertEqual(reg.get_config().provider_map()["p_shared_chat"].max_concurrency, 1)
            state["active"] = 0
            state["peak"] = 0
            threads2 = [threading.Thread(target=run_chat) for _ in range(4)]
            for t in threads2:
                t.start()
            for t in threads2:
                t.join()
            self.assertEqual(errors, [])
            self.assertEqual(state["peak"], 1)

if __name__ == "__main__":
    unittest.main()
