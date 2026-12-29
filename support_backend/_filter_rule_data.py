"""Static data and helpers for filter rules."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re
from typing import Any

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
