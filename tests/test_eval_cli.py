from concurrent.futures import ThreadPoolExecutor
from contextlib import chdir, redirect_stdout
from datetime import datetime, timezone
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
import unittest
from unittest.mock import patch

from support_backend import __main__ as cli
from support_backend.eval_workspace import EvalWorkspace


class TestEvalCLI(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(chdir(self.root))
        self.stdout = self.enterContext(redirect_stdout(io.StringIO()))
        cases = self.root / "cases.jsonl"
        cases.touch()
        self.args = ["eval", "--cases", str(cases)]
        self.workspace = EvalWorkspace(
            runtime_dir=self.root / "data/eval",
            corpus_dir=self.root / "corpus",
            index_dir=self.root / "index",
        )
        self.enterContext(patch.object(cli, "load_env_map", return_value={}))
        clock = self.enterContext(patch.object(cli, "datetime"))
        clock.now.return_value = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)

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
