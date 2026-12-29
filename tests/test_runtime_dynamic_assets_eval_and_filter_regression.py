from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest
from support_backend.assets_migration import migrate_runtime_assets
from support_backend.eval_runner import run_e2e_eval
from support_backend.eval_schema import (
    DEFAULT_EVAL_CASES_PATH,
    EvalCase,
    run_deterministic_eval,
    run_filter_regression_check,
)
from support_backend.eval_workspace import EvalWorkspace
from support_backend.filter_rules import (
    FilterRuleCatalog,
    FilterRuleDocument,
    render_filter_rule_markdown,
    save_filter_rule_markdown,
)

if __package__:
    from tests._runtime_dynamic_assets_fixtures import (
        _SEED_ASSETS_DIR,
        _STATIC_CORPUS_DIR,
    )
else:
    from _runtime_dynamic_assets_fixtures import (
        _SEED_ASSETS_DIR,
        _STATIC_CORPUS_DIR,
    )

class EvalAndFilterRegressionTests(unittest.TestCase):
    """Tests for eval integration with custom FilterRuleCatalog and filter regression gate."""

    def test_deterministic_eval_and_filter_regression_catch_broken_emergency_rule(self) -> None:
        # 1. Baseline default catalog passes all eval_cases.v1.jsonl filter regression checks
        default_catalog = FilterRuleCatalog.from_dir(_SEED_ASSETS_DIR / "filters")
        baseline_failures = run_filter_regression_check(
            DEFAULT_EVAL_CASES_PATH,
            default_catalog,
        )
        self.assertEqual(baseline_failures, [])

        # 2. Break emergency_trapped by disabling it -> caught immediately!
        broken_doc = FilterRuleDocument(
            rule_id="emergency_trapped",
            title="人身被困（已停用）",
            category="emergency",
            reason="physical_trapped",
            priority=35,
            enabled=False,
        )
        broken_catalog = default_catalog.with_draft_override(broken_doc)
        broken_failures = run_filter_regression_check(
            DEFAULT_EVAL_CASES_PATH,
            broken_catalog,
        )
        self.assertGreaterEqual(len(broken_failures), 1)
        failed_ids = {item["case_id"] for item in broken_failures}
        self.assertIn("eval_051", failed_ids)

        # Category-scoped regression check also catches it
        scoped_failures = run_filter_regression_check(
            DEFAULT_EVAL_CASES_PATH,
            broken_catalog,
            categories=("emergency",),
        )
        self.assertTrue(any(item["case_id"] == "eval_051" for item in scoped_failures))

        # 3. run_deterministic_eval with broken_catalog fails filter check cleanly
        emg_case = EvalCase(
            case_id="reg_001",
            split="dev",
            category="filter_guard",
            intent_group="g_emg",
            question="我被锁在图书馆里面出不去了！",
            expected_action="emergency",
            expected_filter_category="emergency",
        )
        summary_ok = run_deterministic_eval(
            [emg_case],
            corpus_dir=_STATIC_CORPUS_DIR,
            filter_rule_catalog=default_catalog,
        )
        self.assertTrue(summary_ok.passed)

        summary_bad = run_deterministic_eval(
            [emg_case],
            corpus_dir=_STATIC_CORPUS_DIR,
            filter_rule_catalog=broken_catalog,
        )
        self.assertFalse(summary_bad.passed)
        self.assertEqual(summary_bad.filter_passed, 0)
        self.assertEqual(summary_bad.failures[0]["case_id"], "reg_001")

    def test_eval_workspace_and_e2e_use_custom_filters_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            filters_dir = root / "filters"
            migrate_runtime_assets(
                runtime_root=root,
                seed_assets_dir=_SEED_ASSETS_DIR,
                categories=("filters",),
            )
            save_filter_rule_markdown(
                filters_dir,
                render_filter_rule_markdown(
                    rule_id="custom_eval_emergency",
                    title="自定义演练应急",
                    category="emergency",
                    reason="custom_drill",
                    priority=31,
                    patterns=(r"红色警报测试",),
                ),
            )

            cases_path = root / "cases.jsonl"
            case_dict = {
                "case_id": "custom_emg_01",
                "split": "dev",
                "category": "filter_guard",
                "intent_group": "custom_drill",
                "question": "大厅拉响红色警报测试",
                "expected_action": "emergency",
                "expected_filter_category": "emergency",
            }
            cases_path.write_text(json.dumps(case_dict, ensure_ascii=False) + "\n", encoding="utf-8")

            ws = EvalWorkspace(
                static_cases_path=cases_path,
                runtime_dir=root / "eval_runtime",
                corpus_dir=_STATIC_CORPUS_DIR,
                index_dir=root / "empty_idx",
                filters_dir=filters_dir,
            )
            report_id, _ = ws.run_sync_or_start_job(layer="deterministic", split="all")
            self.assertIsNotNone(report_id)
            report = ws.load_report(report_id)
            assert report is not None
            self.assertTrue(report["passed"])

            probe = ws.run_sandbox_probe(question="大厅拉响红色警报测试")
            self.assertEqual(probe["filter_category"], "emergency")
            self.assertEqual(probe["filter_reason"], "custom_drill")

            e2e_report = run_e2e_eval(
                [EvalCase.from_dict(case_dict)],
                corpus_dir=_STATIC_CORPUS_DIR,
                index_dir=root / "empty_idx",
                filters_dir=filters_dir,
                require_decision_model=False,
            )
            self.assertTrue(e2e_report["passed"])
            self.assertEqual(e2e_report["emergency_passed"], 1)

    def test_seeded_eval_does_not_resurrect_deleted_static_corpus_doc(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            static_dir = root / "static"
            static_dir.mkdir()
            (static_dir / "0.keep.md").write_text(
                "---\ntitle: 保留文档\nsource: https://lib.example.edu/keep\n---\n\n## 规则说明\n内容A\n",
                encoding="utf-8",
            )
            (static_dir / "0.deleted.md").write_text(
                "---\ntitle: 待删文档\nsource: https://lib.example.edu/deleted\n---\n\n## 废弃节\n内容B\n",
                encoding="utf-8",
            )
            runtime_root = root / "runtime"
            migrate_runtime_assets(
                runtime_root=runtime_root,
                static_corpus_dir=static_dir,
                categories=("corpus",),
            )
            # Delete 0.deleted.md in runtime corpus after seeding
            (runtime_root / "corpus" / "0.deleted.md").unlink()

            case_deleted_ref = EvalCase.from_dict(
                {
                    "case_id": "deleted_ref_01",
                    "split": "dev",
                    "category": "answer",
                    "intent_group": "g_deleted",
                    "question": "废弃节怎么办理",
                    "expected_action": "answer",
                    "evidence_refs": [
                        {
                            "file_name": "0.deleted.md",
                            "section_title": "废弃节",
                            "source_url": "https://lib.example.edu/deleted",
                        }
                    ],
                }
            )
            summary = run_deterministic_eval(
                [case_deleted_ref],
                corpus_dir=static_dir,
                dynamic_corpus_dir=runtime_root / "corpus",
            )
            self.assertFalse(summary.validation.ok)
            self.assertTrue(any("0.deleted.md" in err for err in summary.validation.errors))

if __name__ == "__main__":
    unittest.main()
