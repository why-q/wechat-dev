from __future__ import annotations

from collections.abc import Mapping
from typing import Any
from urllib.parse import quote
from support_backend.shared import escape_html

STAFF_FEEDBACK_TITLE_MAX_LEN = 120
STAFF_FEEDBACK_CONTENT_MAX_LEN = 4000
STAFF_FEEDBACK_CONTEXT_MAX_LEN = 200
STAFF_FEEDBACK_REPLY_MAX_LEN = 2000
VALID_STAFF_FEEDBACK_CATEGORIES: frozenset[str] = frozenset(
    {"bug", "permission", "suggestion", "other"}
)
VALID_STAFF_FEEDBACK_STATUSES: frozenset[str] = frozenset(
    {"open", "in_progress", "resolved", "closed"}
)
VALID_STAFF_FEEDBACK_STATUS_FILTERS: frozenset[str] = frozenset(
    {"all", "open", "in_progress", "resolved", "closed"}
)
VALID_STAFF_FEEDBACK_CATEGORY_FILTERS: frozenset[str] = frozenset(
    {"all", "bug", "permission", "suggestion", "other"}
)
STAFF_FEEDBACK_CATEGORY_META: dict[str, tuple[str, str, str]] = {
    "bug": (
        "BUG 反馈",
        "urgent",
        "请描述异常现象、复现步骤、预期结果；可点击下方「录制屏幕」直接录下操作流程，或按 Ctrl+V 粘贴报错截图…",
    ),
    "permission": (
        "权限申请",
        "ochre",
        "请说明需开通的权限（如回复读者、工单结案、模板草稿/审核等）及工作原因…",
    ),
    "suggestion": (
        "功能建议",
        "teal",
        "请描述您希望新增或改进的功能、当前痛点及理想使用方式…",
    ),
    "other": (
        "其他事项",
        "muted",
        "请详细填写需要管理员协助或知悉的事项，可附截图、录屏或文档…",
    ),
}
STAFF_FEEDBACK_STATUS_META: dict[str, tuple[str, str]] = {
    "open": ("待处理", "ochre"),
    "in_progress": ("处理中", "teal"),
    "resolved": ("已解决", "good"),
    "closed": ("已关闭", "muted"),
}
STAFF_FEEDBACK_RESULT_NOTICES: dict[str, tuple[str, str]] = {
    "created": ("反馈已发送给管理员，感谢您的配合与支持。", "info"),
    "updated": ("反馈状态与处理回复已保存。", "info"),
    "deleted": ("该条反馈及附件已删除。", "info"),
    "withdrawn": ("已撤回该条反馈。", "info"),
    "mark-read-stale": ("页面已更新，请查看后再将本页标为已读。", "info"),
    "invalid": ("请检查表单填写内容：需选择反馈类型，填写标题（120 字内）与详细说明（4000 字内）。", "error"),
    "too-large": ("上传附件超出大小上限（单张图片/文档 10MB、视频 50MB、单次总计 80MB）。", "error"),
    "unsupported-file": ("存在不支持的附件格式，仅支持常见图片、MP4/WebM/MOV/MKV 视频及 PDF/TXT/LOG/MD/CSV/JSON 文件。", "error"),
    "too-many-files": ("单次最多上传 6 个附件（且最多包含 2 段视频）。", "error"),
    "rate-limited": ("提交过于频繁，请稍候几分钟后再试。", "error"),
    "not-found": ("未找到对应的反馈记录，或您无权执行该操作。", "error"),
    "storage-unavailable": ("附件存储目录暂不可用，请联系管理员检查服务器配置。", "error"),
}
_ICON_START = (
    '<svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" '
    'stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
)
_REPLY_ICON = _ICON_START + '<path d="M2 2.5h12v9H7L3 14v-2.5H2zM5 6h6M5 8.5h3"/></svg>'
_DELETE_ICON = _ICON_START + '<path d="M2 4h12M6 4V2h4v2M3.5 4l.8 10h7.4l.8-10M6.5 7v4M9.5 7v4"/></svg>'
_ATTACHMENT_PICK_ICON_SVG = (
    '<svg class="sfb-tool-icon" width="15" height="15" viewBox="0 0 16 16" fill="none" '
    'stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
    '<rect x="2" y="2.5" width="12" height="11" rx="1.8"/>'
    '<circle cx="5.8" cy="6.2" r="1.1"/>'
    '<path d="M2.5 11.5l3.2-3.2a.8.8 0 0 1 1.1 0l1.9 1.9 1.6-1.6a.8.8 0 0 1 1.1 0l2.1 2.1"/>'
    "</svg>"
)
_SCREEN_RECORD_ICON_SVG = (
    '<svg class="sfb-tool-icon" width="15" height="15" viewBox="0 0 16 16" fill="none" '
    'stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
    '<rect x="1.8" y="3.2" width="9.2" height="9.6" rx="1.6"/>'
    '<path d="M11 6.4l3.2-1.8v6.8L11 9.6"/>'
    '<circle cx="6.4" cy="8" r="1.6" fill="currentColor" stroke="none"/>'
    "</svg>"
)
_FILE_PILL_ICON_SVG = (
    '<svg class="sfb-file-icon" width="14" height="14" viewBox="0 0 16 16" fill="none" '
    'stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
    '<path d="M3.5 2h6l3 3v9a1 1 0 0 1-1 1h-8a1 1 0 0 1-1-1V3a1 1 0 0 1 1-1Z"/>'
    '<path d="M9.5 2v3h3"/>'
    "</svg>"
)
def _int(value: object, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        return default
def _format_byte_size(num_bytes: int) -> str:
    size = max(0, _int(num_bytes))
    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        return f"{max(1, round(size / 1024))} KB"
    return f"{size / (1024 * 1024):.1f} MB"
def _safe_feedback_id(raw: object) -> str:
    if isinstance(raw, bool):
        return ""
    try:
        val = int(raw)  # type: ignore[arg-type]
        return str(val) if val > 0 else ""
    except (TypeError, ValueError, OverflowError):
        return ""
def _build_filter_href(*, status: str, category: str, page: int = 1) -> str:
    params: list[str] = []
    if status != "all":
        params.append(f"status={quote(status, safe='')}")
    if category != "all":
        params.append(f"category={quote(category, safe='')}")
    if page > 1:
        params.append(f"page={page}")
    return "/dashboard/staff-feedback" + (f"?{'&amp;'.join(params)}" if params else "")
def _render_status_tabs(
    *,
    counts: Mapping[str, Any],
    active_status: str,
    active_category: str,
) -> str:
    tabs: tuple[tuple[str, str, int], ...] = (
        ("all", "全部", max(0, _int(counts.get("total")))),
        ("open", "待处理", max(0, _int(counts.get("open")))),
        ("in_progress", "处理中", max(0, _int(counts.get("in_progress")))),
        ("resolved", "已解决", max(0, _int(counts.get("resolved")))),
        ("closed", "已关闭", max(0, _int(counts.get("closed")))),
    )
    links: list[str] = []
    for key, label, cnt in tabs:
        curr = ' aria-current="page"' if active_status == key else ""
        href = _build_filter_href(status=key, category=active_category)
        links.append(
            f'<a href="{href}"{curr} data-soft-nav="1">'
            f"{escape_html(label)} "
            f'<span class="view-tab-count">{cnt}</span></a>'
        )
    return f'<nav class="view-tabs" aria-label="反馈状态筛选">{"".join(links)}</nav>'
