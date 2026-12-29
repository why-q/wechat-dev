"""Tier 1 decision evaluation and model probing operations."""

from __future__ import annotations

import time
from typing import Any

from .decision_client import DecisionAnswer, DecisionClientError
from .llm_client_support import (
    RETRYABLE_TRANSIENT_CODES,
    _LOGGER,
    _build_chat_decision_prompts,
    _compute_backoff_delay,
    _is_network_retryable_code,
    _parse_chat_decision_json,
    _parse_retry_after_seconds,
    _safe_exc_code,
    _validate_embedding_vectors,
)
from .model_config import PROTOCOL_OPENAI_RESPONSES, SLOT_TIER1_DECISION, ResolvedModel
from .runtime_logs import log_debug, log_error, log_info, log_warning
from .shared import extract_json_object


class _ModelDecisionMethods:
    """Router methods for structured decisions and connectivity probes."""

    def evaluate_decision(
        self,
        *,
        state: Any,
        questions: dict[str, dict[str, Any]],
        slot_name: str = SLOT_TIER1_DECISION,
        chat_wrapper_template: str | None = None,
        prompt_catalog: Any = None,
    ) -> tuple[dict[str, DecisionAnswer], int]:
        """Evaluate Tier 1b decision across ordered chain, seamlessly failing over SystemOne -> OpenAI Chat JSON."""
        candidates = self.registry.resolve_slot(slot_name)
        if not candidates:
            raise DecisionClientError("unconfigured")

        attempts: list[dict[str, Any]] = []
        last_reason = "error"
        pending: list[tuple[int, ResolvedModel]] = list(enumerate(candidates))
        decision_base = min(self._backoff_base_seconds, 1.0)
        decision_cap = min(self._backoff_max_seconds, 4.0)
        for retry_round in range(self._transient_retries + 1):
            retryable_next: list[tuple[int, ResolvedModel]] = []
            network_retryable_next: list[tuple[int, ResolvedModel]] = []
            max_retry_after: float | None = None
            last_retryable_code = ""
            last_network_code = ""
            for idx, resolved in pending:
                t0 = time.monotonic()
                try:
                    if resolved.protocol == "systemone":
                        with self._provider_slot(resolved):
                            answers, duration_ms = self._systemone_caller(
                                resolved,
                                state=state,
                                questions=questions,
                            )
                        dur_ms = int(duration_ms)
                        log_debug(
                            "llm",
                            "llm.call_ok",
                            f"决策模型调用成功：{resolved.id}（protocol=systemone）",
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
                        )
                        if idx > 0:
                            log_info(
                                "llm",
                                "llm.failover_ok",
                                f"决策备选模型接管成功：{slot_name} -> {resolved.id}（第 {idx + 1}/{len(candidates)} 候选）",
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
                            )
                        return answers, dur_ms

                    # Fallback or primary ordinary OpenAI Chat model doing strict JSON routing!
                    effective_wrapper = chat_wrapper_template
                    if (
                        not (isinstance(effective_wrapper, str) and effective_wrapper.strip())
                        and prompt_catalog is not None
                    ):
                        getter = getattr(prompt_catalog, "get_prompt_text", None)
                        if callable(getter):
                            effective_wrapper = getter("tier1_decision_chat_wrapper")
                    sys_prompt, usr_prompt = _build_chat_decision_prompts(
                        state=state,
                        questions=questions,
                        chat_wrapper_template=effective_wrapper,
                    )
                    with self._provider_slot(resolved):
                        raw = self._chat_caller(
                            resolved,
                            [
                                {"role": "system", "content": sys_prompt},
                                {"role": "user", "content": usr_prompt},
                            ],
                            json_mode=True,
                            temperature=0.0,
                            timeout_seconds=resolved.effective_timeout_seconds,
                        )
                    try:
                        parsed = extract_json_object(raw)
                    except (ValueError, OverflowError):
                        raise DecisionClientError("llm_invalid_json") from None
                    try:
                        answers = _parse_chat_decision_json(parsed, questions, protocol=resolved.protocol)
                    except (ValueError, OverflowError):
                        raise DecisionClientError("llm_invalid_decision") from None
                    duration_ms = int(round((time.monotonic() - t0) * 1000))
                    log_debug(
                        "llm",
                        "llm.call_ok",
                        f"决策模型调用成功：{resolved.id}（protocol={resolved.protocol}）",
                        duration_ms=duration_ms,
                        detail={
                            "slot": slot_name,
                            "model_id": resolved.id,
                            "provider_id": resolved.provider.id,
                            "protocol": resolved.protocol,
                            "attempt": idx + 1,
                            "total_candidates": len(candidates),
                            "retry_round": retry_round,
                        },
                    )
                    if idx > 0:
                        log_info(
                            "llm",
                            "llm.failover_ok",
                            f"决策备选模型接管成功：{slot_name} -> {resolved.id}（第 {idx + 1}/{len(candidates)} 候选）",
                            flow_stage="模型路由 → 备选模型接管",
                            duration_ms=duration_ms,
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
                            "Tier 1b decision failover succeeded via %s: model=%s attempt=%d/%d duration_ms=%d",
                            resolved.protocol,
                            resolved.id,
                            idx + 1,
                            len(candidates),
                            duration_ms,
                            extra={"_runtime_log_recorded": True},
                        )
                    return answers, duration_ms
                except DecisionClientError as exc:
                    dur_ms = int(round((time.monotonic() - t0) * 1000))
                    last_reason = exc.reason_code
                    if last_reason in RETRYABLE_TRANSIENT_CODES:
                        retryable_next.append((idx, resolved))
                        last_retryable_code = last_reason
                        ra = _parse_retry_after_seconds(exc)
                        if ra is not None and (max_retry_after is None or ra > max_retry_after):
                            max_retry_after = ra
                    elif _is_network_retryable_code(last_reason):
                        network_retryable_next.append((idx, resolved))
                        last_network_code = last_reason
                    attempts.append(
                        {
                            "model_id": resolved.id,
                            "provider_id": resolved.provider.id,
                            "protocol": resolved.protocol,
                            "ok": False,
                            "error": exc.reason_code,
                            "duration_ms": dur_ms,
                        }
                    )
                    log_warning(
                        "llm",
                        "llm.candidate_failed",
                        f"决策候选模型失败：{resolved.id}（protocol={resolved.protocol}，code={exc.reason_code}，第 {idx + 1}/{len(candidates)}）",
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
                            "code": exc.reason_code,
                        },
                        also_stdlib=False,
                    )
                    _LOGGER.warning(
                        "Decision candidate failed: model=%s protocol=%s attempt=%d/%d reason=%s",
                        resolved.id,
                        resolved.protocol,
                        idx + 1,
                        len(candidates),
                        exc.reason_code,
                        extra={"_runtime_log_recorded": True},
                    )
                except Exception as exc:
                    dur_ms = int(round((time.monotonic() - t0) * 1000))
                    last_reason = _safe_exc_code(exc)
                    if last_reason in RETRYABLE_TRANSIENT_CODES:
                        retryable_next.append((idx, resolved))
                        last_retryable_code = last_reason
                        ra = _parse_retry_after_seconds(exc)
                        if ra is not None and (max_retry_after is None or ra > max_retry_after):
                            max_retry_after = ra
                    elif _is_network_retryable_code(last_reason):
                        network_retryable_next.append((idx, resolved))
                        last_network_code = last_reason
                    attempts.append(
                        {
                            "model_id": resolved.id,
                            "provider_id": resolved.provider.id,
                            "protocol": resolved.protocol,
                            "ok": False,
                            "error": last_reason,
                            "duration_ms": dur_ms,
                        }
                    )
                    log_warning(
                        "llm",
                        "llm.candidate_failed",
                        f"决策候选模型失败：{resolved.id}（protocol={resolved.protocol}，code={last_reason}，第 {idx + 1}/{len(candidates)}）",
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
                            "code": last_reason,
                        },
                        also_stdlib=False,
                    )
                    _LOGGER.warning(
                        "Decision candidate failed: model=%s protocol=%s attempt=%d/%d reason=%s",
                        resolved.id,
                        resolved.protocol,
                        idx + 1,
                        len(candidates),
                        last_reason,
                        extra={"_runtime_log_recorded": True},
                    )
            next_pending = retryable_next
            next_base = decision_base
            next_code = last_retryable_code or last_reason
            if (
                not next_pending
                and network_retryable_next
                and len(candidates) == 1
            ):
                next_pending = network_retryable_next
                next_base = min(decision_base, 0.5)
                next_code = last_network_code or last_reason
            if not next_pending or retry_round >= self._transient_retries:
                break
            delay = _compute_backoff_delay(
                retry_round,
                base_seconds=next_base,
                max_seconds=decision_cap,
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
            f"槽位 {slot_name} 全部 {len(candidates)} 个决策候选模型失败（last={last_reason}）",
            flow_stage="模型路由 → 全部候选失败",
            detail={
                "slot": slot_name,
                "total_candidates": len(candidates),
                "last_code": last_reason,
                "attempts": attempts,
            },
        )
        raise DecisionClientError(last_reason)

    def probe_model(self, model_id: str) -> dict[str, Any]:
        """Run a fast, safe single-model connectivity probe for `/dashboard/admin/models`."""
        resolved = self.registry.resolve_model(model_id)
        if resolved is None:
            return {
                "ok": False,
                "model_id": model_id,
                "duration_ms": 0,
                "code": "not_found",
                "message": f"未找到模型：{model_id}",
                "preview": "",
            }
        t0 = time.monotonic()
        try:
            if resolved.protocol == "systemone":
                with self._provider_slot(resolved):
                    answers, dur = self._systemone_caller(
                        resolved,
                        state={"question": "图书馆几点开门？"},
                        questions={
                            "route": {
                                "type": "choice",
                                "instructions": "选择路由",
                                "criteria": {"public_qa": "公开咨询", "unknown": "其他"},
                            }
                        },
                    )
                route_ans = answers.get("route")
                choice = route_ans.choice if route_ans else ""
                return {
                    "ok": True,
                    "model_id": resolved.id,
                    "provider_id": resolved.provider.id,
                    "model_name": resolved.model.model_name,
                    "protocol": resolved.protocol,
                    "duration_ms": int(dur),
                    "code": "ok",
                    "message": "SystemOne 连通正常",
                    "preview": f"route={choice}",
                }

            if "embedding" in resolved.model.capabilities and "chat" not in resolved.model.capabilities:
                with self._provider_slot(resolved):
                    raw_vectors = self._embedding_caller(
                        resolved,
                        ["图书馆开馆时间测试"],
                        timeout_seconds=min(15.0, resolved.effective_timeout_seconds),
                    )
                vectors = _validate_embedding_vectors(raw_vectors, 1)
                dim = len(vectors[0])
                dur = int(round((time.monotonic() - t0) * 1000))
                return {
                    "ok": True,
                    "model_id": resolved.id,
                    "provider_id": resolved.provider.id,
                    "model_name": resolved.model.model_name,
                    "protocol": resolved.protocol,
                    "duration_ms": dur,
                    "code": "ok",
                    "message": f"Embedding 连通正常（向量维度 {dim}）",
                    "preview": f"dim={dim}",
                }

            with self._provider_slot(resolved):
                reply = self._chat_caller(
                    resolved,
                    [{"role": "user", "content": "Reply with one word: ok"}],
                    json_mode=False,
                    temperature=0.0,
                    timeout_seconds=min(15.0, resolved.effective_timeout_seconds),
                )
            dur = int(round((time.monotonic() - t0) * 1000))
            proto_label = (
                "OpenAI Responses"
                if resolved.protocol == PROTOCOL_OPENAI_RESPONSES
                else "OpenAI Chat"
            )
            return {
                "ok": True,
                "model_id": resolved.id,
                "provider_id": resolved.provider.id,
                "model_name": resolved.model.model_name,
                "protocol": resolved.protocol,
                "duration_ms": dur,
                "code": "ok",
                "message": f"{proto_label} 连通正常",
                "preview": reply.strip()[:80],
            }
        except Exception as exc:
            dur = int(round((time.monotonic() - t0) * 1000))
            code = exc.reason_code if isinstance(exc, DecisionClientError) else _safe_exc_code(exc)
            return {
                "ok": False,
                "model_id": resolved.id,
                "provider_id": resolved.provider.id,
                "model_name": resolved.model.model_name,
                "protocol": resolved.protocol,
                "duration_ms": dur,
                "code": code,
                "message": f"连通测试失败（{code}）",
                "preview": "",
            }
