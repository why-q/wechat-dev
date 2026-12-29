from __future__ import annotations

from datetime import (
    timedelta,
    timezone,
)
import logging
import re
import struct

_LOGGER = logging.getLogger(__name__)
try:
    import yaml as _yaml
except ModuleNotFoundError:  # pragma: no cover - root venv without PyYAML
    _yaml = None
_YAML_ERRORS: tuple[type[BaseException], ...] = (_yaml.YAMLError,) if _yaml is not None else ()
_FILE_PARSE_ERRORS: tuple[type[BaseException], ...] = (
    *_YAML_ERRORS,
    UnicodeDecodeError,
    OSError,
    ValueError,
)
_FENCE_LINE_RE = re.compile(r"^[ \t]{0,3}(`{3,}|~{3,})(.*)$")
_HEADING_NO_SPACE_RE = re.compile(r"^(?:##{1,5}[^\s#]|#[^\s#\d])")
_HEADING_TOO_DEEP_RE = re.compile(r"^#{7,}(?:\s|$)")
_THEMATIC_BREAK_ASTERISK_RE = re.compile(r"^[ \t]{0,3}(?:\*[ \t]*){3,}$")
_INLINE_MD_IMAGE_RE = re.compile(r"!\[[^\]]*\]\([^)]+\)")
_MD_LINK_RE = re.compile(r"(!?)\[([^\]]*)\]\(([^)]*)\)")
_UNSAFE_AUTOLINK_RE = re.compile(r"<\s*(?:javascript|data|vbscript)\s*:[^>]*>", re.IGNORECASE)
_DANGEROUS_HTML_RE = re.compile(r"<\s*/?\s*(script|iframe|style|object|embed)\b", re.IGNORECASE)
_PRESET_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{3,64}$")
_TABLE_SEP_CELL_RE = re.compile(r"^:?-{3,}:?$")
_FM_EMPTY_CONTENT_TRUE_RE = re.compile(
    r"^([ \t]*empty_content[ \t]*:[ \t]*)(?:true|yes|on)([ \t]*(?:#.*)?\r?)$",
    re.IGNORECASE | re.MULTILINE,
)
MAX_PRESET_FILE_BYTES = 64 * 1024
_MAX_PRESET_WECHAT_BYTES = 1800
UTC_PLUS_8 = timezone(timedelta(hours=8))
VALID_RAG_TABS = frozenset(
    {"all", "tier2", "presets", "templates", "filters", "prompts", "policies", "background", "staged"}
)
VALID_UPLOAD_LAYERS = frozenset(
    {"staged", "auto", "tier2", "presets", "templates", "filters", "prompts", "policies", "background"}
)
VALID_EXPORT_SCOPES = frozenset(
    {"all", "corpus", "presets", "templates", "filters", "prompts", "policies"}
)
_PROMPT_CLASSIFY_KEYS = frozenset(
    {
        "route_instructions",
        "route_criteria",
        "preset_instructions",
        "preset_item_template",
        "preset_none_criteria",
        "case_relation_instructions",
        "case_relation_criteria",
        "clarify_allowed_rule",
        "clarify_exhausted_rule",
        "extra_ctx_template",
        "prompt_role",
        "prompt_type",
    }
)
_POLICY_CLASSIFY_KEYS = frozenset(
    {
        "min_pattern_len",
        "max_pattern_len",
        "max_regex_len",
        "personal_case_patterns",
        "hard_safety_block_patterns",
        "incident_or_error_block_patterns",
        "official_phone_patterns",
        "eval_preserve_phone_patterns",
        "official_emails",
        "official_email_domains",
        "official_email_domain_prefixes",
        "one_off_phrases",
        "chrome_patterns",
        "unambiguous_credit_roles",
        "casual_paren_fillers",
        "plain_list_headings",
        "excluded_pseudo_headings",
        "site_name",
        "organization_name",
        "footer_brand",
        "login_title",
        "default_source_url",
        "long_citation_with_section",
        "long_citation_url_only",
        "patterns",
    }
)
HIGH_RISK_FILTER_CATEGORIES = frozenset({"emergency", "feedback", "closing_ack", "wechat_placeholder"})
MAX_UPLOAD_FILE_BYTES = 512 * 1024
MAX_UPLOAD_BATCH_FILES = 20
_STAGED_ARCHIVE_FULL = "暂存目录已达容量上限，请先分流或移除暂存文档。"
MAX_ZIP_IMPORT_FILES = 100
MAX_ZIP_IMPORT_TOTAL_BYTES = 8 * 1024 * 1024
_MAX_ZIP_IMPORT_DIRECTORY_BYTES = 1024 * 1024
_MAX_ZIP_IMPORT_ENTRIES = 1024
_ZIP_DIRECTORY_HEADER = struct.Struct("<28x3H12x")  # Filename, extra field, and comment lengths.
_FILTER_CATEGORY_META: dict[str, tuple[str, str]] = {
    "emergency": ("紧急事件", "urgent"),
    "feedback": ("意见反馈", "teal"),
    "greeting": ("纯问候语", "good"),
    "invalid": ("噪音忽略", "muted"),
    "closing_ack": ("结案致谢", "muted"),
    "wechat_placeholder": ("微信占位符", "muted"),
    "same_case_fallback": ("工单续接兜底", "ochre"),
}
_ORIGIN_LABELS: dict[str, str] = {
    "obsidian_clipper": "Obsidian 清洗上传",
    "manual_upload": "手动原样上传",
    "freepublish": "公众号发布同步",
    "material": "公众号素材同步",
    "local_file": "暂存目录文件",
}
