"""Regression and integration tests for the unified single-source evaluation case bank."""

from __future__ import annotations

import base64
from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.parse import urlencode
import zipfile

from fastapi import FastAPI
from fastapi.testclient import TestClient

from support_backend.__main__ import main as cli_main
from support_backend.asset_restore import pending_corpus_index_rebuild
from support_backend.assets_migration import (
    EVAL_CASES_FILENAME,
    is_category_seeded,
    migrate_runtime_assets,
    resolve_active_eval_cases_path,
)
from support_backend.dashboard import (
    _eval_cases_path_from_request,
    create_dashboard_router,
)
from support_backend.dashboard_rag import run_filter_eval_regression
from support_backend.db import SupportStore
from support_backend.eval_schema import (
    DEFAULT_EVAL_CASES_PATH,
    EvalCase,
    EvidenceRef,
    load_eval_cases,
    serialize_eval_cases_jsonl,
)
from support_backend.eval_workspace import EvalWorkspace
from support_backend.filter_rules import FilterRuleCatalog, FilterRuleDocument
from support_backend.knowledge import list_tier2_source_files
from support_backend.rag_pipeline import RagPromotionManager
from tests.test_history_restore_transaction import _make_asset_backup

REPO_ROOT = Path(__file__).resolve().parents[1]
CORPUS_DIR = REPO_ROOT / "rag-poc" / "corpus"
SEED_ASSETS_DIR = REPO_ROOT / "data" / "seed-assets"
PUBLIC_ORIGIN = "https://wechat-dev.997881.xyz"


def _basic_auth(username: str, password: str) -> str:
    token = base64.b64encode(f"{username}:{password}".encode("utf-8")).decode("ascii")
    return f"Basic {token}"


def _write_cases(path: Path, cases: list[EvalCase]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(serialize_eval_cases_jsonl(cases), encoding="utf-8")


class TestUnifiedEvalBank(unittest.TestCase):
    def test_migrate_eval_seed_idempotency_never_resurrects_deleted_and_inherits_custom(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            runtime_root = root / "runtime"
            eval_dir = runtime_root / "eval"
            eval_dir.mkdir(parents=True)

            # Seed legacy custom_cases.jsonl before initial eval migration:
            # 1 overrides eval_001, 1 adds custom_999.
            legacy_override = EvalCase(
                case_id="eval_001",
                split="dev",
                category="answer",
                intent_group="renewal_alias",
                question="图书怎么续借（覆盖）",
                expected_action="answer",
                expected_preset_ids=("preset_book_renewal",),
            )
            legacy_added = EvalCase(
                case_id="custom_999",
                split="dev",
                category="filter_guard",
                intent_group="legacy_custom_emg",
                question="三楼阅览室起火冒烟了！",
                expected_action="emergency",
                expected_filter_category="emergency",
            )
            _write_cases(eval_dir / "custom_cases.jsonl", [legacy_override, legacy_added])

            first = migrate_runtime_assets(
                runtime_root=runtime_root,
                static_corpus_dir=CORPUS_DIR,
                seed_assets_dir=SEED_ASSETS_DIR,
                categories=("eval",),
            )
            ev_res = first["categories"]["eval"]
            self.assertFalse(ev_res["already_seeded"])
            self.assertTrue(ev_res["seeded_now"])
            self.assertEqual(ev_res["copied"], [EVAL_CASES_FILENAME])
            self.assertEqual(ev_res["inherited_overrides"], ["eval_001", "custom_999"])
            self.assertEqual(ev_res["errors"], [])
            self.assertTrue(is_category_seeded(runtime_root, "eval"))

            unified = load_eval_cases(eval_dir / EVAL_CASES_FILENAME, split="all")
            by_id = {c.case_id: c for c in unified}
            self.assertEqual(by_id["eval_001"].question, "图书怎么续借（覆盖）")
            self.assertIn("custom_999", by_id)

            # Deleting runtime eval/cases.jsonl must NOT resurrect it on subsequent migrations.
            (eval_dir / EVAL_CASES_FILENAME).unlink()
            second = migrate_runtime_assets(
                runtime_root=runtime_root,
                static_corpus_dir=CORPUS_DIR,
                seed_assets_dir=SEED_ASSETS_DIR,
                categories=("eval",),
            )
            self.assertTrue(second["categories"]["eval"]["already_seeded"])
            self.assertFalse(second["categories"]["eval"]["seeded_now"])
            self.assertFalse((eval_dir / EVAL_CASES_FILENAME).exists())

    def test_migrate_eval_legacy_dynamic_cases_merges_and_replaces_gap(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            static_corpus = root / "static_corpus"
            static_corpus.mkdir()
            (static_corpus / "0. 常见问题.md").write_text(
                '---\ntitle: "常见问题"\nsource: "https://lib.example.edu/faq"\n---\n## 借阅规则\n\n可借 20 册。\n',
                encoding="utf-8",
            )
            runtime_root = root / "runtime"
            dyn_corpus = runtime_root / "corpus"
            dyn_corpus.mkdir(parents=True)
            (dyn_corpus / "0. 静音舱.md").write_text(
                '---\ntitle: "静音舱"\nsource: "https://lib.example.edu/pod"\n---\n## 预约指南\n\n通过空间小程序预约。\n',
                encoding="utf-8",
            )
            seed_dir = root / "seed_assets"
            seed_eval = seed_dir / "eval" / EVAL_CASES_FILENAME
            gap_case = EvalCase(
                case_id="eval_043",
                split="dev",
                category="abstain",
                intent_group="gap_silent_pod",
                question="静音舱怎么预约？",
                expected_action="abstain",
                abstain_reason="corpus_gap",
                gap_topic="silent_pod",
                gap_keywords=("静音舱",),
            )
            other_case = EvalCase(
                case_id="eval_001",
                split="dev",
                category="answer",
                intent_group="borrow_count",
                question="能借几本书？",
                expected_action="answer",
                evidence_refs=(EvidenceRef("0. 常见问题.md", "借阅规则", "https://lib.example.edu/faq"),),
                must_include_any=(("20 册",),),
            )
            _write_cases(seed_eval, [other_case, gap_case])

            legacy_dyn = root / "legacy_dynamic.jsonl"
            dyn_active = EvalCase(
                case_id="dyn_001",
                split="dev",
                category="answer",
                intent_group="gap_silent_pod",
                question="静音舱怎么预约？",
                expected_action="answer",
                evidence_refs=(EvidenceRef("0. 静音舱.md", "预约指南", "https://lib.example.edu/pod"),),
                must_include_any=(("空间小程序",),),
            )
            dyn_stale = EvalCase(
                case_id="dyn_999",
                split="holdout",
                category="answer",
                intent_group="missing_doc",
                question="不存在的文档问题",
                expected_action="answer",
                evidence_refs=(EvidenceRef("0. 不存在.md", "小节", "https://lib.example.edu/missing"),),
                must_include_any=(("答案",),),
            )
            _write_cases(legacy_dyn, [dyn_active, dyn_stale])

            report = migrate_runtime_assets(
                runtime_root=runtime_root,
                static_corpus_dir=static_corpus,
                dynamic_corpus_dir=dyn_corpus,
                seed_assets_dir=seed_dir,
                legacy_dynamic_cases_path=legacy_dyn,
                categories=("eval",),
            )
            self.assertTrue(report["categories"]["eval"]["seeded_now"])
            merged_ids = {
                c.case_id for c in load_eval_cases(runtime_root / "eval" / EVAL_CASES_FILENAME, split="all")
            }
            self.assertEqual(merged_ids, {"eval_001", "dyn_001"})

    def test_workspace_save_update_delete_all_and_export(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            runtime_root = root / "runtime"
            eval_dir = runtime_root / "eval"
            migrate_runtime_assets(
                runtime_root=runtime_root,
                static_corpus_dir=CORPUS_DIR,
                seed_assets_dir=SEED_ASSETS_DIR,
                categories=("eval",),
            )
            ws = EvalWorkspace(
                static_cases_path=DEFAULT_EVAL_CASES_PATH,
                runtime_dir=eval_dir,
                corpus_dir=CORPUS_DIR,
                index_dir=root / "no_index",
                env_map={},
            )
            initial = ws.load_cases(split="all")
            self.assertGreater(len(initial), 0)

            # Update existing case eval_001
            orig = next(c for c in initial if c.case_id == "eval_001")
            updated = EvalCase(
                case_id=orig.case_id,
                split=orig.split,
                category=orig.category,
                intent_group=orig.intent_group,
                question="图书怎么在网上续借？",
                expected_action=orig.expected_action,
                expect_exact_alias=orig.expect_exact_alias,
                expected_preset_ids=orig.expected_preset_ids,
                must_include_any=orig.must_include_any,
                must_not_include=orig.must_not_include,
            )
            ws.save_case(updated)
            reloaded = next(c for c in ws.load_cases(split="all") if c.case_id == "eval_001")
            self.assertEqual(reloaded.question, "图书怎么在网上续借？")

            # Add new case & export
            added = EvalCase(
                case_id="eval_900",
                split="dev",
                category="filter_guard",
                intent_group="added_emg_smoke",
                question="阅览室冒烟了！",
                expected_action="emergency",
            )
            ws.save_case(added)
            exported_text = ws.export_cases_jsonl()
            self.assertIn("eval_900", exported_text)
            self.assertIn("图书怎么在网上续借？", exported_text)

            # Delete seeded case -> stays deleted
            self.assertTrue(ws.delete_case("eval_001"))
            self.assertNotIn("eval_001", {c.case_id for c in ws.load_cases(split="all")})

            # Deleting all cases leaves empty cases.jsonl and returns [] (does not fall back to seed)
            for item in ws.load_cases(split="all"):
                self.assertTrue(ws.delete_case(item.case_id))
            self.assertTrue(ws.cases_path.is_file())
            self.assertEqual(ws.load_cases(split="all"), [])

    def test_cli_eval_resolves_cases_eval_dir_and_default_seed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 1) Default seed (no SUPPORT_EVAL_DIR, no --cases)
            out_default = io.StringIO()
            with patch.dict("os.environ", {}, clear=True), redirect_stdout(out_default):
                rc1 = cli_main(["eval", "--layer", "deterministic", "--json"])
            self.assertEqual(rc1, 0)
            rep1 = json.loads(out_default.getvalue())
            self.assertEqual(rep1["total_cases"], len(load_eval_cases(DEFAULT_EVAL_CASES_PATH, split="all")))

            # 2) --eval-dir / SUPPORT_EVAL_DIR uses runtime cases.jsonl when present
            rt_eval = root / "rt" / "eval"
            one_case = EvalCase(
                case_id="rt_only_001",
                split="dev",
                category="filter_guard",
                intent_group="rt_only_emg",
                question="我被困在自习室出不来了！",
                expected_action="emergency",
                expected_filter_category="emergency",
            )
            _write_cases(rt_eval / EVAL_CASES_FILENAME, [one_case])

            out_dir = io.StringIO()
            with patch.dict("os.environ", {}, clear=True), redirect_stdout(out_dir):
                rc2 = cli_main(["eval", "--layer", "deterministic", "--eval-dir", str(rt_eval), "--json"])
            self.assertEqual(rc2, 0)
            self.assertEqual(json.loads(out_dir.getvalue())["total_cases"], 1)

            out_env = io.StringIO()
            with patch.dict("os.environ", {"SUPPORT_EVAL_DIR": str(rt_eval)}, clear=True), redirect_stdout(out_env):
                rc3 = cli_main(["eval", "--layer", "deterministic", "--json"])
            self.assertEqual(rc3, 0)
            self.assertEqual(json.loads(out_env.getvalue())["total_cases"], 1)

            # 3) Explicit --cases overrides --eval-dir
            explicit_path = root / "explicit.jsonl"
            two_cases = [
                one_case,
                EvalCase(
                    case_id="exp_002",
                    split="holdout",
                    category="filter_guard",
                    intent_group="exp_ack",
                    question="好的，谢谢老师！",
                    expected_action="ignore",
                    expected_filter_category="invalid",
                ),
            ]
            _write_cases(explicit_path, two_cases)
            out_exp = io.StringIO()
            with patch.dict("os.environ", {"SUPPORT_EVAL_DIR": str(rt_eval)}, clear=True), redirect_stdout(out_exp):
                rc4 = cli_main(["eval", "--layer", "deterministic", "--cases", str(explicit_path), "--json"])
            self.assertEqual(rc4, 0)
            self.assertEqual(json.loads(out_exp.getvalue())["total_cases"], 2)

    def test_cli_eval_explicit_directory_overrides_environment_cases_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            alternate = root / "alternate.jsonl"
            _write_cases(alternate, [])
            eval_dir = root / "eval"
            _write_cases(eval_dir / EVAL_CASES_FILENAME, [EvalCase(
                case_id="selected",
                split="dev",
                category="filter_guard",
                intent_group="emergency",
                question="我被锁在图书馆里面出不去了！",
                expected_action="emergency",
            )])
            stdout = io.StringIO()
            with patch.dict("os.environ", {"SUPPORT_EVAL_CASES_PATH": str(alternate)}, clear=True), redirect_stdout(stdout):
                code = cli_main(["eval", "--eval-dir", str(eval_dir), "--json"])
            self.assertEqual(json.loads(stdout.getvalue())["total_cases"], 1)
            self.assertEqual(code, 0)

    def test_cli_eval_fails_empty_selected_split(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "cases.jsonl"
            _write_cases(path, [EvalCase(
                case_id="only_dev",
                split="dev",
                category="filter_guard",
                intent_group="emergency",
                question="我被锁在图书馆里面出不去了！",
                expected_action="emergency",
            )])
            stdout = io.StringIO()
            with patch.dict("os.environ", {}, clear=True), redirect_stdout(stdout):
                code = cli_main(["eval", "--cases", str(path), "--split", "holdout", "--json"])
            report = json.loads(stdout.getvalue())
            self.assertEqual(code, 1)
            self.assertFalse(report["passed"])
            self.assertEqual(report["total_cases"], 0)

    def test_deterministic_split_checks_intent_leakage_across_bank(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = EvalWorkspace(
                runtime_dir=root / "eval", corpus_dir=CORPUS_DIR, index_dir=root / "index", env_map={}
            )
            _write_cases(ws.cases_path, [
                EvalCase(
                    case_id=f"emergency_{split}",
                    split=split,
                    category="filter_guard",
                    intent_group="emergency_shared",
                    question="我被锁在图书馆里面出不去了！",
                    expected_action="emergency",
                )
                for split in ("dev", "holdout")
            ])
            stdout = io.StringIO()
            with patch.dict("os.environ", {}, clear=True), redirect_stdout(stdout):
                code = cli_main(["eval", "--cases", str(ws.cases_path), "--split", "dev", "--json"])
            report_id, _ = ws.run_sync_or_start_job(layer="deterministic", split="dev")
            for report in (json.loads(stdout.getvalue()), ws.load_report(report_id)):
                self.assertEqual(report["filter_checked"], 1)
                self.assertEqual(report["total_cases"], 1)
                self.assertFalse(report["passed"])
                self.assertIn("emergency_shared", "\n".join(report["validation_errors"]))
            self.assertEqual(code, 1)

    def test_cli_eval_rejects_overwriting_case_bank(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "cases.jsonl"
            _write_cases(path, [])
            stderr = io.StringIO()
            with patch.dict("os.environ", {}, clear=True), redirect_stderr(stderr):
                with self.assertRaises(SystemExit) as ctx:
                    cli_main(["eval", "--cases", str(path), "--out", str(path)])
            self.assertEqual(ctx.exception.code, 2)
            self.assertIn("--out must differ", stderr.getvalue())
            self.assertEqual(path.read_text(encoding="utf-8"), "")

    def test_filter_regression_uses_runtime_eval_cases_and_backup_restore_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            runtime_root = root / "runtime"
            db_path = runtime_root / "support.db"
            store = SupportStore(db_path, merge_enabled=False)
            try:
                corpus_dyn = runtime_root / "corpus"
                presets_dyn = runtime_root / "presets"
                templates_dir = runtime_root / "templates"
                filters_dir = runtime_root / "filters"
                prompts_dir = runtime_root / "prompts"
                policies_dir = runtime_root / "policies"
                eval_dir = runtime_root / "eval"

                migrate_runtime_assets(
                    runtime_root=runtime_root,
                    static_corpus_dir=CORPUS_DIR,
                    dynamic_corpus_dir=corpus_dyn,
                    dynamic_presets_dir=presets_dyn,
                    templates_dir=templates_dir,
                    filters_dir=filters_dir,
                    prompts_dir=prompts_dir,
                    policies_dir=policies_dir,
                    eval_dir=eval_dir,
                    seed_assets_dir=SEED_ASSETS_DIR,
                )

                # Add a custom emergency case to runtime eval/cases.jsonl
                ws = EvalWorkspace(
                    static_cases_path=DEFAULT_EVAL_CASES_PATH,
                    runtime_dir=eval_dir,
                    corpus_dir=CORPUS_DIR,
                    dynamic_corpus_dir=corpus_dyn,
                    dynamic_presets_dir=presets_dyn,
                    templates_dir=templates_dir,
                    filters_dir=filters_dir,
                    prompts_dir=prompts_dir,
                    policies_dir=policies_dir,
                    index_dir=root / "no_index",
                    db_path=db_path,
                    env_map={},
                )
                ws.save_case(
                    EvalCase(
                        case_id="eval_rt_filter_001",
                        split="dev",
                        category="filter_guard",
                        intent_group="rt_trapped_case",
                        question="我被锁在图书馆里面出不去了！",
                        expected_action="emergency",
                        expected_filter_category="emergency",
                    )
                )

                app = FastAPI()
                app.state.support_pipeline = SimpleNamespace(store=store)
                app.state.support_responder = SimpleNamespace(
                    corpus_dir=CORPUS_DIR,
                    dynamic_corpus_dir=corpus_dyn,
                    dynamic_presets_dir=presets_dyn,
                    templates_dir=templates_dir,
                    filters_dir=filters_dir,
                    prompts_dir=prompts_dir,
                    policies_dir=policies_dir,
                    runtime_index_dir=root / "runtime_idx",
                )

                def build_offline_index(
                    *, corpus_dir: Path, index_dir: Path, dynamic_corpus_dir: Path | None = None,
                ) -> tuple[int, int]:
                    files = list_tier2_source_files(corpus_dir, dynamic_corpus_dir)
                    index_dir.mkdir(exist_ok=True)
                    (index_dir / "docstore.json").write_text(
                        json.dumps({"files": [path.name for path in files]}), encoding="utf-8",
                    )
                    return len(files), len(files)

                manager = RagPromotionManager(
                    corpus_dir=CORPUS_DIR,
                    dynamic_corpus_dir=corpus_dyn,
                    runtime_index_dir=app.state.support_responder.runtime_index_dir,
                    staged_dir=runtime_root / "articles",
                    build_index_fn=build_offline_index,
                    reload_index_fn=lambda path: (path / "docstore.json").is_file(),
                )
                app.state.rag_promotion_manager = manager
                app.state.eval_dir = eval_dir
                app.state.eval_workspace = ws
                app.include_router(
                    create_dashboard_router(
                        admin_password="admin-secret-password",
                        librarian_password="lib-secret-password",
                        public_origin=PUBLIC_ORIGIN,
                    )
                )

                @app.get("/_test/eval-path")
                def _inspect_eval_path_endpoint(request_obj=None):
                    return {"ok": True}

                client = TestClient(app, base_url=PUBLIC_ORIGIN)
                admin_headers = {
                    "Authorization": _basic_auth("admin", "admin-secret-password"),
                    "Origin": PUBLIC_ORIGIN,
                    "Sec-Fetch-Site": "same-origin",
                }

                # Filter regression helper resolves runtime eval/cases.jsonl and catches broken rule
                broken_catalog = FilterRuleCatalog.from_dir(filters_dir).with_draft_override(
                    FilterRuleDocument(
                        rule_id="emergency_trapped",
                        title="人身被困（已停用）",
                        category="emergency",
                        reason="physical_trapped",
                        priority=35,
                        enabled=False,
                    )
                )
                resolved_path = resolve_active_eval_cases_path(DEFAULT_EVAL_CASES_PATH, eval_dir)
                self.assertEqual(resolved_path, eval_dir / EVAL_CASES_FILENAME)
                failures = run_filter_eval_regression(broken_catalog, eval_cases_path=resolved_path)
                self.assertIn("eval_rt_filter_001", {f["case_id"] for f in failures})

                # Also verify _eval_cases_path_from_request resolves runtime file directly
                from starlette.requests import Request as StarletteRequest

                fake_req = StarletteRequest({"type": "http", "app": app, "headers": []})
                self.assertEqual(_eval_cases_path_from_request(fake_req), eval_dir / EVAL_CASES_FILENAME)

                # Backup with include_assets=yes includes assets/eval/cases.jsonl
                b_resp = client.post(
                    "/dashboard/admin/history/backup",
                    headers=admin_headers,
                    data={"include_assets": "yes"},
                )
                self.assertEqual(b_resp.status_code, 200)
                backup_zip = b_resp.content
                with zipfile.ZipFile(io.BytesIO(backup_zip), "r") as zf:
                    names = set(zf.namelist())
                self.assertIn(f"assets/eval/{EVAL_CASES_FILENAME}", names)

                # Mutate live eval/cases.jsonl, then restore from backup ZIP
                ws.delete_case("eval_rt_filter_001")
                self.assertNotIn("eval_rt_filter_001", {c.case_id for c in ws.load_cases(split="all")})

                try:
                    r_resp = client.post(
                        "/dashboard/admin/history/restore",
                        headers=admin_headers,
                        data={"confirm": "yes", "restore_assets": "yes"},
                        files={"backup_file": ("backup.zip", backup_zip, "application/zip")},
                        follow_redirects=False,
                    )
                finally:
                    rebuild = manager.wait_for_idle(timeout=5.0)
                self.assertEqual(r_resp.status_code, 303)
                self.assertIn("result=history-restored", r_resp.headers["location"])
                self.assertEqual(rebuild.state, "succeeded", rebuild.error_message)
                self.assertIsNone(pending_corpus_index_rebuild(db_path))
                self.assertIn("eval_rt_filter_001", {c.case_id for c in ws.load_cases(split="all")})

                # Corrupt JSONL inside assets/eval/cases.jsonl is rejected without mutating live cases
                with zipfile.ZipFile(io.BytesIO(backup_zip), "r") as orig:
                    entries = {
                        info.filename: orig.read(info.filename)
                        for info in orig.infolist()
                        if not info.is_dir()
                    }
                entries[f"assets/eval/{EVAL_CASES_FILENAME}"] = b"{not valid json\n"
                bad_zip = _make_asset_backup(entries)
                bad_resp = client.post(
                    "/dashboard/admin/history/restore",
                    headers=admin_headers,
                    data={"confirm": "yes", "restore_assets": "yes"},
                    files={"backup_file": ("bad.zip", bad_zip, "application/zip")},
                    follow_redirects=False,
                )
                self.assertEqual(bad_resp.status_code, 303)
                self.assertIn("result=history-restore-corrupt", bad_resp.headers["location"])
                self.assertIn("eval_rt_filter_001", {c.case_id for c in ws.load_cases(split="all")})
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
