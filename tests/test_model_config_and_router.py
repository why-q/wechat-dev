"""Unit tests for Step 7 M1: multi-provider model config, 0600 persistence, OpenAI SDK router, reasoning_effort, and SystemOne->Chat failover."""

from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import patch
from support_backend.decision_client import build_systemone_url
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
    generate_safe_id,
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

    def test_registry_rejects_non_loopback_http_on_save_reload_and_env_bootstrap(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "models.json"
            reg = ModelRegistry(cfg_path, env={}, allow_private=True)
            valid_url = "https://api.example.com/v1"
            reg.upsert_provider(
                provider_id="p1", name="Provider 1", protocol="openai_chat",
                base_url=valid_url, api_key="sk-test-key",
            )
            raw = reg.get_config().to_dict()
            raw["providers"][0]["base_url"] = "http://api.example.com/v1"
            insecure = ModelsConfig(providers=(ProviderConfig(**raw["providers"][0]),))
            with self.assertRaisesRegex(ValueError, "must use HTTPS"):
                reg.save_config(insecure)
            self.assertEqual(json.loads(cfg_path.read_text(encoding="utf-8"))["providers"][0]["base_url"], valid_url)

            cfg_path.write_text(json.dumps(raw), encoding="utf-8")
            self.assertEqual(reg.get_config().provider_map()["p1"].base_url, valid_url)

        env_config = bootstrap_config_from_env({
            "SUPPORT_ALLOW_PRIVATE_MODEL_URLS": "true",
            "RAG_LLM_API_BASE": "http://192.168.1.10/v1",
            "RAG_LLM_API_KEY": "sk-test-key",
            "RAG_LLM_MODEL": "test-model",
        })
        self.assertEqual(env_config.resolve_slot(SLOT_TIER2_RAG_CHAT), [])

    def test_registry_atomic_0600_save_key_preservation_and_masking(self) -> None:
        self.assertEqual(mask_api_key("sk-1234567890abcd"), "sk-1••••abcd")
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "models.json"
            reg = ModelRegistry(cfg_path, env={}, allow_private=True)
            reg.upsert_provider(
                provider_id="p1",
                name="Provider 1",
                protocol="openai_chat",
                base_url="https://127.0.0.1:8443/v1",
                api_key="sk-secret-value-9999",
                default_timeout_seconds=15.0,
            )
            mode = stat.S_IMODE(os.stat(cfg_path).st_mode)
            self.assertEqual(mode, 0o600)

            # Updating name/timeout/path under the SAME origin with blank api_key preserves original key
            reg.upsert_provider(
                provider_id="p1",
                name="Provider 1 Renamed",
                protocol="openai_chat",
                base_url="https://127.0.0.1:8443/v2",
                api_key="",
                default_timeout_seconds=18.0,
            )
            loaded = reg.get_config()
            p1 = loaded.provider_map()["p1"]
            self.assertEqual(p1.name, "Provider 1 Renamed")
            self.assertEqual(p1.base_url, "https://127.0.0.1:8443/v2")
            self.assertEqual(p1.api_key, "sk-secret-value-9999")
            masked_dict = loaded.to_dict(mask_secrets=True)
            self.assertNotIn("api_key", masked_dict["providers"][0])
            self.assertEqual(masked_dict["providers"][0]["api_key_masked"], "sk-s••••9999")

            # Changing base_url origin (host, scheme, or port) with blank api_key MUST be rejected!
            for changed_url in (
                "https://api2.example.com:8443/v1",
                "http://127.0.0.1:8443/v2",
                "https://127.0.0.1:8444/v2",
            ):
                with self.assertRaisesRegex(ValueError, "changing provider base_url or protocol requires re-entering api_key"):
                    reg.upsert_provider(
                        provider_id="p1",
                        name="Provider 1 Hijack",
                        protocol="openai_chat",
                        base_url=changed_url,
                        api_key="",
                        default_timeout_seconds=18.0,
                    )

            # Changing protocol with blank api_key MUST also be rejected!
            with self.assertRaisesRegex(ValueError, "changing provider base_url or protocol requires re-entering api_key"):
                reg.upsert_provider(
                    provider_id="p1",
                    name="Provider 1 Proto",
                    protocol="systemone",
                    base_url="https://127.0.0.1:8443/v2",
                    api_key="",
                    default_timeout_seconds=18.0,
                )

            # Re-entering a new api_key when changing origin IS allowed
            reg.upsert_provider(
                provider_id="p1",
                name="Provider 1 Migrated",
                protocol="openai_chat",
                base_url="https://api2.example.com/v1",
                api_key="sk-new-secret-7777",
                default_timeout_seconds=18.0,
            )
            p1_new = reg.get_config().provider_map()["p1"]
            self.assertEqual(p1_new.base_url, "https://api2.example.com/v1")
            self.assertEqual(p1_new.api_key, "sk-new-secret-7777")

    def test_ssrf_and_finite_number_and_systemone_capability_validation(self) -> None:
        # SSRF / metadata / credential URLs rejected by both model_config and decision_client
        for bad_url in (
            "http://169.254.169.254/latest/meta-data",
            "http://100.100.100.200/latest",
            "http://metadata.google.internal/v1",
            "http://127.0.0.1:8000/v1",
            "http://localhost:11434/v1",
            "http://10.0.0.5:8000/v1",
            "https://user:pass@api.example.com/v1",
            "https://api.example.com/v1?foo=bar",
        ):
            with self.assertRaises(ValueError, msg=f"ProviderConfig accepted {bad_url}"):
                ProviderConfig.from_dict(
                    {
                        "id": "p_bad",
                        "name": "Bad",
                        "protocol": "openai_chat",
                        "base_url": bad_url,
                        "api_key": "sk-test-1234",
                    }
                )
            with self.assertRaises(ValueError, msg=f"build_systemone_url accepted {bad_url}"):
                build_systemone_url(bad_url)

        # Non-finite / bool numeric values rejected
        for bad_val in (float("nan"), float("inf"), float("-inf"), True, False):
            with self.assertRaises(ValueError):
                ProviderConfig.from_dict(
                    {
                        "id": "p1",
                        "name": "P1",
                        "protocol": "openai_chat",
                        "base_url": "https://api.example.com/v1",
                        "api_key": "sk-test-1234",
                        "default_timeout_seconds": bad_val,
                    }
                )
            with self.assertRaises(ValueError):
                ModelConfig.from_dict(
                    {
                        "id": "m1",
                        "name": "M1",
                        "provider_id": "p1",
                        "model_name": "gpt-4o",
                        "timeout_seconds": bad_val,
                    }
                )
            with self.assertRaises(ValueError):
                ModelConfig.from_dict(
                    {
                        "id": "m1",
                        "name": "M1",
                        "provider_id": "p1",
                        "model_name": "gpt-4o",
                        "temperature": bad_val,
                    }
                )

        # SystemOne models MUST ONLY have {"decision"} capability
        p_sys1 = ProviderConfig(
            id="s1",
            name="S1",
            protocol="systemone",
            base_url="https://sys1.example.com",
            api_key="sk-sys1-1234",
        )
        m_mixed = ModelConfig(
            id="m_bad_sys1",
            name="Bad Sys1",
            provider_id="s1",
            model_name="decision-model-preview",
            capabilities=("decision", "chat"),
        )
        with self.assertRaises(ValueError):
            ModelsConfig(providers=(p_sys1,), models=(m_mixed,)).validate()

    def test_registry_stat_signature_reload_and_safe_warning_on_corrupt_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "models.json"
            reg = ModelRegistry(cfg_path, env={})
            reg.upsert_provider(
                provider_id="p1",
                name="Original",
                protocol="openai_chat",
                base_url="https://api.example.com/v1",
                api_key="sk-top-secret-9999",
            )
            orig_stat = cfg_path.stat()

            # Write different-sized valid JSON and force same mtime_ns -> size/ino change still triggers reload!
            raw = json.loads(cfg_path.read_text(encoding="utf-8"))
            raw["providers"][0]["name"] = "Updated Name With Extra Length"
            cfg_path.write_text(json.dumps(raw), encoding="utf-8")
            os.utime(cfg_path, ns=(orig_stat.st_atime_ns, orig_stat.st_mtime_ns))
            self.assertEqual(reg.get_config().provider_map()["p1"].name, "Updated Name With Extra Length")

            # Corrupt file on disk -> keeps last known good config and logs safe warning without leaking secret
            cfg_path.write_text("{corrupt json sk-top-secret-9999", encoding="utf-8")
            with self.assertLogs("uvicorn.error", level="WARNING") as logs:
                kept = reg.get_config()
            self.assertEqual(kept.provider_map()["p1"].name, "Updated Name With Extra Length")
            joined = "\n".join(logs.output)
            self.assertIn("ModelRegistry reload failed", joined)
            self.assertNotIn("sk-top-secret-9999", joined)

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

    def test_auto_generated_ids_and_atomic_custom_provider_model_save(self) -> None:
        self.assertEqual(
            generate_safe_id("prov", "OpenRouter 官方", ()),
            "prov_openrouter",
        )
        self.assertEqual(
            generate_safe_id(
                "prov",
                "硅基流动",
                (),
                fallback_url="https://api.siliconflow.cn/v1",
            ),
            "prov_api_siliconflow_cn",
        )
        self.assertEqual(
            generate_safe_id("prov", "硅基流动", ("prov_api_siliconflow_cn",), fallback_url="https://api.siliconflow.cn/v1"),
            "prov_api_siliconflow_cn_2",
        )
        self.assertEqual(generate_safe_id("prov", "纯中文名称", ()), "prov_1")

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "models.json"
            reg = ModelRegistry(cfg_path, env={})

            # Blank provider_id auto-generates safe unique ID from Chinese name + base_url host
            cfg1 = reg.upsert_provider(
                provider_id="",
                name="硅基流动",
                protocol="openai_chat",
                base_url="https://api.siliconflow.cn/v1",
                api_key="sk-sf-auto-1234",
                default_timeout_seconds=20.0,
            )
            self.assertEqual(cfg1.source, "file")
            self.assertIn("prov_api_siliconflow_cn", cfg1.provider_map())
            self.assertEqual(stat.S_IMODE(os.stat(cfg_path).st_mode), 0o600)

            # Blank model id auto-generates from model_name
            cfg2 = reg.upsert_model(
                {
                    "id": "",
                    "name": "DeepSeek V3",
                    "provider_id": "prov_api_siliconflow_cn",
                    "model_name": "deepseek-ai/DeepSeek-V3",
                    "capabilities": ["chat"],
                }
            )
            self.assertIn("model_deepseek_ai_deepseek_v3", cfg2.model_map())

            # Atomic custom provider + model creation in one save
            cfg3 = reg.upsert_model_with_custom_provider(
                provider_raw={
                    "id": "",
                    "name": "OpenRouter 线路",
                    "protocol": "openai_chat",
                    "base_url": "https://openrouter.ai/api/v1",
                    "api_key": "sk-or-secret-5678",
                },
                model_raw={
                    "id": "",
                    "name": "Claude Sonnet",
                    "model_name": "anthropic/claude-3.5-sonnet",
                    "capabilities": ["chat"],
                },
            )
            self.assertIn("prov_openrouter", cfg3.provider_map())
            self.assertEqual(cfg3.provider_map()["prov_openrouter"].base_url, "https://openrouter.ai/api/v1")
            self.assertEqual(cfg3.provider_map()["prov_openrouter"].api_key, "sk-or-secret-5678")
            created_m = cfg3.model_map()["model_anthropic_claude_3_5_sonnet"]
            self.assertEqual(created_m.provider_id, "prov_openrouter")

            # Collision on explicit existing provider ID is rejected without mutation
            with self.assertRaisesRegex(ValueError, "提供商 ID 已存在"):
                reg.upsert_model_with_custom_provider(
                    provider_raw={
                        "id": "prov_openrouter",
                        "name": "Hijack",
                        "protocol": "openai_chat",
                        "base_url": "https://evil.example.com/v1",
                        "api_key": "sk-evil-9999",
                    },
                    model_raw={
                        "id": "m_hijack",
                        "name": "Hijack",
                        "model_name": "gpt-4o",
                        "capabilities": ["chat"],
                    },
                )
            self.assertEqual(reg.get_config().provider_map()["prov_openrouter"].base_url, "https://openrouter.ai/api/v1")

            # Invalid model leaves NO orphan custom provider behind
            before_pids = set(reg.get_config().provider_map().keys())
            with self.assertRaises(ValueError):
                reg.upsert_model_with_custom_provider(
                    provider_raw={
                        "id": "prov_orphan_test",
                        "name": "Orphan SysOne",
                        "protocol": "systemone",
                        "base_url": "https://sysone.example.com",
                        "api_key": "sk-sysone-1234",
                    },
                    model_raw={
                        "id": "m_bad_cap",
                        "name": "Bad Cap",
                        "model_name": "decision-model-preview",
                        "capabilities": ["chat"],  # invalid for systemone!
                    },
                )
            self.assertEqual(set(reg.get_config().provider_map().keys()), before_pids)

    def test_enabled_requires_json_boolean_for_providers_and_models(self) -> None:
        provider = {"id": "p", "base_url": "https://example.org/v1", "api_key": "test"}
        model = {"id": "m", "model_name": "chat", "provider_id": "p"}
        raw = {"providers": [provider], "models": [model], "slots": {SLOT_TIER2_RAG_CHAT: {"primary": "m"}}}
        self.assertEqual([item.id for item in ModelsConfig.from_dict(raw).resolve_slot(SLOT_TIER2_RAG_CHAT)], ["m"])
        for entry in (provider, model):
            for invalid in ("false", "true", 0, 1, None):
                with self.subTest(entry=entry["id"], enabled=invalid), patch.dict(entry, enabled=invalid):
                    with self.assertRaisesRegex(ValueError, "enabled"):
                        ModelsConfig.from_dict(raw)
            with patch.dict(entry, enabled=False):
                self.assertEqual(ModelsConfig.from_dict(raw).resolve_slot(SLOT_TIER2_RAG_CHAT), [])

        with tempfile.TemporaryDirectory() as tmp:
            registry = ModelRegistry(Path(tmp) / "models.json", env={})
            with self.assertRaisesRegex(ValueError, "enabled"):
                registry.upsert_model_with_custom_provider(provider_raw={**provider, "enabled": "false"}, model_raw=model)
            self.assertEqual(registry.get_config().providers, ())

    def test_models_config_from_dict_strict_root_providers_and_models_validation(self) -> None:
        # Non-object root rejected
        for bad_root in ([], "bad", 123, None):
            with self.assertRaisesRegex(ValueError, "models 配置根节点必须为 JSON 对象"):
                ModelsConfig.from_dict(bad_root)  # type: ignore[arg-type]

        # Non-sequence providers rejected
        for bad_providers in ({}, "bad", 42, True):
            with self.assertRaisesRegex(ValueError, "providers 字段必须为数组"):
                ModelsConfig.from_dict({"providers": bad_providers})

        # Non-object items in providers rejected (never silently dropped)
        for bad_item in (123, "prov", None, ["nested"]):
            with self.assertRaisesRegex(ValueError, "providers 数组项必须为对象"):
                ModelsConfig.from_dict({"providers": [bad_item]})

        # Non-sequence models rejected
        for bad_models in ({}, "bad", 42, False):
            with self.assertRaisesRegex(ValueError, "models 字段必须为数组"):
                ModelsConfig.from_dict({"models": bad_models})

        # Non-object items in models rejected (never silently dropped)
        for bad_item in (123, "model", None, ["nested"]):
            with self.assertRaisesRegex(ValueError, "models 数组项必须为对象"):
                ModelsConfig.from_dict({"models": [bad_item]})

        # Null or omitted providers/models remains valid empty config
        empty_cfg = ModelsConfig.from_dict({"providers": None, "models": None})
        self.assertEqual(empty_cfg.providers, ())
        self.assertEqual(empty_cfg.models, ())

    def test_eval_cli_rejects_invalid_delay_concurrency_and_retry_errors(self) -> None:
        import io
        from contextlib import redirect_stderr
        from support_backend.__main__ import _eval_cli

        bad_cases = [
            (["--delay", "-0.1"], "--delay must be a finite number >= 0"),
            (["--delay", "nan"], "--delay must be a finite number >= 0"),
            (["--delay", "inf"], "--delay must be a finite number >= 0"),
            (["--concurrency", "0"], "--concurrency must be greater than 0"),
            (["--concurrency", "-3"], "--concurrency must be greater than 0"),
            (["--retry-errors", "-1"], "--retry-errors must be >= 0"),
        ]
        for argv, expected_msg in bad_cases:
            err_buf = io.StringIO()
            with redirect_stderr(err_buf):
                with self.assertRaises(SystemExit) as ctx:
                    _eval_cli(argv)
            self.assertEqual(ctx.exception.code, 2, msg=f"argv={argv}")
            self.assertIn(expected_msg, err_buf.getvalue(), msg=f"argv={argv}")

if __name__ == "__main__":
    from test_model_config_and_router_chat_and_fallback import TestUnifiedModelRouter as _TestUnifiedModelRouter
    from test_model_config_and_router_client_validation import TestUnifiedModelRouterClientValidation as _TestUnifiedModelRouterClientValidation
    from test_model_config_and_router_embedding_and_concurrency import TestUnifiedModelRouterEmbeddingAndConcurrency as _TestUnifiedModelRouterEmbeddingAndConcurrency
    from test_model_config_and_router_retry_policy import TestUnifiedModelRouterRetryPolicy as _TestUnifiedModelRouterRetryPolicy
    from test_model_config_and_router_openai_protocol_and_ssrf import TestUnifiedModelRouterOpenaiProtocolAndSsrf as _TestUnifiedModelRouterOpenaiProtocolAndSsrf
    from test_model_config_and_router_queue_and_probe import TestUnifiedModelRouterQueueAndProbe as _TestUnifiedModelRouterQueueAndProbe
    unittest.main()
