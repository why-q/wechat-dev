from __future__ import annotations

from collections.abc import Mapping
from typing import Any
from .dashboard_controls import action_dialog
from support_backend.db import (
    DEFAULT_LOG_DEBUG_RETENTION_SECONDS,
    DEFAULT_LOG_MAX_ROWS,
    DEFAULT_LOG_RETENTION_SECONDS,
)
from support_backend.runtime_logs import LOG_COMPONENT_LABELS
from support_backend.dashboard_logs_common import (
    DEFAULT_LOG_EXPORT_LIMIT,
    LOGS_BASE_PATH,
    LOGS_EXPORT_PATH,
    LOGS_FEED_PATH,
    LOGS_PURGE_PATH,
    LOG_WINDOW_OPTIONS,
    VALID_LOG_PAGE_SIZES,
)
from .dashboard_logs_labels import _KPI_SPECS, _TAB_SPECS, _escape
from support_backend.dashboard_logs_exports import (
    _build_logs_url,
    _safe_float,
    _safe_int,
)

def _render_kpi_strip(
    counts_by_level: Mapping[str, int],
    counts_24h: Mapping[str, int],
    *,
    active_level: str,
    filter_kwargs: Mapping[str, Any],
) -> str:
    cards: list[str] = []
    for lv_val, key, title in _KPI_SPECS:
        cnt = counts_by_level.get(key, 0)
        cnt_24h = counts_24h.get(key, 0)
        is_active = active_level == lv_val
        cls_parts = ["logs-kpi", f"logs-kpi--{key}"]
        if is_active:
            cls_parts.append("logs-kpi--active")
        if key in ("warning", "error") and cnt > 0:
            cls_parts.append("logs-kpi--has-items")
        href = _build_logs_url(level=lv_val, page=1, **filter_kwargs)
        current_attr = ' aria-current="page"' if is_active else ""
        cards.append(
            f'<a class="{" ".join(cls_parts)}" href="{_escape(href)}"{current_attr}>'
            f'<span class="logs-kpi-label">{_escape(title)}</span>'
            f'<span class="logs-kpi-value" data-level-count="{_escape(key)}">{cnt:,}</span>'
            f'<span class="logs-kpi-sub" data-level-24h="{_escape(key)}">近 24h {cnt_24h:,} 条</span>'
            "</a>"
        )
    return f'<section class="logs-kpi-strip" aria-label="日志等级概览">{"".join(cards)}</section>'
def _render_level_tabs(
    counts_by_level: Mapping[str, int],
    *,
    active_level: str,
    filter_kwargs: Mapping[str, Any],
) -> str:
    links: list[str] = []
    for lv_val, key, label in _TAB_SPECS:
        cnt = counts_by_level.get(key, 0)
        is_active = active_level == lv_val
        href = _build_logs_url(level=lv_val, page=1, **filter_kwargs)
        current_attr = ' aria-current="page"' if is_active else ""
        links.append(
            f'<a href="{_escape(href)}"{current_attr}>'
            f"<span>{_escape(label)}</span>"
            f'<span class="view-tab-count" data-tab-count="{_escape(key)}">{cnt:,}</span>'
            "</a>"
        )
    return f'<nav class="view-tabs logs-level-tabs" aria-label="日志等级切换">{"".join(links)}</nav>'
def _render_trace_banner(
    *,
    seq: int | None,
    batch_id: int | None,
    case_id: int | None,
    reply_id: int | None,
    trace_id: str,
    order: str,
    level: str,
    component: str,
    window: str,
    q: str,
    page_size: int,
) -> str:
    tokens: list[str] = []
    if seq is not None:
        tokens.append(f"seq #{seq}")
    if batch_id is not None:
        tokens.append(f"batch #{batch_id}")
    if case_id is not None:
        tokens.append(f"case #{case_id}")
    if reply_id is not None:
        tokens.append(f"reply #{reply_id}")
    if trace_id:
        tokens.append(f"trace:{trace_id}")
    if not tokens:
        return ""

    token_chips = "".join(
        f'<code class="logs-trace-token">{_escape(tok)}</code>' for tok in tokens
    )
    if order != "asc":
        tip = "建议按时间正序查看完整流转轨迹"
        toggle_label = "切换时间正序"
        toggle_order = "asc"
    else:
        tip = "已按时间正序展示完整流转轨迹"
        toggle_label = "切换最新优先"
        toggle_order = "desc"

    toggle_href = _build_logs_url(
        level=level,
        component=component,
        window=window,
        q=q,
        seq=seq,
        batch_id=batch_id,
        case_id=case_id,
        reply_id=reply_id,
        trace_id=trace_id,
        order=toggle_order,
        page=1,
        page_size=page_size,
    )
    clear_href = _build_logs_url(
        level=level,
        component=component,
        window=window,
        q=q,
        order="desc",
        page=1,
        page_size=page_size,
    )

    trace_export_href = _build_logs_url(
        LOGS_EXPORT_PATH,
        level=level,
        component=component,
        window=window,
        q=q,
        seq=seq,
        batch_id=batch_id,
        case_id=case_id,
        reply_id=reply_id,
        trace_id=trace_id,
        order="asc",
        include_paging=False,
        extra_params=(("format", "jsonl"),),
    )

    return (
        '<section class="logs-trace-banner" role="region" aria-label="链路追踪状态">'
        '<div class="logs-trace-main">'
        "<span>正在追踪</span>"
        f"{token_chips}"
        "<span>的完整信息流</span>"
        f'<span class="logs-trace-tip">· {_escape(tip)}</span>'
        "</div>"
        '<div class="logs-trace-actions">'
        f'<a class="button button--xs button--quiet" href="{_escape(trace_export_href)}" download>导出链路</a>'
        f'<a class="button button--xs button--quiet" href="{_escape(toggle_href)}">{_escape(toggle_label)}</a>'
        f'<a class="button button--xs button--quiet" href="{_escape(clear_href)}">清除追踪</a>'
        "</div>"
        "</section>"
    )
def _format_retention_duration(seconds: float, *, default: float) -> str:
    parsed = _safe_float(seconds, default)
    secs = max(60.0, default if parsed is None else parsed)
    if secs >= 86400.0:
        days = secs / 86400.0
        if abs(days - round(days)) < 1e-6:
            return f"{int(round(days))} 天"
        return f"{days:.1f} 天"
    if secs >= 3600.0:
        hours = secs / 3600.0
        if abs(hours - round(hours)) < 1e-6:
            return f"{int(round(hours))} 小时"
        return f"{hours:.1f} 小时"
    mins = max(1, int(round(secs / 60.0)))
    return f"{mins} 分钟"
def _render_controls_panel(
    *,
    level: str,
    component: str,
    window: str,
    q: str,
    seq: int | None,
    batch_id: int | None,
    case_id: int | None,
    reply_id: int | None,
    trace_id: str,
    order: str,
    page: int,
    page_size: int,
    total: int,
    total_pages: int,
    latest_log_id: int,
    component_counts: Mapping[str, int],
    retention_seconds: float = DEFAULT_LOG_RETENTION_SECONDS,
    debug_retention_seconds: float = DEFAULT_LOG_DEBUG_RETENTION_SECONDS,
    max_rows: int = DEFAULT_LOG_MAX_ROWS,
) -> str:
    hidden_inputs: list[str] = [
        f'<input type="hidden" name="level" value="{_escape(level)}" />'
    ]
    if seq is not None:
        hidden_inputs.append(f'<input type="hidden" name="seq" value="{seq}" />')
    if batch_id is not None:
        hidden_inputs.append(f'<input type="hidden" name="batch_id" value="{batch_id}" />')
    if case_id is not None:
        hidden_inputs.append(f'<input type="hidden" name="case_id" value="{case_id}" />')
    if reply_id is not None:
        hidden_inputs.append(f'<input type="hidden" name="reply_id" value="{reply_id}" />')
    if trace_id:
        hidden_inputs.append(f'<input type="hidden" name="trace_id" value="{_escape(trace_id)}" />')

    # Build component options: canonical order first, then any extra component in DB/current filter
    ordered_components: list[str] = list(LOG_COMPONENT_LABELS.keys())
    known_set = set(ordered_components)
    extras = sorted(
        k
        for k in set(component_counts.keys()) | ({component} if component else set())
        if k and k not in known_set
    )
    ordered_components.extend(extras)

    comp_options = ['<option value="">全部模块</option>']
    for comp_key in ordered_components:
        label = LOG_COMPONENT_LABELS.get(comp_key, comp_key)
        cnt = max(0, _safe_int(component_counts.get(comp_key), 0) or 0)
        display = f"{label} ({cnt:,})" if cnt > 0 else label
        selected = " selected" if component == comp_key else ""
        comp_options.append(
            f'<option value="{_escape(comp_key)}"{selected}>{_escape(display)}</option>'
        )

    win_options: list[str] = []
    for win_key, win_label, _ in LOG_WINDOW_OPTIONS:
        selected = " selected" if window == win_key else ""
        win_options.append(
            f'<option value="{_escape(win_key)}"{selected}>{_escape(win_label)}</option>'
        )

    order_options = [
        f'<option value="desc"{" selected" if order != "asc" else ""}>最新优先</option>',
        f'<option value="asc"{" selected" if order == "asc" else ""}>时间正序</option>',
    ]

    size_options = [
        f'<option value="{sz}"{" selected" if page_size == sz else ""}>{sz} 条/页</option>'
        for sz in VALID_LOG_PAGE_SIZES
    ]

    has_any_filter = bool(
        level
        or component
        or (window and window != "all")
        or q
        or seq is not None
        or batch_id is not None
        or case_id is not None
        or reply_id is not None
        or trace_id
        or order == "asc"
        or page_size != 50
    )
    reset_link = (
        f'<a class="button button--xs button--quiet" href="{LOGS_BASE_PATH}">重置</a>'
        if has_any_filter
        else ""
    )

    current_url = _build_logs_url(
        level=level,
        component=component,
        window=window,
        q=q,
        seq=seq,
        batch_id=batch_id,
        case_id=case_id,
        reply_id=reply_id,
        trace_id=trace_id,
        order=order,
        page=page,
        page_size=page_size,
    )
    feed_url = _build_logs_url(
        LOGS_FEED_PATH,
        level=level,
        component=component,
        window=window,
        q=q,
        seq=seq,
        batch_id=batch_id,
        case_id=case_id,
        reply_id=reply_id,
        trace_id=trace_id,
        order="asc",
        include_paging=False,
    )

    export_jsonl_url = _build_logs_url(
        LOGS_EXPORT_PATH,
        level=level,
        component=component,
        window=window,
        q=q,
        seq=seq,
        batch_id=batch_id,
        case_id=case_id,
        reply_id=reply_id,
        trace_id=trace_id,
        order=order,
        include_paging=False,
        extra_params=(("format", "jsonl"),),
    )
    export_csv_url = _build_logs_url(
        LOGS_EXPORT_PATH,
        level=level,
        component=component,
        window=window,
        q=q,
        seq=seq,
        batch_id=batch_id,
        case_id=case_id,
        reply_id=reply_id,
        trace_id=trace_id,
        order=order,
        include_paging=False,
        extra_params=(("format", "csv"),),
    )
    export_txt_url = _build_logs_url(
        LOGS_EXPORT_PATH,
        level=level,
        component=component,
        window=window,
        q=q,
        seq=seq,
        batch_id=batch_id,
        case_id=case_id,
        reply_id=reply_id,
        trace_id=trace_id,
        order=order,
        include_paging=False,
        extra_params=(("format", "txt"),),
    )

    export_dialog = action_dialog(
        "logs-export", "导出日志",
        f'<p class="logs-purge-desc">按当前筛选结果导出（最多 {DEFAULT_LOG_EXPORT_LIMIT:,} 条，已默认脱敏）：</p>'
        '<div class="logs-export-links">'
        f'<a class="button button--xs button--quiet" href="{_escape(export_jsonl_url)}" download>导出 JSONL（结构化完整详情）</a>'
        f'<a class="button button--xs button--quiet" href="{_escape(export_csv_url)}" download>导出 CSV（Excel 表格）</a>'
        f'<a class="button button--xs button--quiet" href="{_escape(export_txt_url)}" download>导出 TXT（纯文本易读）</a>'
        "</div>",
    )

    retention_label = _format_retention_duration(
        retention_seconds, default=DEFAULT_LOG_RETENTION_SECONDS
    )
    debug_retention_label = _format_retention_duration(
        debug_retention_seconds, default=DEFAULT_LOG_DEBUG_RETENTION_SECONDS
    )
    parsed_max_rows = _safe_int(max_rows, DEFAULT_LOG_MAX_ROWS)
    clean_max_rows = max(100, DEFAULT_LOG_MAX_ROWS if parsed_max_rows is None else parsed_max_rows)

    purge_dialog = action_dialog(
        "logs-purge", "清理日志",
        f'<form class="logs-purge-option" method="post" action="{LOGS_PURGE_PATH}">'
        '<input type="hidden" name="action" value="expired" />'
        f'<p class="logs-purge-desc">按留存策略清理超期记录（常规 {_escape(retention_label)} / DEBUG {_escape(debug_retention_label)}）及超过 {clean_max_rows:,} 条上限的旧日志。</p>'
        '<button type="submit" class="button button--xs button--quiet">清理过期日志</button>'
        "</form>"
        f'<form class="logs-purge-option" method="post" action="{LOGS_PURGE_PATH}">'
        '<input type="hidden" name="action" value="debug" />'
        '<p class="logs-purge-desc">立即清空全部 DEBUG 详细日志，保留 INFO、WARNING 与 ERROR。</p>'
        '<button type="submit" class="button button--xs button--danger">清空 DEBUG 日志</button>'
        "</form>",
        danger=True,
    )

    return (
        '<section class="panel logs-controls-panel" aria-label="日志筛选与操作">'
        f'<form class="logs-filter-form" method="get" action="{LOGS_BASE_PATH}">'
        f'{"".join(hidden_inputs)}'
        '<select name="component" class="form-control logs-filter-select" aria-label="按模块筛选">'
        f'{"".join(comp_options)}'
        "</select>"
        '<select name="window" class="form-control logs-filter-select" aria-label="按时间范围筛选">'
        f'{"".join(win_options)}'
        "</select>"
        '<select name="order" class="form-control logs-filter-select" aria-label="排序方式">'
        f'{"".join(order_options)}'
        "</select>"
        '<select name="page_size" class="form-control logs-filter-select" aria-label="每页条数">'
        f'{"".join(size_options)}'
        "</select>"
        '<input type="search" id="logs-search-input" name="q" class="form-control logs-search-input" '
        f'value="{_escape(q)}" placeholder="搜索摘要、事件、流向、详情或关联ID（按 / 聚焦）" '
        'aria-label="关键词搜索" />'
        '<button type="submit" class="button button--xs">筛选</button>'
        f"{reset_link}"
        "</form>"
        '<div class="logs-actions-bar">'
        '<div class="logs-summary-meta">'
        f"<span>共 {total:,} 条匹配日志 · 第 {page} / {total_pages} 页</span>"
        '<span id="logs-live-status" class="logs-live-status" aria-live="polite"></span>'
        "</div>"
        '<div class="logs-actions-group">'
        f'<a class="button button--xs button--quiet" href="{_escape(current_url)}">刷新</a>'
        '<button type="button" class="button button--xs button--quiet logs-live-btn" '
        f'id="logs-live-toggle" aria-pressed="false" data-feed-url="{_escape(feed_url)}" '
        f'data-latest-id="{latest_log_id}" data-order="{_escape(order)}">'
        '<span class="logs-live-dot" aria-hidden="true"></span>'
        '<span class="logs-live-label">实时刷新：关</span>'
        "</button>"
        '<button type="button" class="button button--xs button--quiet" '
        'id="logs-expand-all" aria-pressed="false">展开全部详情</button>'
        f"{export_dialog}"
        f"{purge_dialog}"
        "</div>"
        "</div>"
        "</section>"
    )
