"""Step 3 orchestrator: Exact Alias -> `/v1/systemone` routing -> Tier 2 RAG -> Clarify / Fallback."""

from __future__ import annotations

import asyncio
from pathlib import Path
import threading
from typing import Any

from .db import SupportStore
from .decision_client import SystemOneClient
from .filter_rules import FilterRuleCatalog
from .knowledge import (
    DEFAULT_LONG_ANSWER_CHARS,
    DEFAULT_MIN_SCORE,
    DEFAULT_TOP_K,
    Tier2KnowledgeResponder,
)
from .learned_rules import (
    DEFAULT_LEARN_AUTO_MIN_CONFIDENCE,
    DEFAULT_LEARN_AUTO_MIN_READERS,
    DEFAULT_LEARN_AUTO_PRESET_ROUTE_MIN_CONFIDENCE,
    LearnedRuleMatcher,
)
from .llm_client import UnifiedModelRouter
from .policies import PolicyCatalog
from .presets import PresetCatalog
from .prompts import PromptCatalog
from .runtime_logs import format_exception_detail, log_warning
from .templates import TemplateCatalog
from .responder_support import (
    ClarifyGeneratorFn,
    DEFAULT_CASE_RELATION_MIN_CONFIDENCE,
    DEFAULT_CLARIFY_QUESTION as DEFAULT_CLARIFY_QUESTION,
    DEFAULT_CLOSED_REOPEN_WINDOW_SECONDS,
    DEFAULT_PRESET_MIN_CONFIDENCE,
    DEFAULT_REPLIED_CONTINUITY_WINDOW_SECONDS,
    DEFAULT_ROUTE_CLARIFY_MIN_CONFIDENCE,
    DEFAULT_ROUTE_DIRECT_MIN_CONFIDENCE,
    DEFAULT_ROUTE_EMERGENCY_MIN_CONFIDENCE,
    DEFAULT_ROUTE_FEEDBACK_MIN_CONFIDENCE,
    DEFAULT_ROUTE_PRESET_MIN_CONFIDENCE,
    DeliverReplyFn as DeliverReplyFn,
    FALLBACK_TEMPLATE_REPLY as FALLBACK_TEMPLATE_REPLY,
    TriagePlan as TriagePlan,
    UNKNOWN_SCOPE_TEMPLATE_REPLY as UNKNOWN_SCOPE_TEMPLATE_REPLY,
    VAGUE_COMPLAINT_REPLY as VAGUE_COMPLAINT_REPLY,
    WaitForSupplement as WaitForSupplement,
    _LOGGER,
)

from .responder_catalog import ResponderCatalogMixin as _ResponderCatalogMixin
from .responder_staff_chat import ResponderStaffChatMixin as _ResponderStaffChatMixin
from .responder_decision import ResponderDecisionMixin as _ResponderDecisionMixin
from .responder_tier2 import ResponderTier2Mixin as _ResponderTier2Mixin
from .responder_commit import ResponderCommitMixin as _ResponderCommitMixin
from .responder_learned import ResponderLearnedMixin as _ResponderLearnedMixin
from .responder_triage import ResponderTriageMixin as _ResponderTriageMixin
from .responder_triage_decision import ResponderTriageDecisionMixin as _ResponderTriageDecisionMixin
from .responder_triage_routes import ResponderTriageRouteMixin as _ResponderTriageRouteMixin

class SupportResponder(_ResponderCatalogMixin, _ResponderStaffChatMixin, _ResponderTriageMixin, _ResponderTriageDecisionMixin, _ResponderTriageRouteMixin, _ResponderDecisionMixin, _ResponderTier2Mixin, _ResponderCommitMixin, _ResponderLearnedMixin):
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
