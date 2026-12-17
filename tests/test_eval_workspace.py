"""Unit tests for EvalWorkspace runtime overlay, sandbox probe, reports, and candidate scan."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from support_backend.db import SupportStore
from support_backend.decision_client import DecisionAnswer
from support_backend.eval_schema import (
    DEFAULT_EVAL_CASES_PATH,
    EvalCase,
    EvalFixture,
    EvidenceRef,
    serialize_eval_cases_jsonl,
)
from support_backend.eval_workspace import EvalWorkspace
from support_backend.shared import atomic_write_text

REPO_ROOT = Path(__file__).resolve().parents[1]
CORPUS_DIR = REPO_ROOT / "rag-poc" / "corpus"
V1_CASES = DEFAULT_EVAL_CASES_PATH


class TestEvalWorkspace(unittest.TestCase):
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

    def test_eval_limits_preserve_workspace_clamping(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = EvalWorkspace(
                static_cases_path=root / "seed.jsonl", runtime_dir=root,
                corpus_dir=root, index_dir=root / "index", env_map={},
            )
            ws.save_case(EvalCase(
                case_id="emergency", split="dev", category="filter_guard",
                intent_group="emergency_fire", question="图书馆起火了！",
                expected_action="emergency",
            ))
            for layer in ("e2e", "retrieval"):
                with self.subTest(layer=layer), patch(
                    f"support_backend.eval_workspace.run_{layer}_eval",
                    return_value={"layer": layer, "passed": True},
                ) as run:
                    _, started = ws.run_sync_or_start_job(
                        layer=layer, concurrency=100, retry_errors=100,
                    )
                    for _ in range(100):
                        snapshot = ws.get_job_status_snapshot()
                        if not snapshot["running"]:
                            break
                        time.sleep(0.01)
                    self.assertFalse(snapshot["running"])
                    report = ws.load_report(snapshot["latest_report_id"])
                    self.assertEqual(report["job_id"], started["job_id"])
                    self.assertEqual(run.call_args.kwargs["retry_errors"], 2)
                    if layer == "e2e":
                        self.assertEqual(run.call_args.kwargs["concurrency"], 4)
                    else:
                        self.assertNotIn("concurrency", run.call_args.kwargs)

    def test_model_jobs_fail_on_intent_leakage_across_splits(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = EvalWorkspace(runtime_dir=root, corpus_dir=root, index_dir=root / "index", env_map={})
            cases = [
                EvalCase(
                    case_id=f"emergency_{split}",
                    split=split,
                    category="filter_guard",
                    intent_group="emergency_shared",
                    question="图书馆起火了！",
                    expected_action="emergency",
                )
                for split in ("dev", "holdout")
            ]
            ws.cases_path.write_text(serialize_eval_cases_jsonl(cases[1:]), encoding="utf-8")
            prior_id, _ = ws.run_sync_or_start_job(layer="deterministic", split="holdout")
            prior_report = ws.load_report(prior_id)
            self.assertTrue(prior_report["passed"])
            bank = serialize_eval_cases_jsonl(cases)
            ws.cases_path.write_text(bank, encoding="utf-8")

            for layer in ("retrieval", "e2e"):
                with self.subTest(layer=layer), patch(
                    f"support_backend.eval_workspace.run_{layer}_eval",
                    return_value={"layer": layer, "passed": True},
                ) as run:
                    _, started = ws.run_sync_or_start_job(layer=layer, split="holdout")
                    self.assertIsNotNone(started)
                    for _ in range(100):
                        snapshot = ws.get_job_status_snapshot()
                        if not snapshot["running"]:
                            break
                        time.sleep(0.01)
                    self.assertIsNotNone(snapshot["job"])
                    self.assertEqual(snapshot["job"]["status"], "failed")
                    self.assertIn("intent_group 'emergency_shared' leaks across splits", snapshot["job"]["error"])
                    run.assert_not_called()
                    self.assertEqual(snapshot["latest_report_id"], prior_id)
                    self.assertEqual(ws.load_report(prior_id), prior_report)
                    self.assertEqual([report["report_id"] for report in ws.list_reports()], [prior_id])
                    self.assertEqual(ws.cases_path.read_text(encoding="utf-8"), bank)

    def test_job_checkpoint_survives_graceful_and_hard_process_exit(self) -> None:
        script = r'''
import os
import sys
import threading
from pathlib import Path
from unittest.mock import patch
from support_backend import eval_workspace as module
from support_backend.eval_workspace import EvalWorkspace
runtime = Path(sys.argv[1])
mode = sys.argv[2]
ws = EvalWorkspace(runtime_dir=runtime, corpus_dir=runtime, index_dir=runtime, env_map={})
ws.load_cases = lambda: []
ready = threading.Event()
def run_eval(cases, *, on_progress, **kwargs):
    on_progress({"completed": 3, "total": 10, "passed": 2, "failed": 1,
                 "current_case_id": "secret-case", "current_question": "private question",
                 "last_stage_path": "private/stage"})
    with (runtime / "calls").open("a", encoding="utf-8") as calls:
        calls.write("called\n")
        calls.flush()
        os.fsync(calls.fileno())
    if mode == "report":
        return {"layer": "retrieval", "passed": True}
    if mode == "hard":
        os._exit(71)
    ready.set()
    threading.Event().wait()
original_write = module.write_eval_report
def exit_after_report(report, path):
    original_write(report, path)
    os._exit(72)
with patch("support_backend.eval_workspace.validated_eval_cases_for_split", return_value=[]), \
     patch("support_backend.eval_workspace.run_retrieval_eval", side_effect=run_eval):
    if mode == "report":
        with patch("support_backend.eval_workspace.write_eval_report", side_effect=exit_after_report):
            ws.run_sync_or_start_job(layer="retrieval", split="dev")
    else:
        ws.run_sync_or_start_job(layer="retrieval", split="dev")
        if not ready.wait(5):
            raise RuntimeError("worker did not reach checkpoint")
        sys.exit(0)
'''
        with tempfile.TemporaryDirectory() as tmp:
            for mode, expected_code in (("graceful", 0), ("hard", 71)):
                with self.subTest(mode=mode):
                    runtime = Path(tmp) / mode
                    result = subprocess.run(
                        [sys.executable, "-c", script, str(runtime), mode],
                        capture_output=True,
                        text=True,
                        timeout=15,
                    )
                    self.assertEqual(result.returncode, expected_code, result.stderr)
                    reopened = EvalWorkspace(
                        runtime_dir=runtime, corpus_dir=runtime, index_dir=runtime, env_map={},
                    )
                    job = reopened.get_running_job()
                    self.assertTrue(job["interrupted"])
                    self.assertEqual(job["status"], "failed")
                    self.assertEqual(job["completed"], 3)
                    self.assertEqual(job["total_cases"], 10)
                    checkpoint = (runtime / ".job.json").read_text(encoding="utf-8")
                    self.assertNotIn("secret-case", checkpoint)
                    self.assertNotIn("private question", checkpoint)
                    self.assertNotIn("private/stage", checkpoint)
                    self.assertEqual((runtime / "calls").read_text(encoding="utf-8").splitlines(), ["called"])
                    with patch("support_backend.eval_workspace.run_retrieval_eval") as rerun:
                        self.assertTrue(reopened.get_job_status_snapshot()["job"]["interrupted"])
                        rerun.assert_not_called()

    def test_report_committed_before_exit_is_not_recovered_as_interrupted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            runtime = Path(tmp) / "eval_rt"
            script = r'''
import os
import sys
import threading
from pathlib import Path
from unittest.mock import patch
from support_backend import eval_workspace as module
from support_backend.eval_workspace import EvalWorkspace
runtime = Path(sys.argv[1])
ws = EvalWorkspace(runtime_dir=runtime, corpus_dir=runtime, index_dir=runtime, env_map={})
ws.load_cases = lambda: []
def run_eval(cases, *, on_progress, **kwargs):
    on_progress({"completed": 10, "total": 10, "passed": 10})
    return {"layer": "retrieval", "passed": True}
original_write = module.write_eval_report
def exit_after_report(report, path):
    original_write(report, path)
    os._exit(72)
original_start = threading.Thread.start
started_threads = []
def capture_start(thread):
    original_start(thread)
    started_threads.append(thread)
with patch.object(threading.Thread, "start", capture_start), \
     patch("support_backend.eval_workspace.validated_eval_cases_for_split", return_value=[]), \
     patch("support_backend.eval_workspace.run_retrieval_eval", side_effect=run_eval), \
     patch("support_backend.eval_workspace.write_eval_report", side_effect=exit_after_report):
    ws.run_sync_or_start_job(layer="retrieval", split="dev")
    started_threads[0].join()
'''
            result = subprocess.run(
                [sys.executable, "-c", script, str(runtime)],
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(result.returncode, 72, result.stderr)
            reopened = EvalWorkspace(
                runtime_dir=runtime, corpus_dir=runtime, index_dir=runtime, env_map={},
            )
            self.assertIsNone(reopened.get_running_job())
            self.assertEqual(len(reopened.list_reports()), 1)
            self.assertFalse((runtime / ".job.json").exists())

    def test_error_redaction_and_thread_start_failure_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = EvalWorkspace(
                static_cases_path=V1_CASES,
                runtime_dir=Path(tmp) / "eval_rt",
                corpus_dir=CORPUS_DIR,
                index_dir=Path(tmp) / "no_index",
                env_map={},
            )
            # Unexpected exception in sandbox is redacted to safe tag (no secret leaked)
            with patch("support_backend.eval_workspace.PresetCatalog.from_corpus_dirs", side_effect=RuntimeError("db_secret=xyz999")):
                res = ws.run_sandbox_probe(question="借书规则是什么")
            self.assertEqual(res["error"], "RuntimeError")
            self.assertNotIn("xyz999", res["error"])

            # ValueError keeps explicit message
            with patch("support_backend.eval_workspace.PresetCatalog.from_corpus_dirs", side_effect=ValueError("invalid fixture input")):
                res_val = ws.run_sandbox_probe(question="借书规则是什么")
            self.assertEqual(res_val["error"], "invalid fixture input")

            # Background job failure redacts unexpected exception message
            with patch(
                "support_backend.eval_workspace.run_retrieval_eval",
                side_effect=RuntimeError("Bearer sk-top-secret-key"),
            ):
                ws.run_sync_or_start_job(layer="retrieval", split="dev")
                for _ in range(50):
                    job = ws.get_running_job()
                    if job is not None and job.get("status") == "failed":
                        break
                    time.sleep(0.02)
            job = ws.get_running_job()
            self.assertIsNotNone(job)
            self.assertEqual(job["status"], "failed")
            self.assertEqual(job["error"], "RuntimeError")
            self.assertNotIn("sk-top-secret-key", job["error"])

            # Thread.start() raising resets _running_job to None
            with patch.object(threading.Thread, "start", side_effect=RuntimeError("cannot spawn thread")):
                with self.assertRaises(RuntimeError):
                    ws.run_sync_or_start_job(layer="retrieval", split="dev")
            self.assertIsNone(ws.get_running_job())

    def test_save_report_prunes_oldest_files_beyond_max_reports(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws_default = EvalWorkspace(
                static_cases_path=V1_CASES,
                runtime_dir=Path(tmp) / "eval_default",
                corpus_dir=CORPUS_DIR,
                index_dir=Path(tmp) / "no_index",
                env_map={},
            )
            self.assertEqual(ws_default.max_reports, 100)

            ws = EvalWorkspace(
                static_cases_path=V1_CASES,
                runtime_dir=Path(tmp) / "eval_prune",
                corpus_dir=CORPUS_DIR,
                index_dir=Path(tmp) / "no_index",
                env_map={},
                max_reports=3,
            )
            tz = timezone(timedelta(hours=8))
            saved_ids: list[str] = []
            for idx in range(5):
                fake_now = datetime(2026, 12, 1, 10, 0, idx, tzinfo=tz)
                with patch("support_backend.eval_workspace.datetime") as mock_dt:
                    mock_dt.now.return_value = fake_now
                    rid = ws._save_report_with_meta(
                        {"layer": "deterministic", "passed": True, "seq": idx},
                        layer="deterministic",
                        split="dev",
                    )
                saved_ids.append(rid)

            remaining_stems = sorted(p.stem for p in ws.reports_dir.glob("*.json"))
            self.assertEqual(remaining_stems, saved_ids[-3:])
            self.assertIsNone(ws.load_report(saved_ids[0]))
            self.assertIsNone(ws.load_report(saved_ids[1]))
            self.assertEqual(ws.load_report(saved_ids[-1])["seq"], 4)

            # Same-second burst exceeding max_reports keeps newest reports without deleting freshly written one.
            burst_now = datetime(2026, 12, 1, 11, 0, 0, tzinfo=tz)
            burst_ids: list[str] = []
            with patch("support_backend.eval_workspace.datetime") as mock_dt:
                mock_dt.now.return_value = burst_now
                for idx in range(5):
                    burst_ids.append(
                        ws._save_report_with_meta(
                            {"layer": "deterministic", "passed": True, "burst": idx},
                            layer="deterministic",
                            split="dev",
                        )
                    )
            remaining_burst = [item["report_id"] for item in ws.list_reports(limit=10)]
            self.assertEqual(remaining_burst, list(reversed(burst_ids[-3:])))
            self.assertEqual(ws.load_report(burst_ids[-1])["burst"], 4)

            # OSError during unlink is silently ignored.
            next_now = datetime(2026, 12, 1, 12, 0, 0, tzinfo=tz)
            with (
                patch("support_backend.eval_workspace.datetime") as mock_dt,
                patch.object(Path, "unlink", side_effect=OSError("permission denied")),
            ):
                mock_dt.now.return_value = next_now
                final_id = ws._save_report_with_meta(
                    {"layer": "deterministic", "passed": True},
                    layer="deterministic",
                    split="dev",
                )
            self.assertIsNotNone(ws.load_report(final_id))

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

    def test_deterministic_blocks_while_running_and_clears_stale_failed_job(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = EvalWorkspace(
                static_cases_path=V1_CASES,
                runtime_dir=Path(tmp) / "eval_rt",
                corpus_dir=CORPUS_DIR,
                index_dir=Path(tmp) / "no_index",
                env_map={},
            )
            entered = threading.Event()
            release = threading.Event()

            def blocking_fail_retrieval(*args, **kwargs):
                entered.set()
                release.wait(timeout=5.0)
                raise RuntimeError("transient retrieval failure")

            with patch("support_backend.eval_workspace.run_retrieval_eval", side_effect=blocking_fail_retrieval):
                ws.run_sync_or_start_job(layer="retrieval", split="dev")
                self.assertTrue(entered.wait(timeout=5.0))

                # While retrieval is running, deterministic must refuse concurrently.
                with self.assertRaises(RuntimeError) as ctx:
                    ws.run_sync_or_start_job(layer="deterministic", split="dev")
                self.assertIn("已有评测任务正在运行", str(ctx.exception))

                release.set()
                for _ in range(100):
                    job = ws.get_running_job()
                    if job is not None and job.get("status") == "failed":
                        break
                    time.sleep(0.02)

            failed_job = ws.get_running_job()
            self.assertIsNotNone(failed_job)
            self.assertEqual(failed_job["status"], "failed")

            # Running deterministic after failure succeeds and clears stale failed banner.
            report_id, job_info = ws.run_sync_or_start_job(layer="deterministic", split="dev")
            self.assertIsNotNone(report_id)
            self.assertIsNone(job_info)
            self.assertIsNone(ws.get_running_job())
            snap = ws.get_job_status_snapshot()
            self.assertFalse(snap["running"])
            self.assertIsNone(snap["job"])
            self.assertEqual(snap["latest_report_id"], report_id)

    def test_worker_base_exception_marks_job_failed_instead_of_stuck_running(self) -> None:
        import asyncio

        with tempfile.TemporaryDirectory() as tmp:
            ws = EvalWorkspace(
                static_cases_path=V1_CASES,
                runtime_dir=Path(tmp) / "eval_rt",
                corpus_dir=CORPUS_DIR,
                index_dir=Path(tmp) / "no_index",
                env_map={},
            )
            with patch(
                "support_backend.eval_workspace.run_retrieval_eval",
                side_effect=asyncio.CancelledError("worker cancelled"),
            ):
                _, started_job = ws.run_sync_or_start_job(layer="retrieval", split="dev")
                self.assertIsNotNone(started_job)
                for _ in range(100):
                    cur = ws.get_running_job()
                    if cur is None or cur.get("status") != "running":
                        break
                    time.sleep(0.02)

            final_job = ws.get_running_job()
            self.assertIsNotNone(final_job)
            self.assertEqual(final_job["status"], "failed")
            self.assertEqual(final_job["error"], "评测后台任务异常中断")
            self.assertFalse(ws.get_job_status_snapshot()["running"])

            # Workspace is not stranded: subsequent deterministic run succeeds and clears failed job.
            report_id, _ = ws.run_sync_or_start_job(layer="deterministic", split="dev")
            self.assertIsNotNone(report_id)
            self.assertIsNone(ws.get_running_job())


if __name__ == "__main__":
    unittest.main()
