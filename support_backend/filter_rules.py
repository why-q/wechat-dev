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

try:
    import yaml as _yaml
except ModuleNotFoundError:  # pragma: no cover - fallback when PyYAML is unavailable
    _yaml = None

VALID_FILTER_CATEGORIES = frozenset(
    {
        "wechat_placeholder",
        "greeting",
        "invalid",
        "closing_ack",
        "emergency",
        "feedback",
        "same_case_fallback",
    }
)
MAX_FILTER_FILE_BYTES = 64 * 1024
MAX_FILTER_PATTERN_LEN = 1200

_RULE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,47}$")
_QUANTIFIER_BRACE_RE = re.compile(r"\{(\d+)(?:,(\d*))?\}")

_KNOWN_FRONTMATTER_KEYS = frozenset(
    {
        "id",
        "rule_id",
        "title",
        "category",
        "reason",
        "priority",
        "enabled",
        "exact_tokens",
        "patterns",
        "exclude_patterns",
        "override_patterns",
        "case_insensitive",
        "max_length",
        "reject_question_mark",
        "strong_markers",
        "generic_openers",
        "new_topic_patterns",
        "bigram_stopwords",
    }
)

_DEFAULT_REASON_BY_CATEGORY: dict[str, str] = {
    "wechat_placeholder": "wechat_unsupported_placeholder",
    "greeting": "reader_greeting",
    "invalid": "noise_or_greeting",
    "closing_ack": "reader_closing_ack",
    "emergency": "emergency_rule",
    "feedback": "reader_suggestion",
    "same_case_fallback": "fallback_matcher",
}

_NESTED_OUTER_BOUNDED_LIMIT = 4


@dataclass(frozen=True, slots=True)
class FilterRuleDocument:
    """Parsed and validated filter rule Markdown document."""

    rule_id: str
    title: str
    category: str
    reason: str
    priority: int = 50
    enabled: bool = True
    exact_tokens: tuple[str, ...] = ()
    patterns: tuple[str, ...] = ()
    exclude_patterns: tuple[str, ...] = ()
    override_patterns: tuple[str, ...] = ()
    case_insensitive: bool = False
    max_length: int = 0
    reject_question_mark: bool = True
    strong_markers: tuple[str, ...] = ()
    generic_openers: tuple[str, ...] = ()
    new_topic_patterns: tuple[str, ...] = ()
    bigram_stopwords: tuple[str, ...] = ()
    notes: str = ""
    source_path: Path | None = None
    raw_markdown: str = ""


@dataclass(frozen=True, slots=True)
class FilterLoadError:
    """Isolated load/parse error for one filter rule Markdown file."""

    filename: str
    error: str


@dataclass(frozen=True, slots=True)
class FilterRuleValidation:
    """Validation outcome for a filter rule Markdown document."""

    ok: bool
    rule_id: str
    title: str
    category: str
    reason: str
    priority: int
    enabled: bool
    document: FilterRuleDocument | None
    errors: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    regression_failures: tuple[dict[str, Any], ...] = ()


@dataclass(frozen=True, slots=True)
class SameCaseRuleConfig:
    """Merged compiled fallback configuration for `default_same_case_matcher`."""

    strong_markers: tuple[str, ...]
    generic_openers: tuple[str, ...]
    new_topic_regexes: tuple[re.Pattern[str], ...]
    bigram_stopword_re: re.Pattern[str] | None


@dataclass(slots=True)
class _GroupScanFrame:
    has_unbounded_quant: bool = False
    has_repeat_quant: bool = False


@dataclass(frozen=True, slots=True)
class _CompiledFilterRule:
    doc: FilterRuleDocument
    exact_tokens: frozenset[str]
    pattern_regexes: tuple[re.Pattern[str], ...]
    exclude_regexes: tuple[re.Pattern[str], ...]
    override_regexes: tuple[re.Pattern[str], ...]
    new_topic_regexes: tuple[re.Pattern[str], ...]


def _scan_regex_safety(pattern: str) -> tuple[bool, str]:
    """Token-aware scanner rejecting unguarded unbounded wildcards and nested ReDoS quantifiers."""
    length = len(pattern)
    i = 0
    stack: list[_GroupScanFrame] = []
    prev_kind = "none"  # none | dot | group | atom
    prev_group: _GroupScanFrame | None = None

    while i < length:
        ch = pattern[i]

        if ch == "\\":
            i += 2
            prev_kind = "atom"
            prev_group = None
            continue

        if ch == "[":
            i += 1
            if i < length and pattern[i] == "^":
                i += 1
            if i < length and pattern[i] == "]":
                i += 1
            while i < length:
                if pattern[i] == "\\":
                    i += 2
                    continue
                if pattern[i] == "]":
                    i += 1
                    break
                i += 1
            prev_kind = "atom"
            prev_group = None
            continue

        if ch == "(":
            frame = _GroupScanFrame()
            stack.append(frame)
            i += 1
            if i < length and pattern[i] == "?":
                i += 1
                if i < length and pattern[i] == "#":
                    # Inline comment (?#...)
                    while i < length and pattern[i] != ")":
                        if pattern[i] == "\\":
                            i += 2
                        else:
                            i += 1
                elif i < length and pattern[i] == "P":
                    i += 1
                    if i < length and pattern[i] == "<":
                        close_angle = pattern.find(">", i + 1)
                        if close_angle != -1:
                            i = close_angle + 1
                    elif i < length and pattern[i] == "=":
                        close_paren = pattern.find(")", i + 1)
                        if close_paren != -1:
                            i = close_paren
                elif i < length and pattern[i] == "<":
                    i += 1
                    if i < length and pattern[i] in "=!":
                        i += 1
                elif i < length and pattern[i] in ":=!>":
                    i += 1
                else:
                    # Inline flags like (?i) or (?i:...) or (?aiLmsux-imsx:...)
                    while i < length and pattern[i] not in ":)":
                        i += 1
                    if i < length and pattern[i] == ":":
                        i += 1
            prev_kind = "none"
            prev_group = None
            continue

        if ch == ")":
            frame = stack.pop() if stack else _GroupScanFrame()
            if stack:
                if frame.has_unbounded_quant:
                    stack[-1].has_unbounded_quant = True
                if frame.has_repeat_quant:
                    stack[-1].has_repeat_quant = True
            prev_kind = "group"
            prev_group = frame
            i += 1
            continue

        if ch == ".":
            prev_kind = "dot"
            prev_group = None
            i += 1
            continue

        min_rep = 0
        max_rep: int | None = None
        is_quantifier = False
        if ch in "*+?":
            is_quantifier = True
            if ch == "*":
                min_rep, max_rep = 0, None
            elif ch == "+":
                min_rep, max_rep = 1, None
            else:
                min_rep, max_rep = 0, 1
            i += 1
            if i < length and pattern[i] in "?+":
                i += 1
        elif ch == "{":
            brace_match = _QUANTIFIER_BRACE_RE.match(pattern, i)
            if brace_match is not None:
                is_quantifier = True
                min_rep = int(brace_match.group(1))
                max_group = brace_match.group(2)
                if max_group is None:
                    max_rep = min_rep
                elif max_group == "":
                    max_rep = None
                else:
                    max_rep = int(max_group)
                i = brace_match.end()
                if i < length and pattern[i] in "?+":
                    i += 1

        if is_quantifier:
            if prev_kind == "dot" and max_rep is None:
                return False, "unguarded_wildcard_forbidden"

            if prev_kind == "group" and prev_group is not None:
                if max_rep is None and prev_group.has_repeat_quant:
                    return False, "nested_quantifier_forbidden"
                if (
                    max_rep is not None
                    and max_rep > _NESTED_OUTER_BOUNDED_LIMIT
                    and prev_group.has_unbounded_quant
                ):
                    return False, "nested_quantifier_forbidden"

            if stack:
                if max_rep is None or max_rep > _NESTED_OUTER_BOUNDED_LIMIT:
                    stack[-1].has_unbounded_quant = True
                    stack[-1].has_repeat_quant = True
                elif max_rep != min_rep:
                    stack[-1].has_repeat_quant = True

            prev_kind = "none"
            prev_group = None
            continue

        prev_kind = "atom"
        prev_group = None
        i += 1

    return True, "ok"


def _has_excessive_alternation(nodes: _regex_parser.SubPattern, repeats: int = 1) -> bool:
    for op, arg in nodes:
        if op is _regex_parser.BRANCH:
            if repeats > _NESTED_OUTER_BOUNDED_LIMIT:
                return True
            for branch in arg[1]:
                if _has_excessive_alternation(branch, repeats):
                    return True
        elif op in (_regex_parser.MAX_REPEAT, _regex_parser.MIN_REPEAT, _regex_parser.POSSESSIVE_REPEAT):
            _, max_repeats, child = arg
            if max_repeats and _has_excessive_alternation(child, repeats * max_repeats):
                return True
        elif op in (_regex_parser.SUBPATTERN, _regex_parser.ASSERT, _regex_parser.ASSERT_NOT):
            if _has_excessive_alternation(arg[-1], repeats):
                return True
        elif op is _regex_parser.ATOMIC_GROUP:
            if _has_excessive_alternation(arg, repeats):
                return True
        elif op is _regex_parser.GROUPREF_EXISTS:
            for branch in arg[1:]:
                if branch is not None and _has_excessive_alternation(branch, repeats):
                    return True
    return False


def _validate_repeated_alternation(pattern: str) -> tuple[bool, str]:
    # Use the engine's parsed branches so escapes, character classes, and verbose flags are respected.
    if "|" in pattern and _has_excessive_alternation(_regex_parser.parse(pattern, 0)):
        return False, "repeated_alternation_forbidden"
    return True, "ok"


def validate_filter_regex(pattern: str) -> tuple[bool, str]:
    """Validate one filter regex pattern for syntax, length, and ReDoS safety."""
    if not isinstance(pattern, str):
        return False, "invalid_pattern_type"
    if "\n" in pattern or "\r" in pattern:
        return False, "multiline_pattern"
    if not pattern.strip():
        return False, "empty_pattern"
    if len(pattern) > MAX_FILTER_PATTERN_LEN:
        return False, "pattern_too_long"
    try:
        re.compile(pattern)
        ok, reason = _scan_regex_safety(pattern)
        return _validate_repeated_alternation(pattern) if ok else (ok, reason)
    except (re.error, OverflowError, RecursionError) as exc:
        return False, f"invalid_regex:{exc}"


def _strip_yaml_scalar(value: str) -> Any:
    stripped = value.strip()
    if len(stripped) >= 2 and stripped[0] == '"' and stripped[-1] == '"':
        try:
            decoded = json.loads(stripped)
            if isinstance(decoded, str):
                return decoded
        except ValueError:
            pass
        return stripped[1:-1]
    if len(stripped) >= 2 and stripped[0] == "'" and stripped[-1] == "'":
        return stripped[1:-1].replace("''", "'")
    lower = stripped.lower()
    if lower == "true":
        return True
    if lower == "false":
        return False
    if lower in {"null", "~"}:
        return None
    if re.fullmatch(r"-?\d+", stripped):
        return int(stripped)
    return stripped


def _fallback_parse_yaml_mapping(raw_yaml: str) -> tuple[dict[str, Any] | None, str | None]:
    """Minimal safe parser for flat frontmatter keys and indented dash lists."""
    parsed: dict[str, Any] = {}
    current_list_key: str | None = None
    for raw_line in raw_yaml.splitlines():
        if not raw_line.strip() or raw_line.lstrip().startswith("#"):
            continue
        if current_list_key is not None and re.match(r"^[ \t]*-\s+", raw_line):
            item = re.sub(r"^[ \t]*-\s+", "", raw_line)
            target = parsed.get(current_list_key)
            if isinstance(target, list):
                target.append(_strip_yaml_scalar(item))
            continue
        current_list_key = None
        if ":" not in raw_line:
            return None, f"invalid_yaml_line:{raw_line.strip()[:40]}"
        key, value = raw_line.split(":", 1)
        clean_key = key.strip()
        if not clean_key:
            return None, "invalid_yaml_empty_key"
        clean_val = value.strip()
        if not clean_val:
            parsed[clean_key] = []
            current_list_key = clean_key
        elif clean_val == "[]":
            parsed[clean_key] = []
        else:
            parsed[clean_key] = _strip_yaml_scalar(clean_val)
    return parsed, None


def _parse_filter_frontmatter(raw_markdown: str) -> tuple[dict[str, Any], str, str | None]:
    if not isinstance(raw_markdown, str):
        return {}, "", "invalid_markdown_type"
    byte_len = len(raw_markdown.encode("utf-8"))
    if byte_len > MAX_FILTER_FILE_BYTES:
        return {}, "", f"file_too_large:{byte_len}>{MAX_FILTER_FILE_BYTES}"
    normalized = raw_markdown.lstrip("\ufeff")
    match = FRONTMATTER_RE.match(normalized)
    if match is None:
        return {}, "", "missing_or_invalid_frontmatter"
    yaml_text = match.group(1) or ""
    notes = normalized[match.end() :].strip()
    if _yaml is not None:
        try:
            parsed = _yaml.safe_load(yaml_text)
        except Exception as exc:
            return {}, "", f"invalid_yaml:{exc}"
        if not isinstance(parsed, dict):
            return {}, "", "frontmatter_must_be_mapping"
        return dict(parsed), notes, None
    parsed_fallback, err = _fallback_parse_yaml_mapping(yaml_text)
    if err is not None or parsed_fallback is None:
        return {}, "", err or "frontmatter_must_be_mapping"
    return parsed_fallback, notes, None


def _coerce_bool(value: Any, *, field_name: str, default: bool, errors: list[str]) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lower = value.strip().lower()
        if lower in {"true", "yes", "1", "on"}:
            return True
        if lower in {"false", "no", "0", "off"}:
            return False
    errors.append(f"{field_name}_must_be_bool")
    return default


def _coerce_int(
    value: Any,
    *,
    field_name: str,
    default: int,
    min_value: int | None = None,
    max_value: int | None = None,
    errors: list[str],
) -> int:
    if value is None:
        return default
    parsed: int | None = None
    if isinstance(value, bool):
        parsed = None
    elif isinstance(value, int):
        parsed = value
    elif isinstance(value, str) and re.fullmatch(r"\s*-?\d+\s*", value):
        try:
            parsed = int(value.strip())
        except ValueError:
            pass
    if parsed is None:
        errors.append(f"{field_name}_must_be_int")
        return default
    if min_value is not None and parsed < min_value:
        errors.append(f"{field_name}_below_min:{min_value}")
        return default
    if max_value is not None and parsed > max_value:
        errors.append(f"{field_name}_above_max:{max_value}")
        return default
    return parsed


def _coerce_str_list(
    value: Any,
    *,
    field_name: str,
    errors: list[str],
    validate_regex: bool = False,
) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, list):
        errors.append(f"{field_name}_must_be_list")
        return ()
    items: list[str] = []
    for idx, raw_item in enumerate(value):
        if isinstance(raw_item, bool) or not isinstance(raw_item, (str, int, float)):
            errors.append(f"{field_name}[{idx}]_must_be_string")
            continue
        text = str(raw_item)
        if validate_regex:
            ok, reason = validate_filter_regex(text)
            if not ok:
                errors.append(f"{field_name}[{idx}]:{reason}")
                continue
            items.append(text)
        else:
            if "\n" in text or "\r" in text:
                errors.append(f"{field_name}[{idx}]:multiline_token")
                continue
            cleaned = text.strip()
            if not cleaned:
                errors.append(f"{field_name}[{idx}]:empty_token")
                continue
            items.append(cleaned)
    return tuple(items)


def _normalize_exact_token(token: str) -> str:
    return _normalize_for_match(token).casefold()


def render_filter_rule_markdown(
    doc: FilterRuleDocument | None = None,
    *,
    rule_id: str | None = None,
    title: str | None = None,
    category: str | None = None,
    reason: str | None = None,
    priority: int | None = None,
    enabled: bool | None = None,
    exact_tokens: Sequence[str] | None = None,
    patterns: Sequence[str] | None = None,
    exclude_patterns: Sequence[str] | None = None,
    override_patterns: Sequence[str] | None = None,
    case_insensitive: bool | None = None,
    max_length: int | None = None,
    reject_question_mark: bool | None = None,
    strong_markers: Sequence[str] | None = None,
    generic_openers: Sequence[str] | None = None,
    new_topic_patterns: Sequence[str] | None = None,
    bigram_stopwords: Sequence[str] | None = None,
    notes: str | None = None,
) -> str:
    """Render a filter rule document as Markdown with JSON-quoted YAML frontmatter."""
    eff_id = str(rule_id if rule_id is not None else (doc.rule_id if doc else "")).strip()
    eff_category = str(category if category is not None else (doc.category if doc else "")).strip()
    eff_title = str(title if title is not None else (doc.title if doc else eff_id)).strip() or eff_id
    eff_reason = str(
        reason
        if reason is not None
        else (doc.reason if doc else _DEFAULT_REASON_BY_CATEGORY.get(eff_category, ""))
    ).strip()
    eff_priority = int(priority if priority is not None else (doc.priority if doc else 50))
    eff_enabled = bool(enabled if enabled is not None else (doc.enabled if doc else True))
    eff_exact = tuple(exact_tokens if exact_tokens is not None else (doc.exact_tokens if doc else ()))
    eff_patterns = tuple(patterns if patterns is not None else (doc.patterns if doc else ()))
    eff_exclude = tuple(exclude_patterns if exclude_patterns is not None else (doc.exclude_patterns if doc else ()))
    eff_override = tuple(override_patterns if override_patterns is not None else (doc.override_patterns if doc else ()))
    eff_case_insensitive = bool(
        case_insensitive if case_insensitive is not None else (doc.case_insensitive if doc else False)
    )
    default_max_len = 24 if eff_category == "closing_ack" else 0
    eff_max_len = int(max_length if max_length is not None else (doc.max_length if doc else default_max_len))
    default_reject_q = eff_category == "closing_ack"
    eff_reject_q = bool(
        reject_question_mark
        if reject_question_mark is not None
        else (doc.reject_question_mark if doc else default_reject_q)
    )
    eff_strong = tuple(strong_markers if strong_markers is not None else (doc.strong_markers if doc else ()))
    eff_openers = tuple(generic_openers if generic_openers is not None else (doc.generic_openers if doc else ()))
    eff_new_topic = tuple(
        new_topic_patterns if new_topic_patterns is not None else (doc.new_topic_patterns if doc else ())
    )
    eff_stopwords = tuple(
        bigram_stopwords if bigram_stopwords is not None else (doc.bigram_stopwords if doc else ())
    )
    eff_notes = str(notes if notes is not None else (doc.notes if doc else "")).strip()

    lines: list[str] = [
        "---",
        f"id: {json.dumps(eff_id, ensure_ascii=False)}",
        f"title: {json.dumps(eff_title, ensure_ascii=False)}",
        f"category: {json.dumps(eff_category, ensure_ascii=False)}",
        f"reason: {json.dumps(eff_reason, ensure_ascii=False)}",
        f"priority: {eff_priority}",
        f"enabled: {'true' if eff_enabled else 'false'}",
    ]

    if eff_case_insensitive or eff_category in {"wechat_placeholder", "closing_ack", "same_case_fallback"}:
        lines.append(f"case_insensitive: {'true' if eff_case_insensitive else 'false'}")
    if eff_category == "closing_ack" or eff_max_len > 0:
        lines.append(f"max_length: {eff_max_len}")
    if eff_category == "closing_ack":
        lines.append(f"reject_question_mark: {'true' if eff_reject_q else 'false'}")

    def _emit_list(key: str, values: tuple[str, ...], *, emit_empty: bool = False) -> None:
        if values:
            lines.append(f"{key}:")
            for item in values:
                lines.append(f"  - {json.dumps(str(item), ensure_ascii=False)}")
        elif emit_empty:
            lines.append(f"{key}: []")

    if eff_category == "same_case_fallback":
        _emit_list("strong_markers", eff_strong, emit_empty=True)
        _emit_list("generic_openers", eff_openers, emit_empty=True)
        _emit_list("new_topic_patterns", eff_new_topic, emit_empty=True)
        _emit_list("bigram_stopwords", eff_stopwords, emit_empty=True)
        _emit_list("exact_tokens", eff_exact)
        _emit_list("patterns", eff_patterns)
        _emit_list("exclude_patterns", eff_exclude)
        _emit_list("override_patterns", eff_override)
    else:
        _emit_list("exact_tokens", eff_exact, emit_empty=eff_category in {"greeting", "invalid"} and not eff_patterns)
        _emit_list("override_patterns", eff_override)
        _emit_list(
            "patterns",
            eff_patterns,
            emit_empty=eff_category in {"wechat_placeholder", "closing_ack", "emergency", "feedback"},
        )
        _emit_list("exclude_patterns", eff_exclude)
        _emit_list("strong_markers", eff_strong)
        _emit_list("generic_openers", eff_openers)
        _emit_list("new_topic_patterns", eff_new_topic)
        _emit_list("bigram_stopwords", eff_stopwords)

    lines.append("---")
    frontmatter = "\n".join(lines)
    if eff_notes:
        return f"{frontmatter}\n\n{eff_notes}\n"
    return f"{frontmatter}\n"


def validate_filter_rule_markdown(
    raw_markdown: str,
    *,
    expected_rule_id: str | None = None,
    existing_ids: Iterable[str] = (),
    allow_overwrite: bool = False,
    source_path: Path | None = None,
) -> FilterRuleValidation:
    """Parse and validate a filter rule Markdown string without touching disk."""
    meta, notes, parse_err = _parse_filter_frontmatter(raw_markdown)
    if parse_err is not None:
        return FilterRuleValidation(
            ok=False,
            rule_id="",
            title="",
            category="",
            reason="",
            priority=50,
            enabled=True,
            document=None,
            errors=(parse_err,),
            warnings=(),
            regression_failures=(),
        )

    errors: list[str] = []
    warnings: list[str] = []

    unknown_keys = sorted(str(k) for k in meta if str(k) not in _KNOWN_FRONTMATTER_KEYS)
    if unknown_keys:
        warnings.append(f"unknown_frontmatter_keys:{','.join(unknown_keys)}")

    raw_id = meta.get("id")
    if raw_id is None:
        raw_id = meta.get("rule_id")
    rule_id = str(raw_id).strip() if isinstance(raw_id, str) else ""
    if not rule_id:
        errors.append("missing_rule_id")
    elif not _RULE_ID_RE.match(rule_id):
        errors.append(f"invalid_rule_id:{rule_id}")

    if expected_rule_id is not None:
        clean_expected = str(expected_rule_id).strip()
        if rule_id and rule_id != clean_expected:
            errors.append(f"rule_id_mismatch:expected={clean_expected},got={rule_id}")

    existing_set = {str(item).strip() for item in existing_ids if str(item).strip()}
    if rule_id and not allow_overwrite and rule_id in existing_set:
        errors.append(f"duplicate_rule_id:{rule_id}")

    raw_category = meta.get("category")
    category = str(raw_category).strip() if isinstance(raw_category, str) else ""
    if not category:
        errors.append("missing_category")
    elif category not in VALID_FILTER_CATEGORIES:
        errors.append(f"invalid_category:{category}")

    raw_title = meta.get("title")
    if raw_title is None or (isinstance(raw_title, str) and not raw_title.strip()):
        title = rule_id
        if rule_id:
            warnings.append("missing_title_defaulted_to_rule_id")
    elif isinstance(raw_title, str):
        title = raw_title.strip()
        if "\n" in title or "\r" in title:
            errors.append("multiline_title")
    else:
        errors.append("title_must_be_string")
        title = rule_id

    raw_reason = meta.get("reason")
    if raw_reason is None or (isinstance(raw_reason, str) and not raw_reason.strip()):
        reason = _DEFAULT_REASON_BY_CATEGORY.get(category, rule_id or "custom_filter")
    elif isinstance(raw_reason, str):
        reason = raw_reason.strip()
        if "\n" in reason or "\r" in reason:
            errors.append("multiline_reason")
        elif len(reason) > 80:
            errors.append("reason_too_long")
    else:
        errors.append("reason_must_be_string")
        reason = _DEFAULT_REASON_BY_CATEGORY.get(category, "")

    priority = _coerce_int(
        meta.get("priority"),
        field_name="priority",
        default=50,
        min_value=-1000,
        max_value=10000,
        errors=errors,
    )
    enabled = _coerce_bool(meta.get("enabled"), field_name="enabled", default=True, errors=errors)
    case_insensitive = _coerce_bool(
        meta.get("case_insensitive"),
        field_name="case_insensitive",
        default=False,
        errors=errors,
    )
    max_length = _coerce_int(
        meta.get("max_length"),
        field_name="max_length",
        default=24 if category == "closing_ack" else 0,
        min_value=0,
        max_value=4096,
        errors=errors,
    )
    reject_question_mark = _coerce_bool(
        meta.get("reject_question_mark"),
        field_name="reject_question_mark",
        default=category == "closing_ack",
        errors=errors,
    )

    exact_tokens = _coerce_str_list(meta.get("exact_tokens"), field_name="exact_tokens", errors=errors)
    patterns = _coerce_str_list(
        meta.get("patterns"),
        field_name="patterns",
        errors=errors,
        validate_regex=True,
    )
    exclude_patterns = _coerce_str_list(
        meta.get("exclude_patterns"),
        field_name="exclude_patterns",
        errors=errors,
        validate_regex=True,
    )
    override_patterns = _coerce_str_list(
        meta.get("override_patterns"),
        field_name="override_patterns",
        errors=errors,
        validate_regex=True,
    )
    strong_markers = _coerce_str_list(meta.get("strong_markers"), field_name="strong_markers", errors=errors)
    generic_openers = _coerce_str_list(meta.get("generic_openers"), field_name="generic_openers", errors=errors)
    new_topic_patterns = _coerce_str_list(
        meta.get("new_topic_patterns"),
        field_name="new_topic_patterns",
        errors=errors,
        validate_regex=True,
    )
    bigram_stopwords = _coerce_str_list(
        meta.get("bigram_stopwords"),
        field_name="bigram_stopwords",
        errors=errors,
    )

    if category == "same_case_fallback":
        if not (strong_markers or generic_openers or new_topic_patterns or bigram_stopwords):
            warnings.append("empty_same_case_fallback_rule")
    elif category in VALID_FILTER_CATEGORIES:
        if not (exact_tokens or patterns or override_patterns):
            warnings.append("empty_match_clauses")

    doc: FilterRuleDocument | None = None
    if not errors:
        doc = FilterRuleDocument(
            rule_id=rule_id,
            title=title,
            category=category,
            reason=reason,
            priority=priority,
            enabled=enabled,
            exact_tokens=exact_tokens,
            patterns=patterns,
            exclude_patterns=exclude_patterns,
            override_patterns=override_patterns,
            case_insensitive=case_insensitive,
            max_length=max_length,
            reject_question_mark=reject_question_mark,
            strong_markers=strong_markers,
            generic_openers=generic_openers,
            new_topic_patterns=new_topic_patterns,
            bigram_stopwords=bigram_stopwords,
            notes=notes,
            source_path=source_path,
            raw_markdown=raw_markdown,
        )

    return FilterRuleValidation(
        ok=not errors,
        rule_id=rule_id,
        title=title,
        category=category,
        reason=reason,
        priority=priority,
        enabled=enabled,
        document=doc,
        errors=tuple(errors),
        warnings=tuple(warnings),
        regression_failures=(),
    )


def _canonical_default_documents() -> tuple[FilterRuleDocument, ...]:
    """Build the 8 canonical default filter rules matching `support_backend/filters.py` 100% identically."""
    specs = (
        FilterRuleDocument(
            rule_id="wechat_placeholder",
            title="微信不支持消息占位符",
            category="wechat_placeholder",
            reason="wechat_unsupported_placeholder",
            priority=5,
            enabled=True,
            case_insensitive=True,
            patterns=(
                r"^[\[【]\s*收到不支持的消息类型[，,\s]*暂无法显示[。.!]?\s*[\]】]$",
                r"^[\[【]\s*暂不支持的消息类型[，,\s]*暂无法显示[。.!]?\s*[\]】]$",
                r"^[\[【]\s*unsupported\s+message(?:\s+type)?\.?\s*[\]】]$",
                r"^[\[【]\s*received\s+an?\s+unsupported\s+message(?:\s+type)?\.?\s*[\]】]$",
            ),
            notes="匹配微信服务端下发的贴纸/富媒体不支持占位符文本，在剥离表情前优先归类为 invalid。",
        ),
        FilterRuleDocument(
            rule_id="greeting",
            title="纯问候短语",
            category="greeting",
            reason="reader_greeting",
            priority=10,
            enabled=True,
            exact_tokens=tuple(sorted(_GREETING_EXACT_TOKENS)),
            notes="纯寒暄与打招呼消息，直接回复预设欢迎语，不进入工单或 RAG。",
        ),
        FilterRuleDocument(
            rule_id="invalid",
            title="无效噪音与测试短词",
            category="invalid",
            reason="noise_or_greeting",
            priority=20,
            enabled=True,
            exact_tokens=tuple(sorted(_INVALID_EXACT_TOKENS)),
            notes="测试字符、单纯确认词与无意义短词，静默忽略不触发回复或工单。",
        ),
        FilterRuleDocument(
            rule_id="closing_ack",
            title="读者短致谢自动结案",
            category="closing_ack",
            reason="reader_closing_ack",
            priority=25,
            enabled=True,
            case_insensitive=True,
            max_length=24,
            reject_question_mark=True,
            patterns=(_READER_ACK_CLOSE_RE.pattern,),
            notes="识别不含追问的简短致谢/确认消息，用于静音过滤与人工回复后自动结案。",
        ),
        FilterRuleDocument(
            rule_id="emergency_safety",
            title="安全与医疗突发紧急事件",
            category="emergency",
            reason="safety_or_medical_keyword",
            priority=30,
            enabled=True,
            override_patterns=(
                r"救命|快来人|快打\s*1(?:10|19|20)|需要\s*1(?:10|19|20)|打\s*1(?:19|20)|叫救护车",
                r"(?:有人|同学|读者|朋友|这边|现场).{0,6}(?:晕倒|昏倒|昏迷|休克|抽搐|大出血|流血|受伤|摔伤|打架|斗殴|持刀|袭击|骚扰|偷拍|猝死|心脏病|呼吸困难)",
                r"突发(?:心脏病|疾病|晕倒|昏迷)",
                r"(?:[一二三四五六七八九十0-9]楼|图书馆|馆内|馆里|阅览室|自习室|期刊室|研讨室|洗手间|卫生间|厕所|电梯|楼梯|图书区|阅览区|现场|这里)[^关于有关？?《》]{0,6}(?:着火|起火|失火|冒烟|浓烟|爆管|大量漏水|漏电|触电)",
            ),
            patterns=(
                r"救命|快来人|快打\s*1(?:10|19|20)|需要\s*1(?:10|19|20)|(?<!门禁)(?<!防盗门)(?<!闸机)(?<!安全门)报警|打\s*1(?:19|20)|叫救护车",
                r"(?:着火|起火|失火|冒烟|浓烟|爆管|大量漏水|漏电|触电)(?:了|！|!)?",
                r"(?:楼|馆|室|区|厕所|洗手间|卫生间|现场|这里).{0,6}(?:着火|起火|失火|火灾|冒烟|浓烟|爆管|大量漏水|漏电|触电)",
                r"(?:有人|同学|读者|朋友|这边|现场).{0,6}(?:晕倒|昏倒|昏迷|休克|抽搐|大出血|流血|受伤|摔伤|打架|斗殴|持刀|袭击|骚扰|偷拍|猝死|心脏病|呼吸困难)",
                r"我(?:现在|突然|刚才|快|要|这边|在.{0,3})?(?:晕倒|昏倒|昏迷|休克|抽搐|大出血|流血|受伤|摔伤|呼吸困难|心脏病)",
                r"突发(?:心脏病|疾病|晕倒|昏迷)",
            ),
            exclude_patterns=(
                r"(?:书|书籍|文献|论文|教材|知识|科普|预防|手册|目录|借|查).{0,8}(?:火灾|消防|急救|触电|漏电|晕倒)",
                r"(?:火灾|消防|急救|逃生|触电|漏电).{0,6}(?:的书|书籍|知识|科普|预防|防护|演练|讲座|手册|箱)",
                r"《[^》]{1,30}》",
            ),
            notes="高置信度人身安全、医疗与火警/爆管/漏电规则；排除书名与消防/急救科普查询，现场紧急词可覆盖排除。",
        ),
        FilterRuleDocument(
            rule_id="emergency_trapped",
            title="人身被困与反锁紧急事件",
            category="emergency",
            reason="physical_trapped",
            priority=35,
            enabled=True,
            override_patterns=(
                r"(?:我|人|同学|我们)(?:被?反锁|被锁|被困|被关|困在|关在|出不去|出不来)",
                r"(?:我|人|同学|我们)(?:现在|刚才|还|被)?(?:被?锁在|反锁在|困在|关在)(?:图书馆|馆里|馆内|自习室|研讨室|洗手间|卫生间|厕所|电梯|楼梯|楼里|里面)",
            ),
            patterns=(
                r"锁在图书馆",
                r"(?:被锁在|反锁在).{0,10}(?:图书馆|里面|馆里|馆内|自习室|研讨室|洗手间|卫生间|厕所|电梯|楼梯|楼里)",
                r"(?:被困在|困在|关在)(?:图书馆|馆里|馆内|电梯|自习室|研讨室|洗手间|卫生间|厕所|楼梯|楼里|里面)",
                r"(?:打不开门|门(?:反锁|打不开|锁住|锁死)).{0,12}(?:出不去|出不来)",
                r"(?:出不去|出不来).{0,12}(?:打不开门|门(?:反锁|打不开|锁住|锁死)|被锁|反锁|闭馆|图书馆|电梯|自习室|卫生间|洗手间|厕所)",
                r"闭馆.{0,12}(?:还在馆|出不去|出不来|被锁|反锁)",
                r"(?:图书馆|馆里|馆内|自习室|研讨室|洗手间|卫生间|厕所|电梯).{0,10}(?:出不去|出不来)",
            ),
            exclude_patterns=(
                r"(?:书包|包包|包|东西|物品|图书(?!馆)|书本|电脑|手机|雨伞|水杯|耳机|钥匙|校园卡|借阅卡|借书证|读者证|一卡通|门禁卡|账号|账户|密码).{0,8}(?:还)?(?:被|反)?锁",
                r"(?:储物柜|存包柜|寄包柜|寄存柜|电子柜|柜子|借还机)",
            ),
            notes="高置信度读者被困或反锁规则；排除书包/账号/储物柜锁闭，明确人身被困词可覆盖排除。",
        ),
        FilterRuleDocument(
            rule_id="feedback",
            title="读者意见与表扬反馈",
            category="feedback",
            reason="reader_suggestion",
            priority=40,
            enabled=True,
            patterns=(
                r"^(?:建议|反馈|意见|意见建议|提议|吐槽|表扬|点赞)[:：\s]*",
                r"提个?建议|提个?意见|反映一下|反馈一下|给你们提|提一点建议|提点意见",
                r"表扬(?:一下)?(?:图书馆|工作人员|馆员|阿姨)",
                r"建议(?:图书馆|贵馆|你们|二楼|三楼|东海岸|桑浦山)?(?:增加|增设|多加|多放|改进|调整|优化|改善|取消|开通|配备)",
            ),
            override_patterns=(r"^反馈[：:]\s*\S",),
            exclude_patterns=(
                r"(?:荐购|推荐购买|推荐买|增订期刊|购买新书)",
                r"(?:怎么|如何|请问|为什么|为何|在哪|几点|什么时候|能否|能不能|可不可以|可以吗|吗[？?]?$|[？?]$|投诉|举报|占位|占座|吵死|扣费|扣钱|罚[款钱]|报错|打不开|扫不了|退钱|丢失|遗失)",
            ),
            notes="识别纯建议与表扬反馈，排除图书荐购、提问句及现场投诉/故障报修。",
        ),
        FilterRuleDocument(
            rule_id="same_case_fallback",
            title="工单续接兜底匹配规则",
            category="same_case_fallback",
            reason="fallback_matcher",
            priority=90,
            enabled=True,
            case_insensitive=True,
            strong_markers=tuple(_STRONG_FOLLOW_UP_MARKERS),
            generic_openers=tuple(_GENERIC_FOLLOW_UP_OPENERS),
            new_topic_patterns=(
                r"(?:几点(?:开馆|关门|闭馆|开门)|开馆时间|闭馆时间|饮水机在哪里|WiFi|校园网|怎么借书|图书怎么预约|怎么荐购|推荐购买)",
            ),
            bigram_stopwords=tuple(_BIGRAM_DOMAIN_STOPWORDS),
            notes="当未命中 LLM 判别或离线兜底时，用于判断读者新消息是否延续当前未结人工工单。",
        ),
    )

    rendered_docs: list[FilterRuleDocument] = []
    for doc in specs:
        rendered = render_filter_rule_markdown(doc)
        rendered_docs.append(
            FilterRuleDocument(
                rule_id=doc.rule_id,
                title=doc.title,
                category=doc.category,
                reason=doc.reason,
                priority=doc.priority,
                enabled=doc.enabled,
                exact_tokens=doc.exact_tokens,
                patterns=doc.patterns,
                exclude_patterns=doc.exclude_patterns,
                override_patterns=doc.override_patterns,
                case_insensitive=doc.case_insensitive,
                max_length=doc.max_length,
                reject_question_mark=doc.reject_question_mark,
                strong_markers=doc.strong_markers,
                generic_openers=doc.generic_openers,
                new_topic_patterns=doc.new_topic_patterns,
                bigram_stopwords=doc.bigram_stopwords,
                notes=doc.notes,
                source_path=doc.source_path,
                raw_markdown=rendered,
            )
        )
    return tuple(rendered_docs)


_BUILTIN_FILTER_DOCUMENTS = _canonical_default_documents()
REQUIRED_SYSTEM_FILTER_RULE_IDS = frozenset(doc.rule_id for doc in _BUILTIN_FILTER_DOCUMENTS)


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
