"""Unit tests for EvalWorkspace runtime overlay, sandbox probe, reports, and candidate scan."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from support_backend.db import SupportStore
from support_backend.eval_schema import EvalCase, EvalFixture
from support_backend.eval_workspace import EvalWorkspace

REPO_ROOT = Path(__file__).resolve().parents[1]
CORPUS_DIR = REPO_ROOT / "rag-poc" / "corpus"
V1_CASES = REPO_ROOT / "data" / "eval" / "eval_cases.v1.jsonl"


class TestEvalWorkspace(unittest.TestCase):
    def test_merged_cases_overlay_save_delete_and_deterministic_run(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = EvalWorkspace(
                static_cases_path=V1_CASES,
                runtime_dir=Path(tmp) / "eval_rt",
                corpus_dir=CORPUS_DIR,
                index_dir=REPO_ROOT / "rag-poc" / "index_v2",
                env_map={},
            )
            cases, custom_ids = ws.load_merged_cases(split="all")
            self.assertEqual(len(cases), 60)
            self.assertEqual(custom_ids, frozenset())

            # Save a new custom case
            new_case = EvalCase(
                case_id="custom_eval_001",
                split="dev",
                category="filter_guard",
                intent_group="custom_emergency_fire",
                question="二楼阅览室起火冒烟了！",
                expected_action="emergency",
                expected_filter_category="emergency",
            )
            ws.save_custom_case(new_case)

            cases2, custom_ids2 = ws.load_merged_cases(split="all")
            self.assertEqual(len(cases2), 61)
            self.assertIn("custom_eval_001", custom_ids2)

            # Validation rejects split leakage before writing
            bad_case = EvalCase(
                case_id="custom_bad_leak",
                split="holdout",
                category="filter_guard",
                intent_group="custom_emergency_fire",
                question="着火了救命",
                expected_action="emergency",
            )
            with self.assertRaises(ValueError):
                ws.save_custom_case(bad_case)

            # Deterministic sync run persists report
            report_id, job = ws.run_sync_or_start_job(layer="deterministic", split="all")
            self.assertIsNotNone(report_id)
            self.assertIsNone(job)
            reports = ws.list_reports()
            self.assertEqual(len(reports), 1)
            loaded = ws.load_report(report_id)
            self.assertIsNotNone(loaded)
            self.assertTrue(loaded["passed"])
            self.assertEqual(loaded["total_cases"], 61)

            # Delete custom case
            self.assertTrue(ws.delete_custom_case("custom_eval_001"))
            cases3, custom_ids3 = ws.load_merged_cases(split="all")
            self.assertEqual(len(cases3), 60)
            self.assertEqual(custom_ids3, frozenset())

    def test_sandbox_probe_runs_exact_alias_and_filter_without_network(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = EvalWorkspace(
                static_cases_path=V1_CASES,
                runtime_dir=Path(tmp) / "eval_rt",
                corpus_dir=CORPUS_DIR,
                index_dir=Path(tmp) / "no_index",
                env_map={},
            )
            alias_res = ws.run_sandbox_probe(question="图书续借")
            self.assertEqual(alias_res["filter_category"], "question")
            self.assertEqual(alias_res["stage_path"], "exact_alias")
            self.assertEqual(alias_res["preset_id"], "preset_book_renewal")
            self.assertIn("15 天", alias_res["reply_text"])
            self.assertFalse(alias_res["create_staff_todo"])

            emg_res = ws.run_sandbox_probe(question="我被锁在图书馆里面出不去了！")
            self.assertEqual(emg_res["filter_category"], "emergency")
            self.assertTrue(emg_res["create_staff_todo"])

            ack_res = ws.run_sandbox_probe(
                question="谢谢老师",
                fixture=EvalFixture(
                    kind="active_staff_case",
                    case_status="replied",
                    case_summary="测试工单",
                    recent_messages=({"role": "reader", "content": "问题"},),
                ),
            )
            self.assertEqual(ack_res["filter_category"], "invalid")

    def test_scan_candidates_reads_db_readonly_and_caches(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "prod.db"
            store = SupportStore(db_path, merge_enabled=False)
            store.create_staff_case(
                account_id="acc1",
                reader_id="oSecretOpenId12345678901234",
                summary="我的学号202312345678预约不了静音舱",
                latest_message="我的学号202312345678预约不了静音舱，电话13800138000",
            )
            ws = EvalWorkspace(
                static_cases_path=V1_CASES,
                runtime_dir=Path(tmp) / "eval_rt",
                corpus_dir=CORPUS_DIR,
                index_dir=Path(tmp) / "no_index",
                db_path=db_path,
                env_map={},
            )
            summary = ws.scan_candidates(days=7, limit=20)
            self.assertEqual(summary["exported_count"], 1)
            cached = ws.load_cached_candidates()
            self.assertEqual(len(cached), 1)
            self.assertNotIn("202312345678", cached[0]["question"])
            self.assertNotIn("13800138000", cached[0]["question"])
            self.assertIn("[REDACTED_ID]", cached[0]["question"])
            self.assertIn("[REDACTED_PHONE]", cached[0]["question"])


if __name__ == "__main__":
    unittest.main()
