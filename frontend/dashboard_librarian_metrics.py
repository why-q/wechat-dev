from __future__ import annotations

from typing import (
    Any,
    Callable,
    Mapping,
    Sequence,
)
from support_backend.dashboard_page_support import PAGE_SIZE
from .dashboard_inbox import (
    _department_transfer_fields,
    _history_reply_trigger,
    _inbox_operation,
    _row_actions,
)
from support_backend.shared import escape_html
from .dashboard_librarian_common import (
    _extract_hm,
    _float_or_none,
    _format_avg_minutes,
    _int,
    _librarian_url,
    _safe_case_id,
    _truncate,
)
from .dashboard_librarian_queue import (
    _case_campus_label,
    _case_transfer_history,
    _paginate_queue,
    _render_case_thread,
    _render_close_form,
    _render_draft_preset_form,
    _render_ignore_form,
    _render_librarian_state_inputs,
    _render_list_paging,
    _render_reply_form,
    _render_restore_case_form,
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
def _render_case_controls(
    case: Mapping[str, Any],
    summary: str,
    *,
    safe_id: str,
    state_inputs: str,
    can_reply: bool,
    can_close: bool,
    can_draft_preset: bool,
    department: str | None,
    is_emergency: bool = False,
    closed_status: str | None = None,
) -> tuple[str, str]:
    key = f"case-{safe_id}"
    title_text = escape_html(summary)
    if safe_id:
        title_text = f'<span class="queue-time">#{safe_id}</span> {title_text}'
    seq = _int(case.get("history_seq"))
    raw_quota = case.get("reply_quota")
    quota = raw_quota if isinstance(raw_quota, Mapping) and raw_quota else None
    reply_dialog = ""
    if seq > 0:
        title_attrs = f'class="case-history-trigger" data-case-history="{seq}"'
        reply_trigger = _history_reply_trigger(seq, quota) if can_reply else ""
    else:
        title_attrs = (
            'class="case-history-trigger inbox-operation-trigger" '
            f'aria-controls="inbox-operation-{key}-reply"'
        )
        body = _render_case_thread(case)
        if can_reply:
            # No retained reader event was visible in this case-only composer.
            snapshot_input = '<input type="hidden" name="reader_event_snapshot" value="0">'
            body += _render_reply_form(safe_id, state_inputs + snapshot_input, quota, can_draft_preset=can_draft_preset)
        reply_trigger, reply_dialog = _inbox_operation(key, "reply", "回复" if can_reply else "留言详情", body)
        if not can_reply:
            reply_trigger = ""
    title = f'<button {title_attrs} type="button" aria-haspopup="dialog" title="查看聊天详情">{title_text}</button>'

    actions = []
    if closed_status is None:
        if can_close:
            actions.append(_inbox_operation(key, "close", "无回复直接结案", _render_close_form(safe_id, state_inputs)))
            ignore_label = "忽略误报" if is_emergency else "忽略（无需回复）"
            ignore_form = _render_ignore_form(safe_id, state_inputs, emergency_case=case if is_emergency else None)
            actions.append(_inbox_operation(key, "ignore", ignore_label, ignore_form))
    elif closed_status == "ignored":
        if can_close:
            if case.get("ignore_version"):
                state_inputs += f'<input type="hidden" name="ignore_version" value="{escape_html(case["ignore_version"])}">'
            actions.append(_inbox_operation(key, "restore", "恢复待办", _render_restore_case_form(safe_id, state_inputs)))
    elif can_draft_preset and case.get("has_confirmed_reply"):
        actions.append(_inbox_operation(key, "draft-preset", "生成模板草稿", _render_draft_preset_form(safe_id, state_inputs)))

    transfer = (
        _department_transfer_fields(
            owner=str(case.get("department") or "circulation"),
            department=department,
            can_manage=can_close,
            transfer_version=int(case.get("transfer_version") or 0),
        )
        if safe_id
        else None
    )
    if transfer is not None:
        label, fields = transfer
        form = (
            f'<form class="inbox-operation-form" method="post" action="/dashboard/librarian/cases/{safe_id}/transfer">'
            f"{state_inputs}{fields}"
            f'<button class="button button--xs" type="submit">{escape_html(label)}</button></form>'
        )
        actions.append(_inbox_operation(key, "transfer", label, form))
    transfer_history = _case_transfer_history(case)
    if transfer_history:
        actions.append(_inbox_operation(key, "transfer-history", "内部流转记录", transfer_history))
    return title, _row_actions(key, reply_trigger, actions) + reply_dialog
def _render_emergency_banners(
    open_emergency: Sequence[Mapping[str, Any]],
    *,
    active_view: str,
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
    total: int | None = None,
) -> str:
    page_items, count, current_page, total_pages = _paginate_queue(
        open_emergency, total=total, page=emergency_page, page_size=page_size,
    )
    if not page_items:
        return ""
    banners: list[str] = []
    state_inputs = _render_librarian_state_inputs(
        active_view=active_view,
        show_closed=show_closed,
        hide_auto_replied=hide_auto_replied,
        inbox_filter=inbox_filter,
        page_size=page_size,
        cases_page=cases_page,
        emergency_page=current_page,
        closed_page=closed_page,
        inbox_page=inbox_page,
    )
    for idx, case in enumerate(page_items):
        summary = _truncate(str(case.get("summary") or case.get("latest_message") or "紧急事项"), limit=60)
        created_hm = _extract_hm(case.get("created_hm") or case.get("created_at_utc8"))
        wait_min = max(0, _int(case.get("wait_minutes")))
        desc_parts: list[str] = []
        if created_hm:
            desc_parts.append(created_hm)
        desc_parts.append(f"已等待 {wait_min} 分")
        heading_id = f"priority-title-{idx + 1}" if idx > 0 else "priority-title"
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
            is_emergency=True,
        )
        page_attr = f' data-emergency-page="{current_page}"' if idx == 0 else ""
        banners.append(
            f'<section{id_attr}{page_attr} class="urgent-banner" aria-labelledby="{heading_id}">'
            '<div class="urgent-banner-head">'
            '<div class="urgent-banner-main">'
            '<span class="urgent-dot" aria-hidden="true"></span>'
            '<span class="badge urgent">紧急</span>'
            f'<h2 id="{heading_id}">{title_html}</h2>'
            f'{_case_campus_label(case)}'
            f'<span class="urgent-banner-desc">{escape_html(" · ".join(desc_parts))}</span>'
            "</div>"
            f'<div class="urgent-banner-meta"><span>已发紧急联系方式</span>{actions_html}</div>'
            "</div>"
            "</section>"
        )
    banners.append(_render_list_paging(
        aria_label="紧急工单分页",
        current_page=current_page,
        total_pages=total_pages,
        total_items=count,
        href_for_page=lambda p: _librarian_url(
            view=active_view,
            show_closed=show_closed,
            hide_auto_replied=hide_auto_replied,
            inbox_filter=inbox_filter,
            page_size=page_size,
            cases_page=cases_page,
            emergency_page=p,
            closed_page=closed_page,
            inbox_page=inbox_page,
        ),
    ))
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
    emergency_page: int = 1,
    closed_page: int = 1,
    inbox_page: int = 1,
    department: str | None = None,
    total: int | None = None,
) -> str:
    page_items, count, current_page, total_pages = _paginate_queue(
        closed_cases, total=total, page=closed_page, page_size=page_size,
    )
    count_label = (
        f"第 {current_page}/{total_pages} 页 · {count} 条"
        if total_pages > 1
        else f"{count} 条"
    )
    section_head = (
        f'<div class="subsection-title closed-cases-head" data-closed-page="{current_page}">'
        "<h3>已处理 / 已结案工单</h3>"
        f"<span>{count_label}</span>"
        "</div>"
    )
    if not page_items:
        return (
            '<div class="closed-cases-section">'
            f"{section_head}"
            '<p class="panel-note">暂无已处理或已结案工单。</p>'
            "</div>"
        )

    state_inputs = _render_librarian_state_inputs(
        active_view=active_view,
        show_closed=True,
        hide_auto_replied=hide_auto_replied,
        inbox_filter=inbox_filter,
        page_size=page_size,
        cases_page=cases_page,
        emergency_page=emergency_page,
        closed_page=current_page,
        inbox_page=inbox_page,
    )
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
            closed_status=row_status,
        )
        row_cls = "queue-row queue-row--closed queue-row--ignored" if is_ignored else "queue-row queue-row--closed"
        rows.append(
            f'<li{id_attr} class="{row_cls}">'
            '<div class="queue-row-head"><div class="queue-title-line">'
            f"{status_badge}"
            f"<h3>{title_html}</h3>"
            f'{_case_campus_label(case)}'
            "</div>"
            f'<div class="queue-row-meta">{actions_html}</div>'
            "</div>"
            f"{meta_html}"
            f"{note_html}"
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
            page_size=page_size,
            cases_page=cases_page,
            emergency_page=emergency_page,
            closed_page=p,
            inbox_page=inbox_page,
        ),
    )
    return (
        '<div class="closed-cases-section">'
        f'{section_head}<ol class="queue-list closed-cases-list">{"".join(rows)}</ol>{paging_html}'
        "</div>"
    )
