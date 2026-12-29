"""Step 7 M1: Multi-provider model configuration, 0600 atomic JSON storage, env bootstrap, and hot-reload registry."""

from __future__ import annotations

import json
import logging
import math
import os
from pathlib import Path
import threading
from typing import Any, Mapping

from .decision_client import DEFAULT_DECISION_MODEL, DEFAULT_DECISION_TIMEOUT_SECONDS
from .shared import (
    atomic_write_text,
    normalized_url_origin,
)

from ._model_config_data import (
    CANONICAL_SLOTS,
    DEFAULT_PROVIDER_MAX_CONCURRENCY,
    MODELS_CONFIG_SCHEMA_VERSION,
    SLOT_EVAL_JUDGE,
    SLOT_PRESET_WORKFLOW,
    SLOT_RAG_EMBEDDING,
    SLOT_TIER1_DECISION,
    SLOT_TIER2_RAG_CHAT,
    VALID_PROTOCOLS,
    _parse_max_concurrency,
    _resolve_allow_private_from_env,
    generate_safe_id,
    validate_http_base_url,
)
from ._model_config_types import (
    ModelConfig,
    ModelsConfig,
    ProviderConfig,
    ResolvedModel,
    SlotConfig,
)
from ._model_config_data import (
    CHAT_COMPATIBLE_PROTOCOLS as CHAT_COMPATIBLE_PROTOCOLS,
    MAX_PROVIDER_MAX_CONCURRENCY as MAX_PROVIDER_MAX_CONCURRENCY,
    PROTOCOL_OPENAI_CHAT as PROTOCOL_OPENAI_CHAT,
    PROTOCOL_OPENAI_RESPONSES as PROTOCOL_OPENAI_RESPONSES,
    PROTOCOL_SYSTEMONE as PROTOCOL_SYSTEMONE,
    SLOT_ALLOWED_CAPABILITIES as SLOT_ALLOWED_CAPABILITIES,
    SLOT_LABELS as SLOT_LABELS,
    VALID_CAPABILITIES as VALID_CAPABILITIES,
    VALID_REASONING_EFFORTS as VALID_REASONING_EFFORTS,
    VALID_REASONING_STYLES as VALID_REASONING_STYLES,
    mask_api_key as mask_api_key,
    normalize_openai_base_url as normalize_openai_base_url,
    validate_http_base_url as validate_http_base_url,
)

_LOGGER = logging.getLogger("uvicorn.error")


def bootstrap_config_from_env(
    env: Mapping[str, str] | None = None,
    *,
    allow_private: bool | None = None,
) -> ModelsConfig:
    """Derive a valid ModelsConfig directly from legacy `/etc/wechat-relay.env` variables."""
    env_map = os.environ if env is None else env
    effective_allow_private = _resolve_allow_private_from_env(env_map, allow_private)
    providers: list[ProviderConfig] = []
    models: list[ModelConfig] = []
    slots: dict[str, SlotConfig] = {name: SlotConfig() for name in CANONICAL_SLOTS}
    try:
        env_max_conc = _parse_max_concurrency(
            env_map.get("SUPPORT_LLM_MAX_CONCURRENCY"),
            field_label="环境变量默认",
        )
    except ValueError:
        env_max_conc = DEFAULT_PROVIDER_MAX_CONCURRENCY

    # 1. Decision model (/v1/systemone)
    dec_base = env_map.get("SUPPORT_DECISION_BASE_URL", "").strip()
    dec_key_raw = env_map.get("SUPPORT_DECISION_API_KEY", "")
    dec_key = dec_key_raw.strip()
    dec_model = env_map.get("SUPPORT_DECISION_MODEL", DEFAULT_DECISION_MODEL).strip() or DEFAULT_DECISION_MODEL
    try:
        dec_timeout = float(env_map.get("SUPPORT_DECISION_TIMEOUT_SECONDS", DEFAULT_DECISION_TIMEOUT_SECONDS))
    except (TypeError, ValueError):
        dec_timeout = DEFAULT_DECISION_TIMEOUT_SECONDS
    if not math.isfinite(dec_timeout) or dec_timeout <= 0:
        dec_timeout = DEFAULT_DECISION_TIMEOUT_SECONDS
    if dec_base and dec_key:
        try:
            if "\r" in dec_key_raw or "\n" in dec_key_raw:
                raise ValueError("invalid api_key")
            p_dec = ProviderConfig(
                id="env_systemone",
                name="环境变量 · SystemOne 决策源",
                protocol="systemone",
                base_url=validate_http_base_url(
                    dec_base,
                    protocol="systemone",
                    allow_private=effective_allow_private,
                ),
                api_key=dec_key,
                default_timeout_seconds=max(0.5, min(60.0, dec_timeout)),
                max_concurrency=env_max_conc,
                enabled=True,
            )
            m_dec = ModelConfig(
                id="env_decision_primary",
                name=f"SystemOne · {dec_model}",
                provider_id=p_dec.id,
                model_name=dec_model,
                capabilities=("decision",),
                reasoning_effort="default",
                reasoning_style="none",
                timeout_seconds=p_dec.default_timeout_seconds,
                enabled=True,
            )
            providers.append(p_dec)
            models.append(m_dec)
            slots[SLOT_TIER1_DECISION] = SlotConfig(primary=m_dec.id)
        except ValueError as exc:
            _LOGGER.warning(
                "Skipping env provider bootstrap: provider=%s reason=%s",
                "env_systemone",
                type(exc).__name__,
            )

    # 2. Chat LLM (RAG_LLM_*)
    llm_base = env_map.get("RAG_LLM_API_BASE", "").strip()
    llm_key_raw = env_map.get("RAG_LLM_API_KEY", "")
    llm_key = llm_key_raw.strip()
    llm_model = env_map.get("RAG_LLM_MODEL", "").strip()
    if llm_base and llm_key and llm_model:
        try:
            if "\r" in llm_key_raw or "\n" in llm_key_raw:
                raise ValueError("invalid api_key")
            p_chat = ProviderConfig(
                id="env_openai_chat",
                name="环境变量 · OpenAI 兼容对话源",
                protocol="openai_chat",
                base_url=validate_http_base_url(
                    llm_base,
                    protocol="openai_chat",
                    allow_private=effective_allow_private,
                ),
                api_key=llm_key,
                default_timeout_seconds=25.0,
                max_concurrency=env_max_conc,
                enabled=True,
            )
            m_chat = ModelConfig(
                id="env_chat_primary",
                name=f"Chat · {llm_model}",
                provider_id=p_chat.id,
                model_name=llm_model,
                capabilities=("chat",),
                reasoning_effort="default",
                reasoning_style="openai_reasoning_effort",
                timeout_seconds=25.0,
                enabled=True,
            )
            providers.append(p_chat)
            models.append(m_chat)
            slots[SLOT_TIER2_RAG_CHAT] = SlotConfig(primary=m_chat.id)
            slots[SLOT_PRESET_WORKFLOW] = SlotConfig(primary=m_chat.id)
            slots[SLOT_EVAL_JUDGE] = SlotConfig(primary=m_chat.id)
            # If decision exists, attach chat model as automatic fallback!
            if slots[SLOT_TIER1_DECISION].primary:
                slots[SLOT_TIER1_DECISION] = SlotConfig(
                    primary=slots[SLOT_TIER1_DECISION].primary,
                    fallbacks=(m_chat.id,),
                )
            else:
                slots[SLOT_TIER1_DECISION] = SlotConfig(primary=m_chat.id)
        except ValueError as exc:
            _LOGGER.warning(
                "Skipping env provider bootstrap: provider=%s reason=%s",
                "env_openai_chat",
                type(exc).__name__,
            )

    # 3. Embedding (RAG_EMBEDDING_*)
    emb_base = env_map.get("RAG_EMBEDDING_API_BASE", "").strip()
    emb_key_raw = env_map.get("RAG_EMBEDDING_API_KEY", "")
    emb_key = emb_key_raw.strip()
    emb_model = env_map.get("RAG_EMBEDDING_MODEL", "").strip()
    if emb_base and emb_key and emb_model:
        try:
            if "\r" in emb_key_raw or "\n" in emb_key_raw:
                raise ValueError("invalid api_key")
            p_emb = ProviderConfig(
                id="env_embedding",
                name="环境变量 · Embedding 向量源",
                protocol="openai_chat",
                base_url=validate_http_base_url(
                    emb_base,
                    protocol="openai_chat",
                    allow_private=effective_allow_private,
                ),
                api_key=emb_key,
                default_timeout_seconds=25.0,
                max_concurrency=env_max_conc,
                enabled=True,
            )
            m_emb = ModelConfig(
                id="env_embedding_primary",
                name=f"Embedding · {emb_model}",
                provider_id=p_emb.id,
                model_name=emb_model,
                capabilities=("embedding",),
                reasoning_effort="default",
                reasoning_style="none",
                timeout_seconds=25.0,
                enabled=True,
            )
            providers.append(p_emb)
            models.append(m_emb)
            slots[SLOT_RAG_EMBEDDING] = SlotConfig(primary=m_emb.id)
        except ValueError as exc:
            _LOGGER.warning(
                "Skipping env provider bootstrap: provider=%s reason=%s",
                "env_embedding",
                type(exc).__name__,
            )

    cfg = ModelsConfig(
        schema_version=MODELS_CONFIG_SCHEMA_VERSION,
        providers=tuple(providers),
        models=tuple(models),
        slots=slots,
        source="env_fallback",
    )
    cfg.validate()
    return cfg


class ModelRegistry:
    """Thread-safe, mtime-aware hot-reloading registry backed by a 0600 JSON config file."""

    def __init__(
        self,
        config_path: Path,
        *,
        env: Mapping[str, str] | None = None,
        allow_private: bool | None = None,
    ) -> None:
        self.config_path = Path(config_path)
        self._env_override = dict(env) if env is not None else None
        self._allow_private_override = allow_private
        self._lock = threading.RLock()
        self._cached_stat_sig: tuple[int, int, int] | None = None
        self._version: int = 0
        self._config: ModelsConfig = self._load_unlocked()

    @staticmethod
    def _stat_sig(stat_info: os.stat_result) -> tuple[int, int, int]:
        return (stat_info.st_mtime_ns, stat_info.st_size, stat_info.st_ino)

    def _active_env(self) -> Mapping[str, str]:
        return os.environ if self._env_override is None else self._env_override

    def allow_private_urls(self) -> bool | None:
        return _resolve_allow_private_from_env(self._env_override, self._allow_private_override)

    def _load_unlocked(self) -> ModelsConfig:
        allow_priv = self.allow_private_urls()
        if self.config_path.is_file():
            stat_info = self.config_path.stat()
            raw = json.loads(self.config_path.read_text(encoding="utf-8"))
            cfg = ModelsConfig.from_dict(raw, source="file", allow_private=allow_priv)
            self._cached_stat_sig = self._stat_sig(stat_info)
            self._version += 1
            return cfg
        self._cached_stat_sig = None
        self._version += 1
        return bootstrap_config_from_env(self._active_env(), allow_private=allow_priv)

    @property
    def version(self) -> int:
        with self._lock:
            return self._version

    def get_config(self) -> ModelsConfig:
        """Return current config, hot-reloading automatically if the file changed on disk."""
        with self._lock:
            try:
                if self.config_path.is_file():
                    sig = self._stat_sig(self.config_path.stat())
                    if sig != self._cached_stat_sig:
                        self._config = self._load_unlocked()
                elif self._cached_stat_sig is not None:
                    self._config = self._load_unlocked()
            except Exception as exc:
                # Never break live serving if disk file has a transient parse issue; keep last known good.
                _LOGGER.warning(
                    "ModelRegistry reload failed; keeping last known good config: err=%s",
                    type(exc).__name__,
                )
            return self._config

    def resolve_slot(self, slot_name: str) -> list[ResolvedModel]:
        return self.get_config().resolve_slot(slot_name)

    def resolve_model(self, model_id: str) -> ResolvedModel | None:
        return self.get_config().resolve_model(model_id)

    def save_config(self, new_config: ModelsConfig) -> ModelsConfig:
        """Validate and atomically persist config with mode 0600, refreshing in-memory state."""
        validated = ModelsConfig(
            schema_version=MODELS_CONFIG_SCHEMA_VERSION,
            providers=new_config.providers,
            models=new_config.models,
            slots={name: new_config.slots.get(name, SlotConfig()) for name in CANONICAL_SLOTS},
            source="file",
        )
        validated.validate()
        allow_private = self.allow_private_urls()
        for provider in validated.providers:
            validate_http_base_url(provider.base_url, protocol=provider.protocol, allow_private=allow_private)
        payload = json.dumps(validated.to_dict(mask_secrets=False), ensure_ascii=False, indent=2) + "\n"
        with self._lock:
            atomic_write_text(self.config_path, payload, mode=0o600)
            self._cached_stat_sig = self._stat_sig(self.config_path.stat())
            self._config = validated
            self._version += 1
            return validated

    def upsert_provider(
        self,
        *,
        provider_id: str = "",
        name: str,
        protocol: str,
        base_url: str,
        api_key: str = "",
        default_timeout_seconds: float = 20.0,
        max_concurrency: int | None = None,
        enabled: bool = True,
    ) -> ModelsConfig:
        """Create or update a provider; blank id auto-generates a safe slug, blank api_key preserves key on same origin/protocol."""
        with self._lock:
            cfg = self.get_config()
            allow_priv = self.allow_private_urls()
            clean_pid = (provider_id or "").strip()
            clean_name = (name or "").strip()
            clean_protocol = str(protocol or "openai_chat").strip().lower()
            if clean_protocol not in VALID_PROTOCOLS:
                raise ValueError(f"提供商 {clean_pid or clean_name or '(新提供商)'} 协议不支持：{clean_protocol}")
            validated_url = validate_http_base_url(
                str(base_url or ""),
                protocol=clean_protocol,
                allow_private=allow_priv,
            )
            if not clean_pid:
                if not clean_name:
                    raise ValueError("请填写提供商名称或提供商 ID")
                clean_pid = generate_safe_id(
                    "prov",
                    clean_name,
                    cfg.provider_map().keys(),
                    fallback_url=validated_url,
                )
            existing = cfg.provider_map().get(clean_pid)
            raw_key = api_key or ""
            if "\r" in raw_key or "\n" in raw_key:
                raise ValueError(f"提供商 {clean_pid} 的 api_key 不得包含换行符")
            clean_key = raw_key.strip()
            if existing is not None and not clean_key:
                if (
                    normalized_url_origin(existing.base_url) != normalized_url_origin(validated_url)
                    or existing.protocol != clean_protocol
                ):
                    raise ValueError("changing provider base_url or protocol requires re-entering api_key")
                effective_key = existing.api_key
            else:
                effective_key = clean_key
            effective_max_concurrency = (
                max_concurrency
                if max_concurrency is not None
                else (
                    existing.max_concurrency
                    if existing is not None
                    else DEFAULT_PROVIDER_MAX_CONCURRENCY
                )
            )
            new_prov = ProviderConfig.from_dict(
                {
                    "id": clean_pid,
                    "name": clean_name or clean_pid,
                    "protocol": clean_protocol,
                    "base_url": validated_url,
                    "api_key": effective_key,
                    "default_timeout_seconds": default_timeout_seconds,
                    "max_concurrency": effective_max_concurrency,
                    "enabled": enabled,
                },
                allow_private=allow_priv,
            )
            providers = [p for p in cfg.providers if p.id != new_prov.id]
            providers.append(new_prov)
            return self.save_config(
                ModelsConfig(
                    providers=tuple(providers),
                    models=cfg.models,
                    slots=dict(cfg.slots),
                )
            )

    def delete_provider(self, provider_id: str) -> ModelsConfig:
        clean_id = (provider_id or "").strip()
        with self._lock:
            cfg = self.get_config()
            if clean_id not in cfg.provider_map():
                raise ValueError(f"未找到提供商：{clean_id}")
            bound_models = [m.id for m in cfg.models if m.provider_id == clean_id]
            if bound_models:
                raise ValueError(f"提供商 {clean_id} 仍被模型引用（{', '.join(bound_models)}），请先删除或改绑模型")
            providers = tuple(p for p in cfg.providers if p.id != clean_id)
            return self.save_config(
                ModelsConfig(
                    providers=providers,
                    models=cfg.models,
                    slots=dict(cfg.slots),
                )
            )

    def upsert_model(self, raw_model: Mapping[str, Any]) -> ModelsConfig:
        with self._lock:
            cfg = self.get_config()
            payload = dict(raw_model)
            if not str(payload.get("id") or "").strip():
                hint = str(payload.get("model_name") or payload.get("name") or "").strip()
                payload["id"] = generate_safe_id("model", hint, cfg.model_map().keys())
            if not str(payload.get("name") or "").strip():
                payload["name"] = str(payload.get("model_name") or payload["id"]).strip()
            new_model = ModelConfig.from_dict(payload)
            models = [m for m in cfg.models if m.id != new_model.id]
            models.append(new_model)
            return self.save_config(
                ModelsConfig(
                    providers=cfg.providers,
                    models=tuple(models),
                    slots=dict(cfg.slots),
                )
            )

    def upsert_model_with_custom_provider(
        self,
        *,
        provider_raw: Mapping[str, Any],
        model_raw: Mapping[str, Any],
    ) -> ModelsConfig:
        """Atomically create a new custom provider and bind a created/updated model to it in one save."""
        with self._lock:
            cfg = self.get_config()
            allow_priv = self.allow_private_urls()
            existing_providers = cfg.provider_map()

            clean_pid = str(provider_raw.get("id") or "").strip()
            clean_pname = str(provider_raw.get("name") or "").strip()
            clean_protocol = str(provider_raw.get("protocol") or "openai_chat").strip().lower()
            if clean_protocol not in VALID_PROTOCOLS:
                raise ValueError(f"自定义提供商协议不支持：{clean_protocol}")
            validated_url = validate_http_base_url(
                str(provider_raw.get("base_url") or ""),
                protocol=clean_protocol,
                allow_private=allow_priv,
            )
            if clean_pid:
                if clean_pid in existing_providers:
                    raise ValueError(
                        f"提供商 ID 已存在：{clean_pid}；如需修改已有提供商请在「提供商池」中编辑"
                    )
            else:
                if not clean_pname:
                    raise ValueError("请填写自定义提供商名称")
                clean_pid = generate_safe_id(
                    "prov",
                    clean_pname,
                    existing_providers.keys(),
                    fallback_url=validated_url,
                )

            raw_timeout = provider_raw.get("default_timeout_seconds")
            if raw_timeout is None or str(raw_timeout).strip() == "":
                eff_timeout: Any = 3.0 if clean_protocol == "systemone" else 20.0
            else:
                eff_timeout = raw_timeout

            new_prov = ProviderConfig.from_dict(
                {
                    "id": clean_pid,
                    "name": clean_pname or clean_pid,
                    "protocol": clean_protocol,
                    "base_url": validated_url,
                    "api_key": str(provider_raw.get("api_key") or ""),
                    "default_timeout_seconds": eff_timeout,
                    "max_concurrency": provider_raw.get("max_concurrency"),
                    "enabled": provider_raw.get("enabled", True),
                },
                allow_private=allow_priv,
            )

            model_payload = dict(model_raw)
            model_payload["provider_id"] = new_prov.id
            if not str(model_payload.get("id") or "").strip():
                m_hint = str(model_payload.get("model_name") or model_payload.get("name") or "").strip()
                model_payload["id"] = generate_safe_id("model", m_hint, cfg.model_map().keys())
            if not str(model_payload.get("name") or "").strip():
                model_payload["name"] = str(model_payload.get("model_name") or model_payload["id"]).strip()

            new_model = ModelConfig.from_dict(model_payload)
            providers = (*cfg.providers, new_prov)
            models = [m for m in cfg.models if m.id != new_model.id]
            models.append(new_model)
            return self.save_config(
                ModelsConfig(
                    providers=providers,
                    models=tuple(models),
                    slots=dict(cfg.slots),
                )
            )

    def delete_model(self, model_id: str) -> ModelsConfig:
        clean_id = (model_id or "").strip()
        with self._lock:
            cfg = self.get_config()
            if clean_id not in cfg.model_map():
                raise ValueError(f"未找到模型：{clean_id}")
            new_slots: dict[str, SlotConfig] = {}
            for slot_name in CANONICAL_SLOTS:
                sc = cfg.slots.get(slot_name, SlotConfig())
                remaining = [mid for mid in sc.ordered_ids() if mid != clean_id]
                new_slots[slot_name] = SlotConfig(
                    primary=remaining[0] if remaining else "",
                    fallbacks=tuple(remaining[1:]),
                )
            models = tuple(m for m in cfg.models if m.id != clean_id)
            return self.save_config(
                ModelsConfig(
                    providers=cfg.providers,
                    models=models,
                    slots=new_slots,
                )
            )

    def update_slots(self, raw_slots: Mapping[str, Mapping[str, Any]]) -> ModelsConfig:
        with self._lock:
            cfg = self.get_config()
            merged_slots = dict(cfg.slots)
            for name in CANONICAL_SLOTS:
                if name in raw_slots:
                    merged_slots[name] = SlotConfig.from_dict(raw_slots[name])
            return self.save_config(
                ModelsConfig(
                    providers=cfg.providers,
                    models=cfg.models,
                    slots=merged_slots,
                )
            )
