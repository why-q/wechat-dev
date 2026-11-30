"""Route-level tests for `/dashboard/eval` RBAC, CSRF, runs, cases CRUD, sandbox probe, and candidate scan."""

from __future__ import annotations

import base64
from pathlib import Path
import tempfile
import unittest

from fastapi import FastAPI
from fastapi.testclient import TestClient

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
        self.assertIn("60", page.text)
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


if __name__ == "__main__":
    unittest.main()
