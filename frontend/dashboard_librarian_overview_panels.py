from __future__ import annotations

from typing import (
    Any,
    Callable,
    Mapping,
    Sequence,
)
from .dashboard_controls import compact_item
from support_backend.dashboard_page_support import (
    PAGE_SIZE,
    normalize_page_size,
)
from support_backend.db import (
    DEFAULT_FEEDBACK_EXPORT_LIMIT,
    normalize_inbox_filter,
)
from support_backend.shared import escape_html
from .dashboard_controls import render_notice_html
from .dashboard_librarian_case_panels import (
    _render_open_todo_panel,
    iter_librarian_open_queue,
)
from .dashboard_librarian_common import (
    _FEEDBACK_STATUS_LABELS,
    _VALID_VIEWS,
    _default_donut,
    _default_hbar,
    _default_micro_bar,
    _default_pace_chart,
    _default_sparkline,
    _extract_hm,
    _float_or_none,
    _format_avg_minutes,
    _int,
)
from .dashboard_librarian_metrics import (
    _render_emergency_banners,
    _render_metric_strip,
)
from .dashboard_librarian_queue import (
    _render_page_size_control,
    _render_view_tabs,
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
    if not recent_closed:
        closed_body = '<p class="panel-note">暂无已结工单</p>'
    else:
        items: list[str] = []
        for item in recent_closed[:6]:
            closed_at = str(item.get("closed_at_utc8") or item.get("closed_hm") or "").strip()
            closed_hm = _extract_hm(item.get("closed_hm") or closed_at) or "--:--"
            summary = escape_html(str(item.get("summary") or "已结工单"))
            note = str(item.get("resolution_note") or "").strip()
            dur = _float_or_none(item.get("duration_minutes"))
            dur_badge = f"{int(round(dur))}分" if dur is not None else "已结"
            row = (
                f"<time>{escape_html(closed_hm)}</time> "
                f'<span class="badge good">{escape_html(dur_badge)}</span> {summary}'
            )
            facts = []
            if case_id := _int(item.get("case_id")):
                facts.append(f"工单 #{case_id}")
            if closed_at:
                facts.append(f"结案于 {closed_at}")
            if dur is not None:
                facts.append(f"耗时 {_format_avg_minutes(dur)} 分")
            meta = f'<p class="case-meta">{escape_html(" · ".join(facts))}</p>' if facts else ""
            note_html = f'<p class="thread">结案备注：{escape_html(note)}</p>' if note else ""
            body = f'{meta}<p class="thread">{summary}</p>{note_html}'
            items.append(f"<li>{compact_item(row, body)}</li>")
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
        'download aria-describedby="feedback-export-note">导出文档</a>'
        '<a class="button button--xs button--quiet" href="/dashboard/feedback/export?format=csv" '
        'download aria-describedby="feedback-export-note">导出表格</a>'
        "</div>"
        "</div>"
        '<p class="panel-note" id="feedback-export-note">'
        f'每次最多导出最新 {DEFAULT_FEEDBACK_EXPORT_LIMIT} 条。'
        f'超出上限时，文档提示仅导出最新 {DEFAULT_FEEDBACK_EXPORT_LIMIT} 条；'
        '表格文件名标注「已截断」和导出条数。'
        '只省略单独存储的读者标识和账号标识。'
        '反馈正文和馆员备注可能含个人信息，分享前请人工核对。</p>'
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
        note_html = f'<p class="thread">馆员备注：{escape_html(staff_note)}</p>' if staff_note else ""
        badge = f'<span class="badge {escape_html(badge_kind)}">{escape_html(status_label)}</span>'
        created_hm = _extract_hm(created_at)
        time_html = f"<time>{escape_html(created_hm)}</time> " if created_hm else ""
        content_html = escape_html(content)
        facts = []
        if feedback_id := _int(fb.get("feedback_id")):
            facts.append(f"反馈 #{feedback_id}")
        if created_at:
            facts.append(created_at)
        meta = f'<p class="case-meta">{escape_html(" · ".join(facts))}</p>' if facts else ""
        summary = f"{time_html}{badge} {content_html}"
        body = f'{meta}<p class="thread">{content_html}</p>{note_html}'
        rows.append(f"<li>{compact_item(summary, body)}</li>")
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
    emergency_page: int = 1,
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
    open_todo = list(iter_librarian_open_queue(data, department=department))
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
    cases_page = data.get("cases_page", cases_page)
    emergency_page = data.get("emergency_page", emergency_page)
    closed_page = data.get("closed_page", closed_page)
    parts: list[str] = []

    urgent_inner = (
        _render_emergency_banners(
            open_emergency,
            active_view=view,
            show_closed=show_closed,
            inbox_filter=resolved_filter,
            page_size=safe_page_size,
            cases_page=cases_page,
            emergency_page=emergency_page,
            closed_page=closed_page,
            inbox_page=inbox_page,
            can_reply=can_reply,
            can_close=can_close,
            can_draft_preset=can_draft_preset,
            department=department,
            total=data.get("emergency_queue_total"),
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
                emergency_page=emergency_page,
                closed_page=closed_page,
                inbox_page=inbox_page,
                department=department,
                total=data.get("open_queue_total"),
                closed_total=data.get("closed_total"),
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
