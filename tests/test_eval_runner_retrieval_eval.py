from __future__ import annotations

from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch
from support_backend.eval_runner import run_retrieval_eval
from support_backend.eval_schema import EvalCase, EvidenceRef
from support_backend.knowledge import KnowledgeError

if __package__:
    from tests._eval_runner_fixtures import (
        _StubNode,
        _StubRetrievedItem,
        _StubRetriever,
    )
else:
    from _eval_runner_fixtures import (
        _StubNode,
        _StubRetrievedItem,
        _StubRetriever,
    )

class TestRetrievalEval(unittest.TestCase):
    def _make_cases(self) -> list[EvalCase]:
        return [
            EvalCase(
                case_id="r_hit1",
                split="dev",
                category="answer",
                intent_group="g1",
                question="一次可以借几本书",
                expected_action="answer",
                evidence_refs=(
                    EvidenceRef(file_name="0. 常见问题.md", section_title="书刊借阅 (15)"),
                ),
            ),
            EvalCase(
                case_id="r_hit2",
                split="dev",
                category="answer",
                intent_group="g2",
                question="电源插座外借",
                expected_action="answer",
                evidence_refs=(
                    EvidenceRef(file_name="0. 服务项目.md", section_title="电源插座外借服务"),
                ),
            ),
            EvalCase(
                case_id="r_alias_only_skipped",
                split="dev",
                category="answer",
                intent_group="g3",
                question="图书续借",
                expected_action="answer",
                expected_preset_ids=("preset_book_renewal",),
            ),
            EvalCase(
                case_id="r_staff_skipped",
                split="dev",
                category="staff",
                intent_group="g4",
                question="帮查扣费",
                expected_action="staff",
            ),
        ]

    def test_eval_limits_bound_retrieval_retries(self) -> None:
        cases = self._make_cases()[:1]

        def unavailable(_query: str):
            raise KnowledgeError("embedding_failed", "test embedding unavailable")

        retriever = _StubRetriever(unavailable)
        with self.assertRaisesRegex(ValueError, r"retry_errors.*2"):
            run_retrieval_eval(
                cases, index_dir=Path("unused"), retriever=retriever,
                retry_errors=3, retry_backoff_seconds=0,
            )
        self.assertEqual(retriever.queries, [])

        for retries in (0, 2):
            with self.subTest(retries=retries):
                retriever = _StubRetriever(unavailable)
                report = run_retrieval_eval(
                    cases, index_dir=Path("unused"), retriever=retriever,
                    retry_errors=retries, retry_backoff_seconds=0,
                )
                self.assertEqual(retriever.queries, [cases[0].question] * (retries + 1))
                self.assertEqual(report["cases"][0]["status"], "infra_error")

    def test_retrieval_hit_at_k_mrr_and_normalized_section_matching(self) -> None:
        cases = self._make_cases()

        def _retrieve(query: str):
            if "借几本书" in query:
                return [
                    _StubRetrievedItem(
                        node=_StubNode({"file_name": "0. 常见问题.md", "section_title": "书刊借阅 (19)"}),
                        score=0.82,
                    )
                ]
            return [
                _StubRetrievedItem(
                    node=_StubNode({"file_name": "0. 常见问题.md", "section_title": "新手上路 (5)"}),
                    score=0.61,
                ),
                _StubRetrievedItem(
                    node=_StubNode({"file_name": "0. 服务项目.md", "section_title": "电源插座外借服务"}),
                    score=0.55,
                ),
            ]

        report = run_retrieval_eval(
            cases,
            index_dir=Path("rag-poc/index_v2"),
            top_k=4,
            min_score=0.2,
            retriever=_StubRetriever(_retrieve),
        )
        self.assertTrue(report["passed"])
        self.assertFalse(report["incomplete"])
        self.assertEqual(report["total_cases"], 4)
        self.assertEqual(report["eligible_cases"], 2)
        self.assertEqual(report["evaluated"], 2)
        self.assertEqual(report["hits"], 2)
        self.assertEqual(report["misses"], 0)
        self.assertEqual(report["infra_errors"], 0)
        self.assertEqual(report["hit_rate"], 1.0)
        self.assertEqual(report["mrr"], 0.75)  # (1.0 + 0.5) / 2
        self.assertIsNotNone(report["p50_ms"])
        self.assertIsNotNone(report["p95_ms"])
        self.assertEqual(report["cases"][0]["reciprocal_rank"], 1.0)
        self.assertEqual(report["cases"][1]["reciprocal_rank"], 0.5)
        self.assertEqual(report["cases"][1]["matched_rank"], 2)

    def test_retrieval_miss_below_min_score_and_infra_error_isolation(self) -> None:
        cases = [
            EvalCase(
                case_id="r_low_score",
                split="dev",
                category="answer",
                intent_group="g1",
                question="借书规则",
                expected_action="answer",
                evidence_refs=(
                    EvidenceRef(file_name="0. 常见问题.md", section_title="书刊借阅 (15)"),
                ),
            ),
            EvalCase(
                case_id="r_boom",
                split="dev",
                category="answer",
                intent_group="g2",
                question="打印服务",
                expected_action="answer",
                evidence_refs=(
                    EvidenceRef(file_name="0. 服务项目.md", section_title="复印、打印及扫描"),
                ),
            ),
        ]

        def _retrieve(query: str):
            if "打印" in query:
                raise RuntimeError("embedding gateway timeout")
            return [
                _StubRetrievedItem(
                    node=_StubNode({"file_name": "0. 常见问题.md", "section_title": "书刊借阅 (15)"}),
                    score=0.15,  # below min_score=0.2
                )
            ]

        report = run_retrieval_eval(
            cases,
            index_dir=Path("rag-poc/index_v2"),
            top_k=4,
            min_score=0.2,
            retriever=_StubRetriever(_retrieve),
        )
        self.assertFalse(report["passed"])
        self.assertTrue(report["incomplete"])
        self.assertEqual(report["eligible_cases"], 2)
        self.assertEqual(report["evaluated"], 1)  # infra_error excluded from evaluated
        self.assertEqual(report["hits"], 0)
        self.assertEqual(report["misses"], 1)
        self.assertEqual(report["infra_errors"], 1)
        self.assertEqual(report["cases"][0]["status"], "fail")
        self.assertFalse(report["cases"][0]["hit_at_k"])
        self.assertEqual(report["cases"][0]["top_score"], 0.15)
        self.assertEqual(report["cases"][1]["status"], "infra_error")
        self.assertIsNone(report["cases"][1]["hit_at_k"])
        self.assertEqual(report["cases"][1]["error"], "timeout")

    def test_retrieval_builds_llamaindex_retriever_when_none_passed(self) -> None:
        case = EvalCase(
            case_id="r_auto",
            split="dev",
            category="answer",
            intent_group="g1",
            question="联系我们电话",
            expected_action="answer",
            evidence_refs=(EvidenceRef(file_name="0. 联系我们.md", section_title="联系我们"),),
        )
        fake_retriever = _StubRetriever(
            lambda _q: [
                _StubRetrievedItem(
                    node=_StubNode({"file_name": "0. 联系我们.md", "section_title": "联系我们"}),
                    score=0.91,
                )
            ]
        )
        with tempfile.TemporaryDirectory() as tmp:
            idx_dir = Path(tmp) / "index"
            idx_dir.mkdir()
            (idx_dir / "docstore.json").write_text("{}", encoding="utf-8")
            idx_dir.rename(idx_dir.with_name(".index.index-prev"))

            fake_index = MagicMock()
            fake_index.as_retriever.return_value = fake_retriever

            env = {
                "RAG_EMBEDDING_API_BASE": "https://embed.example.com/v1",
                "RAG_EMBEDDING_API_KEY": "sk-test-key",
                "RAG_EMBEDDING_MODEL": "text-embedding-3-small",
            }
            with (
                patch("support_backend.eval_runner._configure_nltk_if_present") as mock_nltk,
                patch("llama_index.embeddings.openai_like.OpenAILikeEmbedding") as mock_embed,
                patch("llama_index.core.StorageContext.from_defaults") as mock_sc,
                patch("llama_index.core.load_index_from_storage", return_value=fake_index) as mock_load,
            ):
                report = run_retrieval_eval([case], index_dir=idx_dir, env=env, top_k=3)

            mock_nltk.assert_called_once()
            mock_embed.assert_called_once()
            self.assertTrue((idx_dir / "docstore.json").is_file())
            mock_sc.assert_called_once_with(persist_dir=str(idx_dir))
            mock_load.assert_called_once()
            fake_index.as_retriever.assert_called_once_with(similarity_top_k=3)
            self.assertTrue(report["passed"])
            self.assertEqual(report["hit_rate"], 1.0)

if __name__ == "__main__":
    unittest.main()
