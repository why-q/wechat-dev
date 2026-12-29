from __future__ import annotations

import base64
from pathlib import Path
import tempfile
import unittest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from support_backend.dashboard import create_dashboard_router
from support_backend.db import SupportStore
from support_backend.decision_client import DecisionAnswer
from support_backend.llm_client import UnifiedModelRouter
from support_backend.model_config import ModelRegistry

PUBLIC_ORIGIN = "https://wechat-dev.997881.xyz"

def _basic_auth(username: str, password: str) -> str:
    token = base64.b64encode(f"{username}:{password}".encode("utf-8")).decode("ascii")
    return f"Basic {token}"

class _TestDashboardModelsRoutesSupport(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        tmp_path = Path(self._tmp.name)
        self.store = SupportStore(tmp_path / "support.db", merge_enabled=False)
        self.cfg_path = tmp_path / "models.json"
        self.registry = ModelRegistry(self.cfg_path, env={})
        self.router = UnifiedModelRouter(
            self.registry,
            chat_caller=lambda *a, **kw: "ok",
            systemone_caller=lambda *a, **kw: ({"route": DecisionAnswer(choice="public_qa", confidence=0.95)}, 88),
        )
        app = FastAPI()
        app.state.support_store = self.store
        app.state.model_registry = self.registry
        app.state.model_router = self.router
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
