from __future__ import annotations

from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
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

class TestEvalWorkspaceJobLifecycle(_TestEvalWorkspaceSupport):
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
