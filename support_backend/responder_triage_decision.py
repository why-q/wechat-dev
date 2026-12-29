from __future__ import annotations

import asyncio
from .campus import campus_reply, has_explicit_new_topic
from .decision_client import DecisionClientError
from .model_config import PROTOCOL_SYSTEMONE
from .runtime_logs import format_exception_detail, log_debug, log_error, log_info, log_warning, write_log_async
from .responder_support import (
    _LOGGER,
    _VALID_DECISION_ROUTES,
)
from .responder_triage_state import _TriageState

class ResponderTriageDecisionMixin:
    """ResponderTriageDecision responsibilities for SupportResponder."""

    async def _resolve_tier1_decision(self, state: _TriageState) -> None:
        """Resolve Tier 1b decision and clarification context."""
        outcome = state.outcome
        allow_wait = state.allow_wait
        batch_id = state.batch_id
        source_seq = state.source_seq
        merged_text = state.merged_text
        account_id = state.account_id
        reader_id = state.reader_id
        session_case_id = state.session_case_id
        session_takeover = state.session_takeover
        new_topic = state.new_topic
        preset_catalog = state.preset_catalog
        has_decision_router = state.has_decision_router
        active_case = state.active_case
        active_status = state.active_status
        conversation_history = state.conversation_history
        has_clarification_history = state.has_clarification_history
        combined_question = state.combined_question
        decision_route = state.decision_route
        decision_error_code = state.decision_error_code
        decision_protocol = state.decision_protocol
        decision_preset_id = state.decision_preset_id
        decision_confidence = state.decision_confidence
        route_confidence = state.route_confidence
        decision_duration_ms = state.decision_duration_ms
        case_relation = state.case_relation
        case_relation_confidence = state.case_relation_confidence
        rel_conf_ok = state.rel_conf_ok
        campus_choice = state.campus_choice
        campus_confidence = state.campus_confidence
        pending = state.pending
        retrieval_question = state.retrieval_question
        clarification_context = state.clarification_context
        context_choice = state.context_choice
        clarified_already = state.clarified_already
        wait_for_supplement = state.wait_for_supplement
        learn_context_ok = state.learn_context_ok
        if has_decision_router:
            can_wait = (
                allow_wait and outcome.batch.status == "processing" and not self.store.merge_enabled
                and not session_takeover
            )
            if not new_topic and active_case and active_case.get("needs_campus") and not active_case.get("campus"):
                pending = await asyncio.to_thread(
                    self.store.get_pending_campus_case, account_id, reader_id, batch_id=batch_id,
                )
                if pending and pending["case_id"] != active_case["case_id"]:
                    pending = None
            try:
                answers, duration_ms = await asyncio.to_thread(
                    self._call_decision_model,
                    preset_catalog=preset_catalog,
                    combined_question=combined_question,
                    active_case=active_case,
                    pending_campus=pending is not None,
                    conversation_history=conversation_history,
                    has_clarification_history=has_clarification_history,
                    can_wait=can_wait,
                )
                decision_duration_ms = duration_ms
                route_ans = answers.get("route")
                decision_protocol = route_ans.protocol if route_ans else ""
                preset_ans = answers.get("preset_id")
                case_rel_ans = answers.get("case_relation")
                raw_route = (route_ans.choice or "").strip() if route_ans and isinstance(route_ans.choice, str) else ""
                if raw_route in _VALID_DECISION_ROUTES:
                    decision_route = raw_route
                else:
                    decision_route = "error"
                    decision_error_code = "invalid_route"
                route_confidence = route_ans.confidence if route_ans else None
                context_ans = answers.get("message_context")
                learn_context_ok = not conversation_history or (
                    context_ans is not None
                    and context_ans.choice == "standalone"
                    and context_ans.protocol == PROTOCOL_SYSTEMONE
                    and self._route_conf_ok(context_ans.confidence, self.learn_auto_min_confidence, PROTOCOL_SYSTEMONE)
                )
                if (
                    decision_route != "error" and context_ans is not None
                    and isinstance(context_ans.choice, str)
                    and self._route_conf_ok(context_ans.confidence, self.route_direct_min_confidence, context_ans.protocol)
                ):
                    context_choice = context_ans.choice.strip()
                    clarified_already = has_clarification_history and context_choice == "clarified"
                if decision_route in ("public_qa", "clarify"):
                    wait_for_supplement = can_wait and context_choice == "wait"
                    if clarified_already:
                        ref = answers.get("clarification_ref")
                        if ref and ref.choice and self._route_conf_ok(
                            ref.confidence, self.route_direct_min_confidence, ref.protocol,
                        ):
                            relevant_turn = conversation_history.get(ref.choice.strip())
                            if relevant_turn is not None:
                                clarification_context = relevant_turn["content"]
                    elif not new_topic:
                        relevant_turn = conversation_history.get(context_choice)
                        if relevant_turn is not None:
                            label = "前文来信" if relevant_turn["role"] == "reader" else "前文答复"
                            retrieval_question = f"{label}：{relevant_turn['content']}\n本轮追问：{merged_text}"
                raw_preset = (preset_ans.choice or "").strip() if preset_ans and isinstance(preset_ans.choice, str) else ""
                decision_preset_id = raw_preset or "none"
                decision_confidence = preset_ans.confidence if preset_ans else None
                location = answers.get("campus")
                if (location and decision_route != "error" and location.choice
                        and self._route_conf_ok(location.confidence, self.case_relation_min_confidence, decision_protocol)):
                    campus_choice = location.choice
                    campus_confidence = location.confidence
                if case_rel_ans is not None and isinstance(case_rel_ans.choice, str) and case_rel_ans.choice.strip():
                    case_relation = case_rel_ans.choice.strip()
                    case_relation_confidence = case_rel_ans.confidence
                    rel_conf_ok = self._route_conf_ok(
                        case_relation_confidence, self.case_relation_min_confidence, decision_protocol,
                    )
                    # An unrelated old ticket must not absorb a standalone public question.
                    if (
                        active_case and active_case["historical"] and not active_case["matched_topic"]
                        and decision_route == "public_qa" and context_choice == "standalone"
                    ):
                        case_relation, rel_conf_ok = "new_topic", True

                if decision_route == "emergency":
                    dest = "紧急求助"
                elif (
                    active_case is not None
                    and case_relation == "same_case_ack"
                    and rel_conf_ok
                    and active_status in ("open", "replied", "closed")
                ):
                    dest = "紧急工单致谢（不自动结案）" if active_case.get("case_kind") == "emergency" else "工单致谢结案"
                elif (
                    active_case is not None
                    and case_relation == "same_case_followup"
                    and rel_conf_ok
                ):
                    dest = "工单追问跟进"
                elif decision_route == "staff_action" or (session_takeover and decision_route not in ("feedback", "greeting")):
                    dest = "人工待办"
                elif decision_route == "feedback":
                    dest = "意见反馈"
                elif decision_route == "greeting":
                    dest = "读者问候"
                elif decision_route == "vague_complaint":
                    dest = "模糊抱怨"
                elif decision_route == "clarify":
                    dest = "单轮澄清"
                elif decision_route == "unknown":
                    dest = "超出范围"
                elif decision_route == "public_qa" and decision_preset_id and decision_preset_id != "none":
                    dest = f"固定答案({decision_preset_id})"
                elif decision_route == "public_qa":
                    dest = "Tier 2 RAG"
                else:
                    dest = decision_route

                active_case_id_opt = int(active_case["case_id"]) if active_case is not None else None
                await write_log_async(
                    log_info,
                    "tier1",
                    "tier1b.decided",
                    f"Tier 1b 决策完成：route={decision_route}，preset={decision_preset_id}，case_relation={case_relation or '-'}",
                    flow_stage=f"Tier 1b 决策 → {dest}",
                    seq=source_seq,
                    batch_id=batch_id,
                    case_id=active_case_id_opt,
                    duration_ms=decision_duration_ms,
                    detail={
                        "route": decision_route,
                        "preset_id": decision_preset_id,
                        "case_relation": case_relation,
                        "route_confidence": route_confidence,
                        "preset_confidence": decision_confidence,
                        "case_relation_confidence": case_relation_confidence,
                    },
                    store=self.store,
                )
                await write_log_async(
                    log_debug,
                    "tier1",
                    "tier1b.detail",
                    f"Tier 1b 决策详情（batch #{batch_id}）",
                    seq=source_seq,
                    batch_id=batch_id,
                    case_id=active_case_id_opt,
                    duration_ms=decision_duration_ms,
                    detail={
                        "raw_route": raw_route,
                        "raw_preset": raw_preset,
                        "route_confidence": route_confidence,
                        "preset_confidence": decision_confidence,
                        "case_relation": case_relation,
                        "case_relation_confidence": case_relation_confidence,
                        "preset_min_confidence": self.preset_min_confidence,
                        "case_relation_min_confidence": self.case_relation_min_confidence,
                        "campus_choice": campus_choice,
                        "campus_confidence": location.confidence if location else None,
                        "has_active_case": active_case is not None,
                    },
                    store=self.store,
                )
            except DecisionClientError as exc:
                decision_route = "timeout" if exc.reason_code == "timeout" else "error"
                decision_error_code = exc.reason_code or decision_route
                await write_log_async(
                    log_warning,
                    "tier1",
                    "tier1b.degraded",
                    f"Tier 1b 决策异常（{exc.reason_code}），降级至 Tier 2",
                    flow_stage="Tier 1b 异常 → 降级 Tier 2",
                    seq=source_seq,
                    batch_id=batch_id,
                    detail={"reason_code": exc.reason_code},
                    store=self.store,
                    also_stdlib=False,
                )
                await write_log_async(
                    _LOGGER.warning,
                    "Decision router failed, degrading to Tier 2: batch_id=%d reason=%s",
                    batch_id,
                    exc.reason_code,
                    extra={"_runtime_log_recorded": True},
                )
            except Exception as exc:
                decision_route = "error"
                decision_error_code = type(exc).__name__
                await write_log_async(
                    log_error,
                    "tier1",
                    "tier1b.unexpected_error",
                    f"Tier 1b 决策发生未预期崩溃（{type(exc).__name__}），降级至 Tier 2",
                    flow_stage="Tier 1b 崩溃 → 降级 Tier 2",
                    seq=source_seq,
                    batch_id=batch_id,
                    detail=format_exception_detail(exc),
                    store=self.store,
                    also_stdlib=False,
                )
                await write_log_async(
                    _LOGGER.warning,
                    "Decision router unexpected failure, degrading to Tier 2: batch_id=%d reason=%s",
                    batch_id,
                    type(exc).__name__,
                    extra={"_runtime_log_recorded": True},
                )

        if active_case is not None and active_case.get("needs_campus") and (
            campus_reply(merged_text) is not None or bool(new_topic) or has_explicit_new_topic(merged_text)
        ):
            case_relation = "new_topic"
            case_relation_confidence = None
            rel_conf_ok = True
        state.decision_route = decision_route
        state.decision_error_code = decision_error_code
        state.decision_protocol = decision_protocol
        state.decision_preset_id = decision_preset_id
        state.decision_confidence = decision_confidence
        state.route_confidence = route_confidence
        state.decision_duration_ms = decision_duration_ms
        state.case_relation = case_relation
        state.case_relation_confidence = case_relation_confidence
        state.rel_conf_ok = rel_conf_ok
        state.campus_choice = campus_choice
        state.campus_confidence = campus_confidence
        state.pending = pending
        state.retrieval_question = retrieval_question
        state.clarification_context = clarification_context
        state.context_choice = context_choice
        state.clarified_already = clarified_already
        state.wait_for_supplement = wait_for_supplement
        state.learn_context_ok = learn_context_ok

