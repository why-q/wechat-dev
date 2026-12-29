"""Dynamic Markdown filter rules engine: parser, ReDoS validator, immutable catalog, CRUD, and live tester."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
from re import _parser as _regex_parser
from typing import Any

from .filters import (
    _BIGRAM_DOMAIN_STOPWORDS,
    _GENERIC_FOLLOW_UP_OPENERS,
    _GREETING_EXACT_TOKENS,
    _INVALID_EXACT_TOKENS,
    _READER_ACK_CLOSE_RE,
    _STRONG_FOLLOW_UP_MARKERS,
    _normalize_for_match,
    classify_message,
    is_reader_closing_ack,
)
from .shared import FRONTMATTER_RE, atomic_write_text

from ._filter_rule_data import (
    FilterLoadError,
    FilterRuleDocument,
    FilterRuleValidation,
    MAX_FILTER_FILE_BYTES,
    MAX_FILTER_PATTERN_LEN,
    SameCaseRuleConfig,
    VALID_FILTER_CATEGORIES,
    _CompiledFilterRule,
    _DEFAULT_REASON_BY_CATEGORY,
    _GroupScanFrame,
    _KNOWN_FRONTMATTER_KEYS,
    _NESTED_OUTER_BOUNDED_LIMIT,
    _QUANTIFIER_BRACE_RE,
    _RULE_ID_RE,
)
from ._filter_rule_regex import (
    _has_excessive_alternation,
    _scan_regex_safety,
    _validate_repeated_alternation,
    validate_filter_regex,
)
from ._filter_rule_markdown import (
    REQUIRED_SYSTEM_FILTER_RULE_IDS,
    _BUILTIN_FILTER_DOCUMENTS,
    _canonical_default_documents,
    _coerce_bool,
    _coerce_int,
    _coerce_str_list,
    _fallback_parse_yaml_mapping,
    _normalize_exact_token,
    _parse_filter_frontmatter,
    _strip_yaml_scalar,
    render_filter_rule_markdown,
    validate_filter_rule_markdown,
)

try:
    import yaml as _yaml
except ModuleNotFoundError:  # pragma: no cover - fallback when PyYAML is unavailable
    _yaml = None


def _compile_patterns(
    patterns: Sequence[str],
    *,
    flags: int,
    label: str,
) -> tuple[tuple[re.Pattern[str], ...], str | None]:
    compiled: list[re.Pattern[str]] = []
    for idx, pat in enumerate(patterns):
        ok, err = validate_filter_regex(pat)
        if not ok:
            return (), f"{label}[{idx}]:{err}"
        try:
            compiled.append(re.compile(pat, flags))
        except re.error as exc:
            return (), f"{label}[{idx}]:invalid_regex:{exc}"
    return tuple(compiled), None


def _dedupe_preserve_order(items: Iterable[str]) -> tuple[str, ...]:
    seen: set[str] = set()
    ordered: list[str] = []
    for item in items:
        if item and item not in seen:
            seen.add(item)
            ordered.append(item)
    return tuple(ordered)


class FilterRuleCatalog:
    """Immutable, thread-safe compiled filter rules catalog."""

    def __init__(
        self,
        rules: Sequence[FilterRuleDocument],
        *,
        load_errors: Sequence[FilterLoadError] = (),
    ) -> None:
        sorted_rules = sorted(rules, key=lambda doc: (doc.priority, doc.rule_id))
        deduped_rules: list[FilterRuleDocument] = []
        by_id: dict[str, FilterRuleDocument] = {}
        errors: list[FilterLoadError] = list(load_errors)
        compiled_by_category: dict[str, list[_CompiledFilterRule]] = {cat: [] for cat in VALID_FILTER_CATEGORIES}

        for doc in sorted_rules:
            if doc.rule_id in by_id:
                fname = doc.source_path.name if doc.source_path is not None else f"{doc.rule_id}.md"
                errors.append(FilterLoadError(filename=fname, error=f"duplicate_rule_id:{doc.rule_id}"))
                continue
            by_id[doc.rule_id] = doc
            deduped_rules.append(doc)

            if not doc.enabled or doc.category not in VALID_FILTER_CATEGORIES:
                continue

            flags = re.IGNORECASE if doc.case_insensitive else 0
            pat_res, err = _compile_patterns(doc.patterns, flags=flags, label="patterns")
            if err is None:
                exc_res, err = _compile_patterns(doc.exclude_patterns, flags=flags, label="exclude_patterns")
            else:
                exc_res = ()
            if err is None:
                ovr_res, err = _compile_patterns(doc.override_patterns, flags=flags, label="override_patterns")
            else:
                ovr_res = ()
            if err is None:
                nt_res, err = _compile_patterns(doc.new_topic_patterns, flags=flags, label="new_topic_patterns")
            else:
                nt_res = ()
            if err is not None:
                fname = doc.source_path.name if doc.source_path is not None else f"{doc.rule_id}.md"
                errors.append(FilterLoadError(filename=fname, error=err))
                continue

            norm_exact = frozenset(_normalize_exact_token(tok) for tok in doc.exact_tokens if tok.strip())
            compiled_by_category[doc.category].append(
                _CompiledFilterRule(
                    doc=doc,
                    exact_tokens=norm_exact,
                    pattern_regexes=pat_res,
                    exclude_regexes=exc_res,
                    override_regexes=ovr_res,
                    new_topic_regexes=nt_res,
                )
            )

        self._rules: tuple[FilterRuleDocument, ...] = tuple(deduped_rules)
        self._by_id: dict[str, FilterRuleDocument] = by_id
        self._load_errors: tuple[FilterLoadError, ...] = tuple(errors)
        self._compiled: dict[str, tuple[_CompiledFilterRule, ...]] = {
            cat: tuple(items) for cat, items in compiled_by_category.items()
        }

        greeting_tokens: set[str] = set()
        for rule in self._compiled["greeting"]:
            greeting_tokens.update(rule.exact_tokens)
        self._greeting_exact_tokens: frozenset[str] = frozenset(greeting_tokens)

        invalid_tokens: set[str] = set()
        for rule in self._compiled["invalid"]:
            invalid_tokens.update(rule.exact_tokens)
        self._invalid_exact_tokens: frozenset[str] = frozenset(invalid_tokens)

        strong_markers: list[str] = []
        generic_openers: list[str] = []
        new_topic_regexes: list[re.Pattern[str]] = []
        bigram_stopwords: list[str] = []
        for rule in self._compiled["same_case_fallback"]:
            strong_markers.extend(rule.doc.strong_markers)
            generic_openers.extend(rule.doc.generic_openers)
            new_topic_regexes.extend(rule.new_topic_regexes)
            bigram_stopwords.extend(rule.doc.bigram_stopwords)

        deduped_stopwords = _dedupe_preserve_order(word.lower() for word in bigram_stopwords if word.strip())
        stopword_re = (
            re.compile("|".join(re.escape(w) for w in sorted(deduped_stopwords, key=len, reverse=True)))
            if deduped_stopwords
            else None
        )
        self._same_case_config = SameCaseRuleConfig(
            strong_markers=_dedupe_preserve_order(strong_markers),
            generic_openers=_dedupe_preserve_order(generic_openers),
            new_topic_regexes=tuple(new_topic_regexes),
            bigram_stopword_re=stopword_re,
        )

    @classmethod
    def default(cls) -> "FilterRuleCatalog":
        """Build the canonical default catalog in memory without reading disk."""
        return cls(_BUILTIN_FILTER_DOCUMENTS)

    @classmethod
    def from_dir(cls, filters_dir: Path | None) -> "FilterRuleCatalog":
        """Load valid rules and use in-memory defaults for unavailable built-in rules."""
        if filters_dir is None:
            return cls.default()
        dir_path = Path(filters_dir)
        if not dir_path.is_dir():
            if dir_path.exists():
                return cls(_BUILTIN_FILTER_DOCUMENTS, load_errors=(FilterLoadError(
                    filename=dir_path.name,
                    error="过滤规则路径不是有效目录，已使用默认规则",
                ),))
            return cls.default()

        docs: list[FilterRuleDocument] = []
        load_errors: dict[str, str] = {}
        seen_ids: set[str] = set()

        for md_path in sorted(dir_path.glob("*.md")):
            if not md_path.is_file():
                continue
            try:
                size = md_path.stat().st_size
            except OSError as exc:
                load_errors[md_path.name] = f"stat_failed:{exc}"
                continue
            if size > MAX_FILTER_FILE_BYTES:
                load_errors[md_path.name] = f"file_too_large:{size}>{MAX_FILTER_FILE_BYTES}"
                continue
            try:
                raw = md_path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                load_errors[md_path.name] = f"read_failed:{exc}"
                continue

            validation = validate_filter_rule_markdown(
                raw,
                allow_overwrite=True,
                source_path=md_path,
            )
            if not validation.ok or validation.document is None:
                load_errors[md_path.name] = "; ".join(validation.errors) or "invalid_filter_rule"
                continue
            if validation.rule_id in seen_ids:
                load_errors[md_path.name] = f"duplicate_rule_id:{validation.rule_id}"
                continue
            seen_ids.add(validation.rule_id)
            docs.append(validation.document)

        for doc in _BUILTIN_FILTER_DOCUMENTS:
            if doc.rule_id not in seen_ids:
                docs.append(doc)
                filename = f"{doc.rule_id}.md"
                reason = load_errors.get(filename, "缺少内置规则")
                load_errors[filename] = f"{reason}；已使用默认规则"

        return cls(docs, load_errors=[
            FilterLoadError(filename=filename, error=error) for filename, error in load_errors.items()
        ])

    @property
    def rules(self) -> tuple[FilterRuleDocument, ...]:
        return self._rules

    @property
    def load_errors(self) -> tuple[FilterLoadError, ...]:
        return self._load_errors

    @property
    def greeting_exact_tokens(self) -> frozenset[str]:
        return self._greeting_exact_tokens

    @property
    def invalid_exact_tokens(self) -> frozenset[str]:
        return self._invalid_exact_tokens

    def get(self, rule_id: str) -> FilterRuleDocument | None:
        return self._by_id.get(str(rule_id).strip())

    def with_draft_override(self, doc: FilterRuleDocument) -> "FilterRuleCatalog":
        """Return a new catalog with `doc` added or replacing the same `rule_id`."""
        merged = [existing for existing in self._rules if existing.rule_id != doc.rule_id]
        merged.append(doc)
        return FilterRuleCatalog(merged, load_errors=self._load_errors)

    @staticmethod
    def _matches_regex_rule(
        rule: _CompiledFilterRule,
        text: str,
        *,
        core_token: str = "",
        normalized_phrase: str = "",
    ) -> bool:
        if rule.override_regexes and any(rx.search(text) for rx in rule.override_regexes):
            return True

        exact_hit = bool(
            rule.exact_tokens
            and (
                (core_token and core_token in rule.exact_tokens)
                or (normalized_phrase and normalized_phrase in rule.exact_tokens)
                or (not core_token and not normalized_phrase and text.casefold() in rule.exact_tokens)
            )
        )
        pattern_hit = bool(rule.pattern_regexes and any(rx.search(text) for rx in rule.pattern_regexes))
        if not (exact_hit or pattern_hit):
            return False
        if rule.exclude_regexes and any(rx.search(text) for rx in rule.exclude_regexes):
            return False
        return True

    def match_wechat_placeholder(self, normalized_text: str) -> tuple[bool, str]:
        if not normalized_text:
            return False, ""
        for rule in self._compiled["wechat_placeholder"]:
            if self._matches_regex_rule(rule, normalized_text):
                return True, rule.doc.reason or "wechat_unsupported_placeholder"
        return False, ""

    def match_greeting(
        self,
        core_token: str,
        normalized_phrase: str,
        normalized_text: str,
    ) -> tuple[bool, str]:
        for rule in self._compiled["greeting"]:
            if self._matches_regex_rule(
                rule,
                normalized_text,
                core_token=core_token,
                normalized_phrase=normalized_phrase,
            ):
                return True, rule.doc.reason or "reader_greeting"
        return False, ""

    def match_invalid(
        self,
        core_token: str,
        normalized_phrase: str,
        normalized_text: str,
    ) -> tuple[bool, str]:
        for rule in self._compiled["invalid"]:
            if self._matches_regex_rule(
                rule,
                normalized_text,
                core_token=core_token,
                normalized_phrase=normalized_phrase,
            ):
                return True, rule.doc.reason or "noise_or_greeting"
        return False, ""

    def match_closing_ack(self, without_emoji: str) -> bool:
        text = _normalize_for_match(without_emoji or "")
        if not text:
            return False
        for rule in self._compiled["closing_ack"]:
            if rule.doc.max_length > 0 and len(text) > rule.doc.max_length:
                continue
            if rule.doc.reject_question_mark and ("?" in text or "？" in text):
                continue
            if self._matches_regex_rule(rule, text):
                return True
        return False

    def match_emergency(self, normalized_text: str) -> tuple[bool, str]:
        if not normalized_text:
            return False, ""
        for rule in self._compiled["emergency"]:
            if self._matches_regex_rule(rule, normalized_text):
                return True, rule.doc.reason or "emergency_rule"
        return False, ""

    def match_feedback(self, normalized_text: str) -> tuple[bool, str]:
        if not normalized_text:
            return False, ""
        for rule in self._compiled["feedback"]:
            if self._matches_regex_rule(rule, normalized_text):
                return True, rule.doc.reason or "reader_suggestion"
        return False, ""

    def same_case_config(self) -> SameCaseRuleConfig:
        return self._same_case_config


def _collect_existing_rule_ids_and_paths(filters_dir: Path) -> tuple[set[str], dict[str, list[Path]]]:
    ids: set[str] = set()
    paths_by_id: dict[str, list[Path]] = {}
    if not filters_dir.is_dir():
        return ids, paths_by_id
    for md_path in sorted(filters_dir.glob("*.md")):
        if not md_path.is_file():
            continue
        try:
            if md_path.stat().st_size > MAX_FILTER_FILE_BYTES:
                continue
            raw = md_path.read_text(encoding="utf-8")
            meta, _, err = _parse_filter_frontmatter(raw)
        except (OSError, UnicodeDecodeError):
            continue
        if err is not None:
            continue
        raw_id = meta.get("id")
        if raw_id is None:
            raw_id = meta.get("rule_id")
        if isinstance(raw_id, str) and raw_id.strip():
            clean_id = raw_id.strip()
            ids.add(clean_id)
            paths_by_id.setdefault(clean_id, []).append(md_path)
    return ids, paths_by_id


def _snapshot_filter_rule_files(filters_dir: Path, rule_id: str, target_path: Path) -> dict[Path, str]:
    snapshot: dict[Path, str] = {}
    _, paths_by_id = _collect_existing_rule_ids_and_paths(filters_dir)
    candidates = list(paths_by_id.get(rule_id, ()))
    if target_path.is_file() and all(p.resolve() != target_path.resolve() for p in candidates):
        candidates.append(target_path)
    for path in candidates:
        try:
            snapshot[path] = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
    return snapshot


def _restore_filter_rule_files(
    snapshot: Mapping[Path, str],
    written_path: Path | None,
    *,
    file_mode: int = 0o600,
    dir_mode: int = 0o700,
) -> None:
    snapshot_resolved = {p.resolve() for p in snapshot}
    if written_path is not None and written_path.resolve() not in snapshot_resolved:
        written_path.unlink(missing_ok=True)
    for path, content in snapshot.items():
        atomic_write_text(path, content, mode=file_mode, dir_mode=dir_mode)


def save_filter_rule_markdown(
    filters_dir: Path,
    raw_markdown: str,
    *,
    expected_rule_id: str | None = None,
    allow_overwrite: bool = False,
    regression_check_fn: Callable[[FilterRuleCatalog], Sequence[dict[str, Any]]] | None = None,
    file_mode: int = 0o600,
    dir_mode: int = 0o700,
) -> tuple[bool, FilterRuleValidation, Path | None]:
    """Validate, optionally regression-gate, and atomically save `<rule_id>.md` with rollback safety."""
    dir_path = Path(filters_dir)
    existing_ids, paths_by_id = _collect_existing_rule_ids_and_paths(dir_path)
    existing_ids.update(REQUIRED_SYSTEM_FILTER_RULE_IDS)

    validation = validate_filter_rule_markdown(
        raw_markdown,
        expected_rule_id=expected_rule_id,
        existing_ids=existing_ids,
        allow_overwrite=allow_overwrite,
    )
    if not validation.ok or validation.document is None:
        return False, validation, None

    if regression_check_fn is not None:
        preview_catalog = FilterRuleCatalog.from_dir(dir_path).with_draft_override(validation.document)
        raw_failures = regression_check_fn(preview_catalog) or ()
        failures = tuple(dict(item) if isinstance(item, Mapping) else {"detail": str(item)} for item in raw_failures)
        if failures:
            fail_errors = tuple(
                f"regression_failed:{item.get('case_id') or item.get('question') or idx}:"
                f"{item.get('reason') or item.get('detail') or 'mismatch'}"
                for idx, item in enumerate(failures, start=1)
            )
            blocked = FilterRuleValidation(
                ok=False,
                rule_id=validation.rule_id,
                title=validation.title,
                category=validation.category,
                reason=validation.reason,
                priority=validation.priority,
                enabled=validation.enabled,
                document=validation.document,
                errors=validation.errors + fail_errors,
                warnings=validation.warnings,
                regression_failures=failures,
            )
            return False, blocked, None

    existed = dir_path.exists()
    dir_path.mkdir(mode=dir_mode, parents=True, exist_ok=True)
    if not existed:
        try:
            os.chmod(dir_path, dir_mode)
        except OSError:
            pass

    target_path = dir_path / f"{validation.rule_id}.md"
    snapshot = _snapshot_filter_rule_files(dir_path, validation.rule_id, target_path)
    content = raw_markdown if raw_markdown.endswith("\n") else f"{raw_markdown}\n"

    try:
        atomic_write_text(target_path, content, mode=file_mode, dir_mode=dir_mode)
        verified = validate_filter_rule_markdown(
            target_path.read_text(encoding="utf-8"),
            expected_rule_id=validation.rule_id,
            allow_overwrite=True,
            source_path=target_path,
        )
        if not verified.ok or verified.document is None:
            raise ValueError(f"Written filter rule failed sanity check: {'; '.join(verified.errors)}")
    except Exception:
        _restore_filter_rule_files(snapshot, target_path, file_mode=file_mode, dir_mode=dir_mode)
        raise

    target_resolved = target_path.resolve()
    for stale_path in paths_by_id.get(validation.rule_id, ()):
        if stale_path.resolve() != target_resolved:
            stale_path.unlink(missing_ok=True)

    return True, verified, target_path


def delete_filter_rule_file(filters_dir: Path, rule_id: str) -> bool:
    """Delete a custom rule's Markdown file(s), preserving built-in rules."""
    clean_id = str(rule_id or "").strip()
    if clean_id in REQUIRED_SYSTEM_FILTER_RULE_IDS or not _RULE_ID_RE.match(clean_id):
        return False
    dir_path = Path(filters_dir)
    if not dir_path.is_dir():
        return False

    _, paths_by_id = _collect_existing_rule_ids_and_paths(dir_path)
    targets = paths_by_id.get(clean_id, [])
    direct = dir_path / f"{clean_id}.md"
    if direct.is_file() and not any(direct in paths for paths in paths_by_id.values()):
        targets.append(direct)

    deleted = False
    for path in targets:
        try:
            path.unlink()
            deleted = True
        except FileNotFoundError:
            continue
    return deleted


def toggle_filter_rule_enabled(
    filters_dir: Path,
    rule_id: str,
    *,
    regression_check_fn: Callable[[FilterRuleCatalog], Sequence[dict[str, Any]]] | None = None,
) -> tuple[bool, bool, str]:
    """Toggle `enabled` for `rule_id` in `filters_dir`, returning `(ok, new_enabled, error_msg)`."""
    clean_id = str(rule_id or "").strip()
    if not _RULE_ID_RE.match(clean_id):
        return False, False, "invalid_rule_id"
    dir_path = Path(filters_dir)
    if not dir_path.is_dir():
        return False, False, f"rule_not_found:{clean_id}"

    catalog = FilterRuleCatalog.from_dir(dir_path)
    existing = catalog.get(clean_id)
    if existing is None:
        return False, False, f"rule_not_found:{clean_id}"

    new_enabled = not existing.enabled
    rendered = render_filter_rule_markdown(existing, enabled=new_enabled)
    ok, validation, _ = save_filter_rule_markdown(
        dir_path,
        rendered,
        expected_rule_id=clean_id,
        allow_overwrite=True,
        regression_check_fn=regression_check_fn,
    )
    if ok:
        return True, new_enabled, ""
    return False, existing.enabled, "; ".join(validation.errors) or "save_failed"


def reset_filter_rule_to_default(
    filters_dir: Path,
    seed_filters_dir: Path,
    rule_id: str,
) -> Path | None:
    """Restore a single filter rule from `seed_filters_dir` into `filters_dir`."""
    clean_id = str(rule_id or "").strip()
    if not _RULE_ID_RE.match(clean_id):
        return None
    seed_dir = Path(seed_filters_dir)
    if not seed_dir.is_dir():
        return None

    seed_path = seed_dir / f"{clean_id}.md"
    if not seed_path.is_file():
        _, seed_paths_by_id = _collect_existing_rule_ids_and_paths(seed_dir)
        matched = seed_paths_by_id.get(clean_id, ())
        if not matched:
            return None
        seed_path = matched[0]

    try:
        raw = seed_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    ok, _, written_path = save_filter_rule_markdown(
        Path(filters_dir),
        raw,
        expected_rule_id=clean_id,
        allow_overwrite=True,
    )
    return written_path if ok else None


def test_filter_message(
    text: str,
    *,
    catalog: FilterRuleCatalog,
    draft_markdown: str = "",
    msg_type: str = "text",
    event: str = "",
    gray_enroll_keyword: str = "",
    extra_greeting_tokens: frozenset[str] = frozenset(),
    extra_invalid_tokens: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    """Run live classification + closing-ack preview with an optional unsaved Markdown draft."""
    effective_catalog = catalog
    draft_applied = False

    if draft_markdown and draft_markdown.strip():
        validation = validate_filter_rule_markdown(draft_markdown, allow_overwrite=True)
        if not validation.ok or validation.document is None:
            return {
                "ok": False,
                "category": "",
                "reason": "",
                "normalized_text": "",
                "is_closing_ack": False,
                "draft_applied": False,
                "validation_errors": list(validation.errors),
            }
        effective_catalog = catalog.with_draft_override(validation.document)
        draft_applied = True

    decision = classify_message(
        msg_type=msg_type,
        content=text,
        event=event,
        gray_enroll_keyword=gray_enroll_keyword,
        extra_greeting_tokens=extra_greeting_tokens,
        extra_invalid_tokens=extra_invalid_tokens,
        rule_catalog=effective_catalog,
    )
    closing_ack = (
        is_reader_closing_ack(text, rule_catalog=effective_catalog)
        if msg_type.strip().lower() == "text"
        else False
    )
    return {
        "ok": True,
        "category": decision.category,
        "reason": decision.reason,
        "normalized_text": decision.normalized_text,
        "is_closing_ack": closing_ack,
        "draft_applied": draft_applied,
        "validation_errors": [],
    }
