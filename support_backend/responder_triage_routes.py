from __future__ import annotations

import asyncio
from dataclasses import replace
from .campus import campus_from_text
from .filters import EMERGENCY_CONTACT_REPLY, FEEDBACK_RECEIVED_REPLY, GREETING_REPLY, default_same_case_matcher
from .runtime_logs import log_info, log_warning, write_log_async
from .responder_support import (
    TriagePlan,
    UNKNOWN_SCOPE_TEMPLATE_REPLY,
    VAGUE_COMPLAINT_REPLY,
    WaitForSupplement,
)
from .responder_triage_state import _TriageState

class ResponderTriageRouteMixin:
    """ResponderTriageRoute responsibilities for SupportResponder."""

    async def _route_triage(self, state: _TriageState) -> TriagePlan:
        """Build final response or case plan after Tier 1b routing."""
        outcome = state.outcome
        batch_id = state.batch_id
        source_seq = state.source_seq
        merged_text = state.merged_text
        account_id = state.account_id
        reader_id = state.reader_id
        session_case_id = state.session_case_id
        session_takeover = state.session_takeover
        new_topic = state.new_topic
        preset_catalog = state.preset_catalog
        learned_hit = state.learned_hit
        onsite_hit = state.onsite_hit
        active_case = state.active_case
        active_status = state.active_status
        has_decision_router = state.has_decision_router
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
        effective_route_conf = route_confidence if route_confidence is not None else decision_confidence

        if decision_route == "emergency":
            if not self._route_conf_ok(route_confidence, self.route_emergency_min_confidence, decision_protocol):
                await write_log_async(
                    log_warning,
                    "responder",
                    "tier1b.low_confidence_degraded",
                    f"Tier 1b 紧急路由置信度未通过门控（{route_confidence!r}），降级普通人工待办（batch #{batch_id}）",
                    flow_stage="Tier 1b 低置信度 → 降级人工待办",
                    seq=source_seq,
                    batch_id=batch_id,
                    detail={
                        "decision_route": decision_route,
                        "route_confidence": route_confidence,
                        "threshold": self.route_emergency_min_confidence,
                        "fallback_stage": "decision_staff",
                    },
                    store=self.store,
                )
                return self._fallback_plan(
                    stage_path="decision_staff",
                    trigger_kind="fallback_staff",
                    clarified_already=clarified_already,
                    combined_question=combined_question,
                    decision_route=decision_route,
                    decision_preset_id=decision_preset_id,
                    decision_confidence=effective_route_conf,
                    decision_duration_ms=decision_duration_ms,
                    create_staff_todo=True,
                    reply_text="" if session_takeover else None,
                    allow_closed_case_reopen=False,
                    route_confidence=route_confidence,
                    decision_has_active_case=(active_case is not None),
                )
            await write_log_async(
                log_info,
                "responder",
                "triage.routed",
                f"智能分诊判定紧急求助，准备建单并下发应急联系方式（batch #{batch_id}）",
                flow_stage="智能分诊 → 紧急求助升级",
                seq=source_seq,
                batch_id=batch_id,
                detail={"stage_path": "decision_emergency", "decision_route": decision_route},
                store=self.store,
            )
            return TriagePlan(
                stage_path="decision_emergency",
                clarified_already=clarified_already,
                combined_question=combined_question,
                reply_text=self.get_builtin_reply("emergency") or EMERGENCY_CONTACT_REPLY,
                trigger_kind="emergency",
                decision_route=decision_route,
                decision_preset_id=decision_preset_id,
                decision_confidence=effective_route_conf,
                decision_duration_ms=decision_duration_ms,
                create_staff_todo=True,
                staff_summary=combined_question[:120],
                staff_case_kind="emergency",
                route_confidence=route_confidence,
                decision_has_active_case=(active_case is not None),
            )

        changed_topic = case_relation == "new_topic" and rel_conf_ok
        campus = campus_choice if campus_choice in ("sangpushan", "east_coast") else None
        if pending and not changed_topic and (campus or campus_choice == "partial"):
            return TriagePlan(
                stage_path="campus_followup", clarified_already=False, combined_question=merged_text,
                target_staff_case_id=pending["case_id"], campus_issue=True, campus=campus,
                decision_route=decision_route, decision_duration_ms=decision_duration_ms,
            )
        onsite = (
            decision_route in ("staff_action", "vague_complaint", "clarify")
            and campus_choice in ("onsite_unknown", "onsite_sangpushan", "onsite_east_coast")
        )
        if onsite:
            campus = campus_from_text(merged_text) if campus_choice == "onsite_unknown" else campus_choice.removeprefix("onsite_")
        if active_case and active_case.get("awaiting_handoff_detail"):
            if decision_route in ("feedback", "greeting"):
                case_relation = ""
            elif not (case_relation == "same_case_ack" and rel_conf_ok):
                return TriagePlan(
                    stage_path="decision_case_followup", clarified_already=clarified_already,
                    combined_question=merged_text, trigger_kind="staff_case_reopened",
                    decision_route=decision_route, decision_confidence=effective_route_conf,
                    decision_duration_ms=decision_duration_ms, decision_error_code=decision_error_code,
                    target_staff_case_id=active_case["case_id"], append_to_staff_case=True,
                    staff_summary=merged_text[:120], campus_issue=onsite, campus=campus if onsite else None,
                )
        if onsite and not (active_case and rel_conf_ok and case_relation in ("same_case_followup", "same_case_ack")):
            plan = self._onsite_plan(
                merged_text, campus=campus, clarified=clarified_already, has_active_case=active_case is not None,
                confidence=campus_confidence, duration_ms=decision_duration_ms, decision_protocol=decision_protocol,
                learn_context_ok=learn_context_ok,
            )
            return replace(plan, reply_text="") if session_takeover else plan
        if decision_route in ("public_qa", "clarify"):
            if not session_takeover and campus_choice in ("desk_sangpushan", "desk_east_coast"):
                # Reuse the evidence-checked contact path. Never take a phone number from the model.
                desk = "桑浦山" if campus_choice == "desk_sangpushan" else "东海岸"
                return await self._contact_plan(
                    batch_id, source_seq, merged_text, desk=desk, clarified_already=clarified_already,
                )
            if campus_choice == "common":
                decision_route = "public_qa"
                # A campus-independent question can still follow up on an ordinary takeover.
                if not (
                    session_takeover and active_case and active_status in ("open", "replied")
                    and active_case["case_kind"] == "staff_todo" and not active_case["needs_campus"]
                    and case_relation == "same_case_followup" and rel_conf_ok
                ):
                    case_relation = "new_topic"
        allow_closed_case_reopen = not (
            active_case is not None
            and (
                active_status in ("open", "replied")
                or (
                    active_status == "closed"
                    and case_relation == "new_topic"
                    and rel_conf_ok
                )
            )
        )

        if active_case is not None and case_relation:
            active_case_id = int(active_case["case_id"])
            if case_relation == "same_case_ack" and rel_conf_ok and active_status in ("open", "replied", "closed"):
                emergency_case = active_case.get("case_kind") == "emergency"
                stage_path = "decision_case_ack_not_closed" if emergency_case else "decision_case_ack_close"
                await write_log_async(
                    log_info,
                    "responder",
                    "triage.routed",
                    f"读者致谢确认，紧急工单 #{active_case_id} 不自动结案" if emergency_case else
                    f"读者致谢确认，准备检查工单 #{active_case_id} 是否可以结案",
                    flow_stage="智能分诊 → 紧急工单致谢（不自动结案）" if emergency_case else "智能分诊 → 检查工单结案",
                    seq=source_seq,
                    batch_id=batch_id,
                    case_id=active_case_id,
                    detail={"stage_path": stage_path, "active_status": active_status},
                    store=self.store,
                )
                return TriagePlan(
                    stage_path=stage_path,
                    clarified_already=clarified_already,
                    combined_question=merged_text,
                    reply_text="",
                    trigger_kind="case_ack_close",
                    decision_route=decision_route,
                    decision_preset_id=decision_preset_id,
                    decision_confidence=case_relation_confidence,
                    decision_duration_ms=decision_duration_ms,
                    target_staff_case_id=active_case_id,
                    close_case_on_ack=(not emergency_case and active_status in ("open", "replied")),
                )
            if case_relation == "same_case_followup" and rel_conf_ok:
                await write_log_async(
                    log_info,
                    "responder",
                    "triage.routed",
                    f"识别为原工单 #{active_case_id} 追问，继续提交馆员跟进",
                    flow_stage="智能分诊 → 原工单追问跟进",
                    seq=source_seq,
                    batch_id=batch_id,
                    case_id=active_case_id,
                    detail={"stage_path": "decision_case_followup", "active_status": active_status},
                    store=self.store,
                )
                return TriagePlan(
                    stage_path="decision_case_followup",
                    clarified_already=clarified_already,
                    combined_question=merged_text,
                    reply_text="",
                    trigger_kind="staff_case_reopened",
                    decision_route=decision_route,
                    decision_preset_id=decision_preset_id,
                    decision_confidence=case_relation_confidence,
                    decision_duration_ms=decision_duration_ms,
                    target_staff_case_id=active_case_id,
                    append_to_staff_case=True,
                    decision_error_code=decision_error_code,
                )
        if active_case is not None and not rel_conf_ok and decision_route in ("timeout", "error", "unconfigured"):
            # A generic continuation marker alone must not reopen an unrelated old session.
            is_same, reason = default_same_case_matcher(
                merged_text,
                active_case,
                now_epoch=self.store.now(),
                continuation_window_seconds=self.closed_reopen_window_seconds if active_status == "closed" else 0,
                rule_catalog=self.get_filter_rule_catalog(),
            )
            if is_same and (
                active_case.get("matched_topic") or reason == "topic_overlap"
                or active_status == "closed" or active_case["case_id"] == session_case_id
            ):
                active_case_id = int(active_case["case_id"])
                await write_log_async(
                    log_info,
                    "responder",
                    "triage.routed",
                    f"决策降级下保守规则命中原工单 #{active_case_id} 追问",
                    flow_stage="保守规则 → 原工单追问跟进",
                    seq=source_seq,
                    batch_id=batch_id,
                    case_id=active_case_id,
                    detail={"stage_path": "fallback_case_followup", "active_status": active_status},
                    store=self.store,
                )
                return TriagePlan(
                    stage_path="fallback_case_followup",
                    clarified_already=clarified_already,
                    combined_question=merged_text,
                    reply_text="",
                    trigger_kind="staff_case_reopened",
                    decision_route=decision_route,
                    decision_preset_id=decision_preset_id,
                    decision_confidence=decision_confidence,
                    decision_duration_ms=decision_duration_ms,
                    target_staff_case_id=active_case_id,
                    append_to_staff_case=True,
                    decision_error_code=decision_error_code,
                )
            if active_status == "closed":
                allow_closed_case_reopen = False

        if decision_route == "staff_action" and not session_takeover:
            await write_log_async(
                log_info,
                "responder",
                "triage.routed",
                f"智能分诊判定需人工介入，转入馆员待办（batch #{batch_id}）",
                flow_stage="智能分诊 → 登记馆员待办",
                seq=source_seq,
                batch_id=batch_id,
                detail={"stage_path": "decision_staff", "decision_route": decision_route},
                store=self.store,
            )
            return self._fallback_plan(
                stage_path="decision_staff",
                trigger_kind="fallback_staff",
                clarified_already=clarified_already,
                combined_question=combined_question,
                decision_route=decision_route,
                decision_preset_id=decision_preset_id,
                decision_confidence=effective_route_conf,
                decision_duration_ms=decision_duration_ms,
                create_staff_todo=True,
                allow_closed_case_reopen=allow_closed_case_reopen,
                route_confidence=route_confidence,
                decision_has_active_case=(active_case is not None),
            )

        if decision_route == "feedback":
            if self._route_conf_ok(route_confidence, self.route_feedback_min_confidence, decision_protocol):
                await write_log_async(
                    log_info,
                    "responder",
                    "triage.routed",
                    f"智能分诊判定为读者意见反馈，准备登记并下发回执（batch #{batch_id}）",
                    flow_stage="智能分诊 → 意见反馈登记",
                    seq=source_seq,
                    batch_id=batch_id,
                    detail={"stage_path": "decision_feedback", "decision_route": decision_route},
                    store=self.store,
                )
                return TriagePlan(
                    stage_path="decision_feedback",
                    clarified_already=clarified_already,
                    combined_question=combined_question,
                    reply_text=self.get_builtin_reply("feedback") or FEEDBACK_RECEIVED_REPLY,
                    trigger_kind="feedback",
                    decision_route=decision_route,
                    decision_preset_id=decision_preset_id,
                    decision_confidence=effective_route_conf,
                    decision_duration_ms=decision_duration_ms,
                    record_feedback=True,
                    route_confidence=route_confidence,
                    decision_has_active_case=(active_case is not None),
                )
            await write_log_async(
                log_warning,
                "responder",
                "tier1b.low_confidence_degraded",
                f"Tier 1b 意见反馈置信度未通过门控（{route_confidence!r}），降级 Tier 2（batch #{batch_id}）",
                flow_stage="Tier 1b 低置信度 → 降级 Tier 2",
                seq=source_seq,
                batch_id=batch_id,
                detail={
                    "decision_route": decision_route,
                    "route_confidence": route_confidence,
                    "threshold": self.route_feedback_min_confidence,
                    "fallback_stage": "tier2",
                },
                store=self.store,
            )

        if session_takeover:
            greeting = decision_route == "greeting" and self._route_conf_ok(
                route_confidence, self.route_direct_min_confidence, decision_protocol,
            )
            return self._fallback_plan(
                stage_path="decision_greeting" if greeting else "decision_staff",
                trigger_kind="greeting" if greeting else "fallback_staff",
                clarified_already=clarified_already,
                combined_question=merged_text,
                reply_text="",
                decision_route=decision_route,
                decision_preset_id=decision_preset_id,
                decision_confidence=effective_route_conf,
                decision_duration_ms=decision_duration_ms,
                decision_error_code=decision_error_code,
                decision_has_active_case=True,
                create_staff_todo=not greeting,
                allow_closed_case_reopen=False,
                route_confidence=route_confidence,
                decision_protocol=decision_protocol,
            )

        if decision_route == "greeting":
            if self._route_conf_ok(route_confidence, self.route_direct_min_confidence, decision_protocol):
                await write_log_async(
                    log_info,
                    "responder",
                    "triage.routed",
                    f"智能分诊判定为读者问候，下发欢迎引导（batch #{batch_id}）",
                    flow_stage="智能分诊 → 问候回复",
                    seq=source_seq,
                    batch_id=batch_id,
                    detail={"stage_path": "decision_greeting", "decision_route": decision_route},
                    store=self.store,
                )
                return self._fallback_plan(
                    stage_path="decision_greeting",
                    trigger_kind="greeting",
                    clarified_already=clarified_already,
                    combined_question=combined_question,
                    decision_route=decision_route,
                    decision_preset_id=decision_preset_id,
                    decision_confidence=effective_route_conf,
                    decision_duration_ms=decision_duration_ms,
                    create_staff_todo=False,
                    reply_text=self.get_builtin_reply("greeting") or GREETING_REPLY,
                    route_confidence=route_confidence,
                    decision_has_active_case=(active_case is not None),
                    decision_protocol=decision_protocol,
                    learn_context_ok=learn_context_ok,
                )
            await write_log_async(
                log_warning,
                "responder",
                "tier1b.low_confidence_degraded",
                f"Tier 1b 问候路由置信度未通过门控（{route_confidence!r}），降级 Tier 2（batch #{batch_id}）",
                flow_stage="Tier 1b 低置信度 → 降级 Tier 2",
                seq=source_seq,
                batch_id=batch_id,
                detail={
                    "decision_route": decision_route,
                    "route_confidence": route_confidence,
                    "threshold": self.route_direct_min_confidence,
                    "fallback_stage": "tier2",
                },
                store=self.store,
            )

        if decision_route == "vague_complaint":
            if self._route_conf_ok(route_confidence, self.route_direct_min_confidence, decision_protocol):
                await write_log_async(
                    log_info,
                    "responder",
                    "triage.routed",
                    f"智能分诊判定为模糊抱怨，下发反馈引导模板（batch #{batch_id}）",
                    flow_stage="智能分诊 → 模糊抱怨引导回复",
                    seq=source_seq,
                    batch_id=batch_id,
                    detail={"stage_path": "decision_vague_complaint", "decision_route": decision_route},
                    store=self.store,
                )
                return self._fallback_plan(
                    stage_path="decision_vague_complaint",
                    trigger_kind="vague_complaint",
                    clarified_already=clarified_already,
                    combined_question=combined_question,
                    decision_route=decision_route,
                    decision_preset_id=decision_preset_id,
                    decision_confidence=effective_route_conf,
                    decision_duration_ms=decision_duration_ms,
                    create_staff_todo=False,
                    reply_text=self.get_builtin_reply("vague_complaint") or VAGUE_COMPLAINT_REPLY,
                    route_confidence=route_confidence,
                    decision_has_active_case=(active_case is not None),
                    decision_protocol=decision_protocol,
                    learn_context_ok=learn_context_ok,
                )
            await write_log_async(
                log_warning,
                "responder",
                "tier1b.low_confidence_degraded",
                f"Tier 1b 模糊抱怨置信度未通过门控（{route_confidence!r}），降级 Tier 2（batch #{batch_id}）",
                flow_stage="Tier 1b 低置信度 → 降级 Tier 2",
                seq=source_seq,
                batch_id=batch_id,
                detail={
                    "decision_route": decision_route,
                    "route_confidence": route_confidence,
                    "threshold": self.route_direct_min_confidence,
                    "fallback_stage": "tier2",
                },
                store=self.store,
            )

        if decision_route == "unknown":
            if self._route_conf_ok(route_confidence, self.route_direct_min_confidence, decision_protocol):
                await write_log_async(
                    log_info,
                    "responder",
                    "triage.routed",
                    f"智能分诊判定超出馆内咨询范围，下发引导模板（batch #{batch_id}）",
                    flow_stage="智能分诊 → 超出服务范围回复",
                    seq=source_seq,
                    batch_id=batch_id,
                    detail={"stage_path": "decision_unknown_fallback", "decision_route": decision_route},
                    store=self.store,
                )
                return self._fallback_plan(
                    stage_path="decision_unknown_fallback",
                    trigger_kind="fallback_unknown",
                    clarified_already=clarified_already,
                    combined_question=combined_question,
                    decision_route=decision_route,
                    decision_preset_id=decision_preset_id,
                    decision_confidence=effective_route_conf,
                    decision_duration_ms=decision_duration_ms,
                    create_staff_todo=False,
                    reply_text=self.get_builtin_reply("unknown") or UNKNOWN_SCOPE_TEMPLATE_REPLY,
                    route_confidence=route_confidence,
                    decision_has_active_case=(active_case is not None),
                    decision_protocol=decision_protocol,
                    learn_context_ok=learn_context_ok,
                )
            await write_log_async(
                log_warning,
                "responder",
                "tier1b.low_confidence_degraded",
                f"Tier 1b 超范围置信度未通过门控（{route_confidence!r}），降级 Tier 2（batch #{batch_id}）",
                flow_stage="Tier 1b 低置信度 → 降级 Tier 2",
                seq=source_seq,
                batch_id=batch_id,
                detail={
                    "decision_route": decision_route,
                    "route_confidence": route_confidence,
                    "threshold": self.route_direct_min_confidence,
                    "fallback_stage": "tier2",
                },
                store=self.store,
            )

        chosen_preset = (
            self._decision_preset(preset_catalog, decision_preset_id, route_confidence, decision_confidence, decision_protocol)
            if decision_route == "public_qa" else None
        )
        if wait_for_supplement and decision_route in ("public_qa", "clarify") and chosen_preset is None:
            raise WaitForSupplement

        # Without a usable relation decision, avoid repeating a recently sent question.
        allow_clarify = not clarified_already and (not has_clarification_history or bool(context_choice))
        if decision_route == "clarify":
            if not self._route_conf_ok(route_confidence, self.route_clarify_min_confidence, decision_protocol):
                await write_log_async(
                    log_warning,
                    "responder",
                    "tier1b.low_confidence_degraded",
                    f"Tier 1b 澄清路由置信度未通过门控（{route_confidence!r}），降级人工待办（batch #{batch_id}）",
                    flow_stage="Tier 1b 低置信度 → 降级人工待办",
                    seq=source_seq,
                    batch_id=batch_id,
                    detail={
                        "decision_route": decision_route,
                        "route_confidence": route_confidence,
                        "threshold": self.route_clarify_min_confidence,
                        "fallback_stage": "decision_staff",
                    },
                    store=self.store,
                )
                return self._fallback_plan(
                    stage_path="decision_staff",
                    trigger_kind="fallback_staff",
                    clarified_already=clarified_already,
                    combined_question=combined_question,
                    decision_route=decision_route,
                    decision_preset_id=decision_preset_id,
                    decision_confidence=effective_route_conf,
                    decision_duration_ms=decision_duration_ms,
                    create_staff_todo=True,
                    allow_closed_case_reopen=allow_closed_case_reopen,
                    route_confidence=route_confidence,
                    decision_has_active_case=(active_case is not None),
                )
            if not allow_clarify:
                await write_log_async(
                    log_info,
                    "responder",
                    "triage.routed",
                    f"为避免重复澄清，转入馆员待办（batch #{batch_id}）",
                    flow_stage="澄清上限 → 升级馆员待办",
                    seq=source_seq,
                    batch_id=batch_id,
                    detail={"stage_path": "clarify_limit_fallback"},
                    store=self.store,
                )
                return self._fallback_plan(
                    stage_path="clarify_limit_fallback",
                    trigger_kind="fallback_clarify_limit",
                    clarified_already=clarified_already,
                    combined_question=combined_question,
                    decision_route=decision_route,
                    decision_preset_id=decision_preset_id,
                    decision_confidence=effective_route_conf,
                    decision_duration_ms=decision_duration_ms,
                    create_staff_todo=True,
                    allow_closed_case_reopen=allow_closed_case_reopen,
                    route_confidence=route_confidence,
                    decision_has_active_case=(active_case is not None),
                )
            if reader_id and allow_closed_case_reopen:
                recent_match = await asyncio.to_thread(
                    self.store.find_recent_closed_matching_case,
                    account_id=account_id,
                    reader_id=reader_id,
                    merged_text=merged_text,
                    reopen_window_seconds=self.closed_reopen_window_seconds,
                )
                if recent_match is not None:
                    await write_log_async(
                        log_info,
                        "responder",
                        "triage.routed",
                        f"匹配近期已结案工单 #{recent_match[0]}，准备重开跟进",
                        flow_stage="智能分诊 → 重开近期结案工单",
                        seq=source_seq,
                        batch_id=batch_id,
                        case_id=recent_match[0],
                        detail={"stage_path": "reopened_closed_case_followup"},
                        store=self.store,
                    )
                    return self._fallback_plan(
                        stage_path="reopened_closed_case_followup",
                        trigger_kind="staff_case_reopened",
                        clarified_already=False,
                        combined_question=combined_question,
                        decision_route=decision_route,
                        decision_preset_id=decision_preset_id,
                        decision_confidence=effective_route_conf,
                        decision_duration_ms=decision_duration_ms,
                        create_staff_todo=True,
                        route_confidence=route_confidence,
                        decision_has_active_case=(active_case is not None),
                    )
            clarify_q = await self._generate_clarify_question(retrieval_question)
            await write_log_async(
                log_info,
                "responder",
                "triage.routed",
                f"智能分诊发起单轮澄清引导（batch #{batch_id}）",
                flow_stage="智能分诊 → 发起单轮澄清",
                seq=source_seq,
                batch_id=batch_id,
                detail={"stage_path": "decision_clarify", "clarify_len": len(clarify_q)},
                store=self.store,
            )
            return TriagePlan(
                stage_path="decision_clarify",
                clarified_already=False,
                combined_question=combined_question,
                reply_text=clarify_q,
                trigger_kind="clarify",
                decision_route=decision_route,
                decision_preset_id=decision_preset_id,
                decision_confidence=effective_route_conf,
                decision_duration_ms=decision_duration_ms,
                allow_closed_case_reopen=allow_closed_case_reopen,
                route_confidence=route_confidence,
                decision_has_active_case=(active_case is not None),
            )

        if chosen_preset is not None:
            await write_log_async(
                log_info,
                "responder",
                "triage.routed",
                f"Tier 1b 命中固定答案模板：{chosen_preset.preset_id}（batch #{batch_id}）",
                flow_stage="Tier 1b 决策 → 固定答案直返",
                seq=source_seq,
                batch_id=batch_id,
                detail={
                    "stage_path": "decision_preset",
                    "preset_id": chosen_preset.preset_id,
                    "confidence": decision_confidence,
                    "route_confidence": route_confidence,
                },
                store=self.store,
            )
            return TriagePlan(
                stage_path="decision_preset",
                clarified_already=clarified_already,
                combined_question=combined_question,
                reply_text=chosen_preset.body,
                trigger_kind="preset_decision",
                decision_route=decision_route,
                decision_preset_id=decision_preset_id,
                decision_confidence=decision_confidence,
                decision_duration_ms=decision_duration_ms,
                preset_id=chosen_preset.preset_id,
                route_confidence=route_confidence,
                decision_has_active_case=(active_case is not None),
                decision_protocol=decision_protocol,
                learn_context_ok=learn_context_ok,
            )

        # Tier 2: Public `0.` corpus RAG (also catches Tier 1 timeout/error/none).
        return await self._run_tier2(
            batch_id=batch_id,
            seq=source_seq,
            combined_question=combined_question,
            retrieval_question=retrieval_question,
            clarification_context=clarification_context,
            clarified_already=clarified_already,
            decision_route=decision_route,
            decision_error_code=decision_error_code,
            decision_preset_id=decision_preset_id,
            decision_confidence=effective_route_conf,
            decision_duration_ms=decision_duration_ms,
            allow_closed_case_reopen=allow_closed_case_reopen,
            allow_clarify=allow_clarify and campus_choice != "common",
        )

