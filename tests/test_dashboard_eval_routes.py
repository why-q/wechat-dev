"""Route-level tests for `/dashboard/eval` RBAC, CSRF, runs, cases CRUD, sandbox probe, and candidate scan."""

from __future__ import annotations

import base64
from pathlib import Path
import tempfile
import unittest

from fastapi import FastAPI
from fastapi.testclient import TestClient

from support_backend.eval_schema import load_eval_cases
from support_backend.dashboard import create_dashboard_router
from support_backend.db import SupportStore
from support_backend.eval_workspace import EvalWorkspace

REPO_ROOT = Path(__file__).resolve().parents[1]
CORPUS_DIR = REPO_ROOT / "rag-poc" / "corpus"
V1_CASES = REPO_ROOT / "data" / "eval" / "eval_cases.v1.jsonl"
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
            "save_custom_case",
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
            '{"question":"候选1"}\n{"question":"候选2"}\n',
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


if __name__ == "__main__":
    unittest.main()
