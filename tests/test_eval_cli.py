from concurrent.futures import ThreadPoolExecutor
from contextlib import chdir, redirect_stderr, redirect_stdout
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
import unittest
from unittest.mock import patch

from support_backend import __main__ as cli
from support_backend import eval_runner, eval_workspace, llm_client
from support_backend.eval_schema import EvidenceRef, EvalCase, serialize_eval_cases_jsonl
from support_backend.knowledge import build_tier2_index
from support_backend.model_config import ModelRegistry
from support_backend.shared import load_env_map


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

    def test_model_layers_use_configured_models(self) -> None:
        corpus_dir = self.root / "corpus"
        corpus_dir.mkdir()
        filename = "0. 借阅须知.md"
        (corpus_dir / filename).write_text(
            "---\ntitle: 借阅须知\nsource: https://example.org/borrowing\n---\n\n"
            "## 借阅期限\n\n普通图书的借阅期限为30天。\n",
            encoding="utf-8",
        )
        (self.root / "cases.jsonl").write_text(serialize_eval_cases_jsonl([
            EvalCase(
                case_id="borrowing", split="dev", category="answer",
                intent_group="borrowing_period", question="请问借出的图书多久必须归还？",
                expected_action="answer",
                evidence_refs=(EvidenceRef(filename, "借阅期限"),),
                must_include_any=(("30天",),),
            ),
        ]), encoding="utf-8")
        env_config, explicit_config = (self.root / f"{name}.json" for name in ("env", "explicit"))
        slots = (
            ("rag_embedding", "embedding"),
            ("tier1_decision", "decision"),
            ("tier2_rag_chat", "chat"),
        )
        for config in (env_config, explicit_config):
            config.write_text(json.dumps({
                "providers": [{"id": "test", "base_url": "https://example.org/v1", "api_key": "test-key"}],
                "models": [
                    {"id": slot, "provider_id": "test", "model_name": f"{config.stem}-{capability}",
                     "capabilities": [capability]}
                    for slot, capability in slots
                ],
                "slots": {slot: {"primary": slot} for slot, _ in slots},
            }), encoding="utf-8")
        dotenv = self.root / "eval.env"
        dotenv.write_text(f"SUPPORT_MODELS_CONFIG_PATH={env_config}\n", encoding="utf-8")
        out = self.root / "report.json"
        index_dir = self.root / "index"
        calls = []

        def embed(resolved, texts, **kwargs):
            calls.append(resolved.model.model_name)
            return [[1.0, 0.0] for _ in texts]

        def chat(resolved, messages, **kwargs):
            calls.append(resolved.model.model_name)
            if resolved.id == "tier1_decision":
                return json.dumps({
                    "route": {"choice": "public_qa", "confidence": 0.95},
                    "preset_id": {"choice": "none", "confidence": 0.95},
                    "campus": {"choice": "none", "confidence": 0.95},
                })
            return json.dumps({"outcome": "answered", "source_index": 1, "answer": "借阅期限为30天。"})

        with (
            patch.dict(os.environ, {"RAG_NLTK_DATA_DIR": str(self.root / "nltk")}, clear=True),
            patch.object(cli, "load_env_map", load_env_map),
            patch.object(llm_client, "_default_openai_embedding_caller", side_effect=embed),
            patch.object(llm_client, "_default_openai_chat_caller", side_effect=chat),
            redirect_stderr(io.StringIO()),
        ):
            router = llm_client.UnifiedModelRouter(ModelRegistry(env_config, env={}))
            build_tier2_index(corpus_dir=corpus_dir, index_dir=index_dir, env={}, model_router=router)
            argv = [*self.args, "--corpus", str(corpus_dir), "--index-dir", str(index_dir), "--out", str(out)]
            for layer, env, flags, roles, stage in (
                ("retrieval", {"SUPPORT_MODELS_CONFIG_PATH": str(env_config)},
                 [], ["embedding"], "retrieval_hit@1"),
                ("e2e", {}, ["--env-file", str(dotenv)],
                 ["decision", "embedding", "chat"], "tier2_short"),
            ):
                for config in (env_config, explicit_config):
                    with self.subTest(layer=layer, config=config.stem), patch.dict(os.environ, env):
                        calls.clear()
                        override = ["--models-config", str(config)] if config == explicit_config else []
                        self.assertEqual(cli.main([*argv, "--layer", layer, *flags, *override]), 0)
                        report = json.loads(out.read_text(encoding="utf-8"))
                        self.assertEqual(report["cases"][0]["stage_path"], stage)
                        self.assertEqual(report["cases"][0]["status"], "pass")
                        self.assertEqual(calls, [f"{config.stem}-{role}" for role in roles])

    def test_model_layers_report_config_errors_without_replacing_report(self) -> None:
        out = self.root / "report.json"
        for filename, contents, reason in (
            ("missing.json", None, "file not found"),
            ("invalid-json.json", b"{", "Expecting property name"),
            ("invalid-config.json", b'{"providers": {}}', "providers 字段必须为数组"),
        ):
            config = self.root / filename
            if contents is not None:
                config.write_bytes(contents)
            for layer, env, flags in (
                ("retrieval", {"SUPPORT_MODELS_CONFIG_PATH": str(config)}, []),
                ("e2e", {}, ["--models-config", str(config)]),
            ):
                with self.subTest(layer=layer, filename=filename):
                    out.write_text('{"previous": true}', encoding="utf-8")
                    with (
                        patch.object(cli, "load_env_map", return_value=env),
                        redirect_stderr(io.StringIO()) as stderr,
                        self.assertRaises(SystemExit) as error,
                    ):
                        cli.main([*self.args, "--layer", layer, "--out", str(out), *flags])
                    self.assertEqual(error.exception.code, 2)
                    self.assertIn(str(config), stderr.getvalue())
                    self.assertIn(reason, stderr.getvalue())
                    self.assertEqual(out.read_text(encoding="utf-8"), '{"previous": true}')

    def test_deterministic_ignores_model_paths(self) -> None:
        (self.root / "cases.jsonl").write_text(serialize_eval_cases_jsonl([
            EvalCase(
                case_id="emergency", split="dev", category="filter_guard",
                intent_group="emergency_fire", question="图书馆起火了！",
                expected_action="emergency",
            ),
        ]), encoding="utf-8")
        missing = self.root / "missing.json"
        with patch.dict(os.environ, {"SUPPORT_MODELS_CONFIG_PATH": str(missing)}, clear=True):
            self.assertEqual(cli.main([
                *self.args, "--layer", "deterministic", "--models-config", str(missing), "--json",
            ]), 0)
        self.assertTrue(json.loads(self.stdout.getvalue())["passed"])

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
