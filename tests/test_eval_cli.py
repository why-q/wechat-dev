from concurrent.futures import ThreadPoolExecutor
from contextlib import chdir, redirect_stderr, redirect_stdout
from datetime import datetime, timezone
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
import unittest
from unittest.mock import patch

from support_backend import __main__ as cli
from support_backend import eval_runner, eval_workspace
from support_backend.eval_schema import EvalCase, serialize_eval_cases_jsonl


class TestEvalCLI(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(chdir(self.root))
        self.stdout = self.enterContext(redirect_stdout(io.StringIO()))
        cases = self.root / "cases.jsonl"
        cases.touch()
        self.args = ["eval", "--cases", str(cases)]
        self.workspace = eval_workspace.EvalWorkspace(
            runtime_dir=self.root / "data/eval",
            corpus_dir=self.root / "corpus",
            index_dir=self.root / "index",
        )
        self.enterContext(patch.object(cli, "load_env_map", return_value={}))
        clock = self.enterContext(patch.object(cli, "datetime"))
        clock.now.return_value = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)

    def test_eval_limits_reject_over_limit_before_reading_cases(self) -> None:
        missing_cases = self.root / "missing.jsonl"
        out = self.root / "existing-report.json"
        out.write_text('{"previous": true}', encoding="utf-8")
        for layer, flag, value, maximum in (
            ("e2e", "--concurrency", "5", 4),
            ("e2e", "--retry-errors", "3", 2),
            ("retrieval", "--retry-errors", "3", 2),
        ):
            with self.subTest(layer=layer, flag=flag):
                with redirect_stderr(io.StringIO()) as stderr, self.assertRaises(SystemExit) as error:
                    cli.main([
                        "eval", "--layer", layer, "--cases", str(missing_cases),
                        "--out", str(out), flag, value,
                    ])
                self.assertEqual(error.exception.code, 2)
                self.assertIn(f"{flag} must be <= {maximum}", stderr.getvalue())
                self.assertEqual(out.read_text(encoding="utf-8"), '{"previous": true}')

    def test_eval_limits_accept_inclusive_maxima(self) -> None:
        cases_path = self.root / "cases.jsonl"
        cases_path.write_text(serialize_eval_cases_jsonl([
            EvalCase(
                case_id="emergency", split="dev", category="filter_guard",
                intent_group="emergency_fire", question="图书馆起火了！",
                expected_action="emergency",
            ),
        ]), encoding="utf-8")
        out = self.root / "report.json"
        self.assertEqual(cli.main([
            *self.args, "--layer", "e2e", "--concurrency", "4", "--retry-errors", "2",
            "--out", str(out), "--json",
        ]), 0)
        report = json.loads(out.read_text(encoding="utf-8"))
        self.assertEqual(report["concurrency"], 4)
        self.assertEqual(report["cases"][0]["status"], "pass")

    def test_model_layers_reject_intent_leakage_before_overwriting_report(self) -> None:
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
        cases_path = self.root / "cases.jsonl"
        report_path = self.root / "report.json"
        for layer in ("retrieval", "e2e"):
            with self.subTest(layer=layer):
                argv = [*self.args, "--layer", layer, "--split", "holdout", "--out", str(report_path)]
                cases_path.write_text(serialize_eval_cases_jsonl(cases[1:]), encoding="utf-8")
                with patch.object(cli, f"run_{layer}_eval", return_value={"layer": layer, "passed": True}) as run:
                    self.assertEqual(cli.main(argv), 0)
                    self.assertEqual(run.call_args.args[0], cases[1:])
                    valid_report = report_path.read_bytes()
                    run.reset_mock()
                    bank = serialize_eval_cases_jsonl(cases)
                    cases_path.write_text(bank, encoding="utf-8")
                    with redirect_stderr(io.StringIO()) as stderr, self.assertRaises(SystemExit) as error:
                        cli.main(argv)
                    self.assertEqual(error.exception.code, 2)
                    self.assertIn("intent_group 'emergency_shared' leaks across splits", stderr.getvalue())
                    run.assert_not_called()
                self.assertEqual(report_path.read_bytes(), valid_report)
                self.assertEqual(cases_path.read_text(encoding="utf-8"), bank)

    def test_concurrent_default_reports_survive_same_second(self) -> None:
        for layer in ("retrieval", "e2e"):
            with self.subTest(layer=layer):
                barrier = Barrier(2)
                reports = iter([
                    {"layer": layer, "passed": True},
                    {"layer": layer, "passed": False},
                ])

                def evaluate(*args, **kwargs):
                    report = next(reports)
                    barrier.wait(timeout=5)
                    return report

                argv = [*self.args, "--layer", layer, "--split", "dev"]
                with (
                    patch.object(cli, f"run_{layer}_eval", side_effect=evaluate),
                    ThreadPoolExecutor(max_workers=2) as pool,
                ):
                    codes = list(pool.map(cli.main, [argv, argv]))

                base_id = f"20261201-120000-dev-{layer}"
                rows = [row for row in self.workspace.list_reports() if row["layer"] == layer]
                self.assertEqual([row["report_id"] for row in rows], [f"{base_id}-2", base_id])
                self.assertCountEqual([row["passed"] for row in rows], [True, False])
                self.assertCountEqual(codes, [0, 1])
                for row in rows:
                    self.assertIn(
                        f"Report saved: data/eval/reports/{row['report_id']}.json",
                        self.stdout.getvalue(),
                    )

    def test_cli_and_workspace_preserve_reports_with_same_timestamp(self) -> None:
        barrier = Barrier(2)
        write_report = eval_runner.write_eval_report

        def write_together(report, path):
            barrier.wait(timeout=5)
            return write_report(report, path)

        argv = [*self.args, "--layer", "retrieval", "--split", "dev", "--json"]
        cli_report = {"layer": "retrieval", "passed": True}
        workspace_report = {"layer": "retrieval", "passed": False}
        with (
            patch.object(eval_workspace, "datetime") as workspace_clock,
            patch.object(cli, "run_retrieval_eval", return_value=cli_report),
            patch.object(eval_runner, "write_eval_report", side_effect=write_together),
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            workspace_clock.now.return_value = cli.datetime.now.return_value
            cli_run = pool.submit(cli.main, argv)
            workspace_run = pool.submit(
                self.workspace._save_report_with_meta, workspace_report, layer="retrieval", split="dev"
            )
            self.assertEqual(cli_run.result(), 0)
            workspace_id = workspace_run.result()

        base_id = "20261201-120000-dev-retrieval"
        rows = self.workspace.list_reports()
        self.assertEqual([row["report_id"] for row in rows], [f"{base_id}-2", base_id])
        self.assertCountEqual([row["passed"] for row in rows], [True, False])
        self.assertEqual(self.workspace.load_report(workspace_id), {
            "layer": "retrieval",
            "passed": False,
            "report_id": workspace_id,
            "split": "dev",
            "created_at_utc8": "2026-12-01 12:00:00",
        })

    def test_failed_default_write_leaves_name_available(self) -> None:
        argv = [*self.args, "--layer", "retrieval", "--json"]
        with patch.object(cli, "run_retrieval_eval", return_value={"layer": "retrieval", "passed": True}):
            with patch.object(cli, "write_eval_report", side_effect=OSError("write failed")):
                with self.assertRaisesRegex(OSError, "write failed"):
                    cli.main(argv)
            self.assertEqual(self.workspace.list_reports(), [])
            self.assertEqual(cli.main(argv), 0)

        self.assertEqual(
            [row["report_id"] for row in self.workspace.list_reports()],
            ["20261201-120000-all-retrieval"],
        )

    def test_explicit_output_replaces_only_the_requested_path(self) -> None:
        out = self.root / "custom/report.json"
        out.parent.mkdir()
        out.write_text('{"old": true}', encoding="utf-8")
        report = {"layer": "retrieval", "passed": True}
        with patch.object(cli, "run_retrieval_eval", return_value=report):
            code = cli.main([*self.args, "--layer", "retrieval", "--out", str(out), "--json"])
        self.assertEqual(code, 0)
        expected = {"layer": "retrieval", "passed": True, "split": "all"}
        self.assertEqual(json.loads(out.read_text(encoding="utf-8")), expected)
        self.assertEqual(json.loads(self.stdout.getvalue()), expected)
        self.assertEqual(self.workspace.list_reports(), [])
