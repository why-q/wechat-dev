from __future__ import annotations

from typing import (
    Any,
    Callable,
    Mapping,
    Sequence,
)
from support_backend.auth import DEPARTMENT_LABELS
from support_backend.dashboard_page_support import (
    MAX_PAGE_SIZE,
    MIN_PAGE_SIZE,
    PAGE_SIZE,
    PAGE_SIZE_PRESETS,
)
from .dashboard_inbox import (
    WECHAT_UNSUPPORTED_FRIENDLY_TEXT,
    _emergency_ignore_confirmation,
    _format_operator_identity_label,
    render_attachment_html,
    render_link_card_html,
    render_reply_composer_html,
)
from support_backend.db import (
    INBOX_FILTER_ALL,
    normalize_inbox_filter,
)
from support_backend.filters import is_wechat_unsupported_placeholder
from support_backend.shared import escape_html
from .dashboard_librarian_common import (
    _IMAGE_PLACEHOLDER_TEXTS,
    _SENDER_ROLE_LABELS,
    _extract_hm,
    _int,
    _librarian_url,
)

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
def _paginate_queue(
    items: Sequence[Mapping[str, Any]], *, total: int | None, page: int, page_size: int,
) -> tuple[Sequence[Mapping[str, Any]], int, int, int]:
    count = len(items) if total is None else total
    total_pages = max(1, (count + page_size - 1) // page_size)
    current_page = max(1, min(int(page), total_pages))
    if total is None:
        items = items[(current_page - 1) * page_size : current_page * page_size]
    return items, count, current_page, total_pages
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
    return f'<ol>{"".join(entries)}</ol>' if entries else ""
def _render_librarian_state_inputs(
    *,
    active_view: str,
    show_closed: bool,
    hide_auto_replied: bool = False,
    inbox_filter: str | None = None,
    page_size: int = PAGE_SIZE,
    cases_page: int = 1,
    emergency_page: int = 1,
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
    if emergency_page > 1:
        parts.append(f'<input type="hidden" name="emergency_page" value="{int(emergency_page)}">')
    if closed_page > 1:
        parts.append(f'<input type="hidden" name="closed_page" value="{int(closed_page)}">')
    if inbox_page > 1:
        parts.append(f'<input type="hidden" name="inbox_page" value="{int(inbox_page)}">')
    return "".join(parts)
def _render_reply_form(
    safe_id: str,
    state_inputs: str,
    quota: Mapping[str, Any] | None,
    *,
    can_draft_preset: bool,
) -> str:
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
def _render_close_form(safe_id: str, state_inputs: str) -> str:
    return (
        f'<form class="inbox-operation-form" method="post" action="/dashboard/librarian/cases/{safe_id}/close">'
        f"{state_inputs}"
        '<input type="text" name="resolution_note" class="form-control" maxlength="500" '
        'placeholder="填写处理结果或备注（选填）">'
        '<label class="confirm-label"><input type="checkbox" name="confirm" value="yes" required> '
        "确认已通过其他渠道处理</label>"
        '<button class="button button--quiet button--xs" type="submit">标记结案</button>'
        "</form>"
    )
def _render_ignore_form(safe_id: str, state_inputs: str, *, emergency_case: Mapping[str, Any] | None) -> str:
    confirmation = (
        _emergency_ignore_confirmation(emergency_case)
        if emergency_case is not None
        else '<p class="panel-note">无需回复，移出待办且不计入结案统计。</p>'
    )
    return (
        f'<form class="inbox-operation-form" method="post" action="/dashboard/librarian/cases/{safe_id}/ignore">'
        f"{state_inputs}{confirmation}"
        '<button class="button button--quiet button--xs" type="submit">确认忽略</button>'
        "</form>"
    )
def _render_restore_case_form(safe_id: str, state_inputs: str) -> str:
    return (
        f'<form class="inbox-operation-form" method="post" action="/dashboard/librarian/cases/{safe_id}/restore">'
        f"{state_inputs}"
        '<button class="button button--quiet button--xs" type="submit">恢复待办</button>'
        "</form>"
    )
def _render_draft_preset_form(safe_id: str, state_inputs: str) -> str:
    return (
        f'<form class="inbox-operation-form" method="post" action="/dashboard/librarian/cases/{safe_id}/draft-preset" '
        'data-pending-immediate="1" data-pending-title="正在调用 AI 生成模板草稿" '
        'data-pending-desc="正在分析对话记录并提炼触发别名、适用条件与标准答复，通常需要数秒，请稍候…">'
        f"{state_inputs}"
        '<button class="button button--quiet button--xs" type="submit">生成模板草稿</button>'
        "</form>"
    )
