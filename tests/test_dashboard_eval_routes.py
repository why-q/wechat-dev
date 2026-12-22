"""Route-level tests for `/dashboard/eval` RBAC, CSRF, runs, cases CRUD, sandbox probe, and candidate scan."""

from __future__ import annotations

import base64
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import replace
import io
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import zipfile

from fastapi import FastAPI
from fastapi.testclient import TestClient

from support_backend import dashboard as dashboard_module
from support_backend.dashboard import create_dashboard_router
from support_backend.db import SupportStore
from support_backend.eval_schema import (
    DEFAULT_EVAL_CASES_PATH,
    EvalCase,
    EvidenceRef,
    load_eval_cases,
    serialize_eval_cases_jsonl,
)
from support_backend.eval_workspace import EvalWorkspace
from tests.test_history_restore_transaction import _write_asset_manifest

REPO_ROOT = Path(__file__).resolve().parents[1]
CORPUS_DIR = REPO_ROOT / "rag-poc" / "corpus"
V1_CASES = DEFAULT_EVAL_CASES_PATH
PUBLIC_ORIGIN = "https://wechat-dev.997881.xyz"


def _basic_auth(username: str, password: str) -> str:
    token = base64.b64encode(f"{username}:{password}".encode("utf-8")).decode("ascii")
    return f"Basic {token}"


class TestDashboardEvalRoutes(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        tmp_path = Path(self._tmp.name)
        self.db_path = tmp_path / "support.db"
        self.store = SupportStore(self.db_path, merge_enabled=False)
        self.store.create_staff_case(
            account_id="acc_1",
            reader_id="oSecretOpenId123456789012345",
            summary="学号202400001234预约不了静音舱",
            latest_message="学号202400001234预约不了静音舱，手机13900139000",
        )
        self.workspace = EvalWorkspace(
            static_cases_path=V1_CASES,
            runtime_dir=tmp_path / "eval_runtime",
            corpus_dir=CORPUS_DIR,
            index_dir=tmp_path / "no_index",
            db_path=self.db_path,
            env_map={},
        )
        app = FastAPI()
        app.state.support_store = self.store
        app.state.eval_workspace = self.workspace
        app.include_router(
            create_dashboard_router(
                admin_password="admin-secret-password",
                librarian_password="lib-secret-password",
                public_origin=PUBLIC_ORIGIN,
            )
        )
        self.client = TestClient(app, base_url=PUBLIC_ORIGIN)
        self.admin_headers = {
            "Authorization": _basic_auth("admin", "admin-secret-password"),
            "Origin": PUBLIC_ORIGIN,
            "Sec-Fetch-Site": "same-origin",
        }
        self.lib_headers = {
            "Authorization": _basic_auth("librarian", "lib-secret-password"),
            "Origin": PUBLIC_ORIGIN,
            "Sec-Fetch-Site": "same-origin",
        }

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def test_rbac_blocks_librarian_and_allows_admin_on_all_tabs(self) -> None:
        resp_lib = self.client.get("/dashboard/eval", headers=self.lib_headers)
        self.assertEqual(resp_lib.status_code, 403)

        for tab in ("runs", "cases", "sandbox", "candidates"):
            resp = self.client.get(f"/dashboard/eval?tab={tab}", headers=self.admin_headers)
            self.assertEqual(resp.status_code, 200, msg=f"tab={tab}")
            self.assertIn("评测工作台", resp.text)
            self.assertEqual(resp.headers.get("cache-control"), "no-store")

    def test_csrf_rejected_on_cross_origin_post(self) -> None:
        bad_headers = {
            "Authorization": _basic_auth("admin", "admin-secret-password"),
            "Origin": "https://evil.example.com",
        }
        resp = self.client.post(
            "/dashboard/eval/run",
            headers=bad_headers,
            data={"layer": "deterministic", "split": "all"},
            follow_redirects=False,
        )
        self.assertEqual(resp.status_code, 403)

    def test_deterministic_run_persists_report_and_renders_scorecard(self) -> None:
        resp = self.client.post(
            "/dashboard/eval/run",
            headers=self.admin_headers,
            data={"layer": "deterministic", "split": "all", "retry_errors": "0"},
            follow_redirects=False,
        )
        self.assertEqual(resp.status_code, 303)
        location = resp.headers["location"]
        self.assertIn("result=det-pass", location)

        page = self.client.get(location, headers=self.admin_headers)
        self.assertEqual(page.status_code, 200)
        self.assertIn(str(len(load_eval_cases(V1_CASES, split="all"))), page.text)
        self.assertIn("离线规则层", page.text)

    def test_save_and_delete_custom_case_via_post(self) -> None:
        save_resp = self.client.post(
            "/dashboard/eval/cases/save",
            headers=self.admin_headers,
            data={
                "case_id": "ui_custom_001",
                "split": "dev",
                "category": "filter_guard",
                "intent_group": "ui_custom_fire",
                "question": "三楼起火冒浓烟了！",
                "expected_action": "emergency",
            },
            follow_redirects=False,
        )
        self.assertEqual(save_resp.status_code, 303)
        self.assertIn("result=saved", save_resp.headers["location"])

        cases_page = self.client.get("/dashboard/eval?tab=cases", headers=self.admin_headers)
        self.assertEqual(cases_page.status_code, 200)
        self.assertIn("ui_custom_001", cases_page.text)
        self.assertIn("三楼起火冒浓烟了", cases_page.text)

        del_resp = self.client.post(
            "/dashboard/eval/cases/delete",
            headers=self.admin_headers,
            data={"case_id": "ui_custom_001"},
            follow_redirects=False,
        )
        self.assertEqual(del_resp.status_code, 303)
        self.assertIn("result=deleted", del_resp.headers["location"])

        # Edit existing seeded case preserves unmodified fields (e.g. expect_exact_alias, source_url, fixture)
        edit_page = self.client.get(
            "/dashboard/eval?tab=cases&prefill_case_id=eval_001",
            headers=self.admin_headers,
        )
        self.assertEqual(edit_page.status_code, 200)
        self.assertIn('id="eval-case-editor" aria-labelledby="eval-case-editor-title" data-auto-open', edit_page.text)
        edit_resp = self.client.post(
            "/dashboard/eval/cases/save",
            headers=self.admin_headers,
            data={
                "case_id": "eval_001",
                "split": "dev",
                "category": "answer",
                "intent_group": "renewal_alias",
                "question": "图书怎么续借？",
                "expected_action": "answer",
                "expected_preset_ids": "preset_book_renewal",
                "must_include_any": "15 天|15天\n续借一次|续借1次",
                "must_not_include": "已为您办理",
            },
            follow_redirects=False,
        )
        self.assertEqual(edit_resp.status_code, 303)
        self.assertIn("result=saved", edit_resp.headers["location"])
        edited = next(c for c in self.workspace.load_cases(split="all") if c.case_id == "eval_001")
        self.assertEqual(edited.question, "图书怎么续借？")
        self.assertTrue(edited.expect_exact_alias)

        # Delete a seeded case directly and verify it remains deleted
        del_seed = self.client.post(
            "/dashboard/eval/cases/delete",
            headers=self.admin_headers,
            data={"case_id": "eval_001"},
            follow_redirects=False,
        )
        self.assertEqual(del_seed.status_code, 303)
        self.assertIn("result=deleted", del_seed.headers["location"])
        self.assertNotIn("eval_001", {c.case_id for c in self.workspace.load_cases(split="all")})

        # Export endpoint: librarian blocked, admin gets JSONL download with no-store
        lib_export = self.client.get("/dashboard/eval/cases/export", headers=self.lib_headers)
        self.assertEqual(lib_export.status_code, 403)
        admin_export = self.client.get("/dashboard/eval/cases/export", headers=self.admin_headers)
        self.assertEqual(admin_export.status_code, 200)
        self.assertEqual(admin_export.headers.get("cache-control"), "no-store")
        self.assertIn("attachment; filename=\"eval-cases-", admin_export.headers.get("content-disposition", ""))
        self.assertIn("eval_002", admin_export.text)
        self.assertNotIn('"case_id": "eval_001"', admin_export.text)

    def _write_eval_source(self, path: Path, case_id: str) -> None:
        case = EvalCase(
            case_id=case_id, split="dev", category="staff", intent_group=case_id,
            question="请联系馆员。", expected_action="staff",
        )
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(serialize_eval_cases_jsonl([case]).encode("utf-8") + b"\n")

    def _assert_backup_and_workspace_use_eval_source(self, path: Path, **env: str) -> None:
        self.client.app.state.support_pipeline = SimpleNamespace(store=self.store)
        raw_cases = path.read_bytes()
        exported_cases = serialize_eval_cases_jsonl(load_eval_cases(path)).encode("utf-8")
        env["SUPPORT_CORPUS_DIR"] = str(self.db_path.parent / "empty-corpus")
        with patch.dict("os.environ", env, clear=True):
            backup = self.client.post(
                "/dashboard/admin/history/backup",
                headers=self.admin_headers,
                data={"include_assets": "yes"},
            )
            self.assertEqual(backup.status_code, 200)
            with zipfile.ZipFile(io.BytesIO(backup.content)) as archive:
                self.assertEqual(archive.read("assets/eval/cases.jsonl"), raw_cases)

            workspace = self.client.get("/dashboard/eval/cases/export", headers=self.admin_headers)
            self.assertEqual(workspace.status_code, 200)
            self.assertEqual(workspace.content, exported_cases)

    def test_backup_and_workspace_use_same_static_eval_cases(self) -> None:
        root = self.db_path.parent
        explicit = root / "custom-cases.jsonl"
        seed_root = root / "seed-assets"
        seed_cases = seed_root / "eval" / "cases.jsonl"
        self._write_eval_source(explicit, "explicit_case")
        self._write_eval_source(seed_cases, "seed_case")

        for source, expected, env in (
            ("explicit", explicit, {"SUPPORT_EVAL_CASES_PATH": str(explicit)}),
            ("seed", seed_cases, {}),
        ):
            with self.subTest(source=source):
                self.client.app.state.eval_workspace = None
                self._assert_backup_and_workspace_use_eval_source(
                    expected,
                    SUPPORT_EVAL_DIR=str(root / f"{source}-runtime"),
                    SUPPORT_SEED_ASSETS_DIR=str(seed_root),
                    **env,
                )

    def test_backup_prefers_existing_runtime_eval_cases(self) -> None:
        static = self.db_path.with_name("custom-cases.jsonl")
        self._write_eval_source(static, "static_case")
        self._write_eval_source(self.workspace.cases_path, "runtime_case")
        self.client.app.state.eval_workspace = None
        self._assert_backup_and_workspace_use_eval_source(
            self.workspace.cases_path,
            SUPPORT_EVAL_DIR=str(self.workspace.runtime_dir),
            SUPPORT_EVAL_CASES_PATH=str(static),
        )

    def test_backup_uses_injected_eval_workspace_source(self) -> None:
        injected = self.db_path.with_name("injected-cases.jsonl")
        explicit = self.db_path.with_name("custom-cases.jsonl")
        self._write_eval_source(injected, "injected_case")
        self._write_eval_source(explicit, "explicit_case")
        self.workspace.static_cases_path = injected
        self._assert_backup_and_workspace_use_eval_source(
            injected, SUPPORT_EVAL_CASES_PATH=str(explicit),
        )

    def test_edit_case_updates_only_the_selected_staff_fixture_fields(self) -> None:
        case = next(item for item in self.workspace.load_cases() if item.case_id == "eval_057")
        reader, reply = case.fixture.recent_messages
        history = (
            reader,
            {"role": "staff", "content": "请说明遇到的提示"},
            {"role": "reader", "content": "页面显示预约失败"},
            {**reply, "content": reply["content"] + "\n仍有问题请告知"},
            {"role": "reader", "content": "稍后试一下"},
        )
        fixture = replace(case.fixture, recent_messages=history)
        self.workspace.save_case(replace(case, fixture=fixture))
        page = self.client.get(
            "/dashboard/eval?tab=cases&prefill_case_id=eval_057", headers=self.admin_headers,
        )
        self.assertEqual(page.status_code, 200)
        self.assertIn(history[-2]["content"], page.text)
        form = {
            "case_id": case.case_id,
            "split": case.split,
            "category": case.category,
            "intent_group": case.intent_group,
            "question": "可以预约了，谢谢老师！",
            "expected_action": case.expected_action,
            "fixture_kind": fixture.kind,
            "case_status": fixture.case_status,
            "case_summary": fixture.case_summary,
            "last_staff_reply": history[-2]["content"].replace("\n", "\r\n"),
        }
        for updates, expected in (
            ({}, fixture),
            ({"case_summary": "预约页面故障", "case_status": "open"}, replace(
                fixture, case_summary="预约页面故障", case_status="open",
            )),
            ({"last_staff_reply": "请更新小程序"}, replace(
                fixture, recent_messages=(*history[:-2], {**reply, "content": "请更新小程序"}, history[-1]),
            )),
            ({"last_staff_reply": ""}, replace(fixture, recent_messages=(*history[:-2], history[-1]))),
        ):
            with self.subTest(updates=updates):
                response = self.client.post(
                    "/dashboard/eval/cases/save", headers=self.admin_headers,
                    data={**form, **updates}, follow_redirects=False,
                )
                self.assertEqual(response.status_code, 303)
                self.assertIn("result=saved", response.headers["location"])
                saved = next(item for item in self.workspace.load_cases() if item.case_id == case.case_id)
                self.assertEqual(saved.fixture, expected)
                self.assertEqual(saved.question, form["question"])

    def test_eval_editor_toggles_question_requirement_by_message_type(self) -> None:
        import shutil
        import subprocess

        from support_backend.dashboard import _EVAL_PROGRESS_SCRIPT

        node_bin = shutil.which("node")
        self.assertIsNotNone(node_bin, "node is required to validate eval editor change handling")
        harness = r"""
const listeners = {};
const question = { required: true };
const select = {
  id: 'eval-case-msg-type',
  value: 'event',
  form: { elements: { namedItem(name) { return name === 'question' ? question : null; } } },
};
global.window = { addEventListener(name, fn) { listeners[name] = fn; } };
global.document = { getElementById() { return null; } };
eval(process.argv[1]);
listeners.change({ target: select });
if (question.required) throw Error('event messages must allow an empty question');
select.value = 'text';
listeners.change({ target: select });
if (!question.required) throw Error('text messages must require a question');
"""
        result = subprocess.run(
            [node_bin, "-e", harness, _EVAL_PROGRESS_SCRIPT],
            text=True,
            capture_output=True,
        )
        self.assertEqual(result.returncode, 0, msg=result.stderr)

    def test_edit_event_case_preserves_empty_question_and_accepts_event_change(self) -> None:
        case = next(item for item in self.workspace.load_cases() if item.case_id == "eval_056")
        page = self.client.get(
            "/dashboard/eval?tab=cases&prefill_case_id=eval_056", headers=self.admin_headers,
        )
        self.assertEqual(page.status_code, 200)
        self.assertIn('<option value="event" selected>', page.text)
        self.assertIn('name="event" value="VIEW"', page.text)
        form = {
            "case_id": case.case_id,
            "split": case.split,
            "category": case.category,
            "intent_group": case.intent_group,
            "expected_action": case.expected_action,
            "question": "",
        }
        for fields, expected_event, result in (
            ({"msg_type": "event", "event": "VIEW"}, "VIEW", "saved"),
            ({"msg_type": "event", "event": "CLICK"}, "CLICK", "saved"),
            ({}, "CLICK", "saved"),
            ({"msg_type": "text", "event": ""}, "CLICK", "error"),
        ):
            with self.subTest(fields=fields):
                response = self.client.post(
                    "/dashboard/eval/cases/save", headers=self.admin_headers,
                    data={**form, **fields}, follow_redirects=False,
                )
                self.assertEqual(response.status_code, 303)
                self.assertIn(f"result={result}", response.headers["location"])
                saved = next(item for item in self.workspace.load_cases() if item.case_id == case.case_id)
                self.assertEqual(saved, replace(case, event=expected_event))

    def test_edit_case_preserves_other_expected_citations(self) -> None:
        case = next(item for item in self.workspace.load_cases() if item.case_id == "eval_018")
        first, *remaining = case.evidence_refs
        for replacement in (
            first,
            EvidenceRef(remaining[0].file_name, first.section_title),
            EvidenceRef(first.file_name, "书刊借阅 (15)"),
            None,
        ):
            with self.subTest(replacement=replacement):
                self.workspace.save_case(case)
                response = self.client.post(
                    "/dashboard/eval/cases/save",
                    headers=self.admin_headers,
                    data={
                        "case_id": case.case_id,
                        "split": case.split,
                        "category": case.category,
                        "intent_group": case.intent_group,
                        "question": case.question,
                        "expected_action": case.expected_action,
                        "evidence_file": replacement.file_name if replacement is not None else "",
                        "evidence_section": replacement.section_title if replacement is not None else "",
                    },
                    follow_redirects=False,
                )
                self.assertEqual(response.status_code, 303)
                self.assertIn("result=saved", response.headers["location"])
                saved = next(item for item in self.workspace.load_cases() if item.case_id == case.case_id)
                expected = (replacement, *remaining) if replacement is not None else tuple(remaining)
                self.assertEqual(saved.evidence_refs, expected)

    def test_case_write_waits_for_history_restore_and_rollback(self) -> None:
        self.client.app.state.support_pipeline = SimpleNamespace(store=self.store)
        self.client.app.state.eval_dir = self.workspace.runtime_dir
        live = EvalCase(
            case_id="history_eval", split="dev", category="staff", intent_group="history_eval",
            question="请联系馆员。", expected_action="staff", notes="live",
        )
        backup = replace(live, notes="backup")
        sqlite_backup = self.db_path.with_name("backup.sqlite")
        self.store.export_sqlite_backup(sqlite_backup)
        with io.BytesIO() as buffer:
            with zipfile.ZipFile(buffer, "w") as archive:
                archive.write(sqlite_backup, "support.sqlite")
                archive.writestr("assets/eval/cases.jsonl", serialize_eval_cases_jsonl([backup]))
                _write_asset_manifest(archive)
            backup_zip = buffer.getvalue()
        self.workspace.runtime_dir.mkdir()
        new_question = "可以帮我联系馆员吗？"
        write_assets = dashboard_module._write_validated_backup_assets
        restore_snapshot = dashboard_module._restore_backup_asset_targets

        for rollback in (False, True):
            with self.subTest(rollback=rollback):
                self.workspace.cases_path.write_text(serialize_eval_cases_jsonl([live]), encoding="utf-8")
                restore_waiting = threading.Event()
                resume_restore = threading.Event()
                edit_started = threading.Event()

                def pause_restore() -> None:
                    restore_waiting.set()
                    self.assertTrue(resume_restore.wait(5))

                def write_backup(*args, **kwargs):
                    if not rollback:
                        pause_restore()
                    result = write_assets(*args, **kwargs)
                    if rollback:
                        raise OSError("injected failure after asset replacement")
                    return result

                def rollback_backup(*args, **kwargs):
                    if rollback:
                        pause_restore()
                    restore_snapshot(*args, **kwargs)

                def edit_case():
                    edit_started.set()
                    return self.client.post(
                        "/dashboard/eval/cases/save",
                        headers=self.admin_headers,
                        data={
                            "case_id": live.case_id, "category": live.category,
                            "intent_group": live.intent_group, "expected_action": live.expected_action,
                            "question": new_question,
                        },
                        follow_redirects=False,
                    )

                with (
                    self.client,
                    patch.object(dashboard_module, "_write_validated_backup_assets", side_effect=write_backup),
                    patch.object(dashboard_module, "_restore_backup_asset_targets", side_effect=rollback_backup),
                    ThreadPoolExecutor(max_workers=2) as pool,
                ):
                    restored = pool.submit(
                        self.client.post,
                        "/dashboard/admin/history/restore",
                        headers=self.admin_headers,
                        data={"confirm": "yes", "restore_assets": "yes"},
                        files={"backup_file": ("backup.zip", backup_zip, "application/zip")},
                        follow_redirects=False,
                    )
                    try:
                        self.assertTrue(restore_waiting.wait(5))
                        case_lock_available = self.workspace.case_bank_lock.acquire(blocking=False)
                        if case_lock_available:
                            self.workspace.case_bank_lock.release()
                        self.assertFalse(case_lock_available)
                        edited = pool.submit(edit_case)
                        self.assertTrue(edit_started.wait(5))
                        wait([edited], timeout=0.25)
                    finally:
                        resume_restore.set()
                    restore_response = restored.result(timeout=5)
                    edit_response = edited.result(timeout=5)

                self.assertEqual(restore_response.status_code, 303)
                expected_result = "history-restore-failed" if rollback else "history-restored"
                self.assertIn(f"result={expected_result}", restore_response.headers["location"])
                self.assertEqual(edit_response.status_code, 303)
                self.assertIn("result=saved", edit_response.headers["location"])
                self.assertEqual(self.workspace.load_cases(), [replace(live if rollback else backup, question=new_question)])

    def test_sandbox_probe_renders_exact_alias_trace(self) -> None:
        resp = self.client.post(
            "/dashboard/eval/sandbox",
            headers=self.admin_headers,
            data={"question": "图书续借", "msg_type": "text", "fixture_kind": "none"},
        )
        self.assertEqual(resp.status_code, 200)
        self.assertIn("exact_alias", resp.text)
        self.assertIn("preset_book_renewal", resp.text)
        self.assertIn("15 天", resp.text)

    def test_candidates_scan_redacts_pii_and_shows_intake_card(self) -> None:
        scan_resp = self.client.post(
            "/dashboard/eval/candidates/scan",
            headers=self.admin_headers,
            data={"days": "7", "limit": "50", "min_confidence": "0.75"},
            follow_redirects=False,
        )
        self.assertEqual(scan_resp.status_code, 303)
        self.assertIn("result=scanned", scan_resp.headers["location"])

        cand_page = self.client.get(scan_resp.headers["location"], headers=self.admin_headers)
        self.assertEqual(cand_page.status_code, 200)
        self.assertIn("[REDACTED_ID]", cand_page.text)
        self.assertIn("[REDACTED_PHONE]", cand_page.text)
        self.assertNotIn("202400001234", cand_page.text)
        self.assertNotIn("13900139000", cand_page.text)
        self.assertNotIn("oSecretOpenId123456789012345", cand_page.text)

    def test_eval_live_progress_card_and_status_json_endpoint(self) -> None:
        # Librarian blocked on status JSON endpoint
        resp_lib = self.client.get("/dashboard/eval/status", headers=self.lib_headers)
        self.assertEqual(resp_lib.status_code, 403)

        # Simulate an active running E2E job with partial progress
        self.workspace._running_job = {
            "job_id": "job-144500",
            "layer": "e2e",
            "split": "dev",
            "total_cases": 30,
            "completed": 9,
            "pct": 30.0,
            "passed": 8,
            "failed": 1,
            "infra_errors": 0,
            "elapsed_seconds": 18.0,
            "eta_seconds": 42.0,
            "current_case_id": "eval_009",
            "current_question": "每位同学一次最多可以借几本书？",
            "last_status": "pass",
            "last_stage_path": "tier2_short",
            "last_duration_ms": 1420.0,
            "recent_events": [
                {
                    "case_id": "eval_009",
                    "question": "每位同学一次最多可以借几本书？",
                    "status": "pass",
                    "stage_path": "tier2_short",
                    "duration_ms": 1420.0,
                }
            ],
            "started_at_utc8": "2026-11-30 14:45:00",
            "status": "running",
            "error": "",
        }

        status_resp = self.client.get("/dashboard/eval/status", headers=self.admin_headers)
        self.assertEqual(status_resp.status_code, 200)
        self.assertEqual(status_resp.headers.get("cache-control"), "no-store")
        data = status_resp.json()
        self.assertTrue(data["running"])
        self.assertEqual(data["job"]["completed"], 9)
        self.assertEqual(data["job"]["total_cases"], 30)
        self.assertEqual(data["job"]["eta_seconds"], 42.0)

        page = self.client.get("/dashboard/eval?tab=runs", headers=self.admin_headers)
        self.assertEqual(page.status_code, 200)
        self.assertIn('id="eval-live-progress"', page.text)
        self.assertIn("已完成 9 / 30 题（30.0%）", page.text)
        self.assertIn("预计剩余约 42s", page.text)
        self.assertIn("eval_009", page.text)
        self.assertIn("fetch('/dashboard/eval/status'", page.text)
        self.assertIn("sha256-", page.headers.get("content-security-policy", ""))

    def test_eval_status_recovers_checkpoint_as_interrupted_and_shows_last_progress(self) -> None:
        self.workspace._save_job_checkpoint(
            {
                "job_id": "job_restart_1",
                "layer": "e2e",
                "split": "dev",
                "started_at_utc8": "2026-12-15 11:30:00",
                "status": "running",
                "total_cases": 20,
                "completed": 7,
                "pct": 35.0,
                "passed": 5,
                "failed": 2,
                "infra_errors": 0,
                "elapsed_seconds": 30.0,
            }
        )
        status = self.client.get("/dashboard/eval/status", headers=self.admin_headers)
        self.assertEqual(status.status_code, 200)
        self.assertFalse(status.json()["running"])
        self.assertTrue(status.json()["job"]["interrupted"])
        self.assertEqual(status.json()["job"]["completed"], 7)

        page = self.client.get("/dashboard/eval?tab=runs", headers=self.admin_headers)
        self.assertEqual(page.status_code, 200)
        self.assertIn("后台评测任务因服务退出中断", page.text)
        self.assertIn('id="eval-live-progress" data-running="0"', page.text)
        self.assertIn("已完成 7 / 20 题（35.0%）", page.text)
        self.assertIn("任务未自动重跑", page.text)

    def test_eval_validation_skipped_off_cases_tab_sandbox_prefill_index_refresh_and_msg_sanitization(self) -> None:
        from types import SimpleNamespace
        from unittest import mock
        from support_backend import dashboard as dashboard_module

        # 1) validate_eval_cases is ONLY called on tab=cases, skipped on runs/sandbox/candidates and POST sandbox
        with mock.patch.object(dashboard_module, "validate_eval_cases") as mocked_val:
            for tab in ("runs", "sandbox", "candidates"):
                r = self.client.get(f"/dashboard/eval?tab={tab}", headers=self.admin_headers)
                self.assertEqual(r.status_code, 200, msg=tab)
            r_sb = self.client.post(
                "/dashboard/eval/sandbox",
                headers=self.admin_headers,
                data={"question": "图书续借", "msg_type": "text", "fixture_kind": "none"},
            )
            self.assertEqual(r_sb.status_code, 200)
            self.assertEqual(mocked_val.call_count, 0)

        # 2) GET /dashboard/eval?tab=sandbox&q=... prefills the sandbox question textarea
        prefilled = self.client.get(
            "/dashboard/eval?tab=sandbox&q=%E9%9D%99%E9%9F%B3%E8%88%B1%E6%80%8E%E4%B9%88%E9%A2%84%E7%BA%A6",
            headers=self.admin_headers,
        )
        self.assertEqual(prefilled.status_code, 200)
        self.assertIn("静音舱怎么预约", prefilled.text)

        # 3) Unexpected non-ValueError exceptions are NOT leaked into 303 ?msg=, and GET msg is truncated to 200 chars
        with mock.patch.object(
            self.workspace,
            "save_case",
            side_effect=OSError("/secret/internal/path/boom"),
        ):
            err_resp = self.client.post(
                "/dashboard/eval/cases/save",
                headers=self.admin_headers,
                data={
                    "case_id": "ui_err_001",
                    "split": "dev",
                    "category": "filter_guard",
                    "intent_group": "ui_err_grp",
                    "question": "测试内部异常不泄露",
                    "expected_action": "emergency",
                },
                follow_redirects=False,
            )
        self.assertEqual(err_resp.status_code, 303)
        self.assertIn("result=error", err_resp.headers["location"])
        self.assertNotIn("secret/internal", err_resp.headers["location"])
        self.assertNotIn("msg=", err_resp.headers["location"])

        long_msg = "A" * 260
        trunc_page = self.client.get(
            f"/dashboard/eval?tab=runs&result=error&msg={long_msg}",
            headers=self.admin_headers,
        )
        self.assertEqual(trunc_page.status_code, 200)
        self.assertIn(f'role="alert">{"A" * 200}</p>', trunc_page.text)
        self.assertNotIn(f'role="alert">{"A" * 201}', trunc_page.text)

        # 4) Externally injected EvalWorkspace is NOT clobbered; router-managed workspace syncs
        # runtime_index_dir & dynamic_corpus_dir under _lock while keeping static index_dir intact.
        rt_index = Path(self._tmp.name) / "hot_runtime_index"
        rt_index.mkdir(parents=True, exist_ok=True)
        (rt_index / "docstore.json").write_text("{}", encoding="utf-8")
        dyn_corpus = Path(self._tmp.name) / "hot_dyn_corpus"
        dyn_corpus.mkdir(parents=True, exist_ok=True)
        self.client.app.state.support_responder = SimpleNamespace(
            corpus_dir=CORPUS_DIR,
            dynamic_corpus_dir=dyn_corpus,
            runtime_index_dir=rt_index,
            knowledge_responder=SimpleNamespace(index_dir=rt_index),
        )
        orig_index_dir = self.workspace.index_dir
        resp_refresh = self.client.get("/dashboard/eval?tab=runs", headers=self.admin_headers)
        self.assertEqual(resp_refresh.status_code, 200)
        self.assertEqual(self.workspace.index_dir, orig_index_dir)

        managed_app = FastAPI()
        managed_app.state.support_pipeline = SimpleNamespace(store=self.store)
        managed_app.include_router(
            create_dashboard_router(
                admin_password="admin-secret-password",
                librarian_password="lib-secret-password",
                public_origin=PUBLIC_ORIGIN,
            )
        )
        managed_client = TestClient(managed_app, base_url=PUBLIC_ORIGIN)
        r_init = managed_client.get("/dashboard/eval?tab=runs", headers=self.admin_headers)
        self.assertEqual(r_init.status_code, 200)
        managed_ws = managed_app.state.eval_workspace
        static_base_idx = managed_ws.index_dir
        self.assertTrue(getattr(managed_app.state, "_eval_workspace_managed", False))

        managed_app.state.support_responder = SimpleNamespace(
            corpus_dir=CORPUS_DIR,
            dynamic_corpus_dir=dyn_corpus,
            runtime_index_dir=rt_index,
            knowledge_responder=SimpleNamespace(index_dir=rt_index),
        )
        r_sync = managed_client.get("/dashboard/eval?tab=runs", headers=self.admin_headers)
        self.assertEqual(r_sync.status_code, 200)
        self.assertEqual(managed_ws.index_dir, static_base_idx)
        self.assertEqual(managed_ws.runtime_index_dir, rt_index)
        self.assertEqual(managed_ws.dynamic_corpus_dir, dyn_corpus)
        self.assertEqual(managed_ws.active_index_dir(), rt_index)

    def test_post_sandbox_preserves_history_and_candidates_tab_badge_counts(self) -> None:
        # Seed 1 report via deterministic run and 2 cached candidates
        run_resp = self.client.post(
            "/dashboard/eval/run",
            headers=self.admin_headers,
            data={"layer": "deterministic", "split": "all", "retry_errors": "0"},
            follow_redirects=False,
        )
        self.assertEqual(run_resp.status_code, 303)
        self.workspace.candidates_path.parent.mkdir(parents=True, exist_ok=True)
        self.workspace.candidates_path.write_text(
            '{"question":"候选\u20281"}\n{"question":"候选\u00852"}\n',
            encoding="utf-8",
        )

        get_sb = self.client.get("/dashboard/eval?tab=sandbox", headers=self.admin_headers)
        self.assertEqual(get_sb.status_code, 200)
        self.assertIn('评测报告 <span class="view-tab-count">1</span>', get_sb.text)
        self.assertIn('异常样本 <span class="view-tab-count">2</span>', get_sb.text)

        post_sb = self.client.post(
            "/dashboard/eval/sandbox",
            headers=self.admin_headers,
            data={"question": "开馆时间", "msg_type": "text", "fixture_kind": "none"},
        )
        self.assertEqual(post_sb.status_code, 200)
        self.assertIn('评测报告 <span class="view-tab-count">1</span>', post_sb.text)
        self.assertIn('异常样本 <span class="view-tab-count">2</span>', post_sb.text)

    def test_eval_run_form_renders_concurrency_and_forwards_selection_plus_error_badges(self) -> None:
        import json
        from unittest import mock

        page = self.client.get("/dashboard/eval?tab=runs", headers=self.admin_headers)
        self.assertEqual(page.status_code, 200)
        self.assertIn('name="concurrency"', page.text)
        self.assertIn("串行防限流（默认）", page.text)

        with mock.patch.object(
            self.workspace,
            "run_sync_or_start_job",
            return_value=(None, {"job_id": "job-1"}),
        ) as spy_run:
            resp = self.client.post(
                "/dashboard/eval/run",
                headers=self.admin_headers,
                data={
                    "layer": "e2e",
                    "split": "dev",
                    "concurrency": "1",
                    "retry_errors": "2",
                },
                follow_redirects=False,
            )
        self.assertEqual(resp.status_code, 303)
        spy_run.assert_called_once_with(
            layer="e2e",
            split="dev",
            retry_errors=2,
            concurrency=1,
            use_judge=False,
        )

        # Report with exact decision_error_code & tier2_error_code renders badges in HTML
        self.workspace.reports_dir.mkdir(parents=True, exist_ok=True)
        (self.workspace.reports_dir / "20261201-163000-dev-e2e.json").write_text(
            json.dumps(
                {
                    "layer": "e2e",
                    "split": "dev",
                    "passed": False,
                    "incomplete": True,
                    "total_cases": 1,
                    "evaluated": 0,
                    "passed_cases": 0,
                    "failed_cases": 0,
                    "infra_errors": 1,
                    "cases": [
                        {
                            "case_id": "eval_001",
                            "split": "dev",
                            "category": "answer",
                            "status": "infra_error",
                            "question": "测试限流",
                            "expected_action": "answer",
                            "actual_action": "infra_error",
                            "stage_path": "tier2_error_fallback",
                            "decision_route": "error",
                            "decision_error_code": "http_429",
                            "tier2_error_code": "llm_synthesis_failed:http_429",
                            "reasons": [
                                "upstream infrastructure error (stage_path=tier2_error_fallback, decision_route=error, decision_error=http_429, tier2_error=llm_synthesis_failed:http_429)"
                            ],
                        }
                    ],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        diag_page = self.client.get(
            "/dashboard/eval?tab=runs&report=20261201-163000-dev-e2e",
            headers=self.admin_headers,
        )
        self.assertEqual(diag_page.status_code, 200)
        self.assertIn("Decision错误: http_429", diag_page.text)
        self.assertIn("Tier2错误: llm_synthesis_failed:http_429", diag_page.text)

    def test_eval_progress_script_embedded_on_all_tabs_and_starts_polling_after_soft_nav(self) -> None:
        import hashlib
        import json
        import re
        import shutil
        import subprocess
        from support_backend.dashboard import (
            _EVAL_PROGRESS_SCRIPT,
            _EVAL_SCRIPT_SHA256,
            _SOFT_NAV_SCRIPT,
        )

        expected_eval_sha = f"'sha256-{_EVAL_SCRIPT_SHA256}'"

        # 1) When idle, every /dashboard/eval tab and POST /dashboard/eval/sandbox embeds
        # _EVAL_PROGRESS_SCRIPT with its matching CSP hash while omitting #eval-live-progress.
        idle_responses: list[tuple[str, object]] = [
            (f"GET tab={tab}", self.client.get(f"/dashboard/eval?tab={tab}", headers=self.admin_headers))
            for tab in ("runs", "cases", "sandbox", "candidates")
        ]
        idle_responses.append(
            (
                "POST sandbox",
                self.client.post(
                    "/dashboard/eval/sandbox",
                    headers=self.admin_headers,
                    data={"question": "图书续借", "msg_type": "text", "fixture_kind": "none"},
                ),
            )
        )
        for label, resp in idle_responses:
            with self.subTest(endpoint=label):
                self.assertEqual(resp.status_code, 200)
                scripts = re.findall(r"<script>([\s\S]*?)</script>", resp.text)
                self.assertTrue(_EVAL_PROGRESS_SCRIPT in scripts, msg=f"{label} missing _EVAL_PROGRESS_SCRIPT")
                csp = resp.headers.get("content-security-policy", "")
                self.assertIn(expected_eval_sha, csp)
                for src in scripts:
                    digest = base64.b64encode(hashlib.sha256(src.encode("utf-8")).digest()).decode("ascii")
                    self.assertIn(f"'sha256-{digest}'", csp)
                self.assertNotIn('id="eval-live-progress"', resp.text)

        # 2) Start an active background eval job, load tab=cases first, then soft-navigate to tab=runs.
        self.workspace._running_job = {
            "job_id": "job-softnav-01",
            "layer": "e2e",
            "split": "dev",
            "total_cases": 20,
            "completed": 7,
            "pct": 35.0,
            "passed": 6,
            "failed": 1,
            "infra_errors": 0,
            "elapsed_seconds": 14.5,
            "eta_seconds": 27.0,
            "current_case_id": "eval_007",
            "current_question": "图书馆什么时候开馆？",
            "last_status": "pass",
            "last_stage_path": "tier1_preset",
            "last_duration_ms": 88.0,
            "recent_events": [
                {
                    "case_id": "eval_007",
                    "question": "图书馆什么时候开馆？",
                    "status": "pass",
                    "stage_path": "tier1_preset",
                    "duration_ms": 88.0,
                }
            ],
            "started_at_utc8": "2026-12-05 14:00:00",
            "status": "running",
            "error": "",
        }
        cases_resp = self.client.get("/dashboard/eval?tab=cases", headers=self.admin_headers)
        runs_resp = self.client.get("/dashboard/eval?tab=runs", headers=self.admin_headers)
        status_payload = self.client.get("/dashboard/eval/status", headers=self.admin_headers).json()

        self.assertEqual(cases_resp.status_code, 200)
        self.assertEqual(runs_resp.status_code, 200)
        self.assertNotIn('id="eval-live-progress"', cases_resp.text)
        self.assertIn('id="eval-live-progress" data-running="1"', runs_resp.text)

        # Every inline <script> on tab=cases must be permitted by its CSP header.
        cases_scripts = re.findall(r"<script>([\s\S]*?)</script>", cases_resp.text)
        cases_csp = cases_resp.headers.get("content-security-policy", "")
        for src in cases_scripts:
            digest = base64.b64encode(hashlib.sha256(src.encode("utf-8")).digest()).decode("ascii")
            self.assertIn(f"'sha256-{digest}'", cases_csp)

        page_scripts = [s for s in cases_scripts if s in (_SOFT_NAV_SCRIPT, _EVAL_PROGRESS_SCRIPT)]
        self.assertEqual(page_scripts, [_SOFT_NAV_SCRIPT, _EVAL_PROGRESS_SCRIPT])

        node_bin = shutil.which("node")
        self.assertIsNotNone(node_bin, "node is required to validate eval soft-nav progress polling")

        harness = r"""
const fs = require('fs');
const payload = JSON.parse(fs.readFileSync(0, 'utf8'));

function mkClassList() {
  const set = new Set();
  return {
    add(...xs) { xs.forEach((x) => set.add(x)); },
    remove(...xs) { xs.forEach((x) => set.delete(x)); },
    toggle(x, f) { const on = f === undefined ? !set.has(x) : !!f; if (on) set.add(x); else set.delete(x); return on; },
    contains(x) { return set.has(x); },
  };
}

function mkEl(tag, opts) {
  opts = opts || {};
  const el = {
    nodeType: 1,
    tagName: tag.toUpperCase(),
    id: opts.id || '',
    className: opts.className || '',
    classList: mkClassList(),
    attributes: Object.assign({}, opts.attrs || {}),
    href: opts.href || '',
    textContent: opts.textContent || '',
    style: { props: {}, setProperty(k, v) { this.props[k] = v; } },
    parentNode: null,
    children: [],
    get firstChild() { return this.children[0] || null; },
    get firstElementChild() { return this.children[0] || null; },
    get nextSibling() {
      if (!this.parentNode) return null;
      const idx = this.parentNode.children.indexOf(this);
      return idx >= 0 ? (this.parentNode.children[idx + 1] || null) : null;
    },
    getAttribute(k) { return k in this.attributes ? this.attributes[k] : null; },
    setAttribute(k, v) { this.attributes[k] = String(v); },
    removeAttribute(k) { delete this.attributes[k]; },
    hasAttribute(k) { return k in this.attributes; },
    appendChild(child) {
      if (child.parentNode) child.parentNode.removeChild(child);
      child.parentNode = this;
      this.children.push(child);
      return child;
    },
    removeChild(child) {
      const idx = this.children.indexOf(child);
      if (idx >= 0) { this.children.splice(idx, 1); child.parentNode = null; }
      return child;
    },
    matches(sel) {
      return sel.split(',').some((raw) => {
        const s = raw.trim();
        if (s === '.view-tabs a[href]') return this.tagName === 'A' && !!this.href && !!this.closest('.view-tabs');
        if (s === '.view-tabs' || s === '.view-tabs,.rag-tabs') return this.classList.contains('view-tabs');
        if (s === 'a[href]') return this.tagName === 'A' && !!this.href;
        if (s.startsWith('.')) return this.classList.contains(s.slice(1));
        return false;
      });
    },
    closest(sel) {
      let cur = this;
      while (cur) {
        if (cur.matches(sel)) return cur;
        cur = cur.parentNode;
      }
      return null;
    },
    querySelectorAll(sel) {
      const out = [];
      (function walk(node) {
        node.children.forEach((c) => {
          if (c.matches(sel)) out.push(c);
          walk(c);
        });
      })(this);
      return out;
    },
    findById(id) {
      if (this.id === id) return this;
      for (const c of this.children) {
        const hit = c.findById(id);
        if (hit) return hit;
      }
      return null;
    },
  };
  if (el.className) el.className.split(/\s+/).filter(Boolean).forEach((c) => el.classList.add(c));
  return el;
}

function buildMainFromHtml(html) {
  const main = mkEl('main', { id: 'main-content' });
  const tabs = mkEl('nav', { className: 'view-tabs' });
  tabs.appendChild(mkEl('a', { href: 'https://example.test/dashboard/eval?tab=runs' }));
  tabs.appendChild(mkEl('a', { href: 'https://example.test/dashboard/eval?tab=cases' }));
  main.appendChild(tabs);
  if (html.includes('id="eval-live-progress" data-running="1"')) {
    const box = mkEl('div', { id: 'eval-live-progress', attrs: { 'data-running': '1' } });
    box.appendChild(mkEl('span', { id: 'eval-prog-bar' }));
    box.appendChild(mkEl('strong', { id: 'eval-prog-label' }));
    box.appendChild(mkEl('span', { id: 'eval-prog-time' }));
    box.appendChild(mkEl('span', { id: 'eval-prog-pass' }));
    box.appendChild(mkEl('span', { id: 'eval-prog-fail' }));
    box.appendChild(mkEl('span', { id: 'eval-prog-infra' }));
    box.appendChild(mkEl('span', { id: 'eval-prog-last' }));
    box.appendChild(mkEl('ul', { id: 'eval-prog-feed' }));
    main.appendChild(box);
  }
  return main;
}

const mainEl = buildMainFromHtml(payload.casesHtml);
const winListeners = {};
const docListeners = {};
const fetched = [];
const swappedUrls = [];
const activeTimers = new Set();
let nextTimerId = 1;
let clearedCount = 0;

function updateLocation(url) {
  const u = new URL(url, 'https://example.test');
  global.location.href = u.href;
  global.location.origin = u.origin;
  global.location.pathname = u.pathname;
  global.location.search = u.search;
  global.location.hash = u.hash;
}

global.location = {
  href: 'https://example.test/dashboard/eval?tab=cases',
  origin: 'https://example.test',
  pathname: '/dashboard/eval',
  search: '?tab=cases',
  hash: '',
  assign(u) { updateLocation(u); },
};
global.history = { pushState(_st, _t, url) { updateLocation(url); } };
global.CustomEvent = function CustomEvent(type, init) {
  this.type = type;
  this.detail = init ? init.detail : null;
};
global.AbortController = function AbortController() {
  this.signal = {};
  this.abort = () => {};
};
global.DOMParser = function DOMParser() {
  this.parseFromString = (html) => {
    const parsedMain = buildMainFromHtml(html);
    return {
      title: '评测工作台',
      getElementById(id) { return id === 'main-content' ? parsedMain : null; },
    };
  };
};
global.setTimeout = (_fn, ms) => {
  if (ms === 1500) {
    const id = nextTimerId++;
    activeTimers.add(id);
    return id;
  }
  return 0;
};
global.clearTimeout = (id) => {
  if (activeTimers.delete(id)) clearedCount += 1;
};
global.fetch = (url) => {
  fetched.push(url);
  if (url === '/dashboard/eval/status') {
    return Promise.resolve({
      ok: true,
      status: 200,
      json: () => Promise.resolve(payload.statusPayload),
    });
  }
  const html = url.includes('tab=runs') ? payload.runsHtml : payload.casesHtml;
  const fullUrl = new URL(url, 'https://example.test').href;
  return Promise.resolve({
    ok: true,
    status: 200,
    url: fullUrl,
    text: () => Promise.resolve(html),
  });
};
global.window = {
  fetch: global.fetch,
  DOMParser: global.DOMParser,
  AbortController: global.AbortController,
  addEventListener(ev, fn) { (winListeners[ev] = winListeners[ev] || []).push(fn); },
  dispatchEvent(ev) {
    if (ev && ev.type === 'dashboard:content-swapped') swappedUrls.push(ev.detail.url);
    (winListeners[ev.type] || []).forEach((fn) => fn(ev));
  },
};
global.document = {
  title: '评测工作台',
  getElementById(id) { return mainEl.findById(id); },
  createElement(tag) { return mkEl(tag); },
  querySelector() { return null; },
  querySelectorAll() { return []; },
  addEventListener(ev, fn) { (docListeners[ev] = docListeners[ev] || []).push(fn); },
};

// Execute scripts actually emitted by GET /dashboard/eval?tab=cases
payload.pageScripts.forEach((src) => eval(src));

async function flush() {
  for (let i = 0; i < 12; i++) await Promise.resolve();
}

function clickLink(target) {
  const ev = { defaultPrevented: false, button: 0, target, preventDefault() { this.defaultPrevented = true; } };
  (docListeners.click || []).forEach((fn) => fn(ev));
}

(async () => {
  await flush();
  const initialStatusPolls = fetched.filter((u) => u === '/dashboard/eval/status').length;
  const initialActiveTimers = activeTimers.size;

  // Click '评测报告' tab -> soft-nav swaps #main-content to tab=runs (without executing scripts from fetched HTML)
  const runsTab = mainEl.querySelectorAll('.view-tabs a[href]').find((a) => a.href.includes('tab=runs'));
  clickLink(runsTab);
  await flush();

  const afterRunsStatusPolls = fetched.filter((u) => u === '/dashboard/eval/status').length;
  const afterRunsActiveTimers = activeTimers.size;
  const progLabel = mainEl.findById('eval-prog-label') ? mainEl.findById('eval-prog-label').textContent : '';
  const progBarW = mainEl.findById('eval-prog-bar') ? mainEl.findById('eval-prog-bar').style.props['--w'] : '';
  const feedCount = mainEl.findById('eval-prog-feed') ? mainEl.findById('eval-prog-feed').children.length : 0;

  // Click '评测集管理' tab -> soft-nav swaps back to tab=cases and stops polling timer
  const casesTab = mainEl.querySelectorAll('.view-tabs a[href]').find((a) => a.href.includes('tab=cases'));
  clickLink(casesTab);
  await flush();

  console.log(JSON.stringify({
    initialStatusPolls,
    initialActiveTimers,
    swappedUrls,
    afterRunsStatusPolls,
    afterRunsActiveTimers,
    progLabel,
    progBarW,
    feedCount,
    timersAfterLeavingRuns: activeTimers.size,
    clearedCount,
  }));
})();
"""
        raw = subprocess.run(
            [node_bin, "-e", harness],
            input=json.dumps(
                {
                    "pageScripts": page_scripts,
                    "casesHtml": cases_resp.text,
                    "runsHtml": runs_resp.text,
                    "statusPayload": status_payload,
                }
            ),
            text=True,
            capture_output=True,
            check=True,
            timeout=10,
        ).stdout
        out = json.loads(raw)

        self.assertEqual(out["initialStatusPolls"], 0)
        self.assertEqual(out["initialActiveTimers"], 0)
        self.assertEqual(out["swappedUrls"], ["/dashboard/eval?tab=runs", "/dashboard/eval?tab=cases"])
        self.assertEqual(out["afterRunsStatusPolls"], 1)
        self.assertEqual(out["afterRunsActiveTimers"], 1)
        self.assertEqual(out["progLabel"], "已完成 7 / 20 题（35.0%）")
        self.assertEqual(out["progBarW"], "35.0%")
        self.assertEqual(out["feedCount"], 1)
        self.assertEqual(out["timersAfterLeavingRuns"], 0)
        self.assertEqual(out["clearedCount"], 1)


if __name__ == "__main__":
    unittest.main()
