"""Server-rendered Librarian Workbench components (cases queue, close forms, feedback, charts)."""

from __future__ import annotations

import math
import re
from typing import Any, Callable, Mapping, Sequence
from urllib.parse import quote

from .auth import DEPARTMENT_LABELS
from .dashboard_charts import (
    render_donut,
    render_grouped_pace_chart,
    render_micro_bar,
    render_sparkline,
    render_stack_hbar_list,
)
from .dashboard_inbox import (
    MAX_PAGE_SIZE,
    MIN_PAGE_SIZE,
    PAGE_SIZE,
    PAGE_SIZE_PRESETS,
    WECHAT_UNSUPPORTED_FRIENDLY_TEXT,
    _format_operator_identity_label,
    normalize_page_size,
    render_attachment_html,
    render_department_transfer_form,
    render_link_card_html,
    render_reply_composer_html,
    render_reply_media_bar_html,
)
from .db import INBOX_FILTER_ALL, normalize_inbox_filter
from .filters import is_wechat_unsupported_placeholder
from .shared import escape_html, render_notice_html

_IMAGE_PLACEHOLDER_TEXTS = frozenset({"[图片消息]", "[图片回复]", "[图片]"})


_VALID_VIEWS = frozenset({"all", "cases", "inbox", "feedback"})

_CASE_KIND_LABELS = {
    "staff_todo": "待办",
    "emergency": "紧急",
    "feedback": "反馈",
    "staff_action": "人工跟进",
}

_SENDER_ROLE_LABELS = {
    "reader": "读者",
    "user": "读者",
    "staff": "馆员",
    "librarian": "馆员",
    "admin": "馆员",
    "system": "系统",
    "assistant": "系统",
}

_FEEDBACK_STATUS_LABELS = {
    "recorded": ("已记录", "muted"),
    "open": ("待阅", "ochre"),
    "new": ("待阅", "ochre"),
    "pending": ("待阅", "ochre"),
    "reviewed": ("已阅", "good"),
    "closed": ("已处理", "good"),
    "resolved": ("已处理", "good"),
}

_STROKE_BY_CLASS = {
    "c-rust": "var(--rust)",
    "c-ochre": "var(--ochre)",
    "c-teal": "var(--teal)",
    "c-green": "var(--green)",
    "c-ink": "var(--ink)",
    "c-slate": "var(--slate)",
    "c-muted": "var(--c-muted-bg)",
}

_HM_PATTERN = re.compile(r"\b(\d{2}:\d{2})\b")


def _int(value: object, default: int = 0) -> int:
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        return default


def _float_or_none(value: object) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        return None
    return num if math.isfinite(num) else None


def _truncate(text: str, limit: int = 48) -> str:
    cleaned = " ".join(str(text or "").split())
    if len(cleaned) <= limit:
        return cleaned
    return f"{cleaned[: max(1, limit - 1)]}…"


def _extract_hm(raw: object) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    match = _HM_PATTERN.search(text)
    return match.group(1) if match else text


def _format_avg_minutes(value: float) -> str:
    rounded = round(value, 1)
    if abs(rounded - round(rounded)) < 1e-9:
        return str(int(round(rounded)))
    return f"{rounded:.1f}"


def _safe_case_id(raw: object) -> str:
    try:
        return str(int(raw))  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        return quote(str(raw or "").strip(), safe="")


def _default_micro_bar(segments: Sequence[tuple[str, float]]) -> str:
    return render_micro_bar(list(segments), normalize=False)


def _default_sparkline(values: Sequence[int | float]) -> str:
    return render_sparkline(list(values))


def _default_donut(
    segments: Sequence[tuple[str, int, str]],
    *,
    center_value: str,
    center_label: str,
    aria_label: str = "",
) -> str:
    chart_segments = [
        (str(label), str(color), _STROKE_BY_CLASS.get(str(color), "var(--green)"), max(0, _int(count)))
        for label, count, color in segments
    ]
    return render_donut(
        chart_segments,
        center_num=center_value,
        center_sub=center_label,
        aria_label=aria_label,
        small=True,
        stack=False,
    )


def _default_pace_chart(
    hourly_pace: Sequence[Mapping[str, Any]],
    *,
    total_created: int | None = None,
    total_closed: int | None = None,
) -> str:
    rows = [dict(item) for item in hourly_pace if isinstance(item, Mapping)]
    tot_created = (
        max(0, _int(total_created))
        if total_created is not None
        else sum(max(0, _int(item.get("created"))) for item in rows)
    )
    tot_closed = (
        max(0, _int(total_closed))
        if total_closed is not None
        else sum(max(0, _int(item.get("closed"))) for item in rows)
    )
    if not rows or (tot_created == 0 and tot_closed == 0):
        return '<p class="panel-note">今日暂无工单入队或结案记录。</p>'
    return render_grouped_pace_chart(
        rows,
        total_created=tot_created,
        total_closed=tot_closed,
    )


def _default_hbar(
    items: Sequence[tuple[str, int, str]],
    *,
    aria_label: str = "",
    show_stack_bar: bool = True,
) -> str:
    chart_items = [(str(label), str(color), max(0, _int(count))) for label, count, color in items]
    if sum(count for _, _, count in chart_items) == 0:
        return '<p class="panel-note">暂无已结耗时分布数据。</p>'
    return render_stack_hbar_list(
        chart_items,
        show_stack_bar=show_stack_bar,
        aria_label=aria_label,
    )


def _librarian_url(
    *,
    view: str = "all",
    show_closed: bool = False,
    hide_auto_replied: bool = False,
    inbox_filter: str | None = None,
    page_size: int = PAGE_SIZE,
    explicit_page_size: bool = False,
    cases_page: int = 1,
    closed_page: int = 1,
    inbox_page: int = 1,
) -> str:
    resolved_filter = normalize_inbox_filter(inbox_filter, hide_auto_replied=hide_auto_replied)
    params: list[str] = []
    if view in _VALID_VIEWS and view != "all":
        params.append(f"view={view}")
    if show_closed:
        params.append("show=all")
    if resolved_filter != INBOX_FILTER_ALL:
        params.append(f"inbox_filter={resolved_filter}")
    if explicit_page_size or page_size != PAGE_SIZE:
        params.append(f"page_size={int(page_size)}")
    if cases_page > 1:
        params.append(f"cases_page={int(cases_page)}")
    if closed_page > 1:
        params.append(f"closed_page={int(closed_page)}")
    if inbox_page > 1:
        params.append(f"inbox_page={int(inbox_page)}")
    return f"/dashboard/librarian?{'&'.join(params)}" if params else "/dashboard/librarian"


def _render_view_tabs(
    *,
    active_view: str,
    open_total: int,
    feedback_count: int,
    inbox_count: int | None,
    show_closed: bool = False,
    hide_auto_replied: bool = False,
    inbox_filter: str | None = None,
    page_size: int = PAGE_SIZE,
) -> str:
    resolved_filter = normalize_inbox_filter(inbox_filter, hide_auto_replied=hide_auto_replied)
    tabs: list[tuple[str, str, str, int | None]] = [
        ("all", _librarian_url(view="all", show_closed=show_closed, inbox_filter=resolved_filter, page_size=page_size), "全部视图", None),
        ("cases", _librarian_url(view="cases", show_closed=show_closed, inbox_filter=resolved_filter, page_size=page_size), "待办工单", open_total),
        ("inbox", _librarian_url(view="inbox", show_closed=show_closed, inbox_filter=resolved_filter, page_size=page_size), "读者私信", inbox_count),
        ("feedback", _librarian_url(view="feedback", show_closed=show_closed, inbox_filter=resolved_filter, page_size=page_size), "意见反馈", feedback_count),
    ]
    links: list[str] = []
    for key, href, label, count in tabs:
        current = ' aria-current="page"' if active_view == key else ""
        count_html = f' <span class="view-tab-count">{count}</span>' if count is not None else ""
        links.append(f'<a href="{href}"{current}>{escape_html(label)}{count_html}</a>')
    return f'<nav class="view-tabs" aria-label="视图筛选">{"".join(links)}</nav>'


def _render_page_size_control(
    *,
    active_view: str,
    show_closed: bool,
    hide_auto_replied: bool = False,
    inbox_filter: str | None = None,
    page_size: int,
) -> str:
    resolved_filter = normalize_inbox_filter(inbox_filter, hide_auto_replied=hide_auto_replied)
    preset_links: list[str] = []
    for preset in PAGE_SIZE_PRESETS:
        href = _librarian_url(
            view=active_view,
            show_closed=show_closed,
            inbox_filter=resolved_filter,
            page_size=preset,
            explicit_page_size=True,
        )
        curr = ' aria-current="true"' if page_size == preset else ""
        preset_links.append(f'<a href="{href}" data-page-size="{preset}"{curr}>{preset}</a>')
    hidden_inputs: list[str] = []
    if active_view != "all":
        hidden_inputs.append(f'<input type="hidden" name="view" value="{escape_html(active_view)}">')
    if show_closed:
        hidden_inputs.append('<input type="hidden" name="show" value="all">')
    if resolved_filter != INBOX_FILTER_ALL:
        hidden_inputs.append(f'<input type="hidden" name="inbox_filter" value="{escape_html(resolved_filter)}">')
    return (
        '<div class="page-size-control" role="region" aria-label="每页显示条数设置">'
        '<span class="page-size-label">每页条数</span>'
        f'<div class="case-filter-toggle page-size-presets" role="group" aria-label="常用每页条数">{"".join(preset_links)}</div>'
        '<form class="page-size-form" method="get" action="/dashboard/librarian">'
        f'{"".join(hidden_inputs)}'
        f'<input class="page-size-input" type="number" name="page_size" min="{MIN_PAGE_SIZE}" max="{MAX_PAGE_SIZE}" value="{page_size}" aria-label="自定义每页条数（{MIN_PAGE_SIZE}-{MAX_PAGE_SIZE}）">'
        '<button class="button button--xs button--ghost" type="submit">应用</button>'
        "</form>"
        "</div>"
    )


def _render_list_paging(
    *,
    aria_label: str,
    current_page: int,
    total_pages: int,
    total_items: int,
    href_for_page: Callable[[int], str],
) -> str:
    if total_pages <= 1:
        return ""
    parts = [f'<span class="paging-meta">第 {current_page} / {total_pages} 页（共 {total_items} 条）</span>']
    if current_page > 1:
        parts.append(f'<a href="{href_for_page(1)}">首页</a>')
        parts.append(f'<a href="{href_for_page(current_page - 1)}">上一页</a>')
    if current_page < total_pages:
        parts.append(f'<a href="{href_for_page(current_page + 1)}">下一页</a>')
        parts.append(f'<a href="{href_for_page(total_pages)}">末页</a>')
    return f'<nav class="inbox-paging" aria-label="{escape_html(aria_label)}">{"".join(parts)}</nav>'


def _render_case_filter_toggle(
    *,
    active_view: str,
    show_closed: bool,
    hide_auto_replied: bool = False,
    inbox_filter: str | None = None,
    page_size: int = PAGE_SIZE,
) -> str:
    resolved_filter = normalize_inbox_filter(inbox_filter, hide_auto_replied=hide_auto_replied)
    open_href = _librarian_url(view=active_view, show_closed=False, inbox_filter=resolved_filter, page_size=page_size)
    all_href = _librarian_url(view=active_view, show_closed=True, inbox_filter=resolved_filter, page_size=page_size)
    open_curr = ' aria-current="true"' if not show_closed else ""
    all_curr = ' aria-current="true"' if show_closed else ""
    return (
        '<div class="case-filter-toggle" role="group" aria-label="工单范围筛选">'
        f'<a href="{open_href}"{open_curr}>未结案</a>'
        f'<a href="{all_href}"{all_curr}>全部工单</a>'
        "</div>"
    )


def _render_quota_badge(quota: Mapping[str, Any] | None) -> str:
    if not isinstance(quota, Mapping) or not quota:
        return ""
    can_reply = bool(quota.get("can_reply", True))
    window_open = bool(quota.get("window_open", can_reply))
    rem_sec = max(0, _int(quota.get("window_remaining_seconds"), default=0))
    sent = max(0, _int(quota.get("sent_in_window"), default=0))
    limit = max(1, _int(quota.get("quota_limit"), default=5))
    blocked_reason = str(quota.get("blocked_reason") or "").strip().lower()

    if can_reply:
        if rem_sec >= 3600:
            rem_text = f"剩 {rem_sec // 3600}小时"
        elif rem_sec > 0:
            rem_text = f"剩 {max(1, (rem_sec + 59) // 60)}分钟"
        else:
            rem_text = ""
        detail = f"可回复 · {rem_text} · {sent}/{limit}" if rem_text else f"可回复 · {sent}/{limit}"
        return f'<span class="badge good quota-badge">{escape_html(detail)}</span>'

    if blocked_reason == "quota_exhausted" or (window_open and sent >= limit):
        return f'<span class="badge urgent quota-badge">{escape_html(f"已达上限 · {sent}/{limit}")}</span>'
    if blocked_reason == "no_inbound":
        return f'<span class="badge muted quota-badge">{escape_html(f"无互动记录 · {sent}/{limit}")}</span>'
    return f'<span class="badge muted quota-badge">{escape_html(f"已超48小时 · {sent}/{limit}")}</span>'


def _has_staff_reply_or_note(case: Mapping[str, Any]) -> bool:
    if str(case.get("resolution_note") or "").strip():
        return True
    raw_messages = case.get("messages")
    if isinstance(raw_messages, Sequence) and not isinstance(raw_messages, (str, bytes)):
        for msg in raw_messages:
            if not isinstance(msg, Mapping):
                continue
            role = str(msg.get("sender_role") or "").strip().lower()
            if role in {"staff", "librarian", "admin"} and (
                str(msg.get("content") or "").strip()
                or isinstance(msg.get("attachment"), Mapping)
                or isinstance(msg.get("link_meta"), Mapping)
            ):
                return True
    return False


def _render_case_thread(case: Mapping[str, Any]) -> str:
    raw_messages = case.get("messages")
    messages = raw_messages if isinstance(raw_messages, Sequence) and not isinstance(raw_messages, (str, bytes)) else ()
    lines: list[str] = []
    for msg in messages:
        if not isinstance(msg, Mapping):
            continue
        role_raw = str(msg.get("sender_role") or "reader").strip().lower()
        if role_raw == "transfer":
            continue
        role_label = _SENDER_ROLE_LABELS.get(role_raw, role_raw or "读者")
        if role_raw in {"staff", "librarian", "admin"}:
            role_label = f"{role_label}（{_format_operator_identity_label(msg)}）"
        hm = _extract_hm(msg.get("created_hm") or msg.get("created_at_utc8"))
        content = str(msg.get("content") or "").strip()
        raw_att = msg.get("attachment")
        attachment = raw_att if isinstance(raw_att, Mapping) else None
        raw_link = msg.get("link_meta")
        link_meta = raw_link if isinstance(raw_link, Mapping) else None
        att_html = render_attachment_html(attachment) if attachment is not None else ""
        link_html = render_link_card_html(link_meta) if link_meta is not None else ""
        if not content and not att_html and not link_html:
            continue
        prefix = f"{role_label} {hm}" if hm else role_label
        if att_html or link_html:
            display_prose = content
            if link_html and display_prose:
                prose_lines = [
                    ln.strip()
                    for ln in display_prose.splitlines()
                    if ln.strip() and not ln.strip().startswith("[附带链接]")
                ]
                display_prose = "\n".join(prose_lines).strip()
                meta_url = str(link_meta.get("url") or "").strip() if link_meta else ""
                meta_title = str(link_meta.get("title") or "").strip() if link_meta else ""
                if display_prose in {"", "[链接消息]", meta_url, meta_title}:
                    display_prose = ""
            if att_html and display_prose in _IMAGE_PLACEHOLDER_TEXTS:
                display_prose = ""
            prose_html = escape_html(display_prose) if display_prose else ""
            lines.append(
                f'<div class="queue-thread queue-thread--rich">'
                f"<strong>{escape_html(prefix)}：</strong>{prose_html}"
                f'<div class="queue-thread-media">{att_html}{link_html}</div>'
                "</div>"
            )
        elif is_wechat_unsupported_placeholder(content):
            lines.append(
                f'<div class="queue-thread"><strong>{escape_html(prefix)}：</strong>'
                f'<span class="inbox-placeholder-note">{WECHAT_UNSUPPORTED_FRIENDLY_TEXT}</span></div>'
            )
        else:
            lines.append(f'<div class="queue-thread"><strong>{escape_html(prefix)}：</strong>{escape_html(content)}</div>')

    if not lines:
        fallback_text = str(case.get("latest_message") or case.get("summary") or "").strip()
        if fallback_text:
            hm = _extract_hm(case.get("created_hm") or case.get("created_at_utc8"))
            prefix = f"读者 {hm}" if hm else "读者"
            if is_wechat_unsupported_placeholder(fallback_text):
                lines.append(
                    f'<div class="queue-thread"><strong>{escape_html(prefix)}：</strong>'
                    f'<span class="inbox-placeholder-note">{WECHAT_UNSUPPORTED_FRIENDLY_TEXT}</span></div>'
                )
            else:
                lines.append(f'<div class="queue-thread"><strong>{escape_html(prefix)}：</strong>{escape_html(fallback_text)}</div>')
        else:
            lines.append('<div class="queue-thread">暂无留言记录。</div>')
    return "".join(lines)


def _case_campus_label(case: Mapping[str, Any]) -> str:
    campus = case.get("campus")
    label = {"sangpushan": "桑浦山", "east_coast": "东海岸"}.get(campus, "")
    if not label and case.get("needs_campus"):
        label = "校区待确认"
    return f'<span class="badge muted">{escape_html(label)}</span>' if label else ""


def _case_transfer_history(case: Mapping[str, Any]) -> str:
    transfers = case.get("transfers")
    if not isinstance(transfers, Sequence) or isinstance(transfers, (str, bytes)):
        return ""
    entries = []
    for transfer in transfers:
        if not isinstance(transfer, Mapping):
            continue
        source = DEPARTMENT_LABELS.get(str(transfer.get("from_department") or ""), "")
        target = DEPARTMENT_LABELS.get(str(transfer.get("to_department") or ""), "")
        actor = str(transfer.get("actor") or "")
        stamp = str(transfer.get("created_at_utc") or "")
        reason = str(transfer.get("reason") or "")
        detail = f"{stamp} · {actor} · {source} → {target}"
        if reason:
            detail += f" · 理由：{reason}"
        entries.append(f"<li>{escape_html(detail)}</li>")
    return f'<details class="queue-details"><summary>内部流转记录</summary><ol>{"".join(entries)}</ol></details>' if entries else ""


def _case_transfer_form(case: Mapping[str, Any], department: str | None, can_close: bool) -> str:
    owner = str(case.get("department") or "circulation")
    case_id = _safe_case_id(case.get("case_id", ""))
    if not case_id:
        return ""
    return render_department_transfer_form(
        f"/dashboard/librarian/cases/{case_id}/transfer", owner=owner,
        department=department, can_manage=can_close, transfer_version=int(case.get("transfer_version") or 0),
    )


def _render_librarian_state_inputs(
    *,
    active_view: str,
    show_closed: bool,
    hide_auto_replied: bool = False,
    inbox_filter: str | None = None,
    page_size: int = PAGE_SIZE,
    cases_page: int = 1,
    closed_page: int = 1,
    inbox_page: int = 1,
) -> str:
    show_val = "all" if show_closed else "open"
    filter_val = normalize_inbox_filter(inbox_filter, hide_auto_replied=hide_auto_replied)
    parts = [
        f'<input type="hidden" name="view" value="{escape_html(active_view)}">',
        f'<input type="hidden" name="show" value="{show_val}">',
        f'<input type="hidden" name="inbox_filter" value="{filter_val}">',
    ]
    if page_size != PAGE_SIZE:
        parts.append(f'<input type="hidden" name="page_size" value="{int(page_size)}">')
    if cases_page > 1:
        parts.append(f'<input type="hidden" name="cases_page" value="{int(cases_page)}">')
    if closed_page > 1:
        parts.append(f'<input type="hidden" name="closed_page" value="{int(closed_page)}">')
    if inbox_page > 1:
        parts.append(f'<input type="hidden" name="inbox_page" value="{int(inbox_page)}">')
    return "".join(parts)


def _render_reply_form(
    case: Mapping[str, Any],
    *,
    active_view: str,
    show_closed: bool,
    can_reply: bool,
    can_draft_preset: bool,
    hide_auto_replied: bool = False,
    inbox_filter: str | None = None,
    page_size: int = PAGE_SIZE,
    cases_page: int = 1,
    closed_page: int = 1,
    inbox_page: int = 1,
) -> str:
    if not can_reply:
        return ""
    raw_quota = case.get("reply_quota")
    quota = raw_quota if isinstance(raw_quota, Mapping) else None
    badge_html = _render_quota_badge(quota)
    badge_wrap = f'<div class="reply-quota-row">{badge_html}</div>' if badge_html else ""

    quota_eligible = bool(quota.get("can_reply", True)) if quota else True
    if not quota_eligible:
        return (
            f"{badge_wrap}"
            '<p class="panel-note">已超过微信 48 小时回复时限或已达 5 条回复上限，请前往微信公众号后台回复。</p>'
        )

    if quota:
        sent = max(0, _int(quota.get("sent_in_window"), default=0))
        limit = max(1, _int(quota.get("quota_limit"), default=5))
        remaining_quota = max(
            0,
            _int(quota.get("remaining_quota"), default=max(0, limit - sent)),
        )
    else:
        remaining_quota = 5

    safe_id = _safe_case_id(case.get("case_id", ""))
    state_inputs = _render_librarian_state_inputs(
        active_view=active_view,
        show_closed=show_closed,
        hide_auto_replied=hide_auto_replied,
        inbox_filter=inbox_filter,
        page_size=page_size,
        cases_page=cases_page,
        closed_page=closed_page,
        inbox_page=inbox_page,
    )
    hint_html = (
        '<span class="panel-note">自动检测可整理为常用模板</span>'
        if can_draft_preset
        else ""
    )
    return (
        f"{badge_wrap}"
        f'<form class="reply-form" method="post" action="/dashboard/librarian/cases/{safe_id}/reply" '
        f'enctype="multipart/form-data" data-remaining-quota="{remaining_quota}" '
        'data-pending-immediate="1" data-pending-title="正在发送微信回复" '
        'data-pending-desc="正在向微信服务器发送回复内容（含图片上传），请稍候…">'
        f"{state_inputs}"
        f"{render_reply_composer_html(placeholder='输入直接发送给读者的微信回复（最多 600 字），也可直接粘贴截图', submit_label='发送回复', draft_hint_html=hint_html)}"
        "</form>"
    )


def _render_close_form(
    case_id: object,
    *,
    active_view: str,
    show_closed: bool = False,
    hide_auto_replied: bool = False,
    inbox_filter: str | None = None,
    page_size: int = PAGE_SIZE,
    cases_page: int = 1,
    closed_page: int = 1,
    inbox_page: int = 1,
) -> str:
    safe_id = _safe_case_id(case_id)
    state_inputs = _render_librarian_state_inputs(
        active_view=active_view,
        show_closed=show_closed,
        hide_auto_replied=hide_auto_replied,
        inbox_filter=inbox_filter,
        page_size=page_size,
        cases_page=cases_page,
        closed_page=closed_page,
        inbox_page=inbox_page,
    )
    return (
        '<details class="case-close-details">'
        "<summary>无回复直接结案…</summary>"
        f'<form class="case-close-form" method="post" action="/dashboard/librarian/cases/{safe_id}/close">'
        f"{state_inputs}"
        '<input type="text" name="resolution_note" class="form-control" maxlength="500" '
        'placeholder="填写处理结果或备注（选填）">'
        '<label class="confirm-label"><input type="checkbox" name="confirm" value="yes" required> '
        "确认已在公众号后台回复/处置</label>"
        '<button class="button button--quiet button--xs" type="submit">标记结案</button>'
        "</form>"
        "</details>"
    )


def _render_ignore_form(
    case_id: object,
    *,
    is_emergency: bool = False,
    active_view: str,
    show_closed: bool = False,
    hide_auto_replied: bool = False,
    inbox_filter: str | None = None,
    page_size: int = PAGE_SIZE,
    cases_page: int = 1,
    closed_page: int = 1,
    inbox_page: int = 1,
) -> str:
    safe_id = _safe_case_id(case_id)
    state_inputs = _render_librarian_state_inputs(
        active_view=active_view,
        show_closed=show_closed,
        hide_auto_replied=hide_auto_replied,
        inbox_filter=inbox_filter,
        page_size=page_size,
        cases_page=cases_page,
        closed_page=closed_page,
        inbox_page=inbox_page,
    )
    if is_emergency:
        return (
            '<details class="case-ignore-details">'
            "<summary>忽略误报…</summary>"
            f'<form class="case-close-form case-ignore-confirm-form" method="post" action="/dashboard/librarian/cases/{safe_id}/ignore">'
            f"{state_inputs}"
            '<label class="confirm-label"><input type="checkbox" name="confirm" value="yes" required> '
            "确认非紧急求助，无需回复</label>"
            '<button class="button button--quiet button--xs" type="submit">确认忽略</button>'
            "</form>"
            "</details>"
        )
    return (
        f'<form class="case-ignore-form" method="post" action="/dashboard/librarian/cases/{safe_id}/ignore">'
        f"{state_inputs}"
        '<button class="button button--quiet button--xs" type="submit" title="无需回复，移出待办且不计入结案统计">忽略（无需回复）</button>'
        "</form>"
    )


def _render_restore_case_form(
    case_id: object,
    *,
    active_view: str,
    show_closed: bool = True,
    hide_auto_replied: bool = False,
    inbox_filter: str | None = None,
    page_size: int = PAGE_SIZE,
    cases_page: int = 1,
    closed_page: int = 1,
    inbox_page: int = 1,
) -> str:
    safe_id = _safe_case_id(case_id)
    state_inputs = _render_librarian_state_inputs(
        active_view=active_view,
        show_closed=show_closed,
        hide_auto_replied=hide_auto_replied,
        inbox_filter=inbox_filter,
        page_size=page_size,
        cases_page=cases_page,
        closed_page=closed_page,
        inbox_page=inbox_page,
    )
    return (
        f'<form class="case-restore-form" method="post" action="/dashboard/librarian/cases/{safe_id}/restore">'
        f"{state_inputs}"
        '<button class="button button--quiet button--xs" type="submit">恢复待办</button>'
        "</form>"
    )


def _render_case_secondary_actions(
    case_id: object,
    *,
    is_emergency: bool = False,
    active_view: str,
    show_closed: bool = False,
    hide_auto_replied: bool = False,
    inbox_filter: str | None = None,
    page_size: int = PAGE_SIZE,
    cases_page: int = 1,
    closed_page: int = 1,
    inbox_page: int = 1,
) -> str:
    close_html = _render_close_form(
        case_id,
        active_view=active_view,
        show_closed=show_closed,
        hide_auto_replied=hide_auto_replied,
        inbox_filter=inbox_filter,
        page_size=page_size,
        cases_page=cases_page,
        closed_page=closed_page,
        inbox_page=inbox_page,
    )
    ignore_html = _render_ignore_form(
        case_id,
        is_emergency=is_emergency,
        active_view=active_view,
        show_closed=show_closed,
        hide_auto_replied=hide_auto_replied,
        inbox_filter=inbox_filter,
        page_size=page_size,
        cases_page=cases_page,
        closed_page=closed_page,
        inbox_page=inbox_page,
    )
    return f'<div class="case-secondary-actions">{close_html}{ignore_html}</div>'


def _render_draft_preset_form(
    case_id: object,
    *,
    active_view: str,
    show_closed: bool = True,
    hide_auto_replied: bool = False,
    inbox_filter: str | None = None,
    page_size: int = PAGE_SIZE,
    cases_page: int = 1,
    closed_page: int = 1,
    inbox_page: int = 1,
) -> str:
    safe_id = _safe_case_id(case_id)
    state_inputs = _render_librarian_state_inputs(
        active_view=active_view,
        show_closed=show_closed,
        hide_auto_replied=hide_auto_replied,
        inbox_filter=inbox_filter,
        page_size=page_size,
        cases_page=cases_page,
        closed_page=closed_page,
        inbox_page=inbox_page,
    )
    return (
        f'<form class="draft-preset-form" method="post" action="/dashboard/librarian/cases/{safe_id}/draft-preset" '
        'data-pending-immediate="1" data-pending-title="正在调用 AI 生成模板草稿" '
        'data-pending-desc="正在分析对话记录并提炼触发别名、适用条件与标准答复，通常需要数秒，请稍候…">'
        f"{state_inputs}"
        '<button class="button button--quiet button--xs" type="submit">生成模板草稿</button>'
        "</form>"
    )


def _render_metric_strip(
    *,
    open_total: int,
    open_emg: int,
    open_todo_count: int,
    longest_wait: Mapping[str, Any],
    today_stats: Mapping[str, Any],
    response_stats: Mapping[str, Any],
    micro_bar_fn: Callable[[Sequence[tuple[str, float]]], str],
    sparkline_fn: Callable[[Sequence[int | float]], str],
) -> str:
    # 1. 待跟进
    if open_emg > 0:
        open_delta = f'<span class="metric-delta metric-delta--warn">{open_emg} 紧急</span>'
    else:
        open_delta = '<span class="metric-delta">无紧急</span>'
    if open_total > 0:
        emg_pct = (open_emg / open_total) * 100.0
        todo_pct = (open_todo_count / open_total) * 100.0
        open_bar = micro_bar_fn([("c-rust", emg_pct), ("c-ink", todo_pct)])
    else:
        open_bar = micro_bar_fn([])

    # 2. 最长等待
    wait_min = max(0, _int(longest_wait.get("minutes")))
    wait_hm = _extract_hm(longest_wait.get("created_hm"))
    wait_summary = _truncate(str(longest_wait.get("summary") or ""), limit=24)
    if open_total == 0 and wait_min == 0 and not wait_summary:
        wait_delta = '<span class="metric-delta">队列已清</span>'
        wait_bar = micro_bar_fn([])
        wait_note = "当前无待跟进工单"
    else:
        if wait_min >= 120:
            wait_delta = f'<span class="metric-delta metric-delta--warn">超 {wait_min // 60}小时</span>'
            wait_bar_color = "c-rust"
        elif wait_min >= 60:
            wait_delta = '<span class="metric-delta metric-delta--warn">超 1小时</span>'
            wait_bar_color = "c-rust"
        elif wait_min >= 30:
            wait_delta = '<span class="metric-delta">等待中</span>'
            wait_bar_color = "c-ochre"
        else:
            wait_delta = '<span class="metric-delta">正常</span>'
            wait_bar_color = "c-green"
        wait_pct = min(100.0, max(5.0, (wait_min / 120.0) * 100.0)) if wait_min > 0 else 0.0
        wait_bar = micro_bar_fn([(wait_bar_color, wait_pct)]) if wait_pct > 0 else micro_bar_fn([])
        if wait_hm and wait_summary:
            wait_note = f"{wait_hm} · {wait_summary}"
        elif wait_summary:
            wait_note = wait_summary
        elif wait_hm:
            wait_note = f"入队 {wait_hm}"
        else:
            wait_note = "当前最长等待"

    # 3. 今日已结
    today_created = max(0, _int(today_stats.get("created")))
    today_closed = max(0, _int(today_stats.get("closed")))
    raw_rate = _float_or_none(today_stats.get("close_rate_pct"))
    if raw_rate is None:
        close_rate = (today_closed / today_created) * 100.0 if today_created > 0 else 0.0
    else:
        close_rate = max(0.0, min(100.0, raw_rate))
    today_delta = f'<span class="metric-delta">{close_rate:.1f}%</span>' if today_created > 0 else '<span class="metric-delta">—</span>'
    today_bar = micro_bar_fn([("c-green", close_rate)]) if (today_created > 0 and today_closed > 0) else micro_bar_fn([])

    # 4. 均响耗时
    avg_min = _float_or_none(response_stats.get("avg_minutes"))
    raw_durations = response_stats.get("recent_durations")
    durations = (
        list(raw_durations)
        if isinstance(raw_durations, Sequence) and not isinstance(raw_durations, (str, bytes))
        else []
    )
    sample_count = max(0, _int(response_stats.get("sample_count"), default=len(durations)))
    scope = str(response_stats.get("scope") or "recent").strip().lower()
    spark_html = sparkline_fn(durations)
    if avg_min is None:
        resp_delta = '<span class="metric-delta">暂无样本</span>'
        resp_value = '<p class="metric-value">—</p>'
        resp_note = "暂无已结样本"
    else:
        if avg_min <= 30.0:
            resp_delta = '<span class="metric-delta">达标 ≤30分</span>'
        else:
            resp_delta = '<span class="metric-delta metric-delta--warn">超 30分</span>'
        resp_value = f'<p class="metric-value">{escape_html(_format_avg_minutes(avg_min))}<span class="metric-unit">分</span></p>'
        if scope == "today":
            resp_note = f"今日 {sample_count} 笔已结均值"
        else:
            resp_note = f"近 {sample_count} 笔已结均值"

    return (
        '<section class="metric-strip" aria-label="当前队列概览">'
        '<article class="metric">'
        f'<div class="metric-top"><h2 class="metric-label">待跟进</h2>{open_delta}</div>'
        f'<div class="metric-mid"><p class="metric-value">{open_total}<span class="metric-unit">项</span></p></div>'
        f"{open_bar}"
        f'<p class="metric-note">紧急 {open_emg} · 普通 {open_todo_count}</p>'
        "</article>"
        '<article class="metric">'
        f'<div class="metric-top"><h2 class="metric-label">最长等待</h2>{wait_delta}</div>'
        f'<div class="metric-mid"><p class="metric-value">{wait_min}<span class="metric-unit">分</span></p></div>'
        f"{wait_bar}"
        f'<p class="metric-note">{escape_html(wait_note)}</p>'
        "</article>"
        '<article class="metric">'
        f'<div class="metric-top"><h2 class="metric-label">今日已结</h2>{today_delta}</div>'
        f'<div class="metric-mid"><p class="metric-value">{today_closed}<span class="metric-unit">项</span></p></div>'
        f"{today_bar}"
        f'<p class="metric-note">今日累计入队 {today_created} 项</p>'
        "</article>"
        '<article class="metric">'
        f'<div class="metric-top"><h2 class="metric-label">平均响应耗时</h2>{resp_delta}</div>'
        f'<div class="metric-mid">{resp_value}{spark_html}</div>'
        f'<p class="metric-note">{escape_html(resp_note)}</p>'
        "</article>"
        "</section>"
    )


def _details_summary_label(*, can_reply: bool, can_close: bool, is_open: bool) -> str:
    if can_reply:
        return "展开留言与回复"
    if can_close and is_open:
        return "展开留言与结案"
    return "展开留言详情"


def _case_history_title(case: Mapping[str, Any], summary: str) -> str:
    case_id = _safe_case_id(case.get("case_id", ""))
    title = escape_html(summary)
    if case_id:
        title = f'<span class="queue-time">#{case_id}</span> {title}'
    seq = _int(case.get("history_seq"))
    if seq <= 0:
        return title
    return (
        f'<button class="case-history-trigger" type="button" data-case-history="{seq}" '
        f'aria-haspopup="dialog" title="查看聊天详情">{title}</button>'
    )


def _render_emergency_banners(
    open_emergency: Sequence[Mapping[str, Any]],
    *,
    active_view: str,
    show_closed: bool = False,
    hide_auto_replied: bool = False,
    inbox_filter: str | None = None,
    page_size: int = PAGE_SIZE,
    cases_page: int = 1,
    closed_page: int = 1,
    inbox_page: int = 1,
    can_reply: bool = True,
    can_close: bool = True,
    can_draft_preset: bool = False,
    department: str | None = None,
) -> str:
    banners: list[str] = []
    details_label = _details_summary_label(can_reply=can_reply, can_close=can_close, is_open=True)
    for idx, case in enumerate(open_emergency):
        summary = _truncate(str(case.get("summary") or case.get("latest_message") or "紧急事项"), limit=60)
        created_hm = _extract_hm(case.get("created_hm") or case.get("created_at_utc8"))
        wait_min = max(0, _int(case.get("wait_minutes")))
        desc_parts: list[str] = []
        if created_hm:
            desc_parts.append(created_hm)
        desc_parts.append(f"已等待 {wait_min} 分")
        heading_id = f"priority-title-{idx + 1}" if idx > 0 else "priority-title"
        thread_html = _render_case_thread(case)
        reply_html = _render_reply_form(
            case,
            active_view=active_view,
            show_closed=show_closed,
            can_reply=can_reply,
            can_draft_preset=can_draft_preset,
            hide_auto_replied=hide_auto_replied,
            inbox_filter=inbox_filter,
            page_size=page_size,
            cases_page=cases_page,
            closed_page=closed_page,
            inbox_page=inbox_page,
        )
        close_html = (
            _render_case_secondary_actions(
                case.get("case_id", ""),
                is_emergency=True,
                active_view=active_view,
                show_closed=show_closed,
                hide_auto_replied=hide_auto_replied,
                inbox_filter=inbox_filter,
                page_size=page_size,
                cases_page=cases_page,
                closed_page=closed_page,
                inbox_page=inbox_page,
            )
            if can_close
            else ""
        )
        open_attr = " open" if idx == 0 else ""
        safe_id = _safe_case_id(case.get("case_id", ""))
        id_attr = f' id="case-{safe_id}"' if safe_id else ""
        banners.append(
            f'<section{id_attr} class="urgent-banner" aria-labelledby="{heading_id}">'
            '<div class="urgent-banner-head">'
            '<div class="urgent-banner-main">'
            '<span class="urgent-dot" aria-hidden="true"></span>'
            '<span class="badge urgent">紧急</span>'
            f'<h2 id="{heading_id}">{_case_history_title(case, summary)}</h2>'
            f'{_case_campus_label(case)}'
            f'<span class="urgent-banner-desc">{escape_html(" · ".join(desc_parts))}</span>'
            "</div>"
            '<div class="urgent-banner-meta"><span>已发紧急联系方式</span></div>'
            "</div>"
            f'<details class="queue-details"{open_attr}>'
            f"<summary>{details_label}</summary>"
            f"{thread_html}{_case_transfer_history(case)}{reply_html}{close_html}{_case_transfer_form(case, department, can_close)}"
            "</details>"
            "</section>"
        )
    return "".join(banners)


def _render_closed_cases_section(
    closed_cases: Sequence[Mapping[str, Any]],
    *,
    active_view: str,
    can_reply: bool,
    can_close: bool = True,
    can_draft_preset: bool,
    hide_auto_replied: bool = False,
    inbox_filter: str | None = None,
    page_size: int = PAGE_SIZE,
    cases_page: int = 1,
    closed_page: int = 1,
    inbox_page: int = 1,
    department: str | None = None,
) -> str:
    count = len(closed_cases)
    safe_size = normalize_page_size(page_size)
    total_pages = max(1, (count + safe_size - 1) // safe_size)
    current_page = max(1, min(max(1, int(closed_page)), total_pages))
    page_items = closed_cases[(current_page - 1) * safe_size : current_page * safe_size]
    count_label = (
        f"第 {current_page}/{total_pages} 页 · {count} 条"
        if total_pages > 1
        else f"{count} 条"
    )
    section_head = (
        '<div class="subsection-title closed-cases-head">'
        "<h3>已处理 / 已结案工单</h3>"
        f"<span>{count_label}</span>"
        "</div>"
    )
    if not closed_cases:
        return (
            '<div class="closed-cases-section">'
            f"{section_head}"
            '<p class="panel-note">暂无已处理或已结案工单。</p>'
            "</div>"
        )

    details_label = _details_summary_label(can_reply=can_reply, can_close=False, is_open=False)
    rows: list[str] = []
    for case in page_items:
        summary = _truncate(str(case.get("summary") or case.get("latest_message") or "已处理工单"), limit=48)
        row_status = str(case.get("status") or "closed").strip().lower()
        is_replied = row_status == "replied"
        is_ignored = row_status == "ignored"
        if is_replied:
            status_badge = '<span class="badge good">已处理 · 等待读者</span>'
        elif is_ignored:
            status_badge = '<span class="badge muted">已忽略</span>'
        else:
            status_badge = '<span class="badge muted">已结案</span>'
        closed_at = str(case.get("closed_at_utc8") or case.get("closed_hm") or "").strip()
        closed_by = str(case.get("closed_by") or "").strip()
        resolution_note = str(case.get("resolution_note") or "").strip()

        meta_parts: list[str] = []
        if is_replied:
            if closed_at:
                meta_parts.append(f"回复于 {closed_at}")
            meta_parts.append("读者致谢或 24 小时无追问将自动结案")
        elif is_ignored:
            if closed_at:
                meta_parts.append(f"忽略于 {closed_at}")
            if closed_by:
                meta_parts.append(f"经办 {closed_by}")
        else:
            if closed_at:
                meta_parts.append(f"结案于 {closed_at}")
            if closed_by:
                meta_parts.append(f"经办 {closed_by}")
        meta_html = f'<p class="case-meta"><span>{escape_html(" · ".join(meta_parts))}</span></p>' if meta_parts else ""
        note_html = f'<p class="case-meta"><span>备注：{escape_html(resolution_note)}</span></p>' if resolution_note else ""

        closed_case_payload = dict(case)
        closed_case_payload["status"] = row_status
        thread_html = _render_case_thread(closed_case_payload)
        reply_html = _render_reply_form(
            closed_case_payload,
            active_view=active_view,
            show_closed=True,
            can_reply=can_reply,
            can_draft_preset=can_draft_preset,
            hide_auto_replied=hide_auto_replied,
            inbox_filter=inbox_filter,
            page_size=safe_size,
            cases_page=cases_page,
            closed_page=current_page,
            inbox_page=inbox_page,
        )
        restore_form_html = (
            _render_restore_case_form(
                case.get("case_id", ""),
                active_view=active_view,
                show_closed=True,
                hide_auto_replied=hide_auto_replied,
                inbox_filter=inbox_filter,
                page_size=safe_size,
                cases_page=cases_page,
                closed_page=current_page,
                inbox_page=inbox_page,
            )
            if (is_ignored and can_close)
            else ""
        )
        draft_form_html = (
            _render_draft_preset_form(
                case.get("case_id", ""),
                active_view=active_view,
                show_closed=True,
                hide_auto_replied=hide_auto_replied,
                inbox_filter=inbox_filter,
                page_size=safe_size,
                cases_page=cases_page,
                closed_page=current_page,
                inbox_page=inbox_page,
            )
            if (not is_ignored and can_draft_preset and _has_staff_reply_or_note(closed_case_payload))
            else ""
        )
        safe_id = _safe_case_id(case.get("case_id", ""))
        id_attr = f' id="case-{safe_id}"' if safe_id else ""
        row_cls = "queue-row queue-row--closed queue-row--ignored" if is_ignored else "queue-row queue-row--closed"
        rows.append(
            f'<li{id_attr} class="{row_cls}">'
            '<div class="queue-title-line">'
            f"{status_badge}"
            f"<h3>{escape_html(summary)}</h3>"
            f'{_case_campus_label(case)}'
            "</div>"
            f"{meta_html}"
            f"{note_html}"
            '<details class="queue-details">'
            f"<summary>{details_label}</summary>"
            f"{thread_html}{_case_transfer_history(case)}{reply_html}{restore_form_html}{draft_form_html}{_case_transfer_form(case, department, can_close)}"
            "</details>"
            "</li>"
        )
    paging_html = _render_list_paging(
        aria_label="已结案工单分页",
        current_page=current_page,
        total_pages=total_pages,
        total_items=count,
        href_for_page=lambda p: _librarian_url(
            view=active_view,
            show_closed=True,
            hide_auto_replied=hide_auto_replied,
            inbox_filter=inbox_filter,
            page_size=safe_size,
            cases_page=cases_page,
            closed_page=p,
            inbox_page=inbox_page,
        ),
    )
    return (
        '<div class="closed-cases-section">'
        f'{section_head}<ol class="queue-list closed-cases-list">{"".join(rows)}</ol>{paging_html}'
        "</div>"
    )


def _render_open_todo_panel(
    open_todo: Sequence[Mapping[str, Any]],
    *,
    active_view: str,
    show_closed: bool = False,
    closed_cases: Sequence[Mapping[str, Any]] = (),
    can_reply: bool = True,
    can_close: bool = True,
    can_draft_preset: bool = False,
    hide_auto_replied: bool = False,
    inbox_filter: str | None = None,
    page_size: int = PAGE_SIZE,
    cases_page: int = 1,
    closed_page: int = 1,
    inbox_page: int = 1,
    department: str | None = None,
) -> str:
    count = len(open_todo)
    safe_size = normalize_page_size(page_size)
    total_pages = max(1, (count + safe_size - 1) // safe_size)
    current_page = max(1, min(max(1, int(cases_page)), total_pages))
    page_items = open_todo[(current_page - 1) * safe_size : current_page * safe_size]

    toggle_html = _render_case_filter_toggle(
        active_view=active_view,
        show_closed=show_closed,
        hide_auto_replied=hide_auto_replied,
        inbox_filter=inbox_filter,
        page_size=safe_size,
    )
    chip_text = (
        f"第 {current_page}/{total_pages} 页 · 按等待时长降序 · {count} 条"
        if total_pages > 1
        else f"按等待时长降序 · {count} 条"
    )
    header = (
        '<div class="panel-head">'
        f'<h2 id="queue-title">{"未结案工单" if department is not None else "普通未结案队列"}</h2>'
        '<div class="panel-head-actions">'
        f"{toggle_html}"
        f'<span class="period-chip">{chip_text}</span>'
        "</div>"
        "</div>"
    )
    closed_html = (
        _render_closed_cases_section(
            closed_cases,
            active_view=active_view,
            can_reply=can_reply,
            can_close=can_close,
            can_draft_preset=can_draft_preset,
            hide_auto_replied=hide_auto_replied,
            inbox_filter=inbox_filter,
            page_size=safe_size,
            cases_page=current_page,
            closed_page=closed_page,
            inbox_page=inbox_page,
            department=department,
        )
        if show_closed
        else ""
    )
    panel_cls = (
        "panel panel--span-12 panel--queue-main"
        if active_view == "cases"
        else "panel panel--span-7 panel--queue-main"
    )
    if not open_todo:
        return (
            f'<section class="{panel_cls}" aria-labelledby="queue-title">'
            f"{header}"
            '<p class="panel-note">当前没有未结普通待办。</p>'
            f"{closed_html}"
            "</section>"
        )

    max_wait = max((max(0, _int(case.get("wait_minutes"))) for case in open_todo), default=0)
    details_label = _details_summary_label(can_reply=can_reply, can_close=can_close, is_open=True)
    rows: list[str] = []
    for case in page_items:
        summary = _truncate(str(case.get("summary") or case.get("latest_message") or "未命名待办"), limit=48)
        latest_raw = str(case.get("latest_message") or "").strip()
        preview_text = _truncate(latest_raw, limit=68) if latest_raw and latest_raw != summary else ""
        preview_html = f'<p class="queue-preview">{escape_html(preview_text)}</p>' if preview_text else ""
        raw_kind = str(case.get("case_kind") or "staff_todo").strip().lower()
        kind_label = _CASE_KIND_LABELS.get(raw_kind, raw_kind or "待办")
        created_hm = _extract_hm(case.get("created_hm") or case.get("created_at_utc8"))
        wait_min = max(0, _int(case.get("wait_minutes")))
        bar_pct = max(6, round((wait_min / max_wait) * 100)) if max_wait > 0 and wait_min > 0 else 0

        if raw_kind == "emergency":
            wait_cls = "wait-label wait-label--high"
            bar_cls = "bar-fill c-rust"
            priority_badge = '<span class="badge urgent queue-action">紧急</span>'
        elif wait_min >= 60:
            wait_cls = "wait-label wait-label--high"
            bar_cls = "bar-fill c-rust"
            priority_badge = '<span class="badge urgent queue-action">优先</span>'
        elif wait_min >= 30:
            wait_cls = "wait-label wait-label--mid"
            bar_cls = "bar-fill c-ochre"
            priority_badge = '<span class="badge ochre queue-action">待跟进</span>'
        elif wait_min >= 15:
            wait_cls = "wait-label"
            bar_cls = "bar-fill c-teal"
            priority_badge = '<span class="badge muted queue-action">待跟进</span>'
        else:
            wait_cls = "wait-label"
            bar_cls = "bar-fill c-green"
            priority_badge = '<span class="badge muted queue-action">待跟进</span>'

        time_html = f'<span class="queue-time">{escape_html(created_hm)}</span>' if created_hm else ""
        thread_html = _render_case_thread(case)
        reply_html = _render_reply_form(
            case,
            active_view=active_view,
            show_closed=show_closed,
            can_reply=can_reply,
            can_draft_preset=can_draft_preset,
            hide_auto_replied=hide_auto_replied,
            inbox_filter=inbox_filter,
            page_size=safe_size,
            cases_page=current_page,
            closed_page=closed_page,
            inbox_page=inbox_page,
        )
        close_html = (
            _render_case_secondary_actions(
                case.get("case_id", ""),
                is_emergency=raw_kind == "emergency",
                active_view=active_view,
                show_closed=show_closed,
                hide_auto_replied=hide_auto_replied,
                inbox_filter=inbox_filter,
                page_size=safe_size,
                cases_page=current_page,
                closed_page=closed_page,
                inbox_page=inbox_page,
            )
            if can_close
            else ""
        )
        safe_id = _safe_case_id(case.get("case_id", ""))
        id_attr = f' id="case-{safe_id}"' if safe_id else ""
        rows.append(
            f'<li{id_attr} class="queue-row">'
            '<div class="queue-row-head">'
            '<div class="queue-title-line">'
            f"<h3>{_case_history_title(case, summary)}</h3>"
            f'<span class="badge muted">{escape_html(kind_label)}</span>'
            f'{_case_campus_label(case)}'
            f"{time_html}"
            "</div>"
            '<div class="queue-row-meta">'
            '<div class="wait-cell">'
            f'<div class="{wait_cls}"><span>等待</span><strong>{wait_min}分</strong></div>'
            f'<span class="bar-track" aria-hidden="true"><span class="{bar_cls}" style="--bar-size: {bar_pct}%"></span></span>'
            "</div>"
            f"{priority_badge}"
            "</div>"
            "</div>"
            f"{preview_html}"
            '<details class="queue-details">'
            f"<summary>{details_label}</summary>"
            f"{thread_html}{_case_transfer_history(case)}{reply_html}{close_html}{_case_transfer_form(case, department, can_close)}"
            "</details>"
            "</li>"
        )

    paging_html = _render_list_paging(
        aria_label="工单分页",
        current_page=current_page,
        total_pages=total_pages,
        total_items=count,
        href_for_page=lambda p: _librarian_url(
            view=active_view,
            show_closed=show_closed,
            hide_auto_replied=hide_auto_replied,
            inbox_filter=inbox_filter,
            page_size=safe_size,
            cases_page=p,
            closed_page=closed_page,
            inbox_page=inbox_page,
        ),
    )
    return (
        f'<section class="{panel_cls}" aria-labelledby="queue-title">'
        f'{header}<ol class="queue-list">{"".join(rows)}</ol>{paging_html}{closed_html}'
        "</section>"
    )


def render_librarian_queue_panel(
    analytics: Mapping[str, Any],
    *,
    active_view: str = "all",
    show_closed: bool = False,
    hide_auto_replied: bool = False,
    inbox_filter: str | None = None,
    page_size: int = PAGE_SIZE,
    cases_page: int = 1,
    closed_page: int = 1,
    inbox_page: int = 1,
    can_reply: bool = True,
    can_close: bool = True,
    can_draft_preset: bool = False,
    department: str | None = None,
) -> str:
    """Render only the main open/closed cases queue panel for partial fragment updates."""
    view = active_view if active_view in _VALID_VIEWS else "all"
    data = analytics if isinstance(analytics, Mapping) else {}
    raw_todo = data.get("open_todo")
    open_todo = (
        [item for item in raw_todo if isinstance(item, Mapping)]
        if isinstance(raw_todo, Sequence) and not isinstance(raw_todo, (str, bytes))
        else []
    )
    if department not in (None, "circulation"):
        raw_emergency = data.get("open_emergency")
        if isinstance(raw_emergency, Sequence) and not isinstance(raw_emergency, (str, bytes)):
            open_todo = [item for item in raw_emergency if isinstance(item, Mapping)] + open_todo
    raw_closed = data.get("closed_cases")
    closed_cases = (
        [item for item in raw_closed if isinstance(item, Mapping)]
        if isinstance(raw_closed, Sequence) and not isinstance(raw_closed, (str, bytes))
        else []
    )
    return _render_open_todo_panel(
        open_todo,
        active_view=view,
        show_closed=show_closed,
        closed_cases=closed_cases,
        can_reply=can_reply,
        can_close=can_close,
        can_draft_preset=can_draft_preset,
        hide_auto_replied=hide_auto_replied,
        inbox_filter=inbox_filter,
        page_size=normalize_page_size(page_size),
        cases_page=cases_page,
        closed_page=closed_page,
        inbox_page=inbox_page,
        department=department,
    )


def render_librarian_emergency_banners(
    analytics: Mapping[str, Any],
    *,
    active_view: str = "all",
    show_closed: bool = False,
    hide_auto_replied: bool = False,
    inbox_filter: str | None = None,
    page_size: int = PAGE_SIZE,
    cases_page: int = 1,
    closed_page: int = 1,
    inbox_page: int = 1,
    can_reply: bool = True,
    can_close: bool = True,
    can_draft_preset: bool = False,
    department: str | None = None,
) -> str:
    """Render only the emergency banners HTML for partial fragment updates."""
    if department not in (None, "circulation"):
        return ""
    view = active_view if active_view in _VALID_VIEWS else "all"
    data = analytics if isinstance(analytics, Mapping) else {}
    raw_emergency = data.get("open_emergency")
    open_emergency = (
        [item for item in raw_emergency if isinstance(item, Mapping)]
        if isinstance(raw_emergency, Sequence) and not isinstance(raw_emergency, (str, bytes))
        else []
    )
    if not open_emergency:
        return ""
    return _render_emergency_banners(
        open_emergency,
        active_view=view,
        show_closed=show_closed,
        hide_auto_replied=hide_auto_replied,
        inbox_filter=inbox_filter,
        page_size=normalize_page_size(page_size),
        cases_page=cases_page,
        closed_page=closed_page,
        inbox_page=inbox_page,
        can_reply=can_reply,
        can_close=can_close,
        can_draft_preset=can_draft_preset,
        department=department,
    )


def _render_wait_donut_panel(
    *,
    open_total: int,
    wait_buckets: Mapping[str, Any],
    donut_fn: Callable[..., str],
) -> str:
    emg = max(0, _int(wait_buckets.get("emergency")))
    over_60 = max(0, _int(wait_buckets.get("over_60m")))
    m30_60 = max(0, _int(wait_buckets.get("m30_60")))
    under_30 = max(0, _int(wait_buckets.get("under_30m")))
    donut_segments = [
        ("紧急事项", emg, "c-rust"),
        ("等待 ≥60分", over_60, "c-ochre"),
        ("30–60分", m30_60, "c-teal"),
        ("<30分", under_30, "c-green"),
    ]
    donut_aria = (
        f"{open_total}项待跟进分布：紧急{emg}项，等待60分钟以上{over_60}项，"
        f"30至60分钟{m30_60}项，30分钟以内{under_30}项"
    )
    donut_html = donut_fn(
        donut_segments,
        center_value=str(open_total),
        center_label="待跟进",
        aria_label=donut_aria,
    )
    return (
        '<section class="panel panel--span-4" aria-labelledby="wait-dist-title">'
        '<div class="panel-head">'
        '<h2 id="wait-dist-title">待办结构</h2>'
        f'<span class="period-chip">{open_total} 项未结</span>'
        "</div>"
        f"{donut_html}"
        "</section>"
    )


def _render_recent_closed_panel(
    recent_closed: Sequence[Mapping[str, Any]],
    *,
    split: bool = False,
) -> str:
    shown_closed = list(recent_closed[:6])
    if not shown_closed:
        closed_body = '<p class="panel-note">暂无已结工单</p>'
    else:
        items: list[str] = []
        for item in shown_closed:
            closed_hm = _extract_hm(item.get("closed_hm") or item.get("closed_at_utc8")) or "--:--"
            summary = _truncate(str(item.get("summary") or "已结工单"), limit=32)
            note = _truncate(str(item.get("resolution_note") or ""), limit=40)
            dur = _float_or_none(item.get("duration_minutes"))
            dur_badge = f"{int(round(dur))}分" if dur is not None else "已结"
            text = f"{summary} · {note}" if note else summary
            items.append(
                '<li class="alert-row">'
                f"<time>{escape_html(closed_hm)}</time>"
                f'<span class="badge good">{escape_html(dur_badge)}</span>'
                f'<span class="alert-text">{escape_html(text)}</span>'
                "</li>"
            )
        closed_body = f'<ul class="alert-list">{"".join(items)}</ul>'

    panel_cls = "panel panel--recent-closed" if split else "panel panel--span-12"
    return (
        f'<section class="{panel_cls}" aria-labelledby="closed-title">'
        '<div class="panel-head">'
        '<h2 id="closed-title">最近已结工单</h2>'
        f'<span class="badge good">{len(recent_closed)} 条</span>'
        "</div>"
        f"{closed_body}"
        "</section>"
    )


def _render_charts_row(
    *,
    hourly_pace: Sequence[Mapping[str, Any]],
    today_stats: Mapping[str, Any],
    response_stats: Mapping[str, Any],
    latency_buckets: Mapping[str, Any],
    pace_fn: Callable[[Sequence[Mapping[str, Any]]], str],
    hbar_fn: Callable[..., str],
) -> str:
    today_created = max(0, _int(today_stats.get("created")))
    today_closed = max(0, _int(today_stats.get("closed")))
    if hourly_pace:
        first_h = _int(hourly_pace[0].get("hour"))
        last_h = _int(hourly_pace[-1].get("hour"))
        pace_chip = f"{first_h:02d}–{last_h:02d}时 · {today_created} 新进 · {today_closed} 已结"
    else:
        pace_chip = f"今日 {today_created} 新进 · {today_closed} 已结"

    pace_panel = (
        '<section class="panel panel--span-7" aria-labelledby="pace-title">'
        '<div class="panel-head">'
        '<h2 id="pace-title">今日入队 vs 已结</h2>'
        f'<span class="period-chip">{escape_html(pace_chip)}</span>'
        "</div>"
        f"{pace_fn(hourly_pace)}"
        "</section>"
    )

    le_10m = max(0, _int(latency_buckets.get("le_10m")))
    m10_20 = max(0, _int(latency_buckets.get("m10_20")))
    m20_30 = max(0, _int(latency_buckets.get("m20_30")))
    gt_30m = max(0, _int(latency_buckets.get("gt_30m")))
    bucket_total = max(0, _int(latency_buckets.get("total"), default=le_10m + m10_20 + m20_30 + gt_30m))
    within_raw = _float_or_none(latency_buckets.get("within_30m_pct"))
    if within_raw is None:
        within_pct = round(((le_10m + m10_20 + m20_30) / bucket_total) * 100) if bucket_total > 0 else 0
    else:
        within_pct = round(within_raw)

    avg_min = _float_or_none(response_stats.get("avg_minutes"))
    if avg_min is not None:
        avg_badge = f'<span class="badge good">平均 {escape_html(_format_avg_minutes(avg_min))}分</span>'
    else:
        avg_badge = '<span class="badge muted">暂无样本</span>'

    latency_items = [
        ("≤10 分钟", le_10m, "c-green"),
        ("10–20 分", m10_20, "c-teal"),
        ("20–30 分", m20_30, "c-ochre"),
        (">30 分钟", gt_30m, "c-rust"),
    ]
    latency_aria = (
        f"已结案响应耗时：10分钟内{le_10m}项，10至20分钟{m10_20}项，"
        f"20至30分钟{m20_30}项，30分钟以上{gt_30m}项"
    )
    hbar_html = hbar_fn(latency_items, aria_label=latency_aria, show_stack_bar=True)
    footnote = (
        f"{within_pct}% 在 30 分钟目标内结案" if bucket_total > 0 else "暂无已结工单耗时记录"
    )
    latency_panel = (
        '<section class="panel panel--span-5" aria-labelledby="latency-title">'
        '<div class="panel-head">'
        '<h2 id="latency-title">已结响应耗时分布</h2>'
        f"{avg_badge}"
        "</div>"
        f"{hbar_html}"
        f'<p class="panel-footnote">{escape_html(footnote)}</p>'
        "</section>"
    )
    return f"{pace_panel}{latency_panel}"


def _render_feedback_panel(
    recent_feedbacks: Sequence[Mapping[str, Any]],
    *,
    split: bool = False,
    total_count: int | None = None,
) -> str:
    panel_cls = "panel panel--feedback-split" if split else "panel panel--span-12"
    shown_count = len(recent_feedbacks)
    total = max(shown_count, int(total_count)) if total_count is not None else shown_count
    count_label = f"近期 {shown_count} / 共 {total} 条" if total > shown_count else f"{total} 条"
    header = (
        '<div class="panel-head">'
        '<h2 id="feedback-title">意见反馈</h2>'
        '<div class="panel-head-actions">'
        f'<span class="period-chip">{count_label}</span>'
        '<a class="button button--xs button--quiet" href="/dashboard/feedback/export?format=md" '
        'download title="导出全部意见反馈为文本记录（已隐去读者隐私信息）">导出文档</a>'
        '<a class="button button--xs button--quiet" href="/dashboard/feedback/export?format=csv" '
        'download title="导出全部意见反馈为表格文件（已隐去读者隐私信息）">导出表格</a>'
        "</div>"
        "</div>"
    )
    if not recent_feedbacks:
        return (
            f'<section id="feedback" class="{panel_cls}" aria-labelledby="feedback-title">'
            f"{header}"
            '<p class="panel-note">暂无意见反馈。</p>'
            "</section>"
        )

    rows: list[str] = []
    for fb in recent_feedbacks:
        created_at = str(fb.get("created_at_utc8") or "").strip()
        content = str(fb.get("content") or "").strip() or "（空内容）"
        raw_status = str(fb.get("status") or "open").strip().lower()
        status_label, badge_kind = _FEEDBACK_STATUS_LABELS.get(raw_status, ("已记录", "muted"))
        staff_note = str(fb.get("staff_note") or "").strip()
        note_html = f'<p class="case-meta"><span>馆员备注：{escape_html(staff_note)}</span></p>' if staff_note else ""
        meta_html = f'<p class="case-meta"><span>{escape_html(created_at)}</span></p>' if created_at else ""
        rows.append(
            '<li class="case-row">'
            '<div class="case-main">'
            f"{meta_html}"
            f'<p class="thread">{escape_html(content)}</p>'
            f"{note_html}"
            "</div>"
            f'<span class="badge {escape_html(badge_kind)} case-state">{escape_html(status_label)}</span>'
            "</li>"
        )
    return (
        f'<section id="feedback" class="{panel_cls}" aria-labelledby="feedback-title">'
        f'{header}<ul class="case-list">{"".join(rows)}</ul>'
        "</section>"
    )


def render_librarian_workbench(
    analytics: Mapping[str, Any],
    *,
    inbox_html: str,
    active_view: str = "all",
    notice: str = "",
    notice_kind: str = "info",
    show_closed: bool = False,
    hide_auto_replied: bool = False,
    inbox_filter: str | None = None,
    page_size: int = PAGE_SIZE,
    cases_page: int = 1,
    closed_page: int = 1,
    inbox_page: int = 1,
    can_reply: bool = True,
    can_close: bool = True,
    can_draft_preset: bool = False,
    department: str | None = None,
    render_sparkline_fn: Callable[[Sequence[int | float]], str] | None = None,
    render_donut_fn: Callable[..., str] | None = None,
    render_pace_fn: Callable[[Sequence[Mapping[str, Any]]], str] | None = None,
    render_hbar_fn: Callable[..., str] | None = None,
    render_micro_bar_fn: Callable[[Sequence[tuple[str, float]]], str] | None = None,
) -> str:
    """Render the full Librarian Workbench body HTML from analytics and retained inbox HTML.

    Optional chart renderer callables override built-in safe SVG/HTML renderers:
    - ``render_micro_bar_fn(segments: Sequence[tuple[str, float]]) -> str``
    - ``render_sparkline_fn(values: Sequence[int | float]) -> str``
    - ``render_donut_fn(segments, *, center_value, center_label, aria_label="") -> str``
    - ``render_pace_fn(hourly_pace: Sequence[Mapping[str, Any]]) -> str``
    - ``render_hbar_fn(items, *, aria_label="", show_stack_bar=True) -> str``
    """
    view = active_view if active_view in _VALID_VIEWS else "all"
    data = analytics if isinstance(analytics, Mapping) else {}

    raw_emergency = data.get("open_emergency")
    open_emergency = (
        [item for item in raw_emergency if isinstance(item, Mapping)]
        if isinstance(raw_emergency, Sequence) and not isinstance(raw_emergency, (str, bytes))
        else []
    )
    raw_todo = data.get("open_todo")
    open_todo = (
        [item for item in raw_todo if isinstance(item, Mapping)]
        if isinstance(raw_todo, Sequence) and not isinstance(raw_todo, (str, bytes))
        else []
    )
    if department not in (None, "circulation"):
        open_todo = open_emergency + open_todo
    raw_closed_cases = data.get("closed_cases")
    closed_cases = (
        [item for item in raw_closed_cases if isinstance(item, Mapping)]
        if isinstance(raw_closed_cases, Sequence) and not isinstance(raw_closed_cases, (str, bytes))
        else []
    )

    open_counts = data.get("open_counts") if isinstance(data.get("open_counts"), Mapping) else {}
    open_emg = max(0, _int(open_counts.get("emergency"), default=len(open_emergency)))
    open_todo_count = max(0, _int(open_counts.get("staff_todo"), default=len(open_todo)))
    open_total = max(0, _int(open_counts.get("total"), default=open_emg + open_todo_count))

    wait_buckets = data.get("wait_buckets") if isinstance(data.get("wait_buckets"), Mapping) else {}
    longest_wait = data.get("longest_wait") if isinstance(data.get("longest_wait"), Mapping) else {}
    today_stats = data.get("today_stats") if isinstance(data.get("today_stats"), Mapping) else {}
    response_stats = data.get("response_stats") if isinstance(data.get("response_stats"), Mapping) else {}
    latency_buckets = data.get("latency_buckets") if isinstance(data.get("latency_buckets"), Mapping) else {}

    raw_pace = data.get("hourly_pace_today")
    hourly_pace = (
        [item for item in raw_pace if isinstance(item, Mapping)]
        if isinstance(raw_pace, Sequence) and not isinstance(raw_pace, (str, bytes))
        else []
    )
    raw_closed = data.get("recent_closed")
    recent_closed = (
        [item for item in raw_closed if isinstance(item, Mapping)]
        if isinstance(raw_closed, Sequence) and not isinstance(raw_closed, (str, bytes))
        else []
    )
    raw_feedbacks = data.get("recent_feedbacks")
    recent_feedbacks = (
        [item for item in raw_feedbacks if isinstance(item, Mapping)]
        if isinstance(raw_feedbacks, Sequence) and not isinstance(raw_feedbacks, (str, bytes))
        else []
    )
    feedback_total = (
        max(len(recent_feedbacks), _int(data.get("feedback_total")))
        if data.get("feedback_total") is not None
        else len(recent_feedbacks)
    )

    inbox_count: int | None
    if data.get("inbox_count") is not None:
        inbox_count = max(0, _int(data.get("inbox_count")))
    elif 'class="case-row' in inbox_html:
        inbox_count = inbox_html.count('class="case-row')
    else:
        inbox_count = None

    micro_bar_fn = render_micro_bar_fn or _default_micro_bar
    sparkline_fn = render_sparkline_fn or _default_sparkline
    donut_fn = render_donut_fn or _default_donut
    tot_created_override = _int(today_stats.get("created")) if "created" in today_stats else None
    tot_closed_override = _int(today_stats.get("closed")) if "closed" in today_stats else None
    pace_fn = render_pace_fn or (
        lambda rows: _default_pace_chart(
            rows,
            total_created=tot_created_override,
            total_closed=tot_closed_override,
        )
    )
    hbar_fn = render_hbar_fn or _default_hbar

    show_cases = view in ("all", "cases")
    show_feedback = view in ("all", "feedback")
    show_inbox = view in ("all", "inbox")

    resolved_filter = normalize_inbox_filter(inbox_filter, hide_auto_replied=hide_auto_replied)
    safe_page_size = normalize_page_size(page_size)
    parts: list[str] = []

    urgent_inner = (
        _render_emergency_banners(
            open_emergency,
            active_view=view,
            show_closed=show_closed,
            inbox_filter=resolved_filter,
            page_size=safe_page_size,
            cases_page=cases_page,
            closed_page=closed_page,
            inbox_page=inbox_page,
            can_reply=can_reply,
            can_close=can_close,
            can_draft_preset=can_draft_preset,
            department=department,
        )
        if department in (None, "circulation") and show_cases and open_emergency
        else ""
    )
    urgent_hidden = "" if show_cases else " hidden"
    parts.append(f'<div id="urgent-banners"{urgent_hidden}>{urgent_inner}</div>')

    notice_html = render_notice_html(notice, notice_kind)
    if notice_html:
        parts.append(notice_html)

    metric_strip = _render_metric_strip(
        open_total=open_total,
        open_emg=open_emg,
        open_todo_count=open_todo_count,
        longest_wait=longest_wait,
        today_stats=today_stats,
        response_stats=response_stats,
        micro_bar_fn=micro_bar_fn,
        sparkline_fn=sparkline_fn,
    )

    wait_panel = _render_wait_donut_panel(
        open_total=open_total,
        wait_buckets=wait_buckets,
        donut_fn=donut_fn,
    )
    charts_html = _render_charts_row(
        hourly_pace=hourly_pace,
        today_stats=today_stats,
        response_stats=response_stats,
        latency_buckets=latency_buckets,
        pace_fn=pace_fn,
        hbar_fn=hbar_fn,
    )
    parts.append(
        '<details class="analytics-drawer analytics-drawer--top">'
        "<summary>数据统计与图表</summary>"
        f'<div class="analytics-drawer-body">{metric_strip}{wait_panel}{charts_html}</div>'
        "</details>"
    )

    parts.append(
        '<div class="workbench-bar">'
        + _render_view_tabs(
            active_view=view,
            open_total=open_total,
            feedback_count=feedback_total,
            inbox_count=inbox_count,
            show_closed=show_closed,
            inbox_filter=resolved_filter,
            page_size=safe_page_size,
        )
        + _render_page_size_control(
            active_view=view,
            show_closed=show_closed,
            inbox_filter=resolved_filter,
            page_size=safe_page_size,
        )
        + "</div>"
    )

    grid_parts: list[str] = []
    split_bottom = show_inbox and show_feedback
    if show_cases:
        grid_parts.append(
            _render_open_todo_panel(
                open_todo,
                active_view=view,
                show_closed=show_closed,
                closed_cases=closed_cases,
                can_reply=can_reply,
                can_close=can_close,
                can_draft_preset=can_draft_preset,
                inbox_filter=resolved_filter,
                page_size=safe_page_size,
                cases_page=cases_page,
                closed_page=closed_page,
                inbox_page=inbox_page,
                department=department,
            )
        )
    if show_inbox:
        inbox_cls = "panel--inbox-split" if split_bottom else "panel--span-12"
        grid_parts.append(f'<div id="inbox" class="{inbox_cls}">{inbox_html}</div>')
    if show_feedback:
        grid_parts.append(_render_feedback_panel(recent_feedbacks, split=split_bottom, total_count=feedback_total))
    if show_cases:
        grid_parts.append(_render_recent_closed_panel(recent_closed, split=split_bottom))

    grid_cls = (
        "dashboard-grid dashboard-grid--workbench"
        if view == "all" and show_inbox and show_feedback
        else "dashboard-grid"
    )
    parts.append(f'<div class="{grid_cls}">{"".join(grid_parts)}</div>')
    return "".join(parts)
