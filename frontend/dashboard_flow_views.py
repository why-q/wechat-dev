from __future__ import annotations

from collections.abc import (
    Mapping,
    Sequence,
)
import json
from typing import Any
from .dashboard_controls import _compact_page_head
from support_backend.filters import is_wechat_unsupported_placeholder
from .dashboard_flow_common import (
    FLOW_EDGES,
    FLOW_FEED_PATH,
    FLOW_GATES,
    FLOW_HUBS,
    FLOW_SECTORS,
    SPEED_OPTIONS,
    _OUTBOUND_STATUS_ZH,
    _SVG_H,
    _SVG_W,
    _UNSUPPORTED_PLACEHOLDER_FRIENDLY_TEXT,
    _escape,
)

def _edge_stroke_width(count: int, max_count: int, *, is_trunk: bool = False) -> float:
    base = 1.65 if is_trunk else 1.25
    if count <= 0 or max_count <= 0:
        return base
    ratio = min(1.0, count / float(max_count))
    return round(base + ratio * (2.15 if is_trunk else 1.85), 2)
def _render_airspace_svg(payload: Mapping[str, Any]) -> str:
    counts = payload.get("counts") if isinstance(payload.get("counts"), Mapping) else {}
    gate_counts = counts.get("gates") if isinstance(counts.get("gates"), Mapping) else {}
    edge_counts = counts.get("edges") if isinstance(counts.get("edges"), Mapping) else {}
    active = payload.get("active_batches") if isinstance(payload.get("active_batches"), Mapping) else {}
    active_total = max(0, int(active.get("active_total") or 0))
    max_edge = max((int(v or 0) for v in edge_counts.values()), default=0)

    # 1. Cartographic grid & sector meridians
    grid_lines: list[str] = []
    for gx in range(76, _SVG_W, 64):
        grid_lines.append(f'<line class="flow-grid-line" x1="{gx}" y1="30" x2="{gx}" y2="{_SVG_H - 16}"/>')
    for gy in (54, 110, 166, 222, 278, 334, 390):
        grid_lines.append(
            f'<line class="flow-grid-line flow-grid-line--h" x1="16" y1="{gy}" x2="{_SVG_W - 16}" y2="{gy}"/>'
        )

    sector_parts: list[str] = []
    for idx, sec in enumerate(FLOW_SECTORS):
        if idx > 0:
            sx = sec["x0"]
            sector_parts.append(f'<line class="flow-sector-rule" x1="{sx}" y1="14" x2="{sx}" y2="{_SVG_H - 14}"/>')
        sector_parts.append(
            f'<text class="flow-sector-code" x="{sec["cx"]}" y="22" text-anchor="middle">'
            f'{_escape(sec["code"])} · {_escape(sec["label"])}</text>'
        )

    # Subtle VOR radar range rings centered behind Tier 1b decision tower (576, 234)
    vor_rings = (
        '<g class="flow-vor-group" aria-hidden="true">'
        '<circle class="flow-vor-ring" cx="576" cy="234" r="88"/>'
        '<circle class="flow-vor-ring" cx="576" cy="234" r="168"/>'
        '<circle class="flow-vor-ring flow-vor-ring--outer" cx="576" cy="234" r="248"/>'
        '<line class="flow-vor-axis" x1="576" y1="184" x2="576" y2="284"/>'
        '<line class="flow-vor-axis" x1="526" y1="234" x2="626" y2="234"/>'
        "</g>"
    )

    # 2. Bezier airway corridors
    edge_parts: list[str] = []
    for edge in FLOW_EDGES:
        eid = edge["id"]
        cnt = max(0, int(edge_counts.get(eid, 0) or 0))
        sw = _edge_stroke_width(cnt, max_edge, is_trunk=bool(edge.get("trunk")))
        active_cls = " is-busy" if cnt > 0 else ""
        tone = edge["tone"]
        edge_parts.append(
            f'<g class="flow-corridor flow-corridor--{_escape(tone)}{active_cls}" '
            f'data-edge="{_escape(eid)}" data-from="{_escape(edge["from"])}" data-to="{_escape(edge["to"])}">'
            f'<path class="flow-corridor-base" id="flow-path-{_escape(eid)}" d="{_escape(edge["d"])}" '
            f'stroke-width="{sw}"/>'
            f'<path class="flow-corridor-flow" d="{_escape(edge["d"])}" stroke-width="{max(1.2, round(sw * 0.72, 2))}"/>'
            "</g>"
        )

    # 3. Intermediate hubs / radar waypoints
    hub_parts: list[str] = []
    for hub in FLOW_HUBS:
        hid = hub["id"]
        hx = int(hub["x"])
        hy = int(hub["y"])
        tone = hub["tone"]
        is_major = bool(hub.get("major"))
        r_outer = 14 if is_major else 11
        r_inner = 5.5 if is_major else 4.5
        hold_ring = ""
        if hub.get("hold"):
            hold_cls = "flow-hold-orbit is-holding" if (hid == "scheduler" and active_total > 0) else "flow-hold-orbit"
            hold_ring = f'<circle class="{hold_cls}" data-hold-ring="{_escape(hid)}" cx="{hx}" cy="{hy}" r="22"/>'

        if hid == "tier1a":
            box_y = hy + 18
            lbl_y = box_y + 14
            sub_y = box_y + 27
            stem_y1, stem_y2 = hy + r_outer, box_y
        elif hid in ("inbound", "filter"):
            box_y = hy + 22
            lbl_y = box_y + 14
            sub_y = box_y + 27
            stem_y1, stem_y2 = hy + r_outer, box_y
        elif hid == "scheduler":
            box_y = hy + 28
            lbl_y = box_y + 14
            sub_y = box_y + 27
            stem_y1, stem_y2 = hy + 22, box_y
        elif hid == "tier1b":
            box_y = hy - 58
            lbl_y = box_y + 14
            sub_y = box_y + 27
            stem_y1, stem_y2 = box_y + 34, hy - r_outer
        else:
            box_y = hy - 54
            lbl_y = box_y + 14
            sub_y = box_y + 27
            stem_y1, stem_y2 = box_y + 34, hy - r_outer

        badge_extra = ""
        if hid == "scheduler":
            badge_vis = "" if active_total > 0 else ' opacity="0"'
            badge_extra = (
                f'<g class="flow-active-pill" data-active-pill="scheduler"{badge_vis}>'
                f'<rect x="{hx - 28}" y="{hy - 47}" width="56" height="17" rx="8.5"/>'
                f'<text data-active-count="scheduler" x="{hx}" y="{hy - 35.5}" text-anchor="middle">在途 {active_total}</text>'
                "</g>"
            )

        hub_parts.append(
            f'<g class="flow-hub flow-hub--{_escape(tone)}" data-node="{_escape(hid)}" '
            f'data-x="{hx}" data-y="{hy}" tabindex="0" role="button" '
            f'aria-label="{_escape(hub["label"])}（点击高亮相关航路）">'
            f"{hold_ring}"
            f'<line class="flow-hub-stem" x1="{hx}" y1="{stem_y1}" x2="{hx}" y2="{stem_y2}"/>'
            f'<rect class="flow-hub-plate" x="{hx - 48}" y="{box_y}" width="96" height="34" rx="5"/>'
            f'<text class="flow-hub-title" x="{hx}" y="{lbl_y}" text-anchor="middle">{_escape(hub["label"])}</text>'
            f'<text class="flow-hub-sub" x="{hx}" y="{sub_y}" text-anchor="middle">{_escape(hub["sub"])}</text>'
            f'<circle class="flow-hub-halo" cx="{hx}" cy="{hy}" r="{r_outer}"/>'
            f'<circle class="flow-hub-core" cx="{hx}" cy="{hy}" r="{r_inner}"/>'
            f"{badge_extra}"
            "</g>"
        )

    # 4. Destination handling gates (clean Chinese labels + semantic indicator dot, no code prefix)
    gate_parts: list[str] = []
    for gate in FLOW_GATES:
        gid = gate["id"]
        gx = int(gate["x"])
        gy = int(gate["y"])
        tone = gate["tone"]
        gcnt = max(0, int(gate_counts.get(gid, 0) or 0))
        gate_parts.append(
            f'<g class="flow-gate flow-gate--{_escape(tone)}" data-node="{_escape(gid)}" data-gate="{_escape(gid)}" '
            f'data-x="{gx}" data-y="{gy}" tabindex="0" role="button" '
            f'aria-label="{_escape(gate["label"])}，近 7 日 {gcnt} 条（点击筛选航路）">'
            f'<rect class="flow-gate-card" x="{gx}" y="{gy - 21}" width="232" height="42" rx="7"/>'
            f'<circle class="flow-gate-dock" cx="{gx}" cy="{gy}" r="4.5"/>'
            f'<circle class="flow-gate-dot" cx="{gx + 16}" cy="{gy}" r="4"/>'
            f'<text class="flow-gate-title" x="{gx + 28}" y="{gy - 3}">{_escape(gate["label"])}</text>'
            f'<text class="flow-gate-sub" x="{gx + 28}" y="{gy + 11}">{_escape(gate["sub"])}</text>'
            f'<text class="flow-gate-count" data-gate-count="{_escape(gid)}" x="{gx + 220}" y="{gy + 4}" text-anchor="end">{gcnt:,}</text>'
            "</g>"
        )

    return (
        f'<svg class="flow-radar-svg" id="flow-radar-svg" viewBox="0 0 {_SVG_W} {_SVG_H}" '
        'role="img" aria-labelledby="flow-radar-svg-title flow-radar-svg-desc">'
        '<title id="flow-radar-svg-title">实时消息分流航图</title>'
        '<desc id="flow-radar-svg-desc">展示微信读者消息从入站、前置过滤、合批调度、Tier 1a、Tier 1b 决策到 Tier 2 RAG 检索并最终分流至七类处理方法的实时动态航路。</desc>'
        '<g class="flow-grid-layer" aria-hidden="true">'
        f'{"".join(grid_lines)}{"".join(sector_parts)}{vor_rings}'
        "</g>"
        f'<g class="flow-corridors-layer" id="flow-corridors-layer">{"".join(edge_parts)}</g>'
        '<g class="flow-trails-layer" id="flow-trails-layer" aria-hidden="true"></g>'
        '<g class="flow-pulses-layer" id="flow-pulses-layer" aria-hidden="true"></g>'
        f'<g class="flow-nodes-layer" id="flow-nodes-layer">{"".join(hub_parts)}{"".join(gate_parts)}</g>'
        '<g class="flow-aircraft-layer" id="flow-aircraft-layer" aria-hidden="true"></g>'
        "</svg>"
    )
def _render_detail_inspector_html(item: Mapping[str, Any] | None) -> str:
    """Server-render the initial in-place message detail card (zero cross-tab links)."""
    if not isinstance(item, Mapping):
        return (
            '<div class="flow-detail-empty">'
            "点击航图中的任意节点可筛选关联航路，点击下方任意消息可在此原地查看完整分流详情并重放轨迹。"
            "</div>"
        )
    time_full = str(item.get("time_utc8") or item.get("time_hms") or "--")
    time_hms = str(item.get("time_hms") or "")
    if time_hms and time_hms not in time_full:
        time_display = f"{time_full} ({time_hms})"
    else:
        time_display = time_full

    stage_label = str(item.get("stage_label") or "处理中")
    sev = str(item.get("severity") or "muted")
    if sev not in ("good", "ochre", "urgent", "muted"):
        sev = "muted"
    out_label = str(item.get("outbound_label") or "—")
    out_cls = str(item.get("outbound_cls") or "muted")
    if out_cls not in ("good", "ochre", "urgent", "muted"):
        out_cls = "muted"
    dur = item.get("duration_ms")
    dur_html = f'<span class="flow-detail-dur">耗时 {int(dur)}ms</span>' if dur is not None else ""
    sim_html = '<span class="badge muted">演示模拟</span>' if item.get("simulated") else ""

    wp_labels = item.get("waypoint_labels")
    wp_seq = [str(lbl) for lbl in (wp_labels if isinstance(wp_labels, Sequence) else ())]
    steps_parts: list[str] = []
    for idx, lbl in enumerate(wp_seq):
        if idx > 0:
            steps_parts.append('<span class="flow-step-sep" aria-hidden="true">→</span>')
        last_cls = " flow-step-pill--dest" if idx == len(wp_seq) - 1 else ""
        steps_parts.append(f'<span class="flow-step-pill{last_cls}">{_escape(lbl)}</span>')
    steps_html = "".join(steps_parts)

    msg_text = str(item.get("message_text") or item.get("excerpt") or "（空文本）")
    if is_wechat_unsupported_placeholder(msg_text):
        msg_text = _UNSUPPORTED_PLACEHOLDER_FRIENDLY_TEXT
    reply_text = str(item.get("reply_text") or item.get("reply_excerpt") or "")
    if not reply_text:
        if item.get("status") == "in_flight":
            reply_text = "（消息正在分诊处理中，尚未生成最终回复）"
        elif item.get("gate_id") == "gate_silent":
            reply_text = "（已按规则静默归档，未向读者发送自动回复）"
        else:
            reply_text = "（暂无回复正文记录）"

    facts: list[tuple[str, str]] = [
        ("前置过滤", f'{item.get("filter_label") or "—"}' + (f' · {item.get("filter_reason_label")}' if item.get("filter_reason_label") else "")),
        ("最终去向", str(item.get("gate_label") or "在途分诊中")),
    ]
    if item.get("decision_route_label"):
        conf = item.get("decision_confidence")
        conf_s = f"（置信度 {float(conf):.2f}）" if conf is not None else ""
        facts.append(("决策路由", f'{item["decision_route_label"]}{conf_s}'))
    if item.get("preset_id"):
        facts.append(("命中模板", str(item["preset_id"])))
    if item.get("learned_rule_id") is not None:
        facts.append(("自学习规则", f'已生效规则（免模型直返）'))
    if item.get("section_title"):
        sec_v = f'《{item["section_title"]}》'
        if item.get("source_url"):
            sec_v += f' · {item["source_url"]}'
        facts.append(("知识库出处", sec_v))
    if item.get("batch_message_count") and int(item.get("batch_message_count") or 0) > 1:
        facts.append(("合批消息", f'合并 {int(item["batch_message_count"])} 条连续消息'))
    if item.get("clarified_already"):
        facts.append(("澄清上下文", "本轮属于读者补充澄清后的续判"))
    if item.get("staff_case_id") is not None:
        ck = str(item.get("case_kind_label") or "人工工单")
        cs = str(item.get("case_status_label") or "")
        facts.append(("人工工单", f"{ck} · {cs}" if cs else ck))

    facts_html = "".join(
        f'<div class="flow-fact"><dt>{_escape(k)}</dt><dd>{_escape(v)}</dd></div>'
        for k, v in facts
    )
    seq = int(item.get("seq") or 0)
    return (
        '<div class="flow-detail-head">'
        '<div class="flow-detail-badges">'
        f'<time class="flow-detail-time">{_escape(time_display)}</time>'
        f'<span class="badge {_escape(sev)}">{_escape(stage_label)}</span>'
        f'<span class="badge {_escape(out_cls)}">{_escape(out_label)}</span>'
        f"{dur_html}{sim_html}"
        "</div>"
        f'<button type="button" class="button button--quiet button--xs" data-detail-replay="{seq}">重放此消息轨迹</button>'
        "</div>"
        f'<div class="flow-detail-steps" aria-label="分流经过节点">{steps_html}</div>'
        '<div class="flow-detail-grid">'
        '<div class="flow-detail-col">'
        '<span class="flow-detail-label">读者原始消息</span>'
        f'<p class="flow-detail-text">{_escape(msg_text)}</p>'
        f'<dl class="flow-detail-facts">{facts_html}</dl>'
        "</div>"
        '<div class="flow-detail-col">'
        '<span class="flow-detail-label">系统处理与回复内容</span>'
        f'<p class="flow-detail-text flow-detail-reply">{_escape(reply_text)}</p>'
        "</div>"
        "</div>"
    )
def _render_flight_strip_rows(flights: Sequence[Mapping[str, Any]]) -> str:
    rows: list[str] = []
    for idx, item in enumerate(flights[:12]):
        seq = int(item.get("seq") or 0)
        time_hms = str(item.get("time_hms") or "--:--:--")
        excerpt = str(item.get("excerpt") or item.get("message_text") or "")
        if is_wechat_unsupported_placeholder(excerpt):
            excerpt = _UNSUPPORTED_PLACEHOLDER_FRIENDLY_TEXT
        stage_label = str(item.get("stage_label") or "")
        severity = str(item.get("severity") or "muted")
        if severity not in ("good", "ochre", "urgent", "muted"):
            severity = "muted"
        if item.get("outbound_status") in ("failed", "unknown"):
            stage_label, severity = _OUTBOUND_STATUS_ZH[str(item["outbound_status"])]
        gate_id = str(item.get("gate_id") or "")
        status = str(item.get("status") or "landed")
        cls_parts = ["flow-strip-item"]
        if status == "in_flight":
            cls_parts.append("is-in-flight")
        if idx == 0:
            cls_parts.append("is-active")

        rows.append(
            f'<li class="{" ".join(cls_parts)}" data-seq="{seq}" data-gate="{_escape(gate_id)}">'
            f'<button type="button" class="flow-strip-row" data-replay-seq="{seq}">'
            f'<time class="flow-strip-time">{_escape(time_hms)}</time>'
            f'<span class="flow-strip-msg">{_escape(excerpt)}</span>'
            f'<span class="flow-strip-stage"><span class="badge {_escape(severity)}">{_escape(stage_label)}</span></span>'
            "</button>"
            "</li>"
        )
    return "".join(rows)
def render_flow_radar_panel(flow_payload: Mapping[str, Any]) -> str:
    """Render the standalone Live Airport Flight-Map radar, speed control, detail card, and arrivals list."""
    payload = dict(flow_payload) if isinstance(flow_payload, Mapping) else {}
    flights = payload.get("items") if isinstance(payload.get("items"), Sequence) else ()
    active = payload.get("active_batches") if isinstance(payload.get("active_batches"), Mapping) else {}
    active_total = max(0, int(active.get("active_total") or 0))
    latest_seq = max(0, int(payload.get("latest_seq") or 0))
    latest_run_id = max(0, int(payload.get("latest_run_id") or 0))
    snapshot_at = str(payload.get("snapshot_at_utc8") or "")

    seed_obj = {
        "latest_seq": latest_seq,
        "latest_run_id": latest_run_id,
        "snapshot_at_utc8": snapshot_at,
        "active_batches": {
            "open": max(0, int(active.get("open") or 0)),
            "processing": max(0, int(active.get("processing") or 0)),
            "queued": max(0, int(active.get("queued") or 0)),
            "active_total": active_total,
        },
        "counts": payload.get("counts") or {},
        "items": list(flights[:20]),
    }
    seed_json = json.dumps(seed_obj, ensure_ascii=False, separators=(",", ":"))

    speed_btns = "".join(
        f'<button type="button" class="flow-speed-btn" data-speed="{_escape(val)}" '
        f'aria-pressed="{"true" if val == "1" else "false"}">{_escape(lbl)}</button>'
        for val, lbl in SPEED_OPTIONS
    )

    first_item = flights[0] if flights and isinstance(flights[0], Mapping) else None
    rows_html = _render_flight_strip_rows(flights)
    empty_hidden = " hidden" if flights else ""
    list_hidden = "" if flights else " hidden"

    return (
        f'<section class="panel panel--span-12 flow-panel" id="flow-radar-panel" '
        f'aria-labelledby="flow-radar-title" '
        f'data-feed-url="{_escape(FLOW_FEED_PATH)}" '
        f'data-seed="{_escape(seed_json)}">'
        '<div class="panel-head flow-panel-head">'
        '<div class="flow-title-group">'
        '<h2 id="flow-radar-title">实时空域分流视图</h2>'
        '<span class="flow-live-status" id="flow-live-status">'
        '<span class="flow-live-dot" aria-hidden="true"></span>'
        '<span id="flow-live-status-text">实时雷达待命</span>'
        "</span>"
        "</div>"
        '<div class="flow-controls" role="toolbar" aria-label="航图控制">'
        '<div class="flow-speed-group" id="flow-speed-group" role="group" aria-label="航机飞行速度调节">'
        '<span class="flow-speed-label">速度</span>'
        f"{speed_btns}"
        "</div>"
        '<button type="button" class="button button--quiet button--xs flow-ctrl-btn" '
        'id="flow-live-toggle" aria-pressed="true" title="开启或暂停 2.5 秒增量雷达轮询">实时追踪</button>'
        '<button type="button" class="button button--quiet button--xs flow-ctrl-btn" '
        'id="flow-replay-btn" title="按顺序重放最近 5 条真实入站消息的分流轨迹">重放最近</button>'
        '<button type="button" class="button button--quiet button--xs flow-ctrl-btn" '
        'id="flow-demo-btn" title="起飞 7 架演示航机预览全部分流路径（不写入数据库）">模拟试飞</button>'
        "</div>"
        "</div>"
        '<div class="flow-stage-wrap" id="flow-stage-wrap">'
        '<span class="flow-pan-hint" aria-hidden="true">左右滑动查看完整航图 →</span>'
        f"{_render_airspace_svg(payload)}"
        "</div>"
        '<section class="flow-detail-card" id="flow-detail-card" aria-label="当前追踪消息详情" aria-live="polite">'
        f"{_render_detail_inspector_html(first_item)}"
        "</section>"
        '<div class="flow-strip-wrap">'
        '<div class="flow-strip-toolbar">'
        '<h3 class="flow-strip-title">最近进港消息明细（点击任意消息自动回到航图重放并查看详情）</h3>'
        '<div class="flow-strip-meta">'
        '<span class="flow-filter-chip" id="flow-node-filter-chip" hidden>'
        '<span id="flow-node-filter-text"></span>'
        '<button type="button" class="flow-filter-clear" id="flow-node-filter-clear" aria-label="清除节点筛选">×</button>'
        "</span>"
        f'<span class="period-chip" id="flow-strip-summary">在途 {active_total} · 统计口径近 7 日</span>'
        "</div>"
        "</div>"
        f'<ol class="flow-strip-list" id="flow-strip-list"{list_hidden}>{rows_html}</ol>'
        f'<p class="panel-note flow-empty-note" id="flow-empty-note"{empty_hidden}>'
        "当前暂无入站消息；新消息到达时将自动从左侧入站口起飞，也可点击上方「模拟试飞」预览全部 7 条处理航路。"
        "</p>"
        "</div>"
        "</section>"
    )


def render_flow_page(flow_payload: Mapping[str, Any]) -> str:
    snapshot = str(flow_payload.get("snapshot_at_utc8") or "")
    return (
        _compact_page_head(
            title="实时消息分流航图",
            snapshot=snapshot,
        )
        + '<div class="flow-page">'
        + render_flow_radar_panel(flow_payload)
        + "</div>"
    )
