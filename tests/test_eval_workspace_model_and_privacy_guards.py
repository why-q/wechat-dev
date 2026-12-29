from __future__ import annotations

import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch
from support_backend.db import SupportStore
from support_backend.decision_client import DecisionAnswer
from support_backend.eval_schema import EvalCase, EvidenceRef
from support_backend.eval_workspace import EvalWorkspace

if __package__:
    from tests._eval_workspace_fixtures import (
        CORPUS_DIR,
        V1_CASES,
        _TestEvalWorkspaceSupport,
    )
else:
    from _eval_workspace_fixtures import (
        CORPUS_DIR,
        V1_CASES,
        _TestEvalWorkspaceSupport,
    )

class TestEvalWorkspaceModelAndPrivacyGuards(_TestEvalWorkspaceSupport):
    def test_sandbox_probe_respects_disabled_models_json_embedding_slot(self) -> None:
        from support_backend.llm_client import UnifiedModelRouter
        from support_backend.model_config import (
            SLOT_RAG_EMBEDDING,
            SLOT_TIER2_RAG_CHAT,
            ModelRegistry,
        )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            idx_dir = root / "index_v2"
            idx_dir.mkdir()
            (idx_dir / "docstore.json").write_text("{}", encoding="utf-8")

            reg = ModelRegistry(root / "models.json", env={})
            reg.upsert_provider(
                provider_id="chat_p",
                name="Chat",
                protocol="openai_chat",
                base_url="https://chat.example.com/v1",
                api_key="sk-chat-active",
                enabled=True,
            )
            reg.upsert_model(
                {
                    "id": "chat_m",
                    "provider_id": "chat_p",
                    "model_name": "chat-v1",
                    "capabilities": ["chat"],
                    "enabled": True,
                }
            )
            reg.update_slots(
                {
                    SLOT_TIER2_RAG_CHAT: {"primary": "chat_m", "fallbacks": []},
                    SLOT_RAG_EMBEDDING: {"primary": "", "fallbacks": []},
                }
            )
            router = UnifiedModelRouter(reg)
            ws = EvalWorkspace(
                static_cases_path=V1_CASES,
                runtime_dir=root / "eval",
                corpus_dir=CORPUS_DIR,
                index_dir=idx_dir,
                env_map={
                    "RAG_EMBEDDING_API_BASE": "https://legacy-emb.example.com/v1",
                    "RAG_EMBEDDING_API_KEY": "sk-legacy-emb",
                    "RAG_EMBEDDING_MODEL": "legacy-emb",
                    "RAG_LLM_API_BASE": "https://legacy-llm.example.com/v1",
                    "RAG_LLM_API_KEY": "sk-legacy-llm",
                    "RAG_LLM_MODEL": "legacy-llm",
                },
                model_router=router,
            )

            with patch(
                "support_backend.eval_runner.Tier2KnowledgeResponder",
                side_effect=AssertionError("Sandbox probe must not fall back to .env embedding"),
            ):
                res = ws.run_sandbox_probe(question="怎么借阅外文期刊？")
            self.assertEqual(res["error"], "")
            self.assertEqual(res["stage_path"], "tier2_unavailable_fallback")

    def test_sandbox_probe_respects_env_map_allow_private_for_decision_client(self) -> None:
        import os
        from support_backend.decision_client import SystemOneClient

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env_allow = {
                "SUPPORT_ALLOW_PRIVATE_MODEL_URLS": "true",
                "SUPPORT_DECISION_BASE_URL": "https://192.168.1.10:8000",
                "SUPPORT_DECISION_API_KEY": "sk-lan-decision",
            }
            seen_urls: list[str] = []

            def fake_evaluate(self_client, *, state, questions, timeout_seconds=None):
                seen_urls.append(self_client.endpoint_url)
                return (
                    {
                        "route": DecisionAnswer(choice="public_qa", confidence=0.95),
                        "preset_id": DecisionAnswer(choice="preset_opening_hours", confidence=0.92),
                    },
                    25,
                )

            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("SUPPORT_ALLOW_PRIVATE_MODEL_URLS", None)

                ws_allow = EvalWorkspace(
                    static_cases_path=V1_CASES,
                    runtime_dir=root / "eval_allow",
                    corpus_dir=CORPUS_DIR,
                    index_dir=root / "no_index",
                    env_map=env_allow,
                    model_router=None,
                )
                with patch.object(SystemOneClient, "evaluate", fake_evaluate):
                    ok_res = ws_allow.run_sandbox_probe(question="晚上什么时候关门呀？")
                self.assertEqual(ok_res["error"], "")
                self.assertEqual(ok_res["stage_path"], "decision_preset")
                self.assertEqual(ok_res["preset_id"], "preset_opening_hours")
                self.assertEqual(seen_urls, ["https://192.168.1.10:8000/v1/systemone"])

                # Without SUPPORT_ALLOW_PRIVATE_MODEL_URLS in env_map (or os.environ), private LAN URL is rejected.
                ws_deny = EvalWorkspace(
                    static_cases_path=V1_CASES,
                    runtime_dir=root / "eval_deny",
                    corpus_dir=CORPUS_DIR,
                    index_dir=root / "no_index",
                    env_map={
                        "SUPPORT_DECISION_BASE_URL": "https://192.168.1.10:8000",
                        "SUPPORT_DECISION_API_KEY": "sk-lan-decision",
                    },
                    model_router=None,
                )
                deny_res = ws_deny.run_sandbox_probe(question="晚上什么时候关门呀？")
                self.assertIn("private IP", deny_res["error"])

    def test_sandbox_probe_and_eval_runs_zero_prod_system_logs_writes(self) -> None:
        from support_backend.eval_runner import run_e2e_eval, run_retrieval_eval
        from support_backend.knowledge import Tier2KnowledgeResponder, build_tier2_index
        from support_backend.llm_client import UnifiedModelRouter
        from support_backend.model_config import (
            SLOT_RAG_EMBEDDING,
            SLOT_TIER1_DECISION,
            SLOT_TIER2_RAG_CHAT,
            ModelRegistry,
        )
        from support_backend.runtime_logs import (
            attach_log_store,
            detach_log_store,
            get_log_hub,
            log_info,
        )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            corpus_dir = root / "corpus"
            corpus_dir.mkdir()
            (corpus_dir / "0. 借阅规则.md").write_text(
                "---\ntitle: 借阅规则\nsource: https://www.lib.stu.edu.cn/borrow\n---\n\n"
                "## 书刊借阅\n\n本科生一次最多可借 20 册图书，借期 30 天。\n",
                encoding="utf-8",
            )
            index_dir = root / "index_v2"
            prod_store = SupportStore(root / "prod.db", merge_enabled=False)

            reg = ModelRegistry(root / "models.json", env={})
            reg.upsert_provider(
                provider_id="p_a",
                name="Primary",
                protocol="openai_chat",
                base_url="https://a.example.com/v1",
                api_key="sk-primary",
                enabled=True,
            )
            reg.upsert_provider(
                provider_id="p_b",
                name="Fallback",
                protocol="openai_chat",
                base_url="https://b.example.com/v1",
                api_key="sk-fallback",
                enabled=True,
            )
            for mid, pid, mname, caps in (
                ("dec_a", "p_a", "dec-a", ["chat"]),
                ("dec_b", "p_b", "dec-b", ["chat"]),
                ("chat_a", "p_a", "chat-a", ["chat"]),
                ("chat_b", "p_b", "chat-b", ["chat"]),
                ("emb_a", "p_a", "bge-m3", ["embedding"]),
                ("emb_b", "p_b", "bge-m3", ["embedding"]),
            ):
                reg.upsert_model(
                    {"id": mid, "provider_id": pid, "model_name": mname, "capabilities": caps, "enabled": True}
                )
            reg.update_slots(
                {
                    SLOT_TIER1_DECISION: {"primary": "dec_a", "fallbacks": ["dec_b"]},
                    SLOT_TIER2_RAG_CHAT: {"primary": "chat_a", "fallbacks": ["chat_b"]},
                    SLOT_RAG_EMBEDDING: {"primary": "emb_a", "fallbacks": ["emb_b"]},
                }
            )

            class _RateLimitErr(Exception):
                status_code = 429

            def _chat(resolved, messages, *, json_mode, temperature, timeout_seconds):
                if resolved.id in {"dec_a", "chat_a"}:
                    raise _RateLimitErr("429 Too Many Requests")
                if resolved.id == "dec_b":
                    return json.dumps(
                        {
                            "route": {"choice": "public_qa", "confidence": 0.92},
                            "preset_id": {"choice": "none", "confidence": 0.95},
                            "campus": {"choice": "common", "confidence": 0.95},
                        }
                    )
                return json.dumps(
                    {
                        "outcome": "answered",
                        "source_index": 1,
                        "short_conclusion": "本科生一次最多可借 20 册图书，借期 30 天。",
                        "answer": "本科生一次最多可借 20 册图书，借期 30 天。",
                    },
                    ensure_ascii=False,
                )

            def _embed(resolved, texts, *, timeout_seconds):
                if resolved.id == "emb_a":
                    raise _RateLimitErr("429 Too Many Requests")
                return [[1.0, 0.0, 0.0, 0.0] for _ in texts]

            router = UnifiedModelRouter(
                reg,
                chat_caller=_chat,
                embedding_caller=_embed,
                sleep_fn=lambda _: None,
            )
            build_tier2_index(corpus_dir=corpus_dir, index_dir=index_dir, env={}, model_router=router)
            live_tier2 = Tier2KnowledgeResponder(index_dir=index_dir, env={}, model_router=router)

            case = EvalCase(
                case_id="iso_001",
                split="dev",
                category="answer",
                intent_group="iso_borrow",
                question="本科生一次最多可以借几本书？",
                expected_action="answer",
                evidence_refs=(
                    EvidenceRef(
                        file_name="0. 借阅规则.md",
                        section_title="书刊借阅",
                        source_url="https://www.lib.stu.edu.cn/borrow",
                    ),
                ),
                must_include_any=(("20 册", "20册"),),
            )
            static_cases = root / "cases.jsonl"
            static_cases.write_text(
                json.dumps(
                    {
                        "case_id": case.case_id,
                        "split": case.split,
                        "category": case.category,
                        "intent_group": case.intent_group,
                        "question": case.question,
                        "expected_action": case.expected_action,
                        "evidence_refs": [ref.to_dict() for ref in case.evidence_refs],
                        "must_include_any": [list(g) for g in case.must_include_any],
                    },
                    ensure_ascii=False,
                )
                + "\n",
                encoding="utf-8",
            )
            ws = EvalWorkspace(
                static_cases_path=static_cases,
                runtime_dir=root / "eval_rt",
                corpus_dir=corpus_dir,
                index_dir=index_dir,
                env_map={},
                model_router=router,
            )

            hub = get_log_hub()
            hub.clear_buffer()
            attach_log_store(prod_store)
            try:
                # 1) Sandbox probe using live router + live Tier2KnowledgeResponder (triggers failover warnings)
                probe = ws.run_sandbox_probe(
                    question="本科生一次最多可以借几本书？",
                    knowledge_responder=live_tier2,
                )
                self.assertEqual(probe["error"], "")
                self.assertEqual(probe["stage_path"], "tier2_short")
                self.assertEqual(prod_store.query_system_logs()["total"], 0)

                # 2) Direct run_e2e_eval
                e2e_report = run_e2e_eval(
                    [case],
                    corpus_dir=corpus_dir,
                    index_dir=index_dir,
                    env={},
                    model_router=router,
                    knowledge_responder=live_tier2,
                    concurrency=1,
                )
                self.assertTrue(e2e_report["passed"], msg=e2e_report["cases"])
                self.assertEqual(prod_store.query_system_logs()["total"], 0)

                # 3) Direct run_retrieval_eval
                ret_report = run_retrieval_eval(
                    [case],
                    index_dir=index_dir,
                    env={},
                    model_router=router,
                )
                self.assertTrue(ret_report["passed"], msg=ret_report["cases"])
                self.assertEqual(prod_store.query_system_logs()["total"], 0)

                # 4) Background EvalWorkspace worker thread (retrieval + e2e)
                for layer in ("retrieval", "e2e"):
                    ws.run_sync_or_start_job(layer=layer, split="dev")
                    for _ in range(200):
                        if ws.get_running_job() is None:
                            break
                        time.sleep(0.02)
                    self.assertIsNone(ws.get_running_job())
                self.assertEqual(prod_store.query_system_logs()["total"], 0)
                self.assertEqual(hub.buffered_logs(), [])

                # Normal production logging outside sandbox/eval still persists to prod_store
                log_info("llm", "llm.prod_probe", "normal prod log", also_stdlib=False)
                self.assertEqual(prod_store.query_system_logs()["total"], 1)
            finally:
                detach_log_store(prod_store)
                prod_store.close()

if __name__ == "__main__":
    unittest.main()
