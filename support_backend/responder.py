"""Step 3 orchestrator: Exact Alias -> `/v1/systemone` routing -> Tier 2 RAG -> Clarify / Fallback."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
import inspect
import logging
from pathlib import Path
import threading
from typing import Any, Awaitable, Callable

from .campus import campus_from_text, campus_question, campus_reply, explicit_new_topic, has_explicit_new_topic
from .assets_migration import resolve_active_presets_dirs
from .db import DEFAULT_AUTO_CLOSE_REPLIED_SECONDS, FlushOutcome, SupportStore
from .decision_client import DecisionClientError, SystemOneClient
from .filter_rules import FilterRuleCatalog
from .filters import (
    EMERGENCY_CONTACT_REPLY,
    FEEDBACK_RECEIVED_REPLY,
    GREETING_REPLY,
    HUMAN_HANDOFF_REPLY,
    default_same_case_matcher,
)
from .knowledge import (
    DEFAULT_LONG_ANSWER_CHARS,
    DEFAULT_MIN_SCORE,
    DEFAULT_TOP_K,
    KnowledgeError,
    Tier2KnowledgeResponder,
    is_campus_contact_question,
    _is_explicit_file_config_active,
    strip_model_urls,
)
from .learned_rules import (
    DEFAULT_LEARN_AUTO_MIN_CONFIDENCE,
    DEFAULT_LEARN_AUTO_MIN_READERS,
    DEFAULT_LEARN_AUTO_PRESET_ROUTE_MIN_CONFIDENCE,
    DEFAULT_LEARN_CANDIDATE_MIN_CONFIDENCE,
    LearnedRuleMatcher,
    build_preset_alias_owner_map,
    hash_reader_for_quorum,
    validate_exact_candidate,
)
from .llm_client import UnifiedModelRouter
from .model_config import (
    PROTOCOL_OPENAI_CHAT,
    PROTOCOL_OPENAI_RESPONSES,
    PROTOCOL_SYSTEMONE,
    SLOT_PRESET_WORKFLOW,
    SLOT_TIER1_DECISION,
)
from .policies import PolicyCatalog
from .preset_workflow import make_preset_llm_fn, maybe_scan_preset_draft
from .presets import PresetCatalog, normalize_alias_text
from .prompts import PromptCatalog
from .runtime_logs import (
    format_exception_detail,
    log_debug,
    log_error,
    log_info,
    log_warning,
    mask_reader_id,
    write_log_async,
)
from .templates import TemplateCatalog
from .shared import MAX_CUSTOMER_MESSAGE_BYTES, truncate_utf8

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

VAGUE_COMPLAINT_REPLY = (
    "非常抱歉给您带来不好的体验！您目前的描述较简略，暂无法定位具体问题。\n"
    "欢迎补充具体情况（如所在校区/楼层、使用设备或报错现象），"
    "直接以「反馈：……」开头发送即可登记至服务台反馈看板，供馆员核查改进；"
    "如需人工核实处理，也可直接说明具体问题。"
)

_VALID_DECISION_ROUTES = frozenset(
    {
        "emergency",
        "public_qa",
        "clarify",
        "staff_action",
        "feedback",
        "greeting",
        "vague_complaint",
        "unknown",
    }
)

REOPENED_CASE_FOLLOWUP_REPLY = (
    "已收到您的补充追问，已自动关联至原咨询记录并重新提交馆员跟进，请稍候回复。"
)

DEFAULT_CLARIFY_QUESTION = (
    "为了更准确地解答您的问题，方便补充一下具体情况吗（例如涉及哪个校区、具体业务名称或系统报错提示）？"
)
_DEFAULT_CLARIFY_PROMPT = (
    "读者提出了模糊的图书馆咨询，请用一句简短、礼貌的中文提问引导读者补充关键细节（如校区、业务类型或报错提示），不超过45字，禁止输出链接。"
)

DEFAULT_PRESET_MIN_CONFIDENCE = 0.65
DEFAULT_CASE_RELATION_MIN_CONFIDENCE = 0.5
DEFAULT_ROUTE_DIRECT_MIN_CONFIDENCE = 0.65
DEFAULT_ROUTE_FEEDBACK_MIN_CONFIDENCE = 0.60
DEFAULT_ROUTE_PRESET_MIN_CONFIDENCE = 0.60
DEFAULT_ROUTE_CLARIFY_MIN_CONFIDENCE = 0.40
DEFAULT_ROUTE_EMERGENCY_MIN_CONFIDENCE = 0.35
DEFAULT_REPLIED_CONTINUITY_WINDOW_SECONDS = DEFAULT_AUTO_CLOSE_REPLIED_SECONDS
DEFAULT_CLOSED_REOPEN_WINDOW_SECONDS = 72 * 3600.0

ClarifyGeneratorFn = Callable[[str, str], Awaitable[str] | str]
DeliverReplyFn = Callable[..., Awaitable[int]]

_LOGGER = logging.getLogger("uvicorn.error")
_MAX_CONCURRENT_PRESET_SCANS = 2
_MAX_PENDING_PRESET_SCANS = 32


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
    record_feedback: bool = False
    allow_closed_case_reopen: bool = True
    decision_error_code: str = ""
    tier2_error_code: str = ""
    learned_rule_id: int | None = None
    route_confidence: float | None = None
    decision_has_active_case: bool = False
    campus_issue: bool = False
    campus: str | None = None
    decision_protocol: str = ""
    source_file_name: str | None = None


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
        route_direct_min_confidence: float = DEFAULT_ROUTE_DIRECT_MIN_CONFIDENCE,
        route_feedback_min_confidence: float = DEFAULT_ROUTE_FEEDBACK_MIN_CONFIDENCE,
        route_preset_min_confidence: float = DEFAULT_ROUTE_PRESET_MIN_CONFIDENCE,
        route_clarify_min_confidence: float = DEFAULT_ROUTE_CLARIFY_MIN_CONFIDENCE,
        route_emergency_min_confidence: float = DEFAULT_ROUTE_EMERGENCY_MIN_CONFIDENCE,
        replied_continuity_window_seconds: float = DEFAULT_REPLIED_CONTINUITY_WINDOW_SECONDS,
        closed_reopen_window_seconds: float = DEFAULT_CLOSED_REOPEN_WINDOW_SECONDS,
        clarify_ttl_seconds: float = 1800.0,
        tier2_top_k: int | None = None,
        tier2_min_score: float | None = None,
        tier2_long_threshold: int | None = None,
        corpus_dir: Path | None = None,
        dynamic_corpus_dir: Path | None = None,
        dynamic_presets_dir: Path | None = None,
        templates_dir: Path | None = None,
        filters_dir: Path | None = None,
        prompts_dir: Path | None = None,
        policies_dir: Path | None = None,
        seed_assets_dir: Path | None = None,
        template_catalog: TemplateCatalog | None = None,
        filter_rule_catalog: FilterRuleCatalog | None = None,
        prompt_catalog: PromptCatalog | None = None,
        policy_catalog: PolicyCatalog | None = None,
        runtime_index_dir: Path | None = None,
        baseline_index_dir: Path | None = None,
        tier2_enabled: bool = True,
        auto_learn_enabled: bool = True,
        learn_auto_min_confidence: float = DEFAULT_LEARN_AUTO_MIN_CONFIDENCE,
        learn_auto_preset_route_min_confidence: float = DEFAULT_LEARN_AUTO_PRESET_ROUTE_MIN_CONFIDENCE,
        learn_auto_min_readers: int = DEFAULT_LEARN_AUTO_MIN_READERS,
        gray_enroll_keyword: str = "",
        rag_preset_scan_enabled: bool = False,
    ) -> None:
        self.store = store
        self.preset_catalog = preset_catalog
        self.decision_client = decision_client
        self.model_router = model_router
        self.knowledge_responder = knowledge_responder
        self.clarify_generator = clarify_generator
        self.preset_min_confidence = float(preset_min_confidence)
        self.case_relation_min_confidence = float(case_relation_min_confidence)
        self.route_direct_min_confidence = float(route_direct_min_confidence)
        self.route_feedback_min_confidence = float(route_feedback_min_confidence)
        self.route_preset_min_confidence = float(route_preset_min_confidence)
        self.route_clarify_min_confidence = float(route_clarify_min_confidence)
        self.route_emergency_min_confidence = float(route_emergency_min_confidence)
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
        self.templates_dir = Path(templates_dir) if templates_dir is not None else None
        self.filters_dir = Path(filters_dir) if filters_dir is not None else None
        self.prompts_dir = Path(prompts_dir) if prompts_dir is not None else None
        self.policies_dir = Path(policies_dir) if policies_dir is not None else None
        self.seed_assets_dir = Path(seed_assets_dir) if seed_assets_dir is not None else None
        self.runtime_index_dir = Path(runtime_index_dir) if runtime_index_dir is not None else None
        self.baseline_index_dir = Path(baseline_index_dir) if baseline_index_dir is not None else None
        self.tier2_enabled = bool(tier2_enabled)
        self.auto_learn_enabled = bool(auto_learn_enabled)
        self.learn_auto_min_confidence = float(learn_auto_min_confidence)
        self.learn_auto_preset_route_min_confidence = float(learn_auto_preset_route_min_confidence)
        self.learn_auto_min_readers = max(1, int(learn_auto_min_readers))
        self.gray_enroll_keyword = str(gray_enroll_keyword or "").strip()
        self.rag_preset_scan_enabled = bool(rag_preset_scan_enabled)
        self._preset_scan_tasks: set[asyncio.Task[None]] = set()
        self._preset_scan_sem: asyncio.Semaphore | None = None
        self._preset_scan_sem_loop: asyncio.AbstractEventLoop | None = None
        self._preset_lock = threading.RLock()
        self._learned_lock = threading.RLock()
        self._assets_lock = threading.RLock()
        self._knowledge_lock = threading.Lock()
        try:
            initial_learned = store.list_active_learned_rules()
        except Exception:
            initial_learned = []
        self.learned_rule_matcher = LearnedRuleMatcher(initial_learned)
        try:
            self._builtin_templates: dict[str, str] = store.get_builtin_template_overrides()
        except Exception:
            self._builtin_templates = {}
        if template_catalog is not None:
            self.template_catalog: TemplateCatalog = template_catalog
        elif self.templates_dir is not None:
            self.template_catalog = TemplateCatalog.from_dir(
                self.templates_dir,
                fallback_overrides=self._builtin_templates,
            )
        else:
            self.template_catalog = TemplateCatalog.from_dir(
                None,
                fallback_overrides=self._builtin_templates,
            )
        if filter_rule_catalog is not None:
            self.filter_rule_catalog: FilterRuleCatalog = filter_rule_catalog
        elif self.filters_dir is not None:
            self.filter_rule_catalog = FilterRuleCatalog.from_dir(self.filters_dir)
        else:
            self.filter_rule_catalog = FilterRuleCatalog.default()
        if prompt_catalog is not None:
            self.prompt_catalog: PromptCatalog = prompt_catalog
        elif self.prompts_dir is not None:
            self.prompt_catalog = PromptCatalog.from_dir(self.prompts_dir)
        else:
            self.prompt_catalog = PromptCatalog.from_dir(None)
        if policy_catalog is not None:
            self.policy_catalog: PolicyCatalog = policy_catalog
        elif self.policies_dir is not None:
            self.policy_catalog = PolicyCatalog.from_dir(self.policies_dir)
        else:
            self.policy_catalog = PolicyCatalog.default()
        self._wire_knowledge_responder_assets(self.knowledge_responder)

    def _wire_knowledge_responder_assets(self, kr: Any) -> None:
        if kr is None:
            return
        set_getters = getattr(kr, "set_asset_getters", None)
        if callable(set_getters):
            set_getters(
                prompt_catalog_getter=self.get_prompt_catalog,
                policy_catalog_getter=self.get_policy_catalog,
            )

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
            if not self.tier2_enabled:
                if not preserve_runtime_dir:
                    self.runtime_index_dir = target
                return True
            if self.knowledge_responder is not None and hasattr(self.knowledge_responder, "reload_from_dir"):
                try:
                    self.knowledge_responder.reload_from_dir(target)
                except Exception as exc:
                    log_warning(
                        "tier2",
                        "tier2.reload_failed",
                        f"Tier 2 知识库热重载失败：{type(exc).__name__}",
                        flow_stage="知识库 → 索引热重载失败",
                        detail=format_exception_detail(exc),
                        store=self.store,
                        also_stdlib=False,
                    )
                    _LOGGER.warning(
                        "Tier 2 knowledge reload failed: reason=%s",
                        type(exc).__name__,
                        extra={"_runtime_log_recorded": True},
                    )
                    return False
                self._wire_knowledge_responder_assets(self.knowledge_responder)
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
                    prompt_catalog_getter=self.get_prompt_catalog,
                    policy_catalog_getter=self.get_policy_catalog,
                )
            except Exception as exc:
                reason = getattr(exc, "code", type(exc).__name__)
                log_warning(
                    "tier2",
                    "tier2.reload_failed",
                    f"Tier 2 知识库冷启动加载失败：{reason}",
                    flow_stage="知识库 → 索引热重载失败",
                    detail={**format_exception_detail(exc), "reason": reason},
                    store=self.store,
                    also_stdlib=False,
                )
                _LOGGER.warning(
                    "Tier 2 knowledge cold-init reload failed: reason=%s",
                    reason,
                    extra={"_runtime_log_recorded": True},
                )
                return False
            if self.clarify_generator is None:
                self.clarify_generator = reloaded.generate_clarify_question
            self.knowledge_responder = reloaded
            if not preserve_runtime_dir:
                self.runtime_index_dir = target
            return True

    def reload_presets(self) -> int:
        """Thread-safely reload the runtime PresetCatalog from active corpus/presets directories."""
        with self._preset_lock:
            if self.corpus_dir is None and self.dynamic_presets_dir is None:
                return len(self.preset_catalog.presets)
            active_static, active_dynamic = resolve_active_presets_dirs(
                self.corpus_dir,
                self.dynamic_presets_dir,
            )
            new_catalog = PresetCatalog.from_corpus_dirs(active_static, active_dynamic)
            self.preset_catalog = new_catalog
            return len(new_catalog.presets)

    def reload_learned_rules(self) -> int:
        """Thread-safely reload active learned routing rules from SQLite into memory."""
        active_rules = self.store.list_active_learned_rules()
        new_matcher = LearnedRuleMatcher(active_rules)
        with self._learned_lock:
            self.learned_rule_matcher = new_matcher
            return new_matcher.active_count

    def reload_templates(self) -> int:
        """Thread-safely reload TemplateCatalog from `templates_dir` (or SQLite overrides fallback)."""
        try:
            overrides = self.store.get_builtin_template_overrides()
        except Exception:
            overrides = {}
        new_catalog = TemplateCatalog.from_dir(
            self.templates_dir,
            fallback_overrides=overrides,
        )
        synced_overrides = {
            doc.template_id: doc.body
            for doc in new_catalog.system_templates
            if doc.is_modified_from_default
        }
        with self._assets_lock:
            self.template_catalog = new_catalog
        with self._learned_lock:
            self._builtin_templates = synced_overrides
        return len(new_catalog.templates)

    def reload_builtin_templates(self) -> int:
        """Thread-safely reload fixed reply templates (disk Markdown when `templates_dir` exists, else SQLite overrides)."""
        if self.templates_dir is not None and self.templates_dir.is_dir():
            return self.reload_templates()
        overrides = self.store.get_builtin_template_overrides()
        new_catalog = TemplateCatalog.from_dir(None, fallback_overrides=overrides)
        with self._assets_lock:
            self.template_catalog = new_catalog
        with self._learned_lock:
            self._builtin_templates = dict(overrides)
            return len(self._builtin_templates)

    def reload_filter_rules(self) -> int:
        """Thread-safely reload FilterRuleCatalog from `filters_dir` (or defaults if unset)."""
        new_catalog = FilterRuleCatalog.from_dir(self.filters_dir)
        with self._assets_lock:
            self.filter_rule_catalog = new_catalog
        return len(new_catalog.rules)

    def reload_prompts(self) -> int:
        """Thread-safely reload PromptCatalog from `prompts_dir` (or defaults if unset)."""
        new_catalog = PromptCatalog.from_dir(self.prompts_dir)
        with self._assets_lock:
            self.prompt_catalog = new_catalog
        return len(new_catalog.prompts)

    def reload_policies(self) -> int:
        """Thread-safely reload PolicyCatalog from `policies_dir` (or defaults if unset)."""
        new_catalog = PolicyCatalog.from_dir(self.policies_dir)
        with self._assets_lock:
            self.policy_catalog = new_catalog
        return len(new_catalog.policies)

    def get_template_catalog(self) -> TemplateCatalog:
        """Return the active immutable TemplateCatalog snapshot."""
        with self._assets_lock:
            return self.template_catalog

    def get_filter_rule_catalog(self) -> FilterRuleCatalog:
        """Return the active immutable FilterRuleCatalog snapshot."""
        with self._assets_lock:
            return self.filter_rule_catalog

    def get_prompt_catalog(self) -> PromptCatalog:
        """Return the active immutable PromptCatalog snapshot."""
        with self._assets_lock:
            return self.prompt_catalog

    def get_policy_catalog(self) -> PolicyCatalog:
        """Return the active immutable PolicyCatalog snapshot."""
        with self._assets_lock:
            return self.policy_catalog

    def get_asset_load_errors(self) -> list[dict[str, str]]:
        """Combine isolated load/validation errors from dynamic templates, filter rules, prompts, and policies."""
        with self._assets_lock:
            template_errors = self.template_catalog.load_errors
            filter_errors = self.filter_rule_catalog.load_errors
            prompt_errors = self.prompt_catalog.load_errors
            policy_errors = self.policy_catalog.load_errors
        out: list[dict[str, str]] = []
        for err in template_errors:
            out.append({"category": "templates", "filename": err.filename, "error": err.error})
        for err in filter_errors:
            out.append({"category": "filters", "filename": err.filename, "error": err.error})
        for err in prompt_errors:
            out.append({"category": "prompts", "filename": err.filename, "error": err.error})
        for err in policy_errors:
            out.append({"category": "policies", "filename": err.filename, "error": err.error})
        return out

    def get_builtin_reply(self, template_id: str) -> str:
        """Return active reply text for any system slot or enabled custom template."""
        return self.get_template_catalog().get_reply(template_id)

    def get_learned_filter_tokens(self) -> tuple[frozenset[str], frozenset[str]]:
        """Return (greeting_tokens, invalid_tokens) snapshot for zero-latency Filter matching."""
        with self._learned_lock:
            matcher = self.learned_rule_matcher
            return matcher.greeting_tokens, matcher.invalid_tokens

    def match_learned_filter_rule(self, category: str, text: str) -> int | None:
        """Return active learned rule_id matching a Filter greeting/invalid hit, if any."""
        with self._learned_lock:
            matcher = self.learned_rule_matcher
        if category == "greeting":
            rule = matcher.match_filter_greeting(text)
            return rule.rule_id if rule is not None else None
        if category == "invalid":
            rule = matcher.match_filter_invalid(text)
            return rule.rule_id if rule is not None else None
        return None

    @staticmethod
    def _route_conf_ok(conf: float | None, threshold: float, protocol: str) -> bool:
        if conf is None:
            return protocol in (PROTOCOL_OPENAI_CHAT, PROTOCOL_OPENAI_RESPONSES)
        return (
            isinstance(conf, (int, float))
            and not isinstance(conf, bool)
            and 0.0 <= conf <= 1.0
            and conf >= threshold
        )

    def _fallback_plan(
        self,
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
        decision_error_code: str = "",
        tier2_error_code: str = "",
        learned_rule_id: int | None = None,
        route_confidence: float | None = None,
        decision_has_active_case: bool = False,
        decision_protocol: str = "",
    ) -> TriagePlan:
        effective_reply = (
            reply_text
            if reply_text is not None
            else (
                (self.get_builtin_reply("fallback") or FALLBACK_TEMPLATE_REPLY)
                if create_staff_todo
                else (self.get_builtin_reply("unknown") or UNKNOWN_SCOPE_TEMPLATE_REPLY)
            )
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
            decision_error_code=decision_error_code,
            tier2_error_code=tier2_error_code,
            learned_rule_id=learned_rule_id,
            route_confidence=route_confidence,
            decision_has_active_case=decision_has_active_case,
            decision_protocol=decision_protocol,
        )

    async def triage(self, outcome: FlushOutcome) -> TriagePlan:
        """Determine the exact answer/clarify/fallback plan without mutating durable state."""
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
        new_topic = explicit_new_topic(merged_text)
        if new_topic:
            recent_case = await asyncio.to_thread(self.store.get_recent_campus_case, account_id, reader_id)
            if recent_case is not None:
                merged_text = new_topic
            else:
                new_topic = ""
        active_clarify = await asyncio.to_thread(
            self.store.get_active_clarification, account_id, reader_id
        )
        clarified_already = active_clarify is not None
        combined_question = (
            f"{active_clarify.original_question}\n补充说明：{merged_text}"
            if active_clarify is not None
            else merged_text
        )

        if is_campus_contact_question(merged_text):
            return await self._contact_plan(batch_id, source_seq, merged_text, clarified_already)

        with self._preset_lock:
            preset_catalog = self.preset_catalog

        await write_log_async(
            log_debug,
            "responder",
            "triage.start",
            f"开始分诊批次 #{batch_id}（text_len={len(merged_text)}，clarified={clarified_already}）",
            seq=source_seq,
            batch_id=batch_id,
            detail={
                "text_len": len(merged_text),
                "clarified_already": clarified_already,
                "preset_count": len(preset_catalog.presets),
                "has_decision_router": self.has_decision_router,
                "has_tier2": self.knowledge_responder is not None,
                "reader_hash": mask_reader_id(reader_id),
            },
            store=self.store,
        )

        # Tier 1a: Exact symmetric alias match against `1.` presets.
        exact_hit = preset_catalog.match_exact(merged_text)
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
                    "clarified_already": clarified_already,
                },
                store=self.store,
            )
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
                clarified_already=clarified_already,
                combined_question=combined_question,
                batch_id=batch_id,
                source_seq=source_seq,
            )
            if learned_plan is not None:
                return learned_plan

        # Tier 1b: candidate-specific timeout for each upstream request.
        # When the reader has an active (`open`, recent `replied`, or recently `closed`) staff case,
        # include `case_relation` in the same decision request.
        active_case: dict[str, Any] | None = None
        if reader_id:
            active_case = await asyncio.to_thread(
                self.store.get_latest_active_staff_case,
                account_id,
                reader_id,
                replied_window_seconds=self.replied_continuity_window_seconds,
                closed_window_seconds=self.closed_reopen_window_seconds,
            )
        if active_case is not None:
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
        if (onsite_hit and not active_case and not clarified_already and not new_topic
                and outcome.batch.message_count == 1):
            await write_log_async(
                log_info,
                "tier1", "tier1a.learned_exact", f"现场处置精确词 #{learned_hit.rule_id} 命中",
                flow_stage="自学习精确词 → 现场处置", seq=source_seq, batch_id=batch_id,
                detail={"rule_id": learned_hit.rule_id, "target_kind": "onsite"}, store=self.store,
            )
            return self._onsite_plan(merged_text, campus=None, learned_rule_id=learned_hit.rule_id)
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
        if self.has_decision_router:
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
                    clarified_already=clarified_already,
                    original_question=active_clarify.original_question if active_clarify else "",
                    clarify_prompt=active_clarify.clarify_prompt if active_clarify else "",
                    reader_reply=merged_text if active_clarify else "",
                    active_case=active_case,
                    pending_campus=pending is not None,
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

                if decision_route == "emergency":
                    dest = "紧急求助"
                elif (
                    active_case is not None
                    and case_relation == "same_case_ack"
                    and rel_conf_ok
                    and active_status in ("open", "replied", "closed")
                ):
                    dest = "工单致谢结案"
                elif (
                    active_case is not None
                    and case_relation == "same_case_followup"
                    and rel_conf_ok
                ):
                    dest = "工单追问跟进"
                elif decision_route == "staff_action":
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
                consume_clarification=clarified_already,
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
                consume_clarification=clarified_already,
            )
        if (
            decision_route in ("staff_action", "vague_complaint", "clarify")
            and campus_choice in ("onsite_unknown", "onsite_sangpushan", "onsite_east_coast")
            and not (active_case and rel_conf_ok and case_relation in ("same_case_followup", "same_case_ack"))
        ):
            campus = campus_from_text(merged_text) if campus_choice == "onsite_unknown" else campus_choice.removeprefix("onsite_")
            return self._onsite_plan(
                merged_text, campus=campus, clarified=clarified_already, has_active_case=active_case is not None,
                confidence=campus_confidence, duration_ms=decision_duration_ms, decision_protocol=decision_protocol,
            )
        if decision_route in ("public_qa", "clarify"):
            if campus_choice in ("desk_sangpushan", "desk_east_coast"):
                # Reuse the evidence-checked contact path. Never take a phone number from the model.
                desk = "桑浦山" if campus_choice == "desk_sangpushan" else "东海岸"
                return await self._contact_plan(batch_id, source_seq, merged_text, clarified_already, desk=desk)
            if campus_choice == "common":
                decision_route = "public_qa"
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
                await write_log_async(
                    log_info,
                    "responder",
                    "triage.routed",
                    f"读者致谢确认，准备检查工单 #{active_case_id} 是否可以结案",
                    flow_stage="智能分诊 → 检查工单结案",
                    seq=source_seq,
                    batch_id=batch_id,
                    case_id=active_case_id,
                    detail={"stage_path": "decision_case_ack_close", "active_status": active_status},
                    store=self.store,
                )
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
                    close_case_on_ack=(active_status in ("open", "replied")),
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
                    combined_question=combined_question,
                    reply_text=(
                        (self.get_builtin_reply("reopened_case_followup") or REOPENED_CASE_FOLLOWUP_REPLY)
                        if active_status in ("replied", "closed")
                        else ""
                    ),
                    trigger_kind="staff_case_reopened",
                    decision_route=decision_route,
                    decision_preset_id=decision_preset_id,
                    decision_confidence=case_relation_confidence,
                    decision_duration_ms=decision_duration_ms,
                    consume_clarification=clarified_already,
                    target_staff_case_id=active_case_id,
                    append_to_staff_case=True,
                    decision_error_code=decision_error_code,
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
                rule_catalog=self.get_filter_rule_catalog(),
            )
            if is_same:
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
                    combined_question=combined_question,
                    reply_text=(
                        (self.get_builtin_reply("reopened_case_followup") or REOPENED_CASE_FOLLOWUP_REPLY)
                        if active_status in ("replied", "closed")
                        else ""
                    ),
                    trigger_kind="staff_case_reopened",
                    decision_route=decision_route,
                    decision_preset_id=decision_preset_id,
                    decision_confidence=decision_confidence,
                    decision_duration_ms=decision_duration_ms,
                    consume_clarification=clarified_already,
                    target_staff_case_id=active_case_id,
                    append_to_staff_case=True,
                    decision_error_code=decision_error_code,
                )
            if active_status == "closed":
                allow_closed_case_reopen = False

        if decision_route == "staff_action":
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
                    consume_clarification=clarified_already,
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
            if clarified_already:
                await write_log_async(
                    log_info,
                    "responder",
                    "triage.routed",
                    f"已达单轮澄清上限，升级转入馆员待办（batch #{batch_id}）",
                    flow_stage="澄清上限 → 升级馆员待办",
                    seq=source_seq,
                    batch_id=batch_id,
                    detail={"stage_path": "clarify_limit_fallback"},
                    store=self.store,
                )
                return self._fallback_plan(
                    stage_path="clarify_limit_fallback",
                    trigger_kind="fallback_clarify_limit",
                    clarified_already=True,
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
            clarify_q = await self._generate_clarify_question(combined_question)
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
                set_clarification_prompt=clarify_q,
                allow_closed_case_reopen=allow_closed_case_reopen,
                route_confidence=route_confidence,
                decision_has_active_case=(active_case is not None),
            )

        if decision_route == "public_qa" and decision_preset_id and decision_preset_id != "none":
            chosen_preset = preset_catalog.get_by_id(decision_preset_id)
            route_ok = self._route_conf_ok(route_confidence, self.route_preset_min_confidence, decision_protocol)
            confidence_ok = self._route_conf_ok(decision_confidence, self.preset_min_confidence, decision_protocol)
            if chosen_preset is not None and route_ok and confidence_ok:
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
                    consume_clarification=clarified_already,
                    route_confidence=route_confidence,
                    decision_has_active_case=(active_case is not None),
                    decision_protocol=decision_protocol,
                )

        # Tier 2: Public `0.` corpus RAG (also catches Tier 1 timeout/error/none).
        return await self._run_tier2(
            batch_id=batch_id,
            seq=source_seq,
            combined_question=combined_question,
            clarification_context=(
                f"原问题：{active_clarify.original_question}\n追问：{active_clarify.clarify_prompt}"
                if active_clarify is not None
                else ""
            ),
            clarified_already=clarified_already,
            decision_route=decision_route,
            decision_error_code=decision_error_code,
            decision_preset_id=decision_preset_id,
            decision_confidence=effective_route_conf,
            decision_duration_ms=decision_duration_ms,
            allow_closed_case_reopen=allow_closed_case_reopen,
            campus_independent=campus_choice == "common",
        )

    @staticmethod
    def _onsite_plan(
        text: str, *, campus: str | None, clarified: bool = False, has_active_case: bool = False,
        confidence: float | None = None, duration_ms: int | None = None, learned_rule_id: int | None = None,
        decision_protocol: str = "",
    ) -> TriagePlan:
        return TriagePlan(
            stage_path="campus_staff", clarified_already=clarified, combined_question=text,
            reply_text="已为您登记馆员待办。请问是桑浦山校区还是东海岸校区？" if campus is None else HUMAN_HANDOFF_REPLY,
            trigger_kind="campus_clarify" if campus is None else "campus_staff",
            decision_route="staff_action", consume_clarification=clarified,
            decision_confidence=confidence, decision_duration_ms=duration_ms,
            decision_has_active_case=has_active_case, learned_rule_id=learned_rule_id,
            campus_issue=True, campus=campus,
            decision_protocol=decision_protocol,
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
        pending_campus: bool = False,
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
        prompt_cat = self.get_prompt_catalog()
        state["base_context"] = prompt_cat.base_context
        state["awaiting_campus"] = pending_campus
        questions = prompt_cat.render_tier1_decision_questions(
            presets=active_catalog.presets,
            clarified_already=clarified_already,
            has_active_case=(active_case is not None),
        )
        questions["campus"] = campus_question(pending=pending_campus)
        questions["route"]["instructions"] += (
            " 用 state.base_context 理解读者表述，不作为答案依据。图书预约等通用问题直接回答，不追问校区。"
        )
        if pending_campus:
            questions["case_relation"]["instructions"] += (
                " 当前工单正等待确认校区。读者补充地点时，即使附带致谢或无需处理，也选 same_case_followup。"
            )
        if self.decision_client is not None:
            return self.decision_client.evaluate(state=state, questions=questions)
        assert self.model_router is not None
        return self.model_router.evaluate_decision(
            state=state,
            questions=questions,
            chat_wrapper_template=prompt_cat.get_prompt_text("tier1_decision_chat_wrapper"),
        )

    async def _generate_clarify_question(self, combined_question: str) -> str:
        default_clarify = self.get_builtin_reply("default_clarify") or DEFAULT_CLARIFY_QUESTION
        if self.clarify_generator is None:
            return default_clarify
        prompt = self.get_prompt_catalog().get_prompt_text("clarify_question") or _DEFAULT_CLARIFY_PROMPT
        try:
            if inspect.iscoroutinefunction(self.clarify_generator):
                raw = await self.clarify_generator(combined_question, prompt)
            else:
                raw = await asyncio.to_thread(self.clarify_generator, combined_question, prompt)
                if inspect.isawaitable(raw):
                    raw = await raw
            cleaned = strip_model_urls(str(raw or ""))
            return cleaned[:120] if cleaned else default_clarify
        except Exception as exc:
            await write_log_async(
                log_warning,
                "responder",
                "clarify.fallback_default",
                f"澄清提问生成失败（{type(exc).__name__}），回退默认话术",
                flow_stage="澄清生成 → 回退默认话术",
                detail=format_exception_detail(exc),
                store=self.store,
                also_stdlib=False,
            )
            await write_log_async(
                _LOGGER.warning,
                "Clarify question generation failed: reason=%s",
                type(exc).__name__,
                extra={"_runtime_log_recorded": True},
            )
            return default_clarify

    async def _contact_plan(
        self, batch_id: int, seq: int | None, text: str, clarified: bool, *, desk: str = "",
    ) -> TriagePlan:
        plan = await self._run_tier2(
            batch_id=batch_id, seq=seq, combined_question=f"{desk}校区服务台电话" if desk else text,
            clarification_context="", clarified_already=False, decision_route="public_qa",
            decision_preset_id="", decision_confidence=None, decision_duration_ms=None,
            allow_closed_case_reopen=False,
        )
        return replace(
            plan, combined_question=text, consume_clarification=clarified,
            reply_text="暂时无法核实服务台联系方式，已登记馆员待办，请稍候。" if plan.create_staff_todo else plan.reply_text,
        )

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
        campus_independent: bool = False,
    ) -> TriagePlan:
        allow_clarify = not clarified_already and not campus_independent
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
                combined_question,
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
                consume_clarification=clarified_already,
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
                consume_clarification=clarified_already,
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
                set_clarification_prompt=result.clarify_question,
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

    async def apply_committed_plan(
        self,
        outcome: FlushOutcome,
        plan: TriagePlan | None,
        *,
        deliver_reply_fn: DeliverReplyFn,
    ) -> None:
        """Apply durable DB side effects (clarification/staff todo/triage audit) and deliver reply."""
        if await asyncio.to_thread(
            self.store.has_open_explicit_handoff,
            outcome.batch.account_id,
            outcome.batch.reader_id,
        ):
            return
        current_batch = await asyncio.to_thread(self.store.get_batch, outcome.batch.batch_id)
        if current_batch is not None and current_batch.route_stage == "staff_case_appended":
            return
        source_event_seq = outcome.event_seqs[-1] if outcome.event_seqs else None
        expected_maintenance_epoch = self.store.maintenance_epoch
        if plan is None:
            if outcome.route_stage != "ready_for_triage":
                return
            merged_text = (outcome.batch.merged_text or "").strip()
            await write_log_async(
                log_warning,
                "responder",
                "triage.plan_missing",
                f"提交阶段缺失分诊计划（batch #{outcome.batch.batch_id}），自动降级人工兜底",
                flow_stage="提交阶段 → 缺失计划转兜底",
                seq=source_event_seq,
                batch_id=outcome.batch.batch_id,
                store=self.store,
                also_stdlib=False,
            )
            await write_log_async(
                _LOGGER.warning,
                "Support triage plan missing on commit, escalating to staff fallback: batch_id=%d",
                outcome.batch.batch_id,
                extra={"_runtime_log_recorded": True},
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
        created_feedback_id: int | None = None
        reopened_existing = False
        ack_close_skipped = False

        if plan.campus_issue and plan.target_staff_case_id is not None and reader_id:
            case = await asyncio.to_thread(
                self.store.append_campus_followup, plan.target_staff_case_id,
                account_id=account_id, reader_id=reader_id, merged_text=plan.combined_question,
                campus=plan.campus, source_batch_id=batch_id, source_event_seq=source_event_seq,
                expected_generation=outcome.batch.generation,
            )
            if case is None:
                return
            created_case_id = case.case_id
        elif plan.campus_issue and reader_id:
            case = await asyncio.to_thread(
                self.store.create_campus_case,
                account_id=account_id,
                reader_id=reader_id,
                summary=plan.combined_question[:120],
                latest_message=plan.combined_question,
                source_batch_id=batch_id,
                expected_generation=outcome.batch.generation,
                source_event_seq=source_event_seq,
                campus=plan.campus,
                needs_campus=True,
            )
            if case is None:
                return
            created_case_id = case.case_id

        elif plan.close_case_on_ack and plan.target_staff_case_id is not None and reader_id:
            closed_case = await asyncio.to_thread(
                self.store.close_replied_staff_case_on_ack,
                plan.target_staff_case_id,
                ack_text=plan.combined_question,
                source_batch_id=batch_id,
                source_event_seq=source_event_seq,
            )
            ack_close_skipped = closed_case is None
            created_case_id = closed_case.case_id if closed_case is not None else plan.target_staff_case_id
            if closed_case is not None:
                await write_log_async(
                    log_info,
                    "case",
                    "case.transition",
                    f"工单 #{created_case_id} 因读者确认致谢自动结案",
                    flow_stage="工单流转 → 致谢自动结案",
                    seq=source_event_seq,
                    batch_id=batch_id,
                    case_id=created_case_id,
                    detail={"action": "auto_close_on_ack", "stage_path": plan.stage_path},
                    store=self.store,
                )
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
            await write_log_async(
                log_info,
                "case",
                "case.transition",
                f"工单 #{created_case_id} 已{'重开并' if reopened_existing else ''}追加读者追问",
                flow_stage="工单流转 → 追问重开工单" if reopened_existing else "工单流转 → 追加追问记录",
                seq=source_event_seq,
                batch_id=batch_id,
                case_id=created_case_id,
                detail={
                    "action": "reopen_followup" if reopened_existing else "append_followup",
                    "stage_path": plan.stage_path,
                },
                store=self.store,
            )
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
                await write_log_async(
                    log_info,
                    "case",
                    "case.transition",
                    f"匹配近期已结案工单 #{created_case_id} 并重开跟进",
                    flow_stage="工单流转 → 重开近期结案工单",
                    seq=source_event_seq,
                    batch_id=batch_id,
                    case_id=created_case_id,
                    detail={
                        "action": "reopen_closed",
                        "case_kind": plan.staff_case_kind,
                        "stage_path": plan.stage_path,
                    },
                    store=self.store,
                )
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
                await write_log_async(
                    log_info,
                    "case",
                    "case.transition",
                    f"创建人工工单 #{created_case_id}（kind={plan.staff_case_kind}）",
                    flow_stage=(
                        "工单流转 → 创建紧急工单"
                        if plan.staff_case_kind == "emergency"
                        else "工单流转 → 创建馆员待办"
                    ),
                    seq=source_event_seq,
                    batch_id=batch_id,
                    case_id=created_case_id,
                    detail={
                        "action": "created",
                        "case_kind": plan.staff_case_kind,
                        "stage_path": plan.stage_path,
                    },
                    store=self.store,
                )
        elif plan.target_staff_case_id is not None:
            created_case_id = plan.target_staff_case_id

        if plan.record_feedback and reader_id:
            created_feedback_id = await asyncio.to_thread(
                self.store.create_feedback_record,
                account_id=account_id,
                reader_id=reader_id,
                content=plan.combined_question,
                event_seq=source_event_seq,
                event_seqs=outcome.event_seqs,
            )
            await write_log_async(
                log_info,
                "responder",
                "feedback.recorded",
                f"智能分诊识别为意见反馈并登记（feedback #{created_feedback_id}）",
                flow_stage="智能分诊 → 意见反馈登记",
                seq=source_event_seq,
                batch_id=batch_id,
                detail={"feedback_id": created_feedback_id, "stage_path": plan.stage_path},
                store=self.store,
            )

        fallback_reply = self.get_builtin_reply("fallback") or FALLBACK_TEMPLATE_REPLY
        reopened_reply = self.get_builtin_reply("reopened_case_followup") or REOPENED_CASE_FOLLOWUP_REPLY
        reply_to_send = (
            "" if ack_close_skipped else (
                reopened_reply
                if reopened_existing and plan.reply_text in (FALLBACK_TEMPLATE_REPLY, fallback_reply)
                else plan.reply_text
            )
        )

        outbound_reply = reply_to_send
        if plan.stage_path in {"tier2_short", "tier2_long"} and reply_to_send:
            footer = "\n\n" + self.get_builtin_reply("ai_disclosure")
            body_limit = MAX_CUSTOMER_MESSAGE_BYTES - len(footer.encode("utf-8"))
            outbound_reply = truncate_utf8(reply_to_send, body_limit) + footer
        stage_to_record = (
            "decision_case_ack_not_closed"
            if ack_close_skipped else
            "reopened_closed_case_followup"
            if reopened_existing and plan.create_staff_todo and plan.stage_path != "reopened_closed_case_followup"
            else plan.stage_path
        )
        trigger_ref_id = (
            created_feedback_id
            if created_feedback_id is not None
            else (created_case_id if created_case_id is not None else batch_id)
        )
        delivery_trigger_kind = "staff_case_reopened" if reopened_existing else plan.trigger_kind

        # Do not persist a send intent when current routing would produce only a shadow.
        delivery_pipeline = getattr(deliver_reply_fn, "__self__", None)
        shadow_reason_fn = getattr(delivery_pipeline, "auto_reply_shadow_reason", None)
        outbound = None
        if outbound_reply and reader_id and callable(shadow_reason_fn):
            shadow_reason = await shadow_reason_fn(
                account_id=account_id,
                reader_id=reader_id,
                trigger_kind=delivery_trigger_kind,
            )
            if shadow_reason is None:
                outbound = (delivery_trigger_kind, trigger_ref_id, source_event_seq)

        latest_batch = await asyncio.to_thread(self.store.get_batch, batch_id)
        if (
            latest_batch is not None
            and latest_batch.route_stage == "staff_case_appended"
            and not (
                reopened_existing
                and created_case_id is not None
                and latest_batch.staff_case_id == created_case_id
            )
        ):
            return
        if await asyncio.to_thread(
            self.store.has_open_explicit_handoff, account_id, reader_id
        ):
            return

        run_id = await asyncio.to_thread(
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
            reply_preview=outbound_reply,
            staff_case_id=created_case_id,
            learned_rule_id=plan.learned_rule_id,
            outbound=outbound,
            expected_maintenance_epoch=expected_maintenance_epoch,
        )
        if run_id == 0:
            return

        if plan.learned_rule_id is not None:
            try:
                await asyncio.to_thread(self.store.record_learned_rule_hit, plan.learned_rule_id)
            except Exception:
                pass
        elif self.auto_learn_enabled and plan.decision_protocol == PROTOCOL_SYSTEMONE:
            try:
                await asyncio.to_thread(self._maybe_capture_learned_rule, outcome, plan, source_event_seq)
            except Exception as exc:
                if _LOGGER.isEnabledFor(logging.DEBUG):
                    await write_log_async(
                        _LOGGER.debug, "Learned rule capture skipped due to error: %s", type(exc).__name__,
                    )

        await write_log_async(
            log_debug,
            "responder",
            "triage.committed",
            f"分诊结果已提交落库（batch #{batch_id}，stage={stage_to_record}）",
            seq=source_event_seq,
            batch_id=batch_id,
            case_id=created_case_id,
            detail={
                "stage_path": stage_to_record,
                "decision_route": plan.decision_route,
                "preset_id": plan.preset_id,
                "clarify_consumed": bool(plan.consume_clarification and reader_id),
                "clarify_set": bool(plan.set_clarification_prompt and reader_id),
                "reply_len": len(outbound_reply),
                "reopened_existing": reopened_existing,
            },
            store=self.store,
        )

        if outbound_reply and reader_id:
            deliver_kwargs: dict[str, Any] = {
                "account_id": account_id,
                "reader_id": reader_id,
                "trigger_kind": delivery_trigger_kind,
                "trigger_ref_id": trigger_ref_id,
                "content": outbound_reply,
            }
            try:
                deliver_params = inspect.signature(deliver_reply_fn).parameters
            except (TypeError, ValueError):
                deliver_params = {}
            if "batch_id" in deliver_params:
                deliver_kwargs["batch_id"] = batch_id
            if "case_id" in deliver_params:
                deliver_kwargs["case_id"] = created_case_id
            if "seq" in deliver_params:
                deliver_kwargs["seq"] = source_event_seq
            if outbound is not None and "outbox_run_id" in deliver_params:
                deliver_kwargs["outbox_run_id"] = run_id
            latest_batch = await asyncio.to_thread(self.store.get_batch, batch_id)
            if (
                latest_batch is not None
                and latest_batch.route_stage == "staff_case_appended"
                and not (
                    reopened_existing
                    and created_case_id is not None
                    and latest_batch.staff_case_id == created_case_id
                )
            ):
                return
            if await asyncio.to_thread(
                self.store.has_open_explicit_handoff, account_id, reader_id
            ):
                return
            await deliver_reply_fn(**deliver_kwargs)

        if (
            self.rag_preset_scan_enabled
            and plan.stage_path in {"tier2_short", "tier2_long"}
            and reply_to_send
        ):
            await self._schedule_rag_preset_scan(
                question=plan.combined_question,
                reply_text=reply_to_send,
                source_event_seq=source_event_seq,
            )

    def _get_preset_scan_semaphore(self) -> asyncio.Semaphore:
        loop = asyncio.get_running_loop()
        if self._preset_scan_sem is None or self._preset_scan_sem_loop is not loop:
            self._preset_scan_sem = asyncio.Semaphore(_MAX_CONCURRENT_PRESET_SCANS)
            self._preset_scan_sem_loop = loop
        return self._preset_scan_sem

    async def _schedule_rag_preset_scan(
        self,
        *,
        question: str,
        reply_text: str,
        source_event_seq: int | None,
    ) -> None:
        preset_llm_fn = self._resolve_preset_scan_llm_fn()
        if preset_llm_fn is None:
            return
        loop = asyncio.get_running_loop()
        stale = {
            task
            for task in self._preset_scan_tasks
            if task.done() or task.get_loop() is not loop
        }
        if stale:
            self._preset_scan_tasks.difference_update(stale)
        if len(self._preset_scan_tasks) >= _MAX_PENDING_PRESET_SCANS:
            if _LOGGER.isEnabledFor(logging.DEBUG):
                await write_log_async(
                    _LOGGER.debug,
                    "RAG preset scan skipped: pending queue full (%d)",
                    len(self._preset_scan_tasks),
                )
            return
        with self._preset_lock:
            catalog = self.preset_catalog
        sem = self._get_preset_scan_semaphore()
        question_key = normalize_alias_text(question)

        async def _run_scan() -> None:
            cancel_event = threading.Event()
            try:
                async with sem:
                    await asyncio.to_thread(
                        maybe_scan_preset_draft,
                        store=self.store,
                        catalog=catalog,
                        question=question,
                        staff_reply=reply_text,
                        created_by="rag_auto",
                        source_event_seq=source_event_seq,
                        source_question_key=question_key,
                        note_suffix="｜来源：RAG 自动命中",
                        llm_fn=preset_llm_fn,
                        cancel_event=cancel_event,
                        prompt_catalog=self.get_prompt_catalog(),
                        policy_catalog=self.get_policy_catalog(),
                    )
            except asyncio.CancelledError:
                cancel_event.set()
                raise
            except Exception as exc:
                if _LOGGER.isEnabledFor(logging.DEBUG):
                    await write_log_async(
                        _LOGGER.debug, "RAG preset scan skipped due to error: %s", type(exc).__name__,
                    )

        task = loop.create_task(_run_scan(), name="support-rag-preset-scan")
        self._preset_scan_tasks.add(task)
        task.add_done_callback(self._preset_scan_tasks.discard)

    async def stop_background_tasks(self, *, timeout: float = 0.0) -> None:
        """Drain tracked background preset-scan tasks within `timeout`, then cancel pending."""
        running_loop = asyncio.get_running_loop()
        stale = {
            task
            for task in self._preset_scan_tasks
            if task.done() or task.get_loop() is not running_loop
        }
        if stale:
            self._preset_scan_tasks.difference_update(stale)
        tasks = set(self._preset_scan_tasks)
        if not tasks:
            return
        wait_seconds = max(0.0, float(timeout))
        if wait_seconds > 0.0:
            done, pending = await asyncio.wait(tasks, timeout=wait_seconds)
            if done:
                await asyncio.gather(*done, return_exceptions=True)
        else:
            pending = tasks
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        self._preset_scan_tasks.difference_update(tasks)

    def _resolve_preset_scan_llm_fn(self) -> Callable[[str, str], dict[str, Any]] | None:
        """Return a `preset_workflow`-slot JSON caller when the router exposes one, else None."""
        router = self.model_router
        if not isinstance(router, UnifiedModelRouter):
            return None
        if router.is_slot_ready(SLOT_PRESET_WORKFLOW) or _is_explicit_file_config_active(router):
            return make_preset_llm_fn(router)
        return None

    async def _build_learned_hit_plan(
        self,
        *,
        learned_hit: Any,
        learned_stage: str,
        preset_catalog: PresetCatalog,
        clarified_already: bool,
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
            clarified_already=clarified_already,
            combined_question=combined_question,
            reply_text=reply_text,
            trigger_kind=trigger_kind,
            decision_route="skipped",
            preset_id=preset_id,
            consume_clarification=clarified_already,
            learned_rule_id=learned_hit.rule_id,
        )

    def _maybe_capture_learned_rule(
        self,
        outcome: FlushOutcome,
        plan: TriagePlan,
        source_seq: int | None,
    ) -> None:
        if outcome.batch.message_count != 1:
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
