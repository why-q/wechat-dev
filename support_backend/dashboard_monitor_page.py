from __future__ import annotations

from collections.abc import (
    Mapping,
    Sequence,
)
from typing import Any
from .dashboard_controls import compact_item
from .dashboard_monitor_common import (
    _GROUP_META,
    _OVERALL_HEADINGS,
)
from .dashboard_monitor_metrics import (
    _escape,
    _format_detail_value,
    _format_latency,
    _format_mode_label,
    _format_poll_cadence,
    _format_utc8,
    _normalize_mode,
    _normalize_status,
    _render_status_badge,
    _safe_float,
    _safe_int,
    render_latency_sparkline_svg,
)
from .dashboard_monitor_probes import (
    _render_notice,
    _render_probe_form,
    render_heartbeat_strip,
)

def _render_hero(
    payload: Mapping[str, Any],
    *,
    filter_mode: str = "all",
    can_probe: bool = True,
) -> str:
    overall = _normalize_status(payload.get("overall_status"))
    hero_mod = overall if overall in ("ok", "degraded", "down") else "unknown"
    heading = _OVERALL_HEADINGS[overall]
    counts = payload.get("summary_counts")
    if overall == "unknown" and isinstance(counts, Mapping):
        if _safe_int(counts.get("configured"), None) == 0:
            heading = _OVERALL_HEADINGS["unconfigured"]
        elif _safe_int(counts.get("ok"), 0):
            heading = "部分已配置服务尚未检测"

    cadence = _format_poll_cadence(payload.get("poll_interval_seconds"))
    retention_days = _safe_int(payload.get("retention_days"), 14)
    retention_text = f"保留 {retention_days} 天" if retention_days and retention_days > 0 else "按默认保留"

    scheduler_running = bool(payload.get("scheduler_running"))
    scheduler_text = "调度运行中" if scheduler_running else "轮询未启用"

    last_cycle_text = _format_utc8(payload.get("last_cycle_at_utc"), include_seconds=True)
    last_label = f"上次巡检 {last_cycle_text}" if last_cycle_text != "—" else "上次巡检 尚无记录"

    meta_items = [cadence, retention_text, scheduler_text, last_label]
    if payload.get("probe_in_progress"):
        meta_items.append("探活执行中")

    meta_html = '<span class="monitor-hero-sep" aria-hidden="true">·</span>'.join(
        f"<span>{_escape(item)}</span>" for item in meta_items
    )

    actions_block = ""
    if can_probe:
        actions_html = (
            _render_probe_form("all", "light", "立即全部探活", btn_class="button", filter_mode=filter_mode)
            + _render_probe_form(
                "ai_all",
                "deep",
                "深度验证全部 AI",
                btn_class="button button--quiet",
                title="向全部 AI 接口发送最小真实校验请求，将消耗极少量 token",
                filter_mode=filter_mode,
            )
        )
        actions_block = f'<div class="monitor-hero-actions">{actions_html}</div>'

    return (
        f'<section class="monitor-hero monitor-hero--{hero_mod}" aria-label="系统总体运行状态">'
        '<div class="monitor-hero-main">'
        '<div class="monitor-hero-title-row">'
        f'<span class="monitor-dot monitor-dot--{hero_mod}" aria-hidden="true"></span>'
        f'<h2 class="monitor-hero-title">{_escape(heading)}</h2>'
        "</div>"
        f'<p class="monitor-hero-meta">{meta_html}</p>'
        "</div>"
        f"{actions_block}"
        "</section>"
    )
def _render_kpi_strip(payload: Mapping[str, Any], services: Sequence[Mapping[str, Any]]) -> str:
    uptime = _safe_float(payload.get("overall_uptime_24h_pct"), None)
    uptime_text = f"{uptime:.1f}%" if uptime is not None else "—"
    uptime_val_cls = "kpi-value"
    if uptime is not None:
        if uptime >= 99.0:
            uptime_val_cls += " kpi-value--good"
        elif uptime >= 95.0:
            uptime_val_cls += " kpi-value--warn"
        else:
            uptime_val_cls += " kpi-value--alert"

    active_24h_total = 0
    for svc in services:
        if not svc.get("configured", True):
            continue
        stats = svc.get("stats_24h")
        if isinstance(stats, Mapping):
            active_24h_total += max(0, _safe_int(stats.get("active_total"), 0) or 0)
    uptime_sub = (
        f"近 24h 有效探活 {active_24h_total:,} 次"
        if active_24h_total > 0
        else "暂无 24h 有效探活样本"
    )

    counts = payload.get("summary_counts")
    counts_map = counts if isinstance(counts, Mapping) else {}
    total_cnt = max(0, _safe_int(counts_map.get("total"), len(services)) or 0)
    ok_cnt = max(0, _safe_int(counts_map.get("ok"), 0) or 0)
    degraded_cnt = max(0, _safe_int(counts_map.get("degraded"), 0) or 0)
    down_cnt = max(0, _safe_int(counts_map.get("down"), 0) or 0)
    unconf_cnt = max(0, _safe_int(counts_map.get("unconfigured"), 0) or 0)

    status_val = f"{ok_cnt} / {total_cnt} 正常"
    status_val_cls = "kpi-value"
    if down_cnt > 0:
        status_val_cls += " kpi-value--alert"
    elif degraded_cnt > 0:
        status_val_cls += " kpi-value--warn"
    elif ok_cnt > 0 and ok_cnt == max(1, total_cnt - unconf_cnt):
        status_val_cls += " kpi-value--good"
    status_sub = f"降级 {degraded_cnt} · 异常 {down_cnt} · 未配置 {unconf_cnt}"

    ext_lat = _safe_int(payload.get("external_avg_latency_ms"), None)
    ext_lat_text = f"{ext_lat:,} ms" if ext_lat is not None and ext_lat >= 0 else "—"

    rt = payload.get("runtime_errors_24h")
    rt_map = rt if isinstance(rt, Mapping) else {}
    outbound_failed = max(0, _safe_int(rt_map.get("outbound_failed_24h"), 0) or 0)
    outbound_unknown = max(0, _safe_int(rt_map.get("outbound_unknown_24h"), 0) or 0)
    triage_fallback = max(0, _safe_int(rt_map.get("triage_infra_fallback_24h"), 0) or 0)
    decision_errors = max(0, _safe_int(rt_map.get("decision_errors_24h"), 0) or 0)
    total_rt_errors = max(
        0,
        _safe_int(
            rt_map.get("total_runtime_errors_24h"),
            outbound_failed + outbound_unknown + triage_fallback + decision_errors,
        )
        or 0,
    )

    rt_card_cls = "kpi"
    rt_val_cls = "kpi-value"
    if total_rt_errors > 0:
        if outbound_failed > 0 or decision_errors > 0 or total_rt_errors >= 5:
            rt_card_cls += " kpi--alert"
            rt_val_cls += " kpi-value--alert"
        else:
            rt_card_cls += " kpi--warn"
            rt_val_cls += " kpi-value--warn"

    rt_sub = f"出站失败 {outbound_failed} · 路由降级 {triage_fallback} · 决策报错 {decision_errors}"
    if outbound_unknown:
        rt_sub += f" · 出站未确认 {outbound_unknown}（请核对微信端）"

    return (
        '<section class="kpi-strip" aria-label="关键运行指标">'
        '<div class="kpi">'
        '<p class="kpi-label">24h 探活可用率</p>'
        f'<p class="{uptime_val_cls}">{_escape(uptime_text)}</p>'
        f'<p class="kpi-sub">{_escape(uptime_sub)}</p>'
        "</div>"
        '<div class="kpi">'
        '<p class="kpi-label">核心服务状态</p>'
        f'<p class="{status_val_cls}">{_escape(status_val)}</p>'
        f'<p class="kpi-sub">{_escape(status_sub)}</p>'
        "</div>"
        '<div class="kpi">'
        '<p class="kpi-label">外部 API 平均延迟</p>'
        f'<p class="kpi-value">{_escape(ext_lat_text)}</p>'
        '<p class="kpi-sub">外部接口最近均速</p>'
        "</div>"
        f'<div class="{rt_card_cls}">'
        '<p class="kpi-label">近 24h 线上调用异常</p>'
        f'<p class="{rt_val_cls}">{total_rt_errors:,}</p>'
        f'<p class="kpi-sub">{_escape(rt_sub)}</p>'
        "</div>"
        "</section>"
    )
def _render_service_diagnostics(latest: Mapping[str, Any] | None) -> str:
    if not isinstance(latest, Mapping):
        body = '<p class="monitor-diag-line">尚无探活诊断记录。</p>'
    else:
        parts: list[str] = []
        summary = str(latest.get("summary") or "").strip()
        if summary:
            parts.append(f'<p class="monitor-diag-line">{_escape(summary)}</p>')

        http_status = _safe_int(latest.get("http_status"), None)
        error_code = str(latest.get("error_code") or "").strip()
        meta_bits: list[str] = []
        if http_status is not None:
            meta_bits.append(f"HTTP {http_status}")
        if error_code:
            meta_bits.append(f'<code class="monitor-diag-code">{_escape(error_code)}</code>')
        if meta_bits:
            parts.append(f'<p class="monitor-diag-line">{" · ".join(meta_bits)}</p>')

        detail = latest.get("detail")
        if isinstance(detail, Mapping) and detail:
            dl_items: list[str] = []
            for k, v in detail.items():
                dl_items.append(
                    f"<dt>{_escape(k)}</dt><dd>{_escape(_format_detail_value(v))}</dd>"
                )
            parts.append(f'<dl class="monitor-diag-dl">{"".join(dl_items)}</dl>')

        if not parts:
            parts.append('<p class="monitor-diag-line">暂无附加诊断信息。</p>')
        body = "".join(parts)

    return f'<div class="monitor-diag-body">{body}</div>'
def _render_service_card(
    service: Mapping[str, Any],
    *,
    filter_mode: str = "all",
    can_probe: bool = True,
) -> str:
    key = str(service.get("key") or "").strip()
    name = str(service.get("name") or key or "未命名服务").strip()
    description = str(service.get("description") or "").strip()
    endpoint = str(service.get("endpoint") or "").strip()
    model = str(service.get("model") or "").strip()
    configured = bool(service.get("configured", True))
    supports_deep = bool(service.get("supports_deep", False))

    latest_raw = service.get("latest")
    latest = latest_raw if isinstance(latest_raw, Mapping) else None

    if not configured:
        status = "unconfigured"
        latency_str = "—"
        mode_tag = ""
        checked_at = (
            _format_utc8(
                latest.get("checked_at_utc"),
                latest.get("checked_at_epoch"),
                include_seconds=True,
            )
            if latest is not None
            else "尚未检测"
        )
    elif latest is not None:
        status = _normalize_status(latest.get("status"))
        latency_str = _format_latency(latest.get("latency_ms"))
        mode = _normalize_mode(latest.get("probe_mode"))
        mode_tag = (
            f'<span class="monitor-mode-tag{" monitor-mode-tag--deep" if mode == "deep" else ""}">'
            f"{_escape(_format_mode_label(mode))}</span>"
        )
        checked_at = _format_utc8(
            latest.get("checked_at_utc"),
            latest.get("checked_at_epoch"),
            include_seconds=True,
        )
    else:
        status = "unknown"
        latency_str = "—"
        mode_tag = ""
        checked_at = "尚未检测"

    history_raw = service.get("history")
    history: list[Mapping[str, Any]] = (
        [h for h in history_raw if isinstance(h, Mapping)]
        if isinstance(history_raw, Sequence) and not isinstance(history_raw, (str, bytes))
        else []
    )

    stats_raw = service.get("stats_24h")
    stats = stats_raw if isinstance(stats_raw, Mapping) else {}
    uptime_pct = _safe_float(stats.get("uptime_pct"), None)
    uptime_label = f"24h 探活可用率 {uptime_pct:.1f}%" if uptime_pct is not None else "24h 探活可用率 —"

    min_lat = _safe_int(stats.get("min_latency_ms"), None)
    avg_lat = _safe_int(stats.get("avg_latency_ms"), None)
    max_lat = _safe_int(stats.get("max_latency_ms"), None)
    lat_bits: list[str] = []
    if min_lat is not None and min_lat >= 0:
        lat_bits.append(f"最小 {min_lat:,}")
    if avg_lat is not None and avg_lat >= 0:
        lat_bits.append(f"均值 {avg_lat:,}")
    if max_lat is not None and max_lat >= 0:
        lat_bits.append(f"最大 {max_lat:,}")
    telemetry_stats = f'{" · ".join(lat_bits)} ms' if lat_bits else "暂无延迟统计"

    lat_cls = "monitor-latency" if latency_str != "—" else "monitor-latency monitor-latency--muted"

    meta_parts: list[str] = []
    if endpoint:
        meta_parts.append(
            f'<code class="monitor-endpoint" title="{_escape(endpoint)}">{_escape(endpoint)}</code>'
        )
    if model:
        meta_parts.append(
            f'<span class="monitor-model-badge" title="模型：{_escape(model)}">{_escape(model)}</span>'
        )
    meta_parts.append(f'<span class="monitor-meta-stat">{_escape(uptime_label)}</span>')
    meta_parts.append(f'<time class="monitor-time">{_escape(checked_at)}</time>')

    desc_html = f'<p class="monitor-card-desc">{_escape(description)}</p>' if description else ""

    actions_html = ""
    if can_probe:
        actions = _render_probe_form(key, "light", "探活", filter_mode=filter_mode)
        if supports_deep:
            actions += _render_probe_form(
                key,
                "deep",
                "深度验证",
                title="发送最小真实校验请求验证可用性",
                filter_mode=filter_mode,
            )
        actions_html = f'<div class="monitor-card-actions">{actions}</div>'

    hb_html = render_heartbeat_strip(history, max_bars=36)
    spark_html = render_latency_sparkline_svg(history)
    status_badge = _render_status_badge(status)
    summary = f'{status_badge} {_escape(name)} · {_escape(latency_str)}'
    body = (
        f'<h3 class="monitor-card-name">{_escape(name)}</h3>'
        f'<div class="monitor-card-meta">{status_badge} '
        f'<span class="{lat_cls}">{_escape(latency_str)}</span>{mode_tag}</div>'
        f"{desc_html}"
        f'<div class="monitor-card-meta">{"".join(meta_parts)}</div>'
        '<div class="monitor-telemetry">'
        '<div class="monitor-telemetry-head">'
        "<span>近 36 次探活历史</span>"
        f'<span class="monitor-telemetry-stats">{_escape(telemetry_stats)}</span>'
        "</div>"
        f'<div class="monitor-viz-row">{hb_html}{spark_html}</div>'
        "</div>"
        f"{actions_html}{_render_service_diagnostics(latest)}"
    )
    return (
        f'<article class="monitor-card monitor-card--{_escape(status)}" '
        f'data-service-key="{_escape(key)}">{compact_item(summary, body)}</article>'
    )
def _render_service_groups(
    services: Sequence[Mapping[str, Any]],
    *,
    filter_mode: str = "all",
    can_probe: bool = True,
) -> str:
    grouped: dict[str, list[Mapping[str, Any]]] = {
        "external_api": [],
        "local_runtime": [],
    }
    for svc in services:
        grp = str(svc.get("group") or "").strip()
        if grp in grouped:
            grouped[grp].append(svc)
        else:
            grouped["local_runtime"].append(svc)

    sections: list[str] = []
    for grp_key, title, subtitle in _GROUP_META:
        items = grouped.get(grp_key, [])
        if not items:
            continue
        ok_in_grp = sum(
            1
            for s in items
            if bool(s.get("configured", True))
            and isinstance(s.get("latest"), Mapping)
            and _normalize_status(s["latest"].get("status")) == "ok"
        )
        cards_html = "".join(
            _render_service_card(s, filter_mode=filter_mode, can_probe=can_probe) for s in items
        )
        sections.append(
            f'<section class="panel monitor-section" data-monitor-group="{_escape(grp_key)}">'
            '<div class="panel-head">'
            "<div>"
            f"<h2>{_escape(title)}</h2>"
            f'<p class="monitor-section-sub">{_escape(subtitle)}</p>'
            "</div>"
            f'<span class="period-chip">{ok_in_grp} / {len(items)} 正常</span>'
            "</div>"
            f'<div class="monitor-records">{cards_html}</div>'
            "</section>"
        )
    return "".join(sections)
def _merge_recent_log_rows(
    recent_checks: Sequence[Mapping[str, Any]],
    recent_incidents: Sequence[Mapping[str, Any]],
) -> list[Mapping[str, Any]]:
    merged: list[Mapping[str, Any]] = []
    seen_ids: set[object] = set()

    def _row_identity(row: Mapping[str, Any]) -> object:
        cid = row.get("check_id")
        if cid is not None and str(cid) != "":
            return ("id", cid)
        return (
            "sig",
            str(row.get("service_key") or ""),
            str(row.get("checked_at_utc") or ""),
            str(row.get("status") or ""),
            str(row.get("error_code") or ""),
        )

    for row in recent_checks:
        if not isinstance(row, Mapping):
            continue
        ident = _row_identity(row)
        if ident in seen_ids:
            continue
        seen_ids.add(ident)
        merged.append(row)

    for row in recent_incidents:
        if not isinstance(row, Mapping):
            continue
        ident = _row_identity(row)
        if ident in seen_ids:
            continue
        seen_ids.add(ident)
        merged.append(row)

    return merged
def _render_recent_logs_panel(
    payload: Mapping[str, Any],
    services: Sequence[Mapping[str, Any]],
    *,
    filter_mode: str = "all",
) -> str:
    mode_norm = "abnormal" if str(filter_mode or "").strip().lower() == "abnormal" else "all"

    name_by_key: dict[str, str] = {}
    for svc in services:
        k = str(svc.get("key") or "").strip()
        if k:
            name_by_key[k] = str(svc.get("name") or k).strip()

    checks_raw = payload.get("recent_checks")
    incidents_raw = payload.get("recent_incidents")
    checks_list = (
        [r for r in checks_raw if isinstance(r, Mapping)]
        if isinstance(checks_raw, Sequence) and not isinstance(checks_raw, (str, bytes))
        else []
    )
    incidents_list = (
        [r for r in incidents_raw if isinstance(r, Mapping)]
        if isinstance(incidents_raw, Sequence) and not isinstance(incidents_raw, (str, bytes))
        else []
    )
    rows = _merge_recent_log_rows(checks_list, incidents_list)

    abnormal_count = 0
    row_html_parts: list[str] = []
    for row in rows:
        status = _normalize_status(row.get("status"))
        err_code = str(row.get("error_code") or "").strip()
        is_abnormal = status in ("degraded", "down") or bool(err_code)
        if is_abnormal:
            abnormal_count += 1

        ts_str = _format_utc8(
            row.get("checked_at_utc"),
            row.get("checked_at_epoch"),
            include_seconds=True,
        )
        svc_key = str(row.get("service_key") or "").strip()
        svc_name = name_by_key.get(svc_key, svc_key or "未知服务")
        mode_val = _normalize_mode(row.get("probe_mode"))
        mode_cls = "monitor-mode-tag monitor-mode-tag--deep" if mode_val == "deep" else "monitor-mode-tag"
        lat_str = _format_latency(row.get("latency_ms"))

        status_badge = _render_status_badge(status)
        time_html = f'<time class="monitor-time">{_escape(ts_str)}</time>'
        summary = (
            f'{status_badge} {time_html} · {_escape(svc_name)} · '
            f'{_escape(row.get("summary") or err_code or "—")}'
        )
        body = (
            f'<div class="monitor-card-meta"><span>{time_html} (UTC+8)</span><span>{_escape(svc_name)}</span>'
            f'<span class="{mode_cls}">{_escape(_format_mode_label(mode_val))}</span>'
            f'{status_badge}<span class="monitor-latency">{_escape(lat_str)}</span></div>'
            f'{_render_service_diagnostics(row)}'
        )
        hidden_attr = " hidden" if (mode_norm == "abnormal" and not is_abnormal) else ""
        row_html_parts.append(
            f'<article class="monitor-log-row" data-abnormal="{"1" if is_abnormal else "0"}"{hidden_attr}>'
            f'{compact_item(summary, body)}</article>'
        )

    all_pressed = "true" if mode_norm == "all" else "false"
    abn_pressed = "true" if mode_norm == "abnormal" else "false"
    filter_bar = (
        '<div class="case-filter-toggle" id="monitor-log-filter-bar" role="group" aria-label="探活记录筛选">'
        f'<button type="button" class="triage-filter-btn" data-filter="all" aria-pressed="{all_pressed}">'
        f"全部记录 ({len(rows):,})</button>"
        f'<button type="button" class="triage-filter-btn" data-filter="abnormal" aria-pressed="{abn_pressed}">'
        f"仅看异常 ({abnormal_count:,})</button>"
        "</div>"
    )

    if not rows:
        body_html = (
            '<p class="panel-note monitor-empty">'
            "暂无探活记录，等待后台首轮巡检或点击上方「立即全部探活」。"
            "</p>"
        )
    else:
        empty_filter_hidden = "" if (mode_norm == "abnormal" and abnormal_count == 0) else " hidden"
        body_html = (
            f'<div class="monitor-records">{"".join(row_html_parts)}</div>'
            f'<p id="monitor-log-empty-filter" class="panel-note monitor-empty"{empty_filter_hidden}>'
            '当前筛选条件下暂无异常记录。</p>'
        )

    return (
        '<section class="panel monitor-log-panel">'
        '<div class="panel-head">'
        "<h2>最近探活与异常记录</h2>"
        f'<div class="panel-head-actions">{filter_bar}</div>'
        "</div>"
        f"{body_html}"
        "</section>"
    )
def render_admin_monitor_page(
    payload: Mapping[str, Any],
    *,
    notice: str = "",
    notice_kind: str = "info",
    filter_mode: str = "all",
    can_probe: bool = True,
) -> str:
    """Render the Reading Room SSR HTML body for ``/dashboard/admin/monitor``."""
    data = payload if isinstance(payload, Mapping) else {}
    services_raw = data.get("services")
    services: list[Mapping[str, Any]] = (
        [s for s in services_raw if isinstance(s, Mapping)]
        if isinstance(services_raw, Sequence) and not isinstance(services_raw, (str, bytes))
        else []
    )

    parts = [
        _render_notice(notice, notice_kind),
        _render_hero(data, filter_mode=filter_mode, can_probe=can_probe),
        _render_kpi_strip(data, services),
        _render_service_groups(services, filter_mode=filter_mode, can_probe=can_probe),
        _render_recent_logs_panel(data, services, filter_mode=filter_mode),
    ]
    return f'<div class="monitor-page">{"".join(p for p in parts if p)}</div>'
