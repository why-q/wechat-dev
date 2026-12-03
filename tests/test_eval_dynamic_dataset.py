"""Regression tests for dynamic evaluation case compilation."""

from __future__ import annotations

from contextlib import redirect_stdout
from dataclasses import dataclass, replace
import json
from io import StringIO
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from support_backend.__main__ import _eval_cli
from support_backend.eval_runner import run_retrieval_eval
from support_backend.eval_schema import (
    EvalCase,
    EvidenceRef,
    run_deterministic_eval,
)
from support_backend.eval_workspace import EvalWorkspace, eval_case_to_dict


@dataclass
class _Node:
    metadata: dict[str, str]


@dataclass
class _Item:
    node: _Node
    score: float


class _OneHitRetriever:
    def __init__(self, file_name: str, section_title: str, source_url: str) -> None:
        self.file_name = file_name
        self.section_title = section_title
        self.source_url = source_url

    def retrieve(self, _query: str) -> list[_Item]:
        return [
            _Item(
                _Node(
                    {
                        "file_name": self.file_name,
                        "section_title": self.section_title,
                        "source": self.source_url,
                    }
                ),
                0.9,
            )
        ]


def _write_cases(path: Path, cases: list[EvalCase]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "".join(json.dumps(eval_case_to_dict(case), ensure_ascii=False) + "\n" for case in cases),
        encoding="utf-8",
    )


def _gap_case() -> EvalCase:
    return EvalCase(
        case_id="gap_pod",
        split="dev",
        category="abstain",
        intent_group="gap_silent_pod",
        question="静音舱怎么预约？",
        expected_action="abstain",
        abstain_reason="corpus_gap",
        gap_topic="silent_pod",
        gap_keywords=("静音舱",),
    )


def _answer_case(case_id: str, refs: tuple[EvidenceRef, ...]) -> EvalCase:
    return EvalCase(
        case_id=case_id,
        split="dev",
        category="answer",
        intent_group="gap_silent_pod",
        question="静音舱怎么预约？",
        expected_action="answer",
        evidence_refs=refs,
        must_include_any=(("每天可预约一次",), ("2 小时", "2小时")),
    )


def _write_source(path: Path, *, section: str, body: str, source: str = "https://example.org/pod") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f'---\ntitle: "静音舱预约"\nsource: "{source}"\n---\n\n## {section}\n{body}\n',
        encoding="utf-8",
    )


class TestDynamicEvalDataset(unittest.TestCase):
    def _workspace(
        self,
        root: Path,
        *,
        dynamic_cases_path: Path,
    ) -> EvalWorkspace:
        corpus_dir = root / "corpus"
        dynamic_corpus_dir = root / "dynamic-corpus"
        _write_source(
            corpus_dir / "0. 静音舱预约.md",
            section="现有说明",
            body="当前资料尚未列出预约时长。",
            source="https://example.org/old-pod",
        )
        static_cases_path = root / "static.jsonl"
        _write_cases(static_cases_path, [_gap_case()])
        return EvalWorkspace(
            static_cases_path=static_cases_path,
            dynamic_cases_path=dynamic_cases_path,
            runtime_dir=root / "eval-runtime",
            corpus_dir=corpus_dir,
            dynamic_corpus_dir=dynamic_corpus_dir,
            index_dir=root / "index",
            env_map={},
        )

    def test_dynamic_doc_add_remove_and_same_anchor_content_drift(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dynamic_cases_path = root / "eval_cases.dynamic.v1.jsonl"
            expected_ref = EvidenceRef(
                "0. 静音舱预约.md", "预约规则 (1)", "https://example.org/pod"
            )
            stale_ref = EvidenceRef("0. 已删除资料.md", "预约说明", "https://example.org/deleted")
            _write_cases(dynamic_cases_path, [_answer_case("dyn_pod_001", (expected_ref, stale_ref))])
            workspace = self._workspace(root, dynamic_cases_path=dynamic_cases_path)
            dynamic_doc = root / "dynamic-corpus" / "0. 静音舱预约.md"

            cases, _ = workspace.load_merged_cases()
            self.assertEqual([case.case_id for case in cases], ["gap_pod"])

            _write_source(
                dynamic_doc,
                section="预约规则 (1)",
                body="每人每天可预约一次，每次不超过 2 小时。",
            )
            cases, _ = workspace.load_merged_cases()
            self.assertEqual([case.case_id for case in cases], ["dyn_pod_001"])
            self.assertEqual(cases[0].evidence_refs, (expected_ref,))
            grounded = run_deterministic_eval(
                cases,
                corpus_dir=workspace.corpus_dir,
                dynamic_corpus_dir=workspace.dynamic_corpus_dir,
            )
            self.assertTrue(grounded.passed, grounded.validation.errors)

            _write_source(
                dynamic_doc,
                section="预约规则 (1)",
                body="每人每天可预约一次，每次不超过 1 小时。",
            )
            cases, _ = workspace.load_merged_cases()
            self.assertEqual([case.case_id for case in cases], ["gap_pod"])
            gap_report = run_deterministic_eval(
                cases,
                corpus_dir=workspace.corpus_dir,
                dynamic_corpus_dir=workspace.dynamic_corpus_dir,
            )
            self.assertTrue(gap_report.validation.ok, gap_report.validation.errors)
            self.assertTrue(gap_report.validation.corpus_gap_warnings)

            dynamic_doc.unlink()
            cases, _ = workspace.load_merged_cases()
            self.assertEqual([case.case_id for case in cases], ["gap_pod"])

    def test_reviewed_runtime_answer_replaces_gap_and_delete_restores_it(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dynamic_cases_path = root / "dynamic.jsonl"
            _write_cases(dynamic_cases_path, [])
            workspace = self._workspace(root, dynamic_cases_path=dynamic_cases_path)
            dynamic_doc = root / "dynamic-corpus" / "0. 静音舱预约.md"
            _write_source(
                dynamic_doc,
                section="预约规则",
                body="每人每天可预约一次，每次不超过 2 小时。",
            )
            reviewed = _answer_case(
                "custom_pod_001",
                (EvidenceRef("0. 静音舱预约.md", "预约规则", "https://example.org/pod"),),
            )

            workspace.save_custom_case(reviewed)
            cases, custom_ids = workspace.load_merged_cases()
            self.assertEqual([case.case_id for case in cases], ["custom_pod_001"])
            self.assertEqual(custom_ids, frozenset({"custom_pod_001"}))
            self.assertTrue(workspace.delete_custom_case("custom_pod_001"))
            cases, _ = workspace.load_merged_cases()
            self.assertEqual([case.case_id for case in cases], ["gap_pod"])

    def test_retrieval_accepts_any_current_reference_and_reports_grounded_source(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dynamic_cases_path = root / "dynamic.jsonl"
            expected_ref = EvidenceRef(
                "0. 静音舱预约.md", "预约规则", "https://example.org/pod"
            )
            alternate_ref = EvidenceRef(
                "0. 其他预约说明.md", "备用规则", "https://example.org/alternate"
            )
            _write_cases(dynamic_cases_path, [_answer_case("dyn_pod_002", (expected_ref, alternate_ref))])
            workspace = self._workspace(root, dynamic_cases_path=dynamic_cases_path)
            dynamic_doc = root / "dynamic-corpus" / "0. 静音舱预约.md"
            _write_source(
                dynamic_doc,
                section="预约规则",
                body="每人每天可预约一次，每次不超过 2 小时。",
            )
            _write_source(
                root / "corpus" / "0. 其他预约说明.md",
                section="备用规则",
                body="每人每天可预约一次，每次不超过 2 小时。",
                source="https://example.org/alternate",
            )

            cases, _ = workspace.load_merged_cases()
            self.assertEqual(cases[0].case_id, "dyn_pod_002")
            dynamic_doc.unlink()
            cases, _ = workspace.load_merged_cases()
            self.assertEqual(cases[0].case_id, "dyn_pod_002")
            self.assertEqual(cases[0].evidence_refs, (alternate_ref,))
            report = run_retrieval_eval(
                cases,
                index_dir=root / "unused-index",
                env={},
                retriever=_OneHitRetriever(
                    alternate_ref.file_name,
                    alternate_ref.section_title,
                    alternate_ref.source_url,
                ),
            )
            self.assertEqual(report["hit_rate"], 1.0)
            self.assertEqual(report["cases"][0]["matched_citation"], True)
            self.assertEqual(report["cases"][0]["expected_refs"], [alternate_ref.to_dict()])

    def test_reviewed_custom_answer_keeps_grading_synonyms(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dynamic_cases_path = root / "dynamic.jsonl"
            _write_cases(dynamic_cases_path, [])
            workspace = self._workspace(root, dynamic_cases_path=dynamic_cases_path)
            evidence = EvidenceRef(
                "0. 静音舱预约.md", "预约规则 (1)", "https://example.org/pod"
            )
            _write_source(
                root / "dynamic-corpus" / evidence.file_name,
                section=evidence.section_title,
                body="每天开放预约，每次限制两小时。",
            )
            reviewed = replace(
                _answer_case("reviewed_pod_001", (evidence,)),
                must_include_any=(("daily booking is available",), ("two-hour reservation limit",)),
            )

            workspace.save_custom_case(reviewed)
            cases, custom_ids = workspace.load_merged_cases()

            self.assertEqual([case.case_id for case in cases], ["reviewed_pod_001"])
            self.assertEqual(custom_ids, frozenset({"reviewed_pod_001"}))

    def test_cli_defaults_compile_active_supplementary_cases(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            corpus_dir = root / "corpus"
            dynamic_corpus_dir = root / "dynamic-corpus"
            _write_source(
                corpus_dir / "0. 静音舱预约.md",
                section="旧说明",
                body="当前资料尚未列出预约时长。",
                source="https://example.org/old-pod",
            )
            _write_source(
                dynamic_corpus_dir / "0. 静音舱预约.md",
                section="预约规则 (1)",
                body="每人每天可预约一次，每次不超过 2 小时。",
            )
            static_path = root / "static.jsonl"
            dynamic_path = root / "dynamic.jsonl"
            dynamic_answer = _answer_case(
                "dyn_pod_001",
                (EvidenceRef("0. 静音舱预约.md", "预约规则", "https://example.org/pod"),),
            )
            dynamic_guard = EvalCase(
                case_id="dyn_media_001",
                split="dev",
                category="filter_guard",
                intent_group="dynamic_media_guard",
                question="图片附件",
                expected_action="ignore",
                msg_type="image",
                expected_filter_category="unsupported",
            )
            _write_cases(static_path, [_gap_case()])
            _write_cases(dynamic_path, [dynamic_answer, dynamic_guard])
            stdout = StringIO()
            with patch.dict(
                "os.environ",
                {
                    "SUPPORT_EVAL_CASES_PATH": str(static_path),
                    "SUPPORT_EVAL_DYNAMIC_CASES_PATH": str(dynamic_path),
                    "SUPPORT_DYNAMIC_CORPUS_DIR": str(dynamic_corpus_dir),
                },
                clear=True,
            ), redirect_stdout(stdout):
                result = _eval_cli(["--corpus", str(corpus_dir), "--json"])
            report = json.loads(stdout.getvalue())
            self.assertEqual(result, 0)
            self.assertEqual(report["total_cases"], 2)
            self.assertEqual(report["category_counts"], {"answer": 1, "filter_guard": 1})
            self.assertEqual(report["corpus_gap_warnings"], [])

    def test_explicit_cli_dataset_stays_standalone_and_uses_runtime_corpus(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            corpus_dir = root / "corpus"
            dynamic_corpus_dir = root / "dynamic-corpus"
            _write_source(
                dynamic_corpus_dir / "0. 动态资料.md",
                section="预约规则",
                body="预约截止日为每周五。",
                source="https://example.org/dynamic",
            )
            static_case = EvalCase(
                case_id="explicit_001",
                split="dev",
                category="answer",
                intent_group="explicit_dataset",
                question="预约截止日是哪天？",
                expected_action="answer",
                evidence_refs=(
                    EvidenceRef("0. 动态资料.md", "预约规则", "https://example.org/dynamic"),
                ),
                must_include_any=(("每周五",),),
            )
            supplementary_case = EvalCase(
                case_id="explicit_dynamic_001",
                split="dev",
                category="filter_guard",
                intent_group="explicit_supplement",
                question="图片附件",
                expected_action="ignore",
                msg_type="image",
                expected_filter_category="unsupported",
            )
            static_path = root / "custom.jsonl"
            dynamic_path = root / "dynamic.jsonl"
            _write_cases(static_path, [static_case])
            _write_cases(dynamic_path, [supplementary_case])
            stdout = StringIO()
            with patch.dict(
                "os.environ",
                {
                    "SUPPORT_DYNAMIC_CORPUS_DIR": str(dynamic_corpus_dir),
                    "SUPPORT_EVAL_DYNAMIC_CASES_PATH": str(dynamic_path),
                },
                clear=True,
            ), redirect_stdout(stdout):
                result = _eval_cli(["--cases", str(static_path), "--corpus", str(corpus_dir), "--json"])
            report = json.loads(stdout.getvalue())
            self.assertEqual(result, 0)
            self.assertEqual(report["total_cases"], 1)
            self.assertEqual(report["validation_errors"], [])
            self.assertEqual(report["category_counts"], {"answer": 1})


if __name__ == "__main__":
    unittest.main()
