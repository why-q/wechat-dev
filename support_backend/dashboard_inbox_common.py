from __future__ import annotations

from collections.abc import Mapping
from datetime import (
    datetime,
    timedelta,
    timezone,
)
from typing import Any
from .auth import DEPARTMENT_LABELS
from .media import sanitize_http_url
from .shared import escape_html

WECHAT_UNSUPPORTED_FRIENDLY_TEXT = "表情包或微信暂不支持的消息"
_IMAGE_PLACEHOLDER_TEXTS = frozenset({"[图片消息]", "[图片回复]", "[图片]"})
PAGE_SIZE = 50
MIN_PAGE_SIZE = 5
MAX_PAGE_SIZE = 100
PAGE_SIZE_PRESETS: tuple[int, ...] = (20, 30, 50, 100)
_SHANGHAI = timezone(timedelta(hours=8))
def normalize_page_size(value: object, *, default: int = PAGE_SIZE) -> int:
    """Parse and clamp per-page item count to [MIN_PAGE_SIZE, MAX_PAGE_SIZE]."""
    try:
        parsed = int(str(value).strip())
    except (TypeError, ValueError):
        return default
    return max(MIN_PAGE_SIZE, min(parsed, MAX_PAGE_SIZE))
_VALID_VIEWS = frozenset({"all", "cases", "inbox", "feedback"})
_NON_TEXT_TYPES = {
    "image": "图片消息",
    "voice": "语音消息",
    "video": "视频消息",
    "shortvideo": "短视频消息",
    "location": "位置消息",
    "link": "链接消息",
    "file": "文件消息",
}
_UNSENT_LABELS = {
    "pending": "待发送",
    "sending": "发送中",
    "unknown": "发送结果未确认",
    "cancelled": "已取消发送",
    "failed": "发送失败",
}
_AUTO_REPLY_KIND_LABELS = {
    "preset_exact": "常用模板",
    "preset_learned": "快捷词库",
    "preset_decision": "智能匹配模板",
    "tier2_short": "知识库回答",
    "tier2_long": "知识库详细回答",
    "clarify": "智能追问",
    "case_ack_close": "结案确认",
    "staff_case_reopened": "续接工单提示",
    "fallback_staff": "转人工提示",
    "fallback_unknown": "默认引导提示",
    "fallback_clarify_limit": "多次追问转人工",
    "fallback_tier2_unavailable": "自动服务繁忙·转人工",
    "fallback_tier2_error": "异常转人工",
    "fallback_unsupported": "暂不支持转人工",
    "emergency": "紧急自动回复",
    "feedback": "反馈确认",
    "greeting": "问候回复",
    "vague_complaint": "抱怨引导回复",
    "gray_enroll": "测试名单变更确认",
    "triage_reply": "智能回复",
}
_HANDOFF_TRIGGER_KINDS = frozenset(
    {
        "emergency",
        "fallback_staff",
        "fallback_clarify_limit",
        "fallback_tier2_unavailable",
        "fallback_tier2_error",
        "fallback_unsupported",
        "staff_case_reopened",
    }
)
def _safe_int(value: object, default: int = 0) -> int:
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        return default
def _normalize_link_meta(raw: object) -> dict[str, str] | None:
    """Validate and normalize a link metadata mapping, stripping unsafe URLs."""
    if not isinstance(raw, Mapping):
        return None
    url = sanitize_http_url(raw.get("url"))
    title = str(raw.get("title") or "").strip()
    description = str(raw.get("description") or "").strip()
    if not url and not title and not description:
        return None
    return {
        "url": url,
        "title": title,
        "description": description,
    }
def _normalize_attachment(raw: object) -> dict[str, Any] | None:
    """Validate and normalize a public media attachment projection."""
    if not isinstance(raw, Mapping) or not raw:
        return None
    aid = _safe_int(raw.get("attachment_id"), 0)
    raw_url = str(raw.get("url") or "").strip()
    if not raw_url and aid > 0:
        raw_url = f"/dashboard/media/{aid}"
    if raw_url and (
        not raw_url.startswith("/dashboard/media/")
        or any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw_url)
    ):
        raw_url = ""
    mime_type = str(raw.get("mime_type") or "").strip()
    fetch_status = str(raw.get("fetch_status") or "pending").strip().lower() or "pending"
    is_gif = bool(raw.get("is_gif")) or mime_type.lower() == "image/gif"
    return {
        "attachment_id": aid,
        "url": raw_url,
        "mime_type": mime_type,
        "byte_size": max(0, _safe_int(raw.get("byte_size"), 0)),
        "fetch_status": fetch_status,
        "is_gif": is_gif,
    }
def render_link_card_html(link_meta: Mapping[str, Any] | None) -> str:
    """Render a sanitized link card (safe http(s) anchor or static card)."""
    meta = _normalize_link_meta(link_meta)
    if meta is None:
        return ""
    url = meta["url"]
    title = meta["title"]
    description = meta["description"]
    primary_title = title or url or description
    parts = [
        '<span class="msg-link-badge">链接</span>',
        f'<span class="msg-link-title">{escape_html(primary_title)}</span>',
    ]
    if description and description != title and description != primary_title:
        parts.append(f'<span class="msg-link-desc">{escape_html(description)}</span>')
    if title and url:
        parts.append(f'<span class="msg-link-url">{escape_html(url)}</span>')
    inner = "".join(parts)
    if url:
        return (
            f'<a class="msg-link-card" href="{escape_html(url)}" '
            f'target="_blank" rel="noopener noreferrer">{inner}</a>'
        )
    return f'<div class="msg-link-card">{inner}</div>'
def render_attachment_html(attachment: Mapping[str, Any] | None) -> str:
    """Render an image attachment thumbnail button or loading/unavailable status pill."""
    att = _normalize_attachment(attachment)
    if att is None:
        return ""
    fetch_status = att["fetch_status"]
    url = att["url"]
    if fetch_status == "ready" and url.startswith("/dashboard/media/"):
        safe_url = escape_html(url)
        gif_tag = '<span class="media-gif-tag">GIF</span>' if att["is_gif"] else ""
        return (
            f'<button type="button" class="media-thumb-btn" data-media-full="{safe_url}" '
            f'data-media-label="图片附件" aria-label="查看大图">'
            f'<img class="media-thumb-img" src="{safe_url}" alt="图片消息" loading="lazy">'
            f"{gif_tag}"
            "</button>"
        )
    if fetch_status == "pending":
        return '<span class="media-status-pill">图片加载中…</span>'
    return '<span class="media-status-pill media-status-pill--muted">图片暂不可查看</span>'
_IMAGE_PICK_ICON_SVG = (
    '<svg class="reply-media-pick-icon" viewBox="0 0 16 16" width="15" height="15" '
    'fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" '
    'stroke-linejoin="round" aria-hidden="true">'
    '<rect x="2" y="2.5" width="12" height="11" rx="1.8"/>'
    '<circle cx="5.8" cy="6.2" r="1.1"/>'
    '<path d="M2.5 11.5l3.2-3.2a.8.8 0 0 1 1.1 0l1.9 1.9 1.6-1.6a.8.8 0 0 1 1.1 0l2.1 2.1"/>'
    "</svg>"
)
def render_reply_media_bar_html(*, submit_label: str = "") -> str:
    """Render the composer bottom toolbar with hidden multi-image picker, quota pill, and optional submit button."""
    submit_html = (
        f'<div class="reply-composer-submit">'
        f'<button class="button button--xs" type="submit">{escape_html(submit_label)}</button>'
        f"</div>"
        if submit_label
        else ""
    )
    return (
        '<div class="reply-media-bar reply-composer-toolbar">'
        '<div class="reply-composer-tools">'
        '<label class="reply-media-pick" '
        'title="支持多选 PNG / JPG / GIF（单张 10MB 以内，最多 5 张），也可直接粘贴截图">'
        f"{_IMAGE_PICK_ICON_SVG}"
        "<span>附图片</span>"
        '<input type="file" name="reply_image" class="reply-image-input" '
        'accept="image/png,image/jpeg,image/gif" multiple hidden>'
        "</label>"
        '<span class="reply-media-hint">粘贴截图 · 最多 5 张</span>'
        '<span class="reply-quota-cost" hidden aria-live="polite"></span>'
        "</div>"
        f"{submit_html}"
        "</div>"
    )
def render_reply_composer_html(
    *,
    placeholder: str,
    submit_label: str,
    draft_hint_html: str = "",
) -> str:
    """Render a unified Reading Room reply composer card (textarea + preview strip + toolbar)."""
    meta_html = f'<div class="reply-composer-meta">{draft_hint_html}</div>' if draft_hint_html else ""
    return (
        '<div class="reply-composer">'
        '<textarea class="form-control reply-textarea" name="reply_text" rows="4" maxlength="600" '
        f'placeholder="{escape_html(placeholder)}"></textarea>'
        '<div class="reply-media-preview" hidden>'
        '<span class="reply-media-list"></span>'
        '<button type="button" class="reply-media-clear" aria-label="清空全部图片" hidden>清空</button>'
        "</div>"
        f"{render_reply_media_bar_html(submit_label=submit_label)}"
        "</div>"
        f"{meta_html}"
    )
def _format_remaining_short(seconds: int) -> str:
    secs = max(0, int(seconds))
    if secs >= 3600:
        return f"{secs // 3600}小时"
    if secs > 0:
        return f"{max(1, (secs + 59) // 60)}分钟"
    return "0分钟"
def _format_reply_hm(raw_stamp: object) -> str:
    text = str(raw_stamp or "").strip()
    if not text:
        return ""
    if len(text) == 5 and text[2] == ":" and text[:2].isdigit() and text[3:].isdigit():
        return text
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return text
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(_SHANGHAI).strftime("%H:%M")
def _format_operator_identity_label(entry: Mapping[str, Any]) -> str:
    """Format the stored operator identity with only directory-backed display data."""
    username = str(entry.get("operator_username") or "").strip()
    if not username:
        return "账号未记录"

    display_name = str(entry.get("operator_display_name") or "").strip()
    label = display_name or username
    if display_name and display_name != username:
        label += f"（{username}）"
    if bool(entry.get("operator_deleted")):
        label += "（账号已删除）"

    if bool(entry.get("operator_profile_found")):
        department = str(entry.get("operator_department") or "").strip()
        label += f" · {DEPARTMENT_LABELS.get(department, '部门未知') if department else '部门未分配'}"
    return label
_CASE_KIND_LABELS = {
    "staff_todo": "待办工单",
    "emergency": "紧急工单",
    "feedback": "意见反馈",
    "staff_action": "人工跟进",
}
_CASE_STATUS_LABELS = {
    "open": ("待回复", "ochre"),
    "replied": ("已处理 · 等待读者", "good"),
    "closed": ("已结案", "muted"),
    "ignored": ("已忽略", "muted"),
}
def _format_utc8_pair(raw_stamp: object) -> tuple[str, str]:
    """Return ``(MM-DD HH:MM, YYYY-MM-DD HH:MM)`` in Beijing time (UTC+8) for an ISO timestamp."""
    text = str(raw_stamp or "").strip()
    if not text:
        return ("", "")
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return (text, text)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    local = parsed.astimezone(_SHANGHAI)
    return (local.strftime("%m-%d %H:%M"), local.strftime("%Y-%m-%d %H:%M"))
def _case_badge(summary: object) -> dict[str, str] | None:
    if not isinstance(summary, Mapping):
        return None
    state = _CASE_STATUS_LABELS.get(str(summary.get("status")))
    if not state:
        return None
    label, tone = state
    department = DEPARTMENT_LABELS.get(str(summary.get("department")), "未分配")
    return {"status_label": f"{department} · {label}", "status_tone": tone}
