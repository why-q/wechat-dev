"""Route-level tests for `/dashboard/eval` RBAC, CSRF, runs, cases CRUD, sandbox probe, and candidate scan."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import replace
import io
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import zipfile
from support_backend import dashboard as dashboard_module
from support_backend.eval_schema import (
    EvalCase,
    EvidenceRef,
    load_eval_cases,
    serialize_eval_cases_jsonl,
)
from tests.test_history_restore_transaction import _write_asset_manifest

if __package__:
    from tests._dashboard_eval_routes_fixtures import (
        V1_CASES,
        _TestDashboardEvalRoutesSupport,
        _basic_auth,
    )
else:
    from _dashboard_eval_routes_fixtures import (
        V1_CASES,
        _TestDashboardEvalRoutesSupport,
        _basic_auth,
    )

class TestDashboardEvalRoutes(_TestDashboardEvalRoutesSupport):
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

if __name__ == "__main__":
    from test_dashboard_eval_routes_sandbox_and_run_status import TestDashboardEvalRoutesSandboxAndRunStatus as _TestDashboardEvalRoutesSandboxAndRunStatus
    from test_dashboard_eval_routes_progress_client import TestDashboardEvalRoutesProgressClient as _TestDashboardEvalRoutesProgressClient
    unittest.main()
