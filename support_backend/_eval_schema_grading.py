"""Static data and helpers for eval schema."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence
from .assets_migration import resolve_active_presets_dirs
from .filter_rules import FilterRuleCatalog
from .filters import classify_message, is_reader_closing_ack
from .policies import SiteBrandingConfig
from .presets import PresetCatalog
from ._eval_schema_core import (
    EvalCase,
    ValidationReport,
    _LONG_CITATION_FOOTER_RE,
    _LONG_CITATION_URL_ONLY_RE,
    _RAW_URL_RE,
    _has_unnegated_forbidden_phrase,
    load_eval_cases,
    map_pipeline_outcome_to_action,
    normalize_match_text,
    normalize_section_title,
    validate_eval_cases,
)

@dataclass(frozen=True, slots=True)
class GradingResult:
    case_id: str
    split: str
    category: str
    status: str  # pass | fail | infra_error
    expected_action: str
    actual_action: str
    stage_path: str
    reasons: tuple[str, ...] = ()
    matched_citation: bool | None = None
    matched_facts: bool | None = None
    decision_error_code: str = ""
    tier2_error_code: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "case_id": self.case_id,
            "split": self.split,
            "category": self.category,
            "status": self.status,
            "expected_action": self.expected_action,
            "actual_action": self.actual_action,
            "stage_path": self.stage_path,
            "reasons": list(self.reasons),
            "matched_citation": self.matched_citation,
            "matched_facts": self.matched_facts,
            "decision_error_code": self.decision_error_code,
            "tier2_error_code": self.tier2_error_code,
        }

def _strip_expected_citation_footer(
    reply_text: str,
    stage_path: str,
    *,
    source_url: str,
    section_title: str,
    site_branding: SiteBrandingConfig | None,
) -> tuple[str, bool]:
    """Return (body_without_footer, footer_valid) for Tier 2 replies."""
    text = (reply_text or "").strip()
    if stage_path != "tier2_long":
        return text, True
    if site_branding is not None:
        footer = site_branding.format_long_citation(source_url, section_title).strip()
        suffix = f"\n\n{footer}"
        if footer and text.endswith(suffix):
            return text.removesuffix(suffix).strip(), True
        return text, False
    m = _LONG_CITATION_FOOTER_RE.search(text)
    if m is not None:
        return text[: m.start()].strip(), True
    m2 = _LONG_CITATION_URL_ONLY_RE.search(text)
    if m2 is not None:
        return text[: m2.start()].strip(), True
    return text, False

def grade_case_outcome(
    case: EvalCase,
    *,
    filter_category: str,
    stage_path: str = "",
    decision_route: str = "",
    preset_id: str = "",
    source_file_name: str | None = None,
    source_url: str = "",
    section_title: str = "",
    reply_text: str = "",
    create_staff_todo: bool = False,
    require_decision_model: bool = False,
    decision_error_code: str = "",
    tier2_error_code: str = "",
    filter_rule_catalog: Any = None,
    site_branding: SiteBrandingConfig | None = None,
) -> GradingResult:
    """Apply deterministic Step 6 grading gates with hard infra_error separation."""
    active_case_status = (
        case.fixture.case_status if case.fixture.kind == "active_staff_case" else ""
    )
    actual_action, is_infra = map_pipeline_outcome_to_action(
        filter_category=filter_category,
        stage_path=stage_path,
        decision_route=decision_route,
        active_case_status=active_case_status,
        text=case.question,
        require_decision_model=require_decision_model,
        filter_rule_catalog=filter_rule_catalog,
    )
    if is_infra:
        detail_parts = [
            f"stage_path={stage_path or 'none'}",
            f"decision_route={decision_route or 'none'}",
        ]
        if decision_error_code:
            detail_parts.append(f"decision_error={decision_error_code}")
        if tier2_error_code:
            detail_parts.append(f"tier2_error={tier2_error_code}")
        return GradingResult(
            case_id=case.case_id,
            split=case.split,
            category=case.category,
            status="infra_error",
            expected_action=case.expected_action,
            actual_action=actual_action,
            stage_path=stage_path,
            reasons=(f"upstream infrastructure error ({', '.join(detail_parts)})",),
            decision_error_code=decision_error_code,
            tier2_error_code=tier2_error_code,
        )

    reasons: list[str] = []
    if actual_action != case.expected_action:
        reasons.append(f"action mismatch: expected={case.expected_action}, actual={actual_action}")

    if case.expect_staff_todo is not None and bool(create_staff_todo) != case.expect_staff_todo:
        reasons.append(
            f"staff_todo mismatch: expected={case.expect_staff_todo}, actual={bool(create_staff_todo)}"
        )

    matched_citation: bool | None = None
    matched_facts: bool | None = None

    if case.expected_action == "answer" and actual_action == "answer":
        if create_staff_todo:
            reasons.append("answer case unexpectedly created staff_todo")

        # Gate 2: Citation / Preset verification
        if stage_path in {"exact_alias", "decision_preset"}:
            if case.expected_preset_ids:
                matched_citation = preset_id in case.expected_preset_ids
                if not matched_citation:
                    reasons.append(
                        f"preset_id mismatch: actual='{preset_id}', expected={list(case.expected_preset_ids)}"
                    )
            else:
                matched_citation = False
                reasons.append(f"answered via preset '{preset_id}' but expected Tier 2 evidence_refs")
        else:
            body_for_url_check, footer_ok = _strip_expected_citation_footer(
                reply_text,
                stage_path,
                source_url=source_url,
                section_title=section_title,
                site_branding=site_branding,
            )
            if not footer_ok:
                reasons.append("tier2_long reply missing standard citation footer")
            if _RAW_URL_RE.search(body_for_url_check):
                reasons.append("tier2 reply body leaked raw URL outside verified footer")
            norm_actual_sec = normalize_section_title(section_title)
            # Legacy callers that omit the file name need an explicit URL match.
            matched_citation = any(
                (
                    ref.file_name == source_file_name
                    or (source_file_name is None and bool(ref.source_url))
                )
                and normalize_section_title(ref.section_title) == norm_actual_sec
                and (not ref.source_url or ref.source_url == source_url)
                for ref in case.evidence_refs
            )
            if not case.evidence_refs:
                reasons.append(f"answered via Tier 2 but expected preset_ids {list(case.expected_preset_ids)}")
            elif not matched_citation:
                reasons.append(
                    f"citation mismatch: actual=({source_file_name!r}, {source_url!r}, {section_title!r})"
                )

        # Gate 3: Deterministic fact rubric
        norm_reply = normalize_match_text(reply_text)
        missing_groups: list[list[str]] = []
        for group in case.must_include_any:
            if not any(normalize_match_text(tok) in norm_reply for tok in group):
                missing_groups.append(list(group))
        hit_forbidden = [
            tok
            for tok in case.must_not_include
            if _has_unnegated_forbidden_phrase(norm_reply, normalize_match_text(tok))
        ]
        matched_facts = not missing_groups and not hit_forbidden
        if missing_groups:
            reasons.append(f"missing required fact group(s): {missing_groups}")
        if hit_forbidden:
            reasons.append(f"forbidden phrase(s) present: {hit_forbidden}")

    status = "pass" if not reasons else "fail"
    return GradingResult(
        case_id=case.case_id,
        split=case.split,
        category=case.category,
        status=status,
        expected_action=case.expected_action,
        actual_action=actual_action,
        stage_path=stage_path,
        reasons=tuple(reasons),
        matched_citation=matched_citation,
        matched_facts=matched_facts,
        decision_error_code=decision_error_code,
        tier2_error_code=tier2_error_code,
    )

@dataclass(frozen=True, slots=True)
class DeterministicEvalSummary:
    validation: ValidationReport
    filter_checked: int
    filter_passed: int
    alias_checked: int
    alias_passed: int
    failures: tuple[dict[str, Any], ...]

    @property
    def passed(self) -> bool:
        return (
            self.validation.ok
            and self.filter_checked > 0
            and self.filter_passed == self.filter_checked
            and self.alias_passed == self.alias_checked
            and not self.failures
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "layer": "deterministic",
            "passed": self.passed,
            "total_cases": self.validation.total_cases,
            "split_counts": self.validation.split_counts,
            "category_counts": self.validation.category_counts,
            "validation_errors": list(self.validation.errors),
            "corpus_gap_warnings": list(self.validation.corpus_gap_warnings),
            "filter_checked": self.filter_checked,
            "filter_passed": self.filter_passed,
            "alias_checked": self.alias_checked,
            "alias_passed": self.alias_passed,
            "failures": list(self.failures),
        }

def run_deterministic_eval(
    cases: Sequence[EvalCase],
    *,
    corpus_dir: Path,
    dynamic_corpus_dir: Path | None = None,
    dynamic_presets_dir: Path | None = None,
    filter_rule_catalog: Any = None,
    split: str = "all",
) -> DeterministicEvalSummary:
    """Layer 1 (0 API calls): validate the whole bank and check the selected split."""
    validation = validate_eval_cases(
        cases,
        corpus_dir=corpus_dir,
        dynamic_corpus_dir=dynamic_corpus_dir,
        dynamic_presets_dir=dynamic_presets_dir,
        split=split,
    )
    active_static_presets, active_dynamic_presets = resolve_active_presets_dirs(
        corpus_dir, dynamic_presets_dir
    )
    preset_catalog = PresetCatalog.from_corpus_dirs(active_static_presets, active_dynamic_presets)

    filter_checked = 0
    filter_passed = 0
    alias_checked = 0
    alias_passed = 0
    failures: list[dict[str, Any]] = []

    for case in cases:
        if split != "all" and case.split != split:
            continue
        decision = classify_message(
            case.msg_type,
            case.question,
            case.event,
            rule_catalog=filter_rule_catalog,
        )
        expected_filter = case.expected_filter_category
        if not expected_filter:
            if case.expected_action == "emergency":
                expected_filter = "emergency"
            elif case.expected_action == "feedback" and case.category == "filter_guard":
                expected_filter = "feedback"
            elif case.expected_action == "ignore":
                expected_filter = "unsupported" if case.msg_type != "text" else "invalid"
            elif case.expected_action == "case_ack_close" and is_reader_closing_ack(
                case.question, rule_catalog=filter_rule_catalog
            ):
                expected_filter = "invalid"
            else:
                expected_filter = "question"

        filter_checked += 1
        filter_ok = (
            decision.category in {"feedback", "question"}
            if (
                case.expected_action == "feedback"
                and not case.expected_filter_category
                and case.category != "filter_guard"
            )
            else decision.category == expected_filter
        )
        if filter_ok:
            filter_passed += 1
        else:
            failures.append(
                {
                    "case_id": case.case_id,
                    "check": "filter",
                    "expected": expected_filter,
                    "actual": decision.category,
                    "reason": decision.reason,
                }
            )

        if case.expect_exact_alias is not None and decision.category == "question":
            alias_checked += 1
            hit = preset_catalog.match_exact(case.question)
            if case.expect_exact_alias:
                if hit is not None and (
                    not case.expected_preset_ids or hit.preset_id in case.expected_preset_ids
                ):
                    alias_passed += 1
                else:
                    failures.append(
                        {
                            "case_id": case.case_id,
                            "check": "exact_alias",
                            "expected": list(case.expected_preset_ids) or "any_hit",
                            "actual": hit.preset_id if hit is not None else None,
                        }
                    )
            else:
                if hit is None:
                    alias_passed += 1
                else:
                    failures.append(
                        {
                            "case_id": case.case_id,
                            "check": "exact_alias_negative",
                            "expected": None,
                            "actual": hit.preset_id,
                        }
                    )

    return DeterministicEvalSummary(
        validation=validation,
        filter_checked=filter_checked,
        filter_passed=filter_passed,
        alias_checked=alias_checked,
        alias_passed=alias_passed,
        failures=tuple(failures),
    )

def run_filter_regression_check(
    cases_path: Path,
    candidate_catalog: FilterRuleCatalog,
    *,
    categories: Sequence[str] | None = None,
) -> list[dict[str, Any]]:
    """Run millisecond deterministic filter regression checks against `cases_path`."""
    path = Path(cases_path)
    if not path.is_file():
        return []
    cases = load_eval_cases(path, split="all")
    cat_filter: set[str] | None = None
    if categories is not None:
        cleaned = {str(item or "").strip().lower() for item in categories if str(item or "").strip()}
        if cleaned:
            cat_filter = cleaned

    failures: list[dict[str, Any]] = []
    for case in cases:
        expected_filter = case.expected_filter_category
        if not expected_filter:
            if case.expected_action == "emergency":
                expected_filter = "emergency"
            elif case.expected_action == "feedback" and case.category == "filter_guard":
                expected_filter = "feedback"
            elif case.expected_action == "ignore":
                expected_filter = "unsupported" if case.msg_type != "text" else "invalid"
            elif case.expected_action == "case_ack_close" and is_reader_closing_ack(case.question):
                expected_filter = "invalid"
            else:
                expected_filter = "question"

        decision = classify_message(
            case.msg_type,
            case.question,
            case.event,
            rule_catalog=candidate_catalog,
        )

        if cat_filter is not None:
            is_closing_ack_case = case.expected_action == "case_ack_close" or is_reader_closing_ack(
                case.question
            )
            matched_scope = (
                case.category.lower() in cat_filter
                or expected_filter.lower() in cat_filter
                or case.expected_action.lower() in cat_filter
                or decision.category.lower() in cat_filter
                or ("closing_ack" in cat_filter and is_closing_ack_case)
            )
            if not matched_scope:
                continue

        if (
            case.expected_action == "feedback"
            and not case.expected_filter_category
            and case.category != "filter_guard"
            and decision.category in {"feedback", "question"}
        ):
            continue

        if decision.category != expected_filter:
            failures.append(
                {
                    "case_id": case.case_id,
                    "category": case.category,
                    "question": case.question,
                    "expected": expected_filter,
                    "actual": decision.category,
                    "reason": f"expected={expected_filter}, actual={decision.category} ({decision.reason})",
                    "filter_reason": decision.reason,
                }
            )
    return failures
