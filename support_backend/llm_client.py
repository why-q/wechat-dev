"""Slot-based model router with ordered fallback chains and provider concurrency."""

from __future__ import annotations

from contextlib import AbstractContextManager
import time
from typing import Any, Callable, Mapping, Sequence

from .decision_client import DecisionAnswer, DecisionClientError, SystemOneClient
from .llm_client_decision import _ModelDecisionMethods
from .llm_client_requests import _ModelRequestMethods
from .llm_client_support import (
    DEFAULT_BACKOFF_BASE_SECONDS,
    DEFAULT_BACKOFF_MAX_SECONDS,
    DEFAULT_TRANSIENT_RETRIES,
    RETRYABLE_TRANSIENT_CODES,
    ChatCallResult,
    ChatCallerFn,
    EmbeddingCallerFn,
    ModelRouterError,
    SystemOneCallerFn,
    _DynamicConcurrencyGate,
    _LOGGER,
    _PROVIDER_QUEUE_TIMEOUT_SECONDS,
    _build_chat_decision_prompts,
    _default_openai_chat_caller,
    _default_openai_embedding_caller,
    _default_openai_responses_caller,
    _default_systemone_caller,
    _endpoint_concurrency_key,
    _extract_responses_output_text,
    _is_param_compatibility_error,
    _open_openai_client,
    _parse_chat_decision_json,
    _parse_retry_after_seconds,
    _provider_concurrency_key,
    _safe_exc_code,
    build_reasoning_kwargs,
)
from .model_config import (
    CHAT_COMPATIBLE_PROTOCOLS,
    DEFAULT_PROVIDER_MAX_CONCURRENCY,
    PROTOCOL_OPENAI_CHAT,
    PROTOCOL_OPENAI_RESPONSES,
    SLOT_RAG_EMBEDDING,
    SLOT_TIER1_DECISION,
    VALID_PROTOCOLS,
    ModelRegistry,
    ResolvedModel,
    normalize_openai_base_url,
)
from .prompts import render_prompt_placeholders
from .runtime_logs import log_debug, log_error, log_info, log_warning
from .shared import build_ssrf_safe_httpx_client, extract_json_object, normalized_url_origin


class UnifiedModelRouter(_ModelRequestMethods, _ModelDecisionMethods):
    """Slot-based model router with ordered fallback chains, OpenAI SDK chat/embedding, and SystemOne->Chat failover."""

    def __init__(
        self,
        registry: ModelRegistry,
        *,
        chat_caller: ChatCallerFn | None = None,
        embedding_caller: EmbeddingCallerFn | None = None,
        systemone_caller: SystemOneCallerFn | None = None,
        transient_retries: int = DEFAULT_TRANSIENT_RETRIES,
        backoff_base_seconds: float = DEFAULT_BACKOFF_BASE_SECONDS,
        backoff_max_seconds: float = DEFAULT_BACKOFF_MAX_SECONDS,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self.registry = registry
        self._transient_retries = max(0, int(transient_retries))
        self._backoff_base_seconds = max(0.0, float(backoff_base_seconds))
        self._backoff_max_seconds = max(0.0, float(backoff_max_seconds))
        self._sleep_fn = sleep_fn
        self._concurrency_gate = _DynamicConcurrencyGate()

        if chat_caller is not None:
            self._chat_caller = chat_caller
        else:
            def _bound_chat_caller(
                resolved: ResolvedModel,
                messages: Sequence[Mapping[str, str]],
                *,
                json_mode: bool,
                temperature: float | None,
                timeout_seconds: float,
            ) -> str:
                allow_priv = (
                    self.registry.allow_private_urls()
                    if isinstance(self.registry, ModelRegistry)
                    else None
                )
                return _default_openai_chat_caller(
                    resolved,
                    messages,
                    json_mode=json_mode,
                    temperature=temperature,
                    timeout_seconds=timeout_seconds,
                    allow_private=allow_priv,
                )

            self._chat_caller = _bound_chat_caller

        if embedding_caller is not None:
            self._embedding_caller = embedding_caller
        else:
            def _bound_embedding_caller(
                resolved: ResolvedModel,
                texts: Sequence[str],
                *,
                timeout_seconds: float,
            ) -> list[list[float]]:
                allow_priv = (
                    self.registry.allow_private_urls()
                    if isinstance(self.registry, ModelRegistry)
                    else None
                )
                return _default_openai_embedding_caller(
                    resolved,
                    texts,
                    timeout_seconds=timeout_seconds,
                    allow_private=allow_priv,
                )

            self._embedding_caller = _bound_embedding_caller

        if systemone_caller is not None:
            self._systemone_caller = systemone_caller
        else:
            def _bound_systemone_caller(
                resolved: ResolvedModel,
                *,
                state: Any,
                questions: dict[str, dict[str, Any]],
            ) -> tuple[dict[str, DecisionAnswer], int]:
                allow_priv = (
                    self.registry.allow_private_urls()
                    if isinstance(self.registry, ModelRegistry)
                    else None
                )
                return _default_systemone_caller(
                    resolved,
                    state=state,
                    questions=questions,
                    allow_private=allow_priv,
                )

            self._systemone_caller = _bound_systemone_caller

    def _effective_concurrency_limit(self, resolved: ResolvedModel) -> tuple[str, int]:
        """Return (endpoint_key, min_cap) across enabled providers sharing the same (origin, api_key)."""
        key = _endpoint_concurrency_key(resolved)
        fallback_cap = max(1, int(resolved.provider.max_concurrency or DEFAULT_PROVIDER_MAX_CONCURRENCY))
        sibling_caps: list[int] = []
        get_cfg = getattr(self.registry, "get_config", None)
        if callable(get_cfg):
            try:
                cfg = get_cfg()
                providers = getattr(cfg, "providers", ()) or ()
                for prov in providers:
                    if not getattr(prov, "enabled", True):
                        continue
                    if _provider_concurrency_key(prov) == key:
                        raw_cap = getattr(prov, "max_concurrency", None)
                        if isinstance(raw_cap, int) and not isinstance(raw_cap, bool) and raw_cap > 0:
                            sibling_caps.append(raw_cap)
            except Exception:
                pass
        if not sibling_caps:
            return key, fallback_cap
        return key, min(sibling_caps)

    def _provider_slot(self, resolved: ResolvedModel) -> AbstractContextManager[None]:
        return self._concurrency_gate.slot(
            *self._effective_concurrency_limit(resolved),
            wait_seconds=min(_PROVIDER_QUEUE_TIMEOUT_SECONDS, resolved.effective_timeout_seconds),
        )

    def _sleep_backoff(
        self,
        *,
        slot_name: str,
        retry_round: int,
        delay: float,
        last_code: str,
        candidate_count: int,
    ) -> None:
        if delay <= 0:
            return
        log_warning(
            "llm",
            "llm.backoff_wait",
            f"槽位 {slot_name} 遇到瞬态错误（{last_code}），退避等待 {delay:.2f}s 后重试（第 {retry_round + 1}/{self._transient_retries} 轮）",
            flow_stage="模型路由 → 限流退避等待",
            detail={
                "slot": slot_name,
                "code": last_code,
                "delay_seconds": round(delay, 3),
                "retry_round": retry_round + 1,
                "max_retries": self._transient_retries,
                "retry_candidates": candidate_count,
            },
            also_stdlib=False,
        )
        _LOGGER.warning(
            "Model router backoff wait: slot=%s code=%s delay_s=%.2f retry_round=%d/%d",
            slot_name,
            last_code,
            delay,
            retry_round + 1,
            self._transient_retries,
            extra={"_runtime_log_recorded": True},
        )
        self._sleep_fn(delay)

    def is_slot_ready(self, slot_name: str) -> bool:
        resolved = self.registry.resolve_slot(slot_name)
        if slot_name == SLOT_TIER1_DECISION:
            return any(rm.protocol in VALID_PROTOCOLS for rm in resolved)
        if slot_name == SLOT_RAG_EMBEDDING:
            return any(
                rm.protocol in CHAT_COMPATIBLE_PROTOCOLS and "embedding" in rm.model.capabilities
                for rm in resolved
            )
        return any(rm.protocol in CHAT_COMPATIBLE_PROTOCOLS for rm in resolved)
