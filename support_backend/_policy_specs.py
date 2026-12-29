"""Static data and helpers for policies."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re
from typing import Any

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
