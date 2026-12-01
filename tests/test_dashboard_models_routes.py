"""Route-level tests for `/dashboard/admin/models*` RBAC, CSRF, provider/model/slot CRUD, key masking, and live probe."""

from __future__ import annotations

import base64
import os
from pathlib import Path
import stat
import tempfile
import unittest

from fastapi import FastAPI
from fastapi.testclient import TestClient

from support_backend.dashboard import create_dashboard_router
from support_backend.db import SupportStore
from support_backend.decision_client import DecisionAnswer
from support_backend.llm_client import UnifiedModelRouter
from support_backend.model_config import SLOT_TIER1_DECISION, SLOT_TIER2_RAG_CHAT, ModelRegistry

PUBLIC_ORIGIN = "https://wechat-dev.997881.xyz"


def _basic_auth(username: str, password: str) -> str:
    token = base64.b64encode(f"{username}:{password}".encode("utf-8")).decode("ascii")
    return f"Basic {token}"


class TestDashboardModelsRoutes(unittest.TestCase):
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
        self._tmp.cleanup()

    def test_rbac_and_csrf_protection(self) -> None:
        self.assertEqual(self.client.get("/dashboard/admin/models", headers=self.lib_headers).status_code, 403)
        self.assertEqual(self.client.get("/dashboard/admin/models", headers=self.admin_headers).status_code, 200)

        bad_origin = {
            "Authorization": _basic_auth("admin", "admin-secret-password"),
            "Origin": "https://evil.example.com",
        }
        resp = self.client.post(
            "/dashboard/admin/models/slots",
            headers=bad_origin,
            data={"slot_tier1_decision_primary": ""},
            follow_redirects=False,
        )
        self.assertEqual(resp.status_code, 403)

    def test_full_provider_model_slot_and_probe_lifecycle(self) -> None:
        # 1. Create two providers (systemone + openai_chat)
        r_p1 = self.client.post(
            "/dashboard/admin/models/provider/save",
            headers=self.admin_headers,
            data={
                "id": "sys1",
                "name": "SystemOne 主网关",
                "protocol": "systemone",
                "base_url": "https://sys1.example.com",
                "api_key": "sk-sys1-topsecret-1111",
                "default_timeout_seconds": "3.0",
                "enabled": "1",
            },
            follow_redirects=False,
        )
        self.assertEqual(r_p1.status_code, 303)
        self.assertIn("result=provider-saved", r_p1.headers["location"])
        self.assertEqual(stat.S_IMODE(os.stat(self.cfg_path).st_mode), 0o600)

        r_p2 = self.client.post(
            "/dashboard/admin/models/provider/save",
            headers=self.admin_headers,
            data={
                "id": "openai_backup",
                "name": "OpenAI 备用网关",
                "protocol": "openai_chat",
                "base_url": "https://backup.example.com/v1",
                "api_key": "sk-backup-topsecret-2222",
                "default_timeout_seconds": "20",
                "enabled": "1",
            },
            follow_redirects=False,
        )
        self.assertEqual(r_p2.status_code, 303)

        # Plaintext API keys MUST NEVER appear in HTML
        page = self.client.get("/dashboard/admin/models", headers=self.admin_headers)
        self.assertEqual(page.status_code, 200)
        self.assertNotIn("sk-sys1-topsecret-1111", page.text)
        self.assertNotIn("sk-backup-topsecret-2222", page.text)
        self.assertIn("sk-s••••1111", page.text)
        self.assertIn("sk-b••••2222", page.text)

        # 2. Save two models (decision + chat with reasoning_effort=high)
        r_m1 = self.client.post(
            "/dashboard/admin/models/model/save",
            headers=self.admin_headers,
            data={
                "id": "m_sys1",
                "name": "Decision Preview",
                "provider_id": "sys1",
                "model_name": "decision-model-preview",
                "cap": ["decision"],
                "reasoning_effort": "default",
                "reasoning_style": "none",
                "enabled": "1",
            },
            follow_redirects=False,
        )
        self.assertEqual(r_m1.status_code, 303)
        self.assertIn("result=model-saved", r_m1.headers["location"])

        r_m2 = self.client.post(
            "/dashboard/admin/models/model/save",
            headers=self.admin_headers,
            data={
                "id": "m_chat_high",
                "name": "Chat High Reasoning",
                "provider_id": "openai_backup",
                "model_name": "gpt-5-mini",
                "cap": ["chat"],
                "reasoning_effort": "high",
                "reasoning_style": "openai_reasoning_effort",
                "timeout_seconds": "25",
                "enabled": "1",
            },
            follow_redirects=False,
        )
        self.assertEqual(r_m2.status_code, 303)
        self.assertIn("result=model-saved", r_m2.headers["location"])

        # 3. Configure slots: tier1_decision primary=m_sys1, fallback1=m_chat_high!
        r_slots = self.client.post(
            "/dashboard/admin/models/slots",
            headers=self.admin_headers,
            data={
                "slot_tier1_decision_primary": "m_sys1",
                "slot_tier1_decision_fallback1": "m_chat_high",
                "slot_tier1_decision_fallback2": "",
                "slot_tier2_rag_chat_primary": "m_chat_high",
                "slot_tier2_rag_chat_fallback1": "",
                "slot_tier2_rag_chat_fallback2": "",
                "slot_preset_workflow_primary": "m_chat_high",
                "slot_eval_judge_primary": "m_chat_high",
                "slot_rag_embedding_primary": "",
            },
            follow_redirects=False,
        )
        self.assertEqual(r_slots.status_code, 303)
        self.assertIn("result=slots-saved", r_slots.headers["location"])

        dec_chain = self.registry.resolve_slot(SLOT_TIER1_DECISION)
        self.assertEqual([m.id for m in dec_chain], ["m_sys1", "m_chat_high"])
        rag_chain = self.registry.resolve_slot(SLOT_TIER2_RAG_CHAT)
        self.assertEqual([m.id for m in rag_chain], ["m_chat_high"])
        self.assertEqual(rag_chain[0].model.reasoning_effort, "high")

        # 4. Probe model via UI button
        r_probe = self.client.post(
            "/dashboard/admin/models/probe",
            headers=self.admin_headers,
            data={"model_id": "m_chat_high"},
        )
        self.assertEqual(r_probe.status_code, 200)
        self.assertIn("OpenAI Chat 连通正常", r_probe.text)

        # 5. Delete model and verify slot cleanup
        r_del = self.client.post(
            "/dashboard/admin/models/model/delete",
            headers=self.admin_headers,
            data={"model_id": "m_sys1"},
            follow_redirects=False,
        )
        self.assertEqual(r_del.status_code, 303)
        self.assertIn("result=model-deleted", r_del.headers["location"])
        self.assertEqual([m.id for m in self.registry.resolve_slot(SLOT_TIER1_DECISION)], ["m_chat_high"])

    def test_unexpected_exception_sanitized_and_get_msg_truncated(self) -> None:
        from unittest import mock

        with mock.patch.object(
            self.registry,
            "update_slots",
            side_effect=OSError("/var/lib/secret/models.json permission denied"),
        ):
            r_err = self.client.post(
                "/dashboard/admin/models/slots",
                headers=self.admin_headers,
                data={"slot_tier1_decision_primary": ""},
                follow_redirects=False,
            )
        self.assertEqual(r_err.status_code, 303)
        self.assertEqual(r_err.headers["location"], "/dashboard/admin/models?result=error")

        # ValueError validation detail IS still surfaced
        with mock.patch.object(
            self.registry,
            "update_slots",
            side_effect=ValueError("槽位配置无效"),
        ):
            r_val = self.client.post(
                "/dashboard/admin/models/slots",
                headers=self.admin_headers,
                data={"slot_tier1_decision_primary": ""},
                follow_redirects=False,
            )
        self.assertEqual(r_val.status_code, 303)
        self.assertIn("msg=", r_val.headers["location"])

        # GET ?msg= truncated to 200 chars
        long_msg = "M" * 260
        page = self.client.get(
            f"/dashboard/admin/models?result=error&msg={long_msg}",
            headers=self.admin_headers,
        )
        self.assertEqual(page.status_code, 200)
        self.assertIn(f'role="alert">{"M" * 200}</p>', page.text)
        self.assertNotIn(f'role="alert">{"M" * 201}', page.text)


if __name__ == "__main__":
    unittest.main()
