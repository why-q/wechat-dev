"""Librarian inbox rendering (compact list with optional 48h direct reply)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta, timezone
from typing import Any

from .auth import DEPARTMENT_LABELS
from .db import (
    INBOX_FILTER_ALL,
    INBOX_FILTER_HIDE_AUTO,
    INBOX_FILTER_HIDE_REPLIED,
    SupportStore,
    normalize_inbox_filter,
)
from .filters import is_wechat_unsupported_placeholder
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


def format_inbox_history_payload(
    raw: Mapping[str, Any],
    *,
    can_reply: bool = False,
    can_draft_preset: bool = False,
    can_ignore: bool = False,
) -> dict[str, Any]:
    """Enrich ``SupportStore.get_inbox_message_history`` output with UI labels, reply state, and local timestamps."""
    seq = _safe_int(raw.get("seq"), 0)
    topic_kind = str(raw.get("topic_kind") or "single").strip().lower()
    is_new_topic = bool(raw.get("is_new_topic", True))
    reader_count = max(0, _safe_int(raw.get("reader_message_count"), 0))

    raw_case = raw.get("case")
    case_out: dict[str, Any] | None = None
    if isinstance(raw_case, Mapping):
        cid = _safe_int(raw_case.get("case_id"), 0)
        ckind = str(raw_case.get("case_kind") or "staff_todo").strip().lower()
        cstatus = str(raw_case.get("status") or "open").strip().lower()
        status_label, status_tone = _CASE_STATUS_LABELS.get(cstatus, (cstatus or "待处理", "muted"))
        case_out = {
            "case_id": cid,
            "case_kind": ckind,
            "case_kind_label": _CASE_KIND_LABELS.get(ckind, "工单"),
            "status": cstatus,
            "status_label": status_label,
            "status_tone": status_tone,
        }
        if topic_kind != "session":
            case_out.update(
                closed_by=str(raw_case.get("closed_by") or "").strip(),
                resolution_note=str(raw_case.get("resolution_note") or "").strip(),
            )

    raw_items = raw.get("items")
    src_items = (
        raw_items
        if isinstance(raw_items, Sequence) and not isinstance(raw_items, (str, bytes))
        else ()
    )
    items_out: list[dict[str, Any]] = []
    for entry in src_items:
        if not isinstance(entry, Mapping):
            continue
        role = str(entry.get("role") or "reader").strip().lower()
        content = str(entry.get("content") or "").strip()
        time_short, time_full = _format_utc8_pair(entry.get("created_at_utc"))
        status = str(entry.get("status") or "").strip().lower()
        if status == "shadow":
            continue
        op = str(entry.get("operator_username") or "").strip()
        is_current = bool(entry.get("is_current", False))
        entry_seq = _safe_int(entry.get("seq"), 0) if entry.get("seq") is not None else None

        role_label = "读者"
        sub_label = ""
        badge_tone = ""
        filter_reason = str(entry.get("filter_reason") or "").strip().lower()
        link_meta = _normalize_link_meta(entry.get("link_meta"))
        attachment = _normalize_attachment(entry.get("attachment"))

        if role == "reader":
            cat = str(entry.get("filter_category") or "").strip().lower()
            mtype = str(entry.get("msg_type") or "").strip().lower()
            if cat == "gray_enroll":
                sub_label = "测试名单口令消息"
                badge_tone = "special"
                content = "测试名单信息内容不展示"
                link_meta = None
                attachment = None
            elif filter_reason == "wechat_unsupported_placeholder" or is_wechat_unsupported_placeholder(content):
                sub_label = "表情包或暂不支持"
                badge_tone = "special"
                content = WECHAT_UNSUPPORTED_FRIENDLY_TEXT
            elif cat == "emergency":
                sub_label = "紧急消息"
                badge_tone = "urgent"
                if not content:
                    content = "[紧急消息]"
            elif mtype == "image" and attachment:
                sub_label = "图片消息"
                badge_tone = "special"
                content = content or "[图片消息]"
            elif link_meta:
                sub_label = "链接消息"
                badge_tone = "special"
                content = content or link_meta.get("title") or link_meta.get("url") or "[链接消息]"
            elif mtype and mtype != "text":
                type_label = _NON_TEXT_TYPES.get(mtype, "其他消息")
                sub_label = type_label
                badge_tone = "special"
                if not content:
                    content = f"[{type_label}]"
            elif not content:
                content = "[空消息]"
        elif role == "auto":
            tkind = str(entry.get("trigger_kind") or "").strip().lower()
            sub_label = _AUTO_REPLY_KIND_LABELS.get(tkind, "智能回复")
            if status in _UNSENT_LABELS:
                role_label = f"智能客服（{_UNSENT_LABELS[status]}）"
                badge_tone = "urgent" if status in ("failed", "unknown") else "muted"
            else:
                role_label = (
                    f"智能客服（{_format_operator_identity_label(entry)} 确认发送）"
                    if op
                    else "智能客服"
                )
                badge_tone = "ochre" if tkind in _HANDOFF_TRIGGER_KINDS else "good"
            if attachment and not content:
                content = "[图片回复]"
        else:
            role_label = f"馆员（{_format_operator_identity_label(entry)}）"
            if status in _UNSENT_LABELS:
                sub_label = _UNSENT_LABELS[status]
                badge_tone = "urgent" if status in ("failed", "unknown") else "muted"
            elif status == "note":
                sub_label = "结案备注"
                badge_tone = "muted"
            else:
                sub_label = "人工回复"
                badge_tone = "good"
            if attachment and not content:
                content = "[图片回复]"

        if not content:
            continue
        items_out.append(
            {
                "role": role,
                "role_label": role_label,
                "operator_username": op,
                "sub_label": sub_label,
                "badge_tone": badge_tone,
                "content": content,
                "time_short": time_short,
                "time_full": time_full,
                "seq": entry_seq,
                "is_current": is_current,
                "status": status,
                "link_meta": link_meta,
                "attachment": attachment,
            }
        )
        inbox_action = entry.get("inbox_action")
        if (
            can_ignore and role == "reader" and isinstance(inbox_action, Mapping)
            and not inbox_action.get("staff_case_id") and not inbox_action.get("ignore_version")
        ):
            may_ignore = bool(inbox_action.get("can_manage"))
            may_feedback = (
                bool(inbox_action.get("can_feedback")) and not inbox_action.get("feedback_id")
                and _is_inbox_text_eligible(entry)
            )
            if may_ignore or may_feedback:
                items_out[-1]["inbox_action"] = {
                    "can_ignore": may_ignore,
                    "ignored": bool(inbox_action.get("ignored")),
                    "can_feedback": may_feedback,
                }

    total_items = len(items_out)
    if topic_kind == "session":
        topic_label = "私信会话"
        summary_text = f"共 {reader_count} 条读者消息 · {total_items} 条记录"
    elif is_new_topic:
        topic_label = f"新话题 · 工单 #{case_out['case_id']}" if case_out else "新话题"
        summary_text = (
            "新话题 · 仅此 1 条历史记录"
            if total_items <= 1
            else f"新话题 · 1 条读者消息（含回复共 {total_items} 条）"
        )
    elif topic_kind == "staff_case" and case_out:
        topic_label = f"工单 #{case_out['case_id']} 对话"
        summary_text = f"共 {reader_count} 条读者消息 · {total_items} 条记录"
    elif topic_kind == "clarification":
        topic_label = "澄清续聊对话"
        summary_text = f"共 {reader_count} 条读者消息 · {total_items} 条记录"
    elif topic_kind == "merged_batch":
        topic_label = "连续消息合批"
        summary_text = f"共 {reader_count} 条读者消息 · {total_items} 条记录"
    else:
        topic_label = "历史记录"
        summary_text = f"共 {reader_count} 条读者消息 · {total_items} 条记录"

    raw_quota = raw.get("reply_quota")
    quota = raw_quota if isinstance(raw_quota, Mapping) else {}
    quota_can_reply = bool(quota.get("can_reply", False))
    sent = max(0, _safe_int(quota.get("sent_in_window"), 0))
    limit = max(1, _safe_int(quota.get("quota_limit"), 5))
    rem_sec = max(0, _safe_int(quota.get("window_remaining_seconds"), 0))
    window_open = bool(quota.get("window_open", False))
    blocked_reason = str(quota.get("blocked_reason") or "").strip().lower()
    if quota_can_reply:
        if rem_sec > 0:
            quota_badge = f"可回复 · 剩 {_format_remaining_short(rem_sec)} · {sent}/{limit}"
        else:
            quota_badge = f"可回复 · {sent}/{limit}"
        quota_tone = "good"
        blocked_note = ""
    elif blocked_reason == "quota_exhausted" or (window_open and sent >= limit):
        quota_badge = f"已达上限 · {sent}/{limit}"
        quota_tone = "urgent"
        blocked_note = "已超过微信 48 小时回复时限或已达 5 条回复上限，请前往微信公众号后台回复。"
    elif blocked_reason == "no_inbound":
        quota_badge = f"无互动记录 · {sent}/{limit}"
        quota_tone = "muted"
        blocked_note = "已超过微信 48 小时回复时限或已达 5 条回复上限，请前往微信公众号后台回复。"
    else:
        quota_badge = f"已超48小时 · {sent}/{limit}"
        quota_tone = "muted"
        blocked_note = "已超过微信 48 小时回复时限或已达 5 条回复上限，请前往微信公众号后台回复。"

    remaining_quota = (
        max(0, _safe_int(quota.get("remaining_quota"), max(0, limit - sent)))
        if quota_can_reply
        else 0
    )
    reply_meta = {
        "permitted": bool(can_reply),
        "can_reply": bool(can_reply and quota_can_reply and seq > 0),
        "action": f"/dashboard/librarian/inbox/{seq}/reply" if seq > 0 else "",
        "can_draft_preset": bool(can_reply and can_draft_preset),
        "remaining_quota": remaining_quota,
        "quota_badge": quota_badge,
        "quota_tone": quota_tone,
        "blocked_note": blocked_note,
    }

    return {
        "seq": seq,
        "topic_kind": topic_kind,
        "topic_label": topic_label,
        "is_new_topic": is_new_topic,
        "reader_message_count": reader_count,
        "total_items": total_items,
        "summary_text": summary_text,
        "case": case_out,
        "case_badge": _case_badge(raw.get("case_summary")),
        "reply": reply_meta,
        "items": items_out,
    }


def format_utc8_short(raw_stamp: object) -> str:
    """Render an ISO timestamp (UTC if naive) as UTC+8 ``MM-DD HH:MM``; unparsable input is returned as-is."""
    text = str(raw_stamp or "").strip()
    if not text:
        return ""
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return text
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(_SHANGHAI).strftime("%m-%d %H:%M")


def _inbox_paging_href(
    *,
    before: int | None,
    active_view: str,
    show_closed: bool,
    hide_auto_replied: bool = False,
    inbox_filter: str | None = None,
    inbox_page: int = 1,
    through_seq: int | None = None,
    cases_page: int = 1,
    emergency_page: int = 1,
    closed_page: int = 1,
    page_size: int = PAGE_SIZE,
) -> str:
    resolved_filter = normalize_inbox_filter(inbox_filter, hide_auto_replied=hide_auto_replied)
    params: list[str] = []
    if before is not None:
        params.append(f"before={int(before)}")
    if active_view != "all":
        params.append(f"view={active_view}")
    if show_closed:
        params.append("show=all")
    if resolved_filter != INBOX_FILTER_ALL:
        params.append(f"inbox_filter={resolved_filter}")
    if page_size != PAGE_SIZE:
        params.append(f"page_size={int(page_size)}")
    if cases_page > 1:
        params.append(f"cases_page={int(cases_page)}")
    if emergency_page > 1:
        params.append(f"emergency_page={int(emergency_page)}")
    if closed_page > 1:
        params.append(f"closed_page={int(closed_page)}")
    if before is None and inbox_page > 1:
        params.append(f"inbox_page={inbox_page}:{through_seq}")
    if before is not None:
        return f"?{'&'.join(params)}"
    if params:
        return f"/dashboard/librarian?{'&'.join(params)}"
    return "/dashboard/librarian"


def _render_inbox_filter_toggle(
    *,
    active_view: str,
    show_closed: bool,
    hide_auto_replied: bool = False,
    inbox_filter: str | None = None,
    cases_page: int = 1,
    emergency_page: int = 1,
    closed_page: int = 1,
    page_size: int = PAGE_SIZE,
) -> str:
    resolved_filter = normalize_inbox_filter(inbox_filter, hide_auto_replied=hide_auto_replied)
    all_href = _inbox_paging_href(
        before=None,
        active_view=active_view,
        show_closed=show_closed,
        inbox_filter=INBOX_FILTER_ALL,
        cases_page=cases_page,
        emergency_page=emergency_page,
        closed_page=closed_page,
        page_size=page_size,
    )
    unreplied_href = _inbox_paging_href(
        before=None,
        active_view=active_view,
        show_closed=show_closed,
        inbox_filter=INBOX_FILTER_HIDE_AUTO,
        cases_page=cases_page,
        emergency_page=emergency_page,
        closed_page=closed_page,
        page_size=page_size,
    )
    hide_replied_href = _inbox_paging_href(
        before=None,
        active_view=active_view,
        show_closed=show_closed,
        inbox_filter=INBOX_FILTER_HIDE_REPLIED,
        cases_page=cases_page,
        emergency_page=emergency_page,
        closed_page=closed_page,
        page_size=page_size,
    )
    all_curr = ' aria-current="true"' if resolved_filter == INBOX_FILTER_ALL else ""
    unreplied_curr = ' aria-current="true"' if resolved_filter == INBOX_FILTER_HIDE_AUTO else ""
    hide_replied_curr = ' aria-current="true"' if resolved_filter == INBOX_FILTER_HIDE_REPLIED else ""
    return (
        '<div class="case-filter-toggle" role="group" aria-label="私信回复状态筛选" data-inbox-filter-toggle="1">'
        f'<a href="{all_href}" data-inbox-filter="{INBOX_FILTER_ALL}"{all_curr}>全部私信</a>'
        f'<a href="{unreplied_href}" data-inbox-filter="{INBOX_FILTER_HIDE_AUTO}"{unreplied_curr}>隐藏智能客服已回复</a>'
        f'<a href="{hide_replied_href}" data-inbox-filter="{INBOX_FILTER_HIDE_REPLIED}"{hide_replied_curr}>隐藏已回复</a>'
        "</div>"
    )


def _row_auto_reply_info(row: Mapping[str, object]) -> tuple[bool, list[str]]:
    raw_auto = row.get("auto_replies")
    auto_replies = (
        raw_auto
        if isinstance(raw_auto, Sequence) and not isinstance(raw_auto, (str, bytes))
        else ()
    )
    sent_kinds = [
        str(rep.get("trigger_kind") or "").strip().lower()
        for rep in auto_replies
        if isinstance(rep, Mapping) and str(rep.get("status") or "").strip().lower() == "sent"
    ]
    if row.get("messages"):
        return bool(row.get("auto_replied")), sent_kinds
    return bool(row.get("auto_replied")) or bool(sent_kinds), sent_kinds


def _render_inbox_state(row: Mapping[str, object]) -> str:
    if bool(row.get("ignored")):
        return '<span class="badge muted case-state">已忽略</span>'
    is_auto_replied, sent_kinds = _row_auto_reply_info(row)
    if is_auto_replied:
        latest_kind = sent_kinds[-1] if sent_kinds else ""
        if latest_kind in _HANDOFF_TRIGGER_KINDS:
            return '<span class="badge ochre case-state">智能客服已回复·转人工</span>'
        return '<span class="badge good case-state">智能客服已回复</span>'
    if _row_has_staff_reply(row):
        return '<span class="badge good case-state">馆员已回复</span>'
    members = row.get("messages")
    if members:
        handled = [member.get("ignored") or member.get("auto_replied") or member.get("staff_replied") for member in members]
        if all(handled):
            return '<span class="badge good case-state">已处理</span>'
        if any(handled):
            return '<span class="badge ochre case-state">部分已处理 · 未回复</span>'
    return '<span class="badge teal case-state">未回复</span>'


def _inbox_form_state_inputs(
    *,
    active_view: str,
    show_closed: bool,
    hide_auto_replied: bool = False,
    inbox_filter: str | None = None,
    page_size: int = PAGE_SIZE,
    inbox_page: int = 1,
    cases_page: int = 1,
    emergency_page: int = 1,
    closed_page: int = 1,
    batch_seqs: str = "",
) -> str:
    show_val = "all" if show_closed else "open"
    filter_val = normalize_inbox_filter(inbox_filter, hide_auto_replied=hide_auto_replied)
    extra_hidden = ""
    if page_size != PAGE_SIZE:
        extra_hidden += f'<input type="hidden" name="page_size" value="{int(page_size)}">'
    if inbox_page > 1:
        extra_hidden += f'<input type="hidden" name="inbox_page" value="{int(inbox_page)}">'
    if cases_page > 1:
        extra_hidden += f'<input type="hidden" name="cases_page" value="{int(cases_page)}">'
    if emergency_page > 1:
        extra_hidden += f'<input type="hidden" name="emergency_page" value="{int(emergency_page)}">'
    if closed_page > 1:
        extra_hidden += f'<input type="hidden" name="closed_page" value="{int(closed_page)}">'
    if batch_seqs:
        extra_hidden += f'<input type="hidden" name="batch_seqs" value="{escape_html(batch_seqs)}">'
    return (
        f'<input type="hidden" name="view" value="{escape_html(active_view)}">'
        f'<input type="hidden" name="show" value="{show_val}">'
        f'<input type="hidden" name="inbox_filter" value="{filter_val}">'
        f"{extra_hidden}"
    )


def _row_has_staff_reply(row: Mapping[str, object]) -> bool:
    if bool(row.get("staff_replied")):
        return True
    if row.get("messages"):
        return False
    raw_staff = row.get("staff_replies")
    if isinstance(raw_staff, Sequence) and not isinstance(raw_staff, (str, bytes)):
        return any(
            isinstance(rep, Mapping)
            and str(rep.get("status") or "").strip().lower() == "sent"
            for rep in raw_staff
        )
    return False


def _render_auto_replies(
    row: Mapping[str, object],
    *,
    can_reply: bool = False,
    department: str | None = None,
    active_view: str = "all",
    show_closed: bool = False,
    hide_auto_replied: bool = False,
    inbox_filter: str | None = None,
    page_size: int = PAGE_SIZE,
    inbox_page: int = 1,
    cases_page: int = 1,
    emergency_page: int = 1,
    closed_page: int = 1,
    batch_seqs: str = "",
) -> tuple[str, bool]:
    raw_replies = row.get("auto_replies")
    if not isinstance(raw_replies, Sequence) or isinstance(raw_replies, (str, bytes)):
        return "", False
    seq = _safe_int(row.get("seq"), 0)
    raw_quota = row.get("reply_quota")
    quota = raw_quota if isinstance(raw_quota, Mapping) else {}
    quota_can_reply = bool(quota.get("can_reply", False))
    state_inputs = (
        _inbox_form_state_inputs(
            active_view=active_view,
            show_closed=show_closed,
            hide_auto_replied=hide_auto_replied,
            inbox_filter=inbox_filter,
            page_size=page_size,
            inbox_page=inbox_page,
            cases_page=cases_page,
            emergency_page=emergency_page,
            closed_page=closed_page,
            batch_seqs=batch_seqs,
        )
        if (can_reply and quota_can_reply)
        else ""
    )
    visible_parts: list[str] = []
    visible_statuses: set[str] = set()
    sent_kind = ""
    for rep in raw_replies:
        if not isinstance(rep, Mapping):
            continue
        content = str(rep.get("content") or "").strip()
        if not content:
            continue
        reply_id = _safe_int(rep.get("reply_id"), 0)
        kind = str(rep.get("trigger_kind") or "").strip().lower()
        kind_label = _AUTO_REPLY_KIND_LABELS.get(kind, "智能回复")
        hm = _format_reply_hm(rep.get("created_hm") or rep.get("created_at_utc") or "")
        status = str(rep.get("status") or "").strip().lower()
        visible_statuses.add(status)
        if status == "sent":
            sent_kind = kind
        operator = str(rep.get("operator_username") or "").strip()
        actions_html = ""
        if status == "shadow":
            cls = "inbox-auto-reply inbox-auto-reply--shadow"
            who = "智能客服（参考草稿 · 未发送）"
            if can_reply and quota_can_reply and seq > 0 and reply_id > 0:
                case = row.get("case_summary")
                can_send = kind != "campus_clarify" or (
                    isinstance(case, Mapping)
                    and (department is None or bool(department) and case.get("department") == department)
                )
                if kind == "campus_clarify" and batch_seqs:
                    anchor = next((member for member in row["messages"] if member["seq"] == rep.get("event_seq")), None)
                    can_send = bool(anchor and anchor.get("resolved_case_id") and anchor.get("can_manage"))
                actions_html = '<div class="inbox-auto-reply-actions">'
                if can_send:
                    actions_html += (
                        '<details class="shadow-send-details">'
                        '<summary class="button button--xs">采用并发送</summary>'
                        f'<form class="shadow-send-form" method="post" '
                        f'action="/dashboard/librarian/inbox/{seq}/shadow/{reply_id}/send" '
                        'data-pending-immediate="1" data-pending-title="正在发送微信回复" '
                        'data-pending-desc="正在通过微信客服接口向读者发送所选参考回复，请稍候…">'
                        f"{state_inputs}"
                        '<input type="hidden" name="confirm" value="yes">'
                        '<span class="shadow-send-confirm-note">确认立即通过微信发给读者？</span>'
                        '<button class="button button--xs" type="submit">确认发送</button>'
                        "</form>"
                        "</details>"
                    )
                actions_html += (
                    '<button class="button button--xs button--quiet" type="button" '
                    'data-fill-shadow="1">填入回复框</button>'
                    "</div>"
                )
        elif status in _UNSENT_LABELS:
            cls = "inbox-auto-reply inbox-auto-reply--failed" if status in ("failed", "unknown") else "inbox-auto-reply"
            who = f"智能客服（{_UNSENT_LABELS[status]}）"
        else:
            cls = "inbox-auto-reply inbox-auto-reply--sent"
            who = (
                f"智能客服（{_format_operator_identity_label(rep)} 确认发送）"
                if operator
                else "智能客服"
            )
        meta_parts = [who, kind_label]
        if hm:
            meta_parts.append(hm)
        meta = " · ".join(meta_parts)
        card_html = (
            f'<div class="{cls}">'
            f'<span class="inbox-auto-reply-meta">{escape_html(meta)}</span>'
            f'<p class="inbox-auto-reply-body">{escape_html(content)}</p>'
            f"{actions_html}"
            "</div>"
        )
        visible_parts.append(card_html)
    if not visible_parts:
        return "", False
    toggle_key_attr = f' data-inbox-toggle-key="auto-{seq}"' if seq > 0 else ""
    has_sent_reply = "sent" in visible_statuses and (not row.get("messages") or bool(row.get("auto_replied")))
    if has_sent_reply:
        handoff = sent_kind in _HANDOFF_TRIGGER_KINDS
        label = "智能客服已回复·转人工" if handoff else "智能客服已回复"
        badge_class = "ochre" if handoff else "good"
    elif visible_statuses == {"shadow"}:
        label = "智能客服参考草稿"
        badge_class = "ochre"
    elif len(visible_statuses) == 1 and status in _UNSENT_LABELS:
        label = "智能客服" + _UNSENT_LABELS[status]
        badge_class = "urgent" if status in ("failed", "unknown") else "muted"
    else:
        label = "智能客服回复记录"
        badge_class = "muted"
    return (
        '<div class="inbox-auto-replies">'
        f'<details class="inbox-auto-reply-details"{toggle_key_attr}>'
        f'<summary class="badge {badge_class} case-state inbox-reply-toggle">{label}</summary>'
        f'<div class="inbox-auto-reply-list">{"".join(visible_parts)}</div>'
        "</details></div>",
        has_sent_reply,
    )


def _render_staff_replies(row: Mapping[str, object]) -> str:
    raw_replies = row.get("staff_replies")
    if not isinstance(raw_replies, Sequence) or isinstance(raw_replies, (str, bytes)):
        return ""
    parts: list[str] = []
    for rep in raw_replies:
        if not isinstance(rep, Mapping):
            continue
        content = str(rep.get("content") or "").strip()
        attachment = _normalize_attachment(rep.get("attachment"))
        if not content and attachment is None:
            continue
        operator = _format_operator_identity_label(rep)
        hm = _format_reply_hm(rep.get("created_hm") or rep.get("created_at_utc") or "")
        who = f"{operator} {hm}" if hm else operator
        status = str(rep.get("status") or "").strip().lower()
        prefix = _UNSENT_LABELS.get(status, "已回复")
        if attachment is not None:
            body_text = "" if content in _IMAGE_PLACEHOLDER_TEXTS else content
            img_tag = "[动图]" if attachment.get("is_gif") else "[图片]"
            summary = f"{body_text} {img_tag}" if body_text else img_tag
            parts.append(
                f'<p class="inbox-reply-log">{prefix}（{escape_html(who)}）：{escape_html(summary)}</p>'
            )
        else:
            parts.append(f'<p class="inbox-reply-log">{prefix}（{escape_html(who)}）：{escape_html(content)}</p>')
    if not parts:
        return ""
    return f'<div class="inbox-remediation-actions">{"".join(parts)}</div>'


def _inbox_operation(seq: int | str, action: str, label: str, body: str) -> tuple[str, str]:
    dialog_id = f"inbox-operation-{seq}-{action}"
    label_html = escape_html(label)
    trigger = (
        '<button class="inbox-operation-trigger" type="button" aria-haspopup="dialog" '
        f'aria-controls="{dialog_id}"><span>{label_html}</span></button>'
    )
    dialog = (
        f'<dialog class="inbox-operation-dialog" id="{dialog_id}" '
        f'data-inbox-operation="{action}" aria-labelledby="{dialog_id}-title">'
        '<header class="inbox-history-head">'
        f'<div><h2 class="inbox-history-title" id="{dialog_id}-title">{label_html}</h2></div>'
        '<button type="button" class="button button--quiet button--xs" '
        'data-close-inbox-operation autofocus>取消</button></header>'
        f'<div class="inbox-operation-body">{body}</div></dialog>'
    )
    return trigger, dialog


def _row_actions(key: int | str, reply_trigger: str, actions: list[tuple[str, str]]) -> str:
    if not reply_trigger and not actions:
        return ""
    operations_html = operation_dialogs = ""
    if actions:
        triggers, dialogs = zip(*actions)
        menu_id = f"inbox-operations-{key}"
        operations_html = (
            '<button class="button button--quiet button--xs inbox-operations-toggle" type="button" '
            f'popovertarget="{menu_id}">操作</button>'
            f'<div class="inbox-operations-list" id="{menu_id}" popover>{"".join(triggers)}</div>'
        )
        operation_dialogs = "".join(dialogs)
    return f'<div class="inbox-row-actions">{reply_trigger}{operations_html}</div>{operation_dialogs}'


def _history_reply_trigger(seq: int, quota: Mapping[str, object] | None) -> str:
    quota_html = ""
    if quota is not None:
        sent = max(0, _safe_int(quota.get("sent_in_window"), 0))
        limit = max(1, _safe_int(quota.get("quota_limit"), 5))
        compact_quota = f"{sent}/{limit}"
        summary_text = f"已用 {compact_quota} 条"
        if quota.get("can_reply"):
            rem_sec = _safe_int(quota.get("window_remaining_seconds"), 0)
            if rem_sec > 0:
                remaining_time = _format_remaining_short(rem_sec)
                summary_text = f"剩 {remaining_time} · {summary_text}"
                compact_quota = f"剩{remaining_time} · {compact_quota}"
        else:
            blocked_reason = str(quota.get("blocked_reason") or "").strip().lower()
            exhausted = blocked_reason == "quota_exhausted" or (quota.get("window_open") and sent >= limit)
            blocked_tag = "已达上限" if exhausted else "超48小时"
            summary_text = f"{blocked_tag} · {summary_text}"
            compact_quota = f"{blocked_tag} · {compact_quota}"
        quota_html = f'<span class="inbox-quota" title="{escape_html(summary_text)}">{escape_html(compact_quota)}</span>'
    return (
        '<button class="button button--quiet button--xs" type="button" aria-haspopup="dialog" '
        f'data-inbox-history-seq="{seq}" data-history-reply><span>回复</span>{quota_html}</button>'
    )


def _emergency_ignore_confirmation(row: Mapping[str, Any]) -> str:
    version = str(row.get("ignore_version") or "")
    preview = row.get("ignore_preview")
    detail = ""
    if preview:
        text = preview["content"]
        summary = text if len(text) <= 120 else text[:120] + "…"
        label = "历史工单摘要" if preview.get("historical") else f'最新读者留言 · {escape_html(preview["time"])}'
        detail = f'<p class="panel-note">{label}<br>{escape_html(summary)}</p>'
        if len(text) > 120:
            detail += f'<details><summary>查看完整留言</summary><p class="panel-note">{escape_html(text)}</p></details>'
        if preview["fetch_status"] == "ready":
            detail += (
                f'<a href="/dashboard/media/{int(preview["attachment_id"])}" target="_blank" '
                'rel="noopener noreferrer">查看图片（新窗口）</a>'
            )
        elif preview["fetch_status"] == "pending":
            detail += '<p class="panel-note">图片加载中，请关闭弹窗，稍后刷新页面再打开核实。</p>'
        elif preview["fetch_status"] == "expired":
            detail += '<p class="panel-note">图片已过期或未随备份恢复，请通过其他方式核实。</p>'
        elif preview["attachment_id"] is not None:
            detail += '<p class="panel-note">图片加载失败，请通过其他方式核实。</p>'
    return (
        f'{detail}<input type="hidden" name="ignore_version" value="{escape_html(version)}">'
        '<label class="confirm-label"><input type="checkbox" name="confirm" value="yes" required> '
        "确认非紧急求助，无需回复</label>"
    )


def _render_inbox_ignore_control(
    row: Mapping[str, object],
    *,
    active_view: str,
    show_closed: bool,
    hide_auto_replied: bool = False,
    inbox_filter: str | None = None,
    page_size: int = PAGE_SIZE,
    inbox_page: int = 1,
    cases_page: int = 1,
    emergency_page: int = 1,
    closed_page: int = 1,
    batch_seqs: str = "",
) -> tuple[str, str]:
    seq = _safe_int(row.get("seq"), 0)
    state_inputs = _inbox_form_state_inputs(
        active_view=active_view,
        show_closed=show_closed,
        hide_auto_replied=hide_auto_replied,
        inbox_filter=inbox_filter,
        page_size=page_size,
        inbox_page=inbox_page,
        cases_page=cases_page,
        emergency_page=emergency_page,
        closed_page=closed_page,
        batch_seqs=batch_seqs,
    )
    ignored = bool(row.get("ignored"))
    subject = "本批私信" if batch_seqs else "这条私信"
    action = "restore" if ignored else "ignore"
    label = "撤销忽略" if ignored else "忽略"
    version = str(row.get("ignore_version") or "")
    if ignored:
        if version:
            state_inputs += f'<input type="hidden" name="ignore_version" value="{escape_html(version)}">'
        note = "撤销后，关联的紧急工单将恢复为待办。" if version else f"撤销后，{subject}会恢复为原来的处理状态。"
    elif version:
        note = f"忽略{subject}会同时将关联的紧急工单移出待办。此操作不会发送微信消息。"
    else:
        note = f"将{subject}标为无需回复。此操作不会发送微信消息。"
    return _inbox_operation(
        seq, action, label,
        f'<form class="inbox-operation-form" method="post" action="/dashboard/librarian/inbox/{seq}/{action}">'
        f'{state_inputs}<p class="panel-note">{note}</p>'
        f'{_emergency_ignore_confirmation(row) if version and not ignored else ""}'
        f'<button class="button button--xs" type="submit">确认{label}</button></form>',
    )


def _render_inbox_remediation_controls(
    row: Mapping[str, object],
    *,
    can_manage: bool,
    can_escalate: bool,
    can_reply: bool,
    is_text_eligible: bool,
    active_view: str,
    show_closed: bool,
    hide_auto_replied: bool = False,
    inbox_filter: str | None = None,
    page_size: int = PAGE_SIZE,
    inbox_page: int = 1,
    cases_page: int = 1,
    emergency_page: int = 1,
    closed_page: int = 1,
    batch_seqs: str = "",
) -> list[tuple[str, str]]:
    seq = _safe_int(row.get("seq"), 0)
    if seq <= 0 or not can_manage:
        return []
    raw_fb_id = row.get("feedback_id")
    fb_id = _safe_int(raw_fb_id, 0) if raw_fb_id is not None else 0
    raw_case_id = row.get("staff_case_id")
    case_id = _safe_int(raw_case_id, 0) if raw_case_id is not None else 0
    state_inputs = _inbox_form_state_inputs(
        active_view=active_view,
        show_closed=show_closed,
        hide_auto_replied=hide_auto_replied,
        inbox_filter=inbox_filter,
        page_size=page_size,
        inbox_page=inbox_page,
        cases_page=cases_page,
        emergency_page=emergency_page,
        closed_page=closed_page,
        batch_seqs=batch_seqs,
    )
    parts: list[tuple[str, str]] = []
    subject = "本批私信" if batch_seqs else "这条私信"
    if is_text_eligible and fb_id <= 0 and case_id <= 0:
        raw_quota = row.get("reply_quota")
        quota = raw_quota if isinstance(raw_quota, Mapping) else {}
        receipt_html = (
            '<label class="inbox-receipt-check">'
            '<input type="checkbox" name="send_receipt" value="yes"> 同时补发反馈回执'
            "</label>"
            if can_reply and quota.get("can_reply", False)
            else ""
        )
        parts.append(_inbox_operation(
            seq, "to-feedback", "转入反馈",
            f'<form class="inbox-operation-form" method="post" action="/dashboard/librarian/inbox/{seq}/to-feedback">'
            f'{state_inputs}<p class="panel-note">将{subject}收录到「意见反馈」。</p>{receipt_html}'
            '<button class="button button--xs" type="submit">确认转入</button></form>',
        ))
    if can_escalate and case_id <= 0:
        note = "将本批私信合并为一条人工工单，供馆员跟进。" if batch_seqs else "创建一条人工工单，供馆员跟进。"
        parts.append(_inbox_operation(
            seq, "to-staff", "转人工工单",
            f'<form class="inbox-operation-form" method="post" action="/dashboard/librarian/inbox/{seq}/to-staff">'
            f'{state_inputs}<p class="panel-note">{note}</p>'
            '<button class="button button--xs" type="submit">确认转人工工单</button></form>',
        ))
    return parts


def _department_transfer_fields(
    *, owner: str, department: str | None, can_manage: bool, transfer_version: int,
) -> tuple[str, str] | None:
    if not can_manage or owner not in DEPARTMENT_LABELS or (department is not None and department != owner):
        return None
    if owner == "circulation":
        options = "".join(
            f'<option value="{escape_html(key)}">{escape_html(label)}</option>'
            for key, label in DEPARTMENT_LABELS.items() if key != "circulation"
        )
        controls = (
            '<label>目标部门<select class="form-control" name="target_department" required>'
            '<option value="">请选择部门</option>' + options + '</select></label>'
            '<label>内部转派说明（可选）<input class="form-control" name="reason" maxlength="500"></label>'
        )
        label = "转到其他部门"
    else:
        controls = (
            '<input type="hidden" name="target_department" value="circulation">'
            '<label>内部退回理由<input class="form-control" name="reason" maxlength="500" required></label>'
        )
        label = "退回流通部"
    return label, (
        f'<input type="hidden" name="expected_department" value="{escape_html(owner)}">'
        f'<input type="hidden" name="expected_version" value="{int(transfer_version)}">{controls}'
    )


def _is_inbox_text_eligible(row: Mapping[str, Any]) -> bool:
    content = str(row.get("content") or "").strip()
    return (
        str(row.get("msg_type") or "").strip().lower() in ("", "text")
        and str(row.get("filter_category") or "").strip().lower() != "gray_enroll"
        and bool(content)
        and str(row.get("filter_reason") or "").strip().lower() != "wechat_unsupported_placeholder"
        and not is_wechat_unsupported_placeholder(content)
    )


def _render_inbox_message(row: Mapping[str, Any], seq: int, *, show_time: bool = True) -> str:
    raw_content = str(row["content"] or "").strip()
    content = raw_content
    msg_type = str(row["msg_type"] or "").strip().lower()
    category = str(row["filter_category"] or "").strip().lower()
    filter_reason = str(row.get("filter_reason") or "").strip().lower()
    link_meta = _normalize_link_meta(row.get("link_meta"))
    attachment = _normalize_attachment(row.get("attachment"))
    is_sticker_placeholder = (
        category != "gray_enroll"
        and (filter_reason == "wechat_unsupported_placeholder" or is_wechat_unsupported_placeholder(raw_content))
    )
    badge_html = ""
    if category == "gray_enroll":
        badge_html = '<span class="badge special">测试名单口令消息</span>'
        content = "测试名单信息内容不展示"
        link_meta = None
        attachment = None
    elif is_sticker_placeholder:
        badge_html = '<span class="badge special">表情包或暂不支持</span>'
        content = WECHAT_UNSUPPORTED_FRIENDLY_TEXT
        link_meta = None
        attachment = None
    elif category == "emergency":
        badge_html = '<span class="badge urgent">紧急消息</span>'
        if not content:
            content = "[紧急消息]"
    elif msg_type and msg_type != "text":
        type_label = _NON_TEXT_TYPES.get(msg_type, "其他消息")
        badge_html = f'<span class="badge special">{escape_html(type_label)}</span>'
        if not content:
            content = f"[{type_label}]"
    elif not content:
        content = "[空消息]"

    title = content
    inner_html = f"{badge_html}{escape_html(content)}"
    if is_sticker_placeholder or category == "gray_enroll":
        inner_html = f'{badge_html}<span class="inbox-placeholder-note">{escape_html(content)}</span>'
    elif attachment is not None:
        img_badge = badge_html or '<span class="badge special">图片消息</span>'
        extra_text = raw_content if raw_content and raw_content not in _IMAGE_PLACEHOLDER_TEXTS else ""
        f_status = attachment["fetch_status"]
        if f_status == "pending":
            hint_label = "图片加载中，点击查看"
        elif f_status != "ready":
            hint_label = "图片暂不可查看"
        elif attachment["is_gif"]:
            hint_label = "点击查看动图"
        else:
            hint_label = "点击查看图片"
        title = f"{extra_text} · {hint_label}" if extra_text else hint_label
        inner_html = f'{img_badge}<span class="inbox-image-hint">{_IMAGE_PICK_ICON_SVG}{escape_html(title)}</span>'

    if link_meta is not None and attachment is None:
        card_html = render_link_card_html(link_meta)
        link_badge = badge_html if category == "emergency" else ""
        redundant_texts = {"", "[链接消息]", link_meta["url"], link_meta["title"]}
        extra_text = "" if raw_content in redundant_texts else raw_content
        if seq > 0:
            trigger_title = extra_text or link_meta["title"] or link_meta["url"]
            trigger_text = extra_text or "查看会话"
            head_html = (
                f'<button type="button" class="inbox-text--trigger inbox-rich-trigger" '
                f'data-inbox-history-seq="{seq}" aria-haspopup="dialog" '
                f'title="{escape_html(trigger_title)}">{link_badge}{escape_html(trigger_text)}</button>'
            )
        else:
            head_html = f"{link_badge}{escape_html(extra_text)}"
        text_html = f'<div class="inbox-text inbox-text--rich">{head_html}{card_html}</div>'
    elif seq > 0:
        text_html = (
            f'<button type="button" class="inbox-text inbox-text--trigger" '
            f'data-inbox-history-seq="{seq}" aria-haspopup="dialog" '
            f'title="{escape_html(title)}">{inner_html}</button>'
        )
    else:
        text_html = f'<p class="inbox-text" title="{escape_html(title)}">{inner_html}</p>'

    if not show_time:
        return f'<div class="inbox-row-message">{text_html}</div>'

    raw_received = str(row.get("received_at_utc") or "").strip()
    try:
        stamp = datetime.fromisoformat(raw_received.replace("Z", "+00:00"))
    except ValueError:
        short_time = raw_received or "--:--"
        full_time = raw_received
        iso_time = ""
    else:
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        local = stamp.astimezone(_SHANGHAI)
        short_time = local.strftime("%m-%d %H:%M")
        full_time = local.strftime("%Y-%m-%d %H:%M")
        iso_time = local.isoformat(timespec="minutes")
    return (
        f'<div class="inbox-row-message">{text_html}'
        f'<time class="inbox-time" datetime="{escape_html(iso_time)}" title="{escape_html(full_time)}">'
        f'{escape_html(short_time)}</time></div>'
    )


def _render_session_cases(row: Mapping[str, Any]) -> str:
    cases = row["session_cases"]
    if not cases:
        return ""
    entries = []
    for case in cases:
        badge = _case_badge(case)
        kind = _CASE_KIND_LABELS.get(case["case_kind"], "工单")
        case_id = case["case_id"]
        if case_id is not None:
            label = f"{kind} #{case_id}"
            if case["summary"]:
                label += f' · {case["summary"]}'
            text = escape_html(label)
            link = (
                '<button type="button" class="case-history-trigger inbox-session-case-label" '
                f'data-inbox-history-seq="{int(case["seq"])}" data-session-case-link aria-haspopup="dialog" '
                f'title="{text}">{text}</button>'
            )
        else:
            link = f'<span class="inbox-session-case-label">{escape_html(kind)}</span>'
        status = (
            f'<span class="badge {badge["status_tone"]}">{escape_html(badge["status_label"])}</span>'
            if badge else ""
        )
        entries.append(f'<div class="inbox-session-case">{link}{status}</div>')
    body = "".join(entries)
    if len(cases) == 1:
        return f'<div class="inbox-session-cases">{body}</div>'
    total = sum(case["status"] != "ignored" for case in cases)
    closed = sum(case["status"] == "closed" for case in cases)
    label = f"工单已完成 {closed}/{total}" if total else "工单均已忽略"
    return (
        f'<details class="queue-details inbox-session-cases" data-inbox-toggle-key="cases-{row["session_seq"]}">'
        f'<summary>{label}</summary>{body}</details>'
    )


def _render_session_state(row: Mapping[str, Any], *, auto_replied: bool, staff_replied: bool) -> str:
    if row["session_ignored"]:
        return '<span class="badge muted case-state">已忽略</span>'
    if not row["session_handled"]:
        if not row["previous_batches"] and any(
            member.get("ignored") or member.get("auto_replied") or member.get("staff_replied")
            for member in row.get("messages", ())
        ):
            return '<span class="badge ochre case-state">部分已处理 · 未回复</span>'
        return '<span class="badge teal case-state">未回复</span>'
    if auto_replied:
        _, sent_kinds = _row_auto_reply_info(row)
        if sent_kinds and sent_kinds[-1] in _HANDOFF_TRIGGER_KINDS:
            return '<span class="badge ochre case-state">智能客服已回复·转人工</span>'
        return '<span class="badge good case-state">智能客服已回复</span>'
    if staff_replied:
        return '<span class="badge good case-state">馆员已回复</span>'
    return '<span class="badge good case-state">已处理</span>'


def _render_inbox_batch(
    store: SupportStore,
    row: Mapping[str, Any],
    *,
    can_reply: bool,
    can_ignore: bool,
    department: str | None,
    page_state: Mapping[str, Any],
    session: bool = False,
) -> str:
    seq = _safe_int(row.get("seq"), 0)
    members = row.get("messages") or (row,)
    batch_seqs = ",".join(str(member["seq"]) for member in members) if len(members) > 1 else ""
    action_state = dict(page_state, batch_seqs=batch_seqs)
    row_can_manage = can_ignore and bool(row["can_manage"])
    case_ids = {_safe_int(member["resolved_case_id"], 0) for member in members}
    versions = {member["ignore_version"] for member in members if member.get("ignore_version")}
    non_gray = all(str(member["filter_category"] or "").strip().lower() != "gray_enroll" for member in members)
    text_eligible = [_is_inbox_text_eligible(member) for member in members]
    is_text_eligible = all(text_eligible)
    is_ignored = bool(row.get("ignored"))
    previous_batches = row["previous_batches"] if session else ()
    state_html = _render_inbox_state(row) if previous_batches or not session else ""
    auto_replies_html, has_sent_reply = _render_auto_replies(
        row, can_reply=can_reply, department=department, **action_state,
    )
    session_meta = cases_html = previous_html = ""
    if session:
        auto_replied = bool(row["session_auto_handled"] and row["auto_replied"] and all(
            batch["auto_replied"] for batch in previous_batches
        ))
        staff_replied = bool(row["session_handled"] and row["staff_replied"] and all(
            batch["staff_replied"] for batch in previous_batches
        ))
        session_state = _render_session_state(row, auto_replied=auto_replied, staff_replied=staff_replied)
        if previous_batches:
            state_html = '<span class="inbox-batch-label">最新批次</span>' + (
                "" if has_sent_reply and not is_ignored else state_html
            )
        else:
            state_html = "" if has_sent_reply and auto_replied and not is_ignored else session_state
        emergency = any(case["case_kind"] == "emergency" and case["status"] == "open" for case in row["session_cases"])
        if not emergency:
            emergency = any(
                member["filter_category"] == "emergency" and member["resolved_case_id"] is None
                and not (member["ignored"] or member["auto_replied"] or member["staff_replied"])
                for batch in (*previous_batches, row)
                for member in batch.get("messages") or (batch,)
            )
        urgent_html = '<span class="badge urgent">紧急事项待处理</span>' if emergency else ""
        activity_short, activity_full = _format_utc8_pair(row["session_activity"])
        session_meta = (
            '<div class="inbox-session-meta">'
            f'<span class="inbox-session-count">会话 {row["session_message_count"]} 条消息</span>'
            f'{session_state if previous_batches else ""}{urgent_html}'
            f'<time class="inbox-time" datetime="{escape_html(row["session_activity"])}" '
            f'title="最后交流 {escape_html(activity_full)}">最后交流 {escape_html(activity_short)}</time></div>'
        )
        cases_html = _render_session_cases(row)
        if previous_batches:
            older = "".join(_render_inbox_batch(
                store, batch, can_reply=can_reply, can_ignore=can_ignore,
                department=department, page_state=page_state,
            ) for batch in previous_batches)
            previous_html = (
                '<details class="queue-details inbox-previous-batches" '
                f'data-inbox-toggle-key="previous-{row["session_seq"]}">'
                f'<summary>查看更早消息及操作（{len(previous_batches)} 批）</summary>{older}</details>'
            )
    else:
        if has_sent_reply and not is_ignored:
            state_html = ""
        badge = _case_badge(row.get("case_summary"))
        if badge:
            state_html += f'<span class="badge {badge["status_tone"]}">{escape_html(badge["status_label"])}</span>'
    state_html += auto_replies_html
    reply_logs_html = _render_staff_replies(row)
    actions: list[tuple[str, str]] = []
    if row_can_manage and len(case_ids - {0}) <= 1 and len(versions) <= 1:
        actions.append(_render_inbox_ignore_control(row, **action_state))
    feedback_ids = {_safe_int(member.get("feedback_id"), 0) for member in members}
    feedback_id = _safe_int(row.get("feedback_id"), 0)
    if is_text_eligible and feedback_id > 0 and len(feedback_ids) == 1:
        state_html += f'<span class="badge good">已入反馈 #{feedback_id}</span>'
    actions.extend(_render_inbox_remediation_controls(
        row, can_manage=can_ignore, can_reply=can_reply,
        can_escalate=row_can_manage and non_gray and any(text_eligible) and case_ids == {0},
        is_text_eligible=is_text_eligible and case_ids == {0} and feedback_ids == {0},
        **action_state,
    ))

    reply_trigger = ""
    if can_reply and seq > 0:
        raw_quota = row.get("reply_quota")
        reply_trigger = _history_reply_trigger(seq, raw_quota if isinstance(raw_quota, Mapping) else None)
    if row_can_manage and non_gray and len(case_ids) == 1:
        linked_id = next(iter(case_ids))
        linked_case = store.get_staff_case_target(linked_id) if linked_id else None
        transfer = _department_transfer_fields(
            owner=str(linked_case.get("department") or "") if linked_case else "circulation",
            department=department, can_manage=True,
            transfer_version=int(linked_case.get("transfer_version", 0)) if linked_case else 0,
        )
        if transfer is not None:
            label, fields = transfer
            actions.append(_inbox_operation(
                seq, "transfer", label,
                f'<form class="inbox-operation-form" method="post" action="/dashboard/librarian/inbox/{seq}/transfer">'
                f'{_inbox_form_state_inputs(**action_state)}{fields}'
                f'<button class="button button--xs" type="submit">确认{label}</button></form>',
            ))
    row_actions = _row_actions(seq, reply_trigger, actions)
    message_html = "".join(_render_inbox_message(
        member, int(member["seq"]), show_time=not session or bool(batch_seqs),
    ) for member in members)
    if session or batch_seqs:
        batch_count = (
            f'<span class="badge muted inbox-message-count">本批 {len(members)} 条消息</span>'
            if batch_seqs and (not session or previous_batches) else ""
        )
        message_html = (
            '<div class="inbox-row-message inbox-row-message--group">'
            f'{session_meta}{batch_count}{message_html}</div>'
        )
    body = f'{message_html}<div class="inbox-state-group">{state_html}</div>{reply_logs_html}{row_actions}'
    batch_attr = f' data-session-batch-seq="{seq}"'
    if batch_seqs or not session:
        batch_attr += f' data-batch-seqs="{escape_html(batch_seqs)}"'
    if not session:
        row_cls = "case-row--compact inbox-session-batch" + (" case-row--ignored" if is_ignored else "")
        return f'<div class="{row_cls}"{batch_attr}>{body}</div>'

    session_seq = int(row["session_seq"])
    ignored = bool(row["session_ignored"])
    row_cls = "case-row case-row--compact" + (" case-row--ignored" if ignored else "")
    return (
        f'<li class="{row_cls}" id="inbox-{session_seq}" data-inbox-seq="{session_seq}"{batch_attr} '
        f'data-auto-replied="{int(auto_replied)}" data-staff-replied="{int(staff_replied)}" data-ignored="{int(ignored)}" '
        f'data-auto-handled="{int(row["session_auto_handled"])}" data-handled="{int(row["session_handled"])}">'
        f'{body}{cases_html}{previous_html}</li>'
    )


def render_inbox(
    store: SupportStore,
    *,
    before: int | None = None,
    page: int = 1,
    through_seq: int | None = None,
    page_size: int = PAGE_SIZE,
    cases_page: int = 1,
    emergency_page: int = 1,
    closed_page: int = 1,
    can_reply: bool = False,
    can_ignore: bool = False,
    active_view: str = "all",
    show_closed: bool = False,
    hide_auto_replied: bool = False,
    inbox_filter: str | None = None,
    department: str | None = None,
    total_count: int | None = None,
) -> str:
    """Render retained reader conversations with original batch-scoped operations."""
    view = active_view if active_view in _VALID_VIEWS else "all"
    resolved_filter = normalize_inbox_filter(inbox_filter, hide_auto_replied=hide_auto_replied)
    safe_size = normalize_page_size(page_size)
    requested_page = max(1, int(page)) if before is None else 1
    if before is not None:
        through_seq = None
    elif through_seq is None:
        through_seq = store.max_librarian_inbox_seq()
    resolved_total = (
        max(0, int(total_count))
        if total_count is not None
        else store.count_librarian_inbox(inbox_filter=resolved_filter, through_seq=through_seq, group_sessions=True)
    )
    total_pages = max(1, (resolved_total + safe_size - 1) // safe_size)

    if before is not None:
        rows = store.list_librarian_inbox(
            department=department,
            before=before,
            limit=safe_size + 1,
            inbox_filter=resolved_filter,
            group_sessions=True,
        )
        has_older = len(rows) > safe_size
        page_rows = rows[:safe_size]
        current_page = 1
    else:
        current_page = min(requested_page, total_pages)
        page_rows = store.list_librarian_inbox(
            department=department,
            through_seq=through_seq,
            limit=safe_size,
            offset=(current_page - 1) * safe_size,
            inbox_filter=resolved_filter,
            group_sessions=True,
        )

    latest_href = _inbox_paging_href(
        before=None,
        active_view=view,
        show_closed=show_closed,
        inbox_filter=resolved_filter,
        inbox_page=1,
        cases_page=cases_page,
        emergency_page=emergency_page,
        closed_page=closed_page,
        page_size=safe_size,
    )
    filter_toggle = _render_inbox_filter_toggle(
        active_view=view,
        show_closed=show_closed,
        inbox_filter=resolved_filter,
        cases_page=cases_page,
        emergency_page=emergency_page,
        closed_page=closed_page,
        page_size=safe_size,
    )
    if not page_rows:
        latest = (
            f'<nav class="inbox-paging" aria-label="私信分页"><a href="{latest_href}">返回最新</a></nav>'
            if before is not None or requested_page > 1
            else ""
        )
        chip = "0 个会话"
        if resolved_filter == INBOX_FILTER_HIDE_REPLIED:
            empty_note = "当前没有未回复的读者私信。"
        elif resolved_filter == INBOX_FILTER_HIDE_AUTO:
            empty_note = "当前没有未由智能客服回复的读者私信。"
        else:
            empty_note = "当前没有保留中的读者私信。"
        return (
            '<section class="panel queue-panel" data-inbox-count="0" data-inbox-total="0">'
            '<div class="panel-head">'
            f'<div class="panel-head-title"><h2>读者私信</h2><span class="period-chip">{chip}</span></div>'
            f'<div class="panel-head-actions">{filter_toggle}</div>'
            "</div>"
            f'<p class="panel-note">{empty_note}</p>{latest}</section>'
        )

    page_state = dict(
        active_view=view, show_closed=show_closed, inbox_filter=resolved_filter,
        page_size=safe_size, inbox_page=current_page, cases_page=cases_page,
        emergency_page=emergency_page, closed_page=closed_page,
    )
    items = [_render_inbox_batch(
        store, row, can_reply=can_reply, can_ignore=can_ignore,
        department=department, page_state=page_state, session=True,
    ) for row in page_rows]

    paging = ""
    if before is not None:
        if has_older:
            older_href = _inbox_paging_href(
                before=int(page_rows[-1]["session_seq"]),
                active_view=view,
                show_closed=show_closed,
                inbox_filter=resolved_filter,
                cases_page=cases_page,
                emergency_page=emergency_page,
                closed_page=closed_page,
                page_size=safe_size,
            )
            paging = (
                '<nav class="inbox-paging" aria-label="私信分页">'
                f'<a href="{older_href}">更早私信</a>'
                f'<a href="{latest_href}">返回最新</a>'
                "</nav>"
            )
        else:
            paging = f'<nav class="inbox-paging" aria-label="私信分页"><a href="{latest_href}">返回最新</a></nav>'
    elif total_pages > 1 or requested_page > 1:
        nav_parts = [f'<span class="paging-meta">第 {current_page} / {total_pages} 页（共 {resolved_total} 个会话）</span>']
        if requested_page > 1:
            nav_parts.append(f'<a href="{latest_href}">返回最新</a>')
        if current_page > 1:
            prev_href = latest_href
            if current_page > 2:
                prev_href = _inbox_paging_href(
                    before=None,
                    active_view=view,
                    show_closed=show_closed,
                    inbox_filter=resolved_filter,
                    inbox_page=current_page - 1,
                    through_seq=through_seq,
                    cases_page=cases_page,
                    emergency_page=emergency_page,
                    closed_page=closed_page,
                    page_size=safe_size,
                )
            nav_parts.append(f'<a href="{prev_href}">上一页</a>')
        if current_page < total_pages:
            next_href = _inbox_paging_href(
                before=None,
                active_view=view,
                show_closed=show_closed,
                inbox_filter=resolved_filter,
                inbox_page=current_page + 1,
                through_seq=through_seq,
                cases_page=cases_page,
                emergency_page=emergency_page,
                closed_page=closed_page,
                page_size=safe_size,
            )
            nav_parts.append(f'<a href="{next_href}">下一页（更早私信）</a>')
        paging = f'<nav class="inbox-paging" aria-label="私信分页">{"".join(nav_parts)}</nav>'

    chip = (
        f"{len(page_rows)}/{resolved_total} 个会话"
        if (before is None and total_pages > 1)
        else f"{len(page_rows)} 个会话"
    )
    return (
        f'<section class="panel queue-panel" data-inbox-count="{len(page_rows)}" data-inbox-total="{resolved_total}">'
        '<div class="panel-head">'
        f'<div class="panel-head-title"><h2>读者私信</h2><span class="period-chip">{chip}</span></div>'
        f'<div class="panel-head-actions">{filter_toggle}</div>'
        "</div>"
        f'<ul class="case-list">{"".join(items)}</ul>{paging}</section>'
    )
