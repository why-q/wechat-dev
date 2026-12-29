"""Static data and helpers for filter rules."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
import json
from pathlib import Path
import re
from typing import Any
from .filters import (
    _BIGRAM_DOMAIN_STOPWORDS,
    _GENERIC_FOLLOW_UP_OPENERS,
    _GREETING_EXACT_TOKENS,
    _INVALID_EXACT_TOKENS,
    _READER_ACK_CLOSE_RE,
    _STRONG_FOLLOW_UP_MARKERS,
    _normalize_for_match,
)
from .shared import FRONTMATTER_RE
from ._filter_rule_data import (
    FilterRuleDocument,
    FilterRuleValidation,
    MAX_FILTER_FILE_BYTES,
    VALID_FILTER_CATEGORIES,
    _DEFAULT_REASON_BY_CATEGORY,
    _KNOWN_FRONTMATTER_KEYS,
    _RULE_ID_RE,
)
from ._filter_rule_regex import (
    validate_filter_regex,
)
try:
    import yaml as _yaml
except ModuleNotFoundError:  # pragma: no cover - fallback when PyYAML is unavailable
    _yaml = None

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
