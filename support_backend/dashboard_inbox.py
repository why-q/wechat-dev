"""Librarian inbox rendering (compact list with optional 48h direct reply)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta, timezone

from .db import SupportStore
from .shared import escape_html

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
_AUTO_REPLY_KIND_LABELS = {
    "preset_exact": "标准预设",
    "preset_learned": "自学习预设",
    "preset_decision": "智能预设",
    "tier2_short": "大模型回答",
    "tier2_long": "大模型引文回答",
    "clarify": "智能追问",
    "case_ack_close": "结案确认",
    "staff_case_reopened": "续接工单提示",
    "fallback_staff": "转人工提示",
    "fallback_unknown": "兜底提示",
    "fallback_clarify_limit": "澄清上限转人工",
    "fallback_tier2_unavailable": "降级转人工",
    "fallback_tier2_error": "异常转人工",
    "fallback_unsupported": "暂不支持转人工",
    "emergency": "紧急自动回复",
    "feedback": "反馈确认",
    "greeting": "问候回复",
    "vague_complaint": "抱怨引导回复",
    "gray_enroll": "灰度入组确认",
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


def _format_remaining_short(seconds: int) -> str:
    secs = max(0, int(seconds))
    if secs >= 3600:
        return f"{secs // 3600}h"
    if secs > 0:
        return f"{max(1, (secs + 59) // 60)}m"
    return "0m"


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
    inbox_page: int = 1,
    cases_page: int = 1,
    closed_page: int = 1,
    page_size: int = PAGE_SIZE,
) -> str:
    params: list[str] = []
    if before is not None:
        params.append(f"before={int(before)}")
    if active_view != "all":
        params.append(f"view={active_view}")
    if show_closed:
        params.append("show=all")
    if hide_auto_replied:
        params.append("inbox_filter=unreplied")
    if page_size != PAGE_SIZE:
        params.append(f"page_size={int(page_size)}")
    if cases_page > 1:
        params.append(f"cases_page={int(cases_page)}")
    if closed_page > 1:
        params.append(f"closed_page={int(closed_page)}")
    if before is None and inbox_page > 1:
        params.append(f"inbox_page={int(inbox_page)}")
    if before is not None:
        return f"?{'&'.join(params)}"
    if params:
        return f"/dashboard/librarian?{'&'.join(params)}"
    return "/dashboard/librarian"


def _render_inbox_filter_toggle(
    *,
    active_view: str,
    show_closed: bool,
    hide_auto_replied: bool,
    cases_page: int = 1,
    closed_page: int = 1,
    page_size: int = PAGE_SIZE,
) -> str:
    all_href = _inbox_paging_href(
        before=None,
        active_view=active_view,
        show_closed=show_closed,
        hide_auto_replied=False,
        cases_page=cases_page,
        closed_page=closed_page,
        page_size=page_size,
    )
    unreplied_href = _inbox_paging_href(
        before=None,
        active_view=active_view,
        show_closed=show_closed,
        hide_auto_replied=True,
        cases_page=cases_page,
        closed_page=closed_page,
        page_size=page_size,
    )
    all_curr = ' aria-current="true"' if not hide_auto_replied else ""
    unreplied_curr = ' aria-current="true"' if hide_auto_replied else ""
    return (
        '<div class="case-filter-toggle" role="group" aria-label="私信智能回复筛选" data-inbox-filter-toggle="1">'
        f'<a href="{all_href}" data-inbox-filter="all"{all_curr}>全部私信</a>'
        f'<a href="{unreplied_href}" data-inbox-filter="unreplied"{unreplied_curr}>隐藏智能客服已回复</a>'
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
    return bool(row.get("auto_replied")) or bool(sent_kinds), sent_kinds


def _render_inbox_state(row: Mapping[str, object]) -> str:
    is_auto_replied, sent_kinds = _row_auto_reply_info(row)
    if is_auto_replied:
        latest_kind = sent_kinds[-1] if sent_kinds else ""
        if latest_kind in _HANDOFF_TRIGGER_KINDS:
            return '<span class="badge ochre case-state">智能客服已回复·转人工</span>'
        return '<span class="badge good case-state">智能客服已回复</span>'
    return '<span class="case-state">未结案</span>'


def _inbox_form_state_inputs(
    *,
    active_view: str,
    show_closed: bool,
    hide_auto_replied: bool = False,
    page_size: int = PAGE_SIZE,
    inbox_page: int = 1,
    cases_page: int = 1,
    closed_page: int = 1,
) -> str:
    show_val = "all" if show_closed else "open"
    filter_val = "unreplied" if hide_auto_replied else "all"
    extra_hidden = ""
    if page_size != PAGE_SIZE:
        extra_hidden += f'<input type="hidden" name="page_size" value="{int(page_size)}">'
    if inbox_page > 1:
        extra_hidden += f'<input type="hidden" name="inbox_page" value="{int(inbox_page)}">'
    if cases_page > 1:
        extra_hidden += f'<input type="hidden" name="cases_page" value="{int(cases_page)}">'
    if closed_page > 1:
        extra_hidden += f'<input type="hidden" name="closed_page" value="{int(closed_page)}">'
    return (
        f'<input type="hidden" name="view" value="{escape_html(active_view)}">'
        f'<input type="hidden" name="show" value="{show_val}">'
        f'<input type="hidden" name="inbox_filter" value="{filter_val}">'
        f"{extra_hidden}"
    )


def _render_auto_replies(
    row: Mapping[str, object],
    *,
    can_reply: bool = False,
    active_view: str = "all",
    show_closed: bool = False,
    hide_auto_replied: bool = False,
    page_size: int = PAGE_SIZE,
    inbox_page: int = 1,
    cases_page: int = 1,
    closed_page: int = 1,
) -> str:
    raw_replies = row.get("auto_replies")
    if not isinstance(raw_replies, Sequence) or isinstance(raw_replies, (str, bytes)):
        return ""
    seq = _safe_int(row.get("seq"), 0)
    raw_quota = row.get("reply_quota")
    quota = raw_quota if isinstance(raw_quota, Mapping) else {}
    quota_can_reply = bool(quota.get("can_reply", False))
    state_inputs = (
        _inbox_form_state_inputs(
            active_view=active_view,
            show_closed=show_closed,
            hide_auto_replied=hide_auto_replied,
            page_size=page_size,
            inbox_page=inbox_page,
            cases_page=cases_page,
            closed_page=closed_page,
        )
        if (can_reply and quota_can_reply)
        else ""
    )
    parts: list[str] = []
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
        operator = str(rep.get("operator_username") or "").strip()
        actions_html = ""
        if status == "shadow":
            cls = "inbox-auto-reply inbox-auto-reply--shadow"
            who = "智能客服（影子未发送）"
            if can_reply and quota_can_reply and seq > 0 and reply_id > 0:
                actions_html = (
                    '<div class="inbox-auto-reply-actions">'
                    '<details class="shadow-send-details">'
                    '<summary class="button button--xs">采用并发送</summary>'
                    f'<form class="shadow-send-form" method="post" '
                    f'action="/dashboard/librarian/inbox/{seq}/shadow/{reply_id}/send">'
                    f"{state_inputs}"
                    '<input type="hidden" name="confirm" value="yes">'
                    '<span class="shadow-send-confirm-note">确认立即通过微信发给读者？</span>'
                    '<button class="button button--xs" type="submit">确认发送</button>'
                    "</form>"
                    "</details>"
                    '<button class="button button--xs button--quiet" type="button" '
                    'data-fill-shadow="1">填入回复框</button>'
                    "</div>"
                )
        elif status == "failed":
            cls = "inbox-auto-reply inbox-auto-reply--failed"
            who = "智能客服（发送失败）"
        else:
            cls = "inbox-auto-reply inbox-auto-reply--sent"
            who = f"智能客服（{operator} 确认实发）" if operator else "智能客服"
        meta_parts = [who, kind_label]
        if hm:
            meta_parts.append(hm)
        meta = " · ".join(meta_parts)
        parts.append(
            f'<div class="{cls}">'
            f'<span class="inbox-auto-reply-meta">{escape_html(meta)}</span>'
            f'<p class="inbox-auto-reply-body">{escape_html(content)}</p>'
            f"{actions_html}"
            "</div>"
        )
    if not parts:
        return ""
    return f'<div class="inbox-auto-replies">{"".join(parts)}</div>'


def _render_staff_replies(row: Mapping[str, object]) -> str:
    raw_replies = row.get("staff_replies")
    if not isinstance(raw_replies, Sequence) or isinstance(raw_replies, (str, bytes)):
        return ""
    parts: list[str] = []
    for rep in raw_replies:
        if not isinstance(rep, Mapping):
            continue
        content = str(rep.get("content") or "").strip()
        if not content:
            continue
        operator = str(rep.get("operator_username") or "").strip() or "馆员"
        hm = _format_reply_hm(rep.get("created_hm") or rep.get("created_at_utc") or "")
        who = f"{operator} {hm}" if hm else operator
        status = str(rep.get("status") or "").strip().lower()
        prefix = "发送失败" if status == "failed" else "已回复"
        parts.append(f'<p class="inbox-reply-log">{prefix}（{escape_html(who)}）：{escape_html(content)}</p>')
    return "".join(parts)


def _render_inbox_reply_control(
    row: Mapping[str, object],
    *,
    can_draft_preset: bool,
    active_view: str,
    show_closed: bool,
    hide_auto_replied: bool = False,
    page_size: int = PAGE_SIZE,
    inbox_page: int = 1,
    cases_page: int = 1,
    closed_page: int = 1,
) -> str:
    seq = _safe_int(row.get("seq"), 0)
    raw_quota = row.get("reply_quota")
    quota = raw_quota if isinstance(raw_quota, Mapping) else {}
    quota_can_reply = bool(quota.get("can_reply", False))
    sent = max(0, _safe_int(quota.get("sent_in_window"), 0))
    limit = max(1, _safe_int(quota.get("quota_limit"), 5))
    rem_sec = max(0, _safe_int(quota.get("window_remaining_seconds"), 0))
    blocked_reason = str(quota.get("blocked_reason") or "").strip().lower()
    window_open = bool(quota.get("window_open", False))

    if quota_can_reply:
        if rem_sec > 0:
            summary_text = f"回复（剩{_format_remaining_short(rem_sec)}·{sent}/{limit}）"
        else:
            summary_text = "回复"
        state_inputs = _inbox_form_state_inputs(
            active_view=active_view,
            show_closed=show_closed,
            hide_auto_replied=hide_auto_replied,
            page_size=page_size,
            inbox_page=inbox_page,
            cases_page=cases_page,
            closed_page=closed_page,
        )
        hint_html = (
            '<span class="panel-note">自动检测可沉淀模板</span>'
            if can_draft_preset
            else ""
        )
        return (
            '<details class="inbox-reply-details">'
            f"<summary>{escape_html(summary_text)}</summary>"
            f'<form class="reply-form" method="post" action="/dashboard/librarian/inbox/{seq}/reply">'
            f"{state_inputs}"
            '<textarea class="form-control reply-textarea" name="reply_text" rows="2" maxlength="600" '
            'required placeholder="输入要直接发送给读者的微信回复（≤1800字节）"></textarea>'
            '<div class="reply-form-actions">'
            f"{hint_html}"
            '<button class="button button--xs" type="submit">发送微信回复</button>'
            "</div>"
            "</form>"
            "</details>"
        )

    blocked_tag = "额度满" if (blocked_reason == "quota_exhausted" or (window_open and sent >= limit)) else "超48h"
    return (
        '<details class="inbox-reply-details">'
        f'<summary><span class="inbox-quota-blocked">{blocked_tag}</span></summary>'
        '<p class="panel-note">已超 48 小时回复窗口或已达 5 条上限，请前往微信公众号后台回复。</p>'
        "</details>"
    )


def render_inbox(
    store: SupportStore,
    *,
    before: int | None = None,
    page: int = 1,
    page_size: int = PAGE_SIZE,
    cases_page: int = 1,
    closed_page: int = 1,
    can_reply: bool = False,
    can_draft_preset: bool = False,
    active_view: str = "all",
    show_closed: bool = False,
    hide_auto_replied: bool = False,
    total_count: int | None = None,
) -> str:
    """Render retained reader DMs compactly on one line, with pagination and optional 48h direct reply controls."""
    view = active_view if active_view in _VALID_VIEWS else "all"
    safe_size = normalize_page_size(page_size)
    resolved_total = (
        max(0, int(total_count))
        if total_count is not None
        else store.count_librarian_inbox(hide_auto_replied=hide_auto_replied)
    )
    total_pages = max(1, (resolved_total + safe_size - 1) // safe_size)

    if before is not None:
        rows = store.list_librarian_inbox(
            before=before,
            limit=safe_size + 1,
            hide_auto_replied=hide_auto_replied,
        )
        has_older = len(rows) > safe_size
        page_rows = rows[:safe_size]
        current_page = 1
    else:
        current_page = max(1, min(max(1, int(page)), total_pages))
        page_rows = store.list_librarian_inbox(
            limit=safe_size,
            offset=(current_page - 1) * safe_size,
            hide_auto_replied=hide_auto_replied,
        )
        has_older = current_page < total_pages

    latest_href = _inbox_paging_href(
        before=None,
        active_view=view,
        show_closed=show_closed,
        hide_auto_replied=hide_auto_replied,
        inbox_page=1,
        cases_page=cases_page,
        closed_page=closed_page,
        page_size=safe_size,
    )
    filter_toggle = _render_inbox_filter_toggle(
        active_view=view,
        show_closed=show_closed,
        hide_auto_replied=hide_auto_replied,
        cases_page=cases_page,
        closed_page=closed_page,
        page_size=safe_size,
    )
    if not page_rows:
        latest = (
            f'<nav class="inbox-paging" aria-label="私信分页"><a href="{latest_href}">返回最新</a></nav>'
            if (before is not None or current_page > 1)
            else ""
        )
        chip = "0 条"
        empty_note = (
            "当前没有未由智能客服回复的读者私信。"
            if hide_auto_replied
            else "当前没有保留中的读者私信。"
        )
        return (
            '<section class="panel queue-panel" data-inbox-count="0" data-inbox-total="0">'
            '<div class="panel-head">'
            f'<div class="panel-head-title"><h2>读者私信</h2><span class="period-chip">{chip}</span></div>'
            f'<div class="panel-head-actions">{filter_toggle}</div>'
            "</div>"
            f'<p class="panel-note">{empty_note}</p>{latest}</section>'
        )

    items: list[str] = []
    for row in page_rows:
        content = str(row["content"] or "").strip()
        msg_type = str(row["msg_type"] or "").strip().lower()
        category = str(row["filter_category"] or "")
        badge_html = ""
        if category == "gray_enroll":
            badge_html = '<span class="badge muted">灰度入组消息</span>'
            content = "灰度入组消息，内容不展示"
        elif category == "emergency":
            badge_html = '<span class="badge urgent">紧急消息</span>'
            if not content:
                content = "[紧急消息]"
        elif msg_type and msg_type != "text":
            type_label = _NON_TEXT_TYPES.get(msg_type, "其他消息")
            badge_html = f'<span class="badge muted">{escape_html(type_label)}</span>'
            if not content:
                content = f"[{type_label}]"
        elif not content:
            content = "[空消息]"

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
            full_time = local.strftime("%Y-%m-%d %H:%M UTC+8")
            iso_time = local.isoformat(timespec="minutes")

        is_auto_replied, _ = _row_auto_reply_info(row)
        state_html = _render_inbox_state(row)
        auto_replies_html = _render_auto_replies(
            row,
            can_reply=can_reply,
            active_view=view,
            show_closed=show_closed,
            hide_auto_replied=hide_auto_replied,
            page_size=safe_size,
            inbox_page=current_page,
            cases_page=cases_page,
            closed_page=closed_page,
        )
        reply_logs_html = _render_staff_replies(row)
        reply_control_html = (
            _render_inbox_reply_control(
                row,
                can_draft_preset=can_draft_preset,
                active_view=view,
                show_closed=show_closed,
                hide_auto_replied=hide_auto_replied,
                page_size=safe_size,
                inbox_page=current_page,
                cases_page=cases_page,
                closed_page=closed_page,
            )
            if can_reply
            else ""
        )

        auto_attr = "1" if is_auto_replied else "0"
        items.append(
            f'<li class="case-row case-row--compact" data-auto-replied="{auto_attr}">'
            f'<time class="inbox-time" datetime="{escape_html(iso_time)}" title="{escape_html(full_time)}">{escape_html(short_time)}</time>'
            f'<p class="inbox-text" title="{escape_html(content)}">{badge_html}{escape_html(content)}</p>'
            f"{state_html}"
            f"{reply_logs_html}"
            f"{reply_control_html}"
            f"{auto_replies_html}"
            "</li>"
        )

    paging = ""
    if before is not None:
        if has_older:
            older_href = _inbox_paging_href(
                before=int(page_rows[-1]["seq"]),
                active_view=view,
                show_closed=show_closed,
                hide_auto_replied=hide_auto_replied,
                cases_page=cases_page,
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
    elif total_pages > 1:
        nav_parts = [f'<span class="paging-meta">第 {current_page} / {total_pages} 页（共 {resolved_total} 条）</span>']
        if current_page > 1:
            prev_href = _inbox_paging_href(
                before=None,
                active_view=view,
                show_closed=show_closed,
                hide_auto_replied=hide_auto_replied,
                inbox_page=current_page - 1,
                cases_page=cases_page,
                closed_page=closed_page,
                page_size=safe_size,
            )
            nav_parts.append(f'<a href="{latest_href}">返回最新</a>')
            nav_parts.append(f'<a href="{prev_href}">上一页</a>')
        if current_page < total_pages:
            next_href = _inbox_paging_href(
                before=None,
                active_view=view,
                show_closed=show_closed,
                hide_auto_replied=hide_auto_replied,
                inbox_page=current_page + 1,
                cases_page=cases_page,
                closed_page=closed_page,
                page_size=safe_size,
            )
            nav_parts.append(f'<a href="{next_href}">下一页（更早私信）</a>')
        paging = f'<nav class="inbox-paging" aria-label="私信分页">{"".join(nav_parts)}</nav>'

    chip = (
        f"{len(page_rows)}/{resolved_total} 条"
        if (before is None and total_pages > 1)
        else f"{len(page_rows)} 条"
    )
    return (
        f'<section class="panel queue-panel" data-inbox-count="{len(page_rows)}" data-inbox-total="{resolved_total}">'
        '<div class="panel-head">'
        f'<div class="panel-head-title"><h2>读者私信</h2><span class="period-chip">{chip}</span></div>'
        f'<div class="panel-head-actions">{filter_toggle}</div>'
        "</div>"
        f'<ul class="case-list">{"".join(items)}</ul>{paging}</section>'
    )
