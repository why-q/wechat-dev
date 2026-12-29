from __future__ import annotations

from typing import Any

from .db import FlushOutcome
from .filters import GREETING_REPLY
from .learned_rules import DEFAULT_LEARN_CANDIDATE_MIN_CONFIDENCE, build_preset_alias_owner_map, hash_reader_for_quorum, validate_exact_candidate
from .presets import PresetCatalog
from .runtime_logs import log_info, write_log_async
from .responder_support import (
    TriagePlan,
    UNKNOWN_SCOPE_TEMPLATE_REPLY,
    VAGUE_COMPLAINT_REPLY,
)

class ResponderLearnedMixin:
    """ResponderLearned responsibilities for SupportResponder."""

    async def _build_learned_hit_plan(
        self,
        *,
        learned_hit: Any,
        learned_stage: str,
        preset_catalog: PresetCatalog,
        combined_question: str,
        batch_id: int,
        source_seq: int | None,
    ) -> TriagePlan | None:
        kind = learned_hit.target_kind
        reply_text = ""
        trigger_kind = "preset_learned"
        preset_id = ""
        if kind == "preset":
            chosen = preset_catalog.get_by_id(learned_hit.target_id)
            if chosen is None:
                return None
            reply_text = chosen.body
            preset_id = chosen.preset_id
            trigger_kind = "preset_learned"
        elif kind == "greeting":
            reply_text = self.get_builtin_reply("greeting") or GREETING_REPLY
            trigger_kind = "greeting"
        elif kind == "vague_complaint":
            reply_text = self.get_builtin_reply("vague_complaint") or VAGUE_COMPLAINT_REPLY
            trigger_kind = "vague_complaint"
        elif kind == "unknown":
            reply_text = self.get_builtin_reply("unknown") or UNKNOWN_SCOPE_TEMPLATE_REPLY
            trigger_kind = "fallback_unknown"
        elif kind == "invalid":
            reply_text = ""
            trigger_kind = "learned_invalid"
        else:
            return None

        await write_log_async(
            log_info,
            "tier1",
            f"tier1a.{learned_stage}",
            f"自学习规则 #{learned_hit.rule_id} 命中分流：{kind}({learned_hit.target_id})",
            flow_stage=f"自学习规则({learned_stage}) → 直返",
            seq=source_seq,
            batch_id=batch_id,
            detail={
                "rule_id": learned_hit.rule_id,
                "target_kind": kind,
                "target_id": learned_hit.target_id,
                "match_type": learned_hit.match_type,
                "stage_path": learned_stage,
            },
            store=self.store,
        )
        return TriagePlan(
            stage_path=learned_stage,
            clarified_already=False,
            combined_question=combined_question,
            reply_text=reply_text,
            trigger_kind=trigger_kind,
            decision_route="skipped",
            preset_id=preset_id,
            learned_rule_id=learned_hit.rule_id,
        )

    def _maybe_capture_learned_rule(
        self,
        outcome: FlushOutcome,
        plan: TriagePlan,
        source_seq: int | None,
    ) -> None:
        if not plan.learn_context_ok or outcome.batch.message_count != 1:
            return
        if plan.clarified_already or plan.decision_has_active_case:
            return
        raw_text = (outcome.batch.merged_text or "").strip()
        if not raw_text:
            return

        target_kind = ""
        target_id = ""
        primary_conf: float | None = None
        auto_eligible = False

        if plan.stage_path == "campus_staff" and plan.campus is None:
            primary_conf = plan.decision_confidence
            if primary_conf is None or primary_conf < DEFAULT_LEARN_CANDIDATE_MIN_CONFIDENCE:
                return
            target_kind = target_id = "onsite"
        elif plan.stage_path == "decision_preset" and plan.preset_id:
            target_kind = "preset"
            target_id = plan.preset_id
            primary_conf = plan.decision_confidence
            route_ok = (
                plan.route_confidence is None
                or plan.route_confidence >= self.learn_auto_preset_route_min_confidence
            )
            auto_eligible = (
                route_ok
                and primary_conf is not None
                and primary_conf >= self.learn_auto_min_confidence
            )
        elif plan.stage_path == "decision_greeting":
            target_kind = "greeting"
            target_id = "greeting"
            primary_conf = plan.route_confidence if plan.route_confidence is not None else plan.decision_confidence
            auto_eligible = primary_conf is not None and primary_conf >= self.learn_auto_min_confidence
        elif plan.stage_path == "decision_vague_complaint":
            target_kind = "vague_complaint"
            target_id = "vague_complaint"
            primary_conf = plan.route_confidence if plan.route_confidence is not None else plan.decision_confidence
            auto_eligible = primary_conf is not None and primary_conf >= self.learn_auto_min_confidence
        elif plan.stage_path == "decision_unknown_fallback":
            target_kind = "unknown"
            target_id = "unknown"
            primary_conf = plan.route_confidence if plan.route_confidence is not None else plan.decision_confidence
            auto_eligible = primary_conf is not None and primary_conf >= self.learn_auto_min_confidence
        else:
            return

        with self._preset_lock:
            alias_owners = build_preset_alias_owner_map(self.preset_catalog)
        ok, _reason, normalized = validate_exact_candidate(
            raw_text,
            target_kind=target_kind,
            target_id=target_id,
            existing_preset_aliases=alias_owners,
            gray_enroll_keyword=self.gray_enroll_keyword,
            filter_rule_catalog=self.get_filter_rule_catalog(),
            policy_catalog=self.get_policy_catalog(),
        )
        if not ok:
            return

        reader_hash = hash_reader_for_quorum(outcome.batch.account_id, outcome.batch.reader_id)
        res = self.store.record_learned_rule_candidate(
            target_kind=target_kind,
            target_id=target_id,
            normalized_pattern=normalized,
            raw_example=raw_text,
            reader_hash=reader_hash,
            confidence=primary_conf,
            auto_eligible=auto_eligible,
            auto_min_readers=self.learn_auto_min_readers,
        )
        if res.get("promoted") or res.get("demoted"):
            self.reload_learned_rules()
            rule = res.get("rule")
            if rule is not None:
                log_info(
                    "tier1",
                    f"learned.{res['action']}",
                    f"自学习规则 #{rule.rule_id} 状态变更：{res['action']}（{rule.target_kind}:{rule.target_id}）",
                    flow_stage="反馈增强 → 词库热重载",
                    seq=source_seq,
                    batch_id=outcome.batch.batch_id,
                    detail={
                        "rule_id": rule.rule_id,
                        "action": res["action"],
                        "target_kind": rule.target_kind,
                        "target_id": rule.target_id,
                        "distinct_readers": rule.distinct_readers_count,
                    },
                    store=self.store,
                )
