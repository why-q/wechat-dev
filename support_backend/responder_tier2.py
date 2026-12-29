from __future__ import annotations

import asyncio
from typing import Any

from .filters import EMERGENCY_CONTACT_REPLY
from .knowledge import KnowledgeError
from .runtime_logs import format_exception_detail, log_debug, log_error, log_info, log_warning, write_log_async
from .responder_support import (
    TriagePlan,
    _LOGGER,
)

class ResponderTier2Mixin:
    """ResponderTier2 responsibilities for SupportResponder."""

    async def _run_tier2(
        self,
        *,
        batch_id: int,
        combined_question: str,
        clarification_context: str,
        clarified_already: bool,
        decision_route: str,
        decision_preset_id: str,
        decision_confidence: float | None,
        decision_duration_ms: int | None,
        decision_error_code: str = "",
        allow_closed_case_reopen: bool = True,
        seq: int | None = None,
        allow_clarify: bool,
        retrieval_question: str | None = None,
    ) -> TriagePlan:
        fallback_kwargs: dict[str, Any] = {
            "clarified_already": clarified_already,
            "combined_question": combined_question,
            "decision_route": decision_route,
            "decision_error_code": decision_error_code,
            "decision_preset_id": decision_preset_id,
            "decision_confidence": decision_confidence,
            "decision_duration_ms": decision_duration_ms,
            "allow_closed_case_reopen": allow_closed_case_reopen,
        }
        await write_log_async(
            log_debug,
            "tier2",
            "tier2.start",
            f"进入 Tier 2 RAG 检索阶段（batch #{batch_id}）",
            seq=seq,
            batch_id=batch_id,
            detail={
                "has_clarify_ctx": bool(clarification_context),
                "allow_clarify": allow_clarify,
                "top_k": self.tier2_top_k,
                "min_score": self.tier2_min_score,
            },
            store=self.store,
        )
        if self.knowledge_responder is None:
            await write_log_async(
                log_warning,
                "tier2",
                "tier2.unavailable",
                f"Tier 2 知识库未就绪（batch #{batch_id}），降级人工兜底",
                flow_stage="Tier 2 未就绪 → 降级人工兜底",
                seq=seq,
                batch_id=batch_id,
                detail={"decision_route": decision_route},
                store=self.store,
            )
            return self._fallback_plan(
                stage_path="tier2_unavailable_fallback",
                trigger_kind="fallback_tier2_unavailable",
                tier2_error_code="tier2_unavailable",
                **fallback_kwargs,
            )
        try:
            result = await asyncio.to_thread(
                self.knowledge_responder.query,
                retrieval_question or combined_question,
                clarification_context=clarification_context,
                allow_clarify=allow_clarify,
            )
        except Exception as exc:
            if isinstance(exc, KnowledgeError):
                tier2_error_code = exc.full_code
                await write_log_async(
                    log_warning,
                    "tier2",
                    "tier2.failed",
                    f"Tier 2 RAG 失败（code={exc.full_code}），降级人工兜底",
                    flow_stage="Tier 2 异常 → 降级人工兜底",
                    seq=seq,
                    batch_id=batch_id,
                    detail={
                        "code": exc.code,
                        "detail_code": exc.detail_code,
                        "full_code": exc.full_code,
                    },
                    store=self.store,
                    also_stdlib=False,
                )
                await write_log_async(
                    _LOGGER.warning,
                    "Tier 2 RAG failed: batch_id=%d code=%s",
                    batch_id,
                    exc.full_code,
                    extra={"_runtime_log_recorded": True},
                )
            else:
                tier2_error_code = type(exc).__name__
                await write_log_async(
                    log_error,
                    "tier2",
                    "tier2.unexpected_error",
                    f"Tier 2 RAG 发生未预期崩溃（{type(exc).__name__}），降级人工兜底",
                    flow_stage="Tier 2 崩溃 → 降级人工兜底",
                    seq=seq,
                    batch_id=batch_id,
                    detail=format_exception_detail(exc),
                    store=self.store,
                    also_stdlib=False,
                )
                await write_log_async(
                    _LOGGER.warning,
                    "Tier 2 RAG unexpected error: batch_id=%d reason=%s",
                    batch_id,
                    type(exc).__name__,
                    extra={"_runtime_log_recorded": True},
                )
            return self._fallback_plan(
                stage_path="tier2_error_fallback",
                trigger_kind="fallback_tier2_error",
                tier2_error_code=tier2_error_code,
                **fallback_kwargs,
            )

        if result.outcome == "emergency":
            await write_log_async(
                log_warning,
                "tier2",
                "tier2.emergency",
                f"Tier 2 RAG 识别为突发紧急求助，下发急救热线并创建紧急待办（batch #{batch_id}）",
                flow_stage="Tier 2 RAG → 紧急求助上报",
                seq=seq,
                batch_id=batch_id,
                detail={"outcome": result.outcome, "stage_path": "tier2_emergency"},
                store=self.store,
            )
            return TriagePlan(
                stage_path="tier2_emergency",
                clarified_already=clarified_already,
                combined_question=combined_question,
                reply_text=self.get_builtin_reply("emergency") or EMERGENCY_CONTACT_REPLY,
                trigger_kind="emergency",
                decision_route=decision_route,
                decision_error_code=decision_error_code,
                decision_preset_id=decision_preset_id,
                decision_confidence=decision_confidence,
                decision_duration_ms=decision_duration_ms,
                create_staff_todo=True,
                staff_summary=combined_question[:120],
                staff_case_kind="emergency",
                allow_closed_case_reopen=False,
            )

        if result.outcome == "answered":
            stage = "tier2_long" if result.is_long_formatted else "tier2_short"
            await write_log_async(
                log_info,
                "tier2",
                "tier2.completed",
                f"Tier 2 RAG 检索答复完成（stage={stage}）",
                flow_stage="Tier 2 RAG → 知识库作答",
                seq=seq,
                batch_id=batch_id,
                detail={
                    "outcome": result.outcome,
                    "stage_path": stage,
                    "section_title": result.section_title,
                    "source_url": result.source_url,
                    "is_long_formatted": result.is_long_formatted,
                },
                store=self.store,
            )
            return TriagePlan(
                stage_path=stage,
                clarified_already=clarified_already,
                combined_question=combined_question,
                reply_text=result.reply_text,
                trigger_kind=stage,
                decision_route=decision_route,
                decision_error_code=decision_error_code,
                decision_preset_id=decision_preset_id,
                decision_confidence=decision_confidence,
                decision_duration_ms=decision_duration_ms,
                source_url=result.source_url,
                section_title=result.section_title,
                source_file_name=result.source_file_name,
            )

        if result.outcome == "need_clarify" and allow_clarify and result.clarify_question:
            await write_log_async(
                log_info,
                "tier2",
                "tier2.completed",
                "Tier 2 RAG 判定需补充细节，发起澄清提问",
                flow_stage="Tier 2 RAG → 发起单轮澄清",
                seq=seq,
                batch_id=batch_id,
                detail={
                    "outcome": result.outcome,
                    "stage_path": "tier2_clarify",
                    "section_title": result.section_title,
                    "source_url": result.source_url,
                },
                store=self.store,
            )
            return TriagePlan(
                stage_path="tier2_clarify",
                clarified_already=False,
                combined_question=combined_question,
                reply_text=result.clarify_question,
                trigger_kind="clarify",
                decision_route=decision_route,
                decision_error_code=decision_error_code,
                decision_preset_id=decision_preset_id,
                decision_confidence=decision_confidence,
                decision_duration_ms=decision_duration_ms,
            )

        if result.outcome == "staff_action":
            await write_log_async(
                log_info,
                "tier2",
                "tier2.completed",
                "Tier 2 RAG 判定需人工核实，升级馆员待办",
                flow_stage="Tier 2 RAG → 登记馆员待办",
                seq=seq,
                batch_id=batch_id,
                detail={
                    "outcome": result.outcome,
                    "stage_path": "tier2_staff",
                    "section_title": result.section_title,
                    "source_url": result.source_url,
                },
                store=self.store,
            )
            return self._fallback_plan(
                stage_path="tier2_staff",
                trigger_kind="fallback_staff",
                **fallback_kwargs,
            )

        await write_log_async(
            log_info,
            "tier2",
            "tier2.completed",
            f"Tier 2 RAG 无足够依据（outcome={result.outcome}），降级人工待办",
            flow_stage="Tier 2 RAG → 兜底人工待办",
            seq=seq,
            batch_id=batch_id,
            detail={
                "outcome": result.outcome,
                "stage_path": "tier2_fallback",
                "section_title": result.section_title,
                "source_url": result.source_url,
            },
            store=self.store,
        )
        return self._fallback_plan(
            stage_path="tier2_fallback",
            trigger_kind="fallback_unsupported",
            **fallback_kwargs,
        )
