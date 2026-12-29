from __future__ import annotations

import re

_VALID_TABS = frozenset({"runs", "cases", "sandbox", "candidates"})
_VALID_STATUS_FILTERS = frozenset({"all", "fail", "infra_error", "corpus_gap"})
_LAYER_LABELS: dict[str, str] = {
    "deterministic": "离线规则 (deterministic)",
    "retrieval": "向量召回 (retrieval)",
    "e2e": "全链路端到端 (e2e)",
}
_SPLIT_LABELS: dict[str, str] = {
    "dev": "dev 调参集",
    "holdout": "holdout 冻结验收集",
    "all": "all 全量",
}
_CATEGORY_LABELS: dict[str, str] = {
    "answer": "可答公开规则",
    "clarify": "单次澄清闭环",
    "staff": "需馆员处置",
    "abstain": "拒答 / 语料缺口",
    "filter_guard": "前置过滤护栏",
    "case_continuity": "活跃工单续接",
}
_CATEGORY_ORDER: tuple[str, ...] = (
    "answer",
    "clarify",
    "staff",
    "abstain",
    "filter_guard",
    "case_continuity",
)
_ACTION_LABELS: dict[str, str] = {
    "answer": "自动作答 (answer)",
    "clarify": "发起澄清 (clarify)",
    "staff": "转人工跟进 (staff)",
    "abstain": "无依据拒答 (abstain)",
    "emergency": "紧急响应 (emergency)",
    "feedback": "意见反馈 (feedback)",
    "greeting": "读者问候 (greeting)",
    "vague_complaint": "模糊抱怨 (vague_complaint)",
    "ignore": "静默忽略 (ignore)",
    "case_followup": "工单续接 (case_followup)",
    "case_ack_close": "致谢结案 (case_ack_close)",
    "infra_error": "上游异常 (infra_error)",
}
_ACTION_ORDER: tuple[str, ...] = (
    "answer",
    "clarify",
    "staff",
    "abstain",
    "emergency",
    "feedback",
    "greeting",
    "vague_complaint",
    "ignore",
    "case_followup",
    "case_ack_close",
)
_ABSTAIN_REASON_LABELS: dict[str, str] = {
    "": "无（非拒答题）",
    "corpus_gap": "语料缺口 (corpus_gap)",
    "permanent_abstain": "永久超范围 (permanent_abstain)",
}
_CASE_ID_PREFIX_RE = re.compile(r"^([A-Za-z0-9_.-]+)")
_MSG_TYPE_LABELS = {"text": "text · 文本消息", "event": "event · 微信事件"}
