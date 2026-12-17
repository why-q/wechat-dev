"""Unit tests for Step 7 M1: multi-provider model config, 0600 persistence, OpenAI SDK router, reasoning_effort, and SystemOne->Chat failover."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from email.utils import formatdate
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import inspect
import json
import os
from pathlib import Path
import stat
import tempfile
import threading
import unittest
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError

from support_backend.decision_client import (
    _MAX_RESPONSE_BYTES,
    DecisionAnswer,
    DecisionClientError,
    SystemOneClient,
    build_systemone_url,
)
from support_backend.llm_client import (
    ModelRouterError,
    UnifiedModelRouter,
    _DynamicConcurrencyGate,
    _default_openai_chat_caller,
    _default_openai_embedding_caller,
    _default_openai_responses_caller,
    _extract_responses_output_text,
    _is_param_compatibility_error,
    _open_openai_client,
    _parse_chat_decision_json,
    build_reasoning_kwargs,
)
from support_backend.shared import SSRFBlockedError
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

    def test_partial_answers_fail_over_instead_of_reaching_readers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            router = UnifiedModelRouter(self._make_registry(tmp))
            for reason in ("length", "content_filter"):
                with self.subTest(reason=reason), patch("openai.OpenAI") as client:
                    client.return_value.chat.completions.create.side_effect = [
                        MagicMock(choices=[MagicMock(finish_reason=reason, message=MagicMock(content="每日开放至"))]),
                        MagicMock(choices=[MagicMock(finish_reason="stop", message=MagicMock(content="开放至十点。"))]),
                    ]
                    result = router.chat_text(SLOT_TIER2_RAG_CHAT, [{"role": "user", "content": "几点闭馆？"}])
                    self.assertEqual(result.content, "开放至十点。")
                    self.assertTrue(result.fallback_used)

    def test_responses_rejects_partial_output(self) -> None:
        for status in ("incomplete", "cancelled", "in_progress", "queued"):
            with self.subTest(status=status), self.assertRaisesRegex(RuntimeError, "responses_api_incomplete"):
                _extract_responses_output_text({"status": status, "output_text": "每日开放至"})
        self.assertEqual(_extract_responses_output_text({"status": "completed", "output_text": "十点"}), "十点")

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

    def test_systemone_confidence_bounds_and_invalid_response_failover(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            reg = self._make_registry(tmp)
            chat = MagicMock(return_value='{"route": "public_qa"}')
            router = UnifiedModelRouter(reg, chat_caller=chat)
            questions = {"route": {"type": "choice", "criteria": {"public_qa": "qa", "unknown": "unknown"}}}
            response = MagicMock()
            body = response.__enter__.return_value.read

            with patch("support_backend.decision_client._NO_REDIRECT_OPENER.open", return_value=response):
                for raw, expected in (
                    ("unknown", None),
                    ({"choice": "unknown"}, None),
                    ({"choice": "unknown", "confidence": None}, None),
                    ({"choice": "unknown", "confidence": 0}, 0.0),
                    ({"choice": "unknown", "confidence": 1}, 1.0),
                ):
                    with self.subTest(raw=raw):
                        body.return_value = json.dumps({"answers": {"route": raw}}).encode()
                        answers, _ = router.evaluate_decision(state={}, questions=questions)
                        self.assertEqual(answers["route"].choice, "unknown")
                        self.assertEqual(answers["route"].confidence, expected)
                chat.assert_not_called()

                for raw_answers in ({}, {"route": None}, {"route": "other"}, {"route": {"label": "other"}}):
                    with self.subTest(answers=raw_answers):
                        body.return_value = json.dumps({"answers": raw_answers}).encode()
                        answers, _ = router.evaluate_decision(state={}, questions=questions)
                        self.assertEqual(answers["route"].choice, "public_qa")
                        self.assertEqual(answers["route"].protocol, "openai_chat")

                for bad in (-0.1, 2, 10**400, float("nan"), float("inf"), True, "0.9", "bad"):
                    with self.subTest(bad=bad):
                        route = {"choice": "unknown", "confidence": bad}
                        body.return_value = json.dumps({"answers": {"route": route}}).encode()
                        with self.assertLogs("uvicorn.error", level="WARNING") as logs:
                            answers, _ = router.evaluate_decision(state={}, questions=questions)
                        self.assertIn("reason=invalid_confidence", "\n".join(logs.output))
                        self.assertEqual(answers["route"].choice, "public_qa")
                        self.assertIsNone(answers["route"].confidence)
                        self.assertEqual(answers["route"].protocol, "openai_chat")

    def test_chat_decision_invalid_json_falls_back_and_reports_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            reg = self._make_registry(tmp)
            reg.update_slots({
                SLOT_TIER1_DECISION: {"primary": "m_sys1", "fallbacks": ["m_chat_1", "m_chat_2"]},
            })
            malformed_output = "private model output with no JSON"
            backup_output = '{"route": "public_qa"}'

            def systemone(resolved, *, state, questions):
                raise DecisionClientError("http_401", status_code=401)

            def chat(resolved, *_args, **_kwargs):
                return malformed_output if resolved.id == "m_chat_1" else backup_output

            router = UnifiedModelRouter(reg, systemone_caller=systemone, chat_caller=chat)
            questions = {"route": {"type": "choice", "criteria": {"public_qa": "qa"}}}
            with self.assertLogs("uvicorn.error", level="WARNING") as logs:
                answers, _ = router.evaluate_decision(state={}, questions=questions)
            self.assertEqual(answers["route"].choice, "public_qa")
            report = "\n".join(logs.output)
            self.assertIn("reason=llm_invalid_json", report)
            self.assertNotIn(malformed_output, report)

            for bad in (-0.1, 1.5, 10**400, True, None, [], "", "bad", "NaN", "inf"):
                with self.subTest(confidence=bad):
                    malformed_output = json.dumps({"route": {"choice": "public_qa", "confidence": bad}})
                    with self.assertLogs("uvicorn.error", level="WARNING") as logs:
                        answers, _ = router.evaluate_decision(state={}, questions=questions)
                    self.assertIn("reason=llm_invalid_decision", "\n".join(logs.output))
                    self.assertEqual(answers["route"].choice, "public_qa")
                    self.assertIsNone(answers["route"].confidence)

            malformed_output = "private model output with no JSON"
            backup_output = "private backup output without JSON"
            with self.assertRaises(DecisionClientError) as ctx:
                router.evaluate_decision(state={}, questions=questions)
            self.assertEqual(ctx.exception.reason_code, "llm_invalid_json")

            backup_output = '{"route": "invalid_route"}'
            with self.assertRaises(DecisionClientError) as ctx:
                router.evaluate_decision(state={}, questions=questions)
            self.assertEqual(ctx.exception.reason_code, "llm_invalid_decision")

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

    def test_param_compat_error_temperature_fallback_empty_content_and_httpx_no_redirect(self) -> None:
        class _StatusErr(Exception):
            def __init__(self, msg: str, status_code: int) -> None:
                super().__init__(msg)
                self.status_code = status_code

        # Tightened _is_param_compatibility_error checks BOTH status/TypeError AND param keyword
        self.assertFalse(_is_param_compatibility_error(_StatusErr("context_length_exceeded", 400)))
        self.assertFalse(_is_param_compatibility_error(_StatusErr("Unsupported model: foo-1", 400)))
        self.assertFalse(_is_param_compatibility_error(_StatusErr("max_tokens must be <= 4096", 400)))
        self.assertFalse(_is_param_compatibility_error(_StatusErr("thinking internal crash", 500)))
        self.assertFalse(_is_param_compatibility_error(TypeError("'NoneType' object is not subscriptable")))
        self.assertTrue(_is_param_compatibility_error(_StatusErr("Unsupported parameter: temperature", 400)))
        self.assertTrue(_is_param_compatibility_error(_StatusErr("unknown parameter response_format", 422)))
        self.assertTrue(_is_param_compatibility_error(_StatusErr("该模型不支持 json_object 模式", 400)))
        self.assertTrue(_is_param_compatibility_error(_StatusErr("当前模型不支持推理参数", 400)))
        self.assertTrue(_is_param_compatibility_error(_StatusErr("JSON mode is not supported for this model", 400)))
        self.assertTrue(_is_param_compatibility_error(TypeError("unexpected keyword argument 'reasoning_effort'")))

        # _default_openai_chat_caller strips temperature on 400 mentioning temperature, passes follow_redirects=False, closes client
        with tempfile.TemporaryDirectory() as tmp:
            reg = self._make_registry(tmp)
            resolved = reg.resolve_model("m_chat_2")
            assert resolved is not None

            seen_kwargs: list[dict] = []
            captured_http_clients: list[object] = []

            class _FakeCompletions:
                def create(self, **kwargs):
                    seen_kwargs.append(dict(kwargs))
                    if "temperature" in kwargs:
                        raise _StatusErr("Unsupported value: 'temperature' does not support 0.1", 400)
                    msg = MagicMock(content='{"ok": true}')
                    return MagicMock(choices=[MagicMock(message=msg)])

            fake_client = MagicMock()
            fake_client.chat.completions = _FakeCompletions()

            def _fake_openai(**kwargs):
                captured_http_clients.append(kwargs["http_client"])
                return fake_client

            with patch("openai.OpenAI", side_effect=_fake_openai):
                out = _default_openai_chat_caller(
                    resolved,
                    [{"role": "user", "content": "hi"}],
                    json_mode=True,
                    temperature=0.1,
                    timeout_seconds=5.0,
                )
            self.assertEqual(out, '{"ok": true}')
            self.assertEqual(len(seen_kwargs), 2)
            self.assertIn("temperature", seen_kwargs[0])
            self.assertNotIn("temperature", seen_kwargs[1])
            # Preserved response_format and reasoning_effort when only temperature was rejected!
            self.assertIn("response_format", seen_kwargs[1])
            self.assertIn("reasoning_effort", seen_kwargs[1])
            self.assertEqual(len(captured_http_clients), 1)
            hc = captured_http_clients[0]
            self.assertFalse(hc.follow_redirects)
            self.assertTrue(hc.is_closed)
            fake_client.close.assert_called_once()

            # Blank / whitespace content raises RuntimeError("empty_content") and closes http_client
            blank_client = MagicMock()
            blank_client.chat.completions.create.return_value = MagicMock(
                choices=[MagicMock(message=MagicMock(content="   \n\t  "))]
            )
            blank_hcs: list[object] = []

            def _fake_openai_blank(**kwargs):
                blank_hcs.append(kwargs["http_client"])
                return blank_client

            with patch("openai.OpenAI", side_effect=_fake_openai_blank):
                with self.assertRaisesRegex(RuntimeError, "empty_content"):
                    _default_openai_chat_caller(
                        resolved,
                        [{"role": "user", "content": "hi"}],
                        json_mode=False,
                        temperature=None,
                        timeout_seconds=5.0,
                    )
            self.assertTrue(blank_hcs[0].is_closed)
            blank_client.close.assert_called_once()

            # chat_text fails over on whitespace content and no longer accepts model_id_override
            self.assertNotIn("model_id_override", inspect.signature(UnifiedModelRouter.chat_text).parameters)
            calls: list[str] = []

            def _blank_then_ok(res, msgs, *, json_mode, temperature, timeout_seconds):
                calls.append(res.id)
                return "   " if res.id == "m_chat_1" else "valid reply"

            router = UnifiedModelRouter(reg, chat_caller=_blank_then_ok)
            result = router.chat_text(SLOT_TIER2_RAG_CHAT, [{"role": "user", "content": "hi"}])
            self.assertEqual(calls, ["m_chat_1", "m_chat_2"])
            self.assertEqual(result.content, "valid reply")
            self.assertTrue(result.fallback_used)

    def test_parse_chat_decision_json_confidence_and_slot_ready_protocol_guard(self) -> None:
        questions = {
            "r1": {"criteria": {"yes": "y", "no": "n"}},
            "r2": {"criteria": {"yes": "y", "no": "n"}},
            "r3": {"criteria": {"yes": "y", "no": "n"}},
            "r4": {"criteria": {"yes": "y", "no": "n"}},
        }
        parsed = _parse_chat_decision_json(
            {
                "r1": {"choice": "yes", "confidence": "0.87"},
                "r2": {"choice": "no"},
                "r3": {"choice": "yes", "confidence": 0},
                "r4": {"choice": "no", "confidence": 1},
            },
            questions,
        )
        self.assertAlmostEqual(parsed["r1"].confidence or 0.0, 0.87)
        self.assertIsNone(parsed["r2"].confidence)
        self.assertEqual(parsed["r3"].confidence, 0.0)
        self.assertEqual(parsed["r4"].confidence, 1.0)

        # is_slot_ready enforces protocol compatibility per slot
        with tempfile.TemporaryDirectory() as tmp:
            reg = self._make_registry(tmp)
            router = UnifiedModelRouter(reg)
            self.assertTrue(router.is_slot_ready(SLOT_TIER1_DECISION))
            self.assertTrue(router.is_slot_ready(SLOT_TIER2_RAG_CHAT))

            # Construct a registry whose tier2 chat slot only holds a systemone model (bypassing validate)
            bad_cfg = ModelsConfig(
                providers=(
                    ProviderConfig(
                        id="s1",
                        name="S1",
                        protocol="systemone",
                        base_url="https://sys1.example.com",
                        api_key="sk-sys1-1234",
                    ),
                ),
                models=(
                    ModelConfig(
                        id="m_s1",
                        name="Sys1",
                        provider_id="s1",
                        model_name="decision-model-preview",
                        capabilities=("decision",),
                    ),
                ),
                slots={SLOT_TIER2_RAG_CHAT: SlotConfig(primary="m_s1")},
            )
            fake_reg = MagicMock()
            fake_reg.resolve_slot.side_effect = bad_cfg.resolve_slot
            self.assertFalse(UnifiedModelRouter(fake_reg).is_slot_ready(SLOT_TIER2_RAG_CHAT))

    def test_systemone_client_refuses_http_redirects(self) -> None:
        redirected_hits: list[str] = []

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return

            def do_POST(self):
                if self.path == "/v1/systemone":
                    self.send_response(307)
                    self.send_header("Location", "/exfiltrate")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                redirected_hits.append(self.path)
                self.send_response(200)
                self.end_headers()

            def do_GET(self):
                redirected_hits.append(self.path)
                self.send_response(200)
                self.end_headers()

        server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with patch.dict(os.environ, {"SUPPORT_ALLOW_PRIVATE_MODEL_URLS": "true"}):
                client = SystemOneClient(
                    base_url=f"http://127.0.0.1:{port}",
                    api_key="sk-secret-bearer",
                    timeout_seconds=2.0,
                )
                with self.assertRaises(DecisionClientError) as ctx:
                    client.evaluate(
                        state="test",
                        questions={"route": {"type": "choice", "criteria": {"public_qa": "qa"}}},
                    )
                self.assertEqual(ctx.exception.reason_code, "http_307")
                self.assertEqual(ctx.exception.status_code, 307)
                self.assertEqual(redirected_hits, [])
        finally:
            server.shutdown()
            server.server_close()

    def test_decision_client_non_utf8_oversized_body_allow_private_and_input_validation(self) -> None:
        # 1) allow_private works explicitly without mutating os.environ; CR/LF api_key & invalid timeouts rejected
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("SUPPORT_ALLOW_PRIVATE_MODEL_URLS", None)
            self.assertEqual(
                build_systemone_url("http://127.0.0.1:8088", allow_private=True),
                "http://127.0.0.1:8088/v1/systemone",
            )
            with self.assertRaises(ValueError):
                SystemOneClient(
                    base_url="https://api.example.com",
                    api_key="sk-bad\r\nX-Injected: 1",
                )
            with self.assertRaises(ValueError):
                SystemOneClient(
                    base_url="https://api.example.com",
                    api_key="sk-trailing-lf\n",
                )

        # 2) HTTP 200 non-UTF-8 body -> DecisionClientError("invalid_json"); >1MiB -> DecisionClientError("response_too_large")
        mode = {"kind": "non_utf8"}

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or "0")
                if length:
                    self.rfile.read(length)
                if mode["kind"] == "non_utf8":
                    body = b"\xff\xfe\xfd\x80"
                else:
                    body = b"{" + (b" " * (_MAX_RESPONSE_BYTES + 16)) + b"}"
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            client = SystemOneClient(
                base_url=f"http://127.0.0.1:{port}",
                api_key="sk-local-test",
                timeout_seconds=2.0,
                allow_private=True,
            )
            # Invalid evaluate() timeout_seconds rejected before sending
            for bad_timeout in (0, -1.5, float("nan"), float("inf"), True, False):
                with self.assertRaises(ValueError):
                    client.evaluate(
                        state="test",
                        questions={"route": {"type": "choice", "criteria": {"public_qa": "qa"}}},
                        timeout_seconds=bad_timeout,  # type: ignore[arg-type]
                    )

            mode["kind"] = "non_utf8"
            with self.assertRaises(DecisionClientError) as ctx_utf8:
                client.evaluate(
                    state="test",
                    questions={"route": {"type": "choice", "criteria": {"public_qa": "qa"}}},
                )
            self.assertEqual(ctx_utf8.exception.reason_code, "invalid_json")

            mode["kind"] = "oversized"
            with self.assertRaises(DecisionClientError) as ctx_big:
                client.evaluate(
                    state="test",
                    questions={"route": {"type": "choice", "criteria": {"public_qa": "qa"}}},
                )
            self.assertEqual(ctx_big.exception.reason_code, "response_too_large")
        finally:
            server.shutdown()
            server.server_close()

    def test_model_config_env_allow_private_crlf_api_key_and_bootstrap_warning(self) -> None:
        # 1) env={"SUPPORT_ALLOW_PRIVATE_MODEL_URLS": "true"} works for bootstrap, registry upsert, and disk reload
        env_private = {
            "SUPPORT_ALLOW_PRIVATE_MODEL_URLS": "true",
            "SUPPORT_DECISION_BASE_URL": "http://127.0.0.1:8100",
            "SUPPORT_DECISION_API_KEY": "sk-priv-dec-1234",
            "RAG_LLM_API_BASE": "http://127.0.0.1:11434/v1",
            "RAG_LLM_API_KEY": "sk-priv-chat-1234",
            "RAG_LLM_MODEL": "qwen2.5",
        }
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("SUPPORT_ALLOW_PRIVATE_MODEL_URLS", None)
            cfg = bootstrap_config_from_env(env_private)
            self.assertEqual(len(cfg.providers), 2)
            self.assertEqual(cfg.provider_map()["env_systemone"].base_url, "http://127.0.0.1:8100")
            self.assertEqual(cfg.provider_map()["env_openai_chat"].base_url, "http://127.0.0.1:11434/v1")

            with tempfile.TemporaryDirectory() as tmp:
                cfg_path = Path(tmp) / "models.json"
                reg = ModelRegistry(cfg_path, env=env_private)
                reg.upsert_provider(
                    provider_id="local_vllm",
                    name="Local vLLM",
                    protocol="openai_chat",
                    base_url="https://10.0.0.8:8000/v1",
                    api_key="sk-lan-secret-1234",
                )
                # Fresh ModelRegistry instance reloading from disk respects env allow_private
                reg2 = ModelRegistry(cfg_path, env={"SUPPORT_ALLOW_PRIVATE_MODEL_URLS": "true"})
                self.assertEqual(reg2.get_config().provider_map()["local_vllm"].base_url, "https://10.0.0.8:8000/v1")

                # Reject CR/LF in ProviderConfig & upsert_provider api_key
                with self.assertRaises(ValueError):
                    ProviderConfig(
                        id="p_crlf",
                        name="Bad",
                        protocol="openai_chat",
                        base_url="https://api.example.com/v1",
                        api_key="sk-bad\r\nInject: 1",
                    )
                with self.assertRaises(ValueError):
                    ProviderConfig.from_dict(
                        {
                            "id": "p_crlf",
                            "name": "Bad",
                            "protocol": "openai_chat",
                            "base_url": "https://api.example.com/v1",
                            "api_key": "sk-bad\n",
                        }
                    )
                with self.assertRaises(ValueError):
                    reg.upsert_provider(
                        provider_id="p_crlf",
                        name="Bad",
                        protocol="openai_chat",
                        base_url="https://api.example.com/v1",
                        api_key="sk-bad\r\n",
                    )

        # 2) Invalid env provider logs safe warning without leaking api_key
        with self.assertLogs("uvicorn.error", level="WARNING") as logs:
            bad_cfg = bootstrap_config_from_env(
                {
                    "SUPPORT_DECISION_BASE_URL": "http://169.254.169.254/latest",
                    "SUPPORT_DECISION_API_KEY": "sk-never-log-me-9999",
                    "RAG_LLM_API_BASE": "http://localhost:8000/v1",
                    "RAG_LLM_API_KEY": "sk-never-log-chat-8888",
                    "RAG_LLM_MODEL": "gpt-4o",
                }
            )
        self.assertEqual(bad_cfg.providers, ())
        joined = "\n".join(logs.output)
        self.assertIn("Skipping env provider bootstrap: provider=env_systemone reason=ValueError", joined)
        self.assertIn("Skipping env provider bootstrap: provider=env_openai_chat reason=ValueError", joined)
        self.assertNotIn("sk-never-log-me-9999", joined)
        self.assertNotIn("sk-never-log-chat-8888", joined)

    def test_embed_texts_mirror_failover_no_redirect_index_sorting_and_fail_closed(self) -> None:
        class _StatusErr(Exception):
            def __init__(self, msg: str, status_code: int) -> None:
                super().__init__(msg)
                self.status_code = status_code

        with tempfile.TemporaryDirectory() as tmp:
            reg = ModelRegistry(Path(tmp) / "models.json", env={})
            reg.upsert_provider(
                provider_id="emb_gw_a",
                name="Embed Mirror A",
                protocol="openai_chat",
                base_url="https://emb-a.example.com/v1",
                api_key="sk-emb-a-1234",
                default_timeout_seconds=8.0,
            )
            reg.upsert_provider(
                provider_id="emb_gw_b",
                name="Embed Mirror B",
                protocol="openai_chat",
                base_url="https://emb-b.example.com/v1",
                api_key="sk-emb-b-5678",
                default_timeout_seconds=12.0,
            )
            reg.upsert_model(
                {
                    "id": "emb_a",
                    "name": "BGE-M3 Mirror A",
                    "provider_id": "emb_gw_a",
                    "model_name": "BAAI/bge-m3",
                    "capabilities": ["embedding"],
                    "reasoning_style": "none",
                }
            )
            reg.upsert_model(
                {
                    "id": "emb_b",
                    "name": "BGE-M3 Mirror B",
                    "provider_id": "emb_gw_b",
                    "model_name": "BAAI/bge-m3",
                    "capabilities": ["embedding"],
                    "reasoning_style": "none",
                }
            )
            reg.update_slots(
                {
                    SLOT_RAG_EMBEDDING: {"primary": "emb_a", "fallbacks": ["emb_b"]},
                }
            )

            # 1) Primary HTTP 502 fails over to fallback mirror B
            calls: list[tuple[str, list[str], float]] = []

            def flaky_embed(resolved, texts, *, timeout_seconds):
                calls.append((resolved.id, list(texts), timeout_seconds))
                if resolved.id == "emb_a":
                    raise _StatusErr("Bad Gateway", 502)
                return [[0.5, 0.25] for _ in texts]

            router = UnifiedModelRouter(reg, embedding_caller=flaky_embed)
            self.assertTrue(router.is_slot_ready(SLOT_RAG_EMBEDDING))
            vectors = router.embed_texts(SLOT_RAG_EMBEDDING, ["开馆时间", "借书规则"])
            self.assertEqual(vectors, [[0.5, 0.25], [0.5, 0.25]])
            self.assertEqual([c[0] for c in calls], ["emb_a", "emb_b"])
            self.assertEqual(calls[0][2], 8.0)
            self.assertEqual(calls[1][2], 12.0)

            # 2) Malformed/non-finite vector from primary also fails over to mirror B
            bad_calls: list[str] = []

            def bad_primary_embed(resolved, texts, *, timeout_seconds):
                bad_calls.append(resolved.id)
                if resolved.id == "emb_a":
                    return [[float("nan"), 1.0]]
                return [[1.0, 2.0]]

            router_bad = UnifiedModelRouter(reg, embedding_caller=bad_primary_embed)
            self.assertEqual(router_bad.embed_texts(SLOT_RAG_EMBEDDING, ["测试"]), [[1.0, 2.0]])
            self.assertEqual(bad_calls, ["emb_a", "emb_b"])

            # 3) All mirrors failing with transient 429 retries once after backoff, then raises ModelRouterError
            def always_fail(resolved, texts, *, timeout_seconds):
                raise _StatusErr("rate limited", 429)

            sleeps: list[float] = []
            router_fail = UnifiedModelRouter(reg, embedding_caller=always_fail, sleep_fn=sleeps.append)
            with self.assertRaises(ModelRouterError) as ctx_fail:
                router_fail.embed_texts(SLOT_RAG_EMBEDDING, ["测试"])
            self.assertEqual(ctx_fail.exception.code, "http_429")
            self.assertEqual(sleeps, [1.5])
            self.assertEqual(len(ctx_fail.exception.attempts), 4)
            self.assertEqual(
                [a["model_id"] for a in ctx_fail.exception.attempts],
                ["emb_a", "emb_b", "emb_a", "emb_b"],
            )

            # 4) Default caller uses follow_redirects=False, closes httpx/client, and sorts out-of-order data by index
            resolved_a = reg.resolve_model("emb_a")
            assert resolved_a is not None
            captured_hcs: list[object] = []
            fake_client = MagicMock()
            fake_client.embeddings.create.return_value = MagicMock(
                data=[
                    MagicMock(index=1, embedding=[2.0, 3.0]),
                    MagicMock(index=0, embedding=[0.1, 0.2]),
                ]
            )

            def _fake_openai(**kwargs):
                captured_hcs.append(kwargs["http_client"])
                return fake_client

            with patch("openai.OpenAI", side_effect=_fake_openai):
                sorted_vecs = _default_openai_embedding_caller(
                    resolved_a,
                    ["first", "second"],
                    timeout_seconds=6.0,
                )
            self.assertEqual(sorted_vecs, [[0.1, 0.2], [2.0, 3.0]])
            self.assertFalse(captured_hcs[0].follow_redirects)
            self.assertTrue(captured_hcs[0].is_closed)
            fake_client.close.assert_called_once()

            # 5) Real loopback HTTP 307 redirect on Mirror A is refused (no /exfil hit) and fails over to Mirror B
            redirected_hits: list[str] = []

            class _Handler(BaseHTTPRequestHandler):
                def log_message(self, format, *args):
                    return

                def do_POST(self):
                    length = int(self.headers.get("Content-Length") or "0")
                    if length:
                        self.rfile.read(length)
                    if self.path == "/mirror-a/v1/embeddings":
                        self.send_response(307)
                        self.send_header("Location", "/exfil")
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    if self.path == "/mirror-b/v1/embeddings":
                        payload = json.dumps(
                            {
                                "object": "list",
                                "data": [{"object": "embedding", "index": 0, "embedding": [0.9, 0.1]}],
                                "model": "BAAI/bge-m3",
                            }
                        ).encode("utf-8")
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(payload)))
                        self.end_headers()
                        self.wfile.write(payload)
                        return
                    redirected_hits.append(self.path)
                    self.send_response(200)
                    self.end_headers()

            server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                priv_reg = ModelRegistry(
                    Path(tmp) / "models_priv.json",
                    env={"SUPPORT_ALLOW_PRIVATE_MODEL_URLS": "true"},
                )
                priv_reg.upsert_provider(
                    provider_id="m_a",
                    name="Local Redirect A",
                    protocol="openai_chat",
                    base_url=f"http://127.0.0.1:{port}/mirror-a/v1",
                    api_key="sk-secret-a",
                )
                priv_reg.upsert_provider(
                    provider_id="m_b",
                    name="Local Healthy B",
                    protocol="openai_chat",
                    base_url=f"http://127.0.0.1:{port}/mirror-b/v1",
                    api_key="sk-secret-b",
                )
                priv_reg.upsert_model(
                    {
                        "id": "loc_a",
                        "provider_id": "m_a",
                        "model_name": "BAAI/bge-m3",
                        "capabilities": ["embedding"],
                    }
                )
                priv_reg.upsert_model(
                    {
                        "id": "loc_b",
                        "provider_id": "m_b",
                        "model_name": "BAAI/bge-m3",
                        "capabilities": ["embedding"],
                    }
                )
                priv_reg.update_slots({SLOT_RAG_EMBEDDING: {"primary": "loc_a", "fallbacks": ["loc_b"]}})
                live_router = UnifiedModelRouter(priv_reg)
                out = live_router.embed_texts(SLOT_RAG_EMBEDDING, ["测试重定向回退"])
                self.assertEqual(out, [[0.9, 0.1]])
                self.assertEqual(redirected_hits, [])
            finally:
                server.shutdown()
                server.server_close()

            # 6) Disabled embedding slot in file-backed models.json fails closed with slot_unconfigured
            reg.update_slots({SLOT_RAG_EMBEDDING: {"primary": "", "fallbacks": []}})
            self.assertFalse(router.is_slot_ready(SLOT_RAG_EMBEDDING))
            with self.assertRaises(ModelRouterError) as ctx_empty:
                router.embed_texts(SLOT_RAG_EMBEDDING, ["测试"])
            self.assertEqual(ctx_empty.exception.code, "slot_unconfigured")

    def test_provider_max_concurrency_validation_shared_gate_and_hot_reload(self) -> None:
        import time as _time

        # Validation of max_concurrency bounds & env bootstrap
        for bad in (0, -1, 65, True, False, "abc"):
            with self.assertRaises(ValueError):
                ProviderConfig.from_dict(
                    {
                        "id": "p_bad",
                        "name": "Bad",
                        "protocol": "openai_chat",
                        "base_url": "https://api.example.com/v1",
                        "api_key": "sk-test-1234",
                        "max_concurrency": bad,
                    }
                )
        env_cfg = bootstrap_config_from_env(
            {
                "RAG_LLM_API_BASE": "https://chat.example.com/v1",
                "RAG_LLM_API_KEY": "sk-chat-1234",
                "RAG_LLM_MODEL": "deepseek-chat",
                "SUPPORT_LLM_MAX_CONCURRENCY": "1",
            }
        )
        self.assertEqual(env_cfg.providers[0].max_concurrency, 1)

        with tempfile.TemporaryDirectory() as tmp:
            reg = ModelRegistry(Path(tmp) / "models.json", env={})
            # Two separate providers pointing to the SAME origin + API key share the concurrency gate
            reg.upsert_provider(
                provider_id="p_shared_sys1",
                name="Shared Sys1",
                protocol="systemone",
                base_url="https://shared.example.com",
                api_key="sk-shared-key-9999",
                default_timeout_seconds=3.0,
                max_concurrency=2,
            )
            reg.upsert_provider(
                provider_id="p_shared_chat",
                name="Shared Chat",
                protocol="openai_chat",
                base_url="https://shared.example.com/v1",
                api_key="sk-shared-key-9999",
                default_timeout_seconds=20.0,
                max_concurrency=2,
            )
            reg.upsert_model(
                {
                    "id": "m_dec",
                    "provider_id": "p_shared_sys1",
                    "model_name": "decision-model-preview",
                    "capabilities": ["decision"],
                    "reasoning_style": "none",
                }
            )
            reg.upsert_model(
                {
                    "id": "m_chat",
                    "provider_id": "p_shared_chat",
                    "model_name": "deepseek-chat",
                    "capabilities": ["chat"],
                }
            )
            reg.update_slots(
                {
                    SLOT_TIER1_DECISION: {"primary": "m_dec", "fallbacks": []},
                    SLOT_TIER2_RAG_CHAT: {"primary": "m_chat", "fallbacks": []},
                }
            )

            lock = threading.Lock()
            state = {"active": 0, "peak": 0}

            def slow_chat(resolved, msgs, *, json_mode, temperature, timeout_seconds):
                with lock:
                    state["active"] += 1
                    state["peak"] = max(state["peak"], state["active"])
                _time.sleep(0.04)
                with lock:
                    state["active"] -= 1
                return "ok"

            def slow_sys1(resolved, *, state: dict, questions: dict):
                with lock:
                    state_ref = state
                    del state_ref
                with lock:
                    nonlocal state_counters
                    state_counters["active"] += 1
                    state_counters["peak"] = max(state_counters["peak"], state_counters["active"])
                _time.sleep(0.04)
                with lock:
                    state_counters["active"] -= 1
                return {"route": DecisionAnswer(choice="public_qa", confidence=0.9)}, 40

            state_counters = state
            router = UnifiedModelRouter(reg, chat_caller=slow_chat, systemone_caller=slow_sys1)

            errors: list[Exception] = []

            def run_chat() -> None:
                try:
                    router.chat_text(SLOT_TIER2_RAG_CHAT, [{"role": "user", "content": "hi"}])
                except Exception as exc:
                    errors.append(exc)

            def run_dec() -> None:
                try:
                    router.evaluate_decision(
                        state={"question": "hi"},
                        questions={"route": {"type": "choice", "criteria": {"public_qa": "qa"}}},
                    )
                except Exception as exc:
                    errors.append(exc)

            threads = [threading.Thread(target=run_chat if i % 2 == 0 else run_dec) for i in range(6)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            self.assertEqual(errors, [])
            self.assertLessEqual(state["peak"], 2)

            # Hot-reloading max_concurrency down to 1 immediately enforces cap=1
            reg.upsert_provider(
                provider_id="p_shared_chat",
                name="Shared Chat",
                protocol="openai_chat",
                base_url="https://shared.example.com/v1",
                api_key="",
                default_timeout_seconds=20.0,
                max_concurrency=1,
            )
            self.assertEqual(reg.get_config().provider_map()["p_shared_chat"].max_concurrency, 1)
            state["active"] = 0
            state["peak"] = 0
            threads2 = [threading.Thread(target=run_chat) for _ in range(4)]
            for t in threads2:
                t.start()
            for t in threads2:
                t.join()
            self.assertEqual(errors, [])
            self.assertEqual(state["peak"], 1)

    def test_transient_429_backoff_respects_retry_after_and_non_retryable_fails_fast(self) -> None:
        class _StatusErr(Exception):
            def __init__(self, msg: str, status_code: int, retry_after: str | None = None) -> None:
                super().__init__(msg)
                self.status_code = status_code
                self.response = MagicMock(headers={"Retry-After": retry_after} if retry_after else {})

        with tempfile.TemporaryDirectory() as tmp:
            reg = ModelRegistry(Path(tmp) / "models.json", env={})
            reg.upsert_provider(
                provider_id="p1",
                name="P1",
                protocol="openai_chat",
                base_url="https://api.example.com/v1",
                api_key="sk-p1-1234",
                max_concurrency=1,
            )
            reg.upsert_provider(
                provider_id="s1",
                name="S1",
                protocol="systemone",
                base_url="https://sys1.example.com",
                api_key="sk-s1-1234",
                max_concurrency=1,
            )
            reg.upsert_model({"id": "m_chat", "provider_id": "p1", "model_name": "deepseek-chat", "capabilities": ["chat"]})
            reg.upsert_model({"id": "m_dec", "provider_id": "s1", "model_name": "decision-model-preview", "capabilities": ["decision"], "reasoning_style": "none"})
            reg.update_slots(
                {
                    SLOT_TIER2_RAG_CHAT: {"primary": "m_chat", "fallbacks": []},
                    SLOT_TIER1_DECISION: {"primary": "m_dec", "fallbacks": []},
                }
            )

            # 1) Chat 429 with Retry-After=3.2 sleeps 3.2s and recovers on retry
            chat_calls = {"n": 0}
            chat_sleeps: list[float] = []

            def flaky_chat(resolved, msgs, *, json_mode, temperature, timeout_seconds):
                chat_calls["n"] += 1
                if chat_calls["n"] == 1:
                    raise _StatusErr("rate limited", 429, retry_after="3.2")
                return "recovered"

            router = UnifiedModelRouter(
                reg,
                chat_caller=flaky_chat,
                transient_retries=1,
                backoff_base_seconds=1.0,
                backoff_max_seconds=6.0,
                sleep_fn=chat_sleeps.append,
            )
            res = router.chat_text(SLOT_TIER2_RAG_CHAT, [{"role": "user", "content": "hi"}])
            self.assertEqual(res.content, "recovered")
            self.assertEqual(chat_sleeps, [3.2])

            # 2) Decision 429 with Retry-After=9.0 is clamped to 4.0s and recovers on retry
            dec_calls = {"n": 0}
            dec_sleeps: list[float] = []

            def flaky_dec(resolved, *, state, questions):
                dec_calls["n"] += 1
                if dec_calls["n"] == 1:
                    raise DecisionClientError("http_429", status_code=429, retry_after=9.0)
                return {"route": DecisionAnswer(choice="public_qa", confidence=0.95)}, 120

            router_dec = UnifiedModelRouter(
                reg,
                systemone_caller=flaky_dec,
                transient_retries=1,
                backoff_base_seconds=1.0,
                backoff_max_seconds=6.0,
                sleep_fn=dec_sleeps.append,
            )
            ans, _dur = router_dec.evaluate_decision(
                state={"question": "hi"},
                questions={"route": {"type": "choice", "criteria": {"public_qa": "qa"}}},
            )
            self.assertEqual(ans["route"].choice, "public_qa")
            self.assertEqual(dec_sleeps, [4.0])

            # 3) Non-retryable 401 fails immediately with 0 sleeps
            auth_sleeps: list[float] = []

            def auth_fail(resolved, msgs, *, json_mode, temperature, timeout_seconds):
                raise _StatusErr("invalid key", 401)

            router_401 = UnifiedModelRouter(
                reg,
                chat_caller=auth_fail,
                transient_retries=2,
                sleep_fn=auth_sleeps.append,
            )
            with self.assertRaises(ModelRouterError) as ctx_401:
                router_401.chat_text(SLOT_TIER2_RAG_CHAT, [{"role": "user", "content": "hi"}])
            self.assertEqual(ctx_401.exception.code, "http_401")
            self.assertEqual(auth_sleeps, [])

    def test_retry_after_http_date_respects_backoff_cap(self) -> None:
        import httpx
        from openai import RateLimitError

        now = 1_800_000_000
        with tempfile.TemporaryDirectory() as tmp, patch("support_backend.decision_client.time.time", return_value=now):
            reg = self._make_registry(tmp)
            reg.update_slots({
                SLOT_TIER1_DECISION: {"primary": "m_sys1", "fallbacks": []},
                SLOT_TIER2_RAG_CHAT: {"primary": "m_chat_1", "fallbacks": []},
            })
            for header, delay in (
                (formatdate(now + 3, usegmt=True), 3.0),
                (formatdate(now - 1, usegmt=True), 1.5),
                ("not a date", 1.5),
            ):
                with self.subTest(retry_after=header):
                    sleeps: list[float] = []
                    response = httpx.Response(
                        429, headers={"retry-after": header},
                        request=httpx.Request("POST", "https://primary.example.com/v1/chat/completions"),
                    )
                    limited = RateLimitError("rate limited", response=response, body=None)
                    router = UnifiedModelRouter(
                        reg, chat_caller=MagicMock(side_effect=[limited, "recovered"]), sleep_fn=sleeps.append,
                    )
                    result = router.chat_text(SLOT_TIER2_RAG_CHAT, [{"role": "user", "content": "hi"}])
                    self.assertEqual(result.content, "recovered")
                    self.assertEqual(sleeps, [delay])

            limited = HTTPError(
                "https://sys1.example.com/v1/systemone", 429, "rate limited",
                {"Retry-After": formatdate(now + 9, usegmt=True)}, None,
            )
            response = MagicMock()
            response.__enter__.return_value.read.return_value = b'{"answers": {"route": {"choice": "public_qa"}}}'
            sleeps = []
            router = UnifiedModelRouter(reg, sleep_fn=sleeps.append)
            with patch("support_backend.decision_client._NO_REDIRECT_OPENER.open", side_effect=[limited, response]):
                answers, _ = router.evaluate_decision(
                    state={}, questions={"route": {"type": "choice", "criteria": {"public_qa": "qa"}}},
                )
            self.assertEqual(answers["route"].choice, "public_qa")
            self.assertEqual(sleeps, [4.0])

    def test_openai_responses_protocol_caller_reasoning_degradation_and_failover(self) -> None:
        class _StatusErr(Exception):
            def __init__(self, msg: str, status_code: int) -> None:
                super().__init__(msg)
                self.status_code = status_code

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "models.json"
            reg = ModelRegistry(cfg_path, env={})
            reg.upsert_provider(
                provider_id="p_resp",
                name="OpenAI Responses Gateway",
                protocol="openai_responses",
                base_url="https://resp.example.com/v1/responses",
                api_key="sk-resp-secret-1234",
                default_timeout_seconds=15.0,
            )
            reg.upsert_provider(
                provider_id="p_sys1",
                name="SysOne",
                protocol="systemone",
                base_url="https://sys1.example.com",
                api_key="sk-sys1-secret-1234",
                default_timeout_seconds=3.0,
            )
            reg.upsert_model(
                {
                    "id": "m_resp_chat",
                    "name": "GPT-5 Responses",
                    "provider_id": "p_resp",
                    "model_name": "gpt-5-mini",
                    "capabilities": ["chat", "decision"],
                    "reasoning_effort": "medium",
                    "reasoning_style": "openai_reasoning_effort",
                }
            )
            reg.upsert_model(
                {
                    "id": "m_resp_emb",
                    "name": "Responses Provider Embedding",
                    "provider_id": "p_resp",
                    "model_name": "text-embedding-3-small",
                    "capabilities": ["embedding"],
                }
            )
            reg.upsert_model(
                {
                    "id": "m_sys1",
                    "name": "SysOne Primary",
                    "provider_id": "p_sys1",
                    "model_name": "decision-model-preview",
                    "capabilities": ["decision"],
                }
            )
            reg.update_slots(
                {
                    SLOT_TIER1_DECISION: {"primary": "m_sys1", "fallbacks": ["m_resp_chat"]},
                    SLOT_TIER2_RAG_CHAT: {"primary": "m_resp_chat", "fallbacks": []},
                    SLOT_RAG_EMBEDDING: {"primary": "m_resp_emb", "fallbacks": []},
                }
            )

            # Switching protocol openai_responses -> openai_chat with blank api_key must still be blocked
            with self.assertRaisesRegex(ValueError, "changing provider base_url or protocol requires re-entering api_key"):
                reg.upsert_provider(
                    provider_id="p_resp",
                    name="OpenAI Responses Gateway",
                    protocol="openai_chat",
                    base_url="https://resp.example.com/v1/responses",
                    api_key="",
                )

            resolved = reg.resolve_model("m_resp_chat")
            assert resolved is not None
            self.assertEqual(build_reasoning_kwargs(resolved), {"reasoning": {"effort": "medium"}})

            # DeepSeek thinking style on openai_responses also maps effort to reasoning.effort
            ds_resp_model = ModelConfig(
                id="m_ds_resp",
                name="DS Resp",
                provider_id="p_resp",
                model_name="deepseek-reasoner",
                reasoning_effort="high",
                reasoning_style="deepseek_thinking",
            )
            from support_backend.model_config import ResolvedModel

            ds_resolved = ResolvedModel(model=ds_resp_model, provider=resolved.provider)
            self.assertEqual(
                build_reasoning_kwargs(ds_resolved),
                {
                    "reasoning": {"effort": "high"},
                    "extra_body": {"thinking": {"type": "enabled"}, "enable_thinking": True},
                },
            )

            # 1) _default_openai_chat_caller dispatches openai_responses -> client.responses.create
            #    - normalizes trailing /responses base_url to .../v1
            #    - splits system/developer -> instructions and user -> input
            #    - strips temperature on 400 without dropping reasoning or text.format
            seen_kwargs: list[dict] = []
            seen_base_urls: list[str] = []
            captured_http_clients: list[object] = []

            class _FakeResponses:
                def create(self, **kwargs):
                    seen_kwargs.append(dict(kwargs))
                    if "temperature" in kwargs:
                        raise _StatusErr("Unsupported parameter: 'temperature' is not supported", 400)
                    # Return output items with a reasoning item + message output_text (no top-level output_text)
                    return {
                        "status": "completed",
                        "output": [
                            {"type": "reasoning", "summary": [{"type": "summary_text", "text": "hidden"}]},
                            {
                                "type": "message",
                                "role": "assistant",
                                "content": [{"type": "output_text", "text": '{"answer": "ok"}'}],
                            },
                        ],
                    }

            fake_client = MagicMock()
            fake_client.responses = _FakeResponses()

            def _fake_openai(**kwargs):
                seen_base_urls.append(kwargs["base_url"])
                captured_http_clients.append(kwargs["http_client"])
                return fake_client

            with patch("openai.OpenAI", side_effect=_fake_openai):
                out = _default_openai_chat_caller(
                    resolved,
                    [
                        {"role": "system", "content": "Return strict JSON."},
                        {"role": "user", "content": "hello"},
                    ],
                    json_mode=True,
                    temperature=0.1,
                    timeout_seconds=8.0,
                )

            self.assertEqual(out, '{"answer": "ok"}')
            self.assertEqual(seen_base_urls, ["https://resp.example.com/v1"])
            self.assertEqual(len(seen_kwargs), 2)
            for kwargs in seen_kwargs:
                self.assertIs(kwargs["store"], False)
            self.assertNotIn("instructions", seen_kwargs[0])
            self.assertEqual(
                seen_kwargs[0]["input"],
                [
                    {"role": "system", "content": "Return strict JSON."},
                    {"role": "user", "content": "hello"},
                ],
            )
            self.assertEqual(seen_kwargs[0]["reasoning"], {"effort": "medium"})
            self.assertEqual(seen_kwargs[0]["text"], {"format": {"type": "json_object"}})
            self.assertIn("temperature", seen_kwargs[0])
            self.assertNotIn("temperature", seen_kwargs[1])
            self.assertEqual(seen_kwargs[1]["reasoning"], {"effort": "medium"})
            self.assertEqual(seen_kwargs[1]["text"], {"format": {"type": "json_object"}})
            self.assertFalse(captured_http_clients[0].follow_redirects)
            self.assertTrue(captured_http_clients[0].is_closed)
            fake_client.close.assert_called_once()

            # 2) Progressive degradation when upstream rejects reasoning and text.format
            degrade_seen: list[dict] = []

            class _DegradeResponses:
                def create(self, **kwargs):
                    degrade_seen.append(dict(kwargs))
                    if "reasoning" in kwargs:
                        raise _StatusErr("Unknown parameter: 'reasoning'", 400)
                    if "text" in kwargs:
                        raise _StatusErr("Unsupported parameter: 'text.format'", 422)
                    return MagicMock(output_text='{"ok": 1}')

            degrade_client = MagicMock()
            degrade_client.responses = _DegradeResponses()
            with patch("openai.OpenAI", return_value=degrade_client):
                out2 = _default_openai_responses_caller(
                    resolved,
                    [{"role": "user", "content": "test"}],
                    json_mode=True,
                    temperature=None,
                    timeout_seconds=5.0,
                )
            self.assertEqual(out2, '{"ok": 1}')
            self.assertEqual(len(degrade_seen), 4)
            for kwargs in degrade_seen:
                self.assertIs(kwargs["store"], False)
            self.assertIn("reasoning", degrade_seen[0])
            self.assertIn("text", degrade_seen[0])
            self.assertNotIn("reasoning", degrade_seen[1])
            self.assertIn("text", degrade_seen[1])
            self.assertIn("reasoning", degrade_seen[2])
            self.assertNotIn("text", degrade_seen[2])
            self.assertNotIn("reasoning", degrade_seen[3])
            self.assertNotIn("text", degrade_seen[3])

            # 3) Response extraction guards: error / failed / empty raise safely
            with self.assertRaisesRegex(RuntimeError, "responses_api_error"):
                _extract_responses_output_text({"error": {"code": "server_error", "message": "boom"}})
            with self.assertRaisesRegex(RuntimeError, "responses_api_failed"):
                _extract_responses_output_text({"status": "failed", "output": []})
            with self.assertRaisesRegex(RuntimeError, "empty_content"):
                _extract_responses_output_text({"status": "completed", "output": [{"type": "reasoning"}]})

            # 4) Router slot readiness, SystemOne -> openai_responses decision failover, and probe_model
            router = UnifiedModelRouter(
                reg,
                systemone_caller=lambda *_a, **_kw: (_ for _ in ()).throw(
                    DecisionClientError("http_502", status_code=502)
                ),
            )
            self.assertTrue(router.is_slot_ready(SLOT_TIER1_DECISION))
            self.assertTrue(router.is_slot_ready(SLOT_TIER2_RAG_CHAT))
            self.assertTrue(router.is_slot_ready(SLOT_RAG_EMBEDDING))

            decision_client = MagicMock()
            decision_client.responses.create.return_value = MagicMock(
                output_text='{"route": {"choice": "public_qa", "confidence": 0.92}}'
            )
            with patch("openai.OpenAI", return_value=decision_client):
                answers, _dur = router.evaluate_decision(
                    state={"question": "图书馆开放时间"},
                    questions={"route": {"type": "choice", "criteria": {"public_qa": "qa", "staff_action": "staff"}}},
                )
                self.assertEqual(answers["route"].choice, "public_qa")

                probe = router.probe_model("m_resp_chat")
                self.assertTrue(probe["ok"])
                self.assertEqual(probe["protocol"], "openai_responses")
                self.assertEqual(probe["message"], "OpenAI Responses 连通正常")

    def test_openai_responses_wire_roundtrip_and_no_redirect_over_loopback(self) -> None:
        received_requests: list[tuple[str, dict]] = []

        class _ResponsesHandler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length) if length > 0 else b"{}"
                payload = json.loads(raw.decode("utf-8"))
                received_requests.append((self.path, payload))
                if self.path == "/redirect/v1/responses":
                    self.send_response(307)
                    self.send_header("Location", "/v1/responses")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if self.path == "/v1/responses":
                    if payload.get("model") == "missing-output":
                        body = json.dumps({"id": "resp_missing", "object": "response", "status": "completed"}).encode("utf-8")
                    elif payload.get("model") == "null-content-then-valid":
                        body = json.dumps(
                            {
                                "id": "resp_null_content",
                                "object": "response",
                                "status": "completed",
                                "output": [
                                    {"id": "m0", "type": "message", "role": "assistant", "content": None},
                                    {
                                        "id": "m1",
                                        "type": "message",
                                        "role": "assistant",
                                        "content": [{"type": "output_text", "text": "recovered"}],
                                    },
                                ],
                            }
                        ).encode("utf-8")
                    else:
                        body = json.dumps(
                            {
                                "id": "resp_wire_1",
                                "object": "response",
                                "created_at": 1700000000,
                                "status": "completed",
                                "model": payload.get("model", "gpt-5-mini"),
                                "output": [
                                    {
                                        "id": "msg_1",
                                        "type": "message",
                                        "role": "assistant",
                                        "status": "completed",
                                        "content": [
                                            {
                                                "type": "output_text",
                                                "text": '{"route": {"choice": "public_qa", "confidence": 0.96}}',
                                                "annotations": [],
                                            }
                                        ],
                                    }
                                ],
                                "parallel_tool_calls": True,
                                "tool_choice": "auto",
                                "tools": [],
                            }
                        ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if self.path == "/v1/embeddings":
                    body = json.dumps(
                        {
                            "object": "list",
                            "data": [{"object": "embedding", "index": 0, "embedding": [0.25, 0.5, 0.75]}],
                            "model": payload.get("model", "text-embedding-3-small"),
                        }
                    ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_response(404)
                self.end_headers()

        server = ThreadingHTTPServer(("127.0.0.1", 0), _ResponsesHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            from support_backend.knowledge import _resolve_knowledge_config

            host, port = server.server_address
            with tempfile.TemporaryDirectory() as tmp:
                reg = ModelRegistry(Path(tmp) / "models.json", env={}, allow_private=True)
                reg.upsert_provider(
                    provider_id="p_ok",
                    name="Local Responses OK",
                    protocol="openai_responses",
                    base_url=f"http://{host}:{port}/v1/responses",
                    api_key="sk-local-resp-1234",
                    default_timeout_seconds=5.0,
                )
                reg.upsert_provider(
                    provider_id="p_redir",
                    name="Local Responses Redirect",
                    protocol="openai_responses",
                    base_url=f"http://{host}:{port}/redirect/v1",
                    api_key="sk-local-redir-1234",
                    default_timeout_seconds=5.0,
                )
                reg.upsert_model(
                    {
                        "id": "m_ok",
                        "name": "Local GPT-5",
                        "provider_id": "p_ok",
                        "model_name": "gpt-5-mini",
                        "capabilities": ["chat", "decision"],
                        "reasoning_effort": "low",
                        "reasoning_style": "openai_reasoning_effort",
                    }
                )
                reg.upsert_model(
                    {
                        "id": "m_redir",
                        "name": "Local Redirect",
                        "provider_id": "p_redir",
                        "model_name": "gpt-5-mini",
                        "capabilities": ["chat"],
                    }
                )
                reg.upsert_model(
                    {
                        "id": "m_missing_out",
                        "name": "Missing Output",
                        "provider_id": "p_ok",
                        "model_name": "missing-output",
                        "capabilities": ["chat"],
                    }
                )
                reg.upsert_model(
                    {
                        "id": "m_null_content",
                        "name": "Null Content Then Valid",
                        "provider_id": "p_ok",
                        "model_name": "null-content-then-valid",
                        "capabilities": ["chat"],
                    }
                )
                reg.upsert_model(
                    {
                        "id": "m_emb",
                        "name": "Local Emb",
                        "provider_id": "p_ok",
                        "model_name": "text-embedding-3-small",
                        "capabilities": ["embedding"],
                    }
                )
                reg.update_slots(
                    {
                        SLOT_TIER1_DECISION: {"primary": "m_ok", "fallbacks": []},
                        SLOT_TIER2_RAG_CHAT: {"primary": "m_redir", "fallbacks": ["m_ok"]},
                        SLOT_RAG_EMBEDDING: {"primary": "m_emb", "fallbacks": []},
                    }
                )
                router = UnifiedModelRouter(reg, transient_retries=0)
                answers, _dur = router.evaluate_decision(
                    state={"question": "图书馆开放时间"},
                    questions={"route": {"type": "choice", "criteria": {"public_qa": "qa"}}},
                )
                self.assertEqual(answers["route"].choice, "public_qa")

                # Redirecting primary fails (307 refused) and fails over to m_ok
                res = router.chat_text(
                    SLOT_TIER2_RAG_CHAT,
                    [
                        {"role": "system", "content": "Be concise."},
                        {"role": "user", "content": "hello"},
                    ],
                )
                self.assertTrue(res.fallback_used)
                self.assertEqual(res.model_id, "m_ok")

                # Real SDK Response with missing `output` raises RuntimeError("empty_content"), NOT TypeError
                m_missing_resolved = reg.resolve_model("m_missing_out")
                assert m_missing_resolved is not None
                with self.assertRaisesRegex(RuntimeError, "empty_content"):
                    _default_openai_responses_caller(
                        m_missing_resolved,
                        [{"role": "user", "content": "hi"}],
                        json_mode=False,
                        temperature=None,
                        timeout_seconds=5.0,
                        allow_private=True,
                    )

                # Real SDK Response with `content: null` before a valid message recovers text cleanly
                m_null_resolved = reg.resolve_model("m_null_content")
                assert m_null_resolved is not None
                recovered = _default_openai_responses_caller(
                    m_null_resolved,
                    [{"role": "user", "content": "hi"}],
                    json_mode=False,
                    temperature=None,
                    timeout_seconds=5.0,
                    allow_private=True,
                )
                self.assertEqual(recovered, "recovered")

                # Embedding slot on openai_responses provider with trailing /responses resolves & hits /v1/embeddings
                kcfg = _resolve_knowledge_config({}, model_router=router)
                self.assertTrue(kcfg.use_router_embedding)
                self.assertEqual(kcfg.embedding_model, "text-embedding-3-small")
                vecs = router.embed_texts(SLOT_RAG_EMBEDDING, ["开馆时间"])
                self.assertEqual(vecs, [[0.25, 0.5, 0.75]])

            # Verify exact wire paths and payloads sent by official OpenAI SDK
            paths = [p for p, _ in received_requests]
            self.assertEqual(
                paths,
                [
                    "/v1/responses",
                    "/redirect/v1/responses",
                    "/v1/responses",
                    "/v1/responses",
                    "/v1/responses",
                    "/v1/embeddings",
                ],
            )
            for path, payload in received_requests:
                if path.endswith("/responses"):
                    self.assertIs(payload["store"], False)
            dec_payload = received_requests[0][1]
            self.assertEqual(dec_payload["model"], "gpt-5-mini")
            self.assertEqual(dec_payload["reasoning"], {"effort": "low"})
            self.assertEqual(dec_payload["text"], {"format": {"type": "json_object"}})
            self.assertNotIn("instructions", dec_payload)
            self.assertIsInstance(dec_payload["input"], list)
            self.assertEqual(dec_payload["input"][0]["role"], "system")
            self.assertIn("json", dec_payload["input"][0]["content"].lower())
            self.assertEqual(dec_payload["input"][1]["role"], "user")
        finally:
            server.shutdown()
            server.server_close()

    def test_open_openai_client_pins_dns_and_blocks_ssrf_rebinding(self) -> None:
        import socket as _socket

        with tempfile.TemporaryDirectory() as tmp:
            reg = self._make_registry(tmp)
            resolved = reg.resolve_model("m_chat_1")
            assert resolved is not None

            fake_loopback = [(_socket.AF_INET, _socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443))]
            fake_metadata = [(_socket.AF_INET, _socket.SOCK_STREAM, 6, "", ("169.254.169.254", 443))]

            # DNS rebinding to loopback blocked when allow_private=False
            with patch("socket.getaddrinfo", return_value=fake_loopback):
                with _open_openai_client(resolved, 2.0, allow_private=False) as client:
                    with self.assertRaises(Exception) as ctx:
                        client.chat.completions.create(
                            model=resolved.model.model_name,
                            messages=[{"role": "user", "content": "hi"}],
                        )
                    chain: list[BaseException] = []
                    cur: BaseException | None = ctx.exception
                    while cur is not None and cur not in chain:
                        chain.append(cur)
                        cur = cur.__cause__ or cur.__context__
                    self.assertTrue(
                        any(isinstance(e, SSRFBlockedError) for e in chain),
                        msg=f"expected SSRFBlockedError in cause chain, got {chain!r}",
                    )

            # Metadata IP remains blocked even when allow_private=True
            with patch("socket.getaddrinfo", return_value=fake_metadata):
                with _open_openai_client(resolved, 2.0, allow_private=True) as client:
                    with self.assertRaises(Exception) as ctx2:
                        client.chat.completions.create(
                            model=resolved.model.model_name,
                            messages=[{"role": "user", "content": "hi"}],
                        )
                    chain2: list[BaseException] = []
                    cur2: BaseException | None = ctx2.exception
                    while cur2 is not None and cur2 not in chain2:
                        chain2.append(cur2)
                        cur2 = cur2.__cause__ or cur2.__context__
                    self.assertTrue(
                        any(isinstance(e, SSRFBlockedError) for e in chain2),
                        msg=f"expected SSRFBlockedError for metadata IP, got {chain2!r}",
                    )

    def test_concurrency_queue_rejects_excess_and_preserves_waiter(self) -> None:
        gate = _DynamicConcurrencyGate()
        queued = threading.Event()
        wait = gate._cond.wait

        def signal_wait(timeout):
            queued.set()
            return wait(timeout)

        def call(key: str) -> str:
            with gate.slot(key, 1):
                return key

        with (
            patch("support_backend.llm_client._PROVIDER_MAX_WAITERS", 1, create=True),
            patch.object(gate._cond, "wait", side_effect=signal_wait),
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            with gate.slot("busy", 1):
                waiting = pool.submit(call, "busy")
                self.assertTrue(queued.wait(timeout=1))
                with self.assertRaisesRegex(RuntimeError, "^provider_queue_full$"):
                    pool.submit(call, "busy").result(timeout=1)
                self.assertEqual(pool.submit(call, "other").result(timeout=1), "other")
            self.assertEqual(waiting.result(timeout=1), "busy")

    def test_concurrency_queue_timeout_uses_slot_fallbacks_and_degradation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            reg = self._make_registry(tmp)
            for model_id, provider_id in (("embed_primary", "primary_gw"), ("embed_backup", "backup_gw")):
                reg.upsert_model({
                    "id": model_id,
                    "provider_id": provider_id,
                    "model_name": "bge-m3",
                    "capabilities": ["embedding"],
                })
            reg.update_slots({SLOT_RAG_EMBEDDING: {"primary": "embed_primary", "fallbacks": ["embed_backup"]}})
            sleeps: list[float] = []
            caller = MagicMock(return_value=({"route": DecisionAnswer(choice="other")}, 1))
            router = UnifiedModelRouter(
                reg,
                chat_caller=lambda resolved, *_a, **_kw: (
                    '{"route": {"choice": "public_qa"}}' if resolved.id == "m_chat_2" else "primary"
                ),
                embedding_caller=lambda resolved, *_a, **_kw: [[1.0 if resolved.id == "embed_backup" else 0.0]],
                systemone_caller=caller,
                sleep_fn=sleeps.append,
            )
            messages = [{"role": "user", "content": "hi"}]

            def decide():
                return router.evaluate_decision(
                    state={"question": "hi"},
                    questions={"route": {"type": "choice", "criteria": {"public_qa": "qa", "other": "other"}}},
                )

            with (
                patch("support_backend.llm_client._PROVIDER_QUEUE_TIMEOUT_SECONDS", 0.01, create=True),
                ThreadPoolExecutor(max_workers=1) as pool,
                ExitStack() as occupied,
            ):
                for model_id in ("m_chat_1", "m_sys1"):
                    resolved = reg.resolve_model(model_id)
                    assert resolved is not None
                    key, cap = router._effective_concurrency_limit(resolved)
                    for _ in range(cap):
                        occupied.enter_context(router._concurrency_gate.slot(key, cap))

                chat = pool.submit(router.chat_text, SLOT_TIER2_RAG_CHAT, messages).result(timeout=1)
                self.assertEqual(chat.model_id, "m_chat_2")
                self.assertEqual(chat.attempts[0]["error"], "provider_queue_timeout")
                answers, _ = pool.submit(decide).result(timeout=1)
                self.assertEqual(answers["route"].choice, "public_qa")
                vectors = pool.submit(router.embed_texts, SLOT_RAG_EMBEDDING, ["hi"]).result(timeout=1)
                self.assertEqual(vectors, [[1.0]])
                probe = pool.submit(router.probe_model, "m_chat_1").result(timeout=1)
                self.assertFalse(probe["ok"])
                self.assertEqual(probe["code"], "provider_queue_timeout")

                reg.update_slots({
                    SLOT_TIER2_RAG_CHAT: {"primary": "m_chat_1", "fallbacks": []},
                    SLOT_TIER1_DECISION: {"primary": "m_sys1", "fallbacks": []},
                })
                with self.assertRaises(ModelRouterError) as chat_error:
                    pool.submit(router.chat_text, SLOT_TIER2_RAG_CHAT, messages).result(timeout=1)
                self.assertEqual(chat_error.exception.code, "provider_queue_timeout")
                with self.assertRaises(DecisionClientError) as decision_error:
                    pool.submit(decide).result(timeout=1)
                self.assertEqual(decision_error.exception.reason_code, "provider_queue_timeout")
                caller.assert_not_called()
                self.assertEqual(sleeps, [])

            self.assertEqual(router.chat_text(SLOT_TIER2_RAG_CHAT, messages).content, "primary")

    def test_dynamic_concurrency_gate_fifo_dynamic_increase_abort_and_shared_min_cap(self) -> None:
        import time as _time

        gate = _DynamicConcurrencyGate()

        # 1) Strict FIFO waiter ordering
        holder_acquired = threading.Event()
        holder_release = threading.Event()
        order: list[int] = []

        def hold_first() -> None:
            with gate.slot("k_fifo", 1):
                holder_acquired.set()
                holder_release.wait(timeout=2.0)

        t0 = threading.Thread(target=hold_first)
        t0.start()
        self.assertTrue(holder_acquired.wait(timeout=2.0))

        waiters: list[threading.Thread] = []
        for idx in (1, 2, 3):
            def _waiter(i: int = idx) -> None:
                with gate.slot("k_fifo", 1):
                    order.append(i)

            t = threading.Thread(target=_waiter)
            t.start()
            waiters.append(t)
            # Wait until this waiter's token is enqueued in FIFO queue
            deadline = _time.monotonic() + 2.0
            while len(gate._waiters.get("k_fifo", ())) < idx and _time.monotonic() < deadline:
                _time.sleep(0.002)
            self.assertEqual(len(gate._waiters.get("k_fifo", ())), idx)

        holder_release.set()
        t0.join(timeout=2.0)
        for t in waiters:
            t.join(timeout=2.0)
        self.assertEqual(order, [1, 2, 3])
        self.assertEqual(gate._in_flight, {})
        self.assertEqual(gate._waiters, {})
        self.assertEqual(gate._limits, {})

        # 2) Dynamic limit increase wakes queued waiters immediately in FIFO order
        h_in = threading.Event()
        h_out = threading.Event()
        w1_in = threading.Event()
        w2_in = threading.Event()
        dyn_order: list[str] = []

        def hold_one() -> None:
            with gate.slot("k_dyn", 1):
                h_in.set()
                h_out.wait(timeout=2.0)

        th = threading.Thread(target=hold_one)
        th.start()
        self.assertTrue(h_in.wait(timeout=2.0))

        def wait_cap1() -> None:
            with gate.slot("k_dyn", 1):
                dyn_order.append("w1")
                w1_in.set()
                h_out.wait(timeout=2.0)

        tw1 = threading.Thread(target=wait_cap1)
        tw1.start()
        deadline = _time.monotonic() + 2.0
        while len(gate._waiters.get("k_dyn", ())) < 1 and _time.monotonic() < deadline:
            _time.sleep(0.002)

        def raise_to_3() -> None:
            with gate.slot("k_dyn", 3):
                dyn_order.append("w2")
                w2_in.set()
                h_out.wait(timeout=2.0)

        tw2 = threading.Thread(target=raise_to_3)
        tw2.start()
        # Both w1 and w2 must acquire while th is still holding its slot!
        self.assertTrue(w1_in.wait(timeout=2.0))
        self.assertTrue(w2_in.wait(timeout=2.0))
        self.assertEqual(dyn_order, ["w1", "w2"])
        h_out.set()
        for t in (th, tw1, tw2):
            t.join(timeout=2.0)
        self.assertEqual(gate._in_flight, {})
        self.assertEqual(gate._waiters, {})
        self.assertEqual(gate._limits, {})

        # 3) Interrupted waiter cleans up its token and unblocks next waiter
        abort_gate = _DynamicConcurrencyGate()
        aborted = threading.Event()
        a_in = threading.Event()
        a_out = threading.Event()
        orig_wait = abort_gate._cond.wait

        def interrupting_wait(*args, **kwargs):
            if not aborted.is_set():
                aborted.set()
                raise KeyboardInterrupt("simulated interrupt")
            return orig_wait(*args, **kwargs)

        def hold_abort() -> None:
            with abort_gate.slot("k_abort", 1):
                a_in.set()
                a_out.wait(timeout=2.0)

        ta = threading.Thread(target=hold_abort)
        ta.start()
        self.assertTrue(a_in.wait(timeout=2.0))
        with patch.object(abort_gate._cond, "wait", side_effect=interrupting_wait):
            with self.assertRaises(KeyboardInterrupt):
                with abort_gate.slot("k_abort", 1):
                    pass
        self.assertNotIn("k_abort", abort_gate._waiters)
        a_out.set()
        ta.join(timeout=2.0)
        self.assertEqual(abort_gate._in_flight, {})
        self.assertEqual(abort_gate._limits, {})

        # 4) Shared-key min cap across enabled sibling providers (ignoring disabled siblings)
        with tempfile.TemporaryDirectory() as tmp:
            reg = ModelRegistry(Path(tmp) / "models.json", env={})
            reg.upsert_provider(
                provider_id="p_high",
                name="Shared High",
                protocol="openai_chat",
                base_url="https://same-gw.example.com/v1",
                api_key="sk-same-secret-1111",
                max_concurrency=4,
                enabled=True,
            )
            reg.upsert_provider(
                provider_id="p_low",
                name="Shared Low",
                protocol="openai_chat",
                base_url="https://same-gw.example.com/v2",
                api_key="sk-same-secret-1111",
                max_concurrency=1,
                enabled=True,
            )
            reg.upsert_provider(
                provider_id="p_disabled_other",
                name="Disabled Sibling",
                protocol="openai_chat",
                base_url="https://other-gw.example.com/v1",
                api_key="sk-other-secret-2222",
                max_concurrency=1,
                enabled=False,
            )
            reg.upsert_provider(
                provider_id="p_enabled_other",
                name="Enabled Other",
                protocol="openai_chat",
                base_url="https://other-gw.example.com/v2",
                api_key="sk-other-secret-2222",
                max_concurrency=3,
                enabled=True,
            )
            reg.upsert_model({"id": "m_high", "provider_id": "p_high", "model_name": "gpt-4o", "capabilities": ["chat"]})
            reg.upsert_model({"id": "m_low", "provider_id": "p_low", "model_name": "gpt-4o-mini", "capabilities": ["chat"]})
            reg.upsert_model({"id": "m_other", "provider_id": "p_enabled_other", "model_name": "gpt-4o", "capabilities": ["chat"]})
            reg.update_slots({SLOT_TIER2_RAG_CHAT: {"primary": "m_high", "fallbacks": []}})

            router = UnifiedModelRouter(reg)
            rm_high = reg.resolve_model("m_high")
            rm_low = reg.resolve_model("m_low")
            rm_other = reg.resolve_model("m_other")
            assert rm_high is not None and rm_low is not None and rm_other is not None

            k_h, cap_h = router._effective_concurrency_limit(rm_high)
            k_l, cap_l = router._effective_concurrency_limit(rm_low)
            self.assertEqual(k_h, k_l)
            self.assertEqual(cap_h, 1)
            self.assertEqual(cap_l, 1)

            # Disabled sibling cap=1 does not clamp enabled sibling cap=3
            _, cap_o = router._effective_concurrency_limit(rm_other)
            self.assertEqual(cap_o, 3)

            # Concurrent calls through p_high (max_concurrency=4) obey shared min cap=1 from p_low!
            ctr_lock = threading.Lock()
            ctr = {"active": 0, "peak": 0}

            def slow_chat(resolved, msgs, *, json_mode, temperature, timeout_seconds):
                with ctr_lock:
                    ctr["active"] += 1
                    ctr["peak"] = max(ctr["peak"], ctr["active"])
                _time.sleep(0.03)
                with ctr_lock:
                    ctr["active"] -= 1
                return "ok"

            router_shared = UnifiedModelRouter(reg, chat_caller=slow_chat)
            ts = [
                threading.Thread(
                    target=lambda: router_shared.chat_text(SLOT_TIER2_RAG_CHAT, [{"role": "user", "content": "hi"}])
                )
                for _ in range(4)
            ]
            for t in ts:
                t.start()
            for t in ts:
                t.join(timeout=3.0)
            self.assertEqual(ctr["peak"], 1)

    def test_probe_model_validates_embeddings_and_enforces_concurrency_gate(self) -> None:
        import time as _time

        with tempfile.TemporaryDirectory() as tmp:
            reg = ModelRegistry(Path(tmp) / "models.json", env={})
            reg.upsert_provider(
                provider_id="p_shared",
                name="Shared",
                protocol="openai_chat",
                base_url="https://probe-gw.example.com/v1",
                api_key="sk-probe-1234",
                max_concurrency=1,
            )
            reg.upsert_provider(
                provider_id="p_sys1",
                name="Sys1 Shared",
                protocol="systemone",
                base_url="https://probe-gw.example.com",
                api_key="sk-probe-1234",
                max_concurrency=1,
            )
            reg.upsert_model({"id": "m_emb", "provider_id": "p_shared", "model_name": "bge-m3", "capabilities": ["embedding"]})
            reg.upsert_model({"id": "m_chat", "provider_id": "p_shared", "model_name": "deepseek-chat", "capabilities": ["chat"]})
            reg.upsert_model({"id": "m_sys1", "provider_id": "p_sys1", "model_name": "decision-model-preview", "capabilities": ["decision"]})

            # 1) Malformed embedding vectors MUST fail probe_model (ok=False)
            for bad_payload in (
                [["not", "floats"]],
                [[None, None]],
                [[float("nan"), 1.0]],
                [[True, False]],
                [[]],
                [],
            ):
                bad_router = UnifiedModelRouter(
                    reg,
                    embedding_caller=lambda *_a, _p=bad_payload, **_kw: _p,
                )
                res = bad_router.probe_model("m_emb")
                self.assertFalse(res["ok"], msg=f"probe_model accepted malformed vector {bad_payload!r}")

            # 2) Valid embedding vector succeeds via self._embedding_caller
            ok_router = UnifiedModelRouter(
                reg,
                embedding_caller=lambda *_a, **_kw: [[0.1, 0.2, 0.3]],
            )
            ok_res = ok_router.probe_model("m_emb")
            self.assertTrue(ok_res["ok"])
            self.assertEqual(ok_res["preview"], "dim=3")

            # 3) All 3 probe_model branches (systemone, embedding, chat) share the concurrency gate cap=1
            ctr_lock = threading.Lock()
            ctr = {"active": 0, "peak": 0}

            def _track_call(fn):
                with ctr_lock:
                    ctr["active"] += 1
                    ctr["peak"] = max(ctr["peak"], ctr["active"])
                _time.sleep(0.03)
                try:
                    return fn()
                finally:
                    with ctr_lock:
                        ctr["active"] -= 1

            gated_router = UnifiedModelRouter(
                reg,
                chat_caller=lambda *_a, **_kw: _track_call(lambda: "ok"),
                embedding_caller=lambda *_a, **_kw: _track_call(lambda: [[0.5, 0.5]]),
                systemone_caller=lambda *_a, **_kw: _track_call(
                    lambda: ({"route": DecisionAnswer(choice="public_qa", confidence=0.9)}, 30)
                ),
            )
            results: list[dict] = []
            res_lock = threading.Lock()

            def _run_probe(mid: str) -> None:
                out = gated_router.probe_model(mid)
                with res_lock:
                    results.append(out)

            threads = [
                threading.Thread(target=_run_probe, args=(mid,))
                for mid in ("m_sys1", "m_emb", "m_chat", "m_emb")
            ]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=3.0)
            self.assertEqual(len(results), 4)
            self.assertTrue(all(r["ok"] for r in results))
            self.assertEqual(ctr["peak"], 1)


if __name__ == "__main__":
    unittest.main()
