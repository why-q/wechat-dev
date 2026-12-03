"""Live airport-style message routing flight-map visualizer for /dashboard/admin.

Pure server-rendered HTML + inline SVG airspace topology with strict escaping,
Reading Room CSS custom properties (Light/Dark/System theme compatible),
zero inline event handlers, and a compact SHA-256 CSP-hashable progressive
enhancement flight-animation script using safe DOM APIs only (never innerHTML).
"""

from __future__ import annotations

import base64
from collections.abc import Mapping, Sequence
import hashlib
import json
from typing import Any, Final

from .shared import escape_html

_escape = escape_html

FLOW_FEED_PATH: Final[str] = "/dashboard/admin/flow/feed"

# SVG airspace coordinate space (wide 16:6.4 panoramic ATC radar proportion)
_SVG_W: Final[int] = 1120
_SVG_H: Final[int] = 448

# 5 vertical airspace sectors matching the message routing pipeline
FLOW_SECTORS: Final[tuple[dict[str, Any], ...]] = (
    {"code": "SEC-01", "label": "入站空域", "x0": 16, "x1": 146, "cx": 81},
    {"code": "SEC-02", "label": "前置过滤", "x0": 146, "x1": 290, "cx": 218},
    {"code": "SEC-03", "label": "调度与快道", "x0": 290, "x1": 520, "cx": 405},
    {"code": "SEC-04", "label": "决策与检索", "x0": 520, "x1": 818, "cx": 669},
    {"code": "SEC-05", "label": "处理方法闸口", "x0": 818, "x1": 1104, "cx": 961},
)

# Intermediate routing hubs / waypoints
FLOW_HUBS: Final[tuple[dict[str, Any], ...]] = (
    {
        "id": "inbound",
        "code": "IN",
        "label": "微信入站",
        "sub": "云托管转发",
        "x": 80,
        "y": 220,
        "tone": "teal",
        "major": True,
    },
    {
        "id": "filter",
        "code": "FLT",
        "label": "前置过滤",
        "sub": "规则分流",
        "x": 218,
        "y": 220,
        "tone": "teal",
        "major": True,
    },
    {
        "id": "scheduler",
        "code": "SCH",
        "label": "合批调度",
        "sub": "抢占 / 合批",
        "x": 366,
        "y": 220,
        "tone": "teal",
        "major": False,
        "hold": True,
    },
    {
        "id": "tier1a",
        "code": "T1A",
        "label": "Tier 1a 快道",
        "sub": "别名 / 自学习",
        "x": 462,
        "y": 134,
        "tone": "green",
        "major": False,
    },
    {
        "id": "tier1b",
        "code": "T1B",
        "label": "Tier 1b 决策",
        "sub": "路由 / 续接",
        "x": 576,
        "y": 234,
        "tone": "teal",
        "major": True,
        "hold": True,
    },
    {
        "id": "tier2",
        "code": "T2",
        "label": "Tier 2 RAG",
        "sub": "0.* 向量检索",
        "x": 720,
        "y": 234,
        "tone": "teal",
        "major": True,
    },
)

# 7 destination handling gates stacked cleanly on the right runway apron
FLOW_GATES: Final[tuple[dict[str, Any], ...]] = (
    {
        "id": "gate_silent",
        "code": "G1",
        "label": "静默过滤 / 结案",
        "sub": "噪音 · 非文本 · 致谢结案",
        "x": 866,
        "y": 54,
        "tone": "slate",
    },
    {
        "id": "gate_instant",
        "code": "G2",
        "label": "零延迟直返",
        "sub": "问候 · 反馈 · 1.* 别名 · 自学习",
        "x": 866,
        "y": 110,
        "tone": "green",
    },
    {
        "id": "gate_preset",
        "code": "G3",
        "label": "预设与引导答复",
        "sub": "决策预设 · 问候与超范围引导",
        "x": 866,
        "y": 166,
        "tone": "green",
    },
    {
        "id": "gate_rag",
        "code": "G4",
        "label": "RAG 知识答复",
        "sub": "0.* 公开语料短答与长答引文",
        "x": 866,
        "y": 222,
        "tone": "teal",
    },
    {
        "id": "gate_clarify",
        "code": "G5",
        "label": "单次澄清追问",
        "sub": "补齐条件 · 30 分钟上下文",
        "x": 866,
        "y": 278,
        "tone": "ochre",
    },
    {
        "id": "gate_staff",
        "code": "G6",
        "label": "馆员人工工单",
        "sub": "人工核查 · 工单续接 · 异常兜底",
        "x": 866,
        "y": 334,
        "tone": "ochre",
    },
    {
        "id": "gate_emergency",
        "code": "G7",
        "label": "紧急热线直通",
        "sub": "紧急工单登记 + 热线直返",
        "x": 866,
        "y": 390,
        "tone": "rust",
    },
)

FLOW_HUB_BY_ID: Final[dict[str, dict[str, Any]]] = {h["id"]: h for h in FLOW_HUBS}
FLOW_GATE_BY_ID: Final[dict[str, dict[str, Any]]] = {g["id"]: g for g in FLOW_GATES}
FLOW_NODE_LABEL_BY_ID: Final[dict[str, str]] = {
    **{h["id"]: h["label"] for h in FLOW_HUBS},
    **{g["id"]: f'{g["code"]} {g["label"]}' for g in FLOW_GATES},
}
FLOW_NODE_CODE_BY_ID: Final[dict[str, str]] = {
    **{h["id"]: str(h["code"]) for h in FLOW_HUBS},
    **{g["id"]: str(g["code"]) for g in FLOW_GATES},
}

# Smooth cubic-Bezier airway corridors connecting hubs and gates
FLOW_EDGES: Final[tuple[dict[str, Any], ...]] = (
    # Entry trunk
    {
        "id": "e_in_flt",
        "from": "inbound",
        "to": "filter",
        "d": "M 80 220 C 126 220, 172 220, 218 220",
        "tone": "teal",
        "trunk": True,
    },
    # Filter splits
    {
        "id": "e_flt_silent",
        "from": "filter",
        "to": "gate_silent",
        "d": "M 218 220 C 258 68, 430 48, 866 54",
        "tone": "slate",
    },
    {
        "id": "e_flt_instant",
        "from": "filter",
        "to": "gate_instant",
        "d": "M 218 220 C 266 102, 392 84, 514 86 C 646 88, 760 100, 866 110",
        "tone": "green",
    },
    {
        "id": "e_flt_sch",
        "from": "filter",
        "to": "scheduler",
        "d": "M 218 220 C 268 220, 316 220, 366 220",
        "tone": "teal",
        "trunk": True,
    },
    {
        "id": "e_flt_emg",
        "from": "filter",
        "to": "gate_emergency",
        "d": "M 218 220 C 268 386, 444 406, 866 390",
        "tone": "rust",
    },
    # Scheduler splits
    {
        "id": "e_sch_t1a",
        "from": "scheduler",
        "to": "tier1a",
        "d": "M 366 220 C 402 220, 418 134, 462 134",
        "tone": "green",
    },
    {
        "id": "e_sch_t1b",
        "from": "scheduler",
        "to": "tier1b",
        "d": "M 366 220 C 436 220, 506 234, 576 234",
        "tone": "teal",
        "trunk": True,
    },
    # Tier 1a exits
    {
        "id": "e_t1a_instant",
        "from": "tier1a",
        "to": "gate_instant",
        "d": "M 462 134 C 594 134, 736 110, 866 110",
        "tone": "green",
    },
    {
        "id": "e_t1a_silent",
        "from": "tier1a",
        "to": "gate_silent",
        "d": "M 462 134 C 556 76, 704 54, 866 54",
        "tone": "slate",
    },
    # Tier 1b exits
    {
        "id": "e_t1b_silent",
        "from": "tier1b",
        "to": "gate_silent",
        "d": "M 576 234 C 652 146, 720 58, 866 54",
        "tone": "slate",
    },
    {
        "id": "e_t1b_preset",
        "from": "tier1b",
        "to": "gate_preset",
        "d": "M 576 234 C 652 182, 744 164, 866 166",
        "tone": "green",
    },
    {
        "id": "e_t1b_t2",
        "from": "tier1b",
        "to": "tier2",
        "d": "M 576 234 C 624 234, 672 234, 720 234",
        "tone": "teal",
        "trunk": True,
    },
    {
        "id": "e_t1b_clarify",
        "from": "tier1b",
        "to": "gate_clarify",
        "d": "M 576 234 C 632 294, 748 286, 866 278",
        "tone": "ochre",
    },
    {
        "id": "e_t1b_staff",
        "from": "tier1b",
        "to": "gate_staff",
        "d": "M 576 234 C 624 336, 734 340, 866 334",
        "tone": "ochre",
    },
    {
        "id": "e_t1b_emg",
        "from": "tier1b",
        "to": "gate_emergency",
        "d": "M 576 234 C 614 366, 706 390, 866 390",
        "tone": "rust",
    },
    # Tier 2 RAG exits
    {
        "id": "e_t2_rag",
        "from": "tier2",
        "to": "gate_rag",
        "d": "M 720 234 C 770 234, 816 222, 866 222",
        "tone": "teal",
    },
    {
        "id": "e_t2_clarify",
        "from": "tier2",
        "to": "gate_clarify",
        "d": "M 720 234 C 772 252, 816 278, 866 278",
        "tone": "ochre",
    },
    {
        "id": "e_t2_staff",
        "from": "tier2",
        "to": "gate_staff",
        "d": "M 720 234 C 764 296, 812 334, 866 334",
        "tone": "ochre",
    },
    {
        "id": "e_t2_emg",
        "from": "tier2",
        "to": "gate_emergency",
        "d": "M 720 234 C 756 342, 806 390, 866 390",
        "tone": "rust",
    },
)

FLOW_EDGE_BY_ID: Final[dict[str, dict[str, Any]]] = {e["id"]: e for e in FLOW_EDGES}

_STAGE_SPECS: Final[dict[str, tuple[str, str, str, tuple[str, ...], tuple[str, ...], str]]] = {
    # stage_path: (label, severity, gate_id, waypoints, edges, tone)
    "exact_alias": (
        "Tier 1 精确别名",
        "good",
        "gate_instant",
        ("inbound", "filter", "scheduler", "tier1a", "gate_instant"),
        ("e_in_flt", "e_flt_sch", "e_sch_t1a", "e_t1a_instant"),
        "green",
    ),
    "learned_exact": (
        "自学习精确词",
        "good",
        "gate_instant",
        ("inbound", "filter", "scheduler", "tier1a", "gate_instant"),
        ("e_in_flt", "e_flt_sch", "e_sch_t1a", "e_t1a_instant"),
        "green",
    ),
    "learned_regex": (
        "自学习正则",
        "good",
        "gate_instant",
        ("inbound", "filter", "scheduler", "tier1a", "gate_instant"),
        ("e_in_flt", "e_flt_sch", "e_sch_t1a", "e_t1a_instant"),
        "green",
    ),
    "learned_invalid": (
        "自学习静默忽略",
        "muted",
        "gate_silent",
        ("inbound", "filter", "scheduler", "tier1a", "gate_silent"),
        ("e_in_flt", "e_flt_sch", "e_sch_t1a", "e_t1a_silent"),
        "slate",
    ),
    "decision_preset": (
        "Tier 1 决策预设",
        "good",
        "gate_preset",
        ("inbound", "filter", "scheduler", "tier1b", "gate_preset"),
        ("e_in_flt", "e_flt_sch", "e_sch_t1b", "e_t1b_preset"),
        "green",
    ),
    "decision_greeting": (
        "决策问候引导",
        "good",
        "gate_preset",
        ("inbound", "filter", "scheduler", "tier1b", "gate_preset"),
        ("e_in_flt", "e_flt_sch", "e_sch_t1b", "e_t1b_preset"),
        "green",
    ),
    "decision_vague_complaint": (
        "模糊抱怨引导",
        "ochre",
        "gate_preset",
        ("inbound", "filter", "scheduler", "tier1b", "gate_preset"),
        ("e_in_flt", "e_flt_sch", "e_sch_t1b", "e_t1b_preset"),
        "green",
    ),
    "decision_unknown_fallback": (
        "超范围引导",
        "ochre",
        "gate_preset",
        ("inbound", "filter", "scheduler", "tier1b", "gate_preset"),
        ("e_in_flt", "e_flt_sch", "e_sch_t1b", "e_t1b_preset"),
        "green",
    ),
    "decision_case_ack_close": (
        "致谢自动结案",
        "good",
        "gate_silent",
        ("inbound", "filter", "scheduler", "tier1b", "gate_silent"),
        ("e_in_flt", "e_flt_sch", "e_sch_t1b", "e_t1b_silent"),
        "slate",
    ),
    "decision_clarify": (
        "Tier 1 单次澄清",
        "ochre",
        "gate_clarify",
        ("inbound", "filter", "scheduler", "tier1b", "gate_clarify"),
        ("e_in_flt", "e_flt_sch", "e_sch_t1b", "e_t1b_clarify"),
        "ochre",
    ),
    "decision_staff": (
        "决策转人工",
        "ochre",
        "gate_staff",
        ("inbound", "filter", "scheduler", "tier1b", "gate_staff"),
        ("e_in_flt", "e_flt_sch", "e_sch_t1b", "e_t1b_staff"),
        "ochre",
    ),
    "decision_case_followup": (
        "语义续接工单",
        "ochre",
        "gate_staff",
        ("inbound", "filter", "scheduler", "tier1b", "gate_staff"),
        ("e_in_flt", "e_flt_sch", "e_sch_t1b", "e_t1b_staff"),
        "ochre",
    ),
    "fallback_case_followup": (
        "降级续接工单",
        "ochre",
        "gate_staff",
        ("inbound", "filter", "scheduler", "tier1b", "gate_staff"),
        ("e_in_flt", "e_flt_sch", "e_sch_t1b", "e_t1b_staff"),
        "ochre",
    ),
    "reopened_closed_case_followup": (
        "追问重开工单",
        "ochre",
        "gate_staff",
        ("inbound", "filter", "scheduler", "tier1b", "gate_staff"),
        ("e_in_flt", "e_flt_sch", "e_sch_t1b", "e_t1b_staff"),
        "ochre",
    ),
    "staff_case_appended": (
        "追加已有待办",
        "ochre",
        "gate_staff",
        ("inbound", "filter", "scheduler", "tier1b", "gate_staff"),
        ("e_in_flt", "e_flt_sch", "e_sch_t1b", "e_t1b_staff"),
        "ochre",
    ),
    "clarify_limit_fallback": (
        "澄清上限兜底",
        "ochre",
        "gate_staff",
        ("inbound", "filter", "scheduler", "tier1b", "gate_staff"),
        ("e_in_flt", "e_flt_sch", "e_sch_t1b", "e_t1b_staff"),
        "ochre",
    ),
    "fallback": (
        "馆员兜底",
        "ochre",
        "gate_staff",
        ("inbound", "filter", "scheduler", "tier1b", "gate_staff"),
        ("e_in_flt", "e_flt_sch", "e_sch_t1b", "e_t1b_staff"),
        "ochre",
    ),
    "decision_emergency": (
        "决策紧急上报",
        "urgent",
        "gate_emergency",
        ("inbound", "filter", "scheduler", "tier1b", "gate_emergency"),
        ("e_in_flt", "e_flt_sch", "e_sch_t1b", "e_t1b_emg"),
        "rust",
    ),
    "tier2_short": (
        "Tier 2 简短答复",
        "good",
        "gate_rag",
        ("inbound", "filter", "scheduler", "tier1b", "tier2", "gate_rag"),
        ("e_in_flt", "e_flt_sch", "e_sch_t1b", "e_t1b_t2", "e_t2_rag"),
        "teal",
    ),
    "tier2_long": (
        "Tier 2 长答引文",
        "good",
        "gate_rag",
        ("inbound", "filter", "scheduler", "tier1b", "tier2", "gate_rag"),
        ("e_in_flt", "e_flt_sch", "e_sch_t1b", "e_t1b_t2", "e_t2_rag"),
        "teal",
    ),
    "tier2_clarify": (
        "Tier 2 单次澄清",
        "ochre",
        "gate_clarify",
        ("inbound", "filter", "scheduler", "tier1b", "tier2", "gate_clarify"),
        ("e_in_flt", "e_flt_sch", "e_sch_t1b", "e_t1b_t2", "e_t2_clarify"),
        "ochre",
    ),
    "tier2_staff": (
        "检索转人工",
        "ochre",
        "gate_staff",
        ("inbound", "filter", "scheduler", "tier1b", "tier2", "gate_staff"),
        ("e_in_flt", "e_flt_sch", "e_sch_t1b", "e_t1b_t2", "e_t2_staff"),
        "ochre",
    ),
    "tier2_fallback": (
        "检索无据兜底",
        "ochre",
        "gate_staff",
        ("inbound", "filter", "scheduler", "tier1b", "tier2", "gate_staff"),
        ("e_in_flt", "e_flt_sch", "e_sch_t1b", "e_t1b_t2", "e_t2_staff"),
        "ochre",
    ),
    "tier2_error_fallback": (
        "检索异常兜底",
        "urgent",
        "gate_staff",
        ("inbound", "filter", "scheduler", "tier1b", "tier2", "gate_staff"),
        ("e_in_flt", "e_flt_sch", "e_sch_t1b", "e_t1b_t2", "e_t2_staff"),
        "rust",
    ),
    "tier2_unavailable_fallback": (
        "检索不可用兜底",
        "urgent",
        "gate_staff",
        ("inbound", "filter", "scheduler", "tier1b", "tier2", "gate_staff"),
        ("e_in_flt", "e_flt_sch", "e_sch_t1b", "e_t1b_t2", "e_t2_staff"),
        "rust",
    ),
    "tier2_emergency": (
        "检索紧急上报",
        "urgent",
        "gate_emergency",
        ("inbound", "filter", "scheduler", "tier1b", "tier2", "gate_emergency"),
        ("e_in_flt", "e_flt_sch", "e_sch_t1b", "e_t1b_t2", "e_t2_emg"),
        "rust",
    ),
}

_FILTER_LABELS: Final[dict[str, str]] = {
    "question": "普通提问",
    "greeting": "问候直返",
    "feedback": "意见反馈",
    "gray_enroll": "白名单入组",
    "emergency": "紧急热线",
    "invalid": "无效噪音",
    "unsupported": "非文本消息",
}

_DECISION_ROUTE_ZH: Final[dict[str, str]] = {
    "public_qa": "公开咨询",
    "clarify": "补充澄清",
    "staff_action": "人工跟进",
    "staff": "人工跟进",
    "emergency": "紧急事项",
    "greeting": "读者问候",
    "vague_complaint": "模糊抱怨",
    "unknown": "超范围",
    "skipped": "已前置命中",
}

_OUTBOUND_STATUS_ZH: Final[dict[str, tuple[str, str]]] = {
    "sent": ("实发", "good"),
    "shadow": ("影子", "ochre"),
    "failed": ("失败", "urgent"),
}


def resolve_flight_plan(raw_item: Mapping[str, Any]) -> dict[str, Any]:
    """Map one sanitized inbound+triage record into a flight trajectory and gate assignment."""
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

    if fcat in ("invalid", "unsupported"):
        stage_label = "非文本忽略" if fcat == "unsupported" else "噪音忽略"
        if freason == "learned_invalid":
            stage_label = "自学习过滤"
    elif fcat == "greeting":
        gate_id = "gate_instant"
        waypoints = ("inbound", "filter", "gate_instant")
        edges = ("e_in_flt", "e_flt_instant")
        tone = "green"
        severity = "good"
        stage_label = "自学习问候直返" if freason == "learned_greeting" else "问候零延迟直返"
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
        stage_label = "白名单口令入组"
    elif fcat == "emergency":
        gate_id = "gate_emergency"
        waypoints = ("inbound", "filter", "gate_emergency")
        edges = ("e_in_flt", "e_flt_emg")
        tone = "rust"
        severity = "urgent"
        stage_label = "硬正则紧急热线"
    else:
        # Question pipeline (Scheduler -> Tier 1a / Tier 1b -> Tier 2 -> Gate)
        spec = _STAGE_SPECS.get(stage_path)
        if spec is not None:
            stage_label, severity, gate_id, waypoints, edges, tone = spec
        elif stage_path:
            # Unknown future stage code: infer gracefully without failing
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
    gate_label = f'{gate_meta["code"]} {gate_meta["label"]}' if gate_meta else "在途分诊中"
    outbound_status = str(raw_item.get("outbound_status") or "").strip().lower()
    out_label, out_cls = _OUTBOUND_STATUS_ZH.get(outbound_status, ("静默" if gate_id == "gate_silent" else "—", "muted"))

    excerpt = str(raw_item.get("excerpt") or "").strip()
    if not excerpt:
        excerpt = f"[{msg_type}]" if msg_type != "text" else "（空文本）"

    dec_route = str(raw_item.get("decision_route") or "").strip().lower()
    dec_route_label = _DECISION_ROUTE_ZH.get(dec_route, dec_route) if dec_route else ""

    return {
        "seq": seq,
        "callsign": f"FLT-{seq:04d}" if seq > 0 else "FLT-SIM",
        "time_hms": str(raw_item.get("time_hms") or "--:--:--"),
        "time_utc8": str(raw_item.get("time_utc8") or "--"),
        "reader_tag": str(raw_item.get("reader_tag") or ""),
        "msg_type": msg_type,
        "excerpt": excerpt,
        "reply_excerpt": str(raw_item.get("reply_excerpt") or ""),
        "filter_category": fcat or "question",
        "filter_label": _FILTER_LABELS.get(fcat, fcat or "提问"),
        "filter_reason": freason,
        "batch_id": raw_item.get("batch_id"),
        "batch_status": batch_status,
        "batch_message_count": int(raw_item.get("batch_message_count") or 0),
        "run_id": raw_item.get("run_id"),
        "stage_path": stage_path,
        "stage_label": stage_label,
        "severity": severity,
        "decision_route": dec_route,
        "decision_route_label": dec_route_label,
        "decision_confidence": raw_item.get("decision_confidence"),
        "duration_ms": raw_item.get("duration_ms"),
        "preset_id": str(raw_item.get("preset_id") or ""),
        "section_title": str(raw_item.get("section_title") or ""),
        "learned_rule_id": raw_item.get("learned_rule_id"),
        "clarified_already": bool(raw_item.get("clarified_already")),
        "staff_case_id": case_id,
        "outbound_status": outbound_status,
        "outbound_label": out_label,
        "outbound_cls": out_cls,
        "status": status,
        "hold_node": hold_node,
        "gate_id": gate_id,
        "gate_label": gate_label,
        "waypoints": list(waypoints),
        "waypoint_codes": [FLOW_NODE_CODE_BY_ID.get(w, w) for w in waypoints],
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

    stage_total = 0
    for raw_stage, raw_cnt in stage_counts_7d.items():
        cnt = max(0, int(raw_cnt or 0))
        if cnt <= 0:
            continue
        stage_total += cnt
        plan = resolve_flight_plan({"filter_category": "question", "stage_path": str(raw_stage)})
        _add_path(plan["edges"], plan["waypoints"], plan["gate_id"], cnt)

    # Questions still in flight or pre-triage still traverse inbound -> filter -> scheduler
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
    filter_counts = raw_data.get("filter_counts_7d")
    stage_counts = raw_data.get("stage_counts_7d")
    counts = compute_corridor_counts(
        filter_counts if isinstance(filter_counts, Mapping) else {},
        stage_counts if isinstance(stage_counts, Mapping) else {},
    )
    active_raw = raw_data.get("active_batches")
    active = active_raw if isinstance(active_raw, Mapping) else {}
    return {
        "snapshot_at_utc8": str(raw_data.get("snapshot_at_utc8") or ""),
        "latest_seq": max(0, int(raw_data.get("latest_seq") or 0)),
        "latest_run_id": max(0, int(raw_data.get("latest_run_id") or 0)),
        "active_batches": {
            "open": max(0, int(active.get("open") or 0)),
            "processing": max(0, int(active.get("processing") or 0)),
            "queued": max(0, int(active.get("queued") or 0)),
            "active_total": max(0, int(active.get("active_total") or 0)),
        },
        "counts": counts,
        "items": flights,
    }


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
        grid_lines.append(f'<line class="flow-grid-line flow-grid-line--h" x1="16" y1="{gy}" x2="{_SVG_W - 16}" y2="{gy}"/>')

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

    # 2. Bezier airway corridors (base + active flow overlay)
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

        # Position label plate cleanly separated from beacon halo and outgoing Bezier airways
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

    # 4. Destination handling gates (right column)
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
            f'aria-label="{_escape(gate["code"])} {_escape(gate["label"])}，近 7 日 {gcnt} 条（点击筛选航路）">'
            f'<rect class="flow-gate-card" x="{gx}" y="{gy - 21}" width="232" height="42" rx="7"/>'
            f'<circle class="flow-gate-dock" cx="{gx}" cy="{gy}" r="4.5"/>'
            f'<rect class="flow-gate-code-bg" x="{gx + 11}" y="{gy - 11}" width="26" height="22" rx="4"/>'
            f'<text class="flow-gate-code" x="{gx + 24}" y="{gy + 3.5}" text-anchor="middle">{_escape(gate["code"])}</text>'
            f'<text class="flow-gate-title" x="{gx + 44}" y="{gy - 3}">{_escape(gate["label"])}</text>'
            f'<text class="flow-gate-sub" x="{gx + 44}" y="{gy + 11}">{_escape(gate["sub"])}</text>'
            f'<text class="flow-gate-count" data-gate-count="{_escape(gid)}" x="{gx + 221}" y="{gy + 4}" text-anchor="end">{gcnt:,}</text>'
            "</g>"
        )

    return (
        f'<svg class="flow-radar-svg" id="flow-radar-svg" viewBox="0 0 {_SVG_W} {_SVG_H}" '
        'role="img" aria-labelledby="flow-radar-svg-title flow-radar-svg-desc">'
        "<title id=\"flow-radar-svg-title\">实时消息分流航图</title>"
        "<desc id=\"flow-radar-svg-desc\">展示微信读者消息从入站、前置过滤、合批调度、Tier 1a、Tier 1b 决策到 Tier 2 RAG 检索并最终分流至七个处理方法闸口的实时动态航路。</desc>"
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


def _render_flight_strip_rows(flights: Sequence[Mapping[str, Any]]) -> str:
    rows: list[str] = []
    for item in flights[:8]:
        seq = int(item.get("seq") or 0)
        callsign = str(item.get("callsign") or f"FLT-{seq:04d}")
        time_hms = str(item.get("time_hms") or "--:--:--")
        excerpt = str(item.get("excerpt") or "")
        wp_codes = item.get("waypoint_codes")
        wp_labels = item.get("waypoint_labels")
        route_chain = " › ".join(str(x) for x in (wp_codes if isinstance(wp_codes, Sequence) else ()))
        route_title = " → ".join(str(x) for x in (wp_labels if isinstance(wp_labels, Sequence) else ()))
        if not route_chain:
            route_chain = route_title
        dur = item.get("duration_ms")
        dur_text = f"{int(dur)}ms" if dur is not None else "—"
        stage_label = str(item.get("stage_label") or "")
        severity = str(item.get("severity") or "muted")
        if severity not in ("good", "ochre", "urgent", "muted"):
            severity = "muted"
        gate_id = str(item.get("gate_id") or "")
        out_label = str(item.get("outbound_label") or "—")
        out_cls = str(item.get("outbound_cls") or "muted")
        status = str(item.get("status") or "landed")
        in_flight_cls = " is-in-flight" if status == "in_flight" else ""

        rows.append(
            f'<li class="flow-strip-item{in_flight_cls}" data-seq="{seq}" data-gate="{_escape(gate_id)}">'
            f'<button type="button" class="flow-strip-row" data-replay-seq="{seq}">'
            f'<span class="flow-strip-callsign"><code>{_escape(callsign)}</code></span>'
            f'<time class="flow-strip-time">{_escape(time_hms)}</time>'
            f'<span class="flow-strip-msg">{_escape(excerpt)}</span>'
            f'<span class="flow-strip-chain" title="{_escape(route_title)}">{_escape(route_chain)}</span>'
            f'<span class="flow-strip-dur">{_escape(dur_text)}</span>'
            f'<span class="flow-strip-stage"><span class="badge {_escape(severity)}">{_escape(stage_label)}</span></span>'
            f'<span class="flow-strip-out"><span class="badge {_escape(out_cls)}">{_escape(out_label)}</span></span>'
            "</button>"
            "</li>"
        )
    return "".join(rows)


def render_flow_radar_panel(flow_payload: Mapping[str, Any]) -> str:
    """Render the Reading Room Live Airport Flight-Map panel for /dashboard/admin."""
    payload = dict(flow_payload) if isinstance(flow_payload, Mapping) else {}
    flights = payload.get("items") if isinstance(payload.get("items"), Sequence) else ()
    active = payload.get("active_batches") if isinstance(payload.get("active_batches"), Mapping) else {}
    active_total = max(0, int(active.get("active_total") or 0))
    latest_seq = max(0, int(payload.get("latest_seq") or 0))
    latest_run_id = max(0, int(payload.get("latest_run_id") or 0))
    snapshot_at = str(payload.get("snapshot_at_utc8") or "")

    # Keep inline seed payload compact (up to 16 recent flights, safe JSON)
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
        "items": list(flights[:16]),
    }
    seed_json = json.dumps(seed_obj, ensure_ascii=False, separators=(",", ":"))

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
        '<h2 id="flow-radar-title">实时消息分流航图</h2>'
        '<span class="flow-live-status" id="flow-live-status">'
        '<span class="flow-live-dot" aria-hidden="true"></span>'
        '<span id="flow-live-status-text">实时雷达待命</span>'
        "</span>"
        "</div>"
        '<div class="flow-controls" role="toolbar" aria-label="航图控制">'
        '<button type="button" class="button button--quiet button--xs flow-ctrl-btn" '
        'id="flow-live-toggle" aria-pressed="true" title="开启或暂停 2.5 秒增量雷达轮询">实时追踪</button>'
        '<button type="button" class="button button--quiet button--xs flow-ctrl-btn" '
        'id="flow-replay-btn" title="按顺序重放最近 5 条真实入站消息的分流轨迹">重放最近</button>'
        '<button type="button" class="button button--quiet button--xs flow-ctrl-btn" '
        'id="flow-demo-btn" title="起飞 7 架演示航机预览全部分流路径（不写入数据库）">模拟试飞</button>'
        '<button type="button" class="button button--quiet button--xs flow-ctrl-btn" '
        'id="flow-expand-btn" aria-pressed="false" title="切换全屏雷达视图（Esc 退出）">全屏雷达</button>'
        "</div>"
        "</div>"
        '<div class="flow-stage-wrap" id="flow-stage-wrap">'
        '<span class="flow-pan-hint" aria-hidden="true">左右滑动查看完整航图 →</span>'
        f"{_render_airspace_svg(payload)}"
        "</div>"
        '<div class="flow-telemetry" id="flow-telemetry" aria-live="polite">'
        '<span class="flow-telemetry-hint" id="flow-telemetry-hint">'
        "点击任意节点/闸口可高亮对应航路；点击下方任意消息行可单机重放其分流路径。"
        "</span>"
        "</div>"
        '<div class="flow-strip-wrap">'
        '<div class="flow-strip-toolbar">'
        '<h3 class="flow-strip-title">最近进港消息（航班动态）</h3>'
        '<div class="flow-strip-meta">'
        '<span class="flow-filter-chip" id="flow-node-filter-chip" hidden>'
        '<span id="flow-node-filter-text"></span>'
        '<button type="button" class="flow-filter-clear" id="flow-node-filter-clear" aria-label="清除节点筛选">×</button>'
        "</span>"
        f'<span class="period-chip" id="flow-strip-summary">在途 {active_total} · 统计口径近 7 日</span>'
        "</div>"
        "</div>"
        '<div class="flow-strip-head" aria-hidden="true">'
        "<span>航班号</span><span>时间</span><span>读者消息</span><span>分流航路</span><span>耗时</span><span>分流方法</span><span>出站</span>"
        "</div>"
        f'<ol class="flow-strip-list" id="flow-strip-list"{list_hidden}>{rows_html}</ol>'
        f'<p class="panel-note flow-empty-note" id="flow-empty-note"{empty_hidden}>'
        "当前暂无入站消息；新消息到达时将自动从左侧入站口起飞，也可点击上方「模拟试飞」预览全部 7 条处理航路。"
        "</p>"
        "</div>"
        "</section>"
    )


FLOW_EXTRA_CSS: Final[str] = """
/* ============================================================
   Live Airport Flight-Map Visualizer (.flow-*)
   Reading Room tokens only — Light / Dark / System compatible
   ============================================================ */
.flow-panel {
  display: flex;
  flex-direction: column;
  gap: 12px;
  min-width: 0;
}

.flow-panel--expanded {
  position: fixed;
  inset: 14px;
  z-index: 95;
  overflow: auto;
  box-shadow: var(--shadow-md);
  border-color: var(--rule-strong);
  background: var(--surface);
  padding: 18px 20px;
}

.flow-panel-head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 10px 14px;
}

.flow-title-group {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 10px;
  min-width: 0;
}

.flow-live-status {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 2px 9px;
  border-radius: 999px;
  font-size: 11.5px;
  line-height: 1.5;
  color: var(--green-ink);
  background: var(--green-soft);
  border: 1px solid var(--green-border);
  font-variant-numeric: tabular-nums;
}

.flow-live-status.is-paused {
  color: var(--muted);
  background: var(--surface-tint);
  border-color: var(--rule);
}

.flow-live-status.is-error {
  color: var(--rust-ink);
  background: var(--rust-soft);
  border-color: var(--rust-border);
}

.flow-live-dot {
  width: 7px;
  height: 7px;
  border-radius: 999px;
  background: var(--green);
  flex-shrink: 0;
  animation: flowLivePulse 2.2s var(--ease) infinite;
}

.flow-live-status.is-paused .flow-live-dot {
  background: var(--slate);
  animation: none;
}

.flow-live-status.is-error .flow-live-dot {
  background: var(--rust);
  animation: none;
}

@keyframes flowLivePulse {
  0%, 100% { opacity: 1; transform: scale(1); }
  50% { opacity: 0.42; transform: scale(0.84); }
}

.flow-controls {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
}

.flow-ctrl-btn[aria-pressed="true"] {
  background: var(--green-soft);
  color: var(--green-ink);
  border-color: var(--green-border);
}

/* Radar airspace canvas */
.flow-stage-wrap {
  position: relative;
  width: 100%;
  overflow-x: auto;
  overflow-y: hidden;
  -webkit-overflow-scrolling: touch;
  background: var(--surface-tint);
  border: 1px solid var(--rule);
  border-radius: var(--radius-medium);
  padding: 6px 4px;
}

.flow-radar-svg {
  display: block;
  width: 100%;
  min-width: 760px;
  height: auto;
  user-select: none;
  font-family: var(--font-sans);
}

.flow-grid-line {
  stroke: var(--rule);
  stroke-width: 0.75;
  opacity: 0.55;
}

.flow-grid-line--h {
  stroke-dasharray: 2 5;
  opacity: 0.45;
}

.flow-sector-rule {
  stroke: var(--rule-strong);
  stroke-width: 0.85;
  stroke-dasharray: 3 4;
  opacity: 0.52;
}

.flow-sector-code {
  fill: var(--muted);
  font-size: 10px;
  font-weight: 600;
  letter-spacing: 0.06em;
  font-variant-numeric: tabular-nums;
}

.flow-vor-ring {
  fill: none;
  stroke: var(--rule-strong);
  stroke-width: 0.85;
  stroke-dasharray: 4 6;
  opacity: 0.36;
}

.flow-vor-ring--outer {
  stroke-dasharray: 2 8;
  opacity: 0.24;
}

.flow-vor-axis {
  stroke: var(--rule-strong);
  stroke-width: 0.75;
  opacity: 0.35;
}

/* Corridors (airways) */
.flow-corridor-base {
  fill: none;
  stroke: var(--rule-strong);
  stroke-linecap: round;
  opacity: 0.48;
  transition: opacity 220ms var(--ease), stroke-width 220ms var(--ease), stroke 220ms var(--ease);
}

.flow-corridor.is-busy .flow-corridor-base {
  opacity: 0.76;
}

.flow-corridor--green.is-busy .flow-corridor-base { stroke: var(--green-border); }
.flow-corridor--teal.is-busy .flow-corridor-base { stroke: var(--teal-border); }
.flow-corridor--ochre.is-busy .flow-corridor-base { stroke: var(--ochre-border); }
.flow-corridor--rust.is-busy .flow-corridor-base { stroke: var(--rust-border); }
.flow-corridor--slate.is-busy .flow-corridor-base { stroke: var(--rule-strong); }

.flow-corridor-flow {
  fill: none;
  stroke: transparent;
  stroke-linecap: round;
  stroke-dasharray: 5 14;
  opacity: 0;
  transition: opacity 220ms var(--ease), stroke 220ms var(--ease);
}

.flow-corridor.is-busy .flow-corridor-flow {
  opacity: 0.5;
  animation: flowAirwayDrift 3.6s linear infinite;
}

.flow-corridor--green.is-busy .flow-corridor-flow { stroke: var(--green); }
.flow-corridor--teal.is-busy .flow-corridor-flow { stroke: var(--teal); }
.flow-corridor--ochre.is-busy .flow-corridor-flow { stroke: var(--ochre); }
.flow-corridor--rust.is-busy .flow-corridor-flow { stroke: var(--rust); }
.flow-corridor--slate.is-busy .flow-corridor-flow { stroke: var(--slate); }

.flow-corridor.is-hot .flow-corridor-base,
.flow-corridor.is-selected .flow-corridor-base {
  opacity: 0.96;
  stroke-width: 2.7;
}

.flow-corridor--green.is-hot .flow-corridor-base,
.flow-corridor--green.is-selected .flow-corridor-base { stroke: var(--green); }
.flow-corridor--teal.is-hot .flow-corridor-base,
.flow-corridor--teal.is-selected .flow-corridor-base { stroke: var(--teal); }
.flow-corridor--ochre.is-hot .flow-corridor-base,
.flow-corridor--ochre.is-selected .flow-corridor-base { stroke: var(--ochre); }
.flow-corridor--rust.is-hot .flow-corridor-base,
.flow-corridor--rust.is-selected .flow-corridor-base { stroke: var(--rust); }
.flow-corridor--slate.is-hot .flow-corridor-base,
.flow-corridor--slate.is-selected .flow-corridor-base { stroke: var(--slate); }

.flow-corridor.is-dimmed .flow-corridor-base { opacity: 0.14; }
.flow-corridor.is-dimmed .flow-corridor-flow { opacity: 0.05; }

@keyframes flowAirwayDrift {
  from { stroke-dashoffset: 38; }
  to { stroke-dashoffset: 0; }
}

/* Waypoint hubs */
.flow-hub {
  cursor: pointer;
  outline: none;
}

.flow-hub-halo {
  fill: var(--surface);
  stroke: var(--rule-strong);
  stroke-width: 1.5;
  transition: stroke 180ms var(--ease), fill 180ms var(--ease);
}

.flow-hub--green .flow-hub-halo { stroke: var(--green-border); }
.flow-hub--teal .flow-hub-halo { stroke: var(--teal-border); }

.flow-hub-core {
  fill: var(--teal);
  transition: transform 180ms var(--ease), fill 180ms var(--ease);
}

.flow-hub--green .flow-hub-core { fill: var(--green); }

.flow-hub-stem {
  stroke: var(--rule-strong);
  stroke-width: 1;
  opacity: 0.72;
}

.flow-hub-plate {
  fill: var(--surface);
  stroke: var(--rule);
  stroke-width: 1;
  transition: stroke 180ms var(--ease), fill 180ms var(--ease);
}

.flow-hub-title {
  fill: var(--ink);
  font-size: 11.5px;
  font-weight: 600;
}

.flow-hub-sub {
  fill: var(--muted);
  font-size: 9.5px;
}

.flow-hub.is-lit .flow-hub-halo,
.flow-hub.is-selected .flow-hub-halo,
.flow-hub:focus-visible .flow-hub-halo {
  stroke: var(--green);
  stroke-width: 2.2;
}

.flow-hub.is-lit .flow-hub-plate,
.flow-hub.is-selected .flow-hub-plate,
.flow-hub:focus-visible .flow-hub-stem {
  stroke: var(--rule-strong);
  stroke-width: 1;
  opacity: 0.72;
}

.flow-hub-plate {
  stroke: var(--teal);
  fill: var(--teal-soft);
}

.flow-hub.is-dimmed { opacity: 0.38; }

.flow-hold-orbit {
  fill: none;
  stroke: var(--teal-border);
  stroke-width: 1.1;
  stroke-dasharray: 3 4;
  opacity: 0.35;
}

.flow-hold-orbit.is-holding {
  stroke: var(--teal);
  opacity: 0.85;
  animation: flowOrbitSpin 6s linear infinite;
  transform-box: fill-box;
  transform-origin: center;
}

@keyframes flowOrbitSpin {
  from { transform: rotate(0deg); }
  to { transform: rotate(360deg); }
}

.flow-active-pill rect {
  fill: var(--teal-soft);
  stroke: var(--teal-border);
  stroke-width: 1;
}

.flow-active-pill text {
  fill: var(--ink);
  font-size: 9.5px;
  font-weight: 600;
  font-variant-numeric: tabular-nums;
}

/* Terminal Handling Gates */
.flow-gate {
  cursor: pointer;
  outline: none;
  transition: opacity 180ms var(--ease);
}

.flow-gate.is-dimmed { opacity: 0.38; }

.flow-gate-card {
  fill: var(--surface);
  stroke: var(--rule);
  stroke-width: 1;
  transition: stroke 180ms var(--ease), fill 180ms var(--ease);
}

.flow-gate-dock {
  fill: var(--slate);
  stroke: var(--surface);
  stroke-width: 1.5;
}

.flow-gate--green .flow-gate-dock { fill: var(--green); }
.flow-gate--teal .flow-gate-dock { fill: var(--teal); }
.flow-gate--ochre .flow-gate-dock { fill: var(--ochre); }
.flow-gate--rust .flow-gate-dock { fill: var(--rust); }

.flow-gate-code-bg {
  fill: var(--surface-tint);
  stroke: var(--rule);
  stroke-width: 0.85;
}

.flow-gate--green .flow-gate-code-bg { fill: var(--green-soft); stroke: var(--green-border); }
.flow-gate--teal .flow-gate-code-bg { fill: var(--teal-soft); stroke: var(--teal-border); }
.flow-gate--ochre .flow-gate-code-bg { fill: var(--ochre-soft); stroke: var(--ochre-border); }
.flow-gate--rust .flow-gate-code-bg { fill: var(--rust-soft); stroke: var(--rust-border); }

.flow-gate-code {
  fill: var(--ink);
  font-size: 10px;
  font-weight: 700;
  font-variant-numeric: tabular-nums;
}

.flow-gate--green .flow-gate-code { fill: var(--green-ink); }
.flow-gate--ochre .flow-gate-code { fill: var(--ochre-ink); }
.flow-gate--rust .flow-gate-code { fill: var(--rust-ink); }

.flow-gate-title {
  fill: var(--ink);
  font-size: 11.5px;
  font-weight: 600;
}

.flow-gate-sub {
  fill: var(--muted);
  font-size: 9.5px;
}

.flow-gate-count {
  fill: var(--ink);
  font-size: 13px;
  font-weight: 700;
  font-variant-numeric: tabular-nums;
}

.flow-gate.is-landing .flow-gate-card,
.flow-gate.is-selected .flow-gate-card,
.flow-gate:focus-visible .flow-gate-card {
  stroke-width: 1.8;
}

.flow-gate--green.is-landing .flow-gate-card,
.flow-gate--green.is-selected .flow-gate-card { stroke: var(--green); fill: var(--green-soft); }
.flow-gate--teal.is-landing .flow-gate-card,
.flow-gate--teal.is-selected .flow-gate-card { stroke: var(--teal); fill: var(--teal-soft); }
.flow-gate--ochre.is-landing .flow-gate-card,
.flow-gate--ochre.is-selected .flow-gate-card { stroke: var(--ochre); fill: var(--ochre-soft); }
.flow-gate--rust.is-landing .flow-gate-card,
.flow-gate--rust.is-selected .flow-gate-card { stroke: var(--rust); fill: var(--rust-soft); }
.flow-gate--slate.is-landing .flow-gate-card,
.flow-gate--slate.is-selected .flow-gate-card { stroke: var(--slate); fill: var(--surface-hover); }

@media (hover: hover) {
  .flow-gate:hover .flow-gate-card,
  .flow-hub:hover .flow-hub-stem {
  stroke: var(--rule-strong);
  stroke-width: 1;
  opacity: 0.72;
}

.flow-hub-plate {
    stroke: var(--rule-strong);
  }
}

/* Aircraft, contrails, and radar pulse rings */
.flow-contrail {
  fill: none;
  stroke-width: 2.6;
  stroke-linecap: round;
  stroke-linejoin: round;
  opacity: 0.72;
}

.flow-contrail--green { stroke: var(--green); }
.flow-contrail--teal { stroke: var(--teal); }
.flow-contrail--ochre { stroke: var(--ochre); }
.flow-contrail--rust { stroke: var(--rust); }
.flow-contrail--slate { stroke: var(--slate); }

.flow-plane-shape {
  stroke: var(--surface);
  stroke-width: 1.1;
  stroke-linejoin: round;
}

.flow-plane--green .flow-plane-shape { fill: var(--green); }
.flow-plane--teal .flow-plane-shape { fill: var(--teal); }
.flow-plane--ochre .flow-plane-shape { fill: var(--ochre); }
.flow-plane--rust .flow-plane-shape { fill: var(--rust); }
.flow-plane--slate .flow-plane-shape { fill: var(--slate); }

.flow-plane-tag-bg {
  fill: var(--surface);
  stroke: var(--rule-strong);
  stroke-width: 0.9;
  opacity: 0.95;
}

.flow-plane-tag-text {
  fill: var(--ink);
  font-size: 9.5px;
  font-weight: 600;
  font-variant-numeric: tabular-nums;
}

.flow-pulse-ring {
  fill: none;
  stroke-width: 1.8;
}

.flow-pulse-ring--green { stroke: var(--green); }
.flow-pulse-ring--teal { stroke: var(--teal); }
.flow-pulse-ring--ochre { stroke: var(--ochre); }
.flow-pulse-ring--rust { stroke: var(--rust); }
.flow-pulse-ring--slate { stroke: var(--slate); }

/* Active / Selected Flight Telemetry Bar */
.flow-telemetry {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 8px 14px;
  padding: 9px 12px;
  background: var(--surface-tint);
  border: 1px solid var(--rule);
  border-radius: var(--radius-small);
  font-size: 12px;
  line-height: 1.45;
  color: var(--body-ink);
  min-height: 38px;
}

.flow-telemetry-hint {
  color: var(--muted);
}

.flow-telemetry-main {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px 10px;
  min-width: 0;
  flex: 1 1 420px;
}

.flow-telemetry-code {
  font-weight: 700;
  color: var(--ink);
  font-variant-numeric: tabular-nums;
}

.flow-telemetry-chain {
  color: var(--ink);
  font-weight: 500;
}

.flow-telemetry-meta {
  color: var(--muted);
  font-variant-numeric: tabular-nums;
}

.flow-telemetry-actions {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
  flex-shrink: 0;
}

/* Airport Flight Strip (Live Arrivals List) */
.flow-strip-wrap {
  display: flex;
  flex-direction: column;
  gap: 6px;
  min-width: 0;
}

.flow-strip-toolbar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}

.flow-strip-title {
  margin: 0;
  font-size: 12.5px;
  font-weight: 600;
  color: var(--ink);
}

.flow-strip-meta {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.flow-filter-chip {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 2px 8px;
  border-radius: 999px;
  font-size: 11.5px;
  background: var(--teal-soft);
  border: 1px solid var(--teal-border);
  color: var(--ink);
}

.flow-filter-clear {
  appearance: none;
  border: none;
  background: transparent;
  color: var(--muted);
  cursor: pointer;
  font-size: 13px;
  line-height: 1;
  padding: 0 2px;
}

.flow-pan-hint {
  display: none;
}

@media (max-width: 780px) {
  .flow-pan-hint {
    display: inline-block;
    font-size: 11px;
    color: var(--muted);
    padding: 2px 8px 4px;
  }
}

.flow-strip-head {
  display: grid;
  grid-template-columns: 78px 66px minmax(140px, 1.3fr) minmax(176px, 1.15fr) 58px 116px 54px;
  gap: 8px;
  padding: 4px 10px;
  font-size: 11px;
  color: var(--muted);
  border-bottom: 1px solid var(--rule);
}

.flow-strip-list {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  max-height: 304px;
  overflow-y: auto;
}

.flow-strip-item {
  border-bottom: 1px solid var(--rule);
}

.flow-strip-item:last-child {
  border-bottom: none;
}

.flow-strip-row {
  appearance: none;
  width: 100%;
  border: none;
  background: transparent;
  text-align: left;
  cursor: pointer;
  display: grid;
  grid-template-columns: 78px 66px minmax(140px, 1.3fr) minmax(176px, 1.15fr) 58px 116px 54px;
  gap: 8px;
  align-items: center;
  padding: 7px 10px;
  font-family: var(--font-sans);
  font-size: 12px;
  color: var(--body-ink);
  transition: background-color 140ms var(--ease);
}

.flow-strip-row:focus-visible {
  outline: 2px solid var(--green);
  outline-offset: -2px;
}

@media (hover: hover) {
  .flow-strip-row:hover {
    background: var(--surface-hover);
  }
}

.flow-strip-item.is-active .flow-strip-row {
  background: var(--teal-soft);
}

.flow-strip-item.is-in-flight .flow-strip-callsign code {
  color: var(--teal);
  font-weight: 700;
}

.flow-strip-callsign code {
  font-size: 11px;
  font-variant-numeric: tabular-nums;
  color: var(--ink);
}

.flow-strip-time,
.flow-strip-dur {
  font-size: 11.5px;
  color: var(--muted);
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}

.flow-strip-msg,
.flow-strip-chain {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  min-width: 0;
}

.flow-strip-msg {
  color: var(--ink);
}

.flow-strip-chain {
  font-size: 11px;
  font-family: ui-monospace, "SFMono-Regular", Menlo, Consolas, monospace;
  font-variant-numeric: tabular-nums;
  letter-spacing: 0.01em;
  color: var(--muted);
}

.flow-strip-stage,
.flow-strip-out {
  display: inline-flex;
  align-items: center;
}

.flow-empty-note {
  margin: 6px 0 2px;
}

@media (max-width: 960px) {
  .flow-strip-head {
    display: none;
  }
  .flow-strip-row {
    grid-template-columns: auto auto 1fr;
    gap: 4px 8px;
    padding: 8px 6px;
  }
  .flow-strip-msg {
    grid-column: 1 / -1;
    white-space: normal;
  }
  .flow-strip-chain {
    grid-column: 1 / -1;
    white-space: normal;
  }
  .flow-strip-dur {
    justify-self: end;
  }
}

@media (prefers-reduced-motion: reduce) {
  .flow-live-dot,
  .flow-corridor.is-busy .flow-corridor-flow,
  .flow-hold-orbit.is-holding {
    animation: none !important;
  }
}
"""


FLOW_SCRIPT: Final[str] = (
    "(function(){"
    "var NS='http://www.w3.org/2000/svg';"
    "var PLANE_D='M 9.2 0 L 2.2 -2.1 L -3.4 -8.2 L -5.2 -7.4 L -2.1 -1.9 L -6.8 -1.4 L -8.6 -3.8 L -9.8 -3.3 L -8.4 0 L -9.8 3.3 L -8.6 3.8 L -6.8 1.4 L -2.1 1.9 L -5.2 7.4 L -3.4 8.2 L 2.2 2.1 Z';"
    "var SIM_FLIGHTS=["
    "{seq:0,callsign:'SIM-01',time_hms:'试飞',excerpt:'你好在吗',filter_label:'问候直返',stage_label:'问候零延迟直返',severity:'good',outbound_label:'实发',outbound_cls:'good',duration_ms:12,gate_id:'gate_instant',gate_label:'G2 零延迟直返',waypoints:['inbound','filter','gate_instant'],waypoint_codes:['IN','FLT','G2'],waypoint_labels:['微信入站','前置过滤','G2 零延迟直返'],edges:['e_in_flt','e_flt_instant'],tone:'green',status:'landed',simulated:true},"
    "{seq:0,callsign:'SIM-02',time_hms:'试飞',excerpt:'图书馆几点开门？',filter_label:'普通提问',stage_label:'Tier 1 精确别名',severity:'good',preset_id:'preset_hours',outbound_label:'实发',outbound_cls:'good',duration_ms:18,gate_id:'gate_instant',gate_label:'G2 零延迟直返',waypoints:['inbound','filter','scheduler','tier1a','gate_instant'],waypoint_codes:['IN','FLT','SCH','T1A','G2'],waypoint_labels:['微信入站','前置过滤','合批调度','Tier 1a 快道','G2 零延迟直返'],edges:['e_in_flt','e_flt_sch','e_sch_t1a','e_t1a_instant'],tone:'green',status:'landed',simulated:true},"
    "{seq:0,callsign:'SIM-03',time_hms:'试飞',excerpt:'手机上怎么把借的书延长借期',filter_label:'普通提问',stage_label:'Tier 1 决策预设',severity:'good',decision_route_label:'公开咨询',decision_confidence:0.94,preset_id:'preset_renew',outbound_label:'实发',outbound_cls:'good',duration_ms:860,gate_id:'gate_preset',gate_label:'G3 预设与引导答复',waypoints:['inbound','filter','scheduler','tier1b','gate_preset'],waypoint_codes:['IN','FLT','SCH','T1B','G3'],waypoint_labels:['微信入站','前置过滤','合批调度','Tier 1b 决策','G3 预设与引导答复'],edges:['e_in_flt','e_flt_sch','e_sch_t1b','e_t1b_preset'],tone:'green',status:'landed',simulated:true},"
    "{seq:0,callsign:'SIM-04',time_hms:'试飞',excerpt:'研讨室最多能预约几个小时？',filter_label:'普通提问',stage_label:'Tier 2 简短答复',severity:'good',decision_route_label:'公开咨询',decision_confidence:0.91,section_title:'研讨室预约规则',outbound_label:'实发',outbound_cls:'good',duration_ms:1420,gate_id:'gate_rag',gate_label:'G4 RAG 知识答复',waypoints:['inbound','filter','scheduler','tier1b','tier2','gate_rag'],waypoint_codes:['IN','FLT','SCH','T1B','T2','G4'],waypoint_labels:['微信入站','前置过滤','合批调度','Tier 1b 决策','Tier 2 RAG','G4 RAG 知识答复'],edges:['e_in_flt','e_flt_sch','e_sch_t1b','e_t1b_t2','e_t2_rag'],tone:'teal',status:'landed',simulated:true},"
    "{seq:0,callsign:'SIM-05',time_hms:'试飞',excerpt:'这个怎么办理啊',filter_label:'普通提问',stage_label:'Tier 1 单次澄清',severity:'ochre',decision_route_label:'补充澄清',decision_confidence:0.86,outbound_label:'实发',outbound_cls:'good',duration_ms:940,gate_id:'gate_clarify',gate_label:'G5 单次澄清追问',waypoints:['inbound','filter','scheduler','tier1b','gate_clarify'],waypoint_codes:['IN','FLT','SCH','T1B','G5'],waypoint_labels:['微信入站','前置过滤','合批调度','Tier 1b 决策','G5 单次澄清追问'],edges:['e_in_flt','e_flt_sch','e_sch_t1b','e_t1b_clarify'],tone:'ochre',status:'landed',simulated:true},"
    "{seq:0,callsign:'SIM-06',time_hms:'试飞',excerpt:'我的借阅证扣费有误麻烦查一下',filter_label:'普通提问',stage_label:'决策转人工',severity:'ochre',decision_route_label:'人工跟进',decision_confidence:0.95,outbound_label:'影子',outbound_cls:'ochre',duration_ms:980,gate_id:'gate_staff',gate_label:'G6 馆员人工工单',waypoints:['inbound','filter','scheduler','tier1b','gate_staff'],waypoint_codes:['IN','FLT','SCH','T1B','G6'],waypoint_labels:['微信入站','前置过滤','合批调度','Tier 1b 决策','G6 馆员人工工单'],edges:['e_in_flt','e_flt_sch','e_sch_t1b','e_t1b_staff'],tone:'ochre',status:'landed',simulated:true},"
    "{seq:0,callsign:'SIM-07',time_hms:'试飞',excerpt:'二楼东侧有同学晕倒需要急救',filter_label:'紧急热线',stage_label:'硬正则紧急热线',severity:'urgent',outbound_label:'实发',outbound_cls:'good',duration_ms:9,gate_id:'gate_emergency',gate_label:'G7 紧急热线直通',waypoints:['inbound','filter','gate_emergency'],waypoint_codes:['IN','FLT','G7'],waypoint_labels:['微信入站','前置过滤','G7 紧急热线直通'],edges:['e_in_flt','e_flt_emg'],tone:'rust',status:'landed',simulated:true}"
    "];"
    "var pollTimer=null,rafId=0,simTimers=[],bootTimers=[],mountedPanel=null;"
    "function clearTimers(arr){while(arr.length){clearTimeout(arr.pop());}}"
    "function stopAll(){"
    "if(pollTimer){clearInterval(pollTimer);pollTimer=null;}"
    "if(rafId){cancelAnimationFrame(rafId);rafId=0;}"
    "clearTimers(simTimers);clearTimers(bootTimers);"
    "}"
    "function elNS(tag,cls){var n=document.createElementNS(NS,tag);if(cls)n.setAttribute('class',cls);return n;}"
    "function mk(tag,cls,txt){var n=document.createElement(tag);if(cls)n.className=cls;if(txt!==undefined&&txt!==null)n.textContent=String(txt);return n;}"
    "function reducedMotion(){try{return !!(window.matchMedia&&window.matchMedia('(prefers-reduced-motion: reduce)').matches);}catch(e){return false;}}"
    "function init(){"
    "var panel=document.getElementById('flow-radar-panel');"
    "if(!panel||panel===mountedPanel)return;"
    "stopAll();mountedPanel=panel;"
    "var svg=document.getElementById('flow-radar-svg');"
    "var trailsLayer=document.getElementById('flow-trails-layer');"
    "var pulsesLayer=document.getElementById('flow-pulses-layer');"
    "var aircraftLayer=document.getElementById('flow-aircraft-layer');"
    "var stripList=document.getElementById('flow-strip-list');"
    "var emptyNote=document.getElementById('flow-empty-note');"
    "var telemetryEl=document.getElementById('flow-telemetry');"
    "var statusWrap=document.getElementById('flow-live-status');"
    "var statusText=document.getElementById('flow-live-status-text');"
    "var summaryChip=document.getElementById('flow-strip-summary');"
    "var liveBtn=document.getElementById('flow-live-toggle');"
    "var replayBtn=document.getElementById('flow-replay-btn');"
    "var demoBtn=document.getElementById('flow-demo-btn');"
    "var expandBtn=document.getElementById('flow-expand-btn');"
    "var filterChip=document.getElementById('flow-node-filter-chip');"
    "var filterText=document.getElementById('flow-node-filter-text');"
    "var filterClear=document.getElementById('flow-node-filter-clear');"
    "if(!svg||!trailsLayer||!pulsesLayer||!aircraftLayer)return;"
    "var feedUrl=panel.getAttribute('data-feed-url')||'/dashboard/admin/flow/feed';"
    "var seed={latest_seq:0,latest_run_id:0,active_batches:{active_total:0},counts:{gates:{},edges:{}},items:[]};"
    "try{var raw=panel.getAttribute('data-seed');if(raw)seed=JSON.parse(raw);}catch(e){}"
    "var latestSeq=Number(seed.latest_seq||0);"
    "var latestRunId=Number(seed.latest_run_id||0);"
    "var flightsBySeq=Object.create(null);"
    "var flightOrder=[];"
    "var activeFlights=[];"
    "var pulses=[];"
    "var liveOn=true,inFlightPoll=false,selectedNode='',selectedSeq=null;"
    "var pathCache=Object.create(null),nodePos=Object.create(null),edgeMeta=Object.create(null);"
    "[].slice.call(svg.querySelectorAll('.flow-corridor')).forEach(function(g){"
    "var eid=g.getAttribute('data-edge');"
    "var p=g.querySelector('.flow-corridor-base');"
    "if(eid&&p){pathCache[eid]=p;edgeMeta[eid]={g:g,from:g.getAttribute('data-from')||'',to:g.getAttribute('data-to')||''};}"
    "});"
    "[].slice.call(svg.querySelectorAll('[data-node]')).forEach(function(g){"
    "var nid=g.getAttribute('data-node');"
    "if(nid)nodePos[nid]={g:g,x:parseFloat(g.getAttribute('data-x')||'0'),y:parseFloat(g.getAttribute('data-y')||'0')};"
    "});"
    "function upsertFlight(item){"
    "if(!item||!item.seq)return;"
    "var k=String(item.seq);"
    "var existed=!!flightsBySeq[k];"
    "flightsBySeq[k]=item;"
    "if(!existed){flightOrder.unshift(item.seq);if(flightOrder.length>32){var drop=flightOrder.pop();delete flightsBySeq[String(drop)];}}"
    "}"
    "(seed.items||[]).forEach(function(it){if(it&&it.seq){flightsBySeq[String(it.seq)]=it;flightOrder.push(it.seq);}});"
    "function setLiveState(kind,text){"
    "if(!statusWrap||!statusText)return;"
    "statusWrap.classList.toggle('is-paused',kind==='paused');"
    "statusWrap.classList.toggle('is-error',kind==='error');"
    "statusText.textContent=text;"
    "}"
    "function updateCountsUI(counts,activeBatches){"
    "if(counts&&counts.gates){"
    "Object.keys(counts.gates).forEach(function(gid){"
    "var el=svg.querySelector('[data-gate-count=\"'+gid+'\"]');"
    "if(el)el.textContent=Number(counts.gates[gid]||0).toLocaleString();"
    "});"
    "}"
    "if(counts&&counts.edges){"
    "var maxE=0;Object.keys(counts.edges).forEach(function(k){var v=Number(counts.edges[k]||0);if(v>maxE)maxE=v;});"
    "Object.keys(counts.edges).forEach(function(eid){"
    "var em=edgeMeta[eid];if(!em)return;"
    "var v=Number(counts.edges[eid]||0);"
    "em.g.classList.toggle('is-busy',v>0);"
    "var p=pathCache[eid];if(p&&maxE>0&&v>0){p.setAttribute('stroke-width',(1.35+(v/maxE)*2.0).toFixed(2));}"
    "});"
    "}"
    "if(activeBatches){"
    "var tot=Number(activeBatches.active_total||0);"
    "var pill=svg.querySelector('[data-active-pill=\"scheduler\"]');"
    "var cntEl=svg.querySelector('[data-active-count=\"scheduler\"]');"
    "var holdEl=svg.querySelector('[data-hold-ring=\"scheduler\"]');"
    "if(cntEl)cntEl.textContent='在途 '+tot;"
    "if(pill)pill.setAttribute('opacity',tot>0?'1':'0');"
    "if(holdEl)holdEl.classList.toggle('is-holding',tot>0);"
    "if(summaryChip)summaryChip.textContent='在途 '+tot+' · 统计口径近 7 日';"
    "}"
    "}"
    "function showTelemetry(item){"
    "if(!telemetryEl||!item)return;"
    "while(telemetryEl.firstChild)telemetryEl.removeChild(telemetryEl.firstChild);"
    "var main=mk('div','flow-telemetry-main');"
    "var cs=mk('code','flow-telemetry-code',item.callsign||('FLT-'+item.seq));"
    "main.appendChild(cs);"
    "var sev=item.severity||'muted';"
    "if(sev!=='good'&&sev!=='ochre'&&sev!=='urgent')sev='muted';"
    "main.appendChild(mk('span','badge '+sev,item.stage_label||'分流中'));"
    "var chain=(item.waypoint_labels||[]).join(' → ');"
    "if(chain)main.appendChild(mk('span','flow-telemetry-chain',chain));"
    "var metaParts=[];"
    "if(item.excerpt)metaParts.push('「'+item.excerpt+'」');"
    "if(item.decision_route_label){"
    "var dr=item.decision_route_label;"
    "if(item.decision_confidence!==null&&item.decision_confidence!==undefined)dr+=' '+Number(item.decision_confidence).toFixed(2);"
    "metaParts.push('决策:'+dr);"
    "}"
    "if(item.preset_id)metaParts.push('预设:'+item.preset_id);"
    "if(item.section_title)metaParts.push('出处《'+item.section_title+'》');"
    "if(item.duration_ms!==null&&item.duration_ms!==undefined)metaParts.push(Number(item.duration_ms)+'ms');"
    "if(item.outbound_label&&item.outbound_label!=='—')metaParts.push('出站:'+item.outbound_label);"
    "if(item.simulated)metaParts.push('演示模拟航机');"
    "if(metaParts.length)main.appendChild(mk('span','flow-telemetry-meta',metaParts.join(' · ')));"
    "telemetryEl.appendChild(main);"
    "if(!item.simulated&&item.seq>0){"
    "var acts=mk('div','flow-telemetry-actions');"
    "var logA=mk('a','button button--quiet button--xs','运行日志');"
    "logA.setAttribute('href','/dashboard/admin/logs?seq='+encodeURIComponent(String(item.seq))+'&order=asc');"
    "acts.appendChild(logA);"
    "if(item.staff_case_id){"
    "var cA=mk('a','button button--quiet button--xs','工单 #'+item.staff_case_id);"
    "cA.setAttribute('href','/dashboard/librarian?view=cases&focus_case='+encodeURIComponent(String(item.staff_case_id))+'#case-'+encodeURIComponent(String(item.staff_case_id)));"
    "acts.appendChild(cA);"
    "}"
    "telemetryEl.appendChild(acts);"
    "}"
    "}"
    "function applyNodeSelection(nid){"
    "selectedNode=(selectedNode===nid)?'':nid;"
    "var hasSel=!!selectedNode;"
    "var connectedNodes=Object.create(null);"
    "if(hasSel)connectedNodes[selectedNode]=1;"
    "Object.keys(edgeMeta).forEach(function(eid){"
    "var em=edgeMeta[eid];"
    "var hit=hasSel&&(em.from===selectedNode||em.to===selectedNode);"
    "if(hit){connectedNodes[em.from]=1;connectedNodes[em.to]=1;}"
    "em.g.classList.toggle('is-selected',hit);"
    "em.g.classList.toggle('is-dimmed',hasSel&&!hit);"
    "});"
    "Object.keys(nodePos).forEach(function(k){"
    "var g=nodePos[k].g;"
    "g.classList.toggle('is-selected',hasSel&&k===selectedNode);"
    "g.classList.toggle('is-dimmed',hasSel&&!connectedNodes[k]);"
    "});"
    "if(filterChip&&filterText){"
    "if(hasSel){"
    "var titleEl=nodePos[selectedNode]&&nodePos[selectedNode].g.querySelector('.flow-gate-title,.flow-hub-title');"
    "filterText.textContent='筛选节点：'+(titleEl?titleEl.textContent:selectedNode);"
    "filterChip.hidden=false;"
    "}else{filterChip.hidden=true;}"
    "}"
    "renderStrip();"
    "}"
    "function highlightStaticRoute(item){"
    "Object.keys(edgeMeta).forEach(function(eid){edgeMeta[eid].g.classList.remove('is-hot');});"
    "Object.keys(nodePos).forEach(function(k){nodePos[k].g.classList.remove('is-lit','is-landing');});"
    "if(!item)return;"
    "(item.edges||[]).forEach(function(eid){if(edgeMeta[eid])edgeMeta[eid].g.classList.add('is-hot');});"
    "(item.waypoints||[]).forEach(function(nid){if(nodePos[nid])nodePos[nid].g.classList.add('is-lit');});"
    "if(item.gate_id&&nodePos[item.gate_id])nodePos[item.gate_id].g.classList.add('is-landing');"
    "}"
    "function spawnPulse(nodeId,tone){"
    "var np=nodePos[nodeId];if(!np||reducedMotion())return;"
    "var c=elNS('circle','flow-pulse-ring flow-pulse-ring--'+(tone||'teal'));"
    "c.setAttribute('cx',String(np.x));c.setAttribute('cy',String(np.y));c.setAttribute('r','6');"
    "pulsesLayer.appendChild(c);"
    "pulses.push({el:c,start:performance.now(),dur:680});"
    "if(np.g.classList.contains('flow-gate')){"
    "np.g.classList.add('is-landing');"
    "setTimeout(function(){np.g.classList.remove('is-landing');},950);"
    "}else{"
    "np.g.classList.add('is-lit');"
    "setTimeout(function(){np.g.classList.remove('is-lit');},580);"
    "}"
    "ensureLoop();"
    "}"
    "function tagLabel(item){"
    "var cs=item.callsign||'FLT';"
    "var codes=item.waypoint_codes;"
    "var dest=(item.status==='in_flight')?'在途':(codes&&codes.length?codes[codes.length-1]:'');"
    "return dest?(cs+' · '+dest):cs;"
    "}"
    "function launchFlight(item,opts){"
    "opts=opts||{};"
    "if(!item||!item.edges||!item.edges.length)return;"
    "if(opts.focus){selectedSeq=item.seq||null;showTelemetry(item);renderStrip();}"
    "if(reducedMotion()){highlightStaticRoute(item);if(!opts.quiet)showTelemetry(item);return;}"
    "if(item.seq){"
    "for(var i=0;i<activeFlights.length;i++){"
    "if(activeFlights[i].seq===item.seq&&!activeFlights[i].done&&item.status==='landed'){"
    "var af=activeFlights[i];"
    "var wasHolding=af.holding;"
    "af.holding=false;af.item=item;"
    "if(wasHolding){"
    "var nextSegs=[];"
    "for(var j=af.edgesDone;j<item.edges.length;j++){"
    "var p=pathCache[item.edges[j]];if(p)nextSegs.push({eid:item.edges[j],path:p,len:p.getTotalLength(),to:(edgeMeta[item.edges[j]]&&edgeMeta[item.edges[j]].to)||''});"
    "}"
    "af.segs=nextSegs;af.segIdx=0;af.segStart=performance.now();"
    "}else{"
    "for(var k=af.segs.length;k<item.edges.length;k++){"
    "var pk=pathCache[item.edges[k]];if(pk)af.segs.push({eid:item.edges[k],path:pk,len:pk.getTotalLength(),to:(edgeMeta[item.edges[k]]&&edgeMeta[item.edges[k]].to)||''});"
    "}"
    "}"
    "af.tone=item.tone||af.tone;af.updateTone(af.tone);"
    "if(af.tagText)af.tagText.textContent=tagLabel(item);"
    "showTelemetry(item);ensureLoop();return;"
    "}"
    "}"
    "}"
    "var segs=[];"
    "item.edges.forEach(function(eid){"
    "var p=pathCache[eid];"
    "if(p)segs.push({eid:eid,path:p,len:p.getTotalLength(),to:(edgeMeta[eid]&&edgeMeta[eid].to)||''});"
    "});"
    "if(!segs.length)return;"
    "var tone=item.tone||'teal';"
    "var trail=elNS('polyline','flow-contrail flow-contrail--'+tone);"
    "trailsLayer.appendChild(trail);"
    "var g=elNS('g','flow-plane flow-plane--'+tone);"
    "var body=elNS('path','flow-plane-shape');body.setAttribute('d',PLANE_D);"
    "var planeWrap=elNS('g','flow-plane-rot');planeWrap.appendChild(body);"
    "var tagG=elNS('g','flow-plane-tag');"
    "var labelStr=tagLabel(item);"
    "var estW=14;for(var ci=0;ci<labelStr.length;ci++){estW+=labelStr.charCodeAt(ci)>127?10.0:6.0;}"
    "var tagW=Math.max(62,Math.min(118,Math.ceil(estW)));"
    "var tagBg=elNS('rect','flow-plane-tag-bg');"
    "tagBg.setAttribute('x',String(-tagW/2));tagBg.setAttribute('y','-28');tagBg.setAttribute('width',String(tagW));tagBg.setAttribute('height','16');tagBg.setAttribute('rx','4');"
    "var tagT=elNS('text','flow-plane-tag-text');"
    "tagT.setAttribute('x','0');tagT.setAttribute('y','-17');tagT.setAttribute('text-anchor','middle');"
    "tagT.textContent=labelStr;"
    "tagG.appendChild(tagBg);tagG.appendChild(tagT);"
    "g.appendChild(planeWrap);g.appendChild(tagG);"
    "aircraftLayer.appendChild(g);"
    "var fObj={"
    "seq:item.seq||0,item:item,tone:tone,g:g,planeWrap:planeWrap,tagText:tagT,trail:trail,"
    "segs:segs,segIdx:0,edgesDone:0,segStart:performance.now(),pts:[],"
    "holding:false,holdStart:0,holdNode:item.hold_node||'',done:false,fadeStart:0,"
    "updateTone:function(t){g.setAttribute('class','flow-plane flow-plane--'+t);trail.setAttribute('class','flow-contrail flow-contrail--'+t);}"
    "};"
    "activeFlights.push(fObj);"
    "spawnPulse('inbound',tone);"
    "if(segs[0]&&edgeMeta[segs[0].eid])edgeMeta[segs[0].eid].g.classList.add('is-hot');"
    "if(!opts.quiet)showTelemetry(item);"
    "ensureLoop();"
    "}"
    "function tick(now){"
    "rafId=0;"
    "var hotEdges=Object.create(null);"
    "for(var i=activeFlights.length-1;i>=0;i--){"
    "var f=activeFlights[i];"
    "if(f.done){"
    "var fp=Math.min(1,(now-f.fadeStart)/460);"
    "f.g.setAttribute('opacity',String((1-fp).toFixed(3)));"
    "f.trail.setAttribute('opacity',String((0.72*(1-fp)).toFixed(3)));"
    "if(fp>=1){"
    "if(f.g.parentNode)f.g.parentNode.removeChild(f.g);"
    "if(f.trail.parentNode)f.trail.parentNode.removeChild(f.trail);"
    "activeFlights.splice(i,1);"
    "}"
    "continue;"
    "}"
    "if(f.holding){"
    "var np=nodePos[f.holdNode||'scheduler'];"
    "if(!np){f.done=true;f.fadeStart=now;continue;}"
    "var ang=((now-f.holdStart)/1150)*Math.PI*2;"
    "var ox=np.x+Math.cos(ang)*22,oy=np.y+Math.sin(ang)*22;"
    "var deg=(ang+Math.PI/2)*(180/Math.PI);"
    "f.g.setAttribute('transform','translate('+ox.toFixed(1)+','+oy.toFixed(1)+')');"
    "f.planeWrap.setAttribute('transform','rotate('+deg.toFixed(1)+') scale(0.92)');"
    "f.pts.push(ox.toFixed(1)+','+oy.toFixed(1));if(f.pts.length>18)f.pts.shift();"
    "f.trail.setAttribute('points',f.pts.join(' '));"
    "continue;"
    "}"
    "var seg=f.segs[f.segIdx];"
    "if(!seg){f.done=true;f.fadeStart=now;continue;}"
    "hotEdges[seg.eid]=1;"
    "var segDur=Math.max(460,Math.min(920,seg.len*2.15));"
    "var t=Math.min(1,(now-f.segStart)/segDur);"
    "var ease=t<0.5?2*t*t:1-Math.pow(-2*t+2,2)/2;"
    "var dist=seg.len*ease;"
    "var pt=seg.path.getPointAtLength(dist);"
    "var pt2=seg.path.getPointAtLength(Math.min(seg.len,dist+2));"
    "var pt1=seg.path.getPointAtLength(Math.max(0,dist-2));"
    "var deg=Math.atan2(pt2.y-pt1.y,pt2.x-pt1.x)*(180/Math.PI);"
    "f.g.setAttribute('transform','translate('+pt.x.toFixed(1)+','+pt.y.toFixed(1)+')');"
    "f.planeWrap.setAttribute('transform','rotate('+deg.toFixed(1)+')');"
    "f.pts.push(pt.x.toFixed(1)+','+pt.y.toFixed(1));if(f.pts.length>20)f.pts.shift();"
    "f.trail.setAttribute('points',f.pts.join(' '));"
    "if(t>=1){"
    "f.edgesDone+=1;"
    "if(seg.to)spawnPulse(seg.to,f.tone);"
    "f.segIdx+=1;"
    "if(f.segIdx>=f.segs.length){"
    "if(f.item.status==='in_flight'&&f.holdNode){f.holding=true;f.holdStart=now;}"
    "else{f.done=true;f.fadeStart=now;}"
    "}else{f.segStart=now;}"
    "}"
    "}"
    "Object.keys(edgeMeta).forEach(function(eid){edgeMeta[eid].g.classList.toggle('is-hot',!!hotEdges[eid]);});"
    "for(var pIdx=pulses.length-1;pIdx>=0;pIdx--){"
    "var pr=pulses[pIdx];"
    "var ptFrac=Math.min(1,(now-pr.start)/pr.dur);"
    "var pe=1-Math.pow(1-ptFrac,3);"
    "pr.el.setAttribute('r',(6+pe*20).toFixed(1));"
    "pr.el.setAttribute('opacity',(0.78*(1-ptFrac)).toFixed(3));"
    "if(ptFrac>=1){if(pr.el.parentNode)pr.el.parentNode.removeChild(pr.el);pulses.splice(pIdx,1);}"
    "}"
    "if(activeFlights.length||pulses.length){rafId=requestAnimationFrame(tick);}"
    "}"
    "function ensureLoop(){if(!rafId)rafId=requestAnimationFrame(tick);}"
    "function renderStrip(){"
    "if(!stripList)return;"
    "var visible=[];"
    "for(var i=0;i<flightOrder.length&&visible.length<8;i++){"
    "var it=flightsBySeq[String(flightOrder[i])];"
    "if(!it)continue;"
    "if(selectedNode&&(it.waypoints||[]).indexOf(selectedNode)<0&&it.gate_id!==selectedNode)continue;"
    "visible.push(it);"
    "}"
    "while(stripList.firstChild)stripList.removeChild(stripList.firstChild);"
    "if(!visible.length){"
    "stripList.hidden=true;"
    "if(emptyNote){emptyNote.hidden=false;emptyNote.textContent=selectedNode?'该节点暂无近期匹配消息，点击「×」清除筛选。':'当前暂无入站消息；新消息到达时将自动从左侧入站口起飞，也可点击上方「模拟试飞」预览全部 7 条处理航路。';}"
    "return;"
    "}"
    "stripList.hidden=false;if(emptyNote)emptyNote.hidden=true;"
    "visible.forEach(function(it){"
    "var li=mk('li','flow-strip-item'+(it.status==='in_flight'?' is-in-flight':'')+(selectedSeq===it.seq?' is-active':''));"
    "li.setAttribute('data-seq',String(it.seq));"
    "var btn=mk('button','flow-strip-row');btn.type='button';btn.setAttribute('data-replay-seq',String(it.seq));"
    "var csWrap=mk('span','flow-strip-callsign');csWrap.appendChild(mk('code','',it.callsign||('FLT-'+it.seq)));btn.appendChild(csWrap);"
    "btn.appendChild(mk('time','flow-strip-time',it.time_hms||'--:--:--'));"
    "btn.appendChild(mk('span','flow-strip-msg',it.excerpt||''));"
    "var chainEl=mk('span','flow-strip-chain',(it.waypoint_codes&&it.waypoint_codes.length?it.waypoint_codes.join(' › '):(it.waypoint_labels||[]).join(' → ')));"
    "if(it.waypoint_labels&&it.waypoint_labels.length)chainEl.setAttribute('title',it.waypoint_labels.join(' → '));"
    "btn.appendChild(chainEl);"
    "btn.appendChild(mk('span','flow-strip-dur',it.duration_ms!==null&&it.duration_ms!==undefined?(Number(it.duration_ms)+'ms'):'—'));"
    "var stWrap=mk('span','flow-strip-stage');var sev=it.severity||'muted';if(sev!=='good'&&sev!=='ochre'&&sev!=='urgent')sev='muted';"
    "stWrap.appendChild(mk('span','badge '+sev,it.stage_label||''));btn.appendChild(stWrap);"
    "var outWrap=mk('span','flow-strip-out');var ocls=it.outbound_cls||'muted';if(ocls!=='good'&&ocls!=='ochre'&&ocls!=='urgent')ocls='muted';"
    "outWrap.appendChild(mk('span','badge '+ocls,it.outbound_label||'—'));btn.appendChild(outWrap);"
    "btn.addEventListener('click',function(){launchFlight(it,{focus:true});});"
    "li.appendChild(btn);stripList.appendChild(li);"
    "});"
    "}"
    "function replayRecent(){"
    "clearTimers(simTimers);clearTimers(bootTimers);"
    "var list=[];"
    "for(var i=0;i<flightOrder.length&&list.length<5;i++){var it=flightsBySeq[String(flightOrder[i])];if(it)list.push(it);}"
    "if(!list.length){runDemoWave();return;}"
    "list.reverse().forEach(function(it,idx){"
    "simTimers.push(setTimeout(function(){launchFlight(it,{quiet:idx<list.length-1});},idx*620));"
    "});"
    "}"
    "function runDemoWave(){"
    "clearTimers(simTimers);clearTimers(bootTimers);"
    "SIM_FLIGHTS.forEach(function(it,idx){"
    "simTimers.push(setTimeout(function(){launchFlight(it,{quiet:false});},idx*540));"
    "});"
    "}"
    "function pollFeed(){"
    "if(!liveOn||inFlightPoll||document.hidden||!document.getElementById('flow-radar-panel'))return;"
    "inFlightPoll=true;"
    "var url=feedUrl+'?after_seq='+encodeURIComponent(String(latestSeq))+'&after_run_id='+encodeURIComponent(String(latestRunId))+'&limit=20';"
    "fetch(url,{credentials:'same-origin',cache:'no-store',headers:{'X-Requested-With':'fetch'}})"
    ".then(function(r){if(!r.ok)throw new Error('http '+r.status);return r.json();})"
    ".then(function(data){"
    "inFlightPoll=false;"
    "if(!data)return;"
    "if(Number(data.latest_seq||0)>latestSeq)latestSeq=Number(data.latest_seq);"
    "if(Number(data.latest_run_id||0)>latestRunId)latestRunId=Number(data.latest_run_id);"
    "updateCountsUI(data.counts,data.active_batches);"
    "var arrived=data.items||[];"
    "if(arrived.length){"
    "arrived.forEach(function(it,idx){"
    "upsertFlight(it);"
    "setTimeout(function(){launchFlight(it,{quiet:false});},idx*320);"
    "});"
    "renderStrip();"
    "}"
    "var ts=data.snapshot_at_utc8?String(data.snapshot_at_utc8).slice(-8):'实时';"
    "setLiveState('live','实时追踪 · '+ts);"
    "}).catch(function(){"
    "inFlightPoll=false;"
    "setLiveState('error','轮询异常，稍后重试');"
    "});"
    "}"
    "Object.keys(nodePos).forEach(function(nid){"
    "var g=nodePos[nid].g;"
    "g.addEventListener('click',function(){applyNodeSelection(nid);});"
    "g.addEventListener('keydown',function(e){if(e.key==='Enter'||e.key===' '){e.preventDefault();applyNodeSelection(nid);}});"
    "});"
    "if(filterClear)filterClear.addEventListener('click',function(){if(selectedNode)applyNodeSelection(selectedNode);});"
    "if(liveBtn)liveBtn.addEventListener('click',function(){"
    "liveOn=!liveOn;liveBtn.setAttribute('aria-pressed',liveOn?'true':'false');"
    "liveBtn.textContent=liveOn?'实时追踪':'已暂停';"
    "setLiveState(liveOn?'live':'paused',liveOn?'实时追踪已恢复':'实时追踪已暂停');"
    "if(liveOn)pollFeed();"
    "});"
    "if(replayBtn)replayBtn.addEventListener('click',replayRecent);"
    "if(demoBtn)demoBtn.addEventListener('click',runDemoWave);"
    "if(expandBtn)expandBtn.addEventListener('click',function(){"
    "var on=!panel.classList.contains('flow-panel--expanded');"
    "panel.classList.toggle('flow-panel--expanded',on);"
    "expandBtn.setAttribute('aria-pressed',on?'true':'false');"
    "expandBtn.textContent=on?'退出全屏':'全屏雷达';"
    "});"
    "document.addEventListener('keydown',function(e){"
    "if(e.key==='Escape'&&panel.classList.contains('flow-panel--expanded')){"
    "panel.classList.remove('flow-panel--expanded');"
    "if(expandBtn){expandBtn.setAttribute('aria-pressed','false');expandBtn.textContent='全屏雷达';}"
    "}"
    "});"
    "renderStrip();"
    "setLiveState('live','实时追踪 · 2.5s');"
    "if(!reducedMotion()&&flightOrder.length){"
    "var boot=[];for(var b=0;b<flightOrder.length&&b<4;b++){var bi=flightsBySeq[String(flightOrder[b])];if(bi)boot.push(bi);}"
    "boot.reverse().forEach(function(it,idx){"
    "bootTimers.push(setTimeout(function(){launchFlight(it,{quiet:idx<boot.length-1});},90+idx*560));"
    "});"
    "}"
    "pollTimer=setInterval(pollFeed,2500);"
    "}"
    "if(typeof window!=='undefined'&&window.addEventListener){"
    "window.addEventListener('dashboard:content-swapped',init);"
    "document.addEventListener('visibilitychange',function(){if(!document.hidden&&mountedPanel&&!document.getElementById('flow-radar-panel')){stopAll();mountedPanel=null;}});"
    "}"
    "init();"
    "})();"
)

FLOW_SCRIPT_SHA256: Final[str] = base64.b64encode(
    hashlib.sha256(FLOW_SCRIPT.encode("utf-8")).digest()
).decode("ascii")
