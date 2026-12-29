"""Route-level tests for `/dashboard/admin/models*` RBAC, CSRF, provider/model/slot CRUD, key masking, and live probe."""

from __future__ import annotations

import os
import re
import stat
import unittest
from support_backend.model_config import (
    SLOT_TIER1_DECISION,
    SLOT_TIER2_RAG_CHAT,
    ModelRegistry,
    SlotConfig,
)

if __package__:
    from tests._dashboard_models_routes_fixtures import (
        _TestDashboardModelsRoutesSupport,
        _basic_auth,
    )
else:
    from _dashboard_models_routes_fixtures import (
        _TestDashboardModelsRoutesSupport,
        _basic_auth,
    )

class TestDashboardModelsRoutes(_TestDashboardModelsRoutesSupport):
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

    def test_provider_save_requires_https_outside_loopback(self) -> None:
        form = {
            "id": "p1", "name": "External provider", "protocol": "openai_responses",
            "base_url": "http://provider.example.com/v1", "api_key": "sk-test-key", "enabled": "1",
        }
        self.client.post("/dashboard/admin/models/provider/save", headers=self.admin_headers, data=form)
        self.assertFalse(self.cfg_path.exists())

        form["base_url"] = "https://provider.example.com/v1"
        saved = self.client.post(
            "/dashboard/admin/models/provider/save", headers=self.admin_headers, data=form, follow_redirects=False,
        )
        self.assertEqual(saved.status_code, 303)
        self.assertIn("result=provider-saved", saved.headers["location"])
        self.assertEqual(self.registry.get_config().provider_map()["p1"].base_url, form["base_url"])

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

        before = self.registry.get_config().slots
        r_clear = self.client.post(
            "/dashboard/admin/models/slots",
            headers=self.admin_headers,
            data={"slot_tier2_rag_chat_primary": "", "slot_tier1_decision_fallback1": ""},
            follow_redirects=False,
        )
        self.assertEqual(r_clear.status_code, 303)
        self.assertIn("result=slots-saved", r_clear.headers["location"])
        persisted_slots = ModelRegistry(self.cfg_path, env={}).get_config().slots
        self.assertEqual(persisted_slots, {**before, SLOT_TIER2_RAG_CHAT: SlotConfig()})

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

    def test_slot_save_requires_canonical_primary_field(self) -> None:
        for data in ({}, {"slot_tier1_decision_fallback1": "model"}, {"slot_unknown_primary": "model"}):
            with self.subTest(data=data):
                resp = self.client.post(
                    "/dashboard/admin/models/slots",
                    headers={**self.admin_headers, "Content-Type": "application/x-www-form-urlencoded"},
                    data=data,
                    follow_redirects=False,
                )
                self.assertEqual(resp.status_code, 400)

    def test_slot_save_preserves_fallbacks_beyond_visible_fields(self) -> None:
        self.registry.upsert_provider(
            provider_id="p_chat",
            name="Chat provider",
            protocol="openai_chat",
            base_url="https://models.example.com/v1",
            api_key="test-key",
        )
        for model_id in ("m_primary", "m_fallback1", "m_fallback2", "m_fallback3"):
            self.registry.upsert_model(
                {
                    "id": model_id,
                    "name": model_id,
                    "provider_id": "p_chat",
                    "model_name": model_id,
                    "capabilities": ["chat"],
                }
            )
        self.registry.update_slots(
            {
                SLOT_TIER2_RAG_CHAT: {
                    "primary": "m_primary",
                    "fallbacks": ["m_fallback1", "m_fallback2", "m_fallback3"],
                }
            }
        )

        page = self.client.get("/dashboard/admin/models", headers=self.admin_headers)
        self.assertEqual(page.status_code, 200)
        self.assertIn('name="slot_tier2_rag_chat_fallback1"', page.text)
        self.assertIn('value="m_fallback1" selected', page.text)
        self.assertIn('name="slot_tier2_rag_chat_fallback2"', page.text)
        self.assertIn('value="m_fallback2" selected', page.text)
        self.assertNotIn('name="slot_tier2_rag_chat_fallback3"', page.text)

        saved = self.client.post(
            "/dashboard/admin/models/slots",
            headers=self.admin_headers,
            data={
                "slot_tier2_rag_chat_primary": "m_primary",
                "slot_tier2_rag_chat_fallback1": "m_fallback1",
                "slot_tier2_rag_chat_fallback2": "m_fallback2",
            },
            follow_redirects=False,
        )
        self.assertEqual(saved.status_code, 303)
        self.assertEqual(
            ModelRegistry(self.cfg_path, env={}).get_config().slots[SLOT_TIER2_RAG_CHAT],
            SlotConfig("m_primary", ("m_fallback1", "m_fallback2", "m_fallback3")),
        )
        self.assertEqual(
            [model.id for model in self.registry.resolve_slot(SLOT_TIER2_RAG_CHAT)],
            ["m_primary", "m_fallback1", "m_fallback2", "m_fallback3"],
        )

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
        self.assertEqual(r_err.headers["location"], "/dashboard/admin/models?result=error&edit_slot=tier1_decision")
        retry = self.client.get(r_err.headers["location"], headers=self.admin_headers)
        self.assertEqual(retry.status_code, 200)
        auto_open_dialogs = r'<dialog [^>]*id="([^"]+)"[^>]*data-auto-open'
        self.assertEqual(re.findall(auto_open_dialogs, retry.text), ["slot-editor-tier1_decision"])
        self.assertNotIn("/var/lib/secret", retry.text)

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
            r_multi = self.client.post(
                "/dashboard/admin/models/slots",
                headers=self.admin_headers,
                data={"slot_tier1_decision_primary": "", "slot_tier2_rag_chat_primary": ""},
                follow_redirects=False,
            )
        self.assertEqual(r_val.status_code, 303)
        self.assertIn("edit_slot=tier1_decision&msg=", r_val.headers["location"])
        self.assertEqual(r_multi.status_code, 303)
        self.assertTrue(r_multi.headers["location"].startswith("/dashboard/admin/models?result=error&msg="))
        multi_retry = self.client.get(r_multi.headers["location"], headers=self.admin_headers)
        self.assertEqual(multi_retry.status_code, 200)
        self.assertNotRegex(multi_retry.text, auto_open_dialogs)
        self.assertIn('role="alert">槽位配置无效</p>', multi_retry.text)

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
    from test_dashboard_models_routes_hot_activation_and_custom_models import TestDashboardModelsRoutesHotActivationAndCustomModels as _TestDashboardModelsRoutesHotActivationAndCustomModels
    unittest.main()
