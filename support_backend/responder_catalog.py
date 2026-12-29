from __future__ import annotations

from .assets_migration import resolve_active_presets_dirs
from .filter_rules import FilterRuleCatalog
from .learned_rules import LearnedRuleMatcher
from .model_config import SLOT_TIER1_DECISION
from .policies import PolicyCatalog
from .presets import PresetCatalog
from .prompts import PromptCatalog
from .templates import TemplateCatalog

class ResponderCatalogMixin:
    """ResponderCatalog responsibilities for SupportResponder."""

    @property
    def has_decision_router(self) -> bool:
        return self.decision_client is not None or (
            self.model_router is not None and self.model_router.is_slot_ready(SLOT_TIER1_DECISION)
        )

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
