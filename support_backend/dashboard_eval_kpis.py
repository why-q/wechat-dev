from __future__ import annotations

from collections.abc import Mapping
from typing import Any
from .dashboard_eval_constants import (
    _LAYER_LABELS,
)
from .dashboard_eval_reports import (
    _esc,
)

def _gate_badge_html(gate_state: str) -> str:
    if gate_state == "PASS":
        return '<span class="badge good">PASS</span>'
    if gate_state == "INCOMPLETE":
        return '<span class="badge ochre">INCOMPLETE</span>'
    if gate_state == "FAIL":
        return '<span class="badge urgent">FAIL</span>'
    return '<span class="badge muted">暂无报告</span>'
def _status_badge_html(status: str) -> str:
    s = (status or "").strip().lower()
    if s == "pass":
        return '<span class="badge good">PASS</span>'
    if s == "infra_error":
        return '<span class="badge ochre">INFRA</span>'
    return '<span class="badge urgent">FAIL</span>'
def _render_kpi_strip(summary: Mapping[str, Any]) -> str:
    has_report = bool(summary["has_report"])
    gate_state = str(summary["gate_state"])
    layer = str(summary["layer"])
    total = int(summary["total"])
    passed = int(summary["passed"])
    infra_errors = int(summary["infra_errors"])

    # Card 1: Overall pass rate & gate status
    overall_pct = summary["overall_pct"]
    overall_str = f"{overall_pct:.1f}%" if overall_pct is not None else "—"
    gate_card_cls = "metric"
    if gate_state == "PASS":
        gate_card_cls = "metric eval-kpi-card--good"
    elif gate_state == "INCOMPLETE":
        gate_card_cls = "metric eval-kpi-card--warn"
    elif gate_state == "FAIL":
        gate_card_cls = "metric eval-kpi-card--danger"
    overall_bar_w = max(0.0, min(100.0, overall_pct or 0.0))
    overall_bar_cls = "c-green" if gate_state == "PASS" else ("c-ochre" if gate_state == "INCOMPLETE" else "c-rust")
    if has_report and layer == "deterministic":
        val_err_cnt = len(summary["validation_errors"])
        val_err_note = f" · 校验错误 {val_err_cnt}" if val_err_cnt > 0 else ""
        overall_note = (
            f"Filter {summary['filter_passed']}/{summary['filter_checked']} · "
            f"别名 {summary['alias_passed']}/{summary['alias_checked']}{val_err_note}"
        )
    elif has_report:
        overall_note = f"{passed} / {total} 题通过 · {_LAYER_LABELS.get(layer, layer)}"
    else:
        overall_note = "选择分层与题集后点击「开始运行评测」"

    card_1 = (
        f'<article class="{gate_card_cls}">'
        '<div class="metric-top">'
        '<h3 class="metric-label">总通过率与门控</h3>'
        f"{_gate_badge_html(gate_state)}"
        "</div>"
        '<div class="metric-mid">'
        f'<p class="metric-value">{_esc(overall_str)}</p>'
        "</div>"
        f'<div class="micro-bar" aria-hidden="true"><span class="{overall_bar_cls}" style="--w: {overall_bar_w:.1f}%"></span></div>'
        f'<p class="metric-note">{_esc(overall_note)}</p>'
        "</article>"
    )

    # Card 2: Answerable pass rate (>=80% gate)
    if layer == "retrieval" and summary["hit_at_4"] is not None:
        ans_pct = summary["hit_at_4"]
        ans_label = "可答题合格率 (Hit@4)"
        ans_gate = ">=90% 门控"
        ans_ok = ans_pct >= 90.0
        mrr_txt = f" · MRR@4 {summary['mrr_at_4']:.3f}" if summary["mrr_at_4"] is not None else ""
        ans_note = f"Top-4 向量召回命中率{mrr_txt}"
    else:
        ans_pct = summary["answer_pct"]
        ans_label = "可答题合格率"
        ans_gate = ">=80% 门控"
        ans_ok = ans_pct is not None and ans_pct >= 80.0
        if has_report and summary["answer_total"] > 0:
            ans_note = f"{summary['answer_passed']} / {summary['answer_total']} 道可答题达标（含出处与事实锚点）"
        elif has_report and layer == "deterministic":
            ans_note = f"精确别名 {summary['alias_passed']} / {summary['alias_checked']} 命中"
        else:
            ans_note = "需同时满足动作、出处、关键事实与零禁词"
    ans_str = f"{ans_pct:.1f}%" if ans_pct is not None else "—"
    ans_delta_cls = "metric-delta" if (ans_pct is None or ans_ok) else "metric-delta metric-delta--warn"
    ans_bar_w = max(0.0, min(100.0, ans_pct or 0.0))
    ans_bar_cls = "c-green" if ans_ok else ("c-muted" if ans_pct is None else "c-rust")

    card_2 = (
        '<article class="metric">'
        '<div class="metric-top">'
        f'<h3 class="metric-label">{_esc(ans_label)}</h3>'
        f'<span class="{ans_delta_cls}">{_esc(ans_gate)}</span>'
        "</div>"
        '<div class="metric-mid">'
        f'<p class="metric-value">{_esc(ans_str)}</p>'
        "</div>"
        f'<div class="micro-bar" aria-hidden="true"><span class="{ans_bar_cls}" style="--w: {ans_bar_w:.1f}%"></span></div>'
        f'<p class="metric-note">{_esc(ans_note)}</p>'
        "</article>"
    )

    # Card 3: Non-answer action accuracy (>=90% gate)
    non_ans_pct = summary["non_answer_pct"]
    non_ans_str = f"{non_ans_pct:.1f}%" if non_ans_pct is not None else "—"
    non_ans_ok = non_ans_pct is not None and non_ans_pct >= 90.0
    non_ans_delta_cls = (
        "metric-delta" if (non_ans_pct is None or non_ans_ok) else "metric-delta metric-delta--warn"
    )
    non_ans_bar_w = max(0.0, min(100.0, non_ans_pct or 0.0))
    non_ans_bar_cls = "c-teal" if non_ans_ok else ("c-muted" if non_ans_pct is None else "c-rust")
    if has_report and summary["non_answer_total"] > 0:
        non_ans_note = f"{summary['non_answer_passed']} / {summary['non_answer_total']} 题路由准确（clarify/staff/abstain 等）"
    elif has_report and layer == "deterministic":
        non_ans_note = f"Filter 护栏 {summary['filter_passed']} / {summary['filter_checked']} 通过"
    else:
        non_ans_note = "澄清、转人工、缺口拒答、过滤与工单续接"

    card_3 = (
        '<article class="metric">'
        '<div class="metric-top">'
        '<h3 class="metric-label">非作答动作准确率</h3>'
        f'<span class="{non_ans_delta_cls}">>=90% 门控</span>'
        "</div>"
        '<div class="metric-mid">'
        f'<p class="metric-value">{_esc(non_ans_str)}</p>'
        "</div>"
        f'<div class="micro-bar" aria-hidden="true"><span class="{non_ans_bar_cls}" style="--w: {non_ans_bar_w:.1f}%"></span></div>'
        f'<p class="metric-note">{_esc(non_ans_note)}</p>'
        "</article>"
    )

    # Card 4: infra_error independent counter (0 green, >0 red)
    if not has_report:
        infra_card_cls = "metric"
        infra_badge = '<span class="badge muted">待评测</span>'
        infra_val_cls = "metric-value"
        infra_val_str = "—"
        infra_bar_cls = "c-muted"
        infra_bar_w = 0.0
    elif infra_errors == 0:
        infra_card_cls = "metric eval-kpi-card--good"
        infra_badge = '<span class="badge good">0 异常</span>'
        infra_val_cls = "metric-value eval-kpi-val--good"
        infra_val_str = "0"
        infra_bar_cls = "c-green"
        infra_bar_w = 100.0
    else:
        infra_card_cls = "metric eval-kpi-card--danger"
        infra_badge = '<span class="badge urgent">INCOMPLETE</span>'
        infra_val_cls = "metric-value eval-kpi-val--danger"
        infra_val_str = str(infra_errors)
        infra_bar_cls = "c-rust"
        infra_bar_w = 100.0

    card_4 = (
        f'<article class="{infra_card_cls}">'
        '<div class="metric-top">'
        '<h3 class="metric-label">infra_error 独立计数</h3>'
        f"{infra_badge}"
        "</div>"
        '<div class="metric-mid">'
        f'<p class="{infra_val_cls}">{_esc(infra_val_str)}</p>'
        "</div>"
        f'<div class="micro-bar" aria-hidden="true"><span class="{infra_bar_cls}" style="--w: {infra_bar_w:.1f}%"></span></div>'
        '<p class="metric-note">接口异常独立统计</p>'
        "</article>"
    )

    # Card 5: Latency p50 / p95 ms
    p50_ms = summary["p50_ms"]
    p95_ms = summary["p95_ms"]
    if p50_ms is not None or p95_ms is not None:
        p50_txt = f"{p50_ms:,.0f}" if p50_ms is not None else "—"
        p95_txt = f"{p95_ms:,.0f}" if p95_ms is not None else "—"
        lat_val = f'{_esc(p50_txt)} / {_esc(p95_txt)}<span class="metric-unit">ms</span>'
        lat_note = "全链路端到端响应延迟分布（中位 / P95）"
    else:
        lat_val = "—"
        lat_note = "离线规则层零网络调用；在线层自动统计 p50 / p95"

    card_5 = (
        '<article class="metric">'
        '<div class="metric-top">'
        '<h3 class="metric-label">延迟 p50 / p95</h3>'
        '<span class="metric-delta">端到端耗时</span>'
        "</div>"
        '<div class="metric-mid">'
        f'<p class="metric-value eval-kpi-latency">{lat_val}</p>'
        "</div>"
        '<div class="micro-bar" aria-hidden="true"><span class="c-teal" style="--w: 60.0%"></span></div>'
        f'<p class="metric-note">{_esc(lat_note)}</p>'
        "</article>"
    )

    return f'<section class="metric-strip eval-kpi-strip" aria-label="评测核心门控指标">{card_1}{card_2}{card_3}{card_4}{card_5}</section>'
