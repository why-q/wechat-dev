"""Chat and embedding operations for the unified model router."""

from __future__ import annotations

import time
from typing import Any, Mapping, Sequence

from .model_config import CHAT_COMPATIBLE_PROTOCOLS, ResolvedModel
from .llm_client_support import (
    RETRYABLE_TRANSIENT_CODES,
    ChatCallResult,
    ModelRouterError,
    _LOGGER,
    _compute_backoff_delay,
    _is_network_retryable_code,
    _parse_retry_after_seconds,
    _safe_exc_code,
    _validate_embedding_vectors,
)
from .runtime_logs import log_debug, log_error, log_info, log_warning
from .shared import extract_json_object


class _ModelRequestMethods:
    """Router methods for chat completion and embedding requests."""

    def chat_text(
        self,
        slot_name: str,
        messages: Sequence[Mapping[str, str]],
        *,
        json_mode: bool = False,
        temperature: float | None = None,
    ) -> ChatCallResult:
        """Execute chat completion across a slot's ordered primary -> fallbacks chain."""
        candidates = [
            rm
            for rm in self.registry.resolve_slot(slot_name)
            if rm.protocol in CHAT_COMPATIBLE_PROTOCOLS
        ]
        if not candidates:
            raise ModelRouterError("slot_unconfigured", f"槽位 {slot_name} 未配置可用对话模型")

        attempts: list[dict[str, Any]] = []
        last_code = "all_failed"
        pending: list[tuple[int, ResolvedModel]] = list(enumerate(candidates))
        for retry_round in range(self._transient_retries + 1):
            retryable_next: list[tuple[int, ResolvedModel]] = []
            network_retryable_next: list[tuple[int, ResolvedModel]] = []
            max_retry_after: float | None = None
            last_retryable_code = ""
            last_network_code = ""
            for idx, resolved in pending:
                t0 = time.monotonic()
                try:
                    with self._provider_slot(resolved):
                        content = self._chat_caller(
                            resolved,
                            messages,
                            json_mode=json_mode,
                            temperature=temperature,
                            timeout_seconds=resolved.effective_timeout_seconds,
                        )
                    if not isinstance(content, str) or not content.strip():
                        raise RuntimeError("empty_content")
                    dur_ms = int(round((time.monotonic() - t0) * 1000))
                    if json_mode:
                        # Validate JSON immediately so malformed output triggers failover to fallback model!
                        extract_json_object(content)
                    attempts.append(
                        {
                            "model_id": resolved.id,
                            "provider_id": resolved.provider.id,
                            "model_name": resolved.model.model_name,
                            "ok": True,
                            "error": "",
                            "duration_ms": dur_ms,
                        }
                    )
                    log_debug(
                        "llm",
                        "llm.call_ok",
                        f"模型对话调用成功：{resolved.id}（slot={slot_name}）",
                        duration_ms=dur_ms,
                        detail={
                            "slot": slot_name,
                            "model_id": resolved.id,
                            "provider_id": resolved.provider.id,
                            "protocol": resolved.protocol,
                            "attempt": idx + 1,
                            "total_candidates": len(candidates),
                            "retry_round": retry_round,
                            "json_mode": json_mode,
                        },
                    )
                    if idx > 0:
                        log_info(
                            "llm",
                            "llm.failover_ok",
                            f"模型路由备选接管成功：{slot_name} -> {resolved.id}（第 {idx + 1}/{len(candidates)} 候选）",
                            flow_stage="模型路由 → 备选模型接管",
                            duration_ms=dur_ms,
                            detail={
                                "slot": slot_name,
                                "model_id": resolved.id,
                                "provider_id": resolved.provider.id,
                                "protocol": resolved.protocol,
                                "attempt": idx + 1,
                                "total_candidates": len(candidates),
                                "retry_round": retry_round,
                            },
                            also_stdlib=False,
                        )
                        _LOGGER.info(
                            "Model failover succeeded: slot=%s used_model=%s attempt=%d/%d duration_ms=%d",
                            slot_name,
                            resolved.id,
                            idx + 1,
                            len(candidates),
                            dur_ms,
                            extra={"_runtime_log_recorded": True},
                        )
                    return ChatCallResult(
                        content=content,
                        model_id=resolved.id,
                        provider_id=resolved.provider.id,
                        model_name=resolved.model.model_name,
                        duration_ms=dur_ms,
                        attempts=tuple(attempts),
                        fallback_used=idx > 0,
                    )
                except Exception as exc:
                    dur_ms = int(round((time.monotonic() - t0) * 1000))
                    code = "llm_invalid_json" if isinstance(exc, ValueError) and json_mode else _safe_exc_code(exc)
                    last_code = code
                    if code in RETRYABLE_TRANSIENT_CODES:
                        retryable_next.append((idx, resolved))
                        last_retryable_code = code
                        ra = _parse_retry_after_seconds(exc)
                        if ra is not None and (max_retry_after is None or ra > max_retry_after):
                            max_retry_after = ra
                    elif _is_network_retryable_code(code):
                        network_retryable_next.append((idx, resolved))
                        last_network_code = code
                    attempts.append(
                        {
                            "model_id": resolved.id,
                            "provider_id": resolved.provider.id,
                            "model_name": resolved.model.model_name,
                            "ok": False,
                            "error": code,
                            "duration_ms": dur_ms,
                        }
                    )
                    log_warning(
                        "llm",
                        "llm.candidate_failed",
                        f"模型候选调用失败：{resolved.id}（slot={slot_name}，code={code}，第 {idx + 1}/{len(candidates)}）",
                        flow_stage="模型路由 → 候选失败",
                        duration_ms=dur_ms,
                        detail={
                            "slot": slot_name,
                            "model_id": resolved.id,
                            "provider_id": resolved.provider.id,
                            "protocol": resolved.protocol,
                            "attempt": idx + 1,
                            "total_candidates": len(candidates),
                            "retry_round": retry_round,
                            "code": code,
                        },
                        also_stdlib=False,
                    )
                    _LOGGER.warning(
                        "Model call failed: slot=%s model=%s attempt=%d/%d code=%s duration_ms=%d",
                        slot_name,
                        resolved.id,
                        idx + 1,
                        len(candidates),
                        code,
                        dur_ms,
                        extra={"_runtime_log_recorded": True},
                    )
            next_pending = retryable_next
            next_base = self._backoff_base_seconds
            next_code = last_retryable_code or last_code
            if (
                not next_pending
                and network_retryable_next
                and len(candidates) == 1
            ):
                next_pending = network_retryable_next
                next_base = min(self._backoff_base_seconds, 1.0)
                next_code = last_network_code or last_code
            if not next_pending or retry_round >= self._transient_retries:
                break
            delay = _compute_backoff_delay(
                retry_round,
                base_seconds=next_base,
                max_seconds=self._backoff_max_seconds,
                retry_after=max_retry_after,
            )
            self._sleep_backoff(
                slot_name=slot_name,
                retry_round=retry_round,
                delay=delay,
                last_code=next_code,
                candidate_count=len(next_pending),
            )
            pending = next_pending

        log_error(
            "llm",
            "llm.all_failed",
            f"槽位 {slot_name} 全部 {len(candidates)} 个对话候选模型失败（last={last_code}）",
            flow_stage="模型路由 → 全部候选失败",
            detail={
                "slot": slot_name,
                "total_candidates": len(candidates),
                "last_code": last_code,
                "attempts": attempts,
            },
        )
        raise ModelRouterError(
            last_code,
            f"槽位 {slot_name} 全部 {len(candidates)} 个候选模型调用失败（last={last_code}）",
            attempts=attempts,
        )

    def chat_json(
        self,
        slot_name: str,
        *,
        system_prompt: str,
        user_prompt: str,
        temperature: float | None = 0.1,
    ) -> tuple[dict[str, Any], ChatCallResult]:
        """Execute JSON-mode chat completion with failover and return (parsed_dict, result)."""
        messages: list[dict[str, str]] = []
        if system_prompt.strip():
            messages.append({"role": "system", "content": system_prompt})
        messages.append({"role": "user", "content": user_prompt})
        res = self.chat_text(
            slot_name,
            messages,
            json_mode=True,
            temperature=temperature,
        )
        return extract_json_object(res.content), res

    def embed_texts(
        self,
        slot_name: str,
        texts: Sequence[str],
    ) -> list[list[float]]:
        """Execute embeddings across a slot's ordered same-model mirror failover chain."""
        candidates = [
            rm
            for rm in self.registry.resolve_slot(slot_name)
            if rm.protocol in CHAT_COMPATIBLE_PROTOCOLS and "embedding" in rm.model.capabilities
        ]
        if not candidates:
            raise ModelRouterError("slot_unconfigured", f"槽位 {slot_name} 未配置可用 Embedding 模型")

        text_list = [str(t) for t in texts]
        if not text_list:
            return []

        attempts: list[dict[str, Any]] = []
        last_code = "all_failed"
        pending: list[tuple[int, ResolvedModel]] = list(enumerate(candidates))
        for retry_round in range(self._transient_retries + 1):
            retryable_next: list[tuple[int, ResolvedModel]] = []
            network_retryable_next: list[tuple[int, ResolvedModel]] = []
            max_retry_after: float | None = None
            last_retryable_code = ""
            last_network_code = ""
            for idx, resolved in pending:
                t0 = time.monotonic()
                try:
                    with self._provider_slot(resolved):
                        raw_vectors = self._embedding_caller(
                            resolved,
                            text_list,
                            timeout_seconds=resolved.effective_timeout_seconds,
                        )
                    vectors = _validate_embedding_vectors(raw_vectors, len(text_list))
                    dur_ms = int(round((time.monotonic() - t0) * 1000))
                    attempts.append(
                        {
                            "model_id": resolved.id,
                            "provider_id": resolved.provider.id,
                            "model_name": resolved.model.model_name,
                            "ok": True,
                            "error": "",
                            "duration_ms": dur_ms,
                        }
                    )
                    log_debug(
                        "llm",
                        "llm.call_ok",
                        f"模型向量调用成功：{resolved.id}（slot={slot_name}，batch={len(text_list)}）",
                        duration_ms=dur_ms,
                        detail={
                            "slot": slot_name,
                            "model_id": resolved.id,
                            "provider_id": resolved.provider.id,
                            "protocol": resolved.protocol,
                            "attempt": idx + 1,
                            "total_candidates": len(candidates),
                            "retry_round": retry_round,
                            "batch_size": len(text_list),
                        },
                    )
                    if idx > 0:
                        log_info(
                            "llm",
                            "llm.failover_ok",
                            f"向量模型备选接管成功：{slot_name} -> {resolved.id}（第 {idx + 1}/{len(candidates)} 候选）",
                            flow_stage="模型路由 → 备选模型接管",
                            duration_ms=dur_ms,
                            detail={
                                "slot": slot_name,
                                "model_id": resolved.id,
                                "provider_id": resolved.provider.id,
                                "protocol": resolved.protocol,
                                "attempt": idx + 1,
                                "total_candidates": len(candidates),
                                "retry_round": retry_round,
                            },
                            also_stdlib=False,
                        )
                        _LOGGER.info(
                            "Model failover succeeded: slot=%s used_model=%s attempt=%d/%d duration_ms=%d",
                            slot_name,
                            resolved.id,
                            idx + 1,
                            len(candidates),
                            dur_ms,
                            extra={"_runtime_log_recorded": True},
                        )
                    return vectors
                except Exception as exc:
                    dur_ms = int(round((time.monotonic() - t0) * 1000))
                    code = _safe_exc_code(exc)
                    last_code = code
                    if code in RETRYABLE_TRANSIENT_CODES:
                        retryable_next.append((idx, resolved))
                        last_retryable_code = code
                        ra = _parse_retry_after_seconds(exc)
                        if ra is not None and (max_retry_after is None or ra > max_retry_after):
                            max_retry_after = ra
                    elif _is_network_retryable_code(code):
                        network_retryable_next.append((idx, resolved))
                        last_network_code = code
                    attempts.append(
                        {
                            "model_id": resolved.id,
                            "provider_id": resolved.provider.id,
                            "model_name": resolved.model.model_name,
                            "ok": False,
                            "error": code,
                            "duration_ms": dur_ms,
                        }
                    )
                    log_warning(
                        "llm",
                        "llm.candidate_failed",
                        f"向量候选模型失败：{resolved.id}（slot={slot_name}，code={code}，第 {idx + 1}/{len(candidates)}）",
                        flow_stage="模型路由 → 候选失败",
                        duration_ms=dur_ms,
                        detail={
                            "slot": slot_name,
                            "model_id": resolved.id,
                            "provider_id": resolved.provider.id,
                            "protocol": resolved.protocol,
                            "attempt": idx + 1,
                            "total_candidates": len(candidates),
                            "retry_round": retry_round,
                            "code": code,
                        },
                        also_stdlib=False,
                    )
                    _LOGGER.warning(
                        "Model call failed: slot=%s model=%s attempt=%d/%d code=%s duration_ms=%d",
                        slot_name,
                        resolved.id,
                        idx + 1,
                        len(candidates),
                        code,
                        dur_ms,
                        extra={"_runtime_log_recorded": True},
                    )
            next_pending = retryable_next
            next_base = self._backoff_base_seconds
            next_code = last_retryable_code or last_code
            if (
                not next_pending
                and network_retryable_next
                and len(candidates) == 1
            ):
                next_pending = network_retryable_next
                next_base = min(self._backoff_base_seconds, 1.0)
                next_code = last_network_code or last_code
            if not next_pending or retry_round >= self._transient_retries:
                break
            delay = _compute_backoff_delay(
                retry_round,
                base_seconds=next_base,
                max_seconds=self._backoff_max_seconds,
                retry_after=max_retry_after,
            )
            self._sleep_backoff(
                slot_name=slot_name,
                retry_round=retry_round,
                delay=delay,
                last_code=next_code,
                candidate_count=len(next_pending),
            )
            pending = next_pending

        log_error(
            "llm",
            "llm.all_failed",
            f"槽位 {slot_name} 全部 {len(candidates)} 个向量候选模型失败（last={last_code}）",
            flow_stage="模型路由 → 全部候选失败",
            detail={
                "slot": slot_name,
                "total_candidates": len(candidates),
                "last_code": last_code,
                "attempts": attempts,
            },
        )
        raise ModelRouterError(
            last_code,
            f"槽位 {slot_name} 全部 {len(candidates)} 个候选模型调用失败（last={last_code}）",
            attempts=attempts,
        )
