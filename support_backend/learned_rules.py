"""Feedback-enhancement self-learning routing rules: guardrails, hot-reload matcher, and writeback."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import re
import unicodedata
from typing import Any

from .assets_migration import resolve_active_presets_dirs
from .filters import (
    GREETING_REPLY,
    _GREETING_EXACT_TOKENS,
    _INVALID_EXACT_TOKENS,
    _WECHAT_EMOJI_RE,
    _normalize_keyword,
)
from .presets import (
    PresetCatalog,
    normalize_alias_text,
    write_dynamic_preset,
)
from .shared import atomic_write_text

VALID_LEARNED_TARGET_KINDS = frozenset(
    {"preset", "greeting", "vague_complaint", "unknown", "invalid"}
)
VALID_LEARNED_MATCH_TYPES = frozenset({"exact", "regex"})
VALID_LEARNED_STATUSES = frozenset({"candidate", "active", "revoked", "denylisted"})

DEFAULT_LEARN_AUTO_MIN_CONFIDENCE = 0.92
DEFAULT_LEARN_AUTO_PRESET_ROUTE_MIN_CONFIDENCE = 0.90
DEFAULT_LEARN_CANDIDATE_MIN_CONFIDENCE = 0.65
DEFAULT_LEARN_AUTO_MIN_READERS = 2
DEFAULT_LEARN_MIN_PATTERN_LEN = 2
DEFAULT_LEARN_MAX_PATTERN_LEN = 18
DEFAULT_LEARN_MAX_REGEX_LEN = 120
MAX_STORED_READER_HASHES = 10

_URL_RE = re.compile(r"(?:https?://|www\.)", re.IGNORECASE)
_BOOK_TITLE_RE = re.compile(r"《[^》]*》")
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_LONG_DIGITS_RE = re.compile(r"\d{5,}")
_PERSONAL_CASE_RE = re.compile(
    r"(?:学号|卡号|借书证|借阅证|一卡通|手机号|帮我查|查一下我|我的书|我借的|我昨天|我今天|我刚才|已还|扣了我|退费|免罚)"
)
_HARD_SAFETY_BLOCK_RE = re.compile(
    r"(?:救命|快来人|110|119|120|报警|着火|起火|失火|火灾|冒烟|浓烟|爆管|漏水|漏电|触电|"
    r"晕倒|昏倒|昏迷|休克|抽搐|出血|流血|受伤|摔伤|打架|斗殴|持刀|袭击|骚扰|偷拍|猝死|心脏病|"
    r"被锁|反锁|被困|出不去|出不来)"
)
_INCIDENT_OR_ERROR_BLOCK_RE = re.compile(
    r"(?:报错|失败|不行|不了|打不开|扫不了|连不上|登不上|进不去|投诉|举报|占座|占位|扣费|扣钱|罚款|罚钱|丢失|遗失|坏了|故障|退钱)"
)
_NESTED_QUANTIFIER_RE = re.compile(r"\([^)]*[+*][^)]*\)[+*?]")
_UNGUARDED_WILDCARD_RE = re.compile(r"(?<!\\)\.[*+]")


@dataclass(frozen=True, slots=True)
class LearnedRule:
    """One persisted learned routing rule (exact normalized phrase or anchored regex)."""

    rule_id: int
    target_kind: str  # preset | greeting | vague_complaint | unknown | invalid
    target_id: str  # preset_id or same as target_kind
    match_type: str  # exact | regex
    normalized_pattern: str
    raw_example: str
    status: str  # candidate | active | revoked | denylisted
    source: str  # captured | auto_promoted | human_approved
    min_confidence: float | None = None
    max_confidence: float | None = None
    capture_count: int = 1
    distinct_readers_count: int = 1
    hit_count: int = 0
    last_hit_at_epoch: float | None = None
    created_at_epoch: float = 0.0
    promoted_at_epoch: float | None = None
    updated_by: str = ""
    revoke_reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "target_kind": self.target_kind,
            "target_id": self.target_id,
            "match_type": self.match_type,
            "normalized_pattern": self.normalized_pattern,
            "raw_example": self.raw_example,
            "status": self.status,
            "source": self.source,
            "min_confidence": self.min_confidence,
            "max_confidence": self.max_confidence,
            "capture_count": self.capture_count,
            "distinct_readers_count": self.distinct_readers_count,
            "hit_count": self.hit_count,
            "last_hit_at_epoch": self.last_hit_at_epoch,
            "created_at_epoch": self.created_at_epoch,
            "promoted_at_epoch": self.promoted_at_epoch,
            "updated_by": self.updated_by,
            "revoke_reason": self.revoke_reason,
        }


def normalize_learned_pattern(text: str) -> str:
    """Normalize a reader phrase for exact whole-message learned matching."""
    without_emoji = _WECHAT_EMOJI_RE.sub("", text or "")
    nfkc = unicodedata.normalize("NFKC", without_emoji)
    collapsed = " ".join(nfkc.split()).strip()
    start = 0
    end = len(collapsed)
    while start < end and unicodedata.category(collapsed[start]).startswith(("P", "S", "C", "Z")):
        start += 1
    while end > start and unicodedata.category(collapsed[end - 1]).startswith(("P", "S", "C", "Z")):
        end -= 1
    return " ".join(collapsed[start:end].split()).strip().casefold()


def hash_reader_for_quorum(account_id: str, reader_id: str) -> str:
    """Return a short salted hash of (account_id, reader_id) for distinct-reader counting without storing OpenID."""
    raw = f"learned-quorum:{account_id.strip()}:{reader_id.strip()}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


def validate_exact_candidate(
    raw_text: str,
    *,
    target_kind: str,
    target_id: str,
    existing_preset_aliases: Mapping[str, str] | None = None,
    gray_enroll_keyword: str = "",
    min_len: int | None = None,
    max_len: int | None = None,
    filter_rule_catalog: Any = None,
    policy_catalog: Any = None,
) -> tuple[bool, str, str]:
    """Run deterministic admission guardrails on a candidate exact phrase.

    Returns ``(ok, reason_code, normalized_pattern)``.
    `existing_preset_aliases` maps normalized alias -> owning preset_id.
    """
    clean_kind = str(target_kind or "").strip().lower()
    clean_target_id = str(target_id or "").strip()
    if clean_kind not in VALID_LEARNED_TARGET_KINDS:
        return False, "invalid_target_kind", ""
    if not clean_target_id:
        return False, "missing_target_id", ""

    text = str(raw_text or "")
    if "\n" in text or "\r" in text:
        return False, "multiline_text", ""
    if _URL_RE.search(text):
        return False, "contains_url", ""
    if _BOOK_TITLE_RE.search(text):
        return False, "contains_book_title", ""
    if _EMAIL_RE.search(text):
        return False, "contains_email", ""
    if _LONG_DIGITS_RE.search(text):
        return False, "contains_long_digits", ""

    guardrails_cfg = policy_catalog.learned_guardrails if policy_catalog is not None else None
    if guardrails_cfg is not None:
        if guardrails_cfg.matches_personal_case(text):
            return False, "personal_or_case_specific", ""
        if guardrails_cfg.matches_hard_safety_block(text):
            return False, "safety_keyword_blocked", ""
        if clean_kind != "vague_complaint" and guardrails_cfg.matches_incident_or_error_block(text):
            return False, "incident_or_error_blocked", ""
    else:
        if _PERSONAL_CASE_RE.search(text):
            return False, "personal_or_case_specific", ""
        if _HARD_SAFETY_BLOCK_RE.search(text):
            return False, "safety_keyword_blocked", ""
        if clean_kind != "vague_complaint" and _INCIDENT_OR_ERROR_BLOCK_RE.search(text):
            return False, "incident_or_error_blocked", ""

    eff_min_len = (
        int(min_len)
        if min_len is not None
        else (
            int(guardrails_cfg.min_pattern_len)
            if guardrails_cfg is not None
            else DEFAULT_LEARN_MIN_PATTERN_LEN
        )
    )
    eff_max_len = (
        int(max_len)
        if max_len is not None
        else (
            int(guardrails_cfg.max_pattern_len)
            if guardrails_cfg is not None
            else DEFAULT_LEARN_MAX_PATTERN_LEN
        )
    )

    normalized = normalize_learned_pattern(text)
    if len(normalized) < eff_min_len:
        return False, "too_short", normalized
    if len(normalized) > eff_max_len:
        return False, "too_long", normalized

    enroll_norm = _normalize_keyword(gray_enroll_keyword)
    if enroll_norm and normalized == enroll_norm:
        return False, "conflicts_gray_enroll", normalized

    # Check static/dynamic greeting and invalid exact token sets.
    greeting_tokens = (
        filter_rule_catalog.greeting_exact_tokens
        if filter_rule_catalog is not None
        else _GREETING_EXACT_TOKENS
    )
    invalid_tokens = (
        filter_rule_catalog.invalid_exact_tokens
        if filter_rule_catalog is not None
        else _INVALID_EXACT_TOKENS
    )
    if normalized in greeting_tokens:
        return False, "already_in_static_greetings", normalized
    if normalized in invalid_tokens:
        return False, "already_in_static_invalids", normalized

    # Check existing `1.*` preset aliases.
    if existing_preset_aliases:
        alias_key = normalize_alias_text(normalized)
        owner = existing_preset_aliases.get(alias_key) or existing_preset_aliases.get(normalized)
        if owner is not None:
            if clean_kind == "preset" and owner == clean_target_id:
                return False, "already_in_preset_aliases", normalized
            return False, "conflicts_existing_preset_alias", normalized

    return True, "ok", normalized


def validate_regex_pattern(pattern: str, *, policy_catalog: Any = None) -> tuple[bool, str]:
    """Validate a human-approved regex rule: must be whole-message anchored, bounded, and safe."""
    raw = str(pattern or "").strip()
    if not raw:
        return False, "empty_pattern"
    max_regex_len = (
        int(policy_catalog.learned_guardrails.max_regex_len)
        if policy_catalog is not None
        else DEFAULT_LEARN_MAX_REGEX_LEN
    )
    if len(raw) > max_regex_len:
        return False, "pattern_too_long"
    if "\n" in raw or "\r" in raw:
        return False, "multiline_pattern"
    if not (raw.startswith("^") and raw.endswith("$")):
        return False, "must_be_anchored"
    if _UNGUARDED_WILDCARD_RE.search(raw):
        return False, "unguarded_wildcard_forbidden"
    if _NESTED_QUANTIFIER_RE.search(raw):
        return False, "nested_quantifier_forbidden"
    try:
        re.compile(raw, re.IGNORECASE)
    except re.error as exc:
        return False, f"invalid_regex:{exc}"
    return True, "ok"


class LearnedRuleMatcher:
    """Immutable, thread-safe in-memory matcher for active learned rules."""

    def __init__(self, rules: Sequence[LearnedRule] = ()) -> None:
        greeting_exact: dict[str, LearnedRule] = {}
        invalid_exact: dict[str, LearnedRule] = {}
        tier1_exact: dict[str, LearnedRule] = {}
        tier1_regex: list[tuple[re.Pattern[str], LearnedRule]] = []

        for rule in rules:
            if rule.status != "active":
                continue
            if rule.target_kind not in VALID_LEARNED_TARGET_KINDS:
                continue
            if rule.match_type == "exact":
                key = normalize_learned_pattern(rule.normalized_pattern)
                if not key:
                    continue
                if rule.target_kind == "greeting":
                    greeting_exact.setdefault(key, rule)
                elif rule.target_kind == "invalid":
                    invalid_exact.setdefault(key, rule)
                tier1_exact.setdefault(key, rule)
            elif rule.match_type == "regex":
                ok, _ = validate_regex_pattern(rule.normalized_pattern)
                if not ok:
                    continue
                try:
                    compiled = re.compile(rule.normalized_pattern, re.IGNORECASE)
                except re.error:
                    continue
                tier1_regex.append((compiled, rule))

        self._rules: tuple[LearnedRule, ...] = tuple(rules)
        self._greeting_exact: dict[str, LearnedRule] = greeting_exact
        self._invalid_exact: dict[str, LearnedRule] = invalid_exact
        self._tier1_exact: dict[str, LearnedRule] = tier1_exact
        self._tier1_regex: tuple[tuple[re.Pattern[str], LearnedRule], ...] = tuple(tier1_regex)
        self._greeting_tokens: frozenset[str] = frozenset(greeting_exact.keys())
        self._invalid_tokens: frozenset[str] = frozenset(invalid_exact.keys())

    @property
    def active_count(self) -> int:
        return len(self._tier1_exact) + len(self._tier1_regex)

    @property
    def greeting_tokens(self) -> frozenset[str]:
        return self._greeting_tokens

    @property
    def invalid_tokens(self) -> frozenset[str]:
        return self._invalid_tokens

    def match_filter_greeting(self, raw_or_normalized: str) -> LearnedRule | None:
        key = normalize_learned_pattern(raw_or_normalized)
        if not key:
            return None
        return self._greeting_exact.get(key)

    def match_filter_invalid(self, raw_or_normalized: str) -> LearnedRule | None:
        key = normalize_learned_pattern(raw_or_normalized)
        if not key:
            return None
        return self._invalid_exact.get(key)

    def match_tier1(self, text: str) -> tuple[LearnedRule | None, str]:
        """Match `text` against active learned rules (exact first, then anchored regex)."""
        key = normalize_learned_pattern(text)
        if not key:
            return None, ""
        exact = self._tier1_exact.get(key)
        if exact is not None:
            return exact, "learned_exact"
        for compiled, rule in self._tier1_regex:
            if compiled.match(key) is not None:
                return rule, "learned_regex"
        return None, ""


def build_preset_alias_owner_map(preset_catalog: PresetCatalog | None) -> dict[str, str]:
    """Return mapping of normalized alias -> preset_id for conflict checks."""
    if preset_catalog is None:
        return {}
    owners: dict[str, str] = {}
    for preset in preset_catalog.presets:
        for alias in preset.aliases:
            key = normalize_alias_text(alias)
            if key:
                owners[key] = preset.preset_id
            learned_key = normalize_learned_pattern(alias)
            if learned_key:
                owners[learned_key] = preset.preset_id
    return owners


EDITABLE_BUILTIN_TEMPLATE_IDS = frozenset({"greeting", "vague_complaint", "unknown"})

_DEFAULT_VAGUE_COMPLAINT_BODY = (
    "非常抱歉给您带来不好的体验！您目前的描述较简略，暂无法定位具体问题。\n"
    "欢迎补充具体情况（如所在校区/楼层、使用设备或报错现象），"
    "直接以「反馈：……」开头发送即可登记至服务台反馈看板，供馆员核查改进；"
    "如需人工核实处理，也可直接说明具体问题。"
)
_DEFAULT_UNKNOWN_BODY = (
    "抱歉，我目前仅支持解答汕头大学图书馆相关业务咨询（如开闭馆时间、图书借还续借预约、空间与电子资源使用等）。\n"
    "若您咨询的是馆内业务但暂未被识别，欢迎补充具体问题，或致电人工咨询：\n"
    "• 咨询台：0754-8650 3247（服务时间：8:15–11:45、14:30–17:00，节假日及寒暑假除外）\n"
    "• 桑浦山校区总服务台：0754-8650 2958\n"
    "• 东海岸校区服务台：0754-8650 2999"
)
_BUILTIN_INVALID_PREVIEW = "（静默入库审计，不向读者发送回复）"


@dataclass(frozen=True, slots=True)
class TargetTemplate:
    """A concrete reply/routing template that learned keywords & regexes map to."""

    target_kind: str
    target_id: str
    title: str
    group_label: str
    reply_preview: str
    static_tokens: tuple[str, ...] = ()
    is_builtin: bool = False
    applicability: str = ""
    editable: bool = True
    is_overridden: bool = False

    @property
    def target_key(self) -> str:
        return f"{self.target_kind}:{self.target_id}"


def parse_target_key(raw_key: str) -> tuple[str, str]:
    """Parse `<target_kind>:<target_id>` into validated `(target_kind, target_id)`."""
    cleaned = str(raw_key or "").strip()
    if ":" not in cleaned:
        raise ValueError("invalid target_key")
    kind, target_id = cleaned.split(":", 1)
    clean_kind = kind.strip().lower()
    clean_id = target_id.strip()
    if clean_kind not in VALID_LEARNED_TARGET_KINDS or not clean_id:
        raise ValueError("invalid target_key")
    if clean_kind != "preset" and clean_id != clean_kind:
        clean_id = clean_kind
    return clean_kind, clean_id


def build_target_template_registry(
    preset_catalog: PresetCatalog | None,
    *,
    builtin_overrides: Mapping[str, str] | None = None,
    template_catalog: Any = None,
    filter_rule_catalog: Any = None,
) -> list[TargetTemplate]:
    """Build ordered list of all addressable templates (`1.*` presets + built-in fixed routes)."""
    overrides = dict(builtin_overrides or {})
    templates: list[TargetTemplate] = []
    if preset_catalog is not None:
        for preset in sorted(preset_catalog.presets, key=lambda p: (p.title, p.preset_id)):
            templates.append(
                TargetTemplate(
                    target_kind="preset",
                    target_id=preset.preset_id,
                    title=preset.title,
                    group_label="1. 固定答案模板",
                    reply_preview=preset.body,
                    static_tokens=tuple(preset.aliases),
                    is_builtin=False,
                    applicability=preset.applicability,
                    editable=True,
                    is_overridden=preset.is_dynamic,
                )
            )
    if template_catalog is not None:
        greeting_preview = template_catalog.get_reply("greeting") or GREETING_REPLY
        greeting_overridden = bool(template_catalog.is_overridden("greeting"))
        vague_preview = template_catalog.get_reply("vague_complaint") or _DEFAULT_VAGUE_COMPLAINT_BODY
        vague_overridden = bool(template_catalog.is_overridden("vague_complaint"))
        unknown_preview = template_catalog.get_reply("unknown") or _DEFAULT_UNKNOWN_BODY
        unknown_overridden = bool(template_catalog.is_overridden("unknown"))
    else:
        greeting_preview = overrides.get("greeting") or GREETING_REPLY
        greeting_overridden = "greeting" in overrides
        vague_preview = overrides.get("vague_complaint") or _DEFAULT_VAGUE_COMPLAINT_BODY
        vague_overridden = "vague_complaint" in overrides
        unknown_preview = overrides.get("unknown") or _DEFAULT_UNKNOWN_BODY
        unknown_overridden = "unknown" in overrides

    greeting_static_tokens = tuple(
        sorted(
            filter_rule_catalog.greeting_exact_tokens
            if filter_rule_catalog is not None
            else _GREETING_EXACT_TOKENS
        )
    )
    invalid_static_tokens = tuple(
        sorted(
            filter_rule_catalog.invalid_exact_tokens
            if filter_rule_catalog is not None
            else _INVALID_EXACT_TOKENS
        )
    )

    templates.extend(
        [
            TargetTemplate(
                target_kind="greeting",
                target_id="greeting",
                title="读者问候",
                group_label="内置固定模板",
                reply_preview=greeting_preview,
                static_tokens=greeting_static_tokens,
                is_builtin=True,
                editable=True,
                is_overridden=greeting_overridden,
            ),
            TargetTemplate(
                target_kind="vague_complaint",
                target_id="vague_complaint",
                title="模糊抱怨引导",
                group_label="内置固定模板",
                reply_preview=vague_preview,
                static_tokens=(),
                is_builtin=True,
                editable=True,
                is_overridden=vague_overridden,
            ),
            TargetTemplate(
                target_kind="unknown",
                target_id="unknown",
                title="超出服务范围",
                group_label="内置固定模板",
                reply_preview=unknown_preview,
                static_tokens=(),
                is_builtin=True,
                editable=True,
                is_overridden=unknown_overridden,
            ),
            TargetTemplate(
                target_kind="invalid",
                target_id="invalid",
                title="纯噪音 / 致谢忽略",
                group_label="内置过滤规则",
                reply_preview=_BUILTIN_INVALID_PREVIEW,
                static_tokens=invalid_static_tokens,
                is_builtin=True,
                editable=False,
                is_overridden=False,
            ),
        ]
    )
    return templates


def _select_export_alias(rule: LearnedRule) -> str:
    """Choose the alias text to merge into a `1.*.md` preset, ignoring stale or mismatched raw examples."""
    raw = " ".join(str(rule.raw_example or "").split()).strip()
    pattern = " ".join(str(rule.normalized_pattern or "").split()).strip()
    if (
        raw
        and pattern
        and normalize_learned_pattern(raw) == normalize_learned_pattern(pattern)
        and normalize_alias_text(raw) == normalize_alias_text(pattern)
    ):
        return raw
    return pattern or raw


def export_learned_rules(
    *,
    active_rules: Sequence[LearnedRule],
    static_corpus_dir: Path,
    target_presets_dir: Path,
    lexicon_out_path: Path | None = None,
    dynamic_presets_dir: Path | None = None,
    min_hits: int = 0,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Write back active learned rules: merge exact preset aliases into `1.*.md` and export others to JSON."""
    active_static, active_dynamic = resolve_active_presets_dirs(
        static_corpus_dir,
        dynamic_presets_dir,
    )
    catalog = PresetCatalog.from_corpus_dirs(active_static, active_dynamic)
    filtered = [
        r for r in active_rules
        if r.status == "active" and int(r.hit_count) >= int(min_hits)
    ]

    alias_owners: dict[str, str] = {}
    for preset in catalog.presets:
        for alias in preset.aliases:
            key = normalize_alias_text(alias)
            if key:
                alias_owners[key] = preset.preset_id

    preset_additions: dict[str, list[tuple[LearnedRule, str]]] = {}
    lexicon_entries: list[dict[str, Any]] = []
    skipped_missing_preset: list[dict[str, Any]] = []
    skipped_conflicting_aliases: list[dict[str, Any]] = []

    for rule in filtered:
        if rule.target_kind == "preset" and rule.match_type == "exact":
            preset = catalog.get_by_id(rule.target_id)
            if preset is None:
                skipped_missing_preset.append(
                    {"rule_id": rule.rule_id, "target_id": rule.target_id, "pattern": rule.normalized_pattern}
                )
                continue
            preset_additions.setdefault(rule.target_id, []).append((rule, _select_export_alias(rule)))
        else:
            lexicon_entries.append(
                {
                    "rule_id": rule.rule_id,
                    "target_kind": rule.target_kind,
                    "target_id": rule.target_id,
                    "match_type": rule.match_type,
                    "pattern": rule.normalized_pattern,
                    "raw_example": rule.raw_example,
                    "source": rule.source,
                    "hit_count": rule.hit_count,
                }
            )

    updated_presets: list[dict[str, Any]] = []
    for preset_id, candidates in sorted(preset_additions.items()):
        preset = catalog.get_by_id(preset_id)
        if preset is None:
            continue
        merged_aliases = list(preset.aliases)
        added: list[str] = []
        for rule, candidate in candidates:
            cand_norm = normalize_alias_text(candidate)
            if not cand_norm:
                continue
            owner = alias_owners.get(cand_norm)
            if owner == preset_id:
                continue
            if owner is not None:
                skipped_conflicting_aliases.append(
                    {
                        "rule_id": rule.rule_id,
                        "target_id": preset_id,
                        "alias": candidate,
                        "normalized_alias": cand_norm,
                        "conflict_preset_id": owner,
                    }
                )
                continue
            alias_owners[cand_norm] = preset_id
            merged_aliases.append(candidate)
            added.append(candidate)
        if not added:
            continue
        written_path = ""
        if not dry_run:
            path = write_dynamic_preset(
                target_presets_dir,
                preset_id=preset.preset_id,
                title=preset.title,
                aliases=merged_aliases,
                applicability=preset.applicability,
                body=preset.body,
                file_mode=0o644,
                dir_mode=0o755,
            )
            written_path = str(path)
        updated_presets.append(
            {
                "preset_id": preset.preset_id,
                "title": preset.title,
                "added_aliases": added,
                "path": written_path,
            }
        )

    lexicon_written_path = ""
    if lexicon_out_path is not None and not dry_run:
        payload = {
            "version": 1,
            "rules": sorted(
                lexicon_entries,
                key=lambda item: (item["target_kind"], item["match_type"], item["pattern"]),
            ),
        }
        atomic_write_text(
            lexicon_out_path,
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            mode=0o644,
            dir_mode=0o755,
        )
        lexicon_written_path = str(lexicon_out_path)

    return {
        "dry_run": dry_run,
        "total_active_considered": len(filtered),
        "updated_presets": updated_presets,
        "lexicon_rules_count": len(lexicon_entries),
        "lexicon_out_path": lexicon_written_path or (str(lexicon_out_path) if lexicon_out_path else ""),
        "skipped_missing_preset": skipped_missing_preset,
        "skipped_conflicting_aliases": skipped_conflicting_aliases,
    }
