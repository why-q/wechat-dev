"""Unit tests for EvalWorkspace runtime overlay, sandbox probe, reports, and candidate scan."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch
from support_backend.db import SupportStore
from support_backend.decision_client import DecisionAnswer
from support_backend.eval_schema import EvalCase, EvalFixture, EvidenceRef
from support_backend.eval_workspace import EvalWorkspace
from support_backend.shared import atomic_write_text

if __package__:
    from tests._eval_workspace_fixtures import (
        CORPUS_DIR,
        REPO_ROOT,
        V1_CASES,
        _TestEvalWorkspaceSupport,
    )
else:
    from _eval_workspace_fixtures import (
        CORPUS_DIR,
        REPO_ROOT,
        V1_CASES,
        _TestEvalWorkspaceSupport,
    )

class TestEvalWorkspace(_TestEvalWorkspaceSupport):
    def test_unified_cases_save_delete_and_deterministic_run(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = EvalWorkspace(
                static_cases_path=V1_CASES,
                runtime_dir=Path(tmp) / "eval_rt",
                corpus_dir=CORPUS_DIR,
                index_dir=REPO_ROOT / "rag-poc" / "index_v2",
                env_map={},
            )
            cases = ws.load_cases(split="all")
            initial_count = len(cases)
            self.assertGreater(initial_count, 0)

            # Save a new case into unified runtime cases.jsonl
            new_case = EvalCase(
                case_id="custom_eval_001",
                split="dev",
                category="filter_guard",
                intent_group="custom_emergency_fire",
                question="二楼阅览室起火冒烟了！",
                expected_action="emergency",
                expected_filter_category="emergency",
            )
            ws.save_case(new_case)

            cases2 = ws.load_cases(split="all")
            self.assertEqual(len(cases2), initial_count + 1)
            self.assertIn("custom_eval_001", {c.case_id for c in cases2})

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
                ws.save_case(bad_case)

            # Deterministic sync run persists report
            report_id, job = ws.run_sync_or_start_job(layer="deterministic", split="all")
            self.assertIsNotNone(report_id)
            self.assertIsNone(job)
            reports = ws.list_reports()
            self.assertEqual(len(reports), 1)
            loaded = ws.load_report(report_id)
            self.assertIsNotNone(loaded)
            self.assertTrue(loaded["passed"])
            self.assertEqual(loaded["total_cases"], initial_count + 1)

            # Delete newly added case
            self.assertTrue(ws.delete_case("custom_eval_001"))
            cases3 = ws.load_cases(split="all")
            self.assertEqual(len(cases3), initial_count)
            self.assertNotIn("custom_eval_001", {c.case_id for c in cases3})

            # Deleting a seeded case persists and does not resurrect
            self.assertTrue(ws.delete_case("eval_001"))
            cases4 = ws.load_cases(split="all")
            self.assertEqual(len(cases4), initial_count - 1)
            self.assertNotIn("eval_001", {c.case_id for c in cases4})

    def test_workspaces_serialize_writes_to_same_case_bank(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            writer = EvalWorkspace(
                static_cases_path=root / "seed.jsonl",
                runtime_dir=root / "eval",
                corpus_dir=CORPUS_DIR,
                index_dir=root / "index",
            )
            original = EvalCase(
                case_id="original", split="dev", category="staff", intent_group="staff_test",
                question="能帮我联系馆员吗？", expected_action="staff",
            )
            writer.save_case(original)
            another = EvalWorkspace(
                static_cases_path=writer.static_cases_path,
                runtime_dir=writer.runtime_dir / ".." / "eval",
                corpus_dir=CORPUS_DIR,
                index_dir=root / "index",
            )
            added = replace(original, case_id="added", question="请人工协助处理。")
            ready_to_write = threading.Event()
            resume_write = threading.Event()
            delete_started = threading.Event()

            def pause_first_write(path, text, **kwargs):
                if '"case_id": "added"' in text and not ready_to_write.is_set():
                    ready_to_write.set()
                    self.assertTrue(resume_write.wait(5))
                return atomic_write_text(path, text, **kwargs)

            def delete_original() -> bool:
                delete_started.set()
                return another.delete_case(original.case_id)

            with (
                patch("support_backend.eval_workspace.atomic_write_text", side_effect=pause_first_write),
                ThreadPoolExecutor(max_workers=2) as pool,
            ):
                saved = pool.submit(writer.save_case, added)
                try:
                    self.assertTrue(ready_to_write.wait(5))
                    deleted = pool.submit(delete_original)
                    self.assertTrue(delete_started.wait(5))
                    wait([deleted], timeout=0.25)
                finally:
                    resume_write.set()
                saved.result(timeout=5)
                self.assertTrue(deleted.result(timeout=5))

            self.assertEqual(writer.load_cases(), [added])

    def test_case_bank_roundtrips_unicode_line_separators(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = EvalWorkspace(
                static_cases_path=root / "seed.jsonl",
                runtime_dir=root / "eval",
                corpus_dir=CORPUS_DIR,
                index_dir=root / "index",
            )
            case = EvalCase(
                case_id="unicode_case",
                split="dev",
                category="staff",
                intent_group="unicode_case",
                question="图书馆无法刷卡\u2028前门\u2029闸机\u0085请帮忙",
                expected_action="staff",
            )
            ws.save_case(case)
            self.assertEqual(ws.load_cases(), [case])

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
            try:
                store.create_staff_case(
                    account_id="acc1",
                    reader_id="oSecretOpenId12345678901234",
                    summary="我的学号202312345678预约不了静音舱",
                    latest_message="我的学号202312345678预约不了静音舱，电话13800138000",
                )
            finally:
                store.close()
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

    def test_candidate_cache_roundtrips_unicode_line_separators(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "support.db"
            question = "图书馆无法刷卡\u2028前门\u2029闸机\u0085请帮忙"
            store = SupportStore(db_path, merge_enabled=False)
            try:
                store.create_staff_case(
                    account_id="account",
                    reader_id="reader",
                    summary="闸机问题",
                    latest_message=question,
                )
            finally:
                store.close()
            ws = EvalWorkspace(
                runtime_dir=root / "eval", corpus_dir=root, index_dir=root / "index", db_path=db_path
            )
            self.assertEqual(ws.scan_candidates()["exported_count"], 1)
            self.assertEqual([rec["question"] for rec in ws.load_cached_candidates()], [question])

    def test_sandbox_probe_active_staff_case_and_clarification_fixtures_close_store(self) -> None:
        class _StubDecisionClient:
            def evaluate(self, *, state, questions, timeout_seconds=None):
                if "case_relation" in questions:
                    return (
                        {
                            "route": DecisionAnswer(choice="staff_action", confidence=0.9),
                            "preset_id": DecisionAnswer(choice="none", confidence=0.9),
                            "case_relation": DecisionAnswer(choice="same_case_followup", confidence=0.92),
                        },
                        15,
                    )
                return (
                    {
                        "route": DecisionAnswer(choice="public_qa", confidence=0.9),
                        "preset_id": DecisionAnswer(choice="preset_book_renewal", confidence=0.95),
                    },
                    12,
                )

        with tempfile.TemporaryDirectory() as tmp:
            ws = EvalWorkspace(
                static_cases_path=V1_CASES,
                runtime_dir=Path(tmp) / "eval_rt",
                corpus_dir=CORPUS_DIR,
                index_dir=Path(tmp) / "no_index",
                env_map={},
            )
            close_calls = 0
            orig_close = SupportStore.close

            def spy_close(self_store: SupportStore) -> None:
                nonlocal close_calls
                close_calls += 1
                orig_close(self_store)

            with patch.object(SupportStore, "close", spy_close):
                # active_staff_case with staff message (used to crash with TypeError: reply_text=)
                res_staff = ws.run_sandbox_probe(
                    question="我换了东海岸馆区还是约不了静音舱",
                    fixture=EvalFixture(
                        kind="active_staff_case",
                        case_status="replied",
                        case_summary="静音舱预约异常",
                        recent_messages=(
                            {"role": "reader", "content": "静音舱预约不了"},
                            {"role": "staff", "content": "请切换东海岸馆区重试"},
                        ),
                    ),
                    decision_client=_StubDecisionClient(),
                )
                self.assertEqual(res_staff["error"], "")
                self.assertEqual(res_staff["stage_path"], "decision_case_followup")

                # active_clarification fixture
                res_clarify = ws.run_sandbox_probe(
                    question="我说的是图书续借",
                    fixture=EvalFixture(
                        kind="active_clarification",
                        original_question="续借",
                        clarify_prompt="请问您咨询图书续借还是研讨室续时？",
                    ),
                    decision_client=_StubDecisionClient(),
                )
                self.assertEqual(res_clarify["error"], "")
                self.assertEqual(res_clarify["stage_path"], "decision_preset")
                self.assertEqual(res_clarify["preset_id"], "preset_book_renewal")

            self.assertEqual(close_calls, 2)

    def test_dynamic_corpus_and_runtime_index_resolution(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            dyn_corpus = tmp_path / "dyn_corpus"
            dyn_corpus.mkdir()
            (dyn_corpus / "0. 静音舱使用指南.md").write_text(
                '---\ntitle: "静音舱使用指南"\nsource: "https://lib.example.edu/pod"\n---\n## 静音舱预约流程\n\n通过空间小程序预约。\n',
                encoding="utf-8",
            )
            static_idx = tmp_path / "static_idx"
            static_idx.mkdir()
            runtime_idx = tmp_path / "runtime_idx"
            runtime_idx.mkdir()

            ws = EvalWorkspace(
                static_cases_path=V1_CASES,
                runtime_dir=tmp_path / "eval_rt",
                corpus_dir=CORPUS_DIR,
                index_dir=static_idx,
                dynamic_corpus_dir=dyn_corpus,
                runtime_index_dir=runtime_idx,
                env_map={},
            )
            # Before runtime_idx has docstore.json -> falls back to static_idx
            self.assertEqual(ws.active_index_dir(), static_idx)
            # Once runtime_idx/docstore.json exists -> switches dynamically to runtime_idx
            (runtime_idx / "docstore.json").write_text("{}", encoding="utf-8")
            self.assertEqual(ws.active_index_dir(), runtime_idx)

            # Custom case referencing dynamic 0.*.md passes validation
            dyn_case = EvalCase(
                case_id="custom_dyn_001",
                split="dev",
                category="answer",
                intent_group="custom_dyn_pod_guide",
                question="静音舱怎么预约流程？",
                expected_action="answer",
                evidence_refs=(
                    EvidenceRef(
                        file_name="0. 静音舱使用指南.md",
                        section_title="静音舱预约流程",
                        source_url="https://lib.example.edu/pod",
                    ),
                ),
            )
            ws.save_case(dyn_case)
            report_id, _ = ws.run_sync_or_start_job(layer="deterministic", split="all")
            loaded = ws.load_report(report_id)
            self.assertIsNotNone(loaded)
            self.assertTrue(loaded["passed"])

    def test_corrupt_report_resilience_and_colliding_report_ids(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = EvalWorkspace(
                static_cases_path=V1_CASES,
                runtime_dir=Path(tmp) / "eval_rt",
                corpus_dir=CORPUS_DIR,
                index_dir=Path(tmp) / "no_index",
                env_map={},
            )
            ws._ensure_dirs()
            # Write one valid older report and one corrupt newer report
            (ws.reports_dir / "20261201-100000-dev-e2e.json").write_text(
                json.dumps({"report_id": "20261201-100000-dev-e2e", "layer": "e2e", "passed": True}),
                encoding="utf-8",
            )
            (ws.reports_dir / "20261201-100005-dev-e2e.json").write_text("{corrupt", encoding="utf-8")

            # Explicit corrupt report_id returns None instead of raising JSONDecodeError
            self.assertIsNone(ws.load_report("20261201-100005-dev-e2e"))
            # Omitting report_id skips corrupt newest file and returns latest valid report
            latest = ws.load_report(None)
            self.assertIsNotNone(latest)
            self.assertEqual(latest["report_id"], "20261201-100000-dev-e2e")

            # Colliding timestamps disambiguate with -2, -3
            fixed_now = datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone(timedelta(hours=8)))
            with patch("support_backend.eval_workspace.datetime") as mock_dt:
                mock_dt.now.return_value = fixed_now
                id1 = ws._save_report_with_meta({"layer": "deterministic", "passed": True}, layer="deterministic", split="dev")
                id2 = ws._save_report_with_meta({"layer": "deterministic", "passed": True}, layer="deterministic", split="dev")
                id3 = ws._save_report_with_meta({"layer": "deterministic", "passed": True}, layer="deterministic", split="dev")
            self.assertEqual(id1, "20261201-120000-dev-deterministic")
            self.assertEqual(id2, "20261201-120000-dev-deterministic-2")
            self.assertEqual(id3, "20261201-120000-dev-deterministic-3")
            self.assertEqual(ws.load_report(id2)["report_id"], id2)

if __name__ == "__main__":
    from test_eval_workspace_reports_and_jobs import TestEvalWorkspaceReportsAndJobs as _TestEvalWorkspaceReportsAndJobs
    from test_eval_workspace_model_and_privacy_guards import TestEvalWorkspaceModelAndPrivacyGuards as _TestEvalWorkspaceModelAndPrivacyGuards
    from test_eval_workspace_job_lifecycle import TestEvalWorkspaceJobLifecycle as _TestEvalWorkspaceJobLifecycle
    unittest.main()
