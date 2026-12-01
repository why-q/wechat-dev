"""Step 3 orchestrator: Exact Alias -> `/v1/systemone` routing -> Tier 2 RAG -> Clarify / Fallback."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import inspect
import logging
from pathlib import Path
import threading
from typing import Any, Awaitable, Callable

from .db import DEFAULT_AUTO_CLOSE_REPLIED_SECONDS, FlushOutcome, SupportStore
from .decision_client import DecisionClientError, SystemOneClient
from .filters import EMERGENCY_CONTACT_REPLY, default_same_case_matcher
from .knowledge import (
    DEFAULT_LONG_ANSWER_CHARS,
    DEFAULT_MIN_SCORE,
    DEFAULT_TOP_K,
    KnowledgeError,
    Tier2KnowledgeResponder,
    strip_model_urls,
)
from .llm_client import UnifiedModelRouter
from .model_config import SLOT_TIER1_DECISION
from .presets import PresetCatalog

FALLBACK_TEMPLATE_REPLY = (
    "抱歉，当前自动客服暂无法准确确认您的具体情况。我们已为您登记至馆员待办队列，"
    "工作人员将在图书馆公众号后台核实后为您回复。\n"
    "如需加急人工咨询，也可致电：\n"
    "• 咨询台：0754-8650 3247（服务时间：8:15–11:45、14:30–17:00，节假日及寒暑假除外）\n"
    "• 桑浦山校区总服务台：0754-8650 2958\n"
    "• 东海岸校区服务台：0754-8650 2999"
)

UNKNOWN_SCOPE_TEMPLATE_REPLY = (
    "抱歉，我目前仅支持解答汕头大学图书馆相关业务咨询（如开闭馆时间、图书借还续借预约、空间与电子资源使用等）。\n"
    "若您咨询的是馆内业务但暂未被识别，欢迎补充具体问题，或致电人工咨询：\n"
    "• 咨询台：0754-8650 3247（服务时间：8:15–11:45、14:30–17:00，节假日及寒暑假除外）\n"
    "• 桑浦山校区总服务台：0754-8650 2958\n"
    "• 东海岸校区服务台：0754-8650 2999"
)

_VALID_DECISION_ROUTES = frozenset({"emergency", "public_qa", "clarify", "staff_action", "unknown"})

REOPENED_CASE_FOLLOWUP_REPLY = (
    "已收到您的补充追问，已自动关联至原咨询记录并重新提交馆员跟进，请稍候回复。"
)

DEFAULT_CLARIFY_QUESTION = (
    "为了更准确地解答您的问题，方便补充一下具体情况吗（例如涉及哪个校区、具体业务名称或系统报错提示）？"
)

DEFAULT_PRESET_MIN_CONFIDENCE = 0.65
DEFAULT_CASE_RELATION_MIN_CONFIDENCE = 0.65
DEFAULT_REPLIED_CONTINUITY_WINDOW_SECONDS = DEFAULT_AUTO_CLOSE_REPLIED_SECONDS
DEFAULT_CLOSED_REOPEN_WINDOW_SECONDS = 72 * 3600.0

ClarifyGeneratorFn = Callable[[str, str], Awaitable[str] | str]
DeliverReplyFn = Callable[..., Awaitable[int]]

_LOGGER = logging.getLogger("uvicorn.error")


@dataclass(frozen=True, slots=True)
class TriagePlan:
    """Computed routing outcome before post-commit database mutations and outbound send."""

    stage_path: str
    clarified_already: bool
    combined_question: str
    reply_text: str = ""
    trigger_kind: str = "triage_reply"
    decision_route: str = "skipped"
    decision_preset_id: str = ""
    decision_confidence: float | None = None
    decision_duration_ms: int | None = None
    preset_id: str = ""
    source_url: str = ""
    section_title: str = ""
    consume_clarification: bool = False
    set_clarification_prompt: str = ""
    create_staff_todo: bool = False
    staff_summary: str = ""
    staff_case_kind: str = "staff_todo"
    target_staff_case_id: int | None = None
    append_to_staff_case: bool = False
    close_case_on_ack: bool = False
    allow_closed_case_reopen: bool = True


class SupportResponder:
    """Routes committed/ready batches through Tier 1 aliases, `/v1/systemone`, and Tier 2 `0.` RAG."""

    def __init__(
        self,
        *,
        store: SupportStore,
        preset_catalog: PresetCatalog,
        decision_client: SystemOneClient | None = None,
        model_router: UnifiedModelRouter | None = None,
        knowledge_responder: Tier2KnowledgeResponder | None = None,
        clarify_generator: ClarifyGeneratorFn | None = None,
        preset_min_confidence: float = DEFAULT_PRESET_MIN_CONFIDENCE,
        case_relation_min_confidence: float = DEFAULT_CASE_RELATION_MIN_CONFIDENCE,
        replied_continuity_window_seconds: float = DEFAULT_REPLIED_CONTINUITY_WINDOW_SECONDS,
        closed_reopen_window_seconds: float = DEFAULT_CLOSED_REOPEN_WINDOW_SECONDS,
        clarify_ttl_seconds: float = 1800.0,
        tier2_top_k: int | None = None,
        tier2_min_score: float | None = None,
        tier2_long_threshold: int | None = None,
        corpus_dir: Path | None = None,
        dynamic_corpus_dir: Path | None = None,
        dynamic_presets_dir: Path | None = None,
        runtime_index_dir: Path | None = None,
        baseline_index_dir: Path | None = None,
        tier2_enabled: bool = True,
    ) -> None:
        self.store = store
        self.preset_catalog = preset_catalog
        self.decision_client = decision_client
        self.model_router = model_router
        self.knowledge_responder = knowledge_responder
        self.clarify_generator = clarify_generator
        self.preset_min_confidence = float(preset_min_confidence)
        self.case_relation_min_confidence = float(case_relation_min_confidence)
        self.replied_continuity_window_seconds = float(replied_continuity_window_seconds)
        self.closed_reopen_window_seconds = float(closed_reopen_window_seconds)
        self.clarify_ttl_seconds = float(clarify_ttl_seconds)
        self.tier2_top_k = (
            int(tier2_top_k)
            if tier2_top_k is not None
            else int(getattr(knowledge_responder, "top_k", DEFAULT_TOP_K))
        )
        self.tier2_min_score = (
            float(tier2_min_score)
            if tier2_min_score is not None
            else float(getattr(knowledge_responder, "min_score", DEFAULT_MIN_SCORE))
        )
        self.tier2_long_threshold = (
            int(tier2_long_threshold)
            if tier2_long_threshold is not None
            else int(getattr(knowledge_responder, "long_threshold", DEFAULT_LONG_ANSWER_CHARS))
        )
        self.corpus_dir = Path(corpus_dir) if corpus_dir is not None else None
        self.dynamic_corpus_dir = Path(dynamic_corpus_dir) if dynamic_corpus_dir is not None else None
        self.dynamic_presets_dir = Path(dynamic_presets_dir) if dynamic_presets_dir is not None else None
        self.runtime_index_dir = Path(runtime_index_dir) if runtime_index_dir is not None else None
        self.baseline_index_dir = Path(baseline_index_dir) if baseline_index_dir is not None else None
        self.tier2_enabled = bool(tier2_enabled)
        self._preset_lock = threading.RLock()
        self._knowledge_lock = threading.Lock()

    @property
    def has_decision_router(self) -> bool:
        return self.decision_client is not None or (
            self.model_router is not None and self.model_router.is_slot_ready(SLOT_TIER1_DECISION)
        )

    def reload_knowledge_index(self, index_dir: Path) -> bool:
        """Reload live Tier 2 vector retriever from `index_dir` without restarting service."""
        target = Path(index_dir)
        if not target.is_dir() or not (target / "docstore.json").is_file():
            return False
        with self._knowledge_lock:
            preserve_runtime_dir = (
                self.baseline_index_dir is not None
                and target == self.baseline_index_dir
                and self.runtime_index_dir is not None
                and self.runtime_index_dir != self.baseline_index_dir
            )
            if self.knowledge_responder is not None and hasattr(self.knowledge_responder, "reload_from_dir"):
                try:
                    self.knowledge_responder.reload_from_dir(target)
                except Exception as exc:
                    _LOGGER.warning("Tier 2 knowledge reload failed: reason=%s", type(exc).__name__)
                    return False
                if not preserve_runtime_dir:
                    self.runtime_index_dir = target
                return True
            try:
                reloaded = Tier2KnowledgeResponder(
                    index_dir=target,
                    top_k=self.tier2_top_k,
                    min_score=self.tier2_min_score,
                    long_threshold=self.tier2_long_threshold,
                    model_router=self.model_router,
                )
            except Exception as exc:
                _LOGGER.warning(
                    "Tier 2 knowledge cold-init reload failed: reason=%s",
                    getattr(exc, "code", type(exc).__name__),
                )
                return False
            if self.clarify_generator is None:
                self.clarify_generator = reloaded.generate_clarify_question
            self.knowledge_responder = reloaded
            if not preserve_runtime_dir:
                self.runtime_index_dir = target
            return True

    def reload_presets(self) -> int:
        """Thread-safely reload the runtime PresetCatalog from static + dynamic corpus directories."""
        with self._preset_lock:
            if self.corpus_dir is None and self.dynamic_presets_dir is None:
                return len(self.preset_catalog.presets)
            new_catalog = PresetCatalog.from_corpus_dirs(self.corpus_dir, self.dynamic_presets_dir)
            self.preset_catalog = new_catalog
            return len(new_catalog.presets)

    @staticmethod
    def _fallback_plan(
        *,
        stage_path: str,
        trigger_kind: str,
        clarified_already: bool,
        combined_question: str,
        decision_route: str,
        decision_preset_id: str,
        decision_confidence: float | None,
        decision_duration_ms: int | None,
        create_staff_todo: bool = True,
        reply_text: str | None = None,
        consume_clarification: bool | None = None,
        allow_closed_case_reopen: bool = True,
    ) -> TriagePlan:
        effective_reply = (
            reply_text
            if reply_text is not None
            else (FALLBACK_TEMPLATE_REPLY if create_staff_todo else UNKNOWN_SCOPE_TEMPLATE_REPLY)
        )
        return TriagePlan(
            stage_path=stage_path,
            clarified_already=clarified_already,
            combined_question=combined_question,
            reply_text=effective_reply,
            trigger_kind=trigger_kind,
            decision_route=decision_route,
            decision_preset_id=decision_preset_id,
            decision_confidence=decision_confidence,
            decision_duration_ms=decision_duration_ms,
            consume_clarification=(
                clarified_already if consume_clarification is None else bool(consume_clarification)
            ),
            create_staff_todo=create_staff_todo,
            staff_summary=combined_question[:120] if create_staff_todo else "",
            allow_closed_case_reopen=allow_closed_case_reopen,
        )

    async def triage(self, outcome: FlushOutcome) -> TriagePlan:
        """Determine the exact answer/clarify/fallback plan without mutating durable state."""
        if outcome.route_stage == "staff_case_appended":
            return TriagePlan(
                stage_path="staff_case_appended",
                clarified_already=False,
                combined_question=outcome.batch.merged_text or "",
                decision_route="skipped",
            )

        merged_text = (outcome.batch.merged_text or "").strip()
        account_id = outcome.batch.account_id
        reader_id = outcome.batch.reader_id
        active_clarify = await asyncio.to_thread(
            self.store.get_active_clarification, account_id, reader_id
        )
        clarified_already = active_clarify is not None
        combined_question = (
            f"{active_clarify.original_question}\n补充说明：{merged_text}"
            if active_clarify is not None
            else merged_text
        )

        with self._preset_lock:
            preset_catalog = self.preset_catalog

        # Tier 1a: Exact symmetric alias match against `1.` presets.
        exact_hit = preset_catalog.match_exact(merged_text)
        if exact_hit is not None:
            return TriagePlan(
                stage_path="exact_alias",
                clarified_already=clarified_already,
                combined_question=combined_question,
                reply_text=exact_hit.body,
                trigger_kind="preset_exact",
                decision_route="skipped",
                preset_id=exact_hit.preset_id,
                consume_clarification=clarified_already,
            )

        # Tier 1b: `/v1/systemone` multi-question `Choice` decision (default 3.0s bounded).
        # When the reader has an active (`open`, recent `replied`, or recently `closed`) staff case,
        # we fold `case_relation` into the exact same single `/v1/systemone` request (zero extra RTT).
        active_case: dict[str, Any] | None = None
        if reader_id:
            active_case = await asyncio.to_thread(
                self.store.get_latest_active_staff_case,
                account_id,
                reader_id,
                replied_window_seconds=self.replied_continuity_window_seconds,
                closed_window_seconds=self.closed_reopen_window_seconds,
            )

        decision_route = "unconfigured"
        decision_preset_id = ""
        decision_confidence: float | None = None
        route_confidence: float | None = None
        decision_duration_ms: int | None = None
        case_relation = ""
        case_relation_confidence: float | None = None

        if self.has_decision_router:
            try:
                answers, duration_ms = await asyncio.to_thread(
                    self._call_decision_model,
                    preset_catalog=preset_catalog,
                    combined_question=combined_question,
                    clarified_already=clarified_already,
                    original_question=active_clarify.original_question if active_clarify else "",
                    clarify_prompt=active_clarify.clarify_prompt if active_clarify else "",
                    reader_reply=merged_text if active_clarify else "",
                    active_case=active_case,
                )
                decision_duration_ms = duration_ms
                route_ans = answers.get("route")
                preset_ans = answers.get("preset_id")
                case_rel_ans = answers.get("case_relation")
                raw_route = (route_ans.choice or "").strip() if route_ans and isinstance(route_ans.choice, str) else ""
                decision_route = raw_route if raw_route in _VALID_DECISION_ROUTES else "error"
                route_confidence = route_ans.confidence if route_ans else None
                raw_preset = (preset_ans.choice or "").strip() if preset_ans and isinstance(preset_ans.choice, str) else ""
                decision_preset_id = raw_preset or "none"
                decision_confidence = preset_ans.confidence if preset_ans else None
                if case_rel_ans is not None and isinstance(case_rel_ans.choice, str) and case_rel_ans.choice.strip():
                    case_relation = case_rel_ans.choice.strip()
                    case_relation_confidence = case_rel_ans.confidence
            except DecisionClientError as exc:
                decision_route = "timeout" if exc.reason_code == "timeout" else "error"
                _LOGGER.warning(
                    "Decision router failed, degrading to Tier 2: batch_id=%d reason=%s",
                    outcome.batch.batch_id,
                    exc.reason_code,
                )
            except Exception as exc:
                decision_route = "error"
                _LOGGER.warning(
                    "Decision router unexpected failure, degrading to Tier 2: batch_id=%d reason=%s",
                    outcome.batch.batch_id,
                    type(exc).__name__,
                )

        rel_conf_ok = (
            case_relation_confidence is None
            or case_relation_confidence >= self.case_relation_min_confidence
        )
        is_same_case_ack = (
            active_case is not None
            and case_relation == "same_case_ack"
            and rel_conf_ok
        )
        if decision_route == "emergency" and not is_same_case_ack:
            return TriagePlan(
                stage_path="decision_emergency",
                clarified_already=clarified_already,
                combined_question=combined_question,
                reply_text=EMERGENCY_CONTACT_REPLY,
                trigger_kind="emergency",
                decision_route=decision_route,
                decision_preset_id=decision_preset_id,
                decision_confidence=(
                    route_confidence if route_confidence is not None else decision_confidence
                ),
                decision_duration_ms=decision_duration_ms,
                consume_clarification=clarified_already,
                create_staff_todo=True,
                staff_summary=combined_question[:120],
                staff_case_kind="emergency",
            )

        active_status = (
            str(active_case.get("status") or "").strip().lower()
            if active_case is not None
            else ""
        )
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
            if case_relation == "same_case_ack" and rel_conf_ok and active_status in ("replied", "closed"):
                return TriagePlan(
                    stage_path="decision_case_ack_close",
                    clarified_already=clarified_already,
                    combined_question=combined_question,
                    reply_text="",
                    trigger_kind="case_ack_close",
                    decision_route=decision_route,
                    decision_preset_id=decision_preset_id,
                    decision_confidence=case_relation_confidence,
                    decision_duration_ms=decision_duration_ms,
                    consume_clarification=clarified_already,
                    target_staff_case_id=active_case_id,
                    close_case_on_ack=(active_status == "replied"),
                )
            if case_relation == "same_case_followup" and rel_conf_ok:
                return TriagePlan(
                    stage_path="decision_case_followup",
                    clarified_already=clarified_already,
                    combined_question=combined_question,
                    reply_text=(
                        REOPENED_CASE_FOLLOWUP_REPLY if active_status in ("replied", "closed") else ""
                    ),
                    trigger_kind="staff_case_reopened",
                    decision_route=decision_route,
                    decision_preset_id=decision_preset_id,
                    decision_confidence=case_relation_confidence,
                    decision_duration_ms=decision_duration_ms,
                    consume_clarification=clarified_already,
                    target_staff_case_id=active_case_id,
                    append_to_staff_case=True,
                )
        elif active_case is not None and decision_route in ("timeout", "error", "unconfigured"):
            # Layer 2 conservative fallback when decision model is unavailable:
            # only explicit follow-up markers or clear keyword overlap attach to the active case.
            continuation_window = (
                0.0
                if active_status == "open"
                else (
                    self.closed_reopen_window_seconds
                    if active_status == "closed"
                    else self.replied_continuity_window_seconds
                )
            )
            is_same, _ = default_same_case_matcher(
                merged_text,
                active_case,
                now_epoch=self.store.now(),
                continuation_window_seconds=continuation_window,
            )
            if is_same:
                active_case_id = int(active_case["case_id"])
                return TriagePlan(
                    stage_path="fallback_case_followup",
                    clarified_already=clarified_already,
                    combined_question=combined_question,
                    reply_text=(
                        REOPENED_CASE_FOLLOWUP_REPLY if active_status in ("replied", "closed") else ""
                    ),
                    trigger_kind="staff_case_reopened",
                    decision_route=decision_route,
                    decision_preset_id=decision_preset_id,
                    decision_confidence=decision_confidence,
                    decision_duration_ms=decision_duration_ms,
                    consume_clarification=clarified_already,
                    target_staff_case_id=active_case_id,
                    append_to_staff_case=True,
                )
            if active_status == "closed":
                allow_closed_case_reopen = False

        if decision_route == "staff_action":
            return self._fallback_plan(
                stage_path="decision_staff",
                trigger_kind="fallback_staff",
                clarified_already=clarified_already,
                combined_question=combined_question,
                decision_route=decision_route,
                decision_preset_id=decision_preset_id,
                decision_confidence=decision_confidence,
                decision_duration_ms=decision_duration_ms,
                create_staff_todo=True,
                allow_closed_case_reopen=allow_closed_case_reopen,
            )

        if decision_route == "unknown":
            return self._fallback_plan(
                stage_path="decision_unknown_fallback",
                trigger_kind="fallback_unknown",
                clarified_already=clarified_already,
                combined_question=combined_question,
                decision_route=decision_route,
                decision_preset_id=decision_preset_id,
                decision_confidence=decision_confidence,
                decision_duration_ms=decision_duration_ms,
                create_staff_todo=False,
            )

        if decision_route == "clarify":
            if clarified_already:
                return self._fallback_plan(
                    stage_path="clarify_limit_fallback",
                    trigger_kind="fallback_clarify_limit",
                    clarified_already=True,
                    combined_question=combined_question,
                    decision_route=decision_route,
                    decision_preset_id=decision_preset_id,
                    decision_confidence=decision_confidence,
                    decision_duration_ms=decision_duration_ms,
                    create_staff_todo=True,
                    allow_closed_case_reopen=allow_closed_case_reopen,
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
                    return self._fallback_plan(
                        stage_path="reopened_closed_case_followup",
                        trigger_kind="staff_case_reopened",
                        clarified_already=False,
                        combined_question=combined_question,
                        decision_route=decision_route,
                        decision_preset_id=decision_preset_id,
                        decision_confidence=decision_confidence,
                        decision_duration_ms=decision_duration_ms,
                        create_staff_todo=True,
                    )
            clarify_q = await self._generate_clarify_question(combined_question)
            return TriagePlan(
                stage_path="decision_clarify",
                clarified_already=False,
                combined_question=combined_question,
                reply_text=clarify_q,
                trigger_kind="clarify",
                decision_route=decision_route,
                decision_preset_id=decision_preset_id,
                decision_confidence=decision_confidence,
                decision_duration_ms=decision_duration_ms,
                set_clarification_prompt=clarify_q,
                allow_closed_case_reopen=allow_closed_case_reopen,
            )

        if decision_route == "public_qa" and decision_preset_id and decision_preset_id != "none":
            chosen_preset = preset_catalog.get_by_id(decision_preset_id)
            confidence_ok = (
                decision_confidence is None or decision_confidence >= self.preset_min_confidence
            )
            if chosen_preset is not None and confidence_ok:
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
                    consume_clarification=clarified_already,
                )

        # Tier 2: Public `0.` corpus RAG (also catches Tier 1 timeout/error/none).
        return await self._run_tier2(
            batch_id=outcome.batch.batch_id,
            combined_question=combined_question,
            clarification_context=(
                f"原问题：{active_clarify.original_question}\n追问：{active_clarify.clarify_prompt}"
                if active_clarify is not None
                else ""
            ),
            clarified_already=clarified_already,
            decision_route=decision_route,
            decision_preset_id=decision_preset_id,
            decision_confidence=decision_confidence,
            decision_duration_ms=decision_duration_ms,
            allow_closed_case_reopen=allow_closed_case_reopen,
        )

    def _call_decision_model(
        self,
        *,
        combined_question: str,
        clarified_already: bool,
        original_question: str,
        clarify_prompt: str,
        reader_reply: str,
        preset_catalog: PresetCatalog | None = None,
        active_case: dict[str, Any] | None = None,
    ):
        if self.decision_client is None and self.model_router is None:
            raise DecisionClientError("unconfigured")
        active_catalog = preset_catalog if preset_catalog is not None else self.preset_catalog
        preset_list = [
            {
                "id": p.preset_id,
                "title": p.title,
                "applicability": p.applicability,
                "answer_body": p.body,
            }
            for p in active_catalog.presets
        ]
        state: dict[str, Any] = {
            "question": combined_question,
            "clarification_history": (
                {
                    "already_clarified": True,
                    "original_question": original_question,
                    "clarify_prompt": clarify_prompt,
                    "reader_reply": reader_reply,
                }
                if clarified_already
                else None
            ),
            "presets": preset_list,
        }
        if active_case is not None:
            state["active_staff_case"] = {
                "case_id": int(active_case["case_id"]),
                "status": str(active_case.get("status") or ""),
                "summary": str(active_case.get("summary") or ""),
                "recent_messages": list(active_case.get("recent_messages") or []),
            }
        route_criteria = {
            "emergency": "读者正在经历或目击馆内真实突发安全、消防、医疗、治安或人身受困事件（如起火、漏电、爆管漏水、有人晕倒受伤、人身被反锁在馆内/电梯出不去）；查找消防/急救/安全类图书或论文、询问急救箱位置、储物柜/书包被锁或门禁卡/账号锁定一律不算 emergency。",
            "public_qa": "公开信息咨询、借还续借预约/开闭馆规则查询或通用功能排障；只要业务意图明确（未说明校区或图书类别时默认按常规普通规则理解），直接匹配预设或进 Tier 2 检索，不要轻易反问澄清。",
            "clarify": "仅当留言过于简略或存在根本歧义（例如只发「预约」「办证」「那个用不了」），不追问就无法判断对应哪种馆内业务时才选。"
            if not clarified_already
            else "已澄清过一次仍缺少核心业务意图（调用方将按单次澄清上限转 Fallback 待办）。",
            "staff_action": "明确需要馆员后台核查个人账号/借阅/扣费记录、退费免罚、处置现场占座噪音投诉或人工干预。",
            "unknown": "无明确语义、闲聊、或完全超出图书馆服务与资源范围。",
        }
        preset_criteria = {
            p.preset_id: f"当读者询问的问题（含续借天数/次数/步骤、开闭馆时间或预约流程）被固定答案「{p.title}」正文与适用条件({p.applicability})覆盖且无报错/异常诉求时选此项。"
            for p in active_catalog.presets
        }
        preset_criteria["none"] = "无适用固定答案（含报错排障、规则细节、适用条件外问题或无需固定答案）。"

        questions: dict[str, dict[str, Any]] = {
            "route": {
                "type": "choice",
                "instructions": "判断读者留言的下一步客服路由。",
                "criteria": route_criteria,
            },
            "preset_id": {
                "type": "choice",
                "instructions": "判断是否有一条 `1.` 固定答案可直接完整回答读者诉求；若不完全适用务必选 none。",
                "criteria": preset_criteria,
            },
        }
        if active_case is not None:
            questions["case_relation"] = {
                "type": "choice",
                "instructions": "结合 state.active_staff_case（读者当前或近期关联人工工单，状态可能为 open、replied 或近期 closed，含馆员最近回复）与最新留言 state.question，判断最新留言与该工单的关系。",
                "criteria": {
                    "same_case_followup": "最新留言是对该工单（open、replied 或近期 closed）同一事项的追问、补充说明、确认细节、反馈操作结果或继续求助（例如问馆员刚提到的流程/小程序/时间细节、表示试了还是不行等）。",
                    "same_case_ack": "最新留言表示该工单问题已解决、向馆员致谢或确认收到，无需继续人工跟进（例如「约上了」「找到了」「明白了谢谢」「已解决」）。",
                    "new_topic": "最新留言是一个全新的、与该工单无关的独立咨询或问题（例如原工单问静音舱，最新留言问打印/借书/开馆时间/WiFi 等）。",
                },
            }
        if self.decision_client is not None:
            return self.decision_client.evaluate(state=state, questions=questions)
        assert self.model_router is not None
        return self.model_router.evaluate_decision(state=state, questions=questions)

    async def _generate_clarify_question(self, combined_question: str) -> str:
        if self.clarify_generator is None:
            return DEFAULT_CLARIFY_QUESTION
        prompt = "读者提出了模糊的图书馆咨询，请用一句简短、礼貌的中文提问引导读者补充关键细节（如校区、业务类型或报错提示），不超过45字，禁止输出链接。"
        try:
            if inspect.iscoroutinefunction(self.clarify_generator):
                raw = await self.clarify_generator(combined_question, prompt)
            else:
                raw = await asyncio.to_thread(self.clarify_generator, combined_question, prompt)
                if inspect.isawaitable(raw):
                    raw = await raw
            cleaned = strip_model_urls(str(raw or ""))
            return cleaned[:120] if cleaned else DEFAULT_CLARIFY_QUESTION
        except Exception as exc:
            _LOGGER.warning("Clarify question generation failed: reason=%s", type(exc).__name__)
            return DEFAULT_CLARIFY_QUESTION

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
        allow_closed_case_reopen: bool = True,
    ) -> TriagePlan:
        fallback_kwargs: dict[str, Any] = {
            "clarified_already": clarified_already,
            "combined_question": combined_question,
            "decision_route": decision_route,
            "decision_preset_id": decision_preset_id,
            "decision_confidence": decision_confidence,
            "decision_duration_ms": decision_duration_ms,
            "allow_closed_case_reopen": allow_closed_case_reopen,
        }
        if self.knowledge_responder is None:
            return self._fallback_plan(
                stage_path="tier2_unavailable_fallback",
                trigger_kind="fallback_tier2_unavailable",
                **fallback_kwargs,
            )
        try:
            result = await asyncio.to_thread(
                self.knowledge_responder.query,
                combined_question,
                clarification_context=clarification_context,
                allow_clarify=not clarified_already,
            )
        except Exception as exc:
            if isinstance(exc, KnowledgeError):
                _LOGGER.warning("Tier 2 RAG failed: batch_id=%d code=%s", batch_id, exc.code)
            else:
                _LOGGER.warning("Tier 2 RAG unexpected error: batch_id=%d reason=%s", batch_id, type(exc).__name__)
            return self._fallback_plan(
                stage_path="tier2_error_fallback",
                trigger_kind="fallback_tier2_error",
                **fallback_kwargs,
            )

        if result.outcome == "answered":
            stage = "tier2_long" if result.is_long_formatted else "tier2_short"
            return TriagePlan(
                stage_path=stage,
                clarified_already=clarified_already,
                combined_question=combined_question,
                reply_text=result.reply_text,
                trigger_kind=stage,
                decision_route=decision_route,
                decision_preset_id=decision_preset_id,
                decision_confidence=decision_confidence,
                decision_duration_ms=decision_duration_ms,
                source_url=result.source_url,
                section_title=result.section_title,
                consume_clarification=clarified_already,
            )

        if result.outcome == "need_clarify" and not clarified_already and result.clarify_question:
            return TriagePlan(
                stage_path="tier2_clarify",
                clarified_already=False,
                combined_question=combined_question,
                reply_text=result.clarify_question,
                trigger_kind="clarify",
                decision_route=decision_route,
                decision_preset_id=decision_preset_id,
                decision_confidence=decision_confidence,
                decision_duration_ms=decision_duration_ms,
                set_clarification_prompt=result.clarify_question,
            )

        if result.outcome == "staff_action":
            return self._fallback_plan(
                stage_path="tier2_staff",
                trigger_kind="fallback_staff",
                **fallback_kwargs,
            )

        return self._fallback_plan(
            stage_path="tier2_fallback",
            trigger_kind="fallback_unsupported",
            **fallback_kwargs,
        )

    async def apply_committed_plan(
        self,
        outcome: FlushOutcome,
        plan: TriagePlan | None,
        *,
        deliver_reply_fn: DeliverReplyFn,
    ) -> None:
        """Apply durable DB side effects (clarification/staff todo/triage audit) and deliver reply."""
        if plan is None:
            if outcome.route_stage != "ready_for_triage":
                return
            merged_text = (outcome.batch.merged_text or "").strip()
            _LOGGER.warning(
                "Support triage plan missing on commit, escalating to staff fallback: batch_id=%d",
                outcome.batch.batch_id,
            )
            plan = self._fallback_plan(
                stage_path="tier2_error_fallback",
                trigger_kind="fallback_tier2_error",
                clarified_already=False,
                combined_question=merged_text,
                decision_route="error",
                decision_preset_id="",
                decision_confidence=None,
                decision_duration_ms=None,
                create_staff_todo=True,
                consume_clarification=True,
            )
        account_id = outcome.batch.account_id
        reader_id = outcome.batch.reader_id
        batch_id = outcome.batch.batch_id

        if plan.consume_clarification and reader_id:
            await asyncio.to_thread(self.store.consume_active_clarification, account_id, reader_id)

        if plan.set_clarification_prompt and reader_id:
            await asyncio.to_thread(
                self.store.set_active_clarification,
                account_id=account_id,
                reader_id=reader_id,
                original_batch_id=batch_id,
                original_question=plan.combined_question,
                clarify_prompt=plan.set_clarification_prompt,
                ttl_seconds=self.clarify_ttl_seconds,
            )

        created_case_id: int | None = outcome.staff_case_id
        reopened_existing = False
        source_event_seq = outcome.event_seqs[-1] if outcome.event_seqs else None

        if plan.close_case_on_ack and plan.target_staff_case_id is not None and reader_id:
            closed_case = await asyncio.to_thread(
                self.store.close_replied_staff_case_on_ack,
                plan.target_staff_case_id,
                ack_text=plan.combined_question,
                source_batch_id=batch_id,
                source_event_seq=source_event_seq,
            )
            created_case_id = closed_case.case_id if closed_case is not None else plan.target_staff_case_id
        elif plan.append_to_staff_case and plan.target_staff_case_id is not None and reader_id:
            appended_case = await asyncio.to_thread(
                self.store.append_followup_to_staff_case,
                plan.target_staff_case_id,
                merged_text=plan.combined_question,
                source_batch_id=batch_id,
                source_event_seq=source_event_seq,
            )
            created_case_id = appended_case.case_id if appended_case is not None else plan.target_staff_case_id
            reopened_existing = bool(plan.reply_text)
        elif plan.create_staff_todo and reader_id:
            # Prefer reopening a recently closed matching case to preserve continuous conversation context.
            reopened = None
            if plan.staff_case_kind == "staff_todo" and plan.allow_closed_case_reopen:
                match_text = (outcome.batch.merged_text or "").strip() or plan.combined_question
                if match_text != plan.combined_question:
                    matched = await asyncio.to_thread(
                        self.store.find_recent_closed_matching_case,
                        account_id=account_id,
                        reader_id=reader_id,
                        merged_text=match_text,
                        reopen_window_seconds=self.closed_reopen_window_seconds,
                    )
                    if matched is not None:
                        reopened = await asyncio.to_thread(
                            self.store.append_followup_to_staff_case,
                            matched[0],
                            merged_text=plan.combined_question,
                            source_batch_id=batch_id,
                            source_event_seq=source_event_seq,
                        )
                else:
                    reopened = await asyncio.to_thread(
                        self.store.reopen_recent_closed_staff_case_if_matching,
                        account_id=account_id,
                        reader_id=reader_id,
                        merged_text=plan.combined_question,
                        source_batch_id=batch_id,
                        source_event_seq=source_event_seq,
                        reopen_window_seconds=self.closed_reopen_window_seconds,
                    )
            if reopened is not None:
                created_case_id = reopened.case_id
                reopened_existing = True
            else:
                # Always create staff to-do BEFORE outbound send so delivery failure never loses follow-up.
                case = await asyncio.to_thread(
                    self.store.create_staff_case,
                    account_id=account_id,
                    reader_id=reader_id,
                    summary=plan.staff_summary or plan.combined_question[:120],
                    latest_message=plan.combined_question,
                    source_batch_id=batch_id,
                    source_event_seq=source_event_seq,
                    case_kind=plan.staff_case_kind,
                )
                created_case_id = case.case_id
        elif plan.target_staff_case_id is not None:
            created_case_id = plan.target_staff_case_id

        reply_to_send = (
            REOPENED_CASE_FOLLOWUP_REPLY
            if reopened_existing and plan.reply_text == FALLBACK_TEMPLATE_REPLY
            else plan.reply_text
        )
        stage_to_record = (
            "reopened_closed_case_followup"
            if reopened_existing and plan.create_staff_todo and plan.stage_path != "reopened_closed_case_followup"
            else plan.stage_path
        )

        await asyncio.to_thread(
            self.store.record_triage_run,
            batch_id=batch_id,
            account_id=account_id,
            reader_id=reader_id,
            generation=outcome.batch.generation,
            clarified_already=plan.clarified_already,
            stage_path=stage_to_record,
            decision_route=plan.decision_route,
            decision_preset_id=plan.decision_preset_id,
            decision_confidence=plan.decision_confidence,
            decision_duration_ms=plan.decision_duration_ms,
            preset_id=plan.preset_id,
            source_url=plan.source_url,
            section_title=plan.section_title,
            reply_preview=reply_to_send,
            staff_case_id=created_case_id,
        )

        if reply_to_send and reader_id:
            await deliver_reply_fn(
                account_id=account_id,
                reader_id=reader_id,
                trigger_kind="staff_case_reopened" if reopened_existing else plan.trigger_kind,
                trigger_ref_id=created_case_id if created_case_id is not None else batch_id,
                content=reply_to_send,
            )
