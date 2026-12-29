"""Static data and helpers for model config."""

from __future__ import annotations

from dataclasses import dataclass, field
import math
from typing import Any, Mapping, Sequence
from ._model_config_data import (
    CANONICAL_SLOTS,
    DEFAULT_PROVIDER_MAX_CONCURRENCY,
    MAX_PROVIDER_MAX_CONCURRENCY,
    MODELS_CONFIG_SCHEMA_VERSION,
    SLOT_ALLOWED_CAPABILITIES,
    SLOT_RAG_EMBEDDING,
    VALID_CAPABILITIES,
    VALID_PROTOCOLS,
    VALID_REASONING_EFFORTS,
    VALID_REASONING_STYLES,
    _SAFE_ID_RE,
    _parse_enabled,
    _parse_max_concurrency,
    mask_api_key,
    validate_http_base_url,
)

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
