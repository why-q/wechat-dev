"""Step 7 M1: Multi-provider model configuration, 0600 atomic JSON storage, env bootstrap, and hot-reload registry."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import logging
import math
import os
from pathlib import Path
import re
import threading
from typing import Any, Collection, Mapping, Sequence
from urllib.parse import urlparse

from .decision_client import DEFAULT_DECISION_MODEL, DEFAULT_DECISION_TIMEOUT_SECONDS, build_systemone_url
from .shared import (
    atomic_write_text,
    normalized_url_origin,
    validate_http_base_url as _shared_validate_http_base_url,
)

_LOGGER = logging.getLogger("uvicorn.error")

MODELS_CONFIG_SCHEMA_VERSION = 1
DEFAULT_PROVIDER_MAX_CONCURRENCY = 2
MAX_PROVIDER_MAX_CONCURRENCY = 64

PROTOCOL_OPENAI_CHAT = "openai_chat"
PROTOCOL_OPENAI_RESPONSES = "openai_responses"
PROTOCOL_SYSTEMONE = "systemone"

VALID_PROTOCOLS = frozenset({
    PROTOCOL_OPENAI_CHAT,
    PROTOCOL_OPENAI_RESPONSES,
    PROTOCOL_SYSTEMONE,
})
CHAT_COMPATIBLE_PROTOCOLS = frozenset({
    PROTOCOL_OPENAI_CHAT,
    PROTOCOL_OPENAI_RESPONSES,
})
VALID_CAPABILITIES = frozenset({"chat", "decision", "embedding"})
VALID_REASONING_EFFORTS = frozenset({"default", "none", "low", "medium", "high"})
VALID_REASONING_STYLES = frozenset({"openai_reasoning_effort", "deepseek_thinking", "none"})

SLOT_TIER1_DECISION = "tier1_decision"
SLOT_TIER2_RAG_CHAT = "tier2_rag_chat"
SLOT_PRESET_WORKFLOW = "preset_workflow"
SLOT_EVAL_JUDGE = "eval_judge"
SLOT_RAG_EMBEDDING = "rag_embedding"

CANONICAL_SLOTS: tuple[str, ...] = (
    SLOT_TIER1_DECISION,
    SLOT_TIER2_RAG_CHAT,
    SLOT_PRESET_WORKFLOW,
    SLOT_EVAL_JUDGE,
    SLOT_RAG_EMBEDDING,
)

SLOT_LABELS: dict[str, str] = {
    SLOT_TIER1_DECISION: "Tier 1b 决策路由（支持 SystemOne / OpenAI Chat / Responses 跨协议回退）",
    SLOT_TIER2_RAG_CHAT: "Tier 2 公开资料 RAG 合成与澄清",
    SLOT_PRESET_WORKFLOW: "1. 标准模板自动草稿与 AI 双审",
    SLOT_EVAL_JUDGE: "评测工作台语义裁判（--judge）",
    SLOT_RAG_EMBEDDING: "Tier 2 向量检索 Embedding（换模型需重建 index_v2）",
}

SLOT_ALLOWED_CAPABILITIES: dict[str, frozenset[str]] = {
    SLOT_TIER1_DECISION: frozenset({"decision", "chat"}),
    SLOT_TIER2_RAG_CHAT: frozenset({"chat"}),
    SLOT_PRESET_WORKFLOW: frozenset({"chat"}),
    SLOT_EVAL_JUDGE: frozenset({"chat"}),
    SLOT_RAG_EMBEDDING: frozenset({"embedding"}),
}

_SAFE_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}$")
_NON_SLUG_RE = re.compile(r"[^a-zA-Z0-9]+")


def generate_safe_id(
    prefix: str,
    hint: str,
    existing_ids: Collection[str],
    *,
    fallback_url: str = "",
) -> str:
    """Generate a unique safe ID matching `_SAFE_ID_RE` from a display name, model name, or URL host."""
    clean_prefix = _NON_SLUG_RE.sub("_", (prefix or "item").strip()).strip("_").lower()
    if not clean_prefix or not clean_prefix[0].isalnum():
        clean_prefix = "item"

    slug = _NON_SLUG_RE.sub("_", (hint or "").strip()).strip("_").lower()
    if not slug and fallback_url:
        host = urlparse(fallback_url.strip()).hostname or ""
        slug = _NON_SLUG_RE.sub("_", host).strip("_").lower()

    if slug:
        if slug == clean_prefix or slug.startswith(f"{clean_prefix}_"):
            base = slug
        else:
            base = f"{clean_prefix}_{slug}"
    else:
        base = clean_prefix

    base = base[:54].rstrip("_.-")
    if not base or not base[0].isalnum():
        base = clean_prefix[:54]

    taken = {str(item).strip() for item in existing_ids}
    if slug and base not in taken:
        return base
    seq = 2 if slug else 1
    while True:
        candidate = f"{base}_{seq}"
        if candidate not in taken:
            return candidate
        seq += 1


def mask_api_key(api_key: str) -> str:
    """Return a non-reversible masked representation of an API key for UI/API display."""
    cleaned = (api_key or "").strip()
    if not cleaned:
        return ""
    if len(cleaned) <= 8:
        return "••••" + cleaned[-2:] if len(cleaned) >= 2 else "••••"
    prefix = cleaned[:4]
    suffix = cleaned[-4:]
    return f"{prefix}••••{suffix}"


def _resolve_allow_private_from_env(
    env_map: Mapping[str, str] | None,
    allow_private: bool | None = None,
) -> bool | None:
    if allow_private is not None:
        return bool(allow_private)
    if env_map is not None and "SUPPORT_ALLOW_PRIVATE_MODEL_URLS" in env_map:
        raw = env_map.get("SUPPORT_ALLOW_PRIVATE_MODEL_URLS")
        return str(raw or "").strip().lower() in {"1", "true", "yes", "on"}
    return None


def validate_http_base_url(
    url: str,
    *,
    protocol: str = "openai_chat",
    allow_private: bool | None = None,
) -> str:
    """Validate a model base URL against transport, SSRF and protocol rules."""
    validated = _shared_validate_http_base_url(
        url,
        field_name="base_url",
        allow_private=allow_private,
    )
    if protocol == "systemone":
        build_systemone_url(validated, allow_private=allow_private)
    return validated


def normalize_openai_base_url(base_url: str, protocol: str) -> str:
    """Strip a trailing `/responses` suffix for Responses providers so callers never hit `/responses/responses`."""
    clean = str(base_url or "").rstrip("/")
    if protocol == PROTOCOL_OPENAI_RESPONSES and clean.endswith("/responses"):
        return clean[: -len("/responses")]
    return clean


def _parse_enabled(raw: Mapping[str, Any], label: str) -> bool:
    enabled = raw.get("enabled", True)
    if not isinstance(enabled, bool):
        raise ValueError(f"{label} 的 enabled 必须为布尔值 true 或 false")
    return enabled


def _parse_max_concurrency(raw: object, *, field_label: str) -> int:
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return DEFAULT_PROVIDER_MAX_CONCURRENCY
    if isinstance(raw, bool):
        raise ValueError(f"{field_label}并发上限无效")
    try:
        val = int(raw) if isinstance(raw, int) else int(str(raw).strip())
    except (TypeError, ValueError):
        raise ValueError(f"{field_label}并发上限必须为整数") from None
    if val < 1 or val > MAX_PROVIDER_MAX_CONCURRENCY:
        raise ValueError(f"{field_label}并发上限必须在 1..{MAX_PROVIDER_MAX_CONCURRENCY} 之间")
    return val


@dataclass(frozen=True, slots=True)
class ProviderConfig:
    id: str
    name: str
    protocol: str  # openai_chat | openai_responses | systemone
    base_url: str
    api_key: str
    default_timeout_seconds: float = 20.0
    max_concurrency: int = DEFAULT_PROVIDER_MAX_CONCURRENCY
    enabled: bool = True

    def __post_init__(self) -> None:
        if "\r" in self.api_key or "\n" in self.api_key:
            raise ValueError(f"提供商 {self.id} 的 api_key 不得包含换行符")
        if (
            isinstance(self.max_concurrency, bool)
            or not isinstance(self.max_concurrency, int)
            or self.max_concurrency < 1
            or self.max_concurrency > MAX_PROVIDER_MAX_CONCURRENCY
        ):
            raise ValueError(
                f"提供商 {self.id} 并发上限必须在 1..{MAX_PROVIDER_MAX_CONCURRENCY} 之间"
            )

    def to_dict(self, *, mask_secret: bool = False) -> dict[str, Any]:
        out: dict[str, Any] = {
            "id": self.id,
            "name": self.name,
            "protocol": self.protocol,
            "base_url": self.base_url,
            "default_timeout_seconds": self.default_timeout_seconds,
            "max_concurrency": self.max_concurrency,
            "enabled": self.enabled,
        }
        if mask_secret:
            out["api_key_masked"] = mask_api_key(self.api_key)
            out["has_api_key"] = bool(self.api_key.strip())
        else:
            out["api_key"] = self.api_key
        return out

    @classmethod
    def from_dict(
        cls,
        raw: Mapping[str, Any],
        *,
        allow_private: bool | None = None,
    ) -> ProviderConfig:
        pid = str(raw.get("id") or "").strip()
        if not _SAFE_ID_RE.match(pid):
            raise ValueError(f"提供商 ID 格式无效：{pid!r}")
        name = str(raw.get("name") or pid).strip() or pid
        protocol = str(raw.get("protocol") or "openai_chat").strip().lower()
        if protocol not in VALID_PROTOCOLS:
            raise ValueError(f"提供商 {pid} 协议不支持：{protocol}")
        base_url = validate_http_base_url(
            str(raw.get("base_url") or ""),
            protocol=protocol,
            allow_private=allow_private,
        )
        raw_api_key = str(raw.get("api_key") or "")
        if "\r" in raw_api_key or "\n" in raw_api_key:
            raise ValueError(f"提供商 {pid} 的 api_key 不得包含换行符")
        api_key = raw_api_key.strip()
        if not api_key:
            raise ValueError(f"提供商 {pid} 缺少 api_key")
        raw_timeout = raw.get("default_timeout_seconds", 3.0 if protocol == "systemone" else 20.0)
        if isinstance(raw_timeout, bool):
            raise ValueError(f"提供商 {pid} 超时秒数无效")
        try:
            timeout = float(raw_timeout)
        except (TypeError, ValueError):
            raise ValueError(f"提供商 {pid} 超时秒数无效") from None
        if not math.isfinite(timeout) or timeout <= 0 or timeout > 300:
            raise ValueError(f"提供商 {pid} 超时秒数必须在 (0, 300] 之间")
        max_concurrency = _parse_max_concurrency(
            raw.get("max_concurrency"),
            field_label=f"提供商 {pid} ",
        )
        return cls(
            id=pid,
            name=name,
            protocol=protocol,
            base_url=base_url,
            api_key=api_key,
            default_timeout_seconds=round(timeout, 2),
            max_concurrency=max_concurrency,
            enabled=_parse_enabled(raw, f"提供商 {pid}"),
        )


@dataclass(frozen=True, slots=True)
class ModelConfig:
    id: str
    name: str
    provider_id: str
    model_name: str
    capabilities: tuple[str, ...] = ("chat",)
    reasoning_effort: str = "default"  # default | none | low | medium | high
    reasoning_style: str = "openai_reasoning_effort"  # openai_reasoning_effort | deepseek_thinking | none
    timeout_seconds: float | None = None
    temperature: float | None = None
    enabled: bool = True

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "id": self.id,
            "name": self.name,
            "provider_id": self.provider_id,
            "model_name": self.model_name,
            "capabilities": list(self.capabilities),
            "reasoning_effort": self.reasoning_effort,
            "reasoning_style": self.reasoning_style,
            "enabled": self.enabled,
        }
        if self.timeout_seconds is not None:
            out["timeout_seconds"] = self.timeout_seconds
        if self.temperature is not None:
            out["temperature"] = self.temperature
        return out

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> ModelConfig:
        mid = str(raw.get("id") or "").strip()
        if not _SAFE_ID_RE.match(mid):
            raise ValueError(f"模型 ID 格式无效：{mid!r}")
        name = str(raw.get("name") or mid).strip() or mid
        provider_id = str(raw.get("provider_id") or "").strip()
        if not provider_id:
            raise ValueError(f"模型 {mid} 缺少 provider_id")
        model_name = str(raw.get("model_name") or "").strip()
        if not model_name:
            raise ValueError(f"模型 {mid} 缺少 model_name")
        caps_raw = raw.get("capabilities")
        if isinstance(caps_raw, str):
            caps_list = [c.strip().lower() for c in caps_raw.split(",") if c.strip()]
        elif isinstance(caps_raw, Sequence):
            caps_list = [str(c).strip().lower() for c in caps_raw if str(c).strip()]
        else:
            caps_list = ["chat"]
        caps = tuple(dict.fromkeys(caps_list))
        if not caps or any(c not in VALID_CAPABILITIES for c in caps):
            raise ValueError(f"模型 {mid} 能力标签无效：{caps}")

        effort = str(raw.get("reasoning_effort") or "default").strip().lower()
        if effort not in VALID_REASONING_EFFORTS:
            raise ValueError(f"模型 {mid} 推理强度无效：{effort}")
        style = str(raw.get("reasoning_style") or "openai_reasoning_effort").strip().lower()
        if style not in VALID_REASONING_STYLES:
            raise ValueError(f"模型 {mid} 推理协议风格无效：{style}")

        timeout_raw = raw.get("timeout_seconds")
        timeout_val: float | None = None
        if timeout_raw is not None and str(timeout_raw).strip() != "":
            if isinstance(timeout_raw, bool):
                raise ValueError(f"模型 {mid} 超时秒数无效")
            try:
                timeout_val = float(timeout_raw)
            except (TypeError, ValueError):
                raise ValueError(f"模型 {mid} 超时秒数无效") from None
            if not math.isfinite(timeout_val) or timeout_val <= 0 or timeout_val > 300:
                raise ValueError(f"模型 {mid} 超时秒数必须在 (0, 300] 之间")
            timeout_val = round(timeout_val, 2)

        temp_raw = raw.get("temperature")
        temp_val: float | None = None
        if temp_raw is not None and str(temp_raw).strip() != "":
            if isinstance(temp_raw, bool):
                raise ValueError(f"模型 {mid} temperature 无效")
            try:
                temp_val = float(temp_raw)
            except (TypeError, ValueError):
                raise ValueError(f"模型 {mid} temperature 无效") from None
            if not math.isfinite(temp_val) or temp_val < 0.0 or temp_val > 2.0:
                raise ValueError(f"模型 {mid} temperature 必须在 [0.0, 2.0] 之间")
            temp_val = round(temp_val, 3)

        return cls(
            id=mid,
            name=name,
            provider_id=provider_id,
            model_name=model_name,
            capabilities=caps,
            reasoning_effort=effort,
            reasoning_style=style,
            timeout_seconds=timeout_val,
            temperature=temp_val,
            enabled=_parse_enabled(raw, f"模型 {mid}"),
        )


@dataclass(frozen=True, slots=True)
class SlotConfig:
    primary: str = ""
    fallbacks: tuple[str, ...] = ()

    def ordered_ids(self) -> tuple[str, ...]:
        seen: list[str] = []
        for mid in (self.primary, *self.fallbacks):
            clean = (mid or "").strip()
            if clean and clean not in seen:
                seen.append(clean)
        return tuple(seen)

    def to_dict(self) -> dict[str, Any]:
        return {"primary": self.primary, "fallbacks": list(self.fallbacks)}

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any] | None) -> SlotConfig:
        if not isinstance(raw, Mapping):
            return cls()
        primary = str(raw.get("primary") or "").strip()
        fb_raw = raw.get("fallbacks") or ()
        if isinstance(fb_raw, str):
            fbs = [x.strip() for x in fb_raw.split(",") if x.strip()]
        elif isinstance(fb_raw, Sequence):
            fbs = [str(x).strip() for x in fb_raw if str(x).strip()]
        else:
            fbs = []
        dedup_fbs = tuple(dict.fromkeys(x for x in fbs if x != primary))
        return cls(primary=primary, fallbacks=dedup_fbs)


@dataclass(frozen=True, slots=True)
class ResolvedModel:
    """Concrete runtime binding of one ModelConfig + its ProviderConfig."""

    model: ModelConfig
    provider: ProviderConfig

    @property
    def id(self) -> str:
        return self.model.id

    @property
    def protocol(self) -> str:
        return self.provider.protocol

    @property
    def effective_timeout_seconds(self) -> float:
        if self.model.timeout_seconds is not None:
            return self.model.timeout_seconds
        return self.provider.default_timeout_seconds


@dataclass(frozen=True, slots=True)
class ModelsConfig:
    schema_version: int = MODELS_CONFIG_SCHEMA_VERSION
    providers: tuple[ProviderConfig, ...] = ()
    models: tuple[ModelConfig, ...] = ()
    slots: dict[str, SlotConfig] = field(default_factory=dict)
    source: str = "file"  # "file" | "env_fallback"

    def provider_map(self) -> dict[str, ProviderConfig]:
        return {p.id: p for p in self.providers}

    def model_map(self) -> dict[str, ModelConfig]:
        return {m.id: m for m in self.models}

    def validate(self) -> None:
        prov_ids: set[str] = set()
        prov_by_id: dict[str, ProviderConfig] = {}
        for p in self.providers:
            if p.id in prov_ids:
                raise ValueError(f"重复的提供商 ID：{p.id}")
            if (
                isinstance(p.default_timeout_seconds, bool)
                or not math.isfinite(p.default_timeout_seconds)
                or p.default_timeout_seconds <= 0
                or p.default_timeout_seconds > 300
            ):
                raise ValueError(f"提供商 {p.id} 超时秒数必须在 (0, 300] 之间且为有限数值")
            if (
                isinstance(p.max_concurrency, bool)
                or not isinstance(p.max_concurrency, int)
                or p.max_concurrency < 1
                or p.max_concurrency > MAX_PROVIDER_MAX_CONCURRENCY
            ):
                raise ValueError(
                    f"提供商 {p.id} 并发上限必须在 1..{MAX_PROVIDER_MAX_CONCURRENCY} 之间"
                )
            prov_ids.add(p.id)
            prov_by_id[p.id] = p

        model_ids: set[str] = set()
        model_by_id: dict[str, ModelConfig] = {}
        for m in self.models:
            if m.id in model_ids:
                raise ValueError(f"重复的模型 ID：{m.id}")
            if m.provider_id not in prov_by_id:
                raise ValueError(f"模型 {m.id} 引用了不存在的提供商：{m.provider_id}")
            if m.timeout_seconds is not None and (
                isinstance(m.timeout_seconds, bool)
                or not math.isfinite(m.timeout_seconds)
                or m.timeout_seconds <= 0
                or m.timeout_seconds > 300
            ):
                raise ValueError(f"模型 {m.id} 超时秒数必须在 (0, 300] 之间且为有限数值")
            if m.temperature is not None and (
                isinstance(m.temperature, bool)
                or not math.isfinite(m.temperature)
                or m.temperature < 0.0
                or m.temperature > 2.0
            ):
                raise ValueError(f"模型 {m.id} temperature 必须在 [0.0, 2.0] 之间且为有限数值")
            prov = prov_by_id[m.provider_id]
            if prov.protocol == "systemone" and set(m.capabilities) != {"decision"}:
                raise ValueError(f"SystemOne 提供商下的模型 {m.id} 仅支持 decision 能力")
            model_ids.add(m.id)
            model_by_id[m.id] = m

        for slot_name, slot_cfg in self.slots.items():
            if slot_name not in CANONICAL_SLOTS:
                raise ValueError(f"未知业务槽位：{slot_name}")
            allowed_caps = SLOT_ALLOWED_CAPABILITIES[slot_name]
            ordered = slot_cfg.ordered_ids()
            for mid in ordered:
                if mid not in model_by_id:
                    raise ValueError(f"槽位 {slot_name} 引用了不存在的模型：{mid}")
                m = model_by_id[mid]
                if not any(cap in allowed_caps for cap in m.capabilities):
                    raise ValueError(
                        f"模型 {mid} 的能力 {list(m.capabilities)} 不适用于槽位 {slot_name}"
                    )
            if slot_name == SLOT_RAG_EMBEDDING and len(ordered) > 1:
                primary_model_name = model_by_id[ordered[0]].model_name
                for fb_id in ordered[1:]:
                    fb_name = model_by_id[fb_id].model_name
                    if fb_name != primary_model_name:
                        raise ValueError(
                            f"向量检索槽位 rag_embedding 禁止跨不同模型回退（主模型 {primary_model_name} != 回退模型 {fb_name}）；仅允许同模型多线路镜像。"
                        )

    def resolve_slot(self, slot_name: str, *, include_disabled: bool = False) -> list[ResolvedModel]:
        slot_cfg = self.slots.get(slot_name)
        if slot_cfg is None:
            return []
        provs = self.provider_map()
        mods = self.model_map()
        resolved: list[ResolvedModel] = []
        for mid in slot_cfg.ordered_ids():
            m = mods.get(mid)
            if m is None:
                continue
            p = provs.get(m.provider_id)
            if p is None:
                continue
            if not include_disabled and (not m.enabled or not p.enabled):
                continue
            resolved.append(ResolvedModel(model=m, provider=p))
        return resolved

    def resolve_model(self, model_id: str) -> ResolvedModel | None:
        m = self.model_map().get((model_id or "").strip())
        if m is None:
            return None
        p = self.provider_map().get(m.provider_id)
        if p is None:
            return None
        return ResolvedModel(model=m, provider=p)

    def to_dict(self, *, mask_secrets: bool = False) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "source": self.source,
            "providers": [p.to_dict(mask_secret=mask_secrets) for p in self.providers],
            "models": [m.to_dict() for m in self.models],
            "slots": {
                name: self.slots.get(name, SlotConfig()).to_dict()
                for name in CANONICAL_SLOTS
            },
        }

    @classmethod
    def from_dict(
        cls,
        raw: Mapping[str, Any],
        *,
        source: str = "file",
        allow_private: bool | None = None,
    ) -> ModelsConfig:
        if not isinstance(raw, Mapping):
            raise ValueError("models 配置根节点必须为 JSON 对象")
        raw_providers = raw.get("providers")
        if raw_providers is None:
            raw_providers = ()
        elif not isinstance(raw_providers, (list, tuple)):
            raise ValueError("providers 字段必须为数组")
        providers_list: list[ProviderConfig] = []
        for item in raw_providers:
            if not isinstance(item, Mapping):
                raise ValueError("providers 数组项必须为对象")
            providers_list.append(ProviderConfig.from_dict(item, allow_private=allow_private))

        raw_models = raw.get("models")
        if raw_models is None:
            raw_models = ()
        elif not isinstance(raw_models, (list, tuple)):
            raise ValueError("models 字段必须为数组")
        models_list: list[ModelConfig] = []
        for item in raw_models:
            if not isinstance(item, Mapping):
                raise ValueError("models 数组项必须为对象")
            models_list.append(ModelConfig.from_dict(item))

        raw_slots = raw.get("slots") if isinstance(raw.get("slots"), Mapping) else {}
        slots: dict[str, SlotConfig] = {}
        for name in CANONICAL_SLOTS:
            slots[name] = SlotConfig.from_dict(raw_slots.get(name))
        cfg = cls(
            schema_version=int(raw.get("schema_version") or MODELS_CONFIG_SCHEMA_VERSION),
            providers=tuple(providers_list),
            models=tuple(models_list),
            slots=slots,
            source=source,
        )
        cfg.validate()
        return cfg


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
