from __future__ import annotations

from typing import (
    Any,
    Mapping,
    Sequence,
)
from .dashboard_controls import (
    action_dialog,
    compact_item,
)
from .dashboard_charts_primitives import (
    _ALERT_KIND_DEFAULTS,
    _REPLY_OUTCOMES,
    _SAFE_BADGE_CLASSES,
    _escape,
    _fmt_count,
    _fmt_pct,
    _nonneg_float,
    _nonneg_int,
    _render_stack_bar_html,
    _safe_float,
    _safe_int,
    render_donut,
    render_micro_bar,
    render_sparkline,
    render_stack_hbar_list,
)
from .dashboard_charts_trends import (
    render_daily_trend_chart,
    render_hourly_bar_chart,
)

def _dict(mapping: Mapping[str, Any], key: str) -> Mapping[str, Any]:
    val = mapping.get(key)
    return val if isinstance(val, Mapping) else {}
def _list(mapping: Mapping[str, Any], key: str) -> list[Any]:
    val = mapping.get(key)
    return list(val) if isinstance(val, list) else []
def _extract_hm(value: str) -> str:
    text = value.strip()
    if len(text) >= 16 and text[10] in {" ", "T"} and ":" in text[11:16]:
        return text[11:16]
    if len(text) >= 5 and text[2] == ":":
        return text[:5]
    return text
def _render_alert_rows(alerts: Sequence[Any]) -> str:
    rows: list[str] = []
    for raw in alerts:
        if not isinstance(raw, Mapping):
            continue
        raw_time = str(
            raw.get("time_hm")
            or raw.get("created_hm")
            or raw.get("hm")
            or raw.get("time")
            or raw.get("created_at_utc8")
            or raw.get("created_at")
            or ""
        )
        time_hm = _extract_hm(raw_time) or "--:--"
        iso_dt = str(raw.get("datetime") or raw.get("time_iso") or raw.get("created_at_utc8") or raw.get("created_at") or "").strip()

        kind = str(raw.get("kind") or raw.get("type") or "").strip().lower()
        default_label, default_cls = _ALERT_KIND_DEFAULTS.get(kind, ("异常", "muted"))
        badge_label = str(raw.get("badge") or raw.get("label") or default_label)

        raw_cls = str(raw.get("badge_class") or raw.get("level") or raw.get("severity") or default_cls).strip().lower()
        if raw_cls in {"error", "high", "critical", "rust"}:
            badge_cls = "urgent"
        elif raw_cls in {"warn", "warning", "medium"}:
            badge_cls = "ochre"
        elif raw_cls in _SAFE_BADGE_CLASSES:
            badge_cls = raw_cls
        else:
            badge_cls = default_cls

        text = _escape(str(raw.get("text") or raw.get("summary") or raw.get("message") or raw.get("detail") or ""))
        badge = f'<span class="badge {badge_cls}">{_escape(badge_label)}</span>'
        timestamp = f' datetime="{_escape(iso_dt)}"' if iso_dt else ""
        summary = f"<time{timestamp}>{_escape(time_hm)}</time> {badge} {text}"
        body = f'<p class="alert-text">{text}</p>'
        if iso_dt:
            body += f'<p class="case-meta"><time{timestamp}>{_escape(iso_dt)}</time></p>'
        rows.append(f"<li>{compact_item(summary, body)}</li>")
    if not rows:
        return '<p class="panel-note">暂无记录</p>'
    return f'<ol class="alert-list">{"".join(rows)}</ol>'
_TRIAGE_FEEDBACK_OPTIONS = (
    ("tier1_preset", "应走 T1 预设直返"),
    ("tier2_rag", "应走 T2 语料检索"),
    ("staff_action", "应转人工待办"),
    ("feedback", "应入意见反馈"),
    ("vague_complaint", "应走模糊抱怨"),
    ("greeting", "应走问候直返"),
    ("unknown", "应走超范围引导"),
    ("corpus_gap", "0. 语料覆盖缺口"),
    ("false_alarm", "误触发兜底/紧急"),
    ("ok", "判定正确（留存样本）"),
)
_TRIAGE_FEEDBACK_LABELS = dict(_TRIAGE_FEEDBACK_OPTIONS)
_DECISION_ROUTE_LABELS = {
    "public_qa": "公开咨询",
    "clarify": "需澄清",
    "staff_action": "人工跟进",
    "staff": "人工跟进",
    "emergency": "紧急上报",
    "feedback": "意见反馈",
    "greeting": "读者问候",
    "vague_complaint": "模糊抱怨",
    "unknown": "超范围",
    "skipped": "未调用",
}
def _localize_stage(stage_label: str, stage_path: str, severity: str) -> tuple[str, str]:
    """Never leak a raw stage code as the chip label; bucket unmapped codes into the 问答分流路径 terms."""
    if stage_label and not all(ch.isascii() and (ch.isalnum() or ch == "_") for ch in stage_label):
        return stage_label, severity
    code = (stage_path or stage_label).strip().lower()
    if not code:
        return "未知路径", severity
    if "emergency" in code:
        return "决策紧急上报", "urgent"
    if "fallback" in code or "staff" in code:
        return "馆员兜底", "ochre"
    if "clarify" in code:
        return "单次澄清", "ochre"
    if "alias" in code:
        return "Tier 1 精确别名", "good"
    if code.startswith("tier1") or "preset" in code:
        return "Tier 1 预设", "good"
    if code.startswith("tier2"):
        return "Tier 2 检索", "good"
    return "其他处理", "muted"
def _triage_icon(path: str) -> str:
    return (
        '<svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" '
        'stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
        f'<path d="{path}"/></svg>'
    )
def render_triage_audit_panel(
    recent_triage_runs: Sequence[Mapping[str, Any]],
    *,
    learned_targets: Sequence[tuple[str, str]] = (),
) -> str:
    """Render compact triage runs with expandable diagnostics and correction actions."""
    rows_clean = [row for row in recent_triage_runs if isinstance(row, Mapping)]
    if not rows_clean:
        header = (
            '<div class="panel-head">'
            '<h2 id="triage-audit-title">最近分诊路由审计</h2>'
            '<div class="panel-head-actions">'
            '<span class="period-chip">最近 0 次 · 点击行展开诊断</span>'
            "</div>"
            "</div>"
        )
        return (
            '<section class="panel panel--span-12" aria-labelledby="triage-audit-title">'
            f'{header}<p class="panel-note">暂无分诊记录。</p>'
            "</section>"
        )

    items: list[str] = []
    abnormal_count = 0
    for row in rows_clean:
        run_id = _safe_int(row.get("run_id", 0))
        time_utc8 = str(row.get("time_utc8") or "--:--")
        stage_label = str(row.get("stage_label") or row.get("stage_path") or "未知路径")
        stage_path = str(row.get("stage_path") or "")
        severity = str(row.get("severity") or "muted").strip().lower()
        if severity not in ("good", "ochre", "urgent", "muted"):
            severity = "muted"
        stage_label, severity = _localize_stage(stage_label, stage_path, severity)
        is_abnormal = severity in ("urgent", "ochre") or "fallback" in stage_path.lower()
        if is_abnormal:
            abnormal_count += 1

        preset_id = str(row.get("preset_id") or "").strip()
        decision_preset_id = str(row.get("decision_preset_id") or "").strip()
        section_title = str(row.get("section_title") or "").strip()
        source_url = str(row.get("source_url") or "").strip()
        decision_route = str(row.get("decision_route") or "").strip()
        reader_text = str(row.get("reader_text") or "").strip()
        reply_preview = str(row.get("reply_preview") or "").strip()
        clarified = bool(row.get("clarified_already"))

        meta_parts: list[str] = []
        if reader_text:
            flat_q = " ".join(reader_text.split())
            meta_parts.append(flat_q[:46] + ("…" if len(flat_q) > 46 else ""))
        if preset_id:
            meta_parts.append(f"预设 {preset_id}")
        if section_title:
            meta_parts.append(f"出处「{section_title}」")
        if clarified:
            meta_parts.append("澄清后续判")
        if not meta_parts and stage_path:
            meta_parts.append(stage_path)

        decision_label = _DECISION_ROUTE_LABELS.get(decision_route.lower(), decision_route)
        conf = _safe_float(row.get("decision_confidence"), default=-1)
        if conf >= 0:
            decision_label = f"{decision_label} · {conf:.2f}"

        dur_ms = row.get("decision_duration_ms")
        dur_text = "—"
        if dur_ms is not None:
            try:
                dur_text = f"{int(dur_ms)}ms"
            except (TypeError, ValueError):
                dur_text = "—"

        case_id = row.get("staff_case_id")
        has_case = case_id is not None and _safe_int(case_id) > 0
        case_html = f'<span class="badge ochre">工单 #{int(case_id)}</span>' if has_case else ""

        source_seq = _safe_int(row.get("source_seq"), 0)
        fb_record_id = row.get("feedback_id")
        has_fb_record = fb_record_id is not None and _safe_int(fb_record_id) > 0
        fb_record_badge = (
            f'<span class="badge good">已入反馈 #{int(fb_record_id)}</span>' if has_fb_record else ""
        )

        fb = row.get("audit_feedback") if isinstance(row.get("audit_feedback"), Mapping) else None
        fb_route = str(fb.get("expected_route") or "").strip() if fb else ""
        fb_note = str(fb.get("note") or "").strip() if fb else ""
        fb_label = _escape(_TRIAGE_FEEDBACK_LABELS.get(fb_route, fb_route))
        fb_badge = f'<span class="badge good" title="已标注纠偏：{fb_label}">已标注</span>' if fb_route else ""

        diag_facts = [
            f"<span>分诊 #{run_id}</span>",
            f"<span>时间：{_escape(time_utc8)}</span>",
            f"<span>分诊路径：{_escape(stage_label)} <code>{_escape(stage_path or '—')}</code></span>",
        ]
        if decision_route:
            diag_facts.append(f"<span>决策路由：{_escape(decision_label)} <code>{_escape(decision_route)}</code></span>")
        if dur_text != "—":
            diag_facts.append(f"<span>耗时：{dur_text}</span>")
        if case_html:
            diag_facts.append(case_html)
        if decision_preset_id:
            diag_facts.append(f"<span>模型建议预设：<code>{_escape(decision_preset_id)}</code></span>")
        if preset_id:
            diag_facts.append(f"<span>实际命中预设：<code>{_escape(preset_id)}</code></span>")
        if section_title:
            diag_facts.append(f"<span>命中章节：{_escape(section_title)}</span>")
        if source_url:
            diag_facts.append(f"<span>文档来源：<code>{_escape(source_url)}</code></span>")
        if has_fb_record:
            diag_facts.append(f"<span>反馈看板：<code>#{int(fb_record_id)}</code></span>")
        if clarified:
            diag_facts.append("<span>状态：已使用过澄清额度</span>")
        if fb_route:
            diag_facts.append(f"<span>已标注纠偏：{fb_label}</span>")
        if fb_note:
            diag_facts.append(f"<span>纠偏备注：{_escape(fb_note)}</span>")

        opt_html = []
        for val, lbl in _TRIAGE_FEEDBACK_OPTIONS:
            sel = " selected" if val == fb_route else ""
            opt_html.append(f'<option value="{_escape(val)}"{sel}>{_escape(lbl)}</option>')

        to_feedback_btn = (
            action_dialog(
                f"triage-{run_id}-to-feedback", "转入意见反馈",
                f'<form method="post" action="/dashboard/admin/triage/{run_id}/to-feedback">'
                '<button class="button button--xs" type="submit">确认转入意见反馈</button></form>',
                title=f"分诊 #{run_id} · 转入意见反馈",
                icon_svg=_triage_icon("M4 4h16v13H9l-5 4z M8 9h8 M8 13h5"),
            )
            if reader_text and not has_fb_record
            else ""
        )
        to_staff_btn = (
            action_dialog(
                f"triage-{run_id}-to-staff", "补建人工工单",
                f'<form method="post" action="/dashboard/admin/triage/{run_id}/to-staff">'
                '<button class="button button--xs" type="submit">确认补建人工工单</button></form>',
                title=f"分诊 #{run_id} · 补建人工工单",
                icon_svg=_triage_icon("M15 8a5 5 0 1 1-10 0 5 5 0 0 1 10 0 M2 21a8 7 0 0 1 12-6 M18 14v7 M14.5 17.5h7"),
            )
            if reader_text and not has_case
            else ""
        )
        inbox_link = (
            f'<a class="button button--quiet" href="/dashboard/librarian?view=inbox#inbox-{source_seq}" '
            'aria-label="前往私信回复" title="前往私信回复">'
            + _triage_icon("M10 5l-7 7 7 7v-4c6 0 9 1 11 5 0-8-4-11-11-11z") + '</a>'
            if source_seq > 0
            else ""
        )
        draft_btn = (
            action_dialog(
                f"triage-{run_id}-draft-preset", "沉淀为 1. 标准模板草稿",
                f'<form method="post" action="/dashboard/admin/triage/{run_id}/draft-preset" '
                'data-pending-immediate="1" data-pending-title="正在调用 AI 生成模板草稿" '
                'data-pending-desc="正在分析分诊记录并自动提炼 1.* 标准模板草稿，通常需要数秒，请稍候…">'
                '<button class="button button--xs" type="submit">确认生成草稿</button></form>',
                title=f"分诊 #{run_id} · 沉淀为 1. 标准模板草稿",
                icon_svg=_triage_icon("M14 2H5v20h14V7z M14 2v6h5 M9 12h6 M9 16h4"),
            )
            if reader_text
            else ""
        )
        case_link = (
            '<a class="button button--quiet" href="/dashboard/librarian?view=cases" '
            'aria-label="前往工单队列" title="前往工单队列">'
            + _triage_icon("M9 6h12 M9 12h12 M9 18h12 M3 6h1 M3 12h1 M3 18h1") + '</a>'
            if has_case
            else ""
        )
        learn_button = ""
        if reader_text and learned_targets:
            target_opts = "".join(
                f'<option value="{_escape(tk)}">{_escape(tl)}</option>'
                for tk, tl in learned_targets
            )
            prefill_phrase = " ".join(reader_text.split())[:32]
            learn_button = action_dialog(
                f"triage-{run_id}-learn-rule", "沉淀为快捷触发词",
                f'<form method="post" action="/dashboard/admin/triage/{run_id}/learn-rule">'
                '<label>触发词原文 '
                f'<input class="form-control" type="text" name="pattern" value="{_escape(prefill_phrase)}" '
                'maxlength="40" required placeholder="输入 2–18 字精确整句"></label>'
                '<label>目标模板或路由 '
                f'<select class="form-control" name="target">{target_opts}</select></label>'
                '<p class="panel-note">限 2–18 字精确整句（过安全护栏后立即热生效）；长句/口语建议请通过评测集回归优化。</p>'
                '<button class="button button--xs" type="submit">确认沉淀</button></form>',
                title=f"分诊 #{run_id} · 沉淀为快捷触发词",
                icon_svg=_triage_icon("M3 3h9l10 10-9 9L3 12z M9 8a1 1 0 1 1-2 0 1 1 0 0 1 2 0"),
            )

        correction_button = action_dialog(
            f"triage-{run_id}-feedback", "纠偏标注",
            f'<form method="post" action="/dashboard/admin/triage/{run_id}/feedback">'
            '<label>期望路由 <select class="form-control" name="expected_route">'
            f'{"".join(opt_html)}</select></label>'
            '<label>备注（选填） '
            f'<input class="form-control" type="text" name="note" value="{_escape(fb_note)}" maxlength="500" '
            'placeholder="备注误判原因或期望改法（选填，入离线评测集）"></label>'
            '<button class="button button--xs" type="submit">保存纠偏标注</button></form>',
            title=f"分诊 #{run_id} · 纠偏标注",
            icon_svg=_triage_icon("M4 16L17 3l4 4L8 20l-5 1z M14 6l4 4 M13 21h8"),
        )

        detail_body = (
            '<div class="triage-detail-body">'
            '<div class="triage-detail-grid">'
            '<div class="triage-detail-block">'
            '<span class="triage-detail-label">读者原话</span>'
            f'<p class="triage-detail-text">{_escape(reader_text or "（无合并消息记录）")}</p>'
            "</div>"
            '<div class="triage-detail-block">'
            '<span class="triage-detail-label">系统实际回复</span>'
            f'<p class="triage-detail-text">{_escape(reply_preview or "（无回复预览）")}</p>'
            "</div>"
            "</div>"
            f'<div class="triage-detail-facts">{"".join(diag_facts)}</div>'
            "</div>"
        )

        summary = (
            f'<time>{_escape(time_utc8)}</time> '
            f'<span class="badge {severity}">{_escape(stage_label)}</span> '
            f'{fb_badge}{fb_record_badge} #{run_id} · {_escape(" · ".join(meta_parts))}'
        )
        items.append(
            f'<li class="triage-item" data-abnormal="{"1" if is_abnormal else "0"}">'
            f'<div class="triage-quick-links" role="group" aria-label="分诊 #{run_id} 操作">'
            f"{correction_button}{to_feedback_btn}{to_staff_btn}{inbox_link}{draft_btn}{case_link}{learn_button}"
            f'</div>{compact_item(summary, detail_body)}</li>'
        )

    filter_bar = (
        '<div class="case-filter-toggle" id="triage-filter-bar" role="group" aria-label="分诊记录筛选">'
        '<button type="button" class="triage-filter-btn" data-filter="all" aria-pressed="true">'
        f"全部 ({_fmt_count(len(rows_clean))})</button>"
        '<button type="button" class="triage-filter-btn" data-filter="abnormal" aria-pressed="false">'
        f"仅看兜底与异常 ({_fmt_count(abnormal_count)})</button>"
        "</div>"
    )
    header = (
        '<div class="panel-head">'
        '<h2 id="triage-audit-title">最近分诊路由审计</h2>'
        '<div class="panel-head-actions">'
        f"{filter_bar}"
        f'<span class="period-chip">最近 {_fmt_count(len(rows_clean))} 次 · 点击行展开诊断</span>'
        "</div>"
        "</div>"
    )
    return (
        '<section class="panel panel--span-12" aria-labelledby="triage-audit-title">'
        f'{header}<ol class="triage-list">{"".join(items)}</ol>'
        "</section>"
    )
def render_admin_overview(
    analytics: dict[str, Any],
    *,
    reply_mode_text: str,
    learned_targets: Sequence[tuple[str, str]] = (),
) -> str:
    """Render the Admin KPI strip, reply mode banner, and 6-panel chart grid.

    Returns a pure HTML fragment (no ``<html>``/``<body>`` wrapper) so
    ``dashboard.py`` can compose it with the page frame and allowlist panel.
    """
    data: Mapping[str, Any] = analytics if isinstance(analytics, Mapping) else {}

    daily_inbound = _list(data, "daily_inbound")
    hourly_inbound = _list(data, "hourly_inbound_today")
    inbound_7d_total = _nonneg_int(data.get("inbound_7d_total", 0))
    inbound_7d_avg = _nonneg_float(data.get("inbound_7d_avg", 0.0))
    inbound_today_total = _nonneg_int(data.get("inbound_today_total", 0))
    inbound_all_total = _nonneg_int(data.get("inbound_all_total", 0))
    consultations_7d_total = _nonneg_int(data.get("consultations_7d_total", 0))
    consultations_today_total = _nonneg_int(data.get("consultations_today_total", 0))

    replies_today = _dict(data, "replies_today")
    today_counts = {key: _nonneg_int(replies_today.get(key, 0)) for key, _, _ in _REPLY_OUTCOMES}
    today_total = _nonneg_int(replies_today.get("total", sum(today_counts.values())))

    filter_7d = _dict(data, "filter_7d")
    f_question = _nonneg_int(filter_7d.get("question", 0))
    f_feedback = _nonneg_int(filter_7d.get("feedback", 0))
    f_greeting = _nonneg_int(filter_7d.get("greeting", 0))
    f_invalid = _nonneg_int(filter_7d.get("invalid", 0))
    f_unsupported = _nonneg_int(filter_7d.get("unsupported", 0))
    f_emergency = _nonneg_int(filter_7d.get("emergency", 0))
    f_gray = _nonneg_int(filter_7d.get("gray_enroll", 0))
    f_human = _nonneg_int(filter_7d.get("human_request", 0))
    f_sum = f_question + f_feedback + f_greeting + f_invalid + f_unsupported + f_emergency + f_human
    f_total = _nonneg_int(filter_7d.get("total_non_gray", f_sum))
    if f_total == 0 and f_sum > 0:
        f_total = f_sum

    routing_7d = _dict(data, "routing_7d")
    r_tier2 = _nonneg_int(routing_7d.get("tier2_rag", 0))
    r_tier1 = _nonneg_int(routing_7d.get("tier1_preset", 0))
    r_clarify = _nonneg_int(routing_7d.get("clarify", 0))
    r_auto_template = _nonneg_int(routing_7d.get("auto_template", 0))
    r_fallback = _nonneg_int(routing_7d.get("staff_fallback", 0))
    r_other = _nonneg_int(routing_7d.get("other", 0))
    r_sum = r_tier2 + r_tier1 + r_clarify + r_auto_template + r_fallback + r_other
    r_total = _nonneg_int(routing_7d.get("total", r_sum))
    if r_total == 0 and r_sum > 0:
        r_total = r_sum
    if "auto_rate_pct" in routing_7d:
        auto_rate_pct = min(100.0, _nonneg_float(routing_7d.get("auto_rate_pct", 0.0)))
    elif r_total > 0:
        auto_rate_pct = min(100.0, ((r_sum - r_fallback) / r_total) * 100.0)
    else:
        auto_rate_pct = 0.0

    batches = _dict(data, "batches")
    b_open = _nonneg_int(batches.get("open", 0))
    b_processing = _nonneg_int(batches.get("processing", 0))
    b_queued = _nonneg_int(batches.get("queued", 0))
    b_active = _nonneg_int(batches.get("active_total", b_open + b_processing + b_queued))

    open_cases = _dict(data, "open_cases")
    c_emergency = _nonneg_int(open_cases.get("emergency", 0))
    c_todo = _nonneg_int(open_cases.get("staff_todo", 0))
    c_total = _nonneg_int(open_cases.get("total", c_emergency + c_todo))

    recent_alerts = _list(data, "recent_alerts")
    recent_triage_runs = _list(data, "recent_triage_runs")
    menu_events_7d = _nonneg_int(data.get("menu_events_7d", 0))
    snapshot_hm = _extract_hm(str(data.get("snapshot_at_utc8", ""))) or "实时"

    # KPI 1: 7-day inbound + sparkline
    spark_values = [
        _nonneg_int(row.get("count", 0)) for row in daily_inbound if isinstance(row, Mapping)
    ]
    kpi1_delta = f"今日 {_fmt_count(inbound_today_total)}"
    kpi1_html = (
        '<article class="metric">'
        '<div class="metric-top">'
        '<h2 class="metric-label">近 7 日原始消息</h2>'
        f'<span class="metric-delta">{kpi1_delta}</span>'
        "</div>"
        '<div class="metric-mid">'
        f'<p class="metric-value">{_fmt_count(inbound_7d_total)}<span class="metric-unit">条</span></p>'
        f"{render_sparkline(spark_values)}"
        "</div>"
        f'<p class="metric-note"><span>日均 {inbound_7d_avg:.1f} 条</span> <span>累计 {_fmt_count(inbound_all_total)} 条</span>'
        f'<span>留存咨询 {_fmt_count(consultations_7d_total)} 次（今日 {_fmt_count(consultations_today_total)} 次）</span></p>'
        "</article>"
    )

    # KPI 2: Today reply records + micro-bar
    today_bar = render_micro_bar([(f"c-{color}", today_counts[key]) for key, _, color in _REPLY_OUTCOMES])
    kpi2_html = (
        '<article class="metric">'
        '<div class="metric-top">'
        '<h2 class="metric-label">今日回复记录</h2>'
        f'<span class="metric-delta">实发 {_fmt_count(today_counts["sent"])} 条</span>'
        "</div>"
        '<div class="metric-mid">'
        f'<p class="metric-value">{_fmt_count(today_total)}<span class="metric-unit">条</span></p>'
        "</div>"
        f"{today_bar}"
        f'<p class="metric-note"><span>失败 {_fmt_count(today_counts["failed"])}</span> '
        f'<span>未确认 {_fmt_count(today_counts["unknown"])}</span></p>'
        "</article>"
    )

    # KPI 3: Active batches + micro-bar + auto rate
    kpi3_delta = f"自动 {auto_rate_pct:.1f}%" if r_total > 0 else "暂无问答"
    kpi3_html = (
        '<article class="metric">'
        '<div class="metric-top">'
        '<h2 class="metric-label">未结批次</h2>'
        f'<span class="metric-delta">{kpi3_delta}</span>'
        "</div>"
        '<div class="metric-mid">'
        f'<p class="metric-value">{_fmt_count(b_active)}<span class="metric-unit">批</span></p>'
        "</div>"
        f'{render_micro_bar([("c-teal", b_open), ("c-green", b_processing), ("c-ochre", b_queued)])}'
        f'<p class="metric-note"><span>待处理 {_fmt_count(b_open)}</span> <span>处理中 {_fmt_count(b_processing)}</span> <span>已排队 {_fmt_count(b_queued)}</span></p>'
        "</article>"
    )

    # KPI 4: Open cases + micro-bar + emergency warn badge
    if c_emergency > 0:
        kpi4_delta_html = f'<span class="metric-delta metric-delta--warn">含 {_fmt_count(c_emergency)} 紧急</span>'
    else:
        kpi4_delta_html = '<span class="metric-delta">无紧急</span>'
    kpi4_html = (
        '<article class="metric">'
        '<div class="metric-top">'
        '<h2 class="metric-label">未结待办</h2>'
        f"{kpi4_delta_html}"
        "</div>"
        '<div class="metric-mid">'
        f'<p class="metric-value">{_fmt_count(c_total)}<span class="metric-unit">项</span></p>'
        "</div>"
        f'{render_micro_bar([("c-rust", c_emergency), ("c-ink", c_todo)])}'
        f'<p class="metric-note"><span>普通待办 {_fmt_count(c_todo)}</span> <span>紧急事件 {_fmt_count(c_emergency)}</span></p>'
        "</article>"
    )

    metric_strip = f'<section class="metric-strip" aria-label="关键指标">{kpi1_html}{kpi2_html}{kpi3_html}{kpi4_html}</section>'
    status_banner = (
        f'<p class="status-note" role="status">{_escape(reply_mode_text)}</p>'
        if reply_mode_text
        else ""
    )

    # Row 1 Panel 1: 7-day trend
    panel_trend = (
        '<section class="panel panel--span-5 panel--trend-wide" aria-labelledby="traffic-title">'
        '<div class="panel-head">'
        '<h2 id="traffic-title">近 7 日入站趋势</h2>'
        f'<span class="period-chip">合计 {_fmt_count(inbound_7d_total)} 条 · 均 {inbound_7d_avg:.1f}/日</span>'
        "</div>"
        f"{render_daily_trend_chart(daily_inbound, avg=inbound_7d_avg)}"
        '<p class="panel-footnote">趋势按原始消息计数；留存咨询按批次计一次，未合批消息各计一次。</p>'
        "</section>"
    )

    # Row 1 Panel 2: Today hourly inbound
    hourly_clean = [row for row in hourly_inbound if isinstance(row, Mapping)]
    hourly_sum = sum(_nonneg_int(row.get("count", 0)) for row in hourly_clean)
    if hourly_clean:
        first_lbl = str(hourly_clean[0].get("label", "")) or f"{_safe_int(hourly_clean[0].get('hour', 0)):02d}"
        last_lbl = str(hourly_clean[-1].get("label", "")) or f"{_safe_int(hourly_clean[-1].get('hour', 0)):02d}"
        hourly_chip = f"{_escape(first_lbl)}–{_escape(last_lbl)}h · {_fmt_count(hourly_sum)} 条"
    else:
        hourly_chip = f"今日 · {_fmt_count(hourly_sum)} 条"
    panel_hourly = (
        '<section class="panel panel--span-4" aria-labelledby="hourly-title">'
        '<div class="panel-head">'
        '<h2 id="hourly-title">今日分时原始消息</h2>'
        f'<span class="period-chip">{hourly_chip}</span>'
        "</div>"
        f"{render_hourly_bar_chart(hourly_inbound)}"
        "</section>"
    )

    # Row 1 Panel 3: Reply outcomes donut (today, or all-time when today is empty)
    if today_total > 0:
        outcome_title = "今日回复结果"
        outcome_chip = f"{_fmt_count(today_total)} 条"
        outcome_counts, outcome_total = today_counts, today_total
        d_sub, d_scope = "今日回复", "今日"
    else:
        outcome_title = "回复结果"
        outcome_chip = "累计"
        replies_all = _dict(data, "replies_all")
        outcome_counts = {key: _nonneg_int(replies_all.get(key, 0)) for key, _, _ in _REPLY_OUTCOMES}
        outcome_total = _nonneg_int(replies_all.get("total", sum(outcome_counts.values())))
        d_sub, d_scope = ("累计回复" if outcome_total > 0 else "暂无记录"), "累计"

    donut_aria = f"{d_scope}{_fmt_count(outcome_total)}条回复记录：" + "，".join(
        f"{label}{_fmt_count(outcome_counts[key])}条" for key, label, _ in _REPLY_OUTCOMES
    )
    reply_donut = render_donut(
        [(label, f"c-{color}", f"var(--{color})", outcome_counts[key]) for key, label, color in _REPLY_OUTCOMES],
        center_num=_fmt_count(outcome_total),
        center_sub=d_sub,
        aria_label=donut_aria,
        stack=True,
    )
    confirmed = outcome_counts["sent"] + outcome_counts["failed"]
    outcome_rates = (
        f'发送成功率 {_fmt_pct(outcome_counts["sent"], confirmed)} · '
        f'失败率 {_fmt_pct(outcome_counts["failed"], confirmed)}（仅计已确认结果）'
        if confirmed else "暂无已确认的发送结果"
    )
    panel_outcomes = (
        '<section class="panel panel--span-3" aria-labelledby="outcomes-title">'
        '<div class="panel-head">'
        f'<h2 id="outcomes-title">{outcome_title}</h2>'
        f'<span class="period-chip">{outcome_chip}</span>'
        "</div>"
        f"{reply_donut}"
        f'<p class="panel-footnote">{outcome_rates}</p>'
        "</section>"
    )

    # Row 2 Panel 4: Filter categories
    filter_items = [
        ("问答", "c-green", f_question),
        ("意见反馈", "c-teal", f_feedback),
        ("问候", "c-teal", f_greeting),
        ("无效输入", "c-slate", f_invalid),
        ("不支持", "c-muted", f_unsupported),
        ("紧急情况", "c-rust", f_emergency),
        ("人工请求", "c-ochre", f_human),
    ]
    filter_aria = (
        f"近7日原始消息分类：问答{_fmt_count(f_question)}条，意见反馈{_fmt_count(f_feedback)}条，"
        f"问候{_fmt_count(f_greeting)}条，无效输入{_fmt_count(f_invalid)}条，"
        f"不支持{_fmt_count(f_unsupported)}条，紧急情况{_fmt_count(f_emergency)}条，人工请求{_fmt_count(f_human)}条"
    )
    filter_notes: list[str] = [
        f"不含灰度口令入组（{_fmt_count(f_gray)} 条）" if f_gray > 0 else "不含灰度口令入组"
    ]
    if menu_events_7d > 0:
        filter_notes.append(f"已剔除菜单/事件推送 {_fmt_count(menu_events_7d)} 条")
    gray_note = " · ".join(filter_notes)
    panel_categories = (
        '<section class="panel panel--span-4" aria-labelledby="categories-title">'
        '<div class="panel-head">'
        '<h2 id="categories-title">原始消息分类分布</h2>'
        f'<span class="period-chip">7 日 · {_fmt_count(f_total)} 条</span>'
        "</div>"
        f"{render_stack_hbar_list(filter_items, denominator=f_total, wide_label=False, show_stack_bar=True, aria_label=filter_aria)}"
        f'<p class="panel-footnote">{gray_note}</p>'
        "</section>"
    )

    # Row 2 Panel 5: Routing breakdown
    routing_items = [
        ("Tier 2 检索", "c-teal", r_tier2),
        ("Tier 1 预设", "c-green", r_tier1),
        ("单次澄清", "c-ochre", r_clarify),
    ]
    if r_auto_template > 0:
        routing_items.append(("超范围模板", "c-ink", r_auto_template))
    routing_items.append(("馆员兜底", "c-rust", r_fallback))
    if r_other > 0:
        routing_items.append(("其他处理", "c-slate", r_other))
    routing_badge = (
        f'<span class="badge good">自动 {auto_rate_pct:.1f}%</span>'
        if r_total > 0
        else '<span class="badge muted">暂无问答</span>'
    )
    routing_aria = f"近7日{_fmt_count(r_total)}条问答分流记录：" + "，".join(
        f"{label.replace(' ', '')}{_fmt_count(count)}条" for label, _, count in routing_items
    )
    panel_routing = (
        '<section class="panel panel--span-4" aria-labelledby="routing-title">'
        '<div class="panel-head">'
        '<h2 id="routing-title">问答分流路径</h2>'
        f"{routing_badge}"
        "</div>"
        f"{render_stack_hbar_list(routing_items, denominator=r_total, wide_label=True, show_stack_bar=True, aria_label=routing_aria)}"
        f'<p class="panel-footnote">统计口径：近 7 日共 {_fmt_count(r_total)} 条分流记录</p>'
        "</section>"
    )

    # Row 2 Panel 6: Queue & Alerts
    urgent_strong_cls = ' class="urgent-num"' if c_emergency > 0 else ""
    panel_operations = (
        '<section class="panel panel--span-4" aria-labelledby="operations-title">'
        '<div class="panel-head">'
        '<h2 id="operations-title">队列与异常</h2>'
        f'<span class="period-chip">{_escape(snapshot_hm)} 快照</span>'
        "</div>"
        '<div class="mini-section">'
        '<div class="mini-head"><span>未结问答批次</span>'
        f'<span>共 {_fmt_count(b_active)} 批</span></div>'
        f'{_render_stack_bar_html([("c-teal", b_open), ("c-green", b_processing), ("c-ochre", b_queued)])}'
        '<div class="inline-kv">'
        f'<span>待处理<strong>{_fmt_count(b_open)}</strong></span>'
        f'<span>处理中<strong>{_fmt_count(b_processing)}</strong></span>'
        f'<span>已排队<strong>{_fmt_count(b_queued)}</strong></span>'
        "</div></div>"
        '<div class="mini-section">'
        '<div class="mini-head"><span>未结馆员待办</span>'
        f'<span>共 {_fmt_count(c_total)} 项</span></div>'
        f'{_render_stack_bar_html([("c-rust", c_emergency), ("c-ink", c_todo)])}'
        '<div class="inline-kv">'
        f'<span>普通待办<strong>{_fmt_count(c_todo)}</strong></span>'
        f'<span>紧急事件<strong{urgent_strong_cls}>{_fmt_count(c_emergency)}</strong></span>'
        "</div></div>"
        '<div class="mini-section">'
        '<div class="mini-head"><span>最近异常</span>'
        f'<span>{_fmt_count(len(recent_alerts))} 条</span></div>'
        f"{_render_alert_rows(recent_alerts)}"
        "</div></section>"
    )

    panel_triage = render_triage_audit_panel(recent_triage_runs, learned_targets=learned_targets)
    grid = (
        '<div class="dashboard-grid dashboard-grid--admin" aria-label="运营图表">'
        f"{panel_trend}{panel_hourly}{panel_outcomes}"
        f"{panel_categories}{panel_routing}{panel_operations}"
        f"{panel_triage}"
        "</div>"
    )
    return f'<div class="overview-summary">{metric_strip}{status_banner}</div>{grid}'
