"""Static data and helpers for model config."""

from __future__ import annotations

import re
from typing import Any, Collection, Mapping
from urllib.parse import urlparse
from .decision_client import build_systemone_url
from .shared import validate_http_base_url as _shared_validate_http_base_url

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
