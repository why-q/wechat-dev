from __future__ import annotations

from typing import (
    Any,
    Iterator,
    Mapping,
    Sequence,
)
from support_backend.dashboard_page_support import (
    PAGE_SIZE,
    normalize_page_size,
)
from support_backend.shared import escape_html
from .dashboard_librarian_common import (
    _CASE_KIND_LABELS,
    _VALID_VIEWS,
    _extract_hm,
    _int,
    _librarian_url,
    _safe_case_id,
    _truncate,
)
from .dashboard_librarian_metrics import (
    _render_case_controls,
    _render_closed_cases_section,
    _render_emergency_banners,
)
from .dashboard_librarian_queue import (
    _case_campus_label,
    _paginate_queue,
    _render_case_filter_toggle,
    _render_librarian_state_inputs,
    _render_list_paging,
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
    emergency_page: int = 1,
    closed_page: int = 1,
    inbox_page: int = 1,
    department: str | None = None,
    total: int | None = None,
    closed_total: int | None = None,
) -> str:
    page_items, count, current_page, total_pages = _paginate_queue(
        open_todo, total=total, page=cases_page, page_size=page_size,
    )

    toggle_html = _render_case_filter_toggle(
        active_view=active_view,
        show_closed=show_closed,
        hide_auto_replied=hide_auto_replied,
        inbox_filter=inbox_filter,
        page_size=page_size,
    )
    chip_text = (
        f"第 {current_page}/{total_pages} 页 · 按等待时长降序 · {count} 条"
        if total_pages > 1
        else f"按等待时长降序 · {count} 条"
    )
    header = (
        f'<div class="panel-head" data-cases-page="{current_page}">'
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
            page_size=page_size,
            cases_page=current_page,
            emergency_page=emergency_page,
            closed_page=closed_page,
            inbox_page=inbox_page,
            department=department,
            total=closed_total,
        )
        if show_closed
        else ""
    )
    panel_cls = (
        "panel panel--span-12 panel--queue-main"
        if active_view == "cases"
        else "panel panel--span-7 panel--queue-main"
    )
    if not page_items:
        return (
            f'<section class="{panel_cls}" aria-labelledby="queue-title">'
            f"{header}"
            '<p class="panel-note">当前没有未结普通待办。</p>'
            f"{closed_html}"
            "</section>"
        )

    max_wait = max((max(0, _int(case.get("wait_minutes"))) for case in open_todo), default=0)
    state_inputs = _render_librarian_state_inputs(
        active_view=active_view,
        show_closed=show_closed,
        hide_auto_replied=hide_auto_replied,
        inbox_filter=inbox_filter,
        page_size=page_size,
        cases_page=current_page,
        emergency_page=emergency_page,
        closed_page=closed_page,
        inbox_page=inbox_page,
    )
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
        safe_id = _safe_case_id(case.get("case_id", ""))
        id_attr = f' id="case-{safe_id}"' if safe_id else ""
        title_html, actions_html = _render_case_controls(
            case,
            summary,
            safe_id=safe_id,
            state_inputs=state_inputs,
            can_reply=can_reply,
            can_close=can_close,
            can_draft_preset=can_draft_preset,
            department=department,
            is_emergency=raw_kind == "emergency",
        )
        rows.append(
            f'<li{id_attr} class="queue-row">'
            '<div class="queue-row-head">'
            '<div class="queue-title-line">'
            f"<h3>{title_html}</h3>"
            f'<span class="badge muted">{escape_html(kind_label)}</span>'
            f'{_case_campus_label(case)}'
            f"{time_html}"
            "</div>"
            '<div class="queue-row-meta">'
            '<div class="wait-cell">'
            f'<div class="{wait_cls}"><span>等待</span><strong>{wait_min}分</strong></div>'
            f'<span class="bar-track" aria-hidden="true"><span class="{bar_cls}" style="--bar-size: {bar_pct}%"></span></span>'
            "</div>"
            f"{priority_badge}{actions_html}"
            "</div>"
            "</div>"
            f"{preview_html}"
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
            page_size=page_size,
            cases_page=p,
            emergency_page=emergency_page,
            closed_page=closed_page,
            inbox_page=inbox_page,
        ),
    )
    return (
        f'<section class="{panel_cls}" aria-labelledby="queue-title">'
        f'{header}<ol class="queue-list">{"".join(rows)}</ol>{paging_html}{closed_html}'
        "</section>"
    )
def iter_librarian_open_queue(
    analytics: Mapping[str, Any], *, department: str | None,
) -> Iterator[Mapping[str, Any]]:
    keys = ("open_todo",) if department in (None, "circulation") else ("open_emergency", "open_todo")
    for key in keys:
        rows = analytics.get(key)
        if isinstance(rows, Sequence) and not isinstance(rows, (str, bytes)):
            for row in rows:
                if isinstance(row, Mapping):
                    yield row
def render_librarian_queue_panel(
    analytics: Mapping[str, Any],
    *,
    active_view: str = "all",
    show_closed: bool = False,
    hide_auto_replied: bool = False,
    inbox_filter: str | None = None,
    page_size: int = PAGE_SIZE,
    cases_page: int = 1,
    emergency_page: int = 1,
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
    open_todo = list(iter_librarian_open_queue(data, department=department))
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
        cases_page=data.get("cases_page", cases_page),
        emergency_page=data.get("emergency_page", emergency_page),
        closed_page=data.get("closed_page", closed_page),
        inbox_page=inbox_page,
        department=department,
        total=data.get("open_queue_total"),
        closed_total=data.get("closed_total"),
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
    emergency_page: int = 1,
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
    return _render_emergency_banners(
        open_emergency,
        active_view=view,
        show_closed=show_closed,
        hide_auto_replied=hide_auto_replied,
        inbox_filter=inbox_filter,
        page_size=normalize_page_size(page_size),
        cases_page=data.get("cases_page", cases_page),
        emergency_page=data.get("emergency_page", emergency_page),
        closed_page=data.get("closed_page", closed_page),
        inbox_page=inbox_page,
        can_reply=can_reply,
        can_close=can_close,
        can_draft_preset=can_draft_preset,
        department=department,
        total=data.get("emergency_queue_total"),
    )
