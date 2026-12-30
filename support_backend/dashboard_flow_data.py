from __future__ import annotations

from collections.abc import (
    Mapping,
    Sequence,
)
from typing import Any
from .filters import is_wechat_unsupported_placeholder
from frontend.dashboard_flow_common import (
    FLOW_EDGES,
    FLOW_GATES,
    FLOW_GATE_BY_ID,
    FLOW_HUBS,
    FLOW_NODE_LABEL_BY_ID,
    _CASE_KIND_ZH,
    _CASE_STATUS_ZH,
    _DECISION_ROUTE_ZH,
    _FILTER_LABELS,
    _FILTER_REASON_ZH,
    _GRAY_ENROLL_REDACTED_TEXT,
    _NON_TEXT_MSG_TYPE_LABELS,
    _OUTBOUND_STATUS_ZH,
    _STAGE_SPECS,
    _UNSUPPORTED_PLACEHOLDER_FRIENDLY_TEXT,
)

def resolve_flight_plan(raw_item: Mapping[str, Any]) -> dict[str, Any]:
    """Map one sanitized inbound+triage record into a flight trajectory and rich detail record."""
    seq = int(raw_item.get("seq") or 0)
    fcat = str(raw_item.get("filter_category") or "").strip().lower()
    freason = str(raw_item.get("filter_reason") or "").strip().lower()
    stage_path = str(raw_item.get("stage_path") or "").strip().lower()
    batch_status = str(raw_item.get("batch_status") or "").strip().lower()
    batch_route = str(raw_item.get("batch_route_stage") or "").strip().lower()
    case_id = raw_item.get("staff_case_id")
    msg_type = str(raw_item.get("msg_type") or "text").strip().lower()

    status = "landed"
    hold_node = ""
    gate_id = "gate_silent"
    waypoints: tuple[str, ...] = ("inbound", "filter", "gate_silent")
    edges: tuple[str, ...] = ("e_in_flt", "e_flt_silent")
    tone = "slate"
    stage_label = _FILTER_LABELS.get(fcat, "已过滤")
    severity = "muted"

    if fcat == "unsupported" and freason == "context_link_case":
        stage_label = "链接上下文关联"
        severity = "ochre"
        gate_id = "gate_staff"
        tone = "ochre"
        waypoints = ("inbound", "filter", "scheduler", "tier1b", "gate_staff")
        edges = ("e_in_flt", "e_flt_sch", "e_sch_t1b", "e_t1b_staff")
    elif fcat in ("invalid", "unsupported"):
        stage_label = "非文本忽略" if fcat == "unsupported" else "噪音忽略"
        if freason == "learned_invalid":
            stage_label = "自学习过滤"
        elif freason == "wechat_unsupported_placeholder":
            stage_label = "表情包或暂不支持"
    elif fcat == "greeting":
        gate_id = "gate_instant"
        waypoints = ("inbound", "filter", "gate_instant")
        edges = ("e_in_flt", "e_flt_instant")
        tone = "green"
        severity = "good"
        stage_label = "自学习问候直返" if freason == "learned_greeting" else "问候零延迟直返"
    elif fcat == "human_request":
        gate_id = "gate_staff"
        waypoints = ("inbound", "filter", "gate_staff")
        edges = ("e_in_flt", "e_flt_handoff")
        tone = "ochre"
        severity = "ochre"
        stage_label = "读者请求人工"
    elif fcat == "feedback":
        gate_id = "gate_instant"
        waypoints = ("inbound", "filter", "gate_instant")
        edges = ("e_in_flt", "e_flt_instant")
        tone = "green"
        severity = "good"
        stage_label = "意见反馈回执"
    elif fcat == "gray_enroll":
        gate_id = "gate_instant"
        waypoints = ("inbound", "filter", "gate_instant")
        edges = ("e_in_flt", "e_flt_instant")
        tone = "green"
        severity = "good"
        stage_label = "白名单切换"
    elif fcat == "emergency":
        gate_id = "gate_emergency"
        waypoints = ("inbound", "filter", "gate_emergency")
        edges = ("e_in_flt", "e_flt_emg")
        tone = "rust"
        severity = "urgent"
        stage_label = "硬正则紧急热线"
    else:
        spec = _STAGE_SPECS.get(stage_path)
        if spec is not None:
            stage_label, severity, gate_id, waypoints, edges, tone = spec
        elif stage_path:
            if "emergency" in stage_path:
                stage_label, severity, gate_id, tone = "紧急上报", "urgent", "gate_emergency", "rust"
                waypoints = ("inbound", "filter", "scheduler", "tier1b", "gate_emergency")
                edges = ("e_in_flt", "e_flt_sch", "e_sch_t1b", "e_t1b_emg")
            elif stage_path.startswith("tier2"):
                stage_label, severity, gate_id, tone = "Tier 2 检索", "good", "gate_rag", "teal"
                waypoints = ("inbound", "filter", "scheduler", "tier1b", "tier2", "gate_rag")
                edges = ("e_in_flt", "e_flt_sch", "e_sch_t1b", "e_t1b_t2", "e_t2_rag")
            elif "clarify" in stage_path:
                stage_label, severity, gate_id, tone = "单次澄清", "ochre", "gate_clarify", "ochre"
                waypoints = ("inbound", "filter", "scheduler", "tier1b", "gate_clarify")
                edges = ("e_in_flt", "e_flt_sch", "e_sch_t1b", "e_t1b_clarify")
            elif "alias" in stage_path or "learned" in stage_path:
                stage_label, severity, gate_id, tone = "Tier 1 快道", "good", "gate_instant", "green"
                waypoints = ("inbound", "filter", "scheduler", "tier1a", "gate_instant")
                edges = ("e_in_flt", "e_flt_sch", "e_sch_t1a", "e_t1a_instant")
            else:
                stage_label, severity, gate_id, tone = "人工跟进", "ochre", "gate_staff", "ochre"
                waypoints = ("inbound", "filter", "scheduler", "tier1b", "gate_staff")
                edges = ("e_in_flt", "e_flt_sch", "e_sch_t1b", "e_t1b_staff")
        elif batch_route == "staff_case_appended" or (batch_status == "flushed" and case_id is not None):
            stage_label, severity, gate_id, tone = "追加已有待办", "ochre", "gate_staff", "ochre"
            waypoints = ("inbound", "filter", "scheduler", "tier1b", "gate_staff")
            edges = ("e_in_flt", "e_flt_sch", "e_sch_t1b", "e_t1b_staff")
        else:
            status = "in_flight"
            gate_id = ""
            tone = "teal"
            severity = "muted"
            if batch_status == "processing":
                hold_node = "tier1b"
                stage_label = "分诊路由中"
                waypoints = ("inbound", "filter", "scheduler", "tier1b")
                edges = ("e_in_flt", "e_flt_sch", "e_sch_t1b")
            else:
                hold_node = "scheduler"
                stage_label = "合批排队中" if batch_status == "queued" else "合批调度中"
                waypoints = ("inbound", "filter", "scheduler")
                edges = ("e_in_flt", "e_flt_sch")

    gate_meta = FLOW_GATE_BY_ID.get(gate_id)
    gate_label = str(gate_meta["label"]) if gate_meta else "在途分诊中"
    outbound_status = str(raw_item.get("outbound_status") or "").strip().lower()
    out_label, out_cls = _OUTBOUND_STATUS_ZH.get(
        outbound_status,
        ("静默归档" if gate_id == "gate_silent" else ("等待发送" if status == "in_flight" else "未发送"), "muted"),
    )

    if fcat == "gray_enroll":
        message_text = _GRAY_ENROLL_REDACTED_TEXT
        excerpt = _GRAY_ENROLL_REDACTED_TEXT
    else:
        raw_msg_text = str(raw_item.get("message_text") or raw_item.get("excerpt") or "").strip()
        raw_excerpt = str(raw_item.get("excerpt") or "").strip()
        if (
            freason == "wechat_unsupported_placeholder"
            or is_wechat_unsupported_placeholder(raw_msg_text)
            or is_wechat_unsupported_placeholder(raw_excerpt)
        ):
            message_text = _UNSUPPORTED_PLACEHOLDER_FRIENDLY_TEXT
            excerpt = _UNSUPPORTED_PLACEHOLDER_FRIENDLY_TEXT
        else:
            message_text = raw_msg_text
            if not message_text:
                if msg_type != "text":
                    mtype_label = _NON_TEXT_MSG_TYPE_LABELS.get(msg_type, f"{msg_type} 消息")
                    message_text = f"[{mtype_label}]"
                else:
                    message_text = "（空文本）"
            excerpt = raw_excerpt or message_text[:64]
    reply_text = str(raw_item.get("reply_text") or raw_item.get("reply_excerpt") or "").strip()
    reply_excerpt = str(raw_item.get("reply_excerpt") or "").strip() or reply_text[:96]

    dec_route = str(raw_item.get("decision_route") or "").strip().lower()
    dec_route_label = _DECISION_ROUTE_ZH.get(dec_route, dec_route) if dec_route else ""
    filter_reason_label = _FILTER_REASON_ZH.get(freason, freason) if freason else ""
    case_kind = str(raw_item.get("case_kind") or "").strip().lower()
    case_status = str(raw_item.get("case_status") or "").strip().lower()
    case_kind_label = _CASE_KIND_ZH.get(case_kind, case_kind) if case_kind else ""
    case_status_label = _CASE_STATUS_ZH.get(case_status, case_status) if case_status else ""

    preset_id = str(raw_item.get("preset_id") or "").strip()
    section_title = str(raw_item.get("section_title") or "").strip()
    source_url = str(raw_item.get("source_url") or "").strip()
    learned_rule_id = raw_item.get("learned_rule_id")
    dec_conf = raw_item.get("decision_confidence")

    # Compact human-readable routing evidence summary (no cryptic IDs)
    detail_hints: list[str] = []
    if dec_route_label:
        conf_txt = f" {float(dec_conf):.2f}" if dec_conf is not None else ""
        detail_hints.append(f"决策：{dec_route_label}{conf_txt}")
    if preset_id:
        detail_hints.append(f"命中模板：{preset_id}")
    if learned_rule_id is not None:
        detail_hints.append("命中自学习词库规则")
    if section_title:
        detail_hints.append(f"知识出处：《{section_title}》")
    if case_id is not None:
        ck = case_kind_label or "人工工单"
        cs = f"（{case_status_label}）" if case_status_label else ""
        detail_hints.append(f"{ck}{cs}")
    if not detail_hints and filter_reason_label:
        detail_hints.append(filter_reason_label)

    return {
        "seq": seq,
        "time_hms": str(raw_item.get("time_hms") or "--:--:--"),
        "time_utc8": str(raw_item.get("time_utc8") or "--"),
        "reader_tag": str(raw_item.get("reader_tag") or ""),
        "msg_type": msg_type,
        "message_text": message_text,
        "excerpt": excerpt,
        "reply_text": reply_text,
        "reply_excerpt": reply_excerpt,
        "filter_category": fcat or "question",
        "filter_label": _FILTER_LABELS.get(fcat, fcat or "提问"),
        "filter_reason": freason,
        "filter_reason_label": filter_reason_label,
        "batch_id": raw_item.get("batch_id"),
        "batch_status": batch_status,
        "batch_message_count": int(raw_item.get("batch_message_count") or 0),
        "run_id": raw_item.get("run_id"),
        "stage_path": stage_path,
        "stage_label": stage_label,
        "severity": severity,
        "decision_route": dec_route,
        "decision_route_label": dec_route_label,
        "decision_confidence": dec_conf,
        "duration_ms": raw_item.get("duration_ms"),
        "preset_id": preset_id,
        "source_url": source_url,
        "section_title": section_title,
        "learned_rule_id": learned_rule_id,
        "clarified_already": bool(raw_item.get("clarified_already")),
        "staff_case_id": case_id,
        "case_kind_label": case_kind_label,
        "case_status_label": case_status_label,
        "case_summary": str(raw_item.get("case_summary") or ""),
        "detail_summary": " · ".join(detail_hints),
        "outbound_status": outbound_status,
        "outbound_label": out_label,
        "outbound_cls": out_cls,
        "status": status,
        "hold_node": hold_node,
        "gate_id": gate_id,
        "gate_label": gate_label,
        "waypoints": list(waypoints),
        "waypoint_labels": [FLOW_NODE_LABEL_BY_ID.get(w, w) for w in waypoints],
        "edges": list(edges),
        "tone": tone,
        "simulated": bool(raw_item.get("simulated", False)),
    }
def compute_corridor_counts(
    filter_counts_7d: Mapping[str, Any],
    stage_counts_7d: Mapping[str, Any],
) -> dict[str, dict[str, int]]:
    """Aggregate 7-day filter & triage counts into per-edge and per-gate traffic totals."""
    gate_counts: dict[str, int] = {g["id"]: 0 for g in FLOW_GATES}
    edge_counts: dict[str, int] = {e["id"]: 0 for e in FLOW_EDGES}
    hub_counts: dict[str, int] = {h["id"]: 0 for h in FLOW_HUBS}

    def _add_path(edges: Sequence[str], waypoints: Sequence[str], gate_id: str, count: int) -> None:
        if count <= 0:
            return
        for eid in edges:
            if eid in edge_counts:
                edge_counts[eid] += count
        for nid in waypoints:
            if nid in hub_counts:
                hub_counts[nid] += count
        if gate_id in gate_counts:
            gate_counts[gate_id] += count

    f_invalid = max(0, int(filter_counts_7d.get("invalid", 0) or 0))
    f_unsup = max(0, int(filter_counts_7d.get("unsupported", 0) or 0))
    f_greet = max(0, int(filter_counts_7d.get("greeting", 0) or 0))
    f_fb = max(0, int(filter_counts_7d.get("feedback", 0) or 0))
    f_gray = max(0, int(filter_counts_7d.get("gray_enroll", 0) or 0))
    f_emg = max(0, int(filter_counts_7d.get("emergency", 0) or 0))
    f_q = max(0, int(filter_counts_7d.get("question", 0) or 0))

    _add_path(("e_in_flt", "e_flt_silent"), ("inbound", "filter"), "gate_silent", f_invalid + f_unsup)
    _add_path(("e_in_flt", "e_flt_instant"), ("inbound", "filter"), "gate_instant", f_greet + f_fb + f_gray)
    _add_path(("e_in_flt", "e_flt_emg"), ("inbound", "filter"), "gate_emergency", f_emg)
    _add_path(("e_in_flt", "e_flt_handoff"), ("inbound", "filter"), "gate_staff",
              max(0, int(filter_counts_7d.get("human_request", 0) or 0)))

    stage_total = 0
    for raw_stage, raw_cnt in stage_counts_7d.items():
        cnt = max(0, int(raw_cnt or 0))
        if cnt <= 0:
            continue
        stage_total += cnt
        plan = resolve_flight_plan({"filter_category": "question", "stage_path": str(raw_stage)})
        _add_path(plan["edges"], plan["waypoints"], plan["gate_id"], cnt)

    extra_q = max(0, f_q - stage_total)
    if extra_q > 0:
        edge_counts["e_in_flt"] += extra_q
        edge_counts["e_flt_sch"] += extra_q
        hub_counts["inbound"] += extra_q
        hub_counts["filter"] += extra_q
        hub_counts["scheduler"] += extra_q

    return {
        "gates": gate_counts,
        "edges": edge_counts,
        "hubs": hub_counts,
    }
def build_flow_feed_payload(raw_data: Mapping[str, Any]) -> dict[str, Any]:
    """Transform ``SupportStore.list_flow_events`` output into the public radar payload."""
    raw_items = raw_data.get("items")
    flights = [
        resolve_flight_plan(item)
        for item in (raw_items if isinstance(raw_items, Sequence) else ())
        if isinstance(item, Mapping)
    ]
    active_raw = raw_data.get("active_batches")
    active = active_raw if isinstance(active_raw, Mapping) else {}
    has_more = bool(raw_data.get("has_more"))
    payload = {
        "snapshot_at_utc8": str(raw_data.get("snapshot_at_utc8") or ""),
        "latest_seq": max(0, int(raw_data.get("latest_seq") or 0)),
        "latest_run_id": max(0, int(raw_data.get("latest_run_id") or 0)),
        "has_more": has_more,
        "next_page_after_seq": int(raw_data["next_page_after_seq"]) if has_more else None,
        "active_batches": {
            "open": max(0, int(active.get("open") or 0)),
            "processing": max(0, int(active.get("processing") or 0)),
            "queued": max(0, int(active.get("queued") or 0)),
            "active_total": max(0, int(active.get("active_total") or 0)),
        },
        "items": flights,
    }
    filter_counts = raw_data.get("filter_counts_7d")
    stage_counts = raw_data.get("stage_counts_7d")
    if isinstance(filter_counts, Mapping) or isinstance(stage_counts, Mapping):
        payload["counts"] = compute_corridor_counts(
            filter_counts if isinstance(filter_counts, Mapping) else {},
            stage_counts if isinstance(stage_counts, Mapping) else {},
        )
    return payload
