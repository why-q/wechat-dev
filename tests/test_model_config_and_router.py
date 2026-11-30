"""Unit tests for Step 7 M1: multi-provider model config, 0600 persistence, OpenAI SDK router, reasoning_effort, and SystemOne->Chat failover."""

from __future__ import annotations

import os
from pathlib import Path
import stat
import tempfile
import unittest

from support_backend.decision_client import DecisionAnswer, DecisionClientError
from support_backend.llm_client import (
    ModelRouterError,
    UnifiedModelRouter,
    build_reasoning_kwargs,
)
from support_backend.model_config import (
    SLOT_RAG_EMBEDDING,
    SLOT_TIER1_DECISION,
    SLOT_TIER2_RAG_CHAT,
    ModelConfig,
    ModelRegistry,
    ModelsConfig,
    ProviderConfig,
    SlotConfig,
    bootstrap_config_from_env,
    mask_api_key,
)


class TestModelConfig(unittest.TestCase):
    def test_bootstrap_from_env_builds_slots_and_cross_protocol_decision_fallback(self) -> None:
        cfg = bootstrap_config_from_env(
            {
                "SUPPORT_DECISION_BASE_URL": "https://dec.example.com",
                "SUPPORT_DECISION_API_KEY": "sk-dec-1234567890",
                "SUPPORT_DECISION_MODEL": "decision-model-preview",
                "RAG_LLM_API_BASE": "https://chat.example.com/v1",
                "RAG_LLM_API_KEY": "sk-chat-1234567890",
                "RAG_LLM_MODEL": "deepseek-chat",
                "RAG_EMBEDDING_API_BASE": "https://emb.example.com/v1",
                "RAG_EMBEDDING_API_KEY": "sk-emb-1234567890",
                "RAG_EMBEDDING_MODEL": "text-embedding-v3",
            }
        )
        self.assertEqual(cfg.source, "env_fallback")
        dec_chain = cfg.resolve_slot(SLOT_TIER1_DECISION)
        self.assertEqual([m.id for m in dec_chain], ["env_decision_primary", "env_chat_primary"])
        self.assertEqual(dec_chain[0].protocol, "systemone")
        self.assertEqual(dec_chain[1].protocol, "openai_chat")
        self.assertEqual([m.id for m in cfg.resolve_slot(SLOT_TIER2_RAG_CHAT)], ["env_chat_primary"])
        self.assertEqual([m.id for m in cfg.resolve_slot(SLOT_RAG_EMBEDDING)], ["env_embedding_primary"])

    def test_registry_atomic_0600_save_key_preservation_and_masking(self) -> None:
        self.assertEqual(mask_api_key("sk-1234567890abcd"), "sk-1••••abcd")
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "models.json"
            reg = ModelRegistry(cfg_path, env={})
            reg.upsert_provider(
                provider_id="p1",
                name="Provider 1",
                protocol="openai_chat",
                base_url="https://api.example.com/v1",
                api_key="sk-secret-value-9999",
                default_timeout_seconds=15.0,
            )
            mode = stat.S_IMODE(os.stat(cfg_path).st_mode)
            self.assertEqual(mode, 0o600)

            # Update provider without re-entering api_key preserves original key
            reg.upsert_provider(
                provider_id="p1",
                name="Provider 1 Renamed",
                protocol="openai_chat",
                base_url="https://api2.example.com/v1",
                api_key="",
                default_timeout_seconds=18.0,
            )
            loaded = reg.get_config()
            p1 = loaded.provider_map()["p1"]
            self.assertEqual(p1.name, "Provider 1 Renamed")
            self.assertEqual(p1.api_key, "sk-secret-value-9999")
            masked_dict = loaded.to_dict(mask_secrets=True)
            self.assertNotIn("api_key", masked_dict["providers"][0])
            self.assertEqual(masked_dict["providers"][0]["api_key_masked"], "sk-s••••9999")

    def test_embedding_slot_rejects_cross_model_name_fallback(self) -> None:
        p = ProviderConfig(
            id="p1",
            name="P1",
            protocol="openai_chat",
            base_url="https://api.example.com/v1",
            api_key="sk-test-12345678",
        )
        m1 = ModelConfig(id="e1", name="E1", provider_id="p1", model_name="text-embedding-v3", capabilities=("embedding",))
        m2 = ModelConfig(id="e2", name="E2", provider_id="p1", model_name="bge-m3", capabilities=("embedding",))
        cfg = ModelsConfig(
            providers=(p,),
            models=(m1, m2),
            slots={SLOT_RAG_EMBEDDING: SlotConfig(primary="e1", fallbacks=("e2",))},
        )
        with self.assertRaises(ValueError):
            cfg.validate()

        # Same model_name mirror IS allowed!
        m2_mirror = ModelConfig(id="e2", name="E2 Mirror", provider_id="p1", model_name="text-embedding-v3", capabilities=("embedding",))
        cfg_ok = ModelsConfig(
            providers=(p,),
            models=(m1, m2_mirror),
            slots={SLOT_RAG_EMBEDDING: SlotConfig(primary="e1", fallbacks=("e2",))},
        )
        cfg_ok.validate()


class TestUnifiedModelRouter(unittest.TestCase):
    def _make_registry(self, tmp_dir: str) -> ModelRegistry:
        reg = ModelRegistry(Path(tmp_dir) / "models.json", env={})
        reg.upsert_provider(
            provider_id="sys1_gw",
            name="SystemOne GW",
            protocol="systemone",
            base_url="https://sys1.example.com",
            api_key="sk-sys1-1234",
            default_timeout_seconds=3.0,
        )
        reg.upsert_provider(
            provider_id="primary_gw",
            name="Primary Chat GW",
            protocol="openai_chat",
            base_url="https://primary.example.com/v1",
            api_key="sk-prim-1234",
            default_timeout_seconds=10.0,
        )
        reg.upsert_provider(
            provider_id="backup_gw",
            name="Backup Chat GW",
            protocol="openai_chat",
            base_url="https://backup.example.com/v1",
            api_key="sk-back-1234",
            default_timeout_seconds=15.0,
        )
        reg.upsert_model(
            {
                "id": "m_sys1",
                "name": "Decision Primary",
                "provider_id": "sys1_gw",
                "model_name": "decision-model-preview",
                "capabilities": ["decision"],
                "reasoning_style": "none",
            }
        )
        reg.upsert_model(
            {
                "id": "m_chat_1",
                "name": "Chat Primary",
                "provider_id": "primary_gw",
                "model_name": "deepseek-flash",
                "capabilities": ["chat"],
                "reasoning_effort": "low",
                "reasoning_style": "deepseek_thinking",
            }
        )
        reg.upsert_model(
            {
                "id": "m_chat_2",
                "name": "Chat Fallback",
                "provider_id": "backup_gw",
                "model_name": "gpt-4o-mini",
                "capabilities": ["chat"],
                "reasoning_effort": "medium",
                "reasoning_style": "openai_reasoning_effort",
            }
        )
        reg.update_slots(
            {
                SLOT_TIER1_DECISION: {"primary": "m_sys1", "fallbacks": ["m_chat_2"]},
                SLOT_TIER2_RAG_CHAT: {"primary": "m_chat_1", "fallbacks": ["m_chat_2"]},
            }
        )
        return reg

    def test_build_reasoning_kwargs_supports_openai_and_deepseek_styles(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            reg = self._make_registry(tmp)
            rm1 = reg.resolve_model("m_chat_1")
            rm2 = reg.resolve_model("m_chat_2")
            assert rm1 is not None and rm2 is not None
            self.assertEqual(
                build_reasoning_kwargs(rm1),
                {"extra_body": {"thinking": {"type": "enabled"}, "enable_thinking": True, "reasoning_effort": "low"}},
            )
            self.assertEqual(build_reasoning_kwargs(rm2), {"reasoning_effort": "medium"})

    def test_chat_json_fails_over_from_502_or_invalid_json_to_fallback_model(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            reg = self._make_registry(tmp)
            calls: list[str] = []

            def fake_chat(resolved, messages, *, json_mode, temperature, timeout_seconds):
                calls.append(resolved.id)
                if resolved.id == "m_chat_1":
                    return "not valid json }"  # simulates gateway truncation!
                return '{"outcome": "answered", "answer": "ok"}'

            router = UnifiedModelRouter(reg, chat_caller=fake_chat)
            parsed, res = router.chat_json(
                SLOT_TIER2_RAG_CHAT,
                system_prompt="sys",
                user_prompt="hi",
            )
            self.assertEqual(calls, ["m_chat_1", "m_chat_2"])
            self.assertEqual(parsed["outcome"], "answered")
            self.assertEqual(res.model_id, "m_chat_2")
            self.assertTrue(res.fallback_used)
            self.assertEqual(len(res.attempts), 2)
            self.assertEqual(res.attempts[0]["error"], "llm_invalid_json")

    def test_decision_fails_over_from_systemone_502_to_openai_chat_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            reg = self._make_registry(tmp)
            trace: list[str] = []

            def fake_sys1(resolved, *, state, questions):
                trace.append(f"sys1:{resolved.id}")
                raise DecisionClientError("http_502", status_code=502)

            def fake_chat(resolved, messages, *, json_mode, temperature, timeout_seconds):
                trace.append(f"chat:{resolved.id}")
                self.assertTrue(json_mode)
                return '{"route": {"choice": "public_qa", "confidence": 0.92}, "preset_id": {"choice": "preset_opening_hours", "confidence": 0.88}}'

            router = UnifiedModelRouter(reg, chat_caller=fake_chat, systemone_caller=fake_sys1)
            answers, dur_ms = router.evaluate_decision(
                state={"question": "几点关门"},
                questions={
                    "route": {"type": "choice", "instructions": "路由", "criteria": {"public_qa": "问答", "unknown": "未知"}},
                    "preset_id": {"type": "choice", "instructions": "模板", "criteria": {"preset_opening_hours": "开馆时间", "none": "无"}},
                },
            )
            self.assertEqual(trace, ["sys1:m_sys1", "chat:m_chat_2"])
            self.assertEqual(answers["route"].choice, "public_qa")
            self.assertAlmostEqual(answers["route"].confidence or 0.0, 0.92)
            self.assertEqual(answers["preset_id"].choice, "preset_opening_hours")
            self.assertGreaterEqual(dur_ms, 0)

    def test_chat_raises_model_router_error_when_all_candidates_fail(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            reg = self._make_registry(tmp)

            def always_fail(resolved, messages, *, json_mode, temperature, timeout_seconds):
                raise TimeoutError("timed out")

            router = UnifiedModelRouter(reg, chat_caller=always_fail)
            with self.assertRaises(ModelRouterError) as ctx:
                router.chat_text(SLOT_TIER2_RAG_CHAT, [{"role": "user", "content": "hi"}])
            self.assertEqual(ctx.exception.code, "timeout")
            self.assertEqual(len(ctx.exception.attempts), 2)

    def test_probe_model_handles_systemone_and_chat(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            reg = self._make_registry(tmp)
            router = UnifiedModelRouter(
                reg,
                chat_caller=lambda *a, **kw: "ok",
                systemone_caller=lambda *a, **kw: ({"route": DecisionAnswer(choice="public_qa", confidence=0.95)}, 123),
            )
            p_sys1 = router.probe_model("m_sys1")
            self.assertTrue(p_sys1["ok"])
            self.assertEqual(p_sys1["duration_ms"], 123)
            p_chat = router.probe_model("m_chat_2")
            self.assertTrue(p_chat["ok"])
            self.assertEqual(p_chat["preview"], "ok")


if __name__ == "__main__":
    unittest.main()
