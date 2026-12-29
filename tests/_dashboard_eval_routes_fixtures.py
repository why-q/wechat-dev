from __future__ import annotations

import base64
import io
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import zipfile
from fastapi import FastAPI
from fastapi.testclient import TestClient
from support_backend.dashboard import create_dashboard_router
from support_backend.db import SupportStore
from support_backend.eval_schema import (
    DEFAULT_EVAL_CASES_PATH,
    EvalCase,
    load_eval_cases,
    serialize_eval_cases_jsonl,
)
from support_backend.eval_workspace import EvalWorkspace

REPO_ROOT = Path(__file__).resolve().parents[1]

CORPUS_DIR = REPO_ROOT / "rag-poc" / "corpus"

V1_CASES = DEFAULT_EVAL_CASES_PATH

PUBLIC_ORIGIN = "https://wechat-dev.997881.xyz"

def _basic_auth(username: str, password: str) -> str:
    token = base64.b64encode(f"{username}:{password}".encode("utf-8")).decode("ascii")
    return f"Basic {token}"

class _TestDashboardEvalRoutesSupport(unittest.TestCase):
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
