from __future__ import annotations

from .db import (
    INBOX_FILTER_HIDE_AUTO,
    INBOX_FILTER_HIDE_REPLIED,
    SupportStore,
    normalize_inbox_filter,
)
from .dashboard_inbox_common import (
    PAGE_SIZE,
    _VALID_VIEWS,
    normalize_page_size,
)
from .dashboard_inbox_operations import (
    _render_inbox_session,
)
from .dashboard_inbox_rows import (
    _inbox_paging_href,
    _render_inbox_filter_toggle,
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
    """Render the latest batch and session controls for each retained conversation."""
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
    items = [_render_inbox_session(
        row, can_reply=can_reply, can_ignore=can_ignore,
        department=department, page_state=page_state,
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
