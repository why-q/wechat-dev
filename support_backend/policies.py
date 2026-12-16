"""Dynamic Markdown policy catalog, validator, typed config builders, and atomic persistence."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
from typing import Any
from urllib.parse import urlparse

from .filter_rules import validate_filter_regex
from .shared import FRONTMATTER_RE, atomic_write_text

try:
    import yaml as _yaml
except ModuleNotFoundError:  # pragma: no cover - fallback when PyYAML is unavailable
    _yaml = None

MAX_POLICY_FILE_BYTES = 64 * 1024

_POLICY_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,47}$")
_DANGEROUS_HTML_TAG_RE = re.compile(
    r"<\s*/?\s*(?:script|iframe|style|object|embed)(?:[\s/>]|$)",
    re.IGNORECASE,
)
_PUBLIC_URL_RE = re.compile(r"https?://[A-Za-z0-9._~:/?#\[\]!$&'+;=%-]+", re.IGNORECASE)
_EMAIL_MATCH_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_CITATION_PLACEHOLDER_RE = re.compile(r"\{source_url\}|\{section_title\}")

_CORE_METADATA_KEYS = frozenset({"id", "title", "slot", "required", "enabled", "description"})


@dataclass(frozen=True, slots=True)
class SystemPolicySpec:
    """Canonical specification for one required system policy Markdown document."""

    policy_id: str
    title: str
    slot: str
    description: str
    default_config: dict[str, Any]
    default_notes: str = ""


SYSTEM_POLICY_SPECS: tuple[SystemPolicySpec, ...] = (
    SystemPolicySpec(
        policy_id="learned_guardrails",
        title="自学习规则护栏",
        slot="learned_guardrails",
        description="限制自学习路由规则的长度边界、个人隐私/个案表达拦截词及安全/故障阻断词",
        default_config={
            "min_pattern_len": 2,
            "max_pattern_len": 18,
            "max_regex_len": 120,
            "personal_case_patterns": [
                r"(?:学号|卡号|借书证|借阅证|一卡通|手机号|帮我查|查一下我|我的书|我借的|我昨天|我今天|我刚才|已还|扣了我|退费|免罚)",
            ],
            "hard_safety_block_patterns": [
                r"(?:救命|快来人|110|119|120|报警|着火|起火|失火|火灾|冒烟|浓烟|爆管|漏水|漏电|触电|"
                r"晕倒|昏倒|昏迷|休克|抽搐|出血|流血|受伤|摔伤|打架|斗殴|持刀|袭击|骚扰|偷拍|猝死|心脏病|"
                r"被锁|反锁|被困|出不去|出不来)",
            ],
            "incident_or_error_block_patterns": [
                r"(?:报错|失败|不行|不了|打不开|扫不了|连不上|登不上|进不去|投诉|举报|占座|占位|扣费|扣钱|罚款|罚钱|丢失|遗失|坏了|故障|退钱)",
            ],
        },
        default_notes="用于控制反馈增强自学习模块的准入与安全护栏；不可停用或删除。",
    ),
    SystemPolicySpec(
        policy_id="preset_and_redaction_guardrails",
        title="预设与脱敏护栏",
        slot="preset_and_redaction_guardrails",
        description="定义可保留的馆方公开电话、官方邮箱白名单、一次性人工个案措辞及评测导出保留电话模式",
        default_config={
            "official_phone_patterns": [
                r"(?<!\d)0754[- \t]*\d{4}[- \t]*\d{4}(?!\d)",
                r"(?<!\d)8650[- \t]?\d{4}(?!\d)",
            ],
            "eval_preserve_phone_patterns": [
                r"(?<!\d)(?:0754[-—―\s]*)?8650[-—―\s]?\d{4}(?!\d)",
            ],
            "official_emails": [
                "o_refslib@stu.edu.cn",
                "o_lib@stu.edu.cn",
                "lib@stu.edu.cn",
                "library@stu.edu.cn",
                "refslib@stu.edu.cn",
                "stunic@stu.edu.cn",
            ],
            "official_email_domains": [
                "lib.stu.edu.cn",
            ],
            "official_email_domain_prefixes": [
                "o_@stu.edu.cn",
            ],
            "one_off_phrases": [
                "已帮您",
                "已为您",
                "刚为您",
                "刚才帮您",
                "您的学号",
                "您的借阅证号",
                "已手动为您",
                "已帮同学",
                "特例为您",
            ],
        },
        default_notes="用于控制 AI 预设草稿护栏与评测脱敏导出时的公开馆方信息放行及个案措辞拦截。",
    ),
    SystemPolicySpec(
        policy_id="article_cleaning_rules",
        title="推文清洗与标题提升规则",
        slot="article_cleaning_rules",
        description="控制微信推文与 Obsidian Clipper 清洗时的平台噪音行、编校署名、口语括号后缀及伪标题提升排除词",
        default_config={
            "chrome_patterns": [
                r"^Read\s+more\.?$",
                r"^阅读原文$",
                r"^点击[“\"']?阅读原文[”\"']?[^\n]*$",
                r"^汕头大学图书馆宗旨$",
            ],
            "unambiguous_credit_roles": [
                "文案",
                "排版",
                "责编",
                "美编",
                "摄影",
                "图源",
                "审校",
                "校对",
                "初审",
                "复审",
                "终审",
                "供稿",
                "撰稿",
                "统筹",
                "监制",
            ],
            "casual_paren_fillers": [
                "超简单",
                "很简单",
                "超方便",
                "必看",
                "重点",
                "福利",
                "速看",
                "干货",
                "划重点",
                "太棒了",
                "快来看看",
                "快收藏",
                "免费参加",
                "免费参与",
                "名额有限",
                "限时福利",
            ],
            "plain_list_headings": [
                "温馨提示",
                "注意事项",
                "相关要求",
                "活动亮点",
                "参与方式",
                "预约方式",
                "签到规则",
                "联系方式",
            ],
            "excluded_pseudo_headings": [
                "图书馆",
                "汕头大学图书馆",
            ],
        },
        default_notes="用于控制微信公众号推文 HTML 转换和 Obsidian Clipper Markdown 清洗行为。",
    ),
    SystemPolicySpec(
        policy_id="site_branding",
        title="站点品牌与引用模板",
        slot="site_branding",
        description="定义管理台站点名称、机构名称、页脚与登录页标题、默认知识来源 URL 及长回复引用脚注格式",
        default_config={
            "site_name": "图书馆智能客服",
            "organization_name": "汕头大学图书馆",
            "footer_brand": "汕头大学图书馆智能客服",
            "login_title": "图书馆智能客服 · 登录工作台",
            "default_source_url": "https://www.lib.stu.edu.cn/",
            "long_citation_with_section": "具体请参考 {source_url} 下的「{section_title}」节。",
            "long_citation_url_only": "具体请参考 {source_url} 。",
        },
        default_notes="用于控制工作台品牌展示、新建向量文档默认来源链接与长回复脚注模板。",
    ),
)

SYSTEM_POLICY_MAP: dict[str, SystemPolicySpec] = {
    spec.policy_id: spec for spec in SYSTEM_POLICY_SPECS
}
REQUIRED_SYSTEM_POLICY_IDS: frozenset[str] = frozenset(SYSTEM_POLICY_MAP.keys())


@dataclass(frozen=True, slots=True)
class LearnedGuardrailsConfig:
    """Compiled configuration for `learned_guardrails`."""

    min_pattern_len: int
    max_pattern_len: int
    max_regex_len: int
    personal_case_regexes: tuple[re.Pattern[str], ...]
    hard_safety_block_regexes: tuple[re.Pattern[str], ...]
    incident_or_error_block_regexes: tuple[re.Pattern[str], ...]

    def matches_personal_case(self, text: str) -> bool:
        return any(rx.search(text) is not None for rx in self.personal_case_regexes)

    def matches_hard_safety_block(self, text: str) -> bool:
        return any(rx.search(text) is not None for rx in self.hard_safety_block_regexes)

    def matches_incident_or_error_block(self, text: str) -> bool:
        return any(rx.search(text) is not None for rx in self.incident_or_error_block_regexes)


@dataclass(frozen=True, slots=True)
class PresetRedactionGuardrailsConfig:
    """Compiled configuration for `preset_and_redaction_guardrails`."""

    official_phone_regexes: tuple[re.Pattern[str], ...]
    eval_preserve_phone_regexes: tuple[re.Pattern[str], ...]
    official_emails: frozenset[str]
    official_email_domains: frozenset[str]
    official_email_domain_prefixes: tuple[tuple[str, str], ...]
    one_off_phrases: tuple[str, ...]

    def is_official_email(self, email: str) -> bool:
        lower = str(email or "").strip().lower()
        if not lower or "@" not in lower:
            return False
        if lower in self.official_emails:
            return True
        local, _, domain = lower.partition("@")
        if domain in self.official_email_domains:
            return True
        for local_prefix, prefix_domain in self.official_email_domain_prefixes:
            if domain == prefix_domain and local.startswith(local_prefix):
                return True
        return False

    def strip_allowed_public_tokens(self, text: str) -> str:
        cleaned = _PUBLIC_URL_RE.sub(" ", text)
        for rx in self.official_phone_regexes:
            cleaned = rx.sub(" ", cleaned)
        cleaned = _EMAIL_MATCH_RE.sub(
            lambda m: " " if self.is_official_email(m.group(0)) else m.group(0),
            cleaned,
        )
        return cleaned


@dataclass(frozen=True, slots=True)
class ArticleCleaningConfig:
    """Compiled configuration for `article_cleaning_rules`."""

    chrome_regexes: tuple[re.Pattern[str], ...]
    unambiguous_credit_roles: frozenset[str]
    casual_paren_filler_re: re.Pattern[str] | None
    plain_list_headings: frozenset[str]
    excluded_pseudo_headings: frozenset[str]

    def is_chrome_line(self, plain_line: str) -> bool:
        return any(rx.match(plain_line) is not None for rx in self.chrome_regexes)

    def is_casual_paren_filler(self, paren_text: str) -> bool:
        if self.casual_paren_filler_re is None:
            return False
        return self.casual_paren_filler_re.match(paren_text) is not None


@dataclass(frozen=True, slots=True)
class SiteBrandingConfig:
    """Configuration for `site_branding` with injection-safe citation formatting."""

    site_name: str
    organization_name: str
    footer_brand: str
    login_title: str
    default_source_url: str
    long_citation_with_section: str
    long_citation_url_only: str

    def format_long_citation(self, source_url: str, section_title: str) -> str:
        clean_url = str(source_url or "").strip()
        clean_section = str(section_title or "").strip()
        if not clean_url:
            return ""
        if clean_section:
            replacements = {
                "{source_url}": clean_url,
                "{section_title}": clean_section,
            }
            return _CITATION_PLACEHOLDER_RE.sub(
                lambda m: replacements[m.group(0)],
                self.long_citation_with_section,
            )
        return self.long_citation_url_only.replace("{source_url}", clean_url)


@dataclass(frozen=True, slots=True)
class PolicyDocument:
    """A single policy document loaded from Markdown or built-in system default."""

    policy_id: str
    title: str
    slot: str
    required: bool
    enabled: bool
    description: str
    config: dict[str, Any]
    notes: str
    source_path: Path | None
    is_custom: bool
    is_modified_from_default: bool
    raw_markdown: str


@dataclass(frozen=True, slots=True)
class PolicyLoadError:
    """Isolated load/validation error for a single policy Markdown file."""

    filename: str
    error: str


@dataclass(frozen=True, slots=True)
class PolicyMarkdownValidation:
    """Structured validation outcome for a policy Markdown payload."""

    ok: bool
    policy_id: str
    title: str
    slot: str
    required: bool
    enabled: bool
    description: str
    config: dict[str, Any]
    notes: str
    errors: tuple[str, ...]
    warnings: tuple[str, ...]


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


def render_policy_markdown(
    *,
    policy_id: str,
    title: str,
    slot: str = "custom",
    required: bool = False,
    enabled: bool = True,
    description: str = "",
    config: Mapping[str, Any] | None = None,
    notes: str = "",
) -> str:
    """Render a policy Markdown file with JSON-quoted YAML frontmatter."""
    clean_id = str(policy_id).strip()
    clean_title = str(title).strip()
    is_system = clean_id in REQUIRED_SYSTEM_POLICY_IDS
    if is_system:
        clean_slot = clean_id
        effective_required = True
    else:
        clean_slot = str(slot).strip() or "custom"
        effective_required = bool(required)
    effective_enabled = bool(enabled)
    clean_description = str(description).strip()
    clean_notes = _normalize_newlines(str(notes)).strip()

    lines: list[str] = [
        "---",
        f"id: {json.dumps(clean_id, ensure_ascii=False)}",
        f"title: {json.dumps(clean_title, ensure_ascii=False)}",
        f"slot: {json.dumps(clean_slot, ensure_ascii=False)}",
        f"required: {'true' if effective_required else 'false'}",
        f"enabled: {'true' if effective_enabled else 'false'}",
        f"description: {json.dumps(clean_description, ensure_ascii=False)}",
    ]

    cfg_map = dict(config or {})
    if is_system:
        spec = SYSTEM_POLICY_MAP[clean_id]
        emitted_keys: set[str] = set()
        for key in spec.default_config:
            if key in cfg_map:
                _emit_yaml_field(lines, key, cfg_map[key])
                emitted_keys.add(key)
            else:
                _emit_yaml_field(lines, key, spec.default_config[key])
                emitted_keys.add(key)
        for key, val in cfg_map.items():
            if key not in emitted_keys and key not in _CORE_METADATA_KEYS:
                _emit_yaml_field(lines, key, val)
    else:
        for key, val in cfg_map.items():
            if key not in _CORE_METADATA_KEYS:
                _emit_yaml_field(lines, key, val)

    lines.append("---")
    frontmatter = "\n".join(lines)
    if clean_notes:
        return f"{frontmatter}\n\n{clean_notes}\n"
    return f"{frontmatter}\n"


def validate_policy_markdown(
    raw_markdown: str,
    *,
    expected_policy_id: str | None = None,
    existing_ids: Iterable[str] = (),
    allow_overwrite: bool = False,
) -> PolicyMarkdownValidation:
    """Validate raw Markdown for a required system or optional custom policy document."""
    if not isinstance(raw_markdown, str) or not raw_markdown.strip():
        return PolicyMarkdownValidation(
            ok=False,
            policy_id="",
            title="",
            slot="custom",
            required=False,
            enabled=True,
            description="",
            config={},
            notes="",
            errors=("策略 Markdown 内容不能为空",),
            warnings=(),
        )

    raw_bytes = len(raw_markdown.encode("utf-8"))
    if raw_bytes > MAX_POLICY_FILE_BYTES:
        return PolicyMarkdownValidation(
            ok=False,
            policy_id="",
            title="",
            slot="custom",
            required=False,
            enabled=True,
            description="",
            config={},
            notes="",
            errors=(f"策略文件过大（当前 {raw_bytes} 字节，上限 {MAX_POLICY_FILE_BYTES} 字节）",),
            warnings=(),
        )

    errors: list[str] = []
    warnings: list[str] = []

    if _DANGEROUS_HTML_TAG_RE.search(raw_markdown) is not None:
        errors.append("策略内容包含不安全的 HTML 标签（禁止 script/iframe/style/object/embed）")

    normalized = _normalize_newlines(raw_markdown.lstrip("\ufeff"))
    match = FRONTMATTER_RE.match(normalized)
    if match is None:
        if normalized.startswith("---"):
            errors.append("YAML Frontmatter 缺少有效的结束分隔符（---）")
        else:
            errors.append("缺少 YAML Frontmatter（需在文件开头以 --- 包裹头部元数据）")
        return PolicyMarkdownValidation(
            ok=False,
            policy_id="",
            title="",
            slot="custom",
            required=False,
            enabled=True,
            description="",
            config={},
            notes=normalized.strip(),
            errors=tuple(errors),
            warnings=tuple(warnings),
        )

    raw_yaml = match.group(1) or ""
    notes = normalized[match.end() :].strip()

    if not raw_yaml.strip():
        errors.append("YAML Frontmatter 不能为空")
        return PolicyMarkdownValidation(
            ok=False,
            policy_id="",
            title="",
            slot="custom",
            required=False,
            enabled=True,
            description="",
            config={},
            notes=notes,
            errors=tuple(errors),
            warnings=tuple(warnings),
        )

    try:
        meta = _parse_frontmatter_yaml(raw_yaml)
    except ValueError as exc:
        errors.append(str(exc))
        return PolicyMarkdownValidation(
            ok=False,
            policy_id="",
            title="",
            slot="custom",
            required=False,
            enabled=True,
            description="",
            config={},
            notes=notes,
            errors=tuple(errors),
            warnings=tuple(warnings),
        )

    raw_id = meta.get("id")
    policy_id = ""
    if not isinstance(raw_id, str) or not raw_id.strip():
        errors.append("YAML Frontmatter 缺少有效的 id 字段")
    else:
        policy_id = raw_id.strip()
        if not _POLICY_ID_RE.match(policy_id):
            errors.append(
                "策略 id 格式无效（仅允许 2–48 位小写字母、数字、下划线或连字符，且需以字母或数字开头）"
            )

    if expected_policy_id is not None:
        expected_clean = str(expected_policy_id).strip()
        if expected_clean and policy_id and policy_id != expected_clean:
            errors.append(f"策略 id（{policy_id}）与目标策略 id（{expected_clean}）不一致")

    existing_set = {str(item).strip() for item in existing_ids if str(item).strip()}
    if policy_id and not allow_overwrite and policy_id in existing_set:
        errors.append(f"策略 id 已存在：{policy_id}")

    raw_title = meta.get("title")
    title = ""
    if not isinstance(raw_title, str) or not raw_title.strip():
        errors.append("YAML Frontmatter 缺少有效的 title 字段")
    elif "\n" in raw_title or "\r" in raw_title:
        errors.append("策略标题 title 不允许包含换行符")
    else:
        title = raw_title.strip()
        if len(title) > 120:
            errors.append("策略标题 title 过长（上限 120 字符）")

    raw_description = meta.get("description")
    description = ""
    if raw_description is None:
        description = ""
    elif isinstance(raw_description, str):
        description = raw_description.strip()
        if len(description) > 500:
            errors.append("策略说明 description 过长（上限 500 字符）")
    else:
        errors.append("YAML Frontmatter 字段 description 必须为字符串")

    is_system = policy_id in REQUIRED_SYSTEM_POLICY_IDS
    enabled = _parse_yaml_bool(
        meta.get("enabled"),
        default=True,
        field_name="enabled",
        errors=errors,
    )
    raw_required = meta.get("required")
    parsed_required = _parse_yaml_bool(
        raw_required,
        default=is_system,
        field_name="required",
        errors=errors,
    )

    raw_slot = meta.get("slot")
    parsed_slot = ""
    if raw_slot is None:
        parsed_slot = ""
    elif isinstance(raw_slot, str):
        parsed_slot = raw_slot.strip()
    else:
        errors.append("YAML Frontmatter 字段 slot 必须为字符串")

    if is_system:
        slot = policy_id
        required = True
        if parsed_slot and parsed_slot != policy_id:
            warnings.append(f"系统策略 slot 已强制归位为 {policy_id}")
        if raw_required is not None and not parsed_required:
            warnings.append("系统必需策略已强制标记为 required: true")
        if not enabled:
            errors.append("系统必需策略不可停用")
    else:
        required = False
        if raw_required is not None and parsed_required:
            warnings.append("自定义策略不可标记为系统必需，已自动设为 required: false")
        if not parsed_slot:
            slot = "custom"
        elif parsed_slot in REQUIRED_SYSTEM_POLICY_IDS:
            errors.append(f"自定义策略不可占用系统必需槽位：{parsed_slot}")
            slot = "custom"
        else:
            slot = parsed_slot

    config: dict[str, Any] = {}
    if policy_id == "learned_guardrails":
        config = _validate_learned_guardrails_config(meta, errors)
    elif policy_id == "preset_and_redaction_guardrails":
        config = _validate_preset_redaction_config(meta, errors)
    elif policy_id == "article_cleaning_rules":
        config = _validate_article_cleaning_config(meta, errors)
    elif policy_id == "site_branding":
        config = _validate_site_branding_config(meta, errors)
    else:
        config = _validate_custom_policy_config(meta, errors)

    return PolicyMarkdownValidation(
        ok=not errors,
        policy_id=policy_id,
        title=title,
        slot=slot,
        required=required,
        enabled=enabled,
        description=description,
        config=config,
        notes=notes,
        errors=tuple(errors),
        warnings=tuple(warnings),
    )


def _build_system_fallback_doc(spec: SystemPolicySpec) -> PolicyDocument:
    default_cfg = _normalize_config_for_compare(spec.default_config)
    raw_markdown = render_policy_markdown(
        policy_id=spec.policy_id,
        title=spec.title,
        slot=spec.slot,
        required=True,
        enabled=True,
        description=spec.description,
        config=default_cfg,
        notes=spec.default_notes,
    )
    return PolicyDocument(
        policy_id=spec.policy_id,
        title=spec.title,
        slot=spec.slot,
        required=True,
        enabled=True,
        description=spec.description,
        config=default_cfg,
        notes=spec.default_notes,
        source_path=None,
        is_custom=False,
        is_modified_from_default=False,
        raw_markdown=raw_markdown,
    )


class PolicyCatalog:
    """In-memory catalog of system and custom policy Markdown documents."""

    def __init__(
        self,
        policies: Sequence[PolicyDocument],
        *,
        load_errors: Sequence[PolicyLoadError] = (),
    ) -> None:
        system_by_id: dict[str, PolicyDocument] = {}
        custom_docs: list[PolicyDocument] = []
        seen_ids: set[str] = set()

        for doc in policies:
            if doc.policy_id in seen_ids:
                continue
            seen_ids.add(doc.policy_id)
            if doc.policy_id in REQUIRED_SYSTEM_POLICY_IDS:
                system_by_id[doc.policy_id] = doc
            else:
                custom_docs.append(doc)

        for spec in SYSTEM_POLICY_SPECS:
            if spec.policy_id not in system_by_id:
                system_by_id[spec.policy_id] = _build_system_fallback_doc(spec)

        ordered_system = [system_by_id[spec.policy_id] for spec in SYSTEM_POLICY_SPECS]
        ordered_custom = sorted(custom_docs, key=lambda doc: (doc.title, doc.policy_id))

        self._system_policies: tuple[PolicyDocument, ...] = tuple(ordered_system)
        self._custom_policies: tuple[PolicyDocument, ...] = tuple(ordered_custom)
        self._policies: tuple[PolicyDocument, ...] = self._system_policies + self._custom_policies
        self._by_id: dict[str, PolicyDocument] = {doc.policy_id: doc for doc in self._policies}
        self._load_errors: tuple[PolicyLoadError, ...] = tuple(load_errors)

        self._learned_guardrails = _compile_learned_guardrails(
            self._by_id["learned_guardrails"].config
        )
        self._preset_and_redaction_guardrails = _compile_preset_redaction(
            self._by_id["preset_and_redaction_guardrails"].config
        )
        self._article_cleaning_rules = _compile_article_cleaning(
            self._by_id["article_cleaning_rules"].config
        )
        self._site_branding = _compile_site_branding(
            self._by_id["site_branding"].config
        )

    @classmethod
    def default(cls) -> "PolicyCatalog":
        """Build the canonical default PolicyCatalog in memory without reading disk."""
        return cls([_build_system_fallback_doc(spec) for spec in SYSTEM_POLICY_SPECS], load_errors=())

    @classmethod
    def from_dir(cls, policies_dir: Path | None) -> "PolicyCatalog":
        """Load policies from `policies_dir`, isolating bad files and guaranteeing all 4 system slots."""
        if policies_dir is None:
            return cls.default()

        dir_path = Path(policies_dir)
        if not dir_path.exists():
            return cls.default()

        if not dir_path.is_dir():
            return cls(
                [_build_system_fallback_doc(spec) for spec in SYSTEM_POLICY_SPECS],
                load_errors=(
                    PolicyLoadError(
                        filename=dir_path.name,
                        error="策略配置路径不是有效目录，已自动回退至内置默认配置",
                    ),
                ),
            )

        loaded_by_id: dict[str, PolicyDocument] = {}
        seen_ids: set[str] = set()
        load_errors: list[PolicyLoadError] = []
        errored_filenames: set[str] = set()
        errored_policy_ids: set[str] = set()

        for md_path in sorted(dir_path.glob("*.md")):
            if md_path.is_dir():
                continue
            try:
                raw_text = md_path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                load_errors.append(
                    PolicyLoadError(
                        filename=md_path.name,
                        error=f"读取策略文件失败：{exc}",
                    )
                )
                errored_filenames.add(md_path.name)
                continue

            validation = validate_policy_markdown(
                raw_text,
                existing_ids=seen_ids,
                allow_overwrite=False,
            )
            if not validation.ok:
                load_errors.append(
                    PolicyLoadError(
                        filename=md_path.name,
                        error="；".join(validation.errors) or "策略校验失败",
                    )
                )
                errored_filenames.add(md_path.name)
                if validation.policy_id:
                    errored_policy_ids.add(validation.policy_id)
                continue

            seen_ids.add(validation.policy_id)
            is_custom = validation.policy_id not in REQUIRED_SYSTEM_POLICY_IDS
            norm_cfg = _normalize_config_for_compare(validation.config)
            is_modified = False
            if not is_custom:
                default_norm = _normalize_config_for_compare(
                    SYSTEM_POLICY_MAP[validation.policy_id].default_config
                )
                is_modified = norm_cfg != default_norm

            loaded_by_id[validation.policy_id] = PolicyDocument(
                policy_id=validation.policy_id,
                title=validation.title,
                slot=validation.slot,
                required=validation.required,
                enabled=validation.enabled,
                description=validation.description,
                config=norm_cfg,
                notes=validation.notes,
                source_path=md_path,
                is_custom=is_custom,
                is_modified_from_default=is_modified,
                raw_markdown=raw_text,
            )

        final_docs: list[PolicyDocument] = []
        for spec in SYSTEM_POLICY_SPECS:
            loaded = loaded_by_id.get(spec.policy_id)
            if loaded is not None and loaded.enabled:
                final_docs.append(loaded)
                continue
            final_docs.append(_build_system_fallback_doc(spec))
            expected_filename = f"{spec.policy_id}.md"
            if (
                expected_filename not in errored_filenames
                and spec.policy_id not in errored_policy_ids
            ):
                load_errors.append(
                    PolicyLoadError(
                        filename=expected_filename,
                        error="缺少系统必需策略文件，已自动回退至内置默认配置",
                    )
                )

        for policy_id, doc in loaded_by_id.items():
            if policy_id not in REQUIRED_SYSTEM_POLICY_IDS:
                final_docs.append(doc)

        return cls(final_docs, load_errors=load_errors)

    @property
    def policies(self) -> tuple[PolicyDocument, ...]:
        return self._policies

    @property
    def system_policies(self) -> tuple[PolicyDocument, ...]:
        return self._system_policies

    @property
    def custom_policies(self) -> tuple[PolicyDocument, ...]:
        return self._custom_policies

    @property
    def load_errors(self) -> tuple[PolicyLoadError, ...]:
        return self._load_errors

    @property
    def learned_guardrails(self) -> LearnedGuardrailsConfig:
        return self._learned_guardrails

    @property
    def preset_and_redaction_guardrails(self) -> PresetRedactionGuardrailsConfig:
        return self._preset_and_redaction_guardrails

    @property
    def article_cleaning_rules(self) -> ArticleCleaningConfig:
        return self._article_cleaning_rules

    @property
    def site_branding(self) -> SiteBrandingConfig:
        return self._site_branding

    def get(self, policy_id: str) -> PolicyDocument | None:
        clean_id = str(policy_id or "").strip().lower()
        return self._by_id.get(clean_id)

    def is_overridden(self, policy_id: str) -> bool:
        """Return True when a system policy's active config differs from its built-in default."""
        clean_id = str(policy_id or "").strip().lower()
        doc = self._by_id.get(clean_id)
        if doc is None:
            return False
        return doc.is_modified_from_default

    def with_draft_override(self, doc: PolicyDocument) -> "PolicyCatalog":
        """Return a new catalog with `doc` added or replacing the same `policy_id`."""
        merged = [existing for existing in self._policies if existing.policy_id != doc.policy_id]
        merged.append(doc)
        return PolicyCatalog(merged, load_errors=self._load_errors)


def _extract_policy_id_from_raw(raw_markdown: str) -> str | None:
    normalized = _normalize_newlines(raw_markdown.lstrip("\ufeff"))
    match = FRONTMATTER_RE.match(normalized)
    if match is None:
        return None
    raw_yaml = match.group(1) or ""
    if not raw_yaml.strip():
        return None
    try:
        meta = _parse_frontmatter_yaml(raw_yaml)
    except ValueError:
        return None
    raw_id = meta.get("id")
    if isinstance(raw_id, str) and raw_id.strip():
        return raw_id.strip()
    return None


def _extract_policy_id_from_file(md_path: Path) -> str | None:
    try:
        if md_path.stat().st_size > MAX_POLICY_FILE_BYTES:
            return None
        raw = md_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    return _extract_policy_id_from_raw(raw)


def _list_existing_policy_ids(policies_dir: Path) -> set[str]:
    dir_path = Path(policies_dir)
    if not dir_path.is_dir():
        return set()
    ids: set[str] = set()
    for md_path in sorted(dir_path.glob("*.md")):
        if md_path.is_dir():
            continue
        found_id = _extract_policy_id_from_file(md_path)
        if found_id:
            ids.add(found_id)
    return ids


def _remove_stale_policy_files(directory: Path, policy_id: str, keep_path: Path) -> None:
    keep_resolved = keep_path.resolve()
    for existing in sorted(directory.glob("*.md")):
        if existing.is_dir() or existing.resolve() == keep_resolved:
            continue
        if _extract_policy_id_from_file(existing) == policy_id:
            existing.unlink(missing_ok=True)


def snapshot_policy_files(policies_dir: Path, policy_id: str) -> dict[Path, str]:
    """Capture existing policy Markdown files owned by `policy_id` for atomic rollback."""
    dir_path = Path(policies_dir)
    clean_id = str(policy_id).strip()
    snapshot: dict[Path, str] = {}
    if not clean_id or not dir_path.is_dir():
        return snapshot
    canonical_name = f"{clean_id}.md"
    for existing in sorted(dir_path.glob("*.md")):
        if existing.is_dir():
            continue
        try:
            raw = existing.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        if _extract_policy_id_from_raw(raw) == clean_id or existing.name == canonical_name:
            snapshot[existing] = raw
    return snapshot


def restore_policy_files(
    policies_dir: Path,
    policy_id: str,
    snapshot: Mapping[Path, str],
    written_path: Path | None = None,
    *,
    file_mode: int = 0o600,
    dir_mode: int = 0o700,
) -> None:
    """Restore policy Markdown files owned by `policy_id` back to `snapshot`."""
    dir_path = Path(policies_dir)
    clean_id = str(policy_id).strip()
    snapshot_resolved = {Path(p).resolve() for p in snapshot}
    if written_path is not None and Path(written_path).resolve() not in snapshot_resolved:
        Path(written_path).unlink(missing_ok=True)
    if clean_id and dir_path.is_dir():
        for existing in sorted(dir_path.glob("*.md")):
            if existing.is_dir() or existing.resolve() in snapshot_resolved:
                continue
            if _extract_policy_id_from_file(existing) == clean_id:
                existing.unlink(missing_ok=True)
    for path, content in snapshot.items():
        atomic_write_text(Path(path), content, mode=file_mode, dir_mode=dir_mode)


def _atomic_persist_policy_markdown(
    policies_dir: Path,
    *,
    policy_id: str,
    raw_markdown: str,
    expected_config: Mapping[str, Any],
    file_mode: int = 0o600,
    dir_mode: int = 0o700,
) -> tuple[PolicyMarkdownValidation, Path]:
    dir_path = Path(policies_dir)
    existed = dir_path.exists()
    dir_path.mkdir(mode=dir_mode, parents=True, exist_ok=True)
    if not existed:
        try:
            os.chmod(dir_path, dir_mode)
        except OSError:
            pass

    snapshot = snapshot_policy_files(dir_path, policy_id)
    target_path = dir_path / f"{policy_id}.md"
    content = raw_markdown if raw_markdown.endswith("\n") else f"{raw_markdown}\n"
    atomic_write_text(target_path, content, mode=file_mode, dir_mode=dir_mode)

    try:
        re_read = target_path.read_text(encoding="utf-8")
        re_check = validate_policy_markdown(
            re_read,
            expected_policy_id=policy_id,
            allow_overwrite=True,
        )
        if (
            not re_check.ok
            or re_check.policy_id != policy_id
            or _normalize_config_for_compare(re_check.config)
            != _normalize_config_for_compare(expected_config)
        ):
            raise ValueError(
                f"Written policy failed verification ({target_path}): {'；'.join(re_check.errors)}"
            )
    except Exception:
        restore_policy_files(
            dir_path,
            policy_id,
            snapshot,
            target_path,
            file_mode=file_mode,
            dir_mode=dir_mode,
        )
        raise

    _remove_stale_policy_files(dir_path, policy_id, target_path)
    return re_check, target_path


def write_policy_file(
    policies_dir: Path,
    *,
    policy_id: str,
    title: str,
    slot: str | None = None,
    required: bool | None = None,
    enabled: bool = True,
    description: str = "",
    config: Mapping[str, Any] | None = None,
    notes: str = "",
    file_mode: int = 0o600,
    dir_mode: int = 0o700,
) -> Path:
    """Atomically write `<policy_id>.md`, verify re-parse integrity, and clean stale files."""
    clean_id = str(policy_id).strip()
    is_system = clean_id in REQUIRED_SYSTEM_POLICY_IDS
    effective_slot = (
        clean_id
        if is_system
        else (str(slot).strip() if slot is not None and str(slot).strip() else "custom")
    )
    effective_required = True if is_system else False

    rendered = render_policy_markdown(
        policy_id=clean_id,
        title=title,
        slot=effective_slot,
        required=effective_required,
        enabled=enabled,
        description=description,
        config=config,
        notes=notes,
    )
    pre_check = validate_policy_markdown(
        rendered,
        expected_policy_id=clean_id,
        allow_overwrite=True,
    )
    if not pre_check.ok:
        raise ValueError("；".join(pre_check.errors) or "策略校验失败")

    _, target_path = _atomic_persist_policy_markdown(
        Path(policies_dir),
        policy_id=clean_id,
        raw_markdown=rendered,
        expected_config=pre_check.config,
        file_mode=file_mode,
        dir_mode=dir_mode,
    )
    return target_path


def save_policy_markdown(
    policies_dir: Path,
    raw_markdown: str,
    *,
    expected_policy_id: str | None = None,
    allow_overwrite: bool = False,
    file_mode: int = 0o600,
    dir_mode: int = 0o700,
) -> tuple[bool, PolicyMarkdownValidation, Path | None]:
    """Validate and atomically persist raw policy Markdown to `policies_dir`."""
    dir_path = Path(policies_dir)
    existing_ids = _list_existing_policy_ids(dir_path)
    validation = validate_policy_markdown(
        raw_markdown,
        expected_policy_id=expected_policy_id,
        existing_ids=existing_ids,
        allow_overwrite=allow_overwrite,
    )
    if not validation.ok:
        return False, validation, None

    verified, written_path = _atomic_persist_policy_markdown(
        dir_path,
        policy_id=validation.policy_id,
        raw_markdown=raw_markdown,
        expected_config=validation.config,
        file_mode=file_mode,
        dir_mode=dir_mode,
    )
    return True, verified, written_path


def delete_policy_file(policies_dir: Path, policy_id: str) -> tuple[bool, str]:
    """Delete a custom policy file; strictly refuses deleting required system policies."""
    clean_id = str(policy_id or "").strip()
    if not clean_id:
        return False, "invalid_policy_id"
    if clean_id.lower() in REQUIRED_SYSTEM_POLICY_IDS:
        return False, "system_policy_protected"
    if not _POLICY_ID_RE.match(clean_id):
        return False, "invalid_policy_id"

    dir_path = Path(policies_dir)
    if not dir_path.is_dir():
        return False, "not_found"

    matched_paths: list[Path] = []
    for md_path in sorted(dir_path.glob("*.md")):
        if md_path.is_dir():
            continue
        extracted_id = _extract_policy_id_from_file(md_path)
        if extracted_id == clean_id:
            matched_paths.append(md_path)
        elif md_path.name == f"{clean_id}.md" and extracted_id is None:
            matched_paths.append(md_path)

    if not matched_paths:
        return False, "not_found"

    for path in matched_paths:
        path.unlink(missing_ok=True)
    return True, "deleted"


def reset_system_policy_to_default(
    policies_dir: Path,
    policy_id: str,
    *,
    file_mode: int = 0o600,
    dir_mode: int = 0o700,
) -> Path:
    """Restore a required system policy on disk to its canonical built-in default."""
    clean_id = str(policy_id or "").strip().lower()
    spec = SYSTEM_POLICY_MAP.get(clean_id)
    if spec is None:
        raise ValueError(f"Unknown system policy id: {policy_id}")
    return write_policy_file(
        policies_dir,
        policy_id=spec.policy_id,
        title=spec.title,
        slot=spec.slot,
        required=True,
        enabled=True,
        description=spec.description,
        config=spec.default_config,
        notes=spec.default_notes,
        file_mode=file_mode,
        dir_mode=dir_mode,
    )
