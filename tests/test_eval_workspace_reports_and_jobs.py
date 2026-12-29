from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from support_backend.eval_schema import EvalCase, serialize_eval_cases_jsonl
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

class TestEvalWorkspaceReportsAndJobs(_TestEvalWorkspaceSupport):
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

if __name__ == "__main__":
    unittest.main()
