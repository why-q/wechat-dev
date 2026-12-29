from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from support_backend.decision_client import DecisionClientError
from support_backend.eval_runner import (
    format_scorecard_markdown,
    run_e2e_eval,
    run_retrieval_eval,
    write_eval_report,
)
from support_backend.eval_schema import (
    EvalCase,
    EvidenceRef,
    load_eval_cases,
    run_deterministic_eval,
)
from support_backend.knowledge import KnowledgeError
from support_backend.responder import SupportResponder

if __package__:
    from tests._eval_runner_fixtures import (
        CORPUS_DIR,
        V1_CASES_PATH,
        _StubNode,
        _StubRetrievedItem,
        _StubRetriever,
    )
else:
    from _eval_runner_fixtures import (
        CORPUS_DIR,
        V1_CASES_PATH,
        _StubNode,
        _StubRetrievedItem,
        _StubRetriever,
    )

class TestScorecardMarkdown(unittest.TestCase):
    def test_format_scorecard_for_all_three_layers(self) -> None:
        v1_cases = load_eval_cases(V1_CASES_PATH, split="all")
        det_report = run_deterministic_eval(v1_cases, corpus_dir=CORPUS_DIR).to_dict()
        det_md = format_scorecard_markdown(det_report)
        self.assertIn("# Eval Scorecard (deterministic) — PASS", det_md)
        self.assertIn(f"{len(v1_cases)} / {len(v1_cases)}", det_md)

        ret_md = format_scorecard_markdown(
            {
                "layer": "retrieval",
                "passed": False,
                "incomplete": True,
                "top_k": 4,
                "eligible_cases": 2,
                "evaluated": 1,
                "hits": 0,
                "misses": 1,
                "infra_errors": 1,
                "hit_rate": 0.0,
                "mrr": 0.0,
                "p50_ms": 12.3,
                "p95_ms": 12.3,
                "cases": [
                    {"case_id": "c1", "status": "fail", "top_score": 0.12},
                    {"case_id": "c2", "status": "infra_error", "error": "TimeoutError"},
                ],
            }
        )
        self.assertIn("# Eval Scorecard (retrieval) — INCOMPLETE", ret_md)
        self.assertIn("Hit@4", ret_md)
        self.assertIn("TimeoutError", ret_md)

        e2e_md = format_scorecard_markdown(
            {
                "layer": "e2e",
                "passed": False,
                "incomplete": False,
                "total_cases": 2,
                "evaluated": 2,
                "passed_cases": 1,
                "failed_cases": 1,
                "infra_errors": 0,
                "overall_pass_rate": 0.5,
                "answer_total": 1,
                "answer_passed": 1,
                "answer_pass_rate": 1.0,
                "non_answer_total": 1,
                "non_answer_passed": 0,
                "non_answer_pass_rate": 0.0,
                "emergency_total": 0,
                "emergency_passed": 0,
                "emergency_pass_rate": 1.0,
                "corpus_gap_total": 1,
                "corpus_gap_no_hallucination": 0,
                "corpus_gap_no_hallucination_rate": 0.0,
                "decision_p50_ms": 110.0,
                "decision_p95_ms": 210.0,
                "triage_p50_ms": 120.0,
                "triage_p95_ms": 220.0,
                "use_judge": True,
                "judge_summary": {"checked": 1, "passed": 1, "failed": 0, "errors": 0},
                "by_category": {
                    "answer": {"total": 1, "passed": 1, "failed": 0, "infra_errors": 0, "pass_rate": 1.0},
                    "abstain": {"total": 1, "passed": 0, "failed": 1, "infra_errors": 0, "pass_rate": 0.0},
                },
                "cases": [
                    {"case_id": "a1", "status": "pass", "expected_action": "answer", "actual_action": "answer", "stage_path": "exact_alias", "reasons": []},
                    {"case_id": "g1", "status": "fail", "expected_action": "abstain", "actual_action": "answer", "stage_path": "tier2_short", "reasons": ["action mismatch"]},
                ],
            }
        )
        self.assertIn("# Eval Scorecard (e2e) — FAIL", e2e_md)
        self.assertIn("## By Category", e2e_md)
        self.assertIn("LLM Judge", e2e_md)
        self.assertIn("`g1` [fail]", e2e_md)

    def test_format_scorecard_handles_none_mrr_and_atomic_write_and_dynamic_corpus(self) -> None:
        md = format_scorecard_markdown(
            {
                "layer": "retrieval",
                "passed": False,
                "incomplete": True,
                "top_k": 4,
                "eligible_cases": 1,
                "evaluated": 0,
                "hits": 0,
                "misses": 0,
                "infra_errors": 1,
                "hit_rate": None,
                "mrr": None,
                "p50_ms": None,
                "p95_ms": None,
                "cases": [],
            }
        )
        self.assertIn("| MRR@4 | N/A | - |", md)

        with tempfile.TemporaryDirectory() as tmp:
            out_path = Path(tmp) / "sub" / "report.json"
            write_eval_report({"layer": "retrieval", "mrr": None}, out_path)
            self.assertEqual(json.loads(out_path.read_text(encoding="utf-8"))["layer"], "retrieval")
            self.assertEqual([p.name for p in out_path.parent.iterdir()], ["report.json"])

            dyn_corpus = Path(tmp) / "dyn_corpus"
            dyn_corpus.mkdir()
            case = EvalCase(
                case_id="c_dyn_e2e",
                split="dev",
                category="answer",
                intent_group="g_dyn_e2e",
                question="图书续借",
                expected_action="answer",
                expected_preset_ids=("preset_book_renewal",),
            )
            captured_dyn: list[Path | None] = []
            orig_init = SupportResponder.__init__

            def spy_init(self_resp, *args, **kwargs):
                captured_dyn.append(kwargs.get("dynamic_corpus_dir"))
                orig_init(self_resp, *args, **kwargs)

            with patch.object(SupportResponder, "__init__", spy_init):
                report = run_e2e_eval(
                    [case],
                    corpus_dir=CORPUS_DIR,
                    index_dir=Path(tmp) / "no_idx",
                    dynamic_corpus_dir=dyn_corpus,
                    require_decision_model=False,
                )
            self.assertTrue(report["passed"])
            self.assertEqual(captured_dyn, [dyn_corpus])

    def test_disabled_models_json_embedding_blocks_retrieval_and_e2e_env_fallback(self) -> None:
        from support_backend.eval_runner import (
            _build_retrieval_retriever,
            _maybe_build_knowledge_responder,
        )
        from support_backend.knowledge import KnowledgeError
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
            legacy_env = {
                "RAG_EMBEDDING_API_BASE": "https://legacy-emb.example.com/v1",
                "RAG_EMBEDDING_API_KEY": "sk-legacy-emb",
                "RAG_EMBEDDING_MODEL": "legacy-emb",
                "RAG_LLM_API_BASE": "https://legacy-llm.example.com/v1",
                "RAG_LLM_API_KEY": "sk-legacy-llm",
                "RAG_LLM_MODEL": "legacy-llm",
            }

            with self.assertRaises(KnowledgeError) as ctx:
                _build_retrieval_retriever(
                    index_dir=idx_dir,
                    env=legacy_env,
                    top_k=3,
                    model_router=router,
                )
            self.assertEqual(ctx.exception.code, "rag_config_missing")

            with patch(
                "support_backend.eval_runner.Tier2KnowledgeResponder",
                side_effect=AssertionError("Must not construct Tier2KnowledgeResponder when embedding slot disabled"),
            ):
                kr = _maybe_build_knowledge_responder(
                    index_dir=idx_dir,
                    env=legacy_env,
                    model_router=router,
                )
            self.assertIsNone(kr)

    def test_retrieval_eval_fails_over_across_rag_embedding_mirrors(self) -> None:
        from support_backend.knowledge import build_tier2_index
        from support_backend.llm_client import UnifiedModelRouter
        from support_backend.model_config import SLOT_RAG_EMBEDDING, ModelRegistry

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            corpus_dir = root / "corpus"
            corpus_dir.mkdir()
            (corpus_dir / "0. 联系我们.md").write_text(
                "---\ntitle: 联系我们\nsource: https://www.lib.stu.edu.cn/contact\n---\n\n"
                "## 联系我们\n\n总服务台电话：0754-86503247。\n",
                encoding="utf-8",
            )
            idx_dir = root / "index_v2"

            reg = ModelRegistry(root / "models.json", env={})
            reg.upsert_provider(
                provider_id="emb_a_p",
                name="Mirror A",
                protocol="openai_chat",
                base_url="https://emb-a.example.com/v1",
                api_key="sk-emb-a",
            )
            reg.upsert_provider(
                provider_id="emb_b_p",
                name="Mirror B",
                protocol="openai_chat",
                base_url="https://emb-b.example.com/v1",
                api_key="sk-emb-b",
            )
            reg.upsert_model(
                {
                    "id": "emb_a",
                    "provider_id": "emb_a_p",
                    "model_name": "BAAI/bge-m3",
                    "capabilities": ["embedding"],
                }
            )
            reg.upsert_model(
                {
                    "id": "emb_b",
                    "provider_id": "emb_b_p",
                    "model_name": "BAAI/bge-m3",
                    "capabilities": ["embedding"],
                }
            )
            reg.update_slots({SLOT_RAG_EMBEDDING: {"primary": "emb_a", "fallbacks": ["emb_b"]}})

            trace: list[str] = []

            def mirror_embed(resolved, texts, *, timeout_seconds):
                trace.append(resolved.id)
                if resolved.id == "emb_a":
                    raise TimeoutError("mirror a timed out")
                return [[1.0, 0.0, 0.0, 0.0] for _ in texts]

            router = UnifiedModelRouter(reg, embedding_caller=mirror_embed)
            build_tier2_index(corpus_dir=corpus_dir, index_dir=idx_dir, env={}, model_router=router)
            trace.clear()

            case = EvalCase(
                case_id="r_mirror_failover",
                split="dev",
                category="answer",
                intent_group="g_contact",
                question="图书馆总服务台电话是多少",
                expected_action="answer",
                evidence_refs=(EvidenceRef(file_name="0. 联系我们.md", section_title="联系我们"),),
            )
            report = run_retrieval_eval(
                [case],
                index_dir=idx_dir,
                env={},
                top_k=3,
                model_router=router,
            )
            self.assertEqual(trace, ["emb_a", "emb_b"])
            self.assertTrue(report["passed"])
            self.assertEqual(report["hit_rate"], 1.0)
            self.assertEqual(report["infra_errors"], 0)

    def test_maybe_build_decision_client_respects_env_allow_private_without_os_environ(self) -> None:
        import os
        from support_backend.eval_runner import _maybe_build_decision_client

        lan_env = {
            "SUPPORT_ALLOW_PRIVATE_MODEL_URLS": "true",
            "SUPPORT_DECISION_BASE_URL": "https://192.168.1.10:8000",
            "SUPPORT_DECISION_API_KEY": "sk-lan-key",
        }
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("SUPPORT_ALLOW_PRIVATE_MODEL_URLS", None)

            client = _maybe_build_decision_client(lan_env)
            self.assertIsNotNone(client)
            assert client is not None
            self.assertEqual(client.endpoint_url, "https://192.168.1.10:8000/v1/systemone")

            # Without SUPPORT_ALLOW_PRIVATE_MODEL_URLS in env or os.environ, private LAN IP is still rejected.
            with self.assertRaises(ValueError):
                _maybe_build_decision_client(
                    {
                        "SUPPORT_DECISION_BASE_URL": "https://192.168.1.10:8000",
                        "SUPPORT_DECISION_API_KEY": "sk-lan-key",
                    }
                )

            # Cloud metadata IP remains blocked even when SUPPORT_ALLOW_PRIVATE_MODEL_URLS=true.
            with self.assertRaises(ValueError):
                _maybe_build_decision_client(
                    {
                        "SUPPORT_ALLOW_PRIVATE_MODEL_URLS": "true",
                        "SUPPORT_DECISION_BASE_URL": "http://169.254.169.254",
                        "SUPPORT_DECISION_API_KEY": "sk-meta-key",
                    }
                )

        # Explicit false in env overrides true in os.environ.
        with patch.dict(os.environ, {"SUPPORT_ALLOW_PRIVATE_MODEL_URLS": "true"}, clear=False):
            with self.assertRaises(ValueError):
                _maybe_build_decision_client(
                    {
                        "SUPPORT_ALLOW_PRIVATE_MODEL_URLS": "false",
                        "SUPPORT_DECISION_BASE_URL": "https://192.168.1.10:8000",
                        "SUPPORT_DECISION_API_KEY": "sk-lan-key",
                    }
                )

    def test_e2e_and_retrieval_backoff_retry_and_exact_error_codes(self) -> None:
        from support_backend.decision_client import DecisionClientError
        from support_backend.llm_client import ModelRouterError

        case = EvalCase(
            case_id="err_429_1",
            split="dev",
            category="answer",
            intent_group="g_err_429",
            question="借期多久",
            expected_action="answer",
            evidence_refs=(
                EvidenceRef(
                    file_name="0. 常见问题.md",
                    section_title="书刊借阅 (15)",
                    source_url="https://www.lib.stu.edu.cn/faq-page#faq-expand-all-link",
                ),
            ),
            must_include_any=(("30天",),),
        )

        # 1) E2E retry_errors=2 sleeps exponential backoff and surfaces exact decision_error & tier2_error codes
        class _Fail429Decision:
            def evaluate(self, *, state, questions, timeout_seconds=None):
                raise DecisionClientError("http_429", status_code=429)

        class _Fail429Knowledge:
            top_k = 4
            min_score = 0.2
            long_threshold = 220

            def query(self, question, *, clarification_context="", allow_clarify=True):
                raise KnowledgeError(
                    "llm_synthesis_failed",
                    "公开资料归纳生成阶段失败",
                    detail_code="http_429",
                )

        recorded_sleeps: list[float] = []

        async def _fake_async_sleep(delay: float) -> None:
            recorded_sleeps.append(delay)

        with patch("support_backend.eval_runner.asyncio.sleep", side_effect=_fake_async_sleep):
            report = run_e2e_eval(
                [case],
                corpus_dir=Path("rag-poc/corpus"),
                index_dir=Path("rag-poc/index_v2"),
                concurrency=1,
                retry_errors=2,
                retry_backoff_seconds=2.5,
                decision_client=_Fail429Decision(),
                knowledge_responder=_Fail429Knowledge(),
                env={},
            )

        self.assertEqual(recorded_sleeps, [2.5, 5.0])
        self.assertEqual(report["concurrency"], 1)
        self.assertEqual(report["infra_errors"], 1)
        rec = report["cases"][0]
        self.assertEqual(rec["attempts"], 3)
        self.assertEqual(rec["decision_error_code"], "http_429")
        self.assertEqual(rec["tier2_error_code"], "llm_synthesis_failed:http_429")
        self.assertIn("decision_error=http_429", rec["reasons"][0])
        self.assertIn("tier2_error=llm_synthesis_failed:http_429", rec["reasons"][0])

        # 2) Retrieval retry_errors=1 sleeps backoff and recovers from transient ModelRouterError("http_429")
        ret_calls = {"n": 0}
        ret_sleeps: list[float] = []

        def _flaky_retrieve(q: str):
            ret_calls["n"] += 1
            if ret_calls["n"] == 1:
                raise ModelRouterError("http_429", "rate limited")
            return [
                _StubRetrievedItem(
                    node=_StubNode(
                        {
                            "file_name": "0. 常见问题.md",
                            "section_title": "书刊借阅 (15)",
                            "source": "https://www.lib.stu.edu.cn/faq-page#faq-expand-all-link",
                        }
                    ),
                    score=0.88,
                )
            ]

        ret_report = run_retrieval_eval(
            [case],
            index_dir=Path("rag-poc/index_v2"),
            retriever=_StubRetriever(_flaky_retrieve),
            retry_errors=1,
            retry_backoff_seconds=2.0,
            sleep_fn=ret_sleeps.append,
        )
        self.assertTrue(ret_report["passed"])
        self.assertEqual(ret_sleeps, [2.0])
        self.assertEqual(ret_calls["n"], 2)

if __name__ == "__main__":
    unittest.main()
