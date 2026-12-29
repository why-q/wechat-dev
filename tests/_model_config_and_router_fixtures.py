from __future__ import annotations

from pathlib import Path
import unittest
from support_backend.model_config import SLOT_TIER1_DECISION, SLOT_TIER2_RAG_CHAT, ModelRegistry

class _TestUnifiedModelRouterSupport(unittest.TestCase):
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
