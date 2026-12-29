"""Static data and helpers for policies."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
import json
import re
from typing import Any
from urllib.parse import urlparse
from .filter_rules import validate_filter_regex
from ._policy_specs import (
    ArticleCleaningConfig,
    LearnedGuardrailsConfig,
    PresetRedactionGuardrailsConfig,
    SYSTEM_POLICY_MAP,
    SiteBrandingConfig,
    _CORE_METADATA_KEYS,
    _DANGEROUS_HTML_TAG_RE,
)
try:
    import yaml as _yaml
except ModuleNotFoundError:  # pragma: no cover - fallback when PyYAML is unavailable
    _yaml = None

def _normalize_newlines(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")

def _dedupe_preserve_order(items: Iterable[str]) -> tuple[str, ...]:
    result: list[str] = []
    seen: set[str] = set()
    for item in items:
        if item in seen:
            continue
        seen.add(item)
        result.append(item)
    return tuple(result)

def _fallback_parse_scalar(raw_val: str) -> object:
    stripped = raw_val.strip()
    if not stripped:
        return ""
    if stripped[0] == '"':
        if len(stripped) < 2 or stripped[-1] != '"':
            raise ValueError("unclosed double-quoted YAML scalar")
        decoded = json.loads(stripped)
        if not isinstance(decoded, str):
            raise ValueError("quoted scalar did not decode to string")
        return decoded
    if stripped[0] == "'":
        if len(stripped) < 2 or stripped[-1] != "'":
            raise ValueError("unclosed single-quoted YAML scalar")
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
    if stripped[0] in {"[", "{"}:
        raise ValueError("unsupported inline collection syntax in frontmatter")
    return stripped

def _fallback_parse_yaml_mapping(raw_yaml: str) -> dict[str, object]:
    """Minimal safe parser for flat keys and dash lists when PyYAML is unavailable."""
    parsed: dict[str, object] = {}
    current_list_key: str | None = None
    for raw_line in raw_yaml.splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if current_list_key is not None and re.match(r"^[ \t]*-\s+", raw_line):
            item_raw = re.sub(r"^[ \t]*-\s+", "", raw_line)
            target = parsed.get(current_list_key)
            if isinstance(target, list):
                target.append(_fallback_parse_scalar(item_raw))
            continue
        current_list_key = None
        if ":" not in raw_line:
            raise ValueError(f"invalid YAML mapping line: {stripped[:40]}")
        key, value = raw_line.split(":", 1)
        clean_key = key.strip()
        if not clean_key:
            raise ValueError("empty YAML mapping key")
        clean_val = value.strip()
        if not clean_val:
            parsed[clean_key] = []
            current_list_key = clean_key
        elif clean_val == "[]":
            parsed[clean_key] = []
        else:
            parsed[clean_key] = _fallback_parse_scalar(clean_val)
    return parsed

def _parse_frontmatter_yaml(raw_yaml: str) -> dict[str, object]:
    if _yaml is not None:
        try:
            parsed = _yaml.safe_load(raw_yaml)
        except Exception as exc:
            raise ValueError(f"YAML Frontmatter 解析失败：{exc}") from exc
    else:  # pragma: no cover - fallback when PyYAML is not installed
        try:
            parsed = _fallback_parse_yaml_mapping(raw_yaml)
        except ValueError as exc:
            raise ValueError(f"YAML Frontmatter 解析失败：{exc}") from exc
    if not isinstance(parsed, dict):
        raise ValueError("YAML Frontmatter 必须为键值对映射")
    return {str(k): v for k, v in parsed.items()}

def _parse_yaml_bool(
    value: object,
    *,
    default: bool,
    field_name: str,
    errors: list[str],
) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        low = value.strip().lower()
        if low in {"true", "yes", "on", "1"}:
            return True
        if low in {"false", "no", "off", "0"}:
            return False
    errors.append(f"YAML Frontmatter 字段 {field_name} 必须为布尔值（true/false）")
    return default

def _parse_yaml_int(
    value: object,
    *,
    default: int,
    field_name: str,
    min_value: int,
    max_value: int,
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
        parsed = int(value.strip())
    if parsed is None:
        errors.append(f"字段 {field_name} 必须为整数")
        return default
    if parsed < min_value:
        errors.append(f"字段 {field_name} 不能小于 {min_value}")
        return default
    if parsed > max_value:
        errors.append(f"字段 {field_name} 不能大于 {max_value}")
        return default
    return parsed

def _parse_regex_list(
    value: object,
    *,
    field_name: str,
    errors: list[str],
    default: Sequence[str] = (),
    required: bool = False,
) -> list[str]:
    if value is None and not required:
        return list(default)
    if not isinstance(value, list):
        errors.append(f"字段 {field_name} 必须为正则字符串列表")
        return []
    if required and not value:
        errors.append(f"字段 {field_name} 不能为空列表")
    result: list[str] = []
    for idx, item in enumerate(value):
        if isinstance(item, bool) or not isinstance(item, str):
            errors.append(f"字段 {field_name}[{idx}] 必须为字符串")
            continue
        ok, reason = validate_filter_regex(item)
        if not ok:
            errors.append(f"字段 {field_name}[{idx}] 正则无效或存在安全风险：{reason}")
            continue
        result.append(item)
    return result

def _parse_str_list(
    value: object,
    *,
    field_name: str,
    errors: list[str],
    default: Sequence[str] = (),
    lowercase: bool = False,
    required: bool = False,
) -> list[str]:
    if value is None and not required:
        return list(default)
    if not isinstance(value, list):
        errors.append(f"字段 {field_name} 必须为字符串列表")
        return []
    if required and not value:
        errors.append(f"字段 {field_name} 不能为空列表")
    result: list[str] = []
    for idx, item in enumerate(value):
        if isinstance(item, bool) or not isinstance(item, str):
            errors.append(f"字段 {field_name}[{idx}] 必须为字符串")
            continue
        if "\n" in item or "\r" in item:
            errors.append(f"字段 {field_name}[{idx}] 不允许包含换行符")
            continue
        cleaned = item.strip()
        if not cleaned:
            errors.append(f"字段 {field_name}[{idx}] 不能为空")
            continue
        if _DANGEROUS_HTML_TAG_RE.search(cleaned):
            errors.append(f"字段 {field_name}[{idx}] 包含不安全的 HTML 标签")
            continue
        result.append(cleaned.lower() if lowercase else cleaned)
    return result

def _parse_required_single_line_str(
    value: object,
    *,
    field_name: str,
    max_len: int,
    errors: list[str],
) -> str:
    if not isinstance(value, str) or not value.strip():
        errors.append(f"字段 {field_name} 不能为空")
        return ""
    if "\n" in value or "\r" in value:
        errors.append(f"字段 {field_name} 不允许包含换行符")
        return ""
    cleaned = value.strip()
    if len(cleaned) > max_len:
        errors.append(f"字段 {field_name} 过长（上限 {max_len} 字符）")
        return ""
    if _DANGEROUS_HTML_TAG_RE.search(cleaned):
        errors.append(f"字段 {field_name} 包含不安全的 HTML 标签")
        return ""
    return cleaned

def _normalize_config_for_compare(config: Mapping[str, Any]) -> dict[str, Any]:
    normalized: dict[str, Any] = {}
    for key, val in config.items():
        if isinstance(val, list):
            normalized[key] = list(val)
        elif isinstance(val, tuple):
            normalized[key] = list(val)
        else:
            normalized[key] = val
    return normalized

def _validate_learned_guardrails_config(
    meta: Mapping[str, object],
    errors: list[str],
) -> dict[str, Any]:
    spec_default = SYSTEM_POLICY_MAP["learned_guardrails"].default_config
    min_pattern_len = _parse_yaml_int(
        meta.get("min_pattern_len"),
        default=int(spec_default["min_pattern_len"]),
        field_name="min_pattern_len",
        min_value=1,
        max_value=20,
        errors=errors,
    )
    max_pattern_len = _parse_yaml_int(
        meta.get("max_pattern_len"),
        default=int(spec_default["max_pattern_len"]),
        field_name="max_pattern_len",
        min_value=1,
        max_value=200,
        errors=errors,
    )
    if max_pattern_len < min_pattern_len:
        errors.append(
            f"字段 max_pattern_len（{max_pattern_len}）不能小于 min_pattern_len（{min_pattern_len}）"
        )
    max_regex_len = _parse_yaml_int(
        meta.get("max_regex_len"),
        default=int(spec_default["max_regex_len"]),
        field_name="max_regex_len",
        min_value=10,
        max_value=2000,
        errors=errors,
    )
    personal_case_patterns = _parse_regex_list(
        meta.get("personal_case_patterns", spec_default["personal_case_patterns"]),
        field_name="personal_case_patterns",
        errors=errors,
        required=True,
    )
    hard_safety_block_patterns = _parse_regex_list(
        meta.get("hard_safety_block_patterns", spec_default["hard_safety_block_patterns"]),
        field_name="hard_safety_block_patterns",
        errors=errors,
        required=True,
    )
    incident_or_error_block_patterns = _parse_regex_list(
        meta.get("incident_or_error_block_patterns", spec_default["incident_or_error_block_patterns"]),
        field_name="incident_or_error_block_patterns",
        errors=errors,
        required=True,
    )
    return {
        "min_pattern_len": min_pattern_len,
        "max_pattern_len": max_pattern_len,
        "max_regex_len": max_regex_len,
        "personal_case_patterns": personal_case_patterns,
        "hard_safety_block_patterns": hard_safety_block_patterns,
        "incident_or_error_block_patterns": incident_or_error_block_patterns,
    }

def _validate_preset_redaction_config(
    meta: Mapping[str, object],
    errors: list[str],
) -> dict[str, Any]:
    spec_default = SYSTEM_POLICY_MAP["preset_and_redaction_guardrails"].default_config
    official_phone_patterns = _parse_regex_list(
        meta.get("official_phone_patterns"),
        field_name="official_phone_patterns",
        errors=errors,
    )
    raw_eval_phones = meta.get("eval_preserve_phone_patterns")
    if raw_eval_phones is None:
        eval_preserve_phone_patterns = list(official_phone_patterns)
    else:
        eval_preserve_phone_patterns = _parse_regex_list(
            raw_eval_phones,
            field_name="eval_preserve_phone_patterns",
            errors=errors,
        )

    raw_emails = _parse_str_list(
        meta.get("official_emails"),
        field_name="official_emails",
        errors=errors,
        lowercase=True,
    )
    official_emails: list[str] = []
    for idx, email in enumerate(raw_emails):
        if "@" not in email or any(ch.isspace() for ch in email):
            errors.append(f"字段 official_emails[{idx}] 不是有效的邮箱地址：{email}")
            continue
        official_emails.append(email)

    raw_domains = _parse_str_list(
        meta.get("official_email_domains"),
        field_name="official_email_domains",
        errors=errors,
        lowercase=True,
    )
    official_email_domains: list[str] = []
    for idx, dom in enumerate(raw_domains):
        clean_dom = dom.lstrip("@")
        if not clean_dom or "@" in clean_dom or any(ch.isspace() for ch in clean_dom):
            errors.append(f"字段 official_email_domains[{idx}] 不是有效的邮箱域名：{dom}")
            continue
        official_email_domains.append(clean_dom)

    raw_prefixes = _parse_str_list(
        meta.get("official_email_domain_prefixes"),
        field_name="official_email_domain_prefixes",
        errors=errors,
        lowercase=True,
    )
    official_email_domain_prefixes: list[str] = []
    for idx, entry in enumerate(raw_prefixes):
        if entry.count("@") != 1 or any(ch.isspace() for ch in entry):
            errors.append(
                f"字段 official_email_domain_prefixes[{idx}] 必须为「前缀@域名」格式：{entry}"
            )
            continue
        prefix, _, domain = entry.partition("@")
        if not prefix or not domain:
            errors.append(
                f"字段 official_email_domain_prefixes[{idx}] 必须同时包含非空前缀与域名：{entry}"
            )
            continue
        official_email_domain_prefixes.append(f"{prefix}@{domain}")

    one_off_phrases = _parse_str_list(
        meta.get("one_off_phrases", spec_default["one_off_phrases"]),
        field_name="one_off_phrases",
        errors=errors,
        required=True,
    )
    return {
        "official_phone_patterns": official_phone_patterns,
        "eval_preserve_phone_patterns": eval_preserve_phone_patterns,
        "official_emails": official_emails,
        "official_email_domains": official_email_domains,
        "official_email_domain_prefixes": official_email_domain_prefixes,
        "one_off_phrases": one_off_phrases,
    }

def _validate_article_cleaning_config(
    meta: Mapping[str, object],
    errors: list[str],
) -> dict[str, Any]:
    chrome_patterns = _parse_regex_list(
        meta.get("chrome_patterns"),
        field_name="chrome_patterns",
        errors=errors,
    )
    unambiguous_credit_roles = _parse_str_list(
        meta.get("unambiguous_credit_roles"),
        field_name="unambiguous_credit_roles",
        errors=errors,
    )
    casual_paren_fillers = _parse_str_list(
        meta.get("casual_paren_fillers"),
        field_name="casual_paren_fillers",
        errors=errors,
    )
    plain_list_headings = _parse_str_list(
        meta.get("plain_list_headings"),
        field_name="plain_list_headings",
        errors=errors,
    )
    excluded_pseudo_headings = _parse_str_list(
        meta.get("excluded_pseudo_headings"),
        field_name="excluded_pseudo_headings",
        errors=errors,
    )
    return {
        "chrome_patterns": chrome_patterns,
        "unambiguous_credit_roles": unambiguous_credit_roles,
        "casual_paren_fillers": casual_paren_fillers,
        "plain_list_headings": plain_list_headings,
        "excluded_pseudo_headings": excluded_pseudo_headings,
    }

def _validate_site_branding_config(
    meta: Mapping[str, object],
    errors: list[str],
) -> dict[str, Any]:
    site_name = _parse_required_single_line_str(
        meta.get("site_name"),
        field_name="site_name",
        max_len=200,
        errors=errors,
    )
    organization_name = _parse_required_single_line_str(
        meta.get("organization_name"),
        field_name="organization_name",
        max_len=200,
        errors=errors,
    )
    footer_brand = _parse_required_single_line_str(
        meta.get("footer_brand"),
        field_name="footer_brand",
        max_len=200,
        errors=errors,
    )
    login_title = _parse_required_single_line_str(
        meta.get("login_title"),
        field_name="login_title",
        max_len=200,
        errors=errors,
    )
    default_source_url = _parse_required_single_line_str(
        meta.get("default_source_url"),
        field_name="default_source_url",
        max_len=500,
        errors=errors,
    )
    if default_source_url:
        parsed_url = urlparse(default_source_url)
        if parsed_url.scheme not in {"http", "https"} or not parsed_url.netloc:
            errors.append("字段 default_source_url 必须为有效的 http/https URL")

    long_citation_with_section = _parse_required_single_line_str(
        meta.get("long_citation_with_section"),
        field_name="long_citation_with_section",
        max_len=500,
        errors=errors,
    )
    if long_citation_with_section:
        if "{source_url}" not in long_citation_with_section:
            errors.append("字段 long_citation_with_section 必须包含占位符 {source_url}")
        if "{section_title}" not in long_citation_with_section:
            errors.append("字段 long_citation_with_section 必须包含占位符 {section_title}")

    long_citation_url_only = _parse_required_single_line_str(
        meta.get("long_citation_url_only"),
        field_name="long_citation_url_only",
        max_len=500,
        errors=errors,
    )
    if long_citation_url_only and "{source_url}" not in long_citation_url_only:
        errors.append("字段 long_citation_url_only 必须包含占位符 {source_url}")

    return {
        "site_name": site_name,
        "organization_name": organization_name,
        "footer_brand": footer_brand,
        "login_title": login_title,
        "default_source_url": default_source_url,
        "long_citation_with_section": long_citation_with_section,
        "long_citation_url_only": long_citation_url_only,
    }

def _validate_custom_policy_config(
    meta: Mapping[str, object],
    errors: list[str],
) -> dict[str, Any]:
    config: dict[str, Any] = {}
    for key, raw_val in meta.items():
        if key in _CORE_METADATA_KEYS:
            continue
        if key == "patterns" or key.endswith("_patterns"):
            config[key] = _parse_regex_list(raw_val, field_name=key, errors=errors)
        else:
            config[key] = raw_val
    return config

def _compile_learned_guardrails(config: Mapping[str, Any]) -> LearnedGuardrailsConfig:
    return LearnedGuardrailsConfig(
        min_pattern_len=int(config["min_pattern_len"]),
        max_pattern_len=int(config["max_pattern_len"]),
        max_regex_len=int(config["max_regex_len"]),
        personal_case_regexes=tuple(re.compile(p) for p in config.get("personal_case_patterns", ())),
        hard_safety_block_regexes=tuple(
            re.compile(p) for p in config.get("hard_safety_block_patterns", ())
        ),
        incident_or_error_block_regexes=tuple(
            re.compile(p) for p in config.get("incident_or_error_block_patterns", ())
        ),
    )

def _compile_preset_redaction(config: Mapping[str, Any]) -> PresetRedactionGuardrailsConfig:
    prefix_pairs: list[tuple[str, str]] = []
    for raw_entry in config.get("official_email_domain_prefixes", ()):
        entry = str(raw_entry).strip().lower()
        local_prefix, _, domain = entry.partition("@")
        if local_prefix and domain:
            prefix_pairs.append((local_prefix, domain))

    return PresetRedactionGuardrailsConfig(
        official_phone_regexes=tuple(
            re.compile(p) for p in config.get("official_phone_patterns", ())
        ),
        eval_preserve_phone_regexes=tuple(
            re.compile(p) for p in config.get("eval_preserve_phone_patterns", ())
        ),
        official_emails=frozenset(
            str(e).strip().lower() for e in config.get("official_emails", ()) if str(e).strip()
        ),
        official_email_domains=frozenset(
            str(d).strip().lower().lstrip("@")
            for d in config.get("official_email_domains", ())
            if str(d).strip()
        ),
        official_email_domain_prefixes=tuple(prefix_pairs),
        one_off_phrases=tuple(str(p) for p in config.get("one_off_phrases", ()) if str(p)),
    )

def _compile_article_cleaning(config: Mapping[str, Any]) -> ArticleCleaningConfig:
    fillers = _dedupe_preserve_order(
        str(item).strip() for item in config.get("casual_paren_fillers", ()) if str(item).strip()
    )
    if fillers:
        escaped_group = "|".join(re.escape(item) for item in sorted(fillers, key=len, reverse=True))
        filler_re: re.Pattern[str] | None = re.compile(rf"^(?:{escaped_group})[!！~～]*$")
    else:
        filler_re = None

    return ArticleCleaningConfig(
        chrome_regexes=tuple(
            re.compile(p, re.IGNORECASE) for p in config.get("chrome_patterns", ())
        ),
        unambiguous_credit_roles=frozenset(
            str(r).strip() for r in config.get("unambiguous_credit_roles", ()) if str(r).strip()
        ),
        casual_paren_filler_re=filler_re,
        plain_list_headings=frozenset(
            str(h).strip() for h in config.get("plain_list_headings", ()) if str(h).strip()
        ),
        excluded_pseudo_headings=frozenset(
            str(h).strip() for h in config.get("excluded_pseudo_headings", ()) if str(h).strip()
        ),
    )

def _compile_site_branding(config: Mapping[str, Any]) -> SiteBrandingConfig:
    return SiteBrandingConfig(
        site_name=str(config["site_name"]),
        organization_name=str(config["organization_name"]),
        footer_brand=str(config["footer_brand"]),
        login_title=str(config["login_title"]),
        default_source_url=str(config["default_source_url"]),
        long_citation_with_section=str(config["long_citation_with_section"]),
        long_citation_url_only=str(config["long_citation_url_only"]),
    )

def _emit_yaml_field(lines: list[str], key: str, value: object) -> None:
    if isinstance(value, bool):
        lines.append(f"{key}: {'true' if value else 'false'}")
    elif isinstance(value, int):
        lines.append(f"{key}: {value}")
    elif isinstance(value, (list, tuple)):
        if not value:
            lines.append(f"{key}: []")
        elif all(isinstance(item, (str, int, float, bool)) for item in value):
            lines.append(f"{key}:")
            for item in value:
                lines.append(f"  - {json.dumps(item, ensure_ascii=False)}")
        elif _yaml is not None:
            dumped = _yaml.safe_dump({key: list(value)}, allow_unicode=True, sort_keys=False).rstrip()
            lines.extend(dumped.splitlines())
        else:
            lines.append(f"{key}: {json.dumps(list(value), ensure_ascii=False)}")
    elif isinstance(value, Mapping):
        if _yaml is not None:
            dumped = _yaml.safe_dump({key: dict(value)}, allow_unicode=True, sort_keys=False).rstrip()
            lines.extend(dumped.splitlines())
        else:
            lines.append(f"{key}: {json.dumps(dict(value), ensure_ascii=False)}")
    elif value is None:
        lines.append(f"{key}: null")
    else:
        lines.append(f"{key}: {json.dumps(str(value), ensure_ascii=False)}")
