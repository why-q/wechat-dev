from __future__ import annotations

import asyncio

from typing import Any

from .db import FlushOutcome
from .campus import explicit_new_topic
from .knowledge import is_campus_contact_question
from .runtime_logs import log_debug, log_info, mask_reader_id, write_log_async
from .responder_support import (
    TriagePlan,
)
from .responder_triage_state import _TriageState

class ResponderTriageMixin:
    """ResponderTriage responsibilities for SupportResponder."""

    async def triage(self, outcome: FlushOutcome, *, allow_wait: bool = True) -> TriagePlan:
        """Determine the exact answer/clarify/fallback plan without mutating durable state."""
        state = await self._prepare_triage(outcome, allow_wait=allow_wait)
        if isinstance(state, TriagePlan):
            return state
        await self._resolve_tier1_decision(state)
        return await self._route_triage(state)


    async def _prepare_triage(self, outcome: FlushOutcome, *, allow_wait: bool) -> TriagePlan | _TriageState:
        """Handle early exact, learned, and case-context routing."""
        batch_id = outcome.batch.batch_id
        source_seq = outcome.event_seqs[-1] if outcome.event_seqs else None
        if outcome.route_stage == "staff_case_appended":
            await write_log_async(
                log_debug,
                "responder",
                "triage.skipped_appended",
                f"批次 #{batch_id} 已直追工单 #{outcome.staff_case_id}，跳过智能分诊",
                seq=source_seq,
                batch_id=batch_id,
                case_id=outcome.staff_case_id,
                store=self.store,
            )
            return TriagePlan(
                stage_path="staff_case_appended",
                clarified_already=False,
                combined_question=outcome.batch.merged_text or "",
                decision_route="skipped",
            )

        merged_text = (outcome.batch.merged_text or "").strip()
        account_id = outcome.batch.account_id
        reader_id = outcome.batch.reader_id
        session_case_id = None if source_seq is None else await asyncio.to_thread(
            self.store.get_session_human_case_id, account_id, reader_id, source_seq,
        )
        session_takeover = session_case_id is not None
        new_topic = explicit_new_topic(merged_text)
        if new_topic:
            recent_case = await asyncio.to_thread(self.store.get_recent_campus_case, account_id, reader_id)
            if recent_case is not None:
                merged_text = new_topic
            else:
                new_topic = ""
        if not session_takeover and is_campus_contact_question(merged_text):
            return await self._contact_plan(batch_id, source_seq, merged_text)

        with self._preset_lock:
            preset_catalog = self.preset_catalog

        has_decision_router = self.has_decision_router
        await write_log_async(
            log_debug,
            "responder",
            "triage.start",
            f"开始分诊批次 #{batch_id}（text_len={len(merged_text)}）",
            seq=source_seq,
            batch_id=batch_id,
            detail={
                "text_len": len(merged_text),
                "preset_count": len(preset_catalog.presets),
                "has_decision_router": has_decision_router,
                "has_tier2": self.knowledge_responder is not None,
                "reader_hash": mask_reader_id(reader_id),
            },
            store=self.store,
        )

        # Tier 1a: Exact symmetric alias match against `1.` presets.
        exact_hit = None if session_takeover else preset_catalog.match_exact(merged_text)
        if exact_hit is not None:
            await write_log_async(
                log_info,
                "tier1",
                "tier1a.exact_alias",
                f"Tier 1a 精确别名命中固定答案：{exact_hit.preset_id}",
                flow_stage="Tier 1a 别名 → 固定答案直返",
                seq=source_seq,
                batch_id=batch_id,
                detail={
                    "preset_id": exact_hit.preset_id,
                    "title": exact_hit.title,
                },
                store=self.store,
            )
            return TriagePlan(
                stage_path="exact_alias",
                clarified_already=False,
                combined_question=merged_text,
                reply_text=exact_hit.body,
                trigger_kind="preset_exact",
                decision_route="skipped",
                preset_id=exact_hit.preset_id,
            )

        learned_hit, learned_stage = None, ""
        if not session_takeover:
            await write_log_async(
                log_debug,
                "tier1",
                "tier1a.alias_miss",
                f"Tier 1a 精确别名未命中（batch #{batch_id}）",
                seq=source_seq,
                batch_id=batch_id,
                detail={"preset_count": len(preset_catalog.presets), "text_len": len(merged_text)},
                store=self.store,
            )
            # Tier 1a-learned: Hot-reloaded learned exact & anchored-regex routing rules.
            with self._learned_lock:
                learned_matcher = self.learned_rule_matcher
            learned_hit, learned_stage = learned_matcher.match_tier1(merged_text)
        onsite_hit = learned_hit is not None and learned_hit.target_kind == "onsite"
        if learned_hit is not None and not onsite_hit:
            learned_plan = await self._build_learned_hit_plan(
                learned_hit=learned_hit,
                learned_stage=learned_stage,
                preset_catalog=preset_catalog,
                combined_question=merged_text,
                batch_id=batch_id,
                source_seq=source_seq,
            )
            if learned_plan is not None:
                return learned_plan

        # Tier 1b: candidate-specific timeout for each upstream request.
        # Classify the latest message against the most relevant case, including prior sessions.
        active_case: dict[str, Any] | None = None
        if reader_id:
            active_case = await asyncio.to_thread(
                self.store.get_latest_active_staff_case,
                account_id,
                reader_id,
                replied_window_seconds=self.replied_continuity_window_seconds,
                closed_window_seconds=self.closed_reopen_window_seconds,
                question=merged_text,
                session_case_id=session_case_id,
            )
        if active_case is not None:
            active_case["historical"] = (
                active_case["case_id"] != session_case_id
                and active_case["updated_at_epoch"] < outcome.batch.last_received_at_epoch - self.replied_continuity_window_seconds
            )
            await write_log_async(
                log_debug,
                "case",
                "case.context_loaded",
                f"加载关联工单上下文（case #{int(active_case['case_id'])}，status={active_case.get('status') or '-'}）",
                seq=source_seq,
                batch_id=batch_id,
                case_id=int(active_case["case_id"]),
                detail={
                    "status": str(active_case.get("status") or ""),
                    "recent_msg_count": len(list(active_case.get("recent_messages") or [])),
                },
                store=self.store,
            )

        active_status = (
            str(active_case.get("status") or "").strip().lower()
            if active_case is not None
            else ""
        )
        # A pending conversation needs a relation decision, even for an approved exact phrase.
        if (onsite_hit and not active_case and not new_topic
                and outcome.batch.message_count == 1):
            await write_log_async(
                log_info,
                "tier1", "tier1a.learned_exact", f"现场处置精确词 #{learned_hit.rule_id} 命中",
                flow_stage="自学习精确词 → 现场处置", seq=source_seq, batch_id=batch_id,
                detail={"rule_id": learned_hit.rule_id, "target_kind": "onsite"}, store=self.store,
            )
            return self._onsite_plan(merged_text, campus=None, learned_rule_id=learned_hit.rule_id)

        conversation_history = {}
        has_clarification_history = False
        if reader_id and source_seq is not None and (has_decision_router or self.knowledge_responder is not None):
            history = await asyncio.to_thread(
                self.store.get_effective_message_history,
                account_id, reader_id, batch_id=batch_id, source_seq=source_seq,
                received_at_epoch=outcome.batch.last_received_at_epoch,
            )
            has_clarification_history = any(turn.get("kind") == "clarify" for turn in history)
            if has_decision_router:
                conversation_history = {str(index): turn for index, turn in enumerate(history, 1)}
        combined_question = merged_text
        decision_route = "unconfigured"
        decision_error_code = ""
        decision_protocol = ""
        decision_preset_id = ""
        decision_confidence: float | None = None
        route_confidence: float | None = None
        decision_duration_ms: int | None = None
        case_relation = ""
        case_relation_confidence: float | None = None
        rel_conf_ok = False
        campus_choice = "none"
        campus_confidence = None
        pending = None
        retrieval_question = combined_question
        clarification_context = ""
        context_choice = ""
        clarified_already = False
        wait_for_supplement = False
        learn_context_ok = False
        return _TriageState(
            outcome=outcome,
            allow_wait=allow_wait,
            batch_id=batch_id,
            source_seq=source_seq,
            merged_text=merged_text,
            account_id=account_id,
            reader_id=reader_id,
            session_case_id=session_case_id,
            session_takeover=session_takeover,
            new_topic=new_topic,
            preset_catalog=preset_catalog,
            has_decision_router=has_decision_router,
            learned_hit=learned_hit,
            learned_stage=learned_stage,
            onsite_hit=onsite_hit,
            active_case=active_case,
            active_status=active_status,
            conversation_history=conversation_history,
            has_clarification_history=has_clarification_history,
            combined_question=combined_question,
            decision_route=decision_route,
            decision_error_code=decision_error_code,
            decision_protocol=decision_protocol,
            decision_preset_id=decision_preset_id,
            decision_confidence=decision_confidence,
            route_confidence=route_confidence,
            decision_duration_ms=decision_duration_ms,
            case_relation=case_relation,
            case_relation_confidence=case_relation_confidence,
            rel_conf_ok=rel_conf_ok,
            campus_choice=campus_choice,
            campus_confidence=campus_confidence,
            pending=pending,
            retrieval_question=retrieval_question,
            clarification_context=clarification_context,
            context_choice=context_choice,
            clarified_already=clarified_already,
            wait_for_supplement=wait_for_supplement,
            learn_context_ok=learn_context_ok,
        )

