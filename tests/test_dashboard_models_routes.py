"""Route-level tests for `/dashboard/admin/models*` RBAC, CSRF, provider/model/slot CRUD, key masking, and live probe."""

from __future__ import annotations

import base64
import os
from pathlib import Path
import re
import stat
import tempfile
import unittest

from fastapi import FastAPI
from fastapi.testclient import TestClient

from support_backend.dashboard import create_dashboard_router
from support_backend.db import SupportStore
from support_backend.decision_client import DecisionAnswer
from support_backend.llm_client import UnifiedModelRouter
from support_backend.model_config import SLOT_TIER1_DECISION, SLOT_TIER2_RAG_CHAT, ModelRegistry, SlotConfig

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
        self.store.close()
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

    def test_saving_rag_embedding_hot_activates_cold_started_tier2_responder(self) -> None:
        import asyncio
        from unittest import mock
        from support_backend.filters import classify_message
        from support_backend.knowledge import Tier2Result
        from support_backend.presets import PresetCatalog
        from support_backend.responder import SupportResponder

        tmp_path = Path(self._tmp.name)
        baseline_index = tmp_path / "bundled_index_v2"
        baseline_index.mkdir()
        (baseline_index / "docstore.json").write_text("{}", encoding="utf-8")
        runtime_index = tmp_path / "runtime_index_v2"  # Not yet built on disk

        responder = SupportResponder(
            store=self.store,
            preset_catalog=PresetCatalog(presets=()),
            model_router=self.router,
            knowledge_responder=None,
            clarify_generator=None,
            runtime_index_dir=runtime_index,
            baseline_index_dir=baseline_index,
            tier2_enabled=True,
        )
        self.client.app.state.support_responder = responder

        # Prepare a sample flushed question batch to test live Tier 2 triage before vs after save.
        ing = self.store.ingest_event(
            {"to_user": "gh_lib", "from_user": "o_hot", "msg_type": "text", "msg_id": "hot-1", "content": "静音舱怎么预约"},
            classify_message("text", "静音舱怎么预约"),
        )
        outcome = self.store.prepare_immediate_generation(ing.batch.batch_id, ing.batch.generation)
        assert outcome is not None

        # Cold-start: knowledge_responder is None -> returns tier2_unavailable_fallback.
        before_plan = asyncio.run(responder.triage(outcome))
        self.assertEqual(before_plan.stage_path, "tier2_unavailable_fallback")

        init_calls: list[dict[str, object]] = []

        def fake_t2_ctor(**kwargs):
            init_calls.append(kwargs)
            obj = mock.MagicMock()
            obj.index_dir = Path(kwargs["index_dir"])
            obj.generate_clarify_question = lambda q, p: "请问您咨询哪个校区？"
            obj.query.return_value = Tier2Result(
                outcome="answered",
                reply_text="静音舱可通过图书馆小程序提前预约。",
                source_url="https://www.lib.stu.edu.cn/cabin",
                section_title="静音舱预约",
            )
            return obj

        with mock.patch("support_backend.responder.Tier2KnowledgeResponder", side_effect=fake_t2_ctor):
            # 1) Save provider + embedding model before slot binding -> not ready yet.
            r_prov = self.client.post(
                "/dashboard/admin/models/provider/save",
                headers=self.admin_headers,
                data={
                    "id": "p_emb",
                    "name": "Embedding Gateway",
                    "protocol": "openai_chat",
                    "base_url": "https://emb.example.com/v1",
                    "api_key": "sk-emb-secret-9999",
                    "default_timeout_seconds": "20",
                    "enabled": "1",
                },
                follow_redirects=False,
            )
            self.assertEqual(r_prov.status_code, 303)
            r_mod = self.client.post(
                "/dashboard/admin/models/model/save",
                headers=self.admin_headers,
                data={
                    "id": "m_emb",
                    "name": "BGE M3",
                    "provider_id": "p_emb",
                    "model_name": "BAAI/bge-m3",
                    "cap": ["embedding"],
                    "enabled": "1",
                },
                follow_redirects=False,
            )
            self.assertEqual(r_mod.status_code, 303)
            self.assertIsNone(responder.knowledge_responder)
            self.assertEqual(init_calls, [])

            # 2) Bind rag_embedding slot -> immediately hot-activates against baseline_index_dir
            # without clobbering runtime_index_dir.
            r_slot = self.client.post(
                "/dashboard/admin/models/slots",
                headers=self.admin_headers,
                data={"slot_rag_embedding_primary": "m_emb"},
                follow_redirects=False,
            )
            self.assertEqual(r_slot.status_code, 303)
            self.assertIn("result=slots-saved", r_slot.headers["location"])
            self.assertIsNotNone(responder.knowledge_responder)
            self.assertIsNotNone(responder.clarify_generator)
            self.assertEqual(len(init_calls), 1)
            self.assertEqual(Path(init_calls[0]["index_dir"]), baseline_index)
            self.assertEqual(responder.runtime_index_dir, runtime_index)

            after_plan = asyncio.run(responder.triage(outcome))
            self.assertEqual(after_plan.stage_path, "tier2_short")
            self.assertIn("静音舱", after_plan.reply_text)

            # 3) Re-enabling a previously disabled embedding model via /model/save hot-activates too.
            responder.knowledge_responder = None
            responder.clarify_generator = None
            self.registry.upsert_model(
                {
                    "id": "m_emb",
                    "name": "BGE M3",
                    "provider_id": "p_emb",
                    "model_name": "BAAI/bge-m3",
                    "capabilities": ["embedding"],
                    "enabled": False,
                }
            )
            r_reenable_m = self.client.post(
                "/dashboard/admin/models/model/save",
                headers=self.admin_headers,
                data={
                    "id": "m_emb",
                    "name": "BGE M3",
                    "provider_id": "p_emb",
                    "model_name": "BAAI/bge-m3",
                    "cap": ["embedding"],
                    "enabled": "1",
                },
                follow_redirects=False,
            )
            self.assertEqual(r_reenable_m.status_code, 303)
            self.assertIsNotNone(responder.knowledge_responder)

            # 4) Re-enabling a previously disabled provider via /provider/save hot-activates too.
            responder.knowledge_responder = None
            responder.clarify_generator = None
            self.registry.upsert_provider(
                provider_id="p_emb",
                name="Embedding Gateway",
                protocol="openai_chat",
                base_url="https://emb.example.com/v1",
                api_key="sk-emb-secret-9999",
                enabled=False,
            )
            r_reenable_p = self.client.post(
                "/dashboard/admin/models/provider/save",
                headers=self.admin_headers,
                data={
                    "id": "p_emb",
                    "name": "Embedding Gateway",
                    "protocol": "openai_chat",
                    "base_url": "https://emb.example.com/v1",
                    "api_key": "",
                    "default_timeout_seconds": "20",
                    "enabled": "1",
                },
                follow_redirects=False,
            )
            self.assertEqual(r_reenable_p.status_code, 303)
            self.assertIsNotNone(responder.knowledge_responder)

            # 5) Respect tier2_enabled=False: saving slots must NOT initialize Tier 2.
            responder.knowledge_responder = None
            responder.tier2_enabled = False
            calls_before = len(init_calls)
            r_disabled = self.client.post(
                "/dashboard/admin/models/slots",
                headers=self.admin_headers,
                data={"slot_rag_embedding_primary": "m_emb"},
                follow_redirects=False,
            )
            self.assertEqual(r_disabled.status_code, 303)
            self.assertIsNone(responder.knowledge_responder)
            self.assertEqual(len(init_calls), calls_before)

    def test_custom_provider_without_id_inline_model_provider_and_friendly_errors(self) -> None:
        # 1. Query params ?new_provider=1 and ?new_model=1 open editors even when items exist
        r_p = self.client.post(
            "/dashboard/admin/models/provider/save",
            headers=self.admin_headers,
            data={
                "id": "",
                "name": "硅基流动",
                "protocol": "openai_chat",
                "base_url": "https://api.siliconflow.cn/v1",
                "api_key": "sk-sf-direct-secret-9999",
                "default_timeout_seconds": "20",
                "enabled": "1",
            },
            follow_redirects=False,
        )
        self.assertEqual(r_p.status_code, 303)
        self.assertIn("result=provider-saved", r_p.headers["location"])
        self.assertEqual(stat.S_IMODE(os.stat(self.cfg_path).st_mode), 0o600)
        cfg = self.registry.get_config()
        self.assertIn("prov_api_siliconflow_cn", cfg.provider_map())

        page_new_p = self.client.get("/dashboard/admin/models?new_provider=1", headers=self.admin_headers)
        self.assertEqual(page_new_p.status_code, 200)
        self.assertRegex(page_new_p.text, r'<dialog [^>]*id="provider-editor"[^>]*data-auto-open')
        self.assertNotIn("sk-sf-direct-secret-9999", page_new_p.text)
        self.assertIn("sk-s••••9999", page_new_p.text)

        page_new_m = self.client.get("/dashboard/admin/models?new_model=1", headers=self.admin_headers)
        self.assertEqual(page_new_m.status_code, 200)
        self.assertRegex(page_new_m.text, r'<dialog [^>]*id="model-editor"[^>]*data-auto-open')

        # 2. Changing base_url origin without re-entering API key returns friendly Chinese error
        r_origin_err = self.client.post(
            "/dashboard/admin/models/provider/save",
            headers=self.admin_headers,
            data={
                "id": "prov_api_siliconflow_cn",
                "name": "硅基流动新域名",
                "protocol": "openai_chat",
                "base_url": "https://alt.siliconflow.cn/v1",
                "api_key": "",
                "default_timeout_seconds": "20",
                "enabled": "1",
            },
            follow_redirects=False,
        )
        self.assertEqual(r_origin_err.status_code, 303)
        self.assertIn("result=error", r_origin_err.headers["location"])
        err_page = self.client.get(r_origin_err.headers["location"], headers=self.admin_headers)
        self.assertIn("重新填写 API Key", err_page.text)

        # 3. Re-entering new API key when changing base_url succeeds immediately
        r_origin_ok = self.client.post(
            "/dashboard/admin/models/provider/save",
            headers=self.admin_headers,
            data={
                "id": "prov_api_siliconflow_cn",
                "name": "硅基流动新域名",
                "protocol": "openai_chat",
                "base_url": "https://alt.siliconflow.cn/v1",
                "api_key": "sk-sf-rotated-8888",
                "default_timeout_seconds": "20",
                "enabled": "1",
            },
            follow_redirects=False,
        )
        self.assertEqual(r_origin_ok.status_code, 303)
        self.assertIn("result=provider-saved", r_origin_ok.headers["location"])
        self.assertEqual(
            self.registry.get_config().provider_map()["prov_api_siliconflow_cn"].base_url,
            "https://alt.siliconflow.cn/v1",
        )

        # 4. Creating model + custom provider atomically in one POST /model/save
        r_inline = self.client.post(
            "/dashboard/admin/models/model/save",
            headers=self.admin_headers,
            data={
                "id": "",
                "name": "OpenRouter Claude",
                "provider_id": "__custom__",
                "model_name": "anthropic/claude-3.5-sonnet",
                "cap": ["chat"],
                "reasoning_effort": "default",
                "reasoning_style": "openai_reasoning_effort",
                "enabled": "1",
                "custom_provider_name": "OpenRouter 自建",
                "custom_provider_protocol": "openai_chat",
                "custom_provider_id": "",
                "custom_provider_base_url": "https://openrouter.ai/api/v1",
                "custom_provider_api_key": "sk-or-inline-secret-7777",
                "custom_provider_timeout_seconds": "25",
            },
            follow_redirects=False,
        )
        self.assertEqual(r_inline.status_code, 303)
        self.assertIn("result=model-provider-saved", r_inline.headers["location"])
        cfg2 = self.registry.get_config()
        self.assertIn("prov_openrouter", cfg2.provider_map())
        self.assertEqual(cfg2.provider_map()["prov_openrouter"].api_key, "sk-or-inline-secret-7777")
        self.assertEqual(
            cfg2.model_map()["model_anthropic_claude_3_5_sonnet"].provider_id,
            "prov_openrouter",
        )
        rendered = self.client.get(r_inline.headers["location"], headers=self.admin_headers)
        self.assertIn("自定义提供商与模型配置已同时保存", rendered.text)
        self.assertNotIn("sk-or-inline-secret-7777", rendered.text)
        self.assertIn("sk-o••••7777", rendered.text)

        # 5. Filling custom provider fields while keeping an existing provider selected fails closed
        r_ambiguous = self.client.post(
            "/dashboard/admin/models/model/save",
            headers=self.admin_headers,
            data={
                "id": "m_ambig",
                "name": "Ambiguous Model",
                "provider_id": "prov_openrouter",
                "model_name": "gpt-4o-mini",
                "cap": ["chat"],
                "enabled": "1",
                "custom_provider_base_url": "https://other.example.com/v1",
            },
            follow_redirects=False,
        )
        self.assertEqual(r_ambiguous.status_code, 303)
        self.assertIn("result=error", r_ambiguous.headers["location"])
        self.assertNotIn("m_ambig", self.registry.get_config().model_map())

        # 6. Invalid inline model rolls back without creating orphan provider
        before_provs = set(self.registry.get_config().provider_map().keys())
        r_bad_inline = self.client.post(
            "/dashboard/admin/models/model/save",
            headers=self.admin_headers,
            data={
                "id": "m_bad_sys1",
                "name": "Bad Sys1",
                "provider_id": "__custom__",
                "model_name": "decision-model-preview",
                "cap": ["chat"],
                "enabled": "1",
                "custom_provider_name": "Orphan SysOne",
                "custom_provider_protocol": "systemone",
                "custom_provider_id": "prov_should_not_exist",
                "custom_provider_base_url": "https://sys1.example.com",
                "custom_provider_api_key": "sk-sys1-secret-1111",
            },
            follow_redirects=False,
        )
        self.assertEqual(r_bad_inline.status_code, 303)
        self.assertIn("result=error", r_bad_inline.headers["location"])
        self.assertEqual(set(self.registry.get_config().provider_map().keys()), before_provs)

    def test_provider_save_persists_max_concurrency_and_renders_in_ui(self) -> None:
        r_save = self.client.post(
            "/dashboard/admin/models/provider/save",
            headers=self.admin_headers,
            data={
                "id": "p_limit_1",
                "name": "Strict Relay",
                "protocol": "openai_chat",
                "base_url": "https://strict-relay.example.com/v1",
                "api_key": "sk-strict-1234",
                "default_timeout_seconds": "15",
                "max_concurrency": "1",
                "enabled": "1",
            },
            follow_redirects=False,
        )
        self.assertEqual(r_save.status_code, 303)
        self.assertIn("result=provider-saved", r_save.headers["location"])
        saved = self.registry.get_config().provider_map()["p_limit_1"]
        self.assertEqual(saved.max_concurrency, 1)

        page = self.client.get(
            "/dashboard/admin/models?edit_provider=p_limit_1",
            headers=self.admin_headers,
        )
        self.assertEqual(page.status_code, 200)
        self.assertIn('name="max_concurrency" value="1"', page.text)
        self.assertIn("<dt>默认超时</dt><dd>15s</dd>", page.text)
        self.assertIn("<dt>最大并发</dt><dd>1</dd>", page.text)
        self.assertIn('name="custom_provider_max_concurrency"', page.text)

        # Inline custom provider creation inside model form also persists per-provider max_concurrency
        r_inline = self.client.post(
            "/dashboard/admin/models/model/save",
            headers=self.admin_headers,
            data={
                "id": "m_inline_conc",
                "name": "High Quota Model",
                "provider_id": "__custom__",
                "model_name": "deepseek-chat",
                "cap": ["chat"],
                "enabled": "1",
                "custom_provider_name": "High Quota Provider",
                "custom_provider_protocol": "openai_chat",
                "custom_provider_id": "p_high_quota",
                "custom_provider_base_url": "https://high-quota.example.com/v1",
                "custom_provider_api_key": "sk-high-quota-5678",
                "custom_provider_max_concurrency": "8",
            },
            follow_redirects=False,
        )
        self.assertEqual(r_inline.status_code, 303)
        self.assertIn("result=model-provider-saved", r_inline.headers["location"])
        provs = self.registry.get_config().provider_map()
        self.assertEqual(provs["p_limit_1"].max_concurrency, 1)
        self.assertEqual(provs["p_high_quota"].max_concurrency, 8)

    def test_custom_provider_and_inline_model_support_openai_responses_protocol(self) -> None:
        # 1. Create standalone provider with protocol=openai_responses
        r_save = self.client.post(
            "/dashboard/admin/models/provider/save",
            headers=self.admin_headers,
            data={
                "id": "",
                "name": "OpenAI Responses 网关",
                "protocol": "openai_responses",
                "base_url": "https://api.responses.example.com/v1",
                "api_key": "sk-resp-standalone-1111",
                "default_timeout_seconds": "25",
                "max_concurrency": "3",
                "enabled": "1",
            },
            follow_redirects=False,
        )
        self.assertEqual(r_save.status_code, 303)
        self.assertIn("result=provider-saved", r_save.headers["location"])
        provs = self.registry.get_config().provider_map()
        self.assertIn("prov_openai_responses", provs)
        self.assertEqual(provs["prov_openai_responses"].protocol, "openai_responses")

        edit_page = self.client.get(
            "/dashboard/admin/models?edit_provider=prov_openai_responses",
            headers=self.admin_headers,
        )
        self.assertEqual(edit_page.status_code, 200)
        self.assertIn('<option value="openai_responses" selected>', edit_page.text)
        self.assertIn("OpenAI Responses", edit_page.text)
        self.assertNotIn("sk-resp-standalone-1111", edit_page.text)

        # 2. Inline custom provider creation inside model form with custom_provider_protocol=openai_responses
        r_inline = self.client.post(
            "/dashboard/admin/models/model/save",
            headers=self.admin_headers,
            data={
                "id": "",
                "name": "GPT-5 Responses",
                "provider_id": "__custom__",
                "model_name": "gpt-5-mini",
                "cap": ["chat", "decision"],
                "reasoning_effort": "medium",
                "reasoning_style": "openai_reasoning_effort",
                "enabled": "1",
                "custom_provider_name": "Codex Relay",
                "custom_provider_protocol": "openai_responses",
                "custom_provider_id": "p_codex_resp",
                "custom_provider_base_url": "https://codex.example.com/v1",
                "custom_provider_api_key": "sk-codex-resp-2222",
                "custom_provider_max_concurrency": "2",
            },
            follow_redirects=False,
        )
        self.assertEqual(r_inline.status_code, 303)
        self.assertIn("result=model-provider-saved", r_inline.headers["location"])
        cfg2 = self.registry.get_config()
        self.assertEqual(cfg2.provider_map()["p_codex_resp"].protocol, "openai_responses")
        self.assertEqual(cfg2.model_map()["model_gpt_5_mini"].provider_id, "p_codex_resp")

        # 3. Switching protocol openai_responses -> openai_chat with blank key fails closed
        r_proto_err = self.client.post(
            "/dashboard/admin/models/provider/save",
            headers=self.admin_headers,
            data={
                "id": "p_codex_resp",
                "name": "Codex Relay",
                "protocol": "openai_chat",
                "base_url": "https://codex.example.com/v1",
                "api_key": "",
                "default_timeout_seconds": "20",
                "max_concurrency": "2",
                "enabled": "1",
            },
            follow_redirects=False,
        )
        self.assertEqual(r_proto_err.status_code, 303)
        self.assertIn("result=error", r_proto_err.headers["location"])
        self.assertEqual(self.registry.get_config().provider_map()["p_codex_resp"].protocol, "openai_responses")


if __name__ == "__main__":
    unittest.main()
