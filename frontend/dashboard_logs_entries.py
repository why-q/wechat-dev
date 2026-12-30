from __future__ import annotations

from collections.abc import (
    Mapping,
    Sequence,
)
from typing import Any
from .dashboard_controls import compact_item
from support_backend.db import (
    DEFAULT_LOG_DEBUG_RETENTION_SECONDS,
    DEFAULT_LOG_MAX_ROWS,
    DEFAULT_LOG_RETENTION_SECONDS,
)
from support_backend.runtime_logs import VALID_LOG_LEVELS
from .dashboard_controls import render_notice_html
from support_backend.dashboard_logs_common import (
    LOGS_BASE_PATH,
    VALID_LOG_PAGE_SIZES,
    VALID_LOG_WINDOWS,
)
from .dashboard_logs_labels import _LEVEL_BADGE_CLASS, _escape
from .dashboard_logs_controls import (
    _render_controls_panel,
    _render_kpi_strip,
    _render_level_tabs,
    _render_trace_banner,
)
from support_backend.dashboard_logs_exports import (
    _build_logs_url,
    _normalize_counts,
    _safe_int,
    serialize_log_item,
)

def _render_log_entry(item: Mapping[str, Any]) -> str:
    log_id = item["log_id"]
    level = item["level"]
    level_badge = item["level_badge"]
    badge_cls = _LEVEL_BADGE_CLASS.get(level, "badge muted log-level-badge")
    component = item["component"]
    component_label = item["component_label"]
    event = item["event"]
    flow_stage = item["flow_stage"]
    summary = item["summary"]
    duration_ms = item["duration_ms"]
    time_utc8 = item["time_utc8"]
    created_at_utc = item["created_at_utc"]

    badge = f'<span class="{badge_cls}">{_escape(level_badge)}</span>'
    summary_text = _escape(summary)
    head_parts = [
        f'<time class="log-time" datetime="{_escape(created_at_utc)}" '
        f'title="{_escape(created_at_utc)}">{_escape(time_utc8)}</time>',
        badge,
        f'<span class="log-comp-chip" title="{_escape(component)}">{_escape(component_label)}</span>',
    ]
    if flow_stage:
        head_parts.append(f'<span class="log-flow-pill">{_escape(flow_stage)}</span>')
    if duration_ms is not None:
        head_parts.append(f'<span class="log-duration-chip">{duration_ms:,} ms</span>')
    if event:
        head_parts.append(f'<code class="log-event-code">{_escape(event)}</code>')

    corr_chips: list[str] = []
    auto_traces: set[str] = set()
    seq = item.get("seq")
    batch_id = item.get("batch_id")
    case_id = item.get("case_id")
    reply_id = item.get("reply_id")
    trace_id = str(item.get("trace_id") or "").strip()

    if seq is not None:
        href = _build_logs_url(seq=seq, order="asc")
        corr_chips.append(
            f'<a class="log-corr-chip" href="{_escape(href)}" title="追踪 seq #{seq} 全链路">seq #{seq}</a>'
        )
        auto_traces.add(f"seq:{seq}")
    if batch_id is not None:
        href = _build_logs_url(batch_id=batch_id, order="asc")
        corr_chips.append(
            f'<a class="log-corr-chip" href="{_escape(href)}" title="追踪 batch #{batch_id} 全链路">batch #{batch_id}</a>'
        )
        auto_traces.add(f"batch:{batch_id}")
    if case_id is not None:
        href = _build_logs_url(case_id=case_id, order="asc")
        corr_chips.append(
            f'<a class="log-corr-chip" href="{_escape(href)}" title="追踪 case #{case_id} 全链路">case #{case_id}</a>'
        )
        auto_traces.add(f"case:{case_id}")
    if reply_id is not None:
        href = _build_logs_url(reply_id=reply_id, order="asc")
        corr_chips.append(
            f'<a class="log-corr-chip" href="{_escape(href)}" title="追踪 reply #{reply_id} 全链路">reply #{reply_id}</a>'
        )
        auto_traces.add(f"reply:{reply_id}")
    if trace_id and trace_id not in auto_traces:
        href = _build_logs_url(trace_id=trace_id, order="asc")
        corr_chips.append(
            f'<a class="log-corr-chip log-corr-chip--trace" href="{_escape(href)}" '
            f'title="追踪 {_escape(trace_id)} 全链路">trace:{_escape(trace_id)}</a>'
        )

    meta_html = f'<div class="log-entry-meta">{"".join(corr_chips)}</div>' if corr_chips else ""

    detail_json = item.get("detail_json") or ""
    detail_count = int(item.get("detail_count") or 0)
    if detail_json:
        detail_html = (
            '<div class="log-detail-drawer">'
            '<span class="log-detail-label">详情 JSON</span>'
            f'<span class="log-detail-count">{detail_count} 字段</span>'
            f'<pre class="log-json">{_escape(detail_json)}</pre>'
            "</div>"
        )
    else:
        detail_html = ""

    line = f'{badge}<span> {_escape(time_utc8)} · {_escape(component_label)} · {summary_text}</span>'
    body = (
        f'<div class="log-entry-head">{"".join(head_parts)}</div>'
        f'<p class="log-summary">{summary_text}</p>{meta_html}{detail_html}'
    )
    return (
        f'<li class="log-entry log-entry--{_escape(level)}" '
        f'data-log-id="{log_id}" data-level="{_escape(level)}">'
        f'{compact_item(line, body)}</li>'
    )
def _render_pagination(
    *,
    page: int,
    page_size: int,
    total: int,
    shown_count: int,
    has_more: bool,
    filter_kwargs: Mapping[str, Any],
    level: str,
) -> str:
    if total <= 0 and shown_count <= 0:
        return ""
    total_pages = max(1, (total + page_size - 1) // page_size) if total > 0 else 1
    start_idx = ((page - 1) * page_size + 1) if shown_count > 0 else 0
    end_idx = ((page - 1) * page_size + shown_count) if shown_count > 0 else 0

    prev_html = ""
    if page > 1:
        prev_href = _build_logs_url(level=level, page=page - 1, **filter_kwargs)
        prev_html = f'<a class="button button--xs button--quiet" href="{_escape(prev_href)}">上一页</a>'
    else:
        prev_html = '<button type="button" class="button button--xs button--quiet" disabled>上一页</button>'

    next_html = ""
    if has_more or page < total_pages:
        next_href = _build_logs_url(level=level, page=page + 1, **filter_kwargs)
        next_html = f'<a class="button button--xs button--quiet" href="{_escape(next_href)}">下一页</a>'
    else:
        next_html = '<button type="button" class="button button--xs button--quiet" disabled>下一页</button>'

    range_text = f"显示第 {start_idx:,}–{end_idx:,} 条 · " if shown_count > 0 else ""
    return (
        '<nav class="inbox-paging logs-paging" aria-label="日志分页">'
        f'<span class="paging-meta">{range_text}共 {total:,} 条 · 第 {page} / {total_pages} 页</span>'
        f'<div class="logs-paging-actions">{prev_html}{next_html}</div>'
        "</nav>"
    )
def render_admin_logs_page(
    query_result: Mapping[str, Any],
    *,
    level: str = "",
    component: str = "",
    window: str = "all",
    q: str = "",
    seq: int | None = None,
    batch_id: int | None = None,
    case_id: int | None = None,
    reply_id: int | None = None,
    trace_id: str = "",
    order: str = "desc",
    page: int = 1,
    page_size: int = 50,
    retention_seconds: float = DEFAULT_LOG_RETENTION_SECONDS,
    debug_retention_seconds: float = DEFAULT_LOG_DEBUG_RETENTION_SECONDS,
    max_rows: int = DEFAULT_LOG_MAX_ROWS,
    notice: str = "",
    notice_kind: str = "info",
) -> str:
    """Render the admin Runtime System Logs page inner main HTML."""
    data = query_result if isinstance(query_result, Mapping) else {}
    clean_level = str(level or "").strip().lower()
    if clean_level not in VALID_LOG_LEVELS:
        clean_level = ""
    clean_component = str(component or "").strip().lower()
    if clean_component == "all":
        clean_component = ""
    clean_window = str(window or "all").strip().lower()
    if clean_window not in VALID_LOG_WINDOWS:
        clean_window = "all"
    clean_q = str(q or "").strip()
    clean_trace = str(trace_id or "").strip()
    clean_order = "asc" if str(order or "").strip().lower() == "asc" else "desc"
    clean_page = max(1, _safe_int(page, 1) or 1)
    clean_page_size = page_size if page_size in VALID_LOG_PAGE_SIZES else 50

    raw_items = data.get("items")
    serialized_items: list[dict[str, Any]] = (
        [serialize_log_item(item) for item in raw_items]
        if isinstance(raw_items, Sequence) and not isinstance(raw_items, (str, bytes))
        else []
    )
    total = max(0, _safe_int(data.get("total"), len(serialized_items)) or 0)
    total_pages = max(1, (total + clean_page_size - 1) // clean_page_size) if total > 0 else 1
    has_more = bool(data.get("has_more", (clean_page * clean_page_size) < total))
    latest_log_id = max(0, _safe_int(data.get("latest_log_id"), 0) or 0)

    counts_by_level = _normalize_counts(data.get("counts_by_level"))
    counts_24h = _normalize_counts(data.get("counts_24h"))
    raw_comp_counts = data.get("component_counts")
    component_counts: dict[str, int] = (
        {
            str(k).strip().lower(): max(0, _safe_int(v, 0) or 0)
            for k, v in raw_comp_counts.items()
            if str(k).strip()
        }
        if isinstance(raw_comp_counts, Mapping)
        else {}
    )

    filter_kwargs: dict[str, Any] = {
        "component": clean_component,
        "window": clean_window,
        "q": clean_q,
        "seq": seq,
        "batch_id": batch_id,
        "case_id": case_id,
        "reply_id": reply_id,
        "trace_id": clean_trace,
        "order": clean_order,
        "page_size": clean_page_size,
    }

    notice_html = render_notice_html(notice, notice_kind)
    kpi_html = _render_kpi_strip(
        counts_by_level,
        counts_24h,
        active_level=clean_level,
        filter_kwargs=filter_kwargs,
    )
    tabs_html = _render_level_tabs(
        counts_by_level,
        active_level=clean_level,
        filter_kwargs=filter_kwargs,
    )
    trace_html = _render_trace_banner(
        seq=seq,
        batch_id=batch_id,
        case_id=case_id,
        reply_id=reply_id,
        trace_id=clean_trace,
        order=clean_order,
        level=clean_level,
        component=clean_component,
        window=clean_window,
        q=clean_q,
        page_size=clean_page_size,
    )
    controls_html = _render_controls_panel(
        level=clean_level,
        component=clean_component,
        window=clean_window,
        q=clean_q,
        seq=seq,
        batch_id=batch_id,
        case_id=case_id,
        reply_id=reply_id,
        trace_id=clean_trace,
        order=clean_order,
        page=clean_page,
        page_size=clean_page_size,
        total=total,
        total_pages=total_pages,
        latest_log_id=latest_log_id,
        component_counts=component_counts,
        retention_seconds=retention_seconds,
        debug_retention_seconds=debug_retention_seconds,
        max_rows=max_rows,
    )

    if serialized_items:
        rows_html = "".join(_render_log_entry(item) for item in serialized_items)
        stream_body = f'<ol class="logs-list" id="logs-list">{rows_html}</ol>'
    else:
        has_filters = bool(
            clean_level
            or clean_component
            or clean_window != "all"
            or clean_q
            or seq is not None
            or batch_id is not None
            or case_id is not None
            or reply_id is not None
            or clean_trace
        )
        empty_msg = (
            "当前筛选条件下暂无匹配的运行日志。"
            if has_filters
            else "暂无系统运行日志记录，服务收到消息或执行后台操作后将在此汇聚展示。"
        )
        empty_btn_label = "重置全部筛选" if has_filters else "刷新查看"
        stream_body = (
            '<ol class="logs-list" id="logs-list" hidden></ol>'
            '<div class="logs-empty" id="logs-empty">'
            f"<p>{_escape(empty_msg)}</p>"
            f'<a class="button button--xs button--quiet" href="{LOGS_BASE_PATH}">{_escape(empty_btn_label)}</a>'
            "</div>"
        )

    paging_html = _render_pagination(
        page=clean_page,
        page_size=clean_page_size,
        total=total,
        shown_count=len(serialized_items),
        has_more=has_more,
        filter_kwargs=filter_kwargs,
        level=clean_level,
    )

    return (
        '<div class="logs-page">'
        f"{notice_html}"
        f"{kpi_html}"
        f"{tabs_html}"
        f"{trace_html}"
        f"{controls_html}"
        '<section class="panel logs-stream-panel" aria-label="结构化运行日志流">'
        f"{stream_body}"
        f"{paging_html}"
        "</section>"
        "</div>"
    )
