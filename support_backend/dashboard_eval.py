"""Server-rendered HTML workbench for Step 6 Evaluation.

Pure Python string rendering with strict ``html.escape(..., quote=True)`` on all
untrusted data, zero inline event handlers (strict CSP compatible), accessible
semantic HTML5, and full reuse of ``docs/dashboard-demo/dashboard.css`` tokens.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import math
import re
from typing import Any
from urllib.parse import quote

from .dashboard_controls import action_dialog, compact_item
from .eval_schema import (
    VALID_ABSTAIN_REASONS,
    VALID_ACTIONS,
    VALID_CATEGORIES,
    VALID_SPLITS,
    EvalCase,
)
from .shared import escape_html, render_notice_html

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


EVAL_EXTRA_CSS: str = """
/* ============================================================
   Step 6 Evaluation Workbench (.eval-*)
   Matches Reading Room OKLCH tokens from dashboard.css
   ============================================================ */
.eval-kpi-strip {
  grid-template-columns: repeat(5, minmax(0, 1fr));
}

.eval-kpi-strip .metric-top {
  flex-wrap: wrap;
}

.eval-kpi-card--good {
  border-color: var(--green-border);
  background: linear-gradient(180deg, var(--green-soft) 0%, var(--surface) 44%);
}

.eval-kpi-card--warn {
  border-color: var(--ochre-border);
  background: linear-gradient(180deg, var(--ochre-soft) 0%, var(--surface) 44%);
}

.eval-kpi-card--danger {
  border-color: var(--rust-border);
  background: linear-gradient(180deg, var(--rust-soft) 0%, var(--surface) 44%);
}

.eval-kpi-val--good {
  color: var(--green);
}

.eval-kpi-val--danger {
  color: var(--rust);
}

.eval-kpi-val--ochre {
  color: var(--ochre);
}

.eval-kpi-latency {
  font-size: 21px;
}

.eval-run-form {
  display: flex;
  flex-wrap: wrap;
  align-items: flex-end;
  gap: 10px 14px;
}

.eval-field {
  display: flex;
  flex-direction: column;
  gap: 4px;
  min-width: 0;
  color: var(--body-ink);
  font-size: 12px;
  font-weight: 550;
}

.eval-run-form .eval-field {
  flex: 1 1 160px;
}

.eval-checkbox-label {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  min-height: 36px;
  padding: 0 10px;
  border-radius: var(--radius-small);
  border: 1px solid var(--rule);
  background: var(--surface-tint);
  color: var(--body-ink);
  font-size: 12.5px;
  font-weight: 550;
  cursor: pointer;
  white-space: nowrap;
}

.eval-run-actions {
  display: inline-flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
}

.eval-running-banner {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 8px 14px;
  margin-top: 12px;
  padding: 10px 14px;
  border-radius: var(--radius-small);
  border: 1px solid var(--ochre-border);
  background: var(--ochre-soft);
  color: var(--ink);
  font-size: 12.5px;
}

.eval-running-info {
  display: inline-flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  min-width: 0;
}

.eval-spinner {
  width: 9px;
  height: 9px;
  border-radius: 999px;
  background: var(--ochre);
  flex-shrink: 0;
  box-shadow: 0 0 0 3px oklch(0.60 0.115 72 / 0.22);
  animation: eval-pulse 1.4s ease-in-out infinite;
}

@keyframes eval-pulse {
  0%, 100% { opacity: 1; transform: scale(1); }
  50% { opacity: 0.45; transform: scale(0.84); }
}

.eval-history-list {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: 6px;
  max-height: 290px;
  overflow-y: auto;
}

:is(.eval-history-list, .eval-diag-list, .eval-case-list) .compact-item > summary::before {
  display: none;
}

.eval-history-list > li {
  display: grid;
  grid-template-columns: minmax(0, 1fr) auto;
}

.eval-history-list .icon-btn {
  margin: 4px;
  border: 0;
  background: transparent;
}

.eval-history-list .icon-btn:hover {
  color: var(--ink);
}

.eval-history-sub {
  margin: 0;
  color: var(--muted);
  font-size: 12px;
  line-height: 1.45;
  overflow-wrap: anywhere;
}

.eval-hbar-list .hbar-row {
  grid-template-columns: 112px minmax(0, 1fr) auto;
}

.eval-diag-list {
  list-style: none;
  margin: 0;
  padding: 0;
}

.eval-diag-item {
  border-bottom: 1px solid var(--rule);
}

.eval-diag-item:last-child {
  border-bottom: 0;
}

.eval-diag-body {
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.eval-detail-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 10px;
}

.eval-detail-card {
  padding: 10px 12px;
  border-radius: var(--radius-small);
  border: 1px solid var(--rule);
  background: var(--surface);
  min-width: 0;
}

.eval-detail-label {
  display: block;
  margin-bottom: 4px;
  color: var(--muted);
  font-size: 11.5px;
  font-weight: 600;
}

.eval-kv-chips {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px 12px;
  font-size: 12px;
  color: var(--muted);
}

main:has(#eval-page-title) :is(.badge, .eval-code, .draft-id, .period-chip, .view-tab-count) {
  display: inline-flex;
  align-items: center;
  box-sizing: border-box;
  justify-content: center;
  gap: 4px;
  min-width: 0;
  min-height: 22px;
  max-width: 100%;
  padding: 2px 7px;
  border-width: 1px;
  border-style: solid;
  border-radius: 4px;
  font: 600 12px/16px var(--font-sans);
  letter-spacing: normal;
  text-align: center;
  vertical-align: middle;
  white-space: normal;
  overflow-wrap: anywhere;
}

.eval-code, .eval-case-list .draft-id {
  color: var(--ink);
  background: var(--surface);
}

main:has(#eval-page-title) :is(.eval-code, .draft-id, .period-chip, .view-tab-count) {
  border-color: var(--rule);
}

.eval-pre {
  margin: 0;
  padding: 9px 11px;
  border-radius: var(--radius-small);
  background: var(--canvas);
  border: 1px solid var(--rule);
  color: var(--ink);
  font-family: inherit;
  font-size: 12.5px;
  line-height: 1.55;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
  word-break: break-word;
}

.eval-reasons-box {
  padding: 10px 12px;
  border-radius: var(--radius-small);
  border: 1px solid var(--rust-border);
  background: var(--rust-soft);
  color: var(--rust-ink);
  font-size: 12.5px;
}

.eval-reasons-box strong {
  display: block;
  margin-bottom: 4px;
}

.eval-reasons-list {
  margin: 0;
  padding-left: 18px;
  display: flex;
  flex-direction: column;
  gap: 3px;
}

.eval-reasons-list li {
  overflow-wrap: anywhere;
}

.eval-gap-banner {
  margin-bottom: 14px;
  padding: 13px 16px;
  border-radius: var(--radius-medium);
  border: 1px solid var(--ochre-border);
  background: var(--ochre-soft);
}

.eval-gap-head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  margin-bottom: 8px;
}

.eval-gap-head h2 {
  margin: 0;
  font-size: 15px;
  color: var(--ochre-ink);
  font-weight: 650;
}

.eval-gap-list {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.eval-filter-bar {
  display: flex;
  flex-wrap: wrap;
  align-items: flex-end;
  gap: 10px 12px;
  margin-bottom: 12px;
}

.eval-filter-bar .eval-field {
  flex: 1 1 150px;
}

.eval-filter-bar .eval-field--grow {
  flex: 2 1 220px;
}

.eval-summary-badges {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px 8px;
  margin-bottom: 4px;
}

.eval-editor-body {
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.eval-form-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(min(190px, 100%), 1fr));
  gap: 10px 12px;
}

.eval-fieldset {
  margin: 0;
  padding: 12px 14px;
  border-radius: var(--radius-small);
  border: 1px solid var(--rule);
  background: var(--surface-tint);
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.eval-fieldset legend {
  padding: 0 6px;
  color: var(--ink);
  font-size: 12.5px;
  font-weight: 600;
}

.eval-case-list {
  list-style: none;
  margin: 0;
  padding: 0;
}

.eval-case-head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 8px 12px;
}

.eval-case-badges {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
  min-width: 0;
}

.eval-case-list > li { position: relative; }
.eval-case-list summary { padding-right: 40px; }
.eval-bank summary { padding-right: 108px; }
.eval-case-list .compact-body { display: grid; gap: 12px; }
.eval-case-list .eval-case-question { line-height: 1.8; }
.eval-bank .eval-kv-chips { gap: 10px 16px; line-height: 1.8; }

.eval-case-ops {
  position: absolute;
  top: 3px;
  right: 0;
  display: flex;
  gap: 2px;
}

.eval-case-ops > :is(a, button),
.eval-bank-title > button[data-action-open] {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 32px;
  min-height: 32px;
  padding: 0;
  border: 0;
  background: transparent;
  box-shadow: none;
  color: var(--body-ink);
  border-radius: var(--radius-small);
}

.eval-case-ops > button[data-action-open] { color: var(--rust); }
.eval-case-ops > :is(a, button):hover,
.eval-bank-title > button[data-action-open]:hover { background: var(--surface-hover); }
.eval-bank-title { display: flex; align-items: center; gap: 4px; }

.eval-case-question {
  margin: 0;
  color: var(--ink);
  font-size: 13.5px;
  font-weight: 550;
  line-height: 1.5;
  overflow-wrap: anywhere;
}

.eval-pipeline {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 10px;
  margin-bottom: 14px;
}

.eval-step {
  padding: 11px 12px;
  border-radius: var(--radius-small);
  border: 1px solid var(--rule);
  background: var(--surface-tint);
  display: flex;
  flex-direction: column;
  gap: 4px;
  min-width: 0;
}

.eval-step--hit {
  border-color: var(--green-border);
  background: var(--green-soft);
}

.eval-step--active {
  border-color: var(--teal);
  background: var(--teal-soft);
}

.eval-step--warn {
  border-color: var(--ochre-border);
  background: var(--ochre-soft);
}

.eval-step--error {
  border-color: var(--rust-border);
  background: var(--rust-soft);
}

.eval-step-num {
  font-size: 11px;
  font-weight: 650;
  color: var(--muted);
  text-transform: uppercase;
  letter-spacing: 0.03em;
}

.eval-step-title {
  margin: 0;
  font-size: 13px;
  font-weight: 650;
  color: var(--ink);
}

.eval-step-meta {
  margin: 0;
  font-size: 12px;
  color: var(--body-ink);
  overflow-wrap: anywhere;
}

.eval-chat-preview {
  display: flex;
  flex-direction: column;
  gap: 10px;
  padding: 14px;
  border-radius: var(--radius-medium);
  border: 1px solid var(--rule);
  background: var(--canvas);
}

.eval-bubble-row {
  display: flex;
  flex-direction: column;
  gap: 3px;
  max-width: 92%;
}

.eval-bubble-row--reader {
  align-self: flex-end;
  align-items: flex-end;
}

.eval-bubble-row--bot {
  align-self: flex-start;
  align-items: flex-start;
}

.eval-bubble-who {
  font-size: 11px;
  color: var(--muted);
  font-weight: 600;
}

.eval-bubble {
  margin: 0;
  padding: 10px 13px;
  border-radius: var(--radius-medium);
  font-size: 13px;
  line-height: 1.6;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
  word-break: break-word;
}

.eval-bubble--reader {
  background: var(--green);
  color: #ffffff;
}

.eval-bubble--bot {
  background: var(--surface);
  color: var(--ink);
  border: 1px solid var(--rule-strong);
}

.eval-candidate-tags {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
}

.eval-candidate-foot {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding-top: 8px;
  border-top: 1px solid var(--rule);
}

.eval-badge-teal {
  background: var(--teal-soft);
  color: var(--teal);
  border: 1px solid var(--teal-border);
}

.eval-link-ext {
  color: var(--teal);
  font-weight: 550;
  overflow-wrap: anywhere;
}

@media (max-width: 1180px) {
  .eval-kpi-strip {
    grid-template-columns: repeat(3, minmax(0, 1fr));
  }
  .eval-pipeline {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
}

@media (max-width: 900px) {
  .eval-detail-grid {
    grid-template-columns: minmax(0, 1fr);
  }
}

.eval-progress-card {
  margin-top: 12px;
  padding: 12px 14px;
  border: 1px solid var(--ochre-border);
  border-radius: var(--radius-medium);
  background: linear-gradient(180deg, var(--ochre-soft) 0%, var(--surface) 55%);
  display: grid;
  gap: 10px;
}

.eval-progress-card--failed {
  border-color: var(--rust-border);
  background: linear-gradient(180deg, var(--rust-soft) 0%, var(--surface) 55%);
}

.eval-progress-head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 8px 12px;
}

.eval-progress-bar-wrap {
  display: grid;
  gap: 5px;
}

.eval-progress-bar-meta {
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  justify-content: space-between;
  gap: 6px 12px;
  font-size: 12.5px;
  color: var(--ink);
}

.eval-progress-track {
  position: relative;
  height: 10px;
  border-radius: 999px;
  background: var(--track);
  overflow: hidden;
}

.eval-progress-fill {
  display: block;
  height: 100%;
  width: var(--w, 0%);
  border-radius: 999px;
  background: linear-gradient(90deg, var(--green) 0%, var(--teal) 100%);
  transition: width 0.35s ease;
}

.eval-progress-stats {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px 12px;
  font-size: 12px;
  color: var(--body-ink);
}

.eval-progress-feed {
  margin: 0;
  padding: 8px 10px;
  list-style: none;
  border-top: 1px dashed var(--rule-strong);
  background: var(--surface-tint);
  border-radius: var(--radius-small);
  display: grid;
  gap: 4px;
  font-size: 12px;
}

@media (max-width: 640px) {
  .eval-kpi-strip {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
  .eval-kpi-strip > .metric:nth-child(5) {
    grid-column: 1 / -1;
  }
  .eval-kpi-latency {
    font-size: 18px;
  }
  .eval-pipeline {
    grid-template-columns: minmax(0, 1fr);
  }
  .eval-hbar-list .hbar-row {
    grid-template-columns: 92px minmax(0, 1fr) auto;
    gap: 6px;
  }
  .eval-bubble-row {
    max-width: 100%;
  }
}
"""


_esc = escape_html


def _url_q(value: object) -> str:
    return quote(str(value if value is not None else ""), safe="")


def _safe_float(value: object, default: float = 0.0) -> float:
    if isinstance(value, bool):
        return float(int(value))
    try:
        num = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        return default
    return num if math.isfinite(num) else default


def _safe_int(value: object, default: int = 0) -> int:
    num = _safe_float(value, float(default))
    try:
        return int(round(num))
    except (ValueError, OverflowError):
        return default


def _fmt_ms(value: object) -> str:
    val = _safe_float(value, -1.0)
    if val < 0:
        return "—"
    if val >= 1000:
        return f"{val:,.0f} ms"
    return f"{val:.0f} ms"


def _is_safe_http_url(url: str) -> bool:
    clean = (url or "").strip().lower()
    return clean.startswith("https://") or clean.startswith("http://")


_render_notice = render_notice_html


def _normalize_str_list(raw: Any) -> list[str]:
    if raw is None or isinstance(raw, (str, bytes)):
        return []
    if not isinstance(raw, (Sequence, set, frozenset)):
        return []
    return [str(x).strip() for x in raw if str(x).strip()]


def _percentile(values: Sequence[float], pct: float) -> float | None:
    cleaned = sorted(v for v in values if math.isfinite(v) and v >= 0)
    if not cleaned:
        return None
    if len(cleaned) == 1:
        return cleaned[0]
    rank = (pct / 100.0) * (len(cleaned) - 1)
    lo = int(math.floor(rank))
    hi = min(len(cleaned) - 1, lo + 1)
    frac = rank - lo
    return cleaned[lo] * (1.0 - frac) + cleaned[hi] * frac


def _extract_report_rows(
    report: Mapping[str, Any],
    *,
    cases_by_id: Mapping[str, EvalCase] | None = None,
) -> list[dict[str, Any]]:
    """Extract normalized per-case diagnostic rows from deterministic, retrieval, or e2e reports."""
    raw_rows = report.get("results")
    if not isinstance(raw_rows, Sequence) or isinstance(raw_rows, (str, bytes)):
        raw_rows = report.get("cases")
    if not isinstance(raw_rows, Sequence) or isinstance(raw_rows, (str, bytes)):
        raw_rows = report.get("case_results")

    layer = str(report.get("layer") or "").strip().lower()
    lookup = cases_by_id or {}

    rows: list[dict[str, Any]] = []
    if isinstance(raw_rows, Sequence) and not isinstance(raw_rows, (str, bytes)):
        for item in raw_rows:
            if not isinstance(item, Mapping):
                continue
            cid = str(item.get("case_id") or "").strip()
            ref_case = lookup.get(cid)
            status_raw = str(item.get("status") or "").strip().lower()
            if status_raw not in {"pass", "fail", "infra_error"}:
                if item.get("infra_error") or item.get("is_infra_error"):
                    status_raw = "infra_error"
                elif item.get("passed") is True:
                    status_raw = "pass"
                elif item.get("passed") is False:
                    status_raw = "fail"
                else:
                    status_raw = "pass" if not _normalize_str_list(item.get("reasons")) else "fail"

            is_retrieval_row = (
                layer == "retrieval"
                or "hit_at_k" in item
                or "retrieved" in item
            )
            retrieved_list = [
                dict(entry)
                for entry in (item.get("retrieved") or ())
                if isinstance(entry, Mapping)
            ]
            matched_rank = item.get("matched_rank")

            question = str(item.get("question") or "").strip()
            if not question and ref_case is not None:
                question = ref_case.question

            expected_action = str(item.get("expected_action") or "").strip()
            if not expected_action and ref_case is not None:
                expected_action = ref_case.expected_action
            if not expected_action and is_retrieval_row:
                expected_action = "answer"

            actual_action = str(item.get("actual_action") or "").strip()
            stage_path = str(item.get("stage_path") or "").strip()
            matched_citation = item.get("matched_citation")
            source_url = str(item.get("source_url") or "").strip()
            section_title = str(item.get("section_title") or "").strip()
            reasons = _normalize_str_list(item.get("reasons"))

            if is_retrieval_row:
                hit_val = item.get("hit_at_k")
                if not actual_action:
                    if status_raw == "infra_error":
                        actual_action = "infra_error"
                    elif hit_val is True and matched_rank is not None:
                        actual_action = f"hit@{matched_rank}"
                    elif hit_val is True:
                        actual_action = "hit"
                    else:
                        actual_action = "miss"
                if not stage_path:
                    if status_raw == "infra_error":
                        stage_path = "retrieval_infra_error"
                    elif hit_val is True and matched_rank is not None:
                        stage_path = f"retrieval_hit@{matched_rank}"
                    elif hit_val is True:
                        stage_path = "retrieval_hit"
                    else:
                        stage_path = "retrieval_miss"
                if matched_citation is None and isinstance(hit_val, bool):
                    matched_citation = hit_val
                if not section_title and retrieved_list:
                    primary = (
                        retrieved_list[int(matched_rank) - 1]
                        if isinstance(matched_rank, int) and 1 <= matched_rank <= len(retrieved_list)
                        else retrieved_list[0]
                    )
                    section_title = str(primary.get("section_title") or "").strip()
                    if not source_url:
                        source_url = str(primary.get("source_url") or "").strip()
                if not source_url and ref_case is not None and ref_case.evidence_refs:
                    for eref in ref_case.evidence_refs:
                        if eref.source_url:
                            source_url = eref.source_url
                            break
                if not reasons:
                    err_txt = str(item.get("error") or "").strip()
                    if status_raw == "infra_error" and err_txt:
                        reasons = [f"retrieval error: {err_txt}"]
                    elif status_raw == "fail":
                        reasons = ["expected evidence not found in top-K retrieved chunks"]

            judge_obj: Mapping[str, Any] | None = (
                item.get("judge") if isinstance(item.get("judge"), Mapping) else None
            )
            if judge_obj is None and (
                item.get("judge_verdict") is not None or item.get("judge_reason")
            ):
                judge_obj = {
                    "verdict": str(item.get("judge_verdict") or "").strip(),
                    "reason": str(item.get("judge_reason") or "").strip(),
                }

            rows.append(
                {
                    "case_id": cid,
                    "split": str(item.get("split") or (ref_case.split if ref_case else "")).strip(),
                    "category": str(item.get("category") or (ref_case.category if ref_case else "")).strip(),
                    "status": status_raw,
                    "question": question,
                    "expected_action": expected_action,
                    "actual_action": actual_action,
                    "stage_path": stage_path,
                    "decision_route": str(item.get("decision_route") or "").strip(),
                    "decision_error_code": str(item.get("decision_error_code") or "").strip(),
                    "tier2_error_code": str(item.get("tier2_error_code") or "").strip(),
                    "decision_confidence": item.get("decision_confidence"),
                    "decision_preset_id": str(item.get("decision_preset_id") or "").strip(),
                    "decision_duration_ms": item.get("decision_duration_ms"),
                    "preset_id": str(item.get("preset_id") or "").strip(),
                    "source_url": source_url,
                    "section_title": section_title,
                    "reply_text": str(
                        item.get("reply_text")
                        if item.get("reply_text") is not None
                        else item.get("reply_preview") or ""
                    ).strip(),
                    "create_staff_todo": item.get("create_staff_todo"),
                    "matched_citation": matched_citation,
                    "matched_facts": item.get("matched_facts"),
                    "abstain_reason": str(item.get("abstain_reason") or "").strip(),
                    "gap_topic": str(item.get("gap_topic") or "").strip(),
                    "total_ms": item.get("total_ms")
                    if item.get("total_ms") is not None
                    else item.get("duration_ms"),
                    "reasons": reasons,
                    "top_score": item.get("top_score"),
                    "matched_rank": matched_rank,
                    "retrieved": retrieved_list,
                    "judge": judge_obj,
                }
            )
        return rows

    # Fallback for DeterministicEvalSummary.to_dict() shape (which has `failures`)
    raw_failures = report.get("failures")
    if isinstance(raw_failures, Sequence) and not isinstance(raw_failures, (str, bytes)):
        for f in raw_failures:
            if not isinstance(f, Mapping):
                continue
            cid = str(f.get("case_id") or "").strip()
            ref_case = lookup.get(cid)
            check = str(f.get("check") or "check").strip()
            exp = f.get("expected")
            act = f.get("actual")
            reason = str(f.get("reason") or "").strip()
            reason_text = f"[{check}] expected={exp}, actual={act}" + (
                f" ({reason})" if reason else ""
            )
            rows.append(
                {
                    "case_id": cid,
                    "split": str(report.get("split") or (ref_case.split if ref_case else "")).strip(),
                    "category": "filter_guard" if check == "filter" else "answer",
                    "status": "fail",
                    "question": str(f.get("question") or (ref_case.question if ref_case else "")).strip(),
                    "expected_action": str(exp or ""),
                    "actual_action": str(act or ""),
                    "stage_path": check,
                    "decision_route": "",
                    "decision_confidence": None,
                    "decision_preset_id": "",
                    "decision_duration_ms": None,
                    "preset_id": "",
                    "source_url": "",
                    "section_title": "",
                    "reply_text": "",
                    "create_staff_todo": None,
                    "matched_citation": None,
                    "matched_facts": None,
                    "abstain_reason": "",
                    "gap_topic": "",
                    "total_ms": None,
                    "reasons": [reason_text],
                    "top_score": None,
                    "matched_rank": None,
                    "retrieved": [],
                    "judge": None,
                }
            )
    return rows


def _summarize_report(
    report: Mapping[str, Any] | None,
    *,
    cases: Sequence[EvalCase] = (),
) -> dict[str, Any]:
    """Compute safe, zero-division-proof KPIs and category breakdown from any report dict."""
    if not isinstance(report, Mapping) or not report:
        return {
            "has_report": False,
            "layer": "",
            "split": "",
            "report_id": "",
            "created_at": "",
            "gate_state": "NONE",
            "total": 0,
            "passed": 0,
            "failed": 0,
            "infra_errors": 0,
            "overall_pct": None,
            "answer_passed": 0,
            "answer_total": 0,
            "answer_pct": None,
            "non_answer_passed": 0,
            "non_answer_total": 0,
            "non_answer_pct": None,
            "p50_ms": None,
            "p95_ms": None,
            "by_category": [],
            "rows": [],
            "validation_errors": [],
            "corpus_gap_warnings": [],
            "hit_at_4": None,
            "mrr_at_4": None,
        }

    layer = str(report.get("layer") or "e2e").strip().lower()
    split = str(report.get("split") or "all").strip().lower()
    report_id = str(report.get("report_id") or "").strip()
    created_at = str(
        report.get("created_at_utc8")
        or report.get("created_at")
        or report.get("created_at_utc")
        or ""
    ).strip()

    cases_by_id = {c.case_id: c for c in cases} if cases else {}
    rows = _extract_report_rows(report, cases_by_id=cases_by_id)
    summary_sub = report.get("summary") if isinstance(report.get("summary"), Mapping) else {}
    metrics_sub = report.get("metrics") if isinstance(report.get("metrics"), Mapping) else {}

    def _pick(*keys: str, default: Any = None) -> Any:
        for container in (report, summary_sub, metrics_sub):
            for k in keys:
                if k in container and container[k] is not None:
                    return container[k]
        return default

    infra_errors_raw = _pick("infra_error_count", "infra_errors", "infra_error")
    if isinstance(infra_errors_raw, (list, tuple)):
        infra_errors = len(infra_errors_raw)
    elif infra_errors_raw is not None:
        infra_errors = max(0, _safe_int(infra_errors_raw, 0))
    else:
        infra_errors = sum(1 for r in rows if r["status"] == "infra_error")

    incomplete = bool(_pick("incomplete", default=False)) or infra_errors > 0
    passed_flag = _pick("passed", default=None)

    if layer == "deterministic" and not report.get("results"):
        val_errors = _normalize_str_list(report.get("validation_errors"))
        filter_checked = max(0, _safe_int(report.get("filter_checked"), 0))
        filter_passed = max(0, _safe_int(report.get("filter_passed"), 0))
        alias_checked = max(0, _safe_int(report.get("alias_checked"), 0))
        alias_passed = max(0, _safe_int(report.get("alias_passed"), 0))
        base_total = max(
            filter_checked + alias_checked,
            max(0, _safe_int(report.get("total_cases"), 0)),
        )
        passed_cnt = (
            filter_passed + alias_passed
            if (filter_checked + alias_checked) > 0
            else (0 if val_errors else base_total)
        )
        total = base_total + len(val_errors)
        failed_cnt = max(0, base_total - passed_cnt) + len(val_errors)
        if passed_flag is None:
            passed_flag = failed_cnt == 0
    elif layer == "retrieval":
        total_raw = _pick("evaluated", "eligible_cases", "evaluated_cases")
        total = max(0, _safe_int(total_raw, len(rows))) if total_raw is not None else len(rows)
        passed_raw = _pick("hits", "hit_count", "passed_count")
        passed_cnt = (
            max(0, _safe_int(passed_raw, 0))
            if passed_raw is not None
            else sum(1 for r in rows if r["status"] == "pass")
        )
        failed_raw = _pick("misses", "failed_count", "fail_count")
        failed_cnt = (
            max(0, _safe_int(failed_raw, 0))
            if failed_raw is not None
            else sum(1 for r in rows if r["status"] == "fail")
        )
    else:
        total_raw = _pick("total_cases", "evaluated_cases", "total")
        total = max(0, _safe_int(total_raw, len(rows))) if total_raw is not None else len(rows)
        passed_raw = _pick("passed_count", "pass_count", "passed_cases", "hit_count")
        if passed_raw is not None:
            passed_cnt = max(0, _safe_int(passed_raw, 0))
        else:
            passed_cnt = sum(1 for r in rows if r["status"] == "pass")
        failed_raw = _pick("failed_count", "fail_count", "failed_cases")
        if failed_raw is not None:
            failed_cnt = max(0, _safe_int(failed_raw, 0))
        else:
            failed_cnt = sum(1 for r in rows if r["status"] == "fail")

    # Overall pass rate (business denominator excludes infra_error if explicit or uses total)
    overall_pct_raw = _pick("overall_pass_rate", "pass_rate")
    if overall_pct_raw is not None:
        raw_val = _safe_float(overall_pct_raw, 0.0)
        overall_pct: float | None = raw_val * 100.0 if raw_val <= 1.0 else raw_val
    elif total > 0:
        overall_pct = (passed_cnt / total) * 100.0
    else:
        overall_pct = None

    # Answerable & Non-answerable metrics
    answer_rows = [
        r for r in rows if (r["expected_action"] == "answer" or r["category"] == "answer")
    ]
    non_answer_rows = [
        r for r in rows if not (r["expected_action"] == "answer" or r["category"] == "answer")
    ]

    answer_biz = [r for r in answer_rows if r["status"] != "infra_error"]
    non_answer_biz = [r for r in non_answer_rows if r["status"] != "infra_error"]

    answer_passed = _safe_int(
        _pick("answer_passed"),
        sum(1 for r in answer_biz if r["status"] == "pass"),
    )
    answer_total = _safe_int(_pick("answer_total"), len(answer_biz))
    ans_rate_raw = _pick("answer_pass_rate", "answerable_pass_rate")
    if answer_total <= 0:
        answer_pct: float | None = None
    elif ans_rate_raw is not None and _safe_float(ans_rate_raw, -1.0) >= 0.0:
        v = _safe_float(ans_rate_raw, 0.0)
        answer_pct = v * 100.0 if v <= 1.0 else v
    else:
        answer_pct = (answer_passed / answer_total) * 100.0

    non_answer_passed = _safe_int(
        _pick("non_answer_passed"),
        sum(1 for r in non_answer_biz if r["status"] == "pass"),
    )
    non_answer_total = _safe_int(_pick("non_answer_total"), len(non_answer_biz))
    non_ans_rate_raw = _pick("non_answer_accuracy", "non_answer_pass_rate")
    if non_answer_total <= 0:
        non_answer_pct: float | None = None
    elif non_ans_rate_raw is not None and _safe_float(non_ans_rate_raw, -1.0) >= 0.0:
        v = _safe_float(non_ans_rate_raw, 0.0)
        non_answer_pct = v * 100.0 if v <= 1.0 else v
    else:
        non_answer_pct = (non_answer_passed / non_answer_total) * 100.0

    # Retrieval-specific metrics
    hit_at_4_raw = _pick("hit_at_4", "hit_rate")
    hit_at_4: float | None = None
    if hit_at_4_raw is not None:
        v = _safe_float(hit_at_4_raw, 0.0)
        hit_at_4 = v * 100.0 if v <= 1.0 else v
    mrr_raw = _pick("mrr_at_4", "mrr")
    mrr_at_4 = _safe_float(mrr_raw, -1.0) if mrr_raw is not None else None
    if mrr_at_4 is not None and mrr_at_4 < 0:
        mrr_at_4 = None

    # Latency p50 / p95
    lat_map = report.get("latency_ms")
    if not isinstance(lat_map, Mapping):
        lat_map = report.get("latency") if isinstance(report.get("latency"), Mapping) else {}
    p50_raw = (
        lat_map.get("p50")
        if lat_map.get("p50") is not None
        else lat_map.get("total_p50_ms")
        if lat_map.get("total_p50_ms") is not None
        else _pick("p50_ms", "latency_p50_ms")
    )
    p95_raw = (
        lat_map.get("p95")
        if lat_map.get("p95") is not None
        else lat_map.get("total_p95_ms")
        if lat_map.get("total_p95_ms") is not None
        else _pick("p95_ms", "latency_p95_ms")
    )
    row_latencies = [
        _safe_float(r["total_ms"], -1.0)
        for r in rows
        if r.get("total_ms") is not None and _safe_float(r["total_ms"], -1.0) >= 0
    ]
    p50_ms = _safe_float(p50_raw, -1.0) if p50_raw is not None else _percentile(row_latencies, 50)
    p95_ms = _safe_float(p95_raw, -1.0) if p95_raw is not None else _percentile(row_latencies, 95)
    if p50_ms is not None and p50_ms < 0:
        p50_ms = None
    if p95_ms is not None and p95_ms < 0:
        p95_ms = None

    # Category breakdown
    by_category_list: list[dict[str, Any]] = []
    raw_by_cat = report.get("by_category")
    if isinstance(raw_by_cat, Mapping) and raw_by_cat:
        ordered_keys = [k for k in _CATEGORY_ORDER if k in raw_by_cat] + [
            k for k in sorted(raw_by_cat.keys()) if k not in _CATEGORY_ORDER
        ]
        for cat in ordered_keys:
            entry = raw_by_cat.get(cat)
            if isinstance(entry, Mapping):
                cat_total = max(0, _safe_int(entry.get("total"), 0))
                cat_pass = max(0, _safe_int(entry.get("passed", entry.get("pass")), 0))
                cat_infra = max(0, _safe_int(entry.get("infra_error", entry.get("infra_errors")), 0))
                rate_raw = entry.get("pass_rate")
                if rate_raw is not None:
                    rv = _safe_float(rate_raw, 0.0)
                    cat_pct = rv * 100.0 if rv <= 1.0 else rv
                elif cat_total > 0:
                    cat_pct = (cat_pass / cat_total) * 100.0
                else:
                    cat_pct = 0.0
                by_category_list.append(
                    {
                        "category": str(cat),
                        "label": _CATEGORY_LABELS.get(str(cat), str(cat)),
                        "passed": cat_pass,
                        "total": cat_total,
                        "infra_error": cat_infra,
                        "pct": max(0.0, min(100.0, cat_pct)),
                    }
                )
    elif rows:
        grouped: dict[str, list[dict[str, Any]]] = {}
        for r in rows:
            cat = r["category"] or "other"
            grouped.setdefault(cat, []).append(r)
        ordered_keys = [k for k in _CATEGORY_ORDER if k in grouped] + [
            k for k in sorted(grouped.keys()) if k not in _CATEGORY_ORDER
        ]
        for cat in ordered_keys:
            grp = grouped[cat]
            c_total = len(grp)
            c_pass = sum(1 for r in grp if r["status"] == "pass")
            c_infra = sum(1 for r in grp if r["status"] == "infra_error")
            c_pct = (c_pass / c_total) * 100.0 if c_total > 0 else 0.0
            by_category_list.append(
                {
                    "category": cat,
                    "label": _CATEGORY_LABELS.get(cat, cat),
                    "passed": c_pass,
                    "total": c_total,
                    "infra_error": c_infra,
                    "pct": max(0.0, min(100.0, c_pct)),
                }
            )
    elif isinstance(report.get("category_counts"), Mapping):
        raw_cc = report["category_counts"]
        ordered_keys = [k for k in _CATEGORY_ORDER if k in raw_cc] + [
            k for k in sorted(raw_cc.keys()) if k not in _CATEGORY_ORDER
        ]
        for cat in ordered_keys:
            cnt = max(0, _safe_int(raw_cc.get(cat), 0))
            by_category_list.append(
                {
                    "category": str(cat),
                    "label": _CATEGORY_LABELS.get(str(cat), str(cat)),
                    "passed": cnt,
                    "total": cnt,
                    "infra_error": 0,
                    "pct": 100.0 if cnt > 0 else 0.0,
                }
            )

    if incomplete:
        gate_state = "INCOMPLETE"
    elif passed_flag is True:
        gate_state = "PASS"
    elif passed_flag is False:
        gate_state = "FAIL"
    else:
        gate_state = "PASS" if failed_cnt == 0 and total > 0 else ("FAIL" if failed_cnt > 0 else "NONE")

    return {
        "has_report": True,
        "layer": layer,
        "split": split,
        "report_id": report_id,
        "created_at": created_at,
        "gate_state": gate_state,
        "total": total,
        "passed": passed_cnt,
        "failed": failed_cnt,
        "infra_errors": infra_errors,
        "overall_pct": overall_pct,
        "answer_passed": answer_passed,
        "answer_total": answer_total,
        "answer_pct": answer_pct,
        "non_answer_passed": non_answer_passed,
        "non_answer_total": non_answer_total,
        "non_answer_pct": non_answer_pct,
        "p50_ms": p50_ms,
        "p95_ms": p95_ms,
        "by_category": by_category_list,
        "rows": rows,
        "validation_errors": _normalize_str_list(report.get("validation_errors")),
        "corpus_gap_warnings": _normalize_str_list(report.get("corpus_gap_warnings")),
        "filter_checked": _safe_int(report.get("filter_checked"), 0),
        "filter_passed": _safe_int(report.get("filter_passed"), 0),
        "alias_checked": _safe_int(report.get("alias_checked"), 0),
        "alias_passed": _safe_int(report.get("alias_passed"), 0),
        "hit_at_4": hit_at_4,
        "mrr_at_4": mrr_at_4,
    }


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


def _render_runs_tab(
    *,
    active_report: Mapping[str, Any] | None,
    history_reports: Sequence[Mapping[str, Any]],
    running_job: Mapping[str, Any] | None,
    status_filter: str,
    cases: Sequence[EvalCase] = (),
    form_error: str = "",
) -> str:
    summary = _summarize_report(active_report, cases=cases)
    clean_status = status_filter if status_filter in _VALID_STATUS_FILTERS else "all"
    is_running = (
        isinstance(running_job, Mapping)
        and bool(running_job)
        and str(running_job.get("status") or "running").strip().lower() == "running"
    )
    has_job_banner = isinstance(running_job, Mapping) and bool(running_job)
    disabled_attr = " disabled" if is_running else ""

    running_banner = ""
    if has_job_banner:
        job_id = str(running_job.get("job_id") or "").strip()
        job_layer = str(running_job.get("layer") or "").strip()
        job_split = str(running_job.get("split") or "").strip()
        job_started = str(running_job.get("started_at_utc8") or "").strip()
        job_status = str(running_job.get("status") or "running").strip().lower()
        interrupted = bool(running_job.get("interrupted"))
        job_error = str(running_job.get("error") or "").strip()
        job_total = max(0, _safe_int(running_job.get("total_cases"), 0))
        job_done = max(0, _safe_int(running_job.get("completed"), 0))
        job_pct = max(0.0, min(100.0, _safe_float(running_job.get("pct"), 0.0)))
        if job_pct == 0.0 and job_total > 0 and job_done > 0:
            job_pct = min(100.0, (job_done / job_total) * 100.0)
        job_pass = max(0, _safe_int(running_job.get("passed"), 0))
        job_fail = max(0, _safe_int(running_job.get("failed"), 0))
        job_infra = max(0, _safe_int(running_job.get("infra_errors"), 0))
        job_elapsed = max(0.0, _safe_float(running_job.get("elapsed_seconds"), 0.0))
        job_eta_raw = running_job.get("eta_seconds")
        eta_text = (
            f"预计剩余约 {max(0.0, _safe_float(job_eta_raw)):.0f}s"
            if is_running and job_eta_raw is not None
            else ("计算预计耗时中…" if is_running else "")
        )
        cur_cid = str(running_job.get("current_case_id") or "").strip()
        cur_q = str(running_job.get("current_question") or "").strip()
        last_stage = str(running_job.get("last_stage_path") or "").strip()
        last_text = (
            f"{cur_cid} · {cur_q}（{last_stage or '处理中'}）"
            if cur_cid
            else ("正在初始化模型客户端与隔离临时 SQLite…" if is_running else "—")
        )

        recent_raw = running_job.get("recent_events")
        feed_lis: list[str] = []
        if isinstance(recent_raw, Sequence) and not isinstance(recent_raw, (str, bytes)):
            for ev in recent_raw[:8]:
                if not isinstance(ev, Mapping):
                    continue
                ev_st = str(ev.get("status") or "").strip().lower()
                ev_cid = str(ev.get("case_id") or "").strip()
                ev_q = str(ev.get("question") or "（无文本）").strip()
                ev_stage = str(ev.get("stage_path") or "—").strip()
                ev_ms = _fmt_ms(ev.get("duration_ms"))
                feed_summary = f'{_status_badge_html(ev_st)} <code class="eval-code">{_esc(ev_cid)}</code> · {_esc(ev_q)}'
                feed_detail = (
                    f'<p class="eval-case-question">{_esc(ev_q)}</p>'
                    f'<p class="panel-note"><code class="eval-code">{_esc(ev_stage)}</code> · {_esc(ev_ms)}</p>'
                )
                feed_lis.append(
                    f'<li class="eval-progress-feed-item">'
                    f'{compact_item(feed_summary, feed_detail, key=f"eval-recent-{ev_cid}")}</li>'
                )
        if is_running and not feed_lis:
            feed_lis.append('<li class="panel-note">等待首道题目完成…</li>')
        feed_html = f'<ul class="eval-progress-feed" id="eval-prog-feed">{"".join(feed_lis)}</ul>' if feed_lis else ""
        card_cls = "eval-progress-card eval-progress-card--failed" if job_status == "failed" else "eval-progress-card"
        head_title = "后台评测任务运行中" if is_running else "后台评测任务异常中断"
        spinner_html = '<span class="eval-spinner" aria-hidden="true"></span>' if is_running else ""
        err_html = ""
        if interrupted:
            head_title = "后台评测任务因服务退出中断"
            err_html = '<p class="panel-note">已保留最后进度。任务未自动重跑，如有需要可手动发起评测。</p>'
        elif job_error:
            err_html = f'<p class="form-notice form-notice--error" role="alert">执行异常：{_esc(job_error)}</p>'
        running_banner = (
            f'<div class="{card_cls}" id="eval-live-progress" data-running="{"1" if is_running else "0"}" role="status">'
            '<div class="eval-progress-head">'
            '<div class="eval-running-info">'
            f"{spinner_html}"
            f"<strong>{_esc(head_title)}</strong>"
            f'<code class="eval-code">{_esc(job_id or "job")}</code>'
            f'<span>{_esc(_LAYER_LABELS.get(job_layer, job_layer))} · {_esc(_SPLIT_LABELS.get(job_split, job_split))}</span>'
            f'<span class="badge {"urgent" if job_status == "failed" else "ochre"}" id="eval-prog-status">{_esc("中断" if interrupted else job_status)}</span>'
            f'{f"<span>开始于 {_esc(job_started)}</span>" if job_started else ""}'
            "</div>"
            '<a class="button button--quiet button--xs" href="/dashboard/eval?tab=runs">刷新进度</a>'
            "</div>"
            f"{err_html}"
            '<div class="eval-progress-bar-wrap">'
            '<div class="eval-progress-bar-meta">'
            f'<strong id="eval-prog-label">已完成 {job_done} / {job_total} 题（{job_pct:.1f}%）</strong>'
            f'<span class="panel-note" id="eval-prog-time">已耗时 {job_elapsed:.1f}s{f" · {eta_text}" if eta_text else ""}</span>'
            "</div>"
            '<div class="eval-progress-track" aria-hidden="true">'
            f'<span class="eval-progress-fill" id="eval-prog-bar" style="--w: {job_pct:.1f}%"></span>'
            "</div>"
            "</div>"
            '<div class="eval-progress-stats">'
            f'<span class="badge good" id="eval-prog-pass">通过 {job_pass}</span>'
            f'<span class="badge urgent" id="eval-prog-fail">失败 {job_fail}</span>'
            f'<span class="badge {"urgent" if job_infra > 0 else "muted"}" id="eval-prog-infra">infra_error {job_infra}</span>'
            f'<span class="panel-note" id="eval-prog-last">最近完成：{_esc(last_text)}</span>'
            "</div>"
            f"{feed_html}"
            "</div>"
        )

    dev_count = sum(1 for c in cases if c.split == "dev")
    holdout_count = sum(1 for c in cases if c.split == "holdout")
    total_case_count = len(cases)

    run_form = (
        _render_notice(form_error, "error")
        + '<form class="eval-run-form" method="post" action="/dashboard/eval/run" '
        'data-pending-immediate="1" data-pending-title="正在启动评测任务" '
        'data-pending-desc="正在加载评测集并准备隔离临时运行环境，请稍候…">'
        '<label class="eval-field">评测层级 (layer)'
        '<select class="form-control" name="layer">'
        '<option value="deterministic">deterministic · 离线规则（0 费用 / &lt;0.5s）</option>'
        '<option value="retrieval">retrieval · 向量召回（Embedding / ~2s）</option>'
        '<option value="e2e" selected>e2e · 全链路端到端（完整编排）</option>'
        "</select></label>"
        '<label class="eval-field">评测集切分 (split)'
        '<select class="form-control" name="split">'
        f'<option value="dev" selected>dev · 调参集 ({dev_count} 题)</option>'
        f'<option value="holdout">holdout · 冻结验收集 ({holdout_count} 题)</option>'
        f'<option value="all">all · 全量 {total_case_count} 题</option>'
        "</select></label>"
        '<label class="eval-field">评测并发数 (concurrency)'
        '<select class="form-control" name="concurrency">'
        '<option value="1" selected>1 · 串行防限流（默认）</option>'
        '<option value="2">2 · 低并发</option>'
        '<option value="4">4 · 较快（高配额专用）</option>'
        "</select></label>"
        '<label class="eval-field">异常自动重试 (retry_errors)'
        '<select class="form-control" name="retry_errors">'
        '<option value="0">0 · 不重试</option>'
        '<option value="1" selected>1 · 退避重试 1 次</option>'
        '<option value="2">2 · 退避重试 2 次</option>'
        "</select></label>"
        '<label class="eval-checkbox-label">'
        '<input type="checkbox" name="use_judge" value="1">'
        "<span>启用 LLM 语义复核</span>"
        "</label>"
        '<div class="eval-run-actions">'
        f'<button class="button" type="submit"{disabled_attr}>'
        f'{"评测运行中…" if is_running else "开始运行评测"}'
        "</button>"
        "</div>"
        "</form>"
    )
    run_dialog = action_dialog("eval-run-config", "配置评测", run_form, opened=bool(form_error))
    action_panel = (
        '<section class="panel panel--span-12" aria-labelledby="eval-run-bar-title">'
        '<div class="panel-head">'
        '<h2 id="eval-run-bar-title">发起评测</h2>'
        '<div class="eval-run-actions">'
        f'<span class="period-chip">{_esc(summary["created_at"] or "按需触发")}</span>'
        f'{run_dialog}</div></div>{running_banner}</section>'
    )

    kpi_html = _render_kpi_strip(summary)

    # Left panel: Category breakdown + validation errors / gap warnings if present
    by_cat = summary["by_category"]
    if by_cat:
        cat_rows: list[str] = []
        for item in by_cat:
            pct = float(item["pct"])
            if pct >= 90.0:
                color_cls = "c-green"
            elif pct >= 80.0:
                color_cls = "c-teal"
            elif pct >= 60.0:
                color_cls = "c-ochre"
            else:
                color_cls = "c-rust"
            bar_w = max(2.0, min(100.0, pct)) if item["passed"] > 0 else 0.0
            fill_cls = "bar-fill" if color_cls == "c-green" else f"bar-fill {color_cls}"
            infra_note = f" · {item['infra_error']} 异常" if item["infra_error"] > 0 else ""
            cat_rows.append(
                '<li class="hbar-row">'
                f'<span class="hbar-label"><span class="swatch {color_cls}"></span>{_esc(item["label"])}</span>'
                f'<span class="bar-track" aria-hidden="true"><span class="{fill_cls}" style="--bar-size: {bar_w:.1f}%"></span></span>'
                f'<span class="hbar-val">{item["passed"]}/{item["total"]}{_esc(infra_note)}<span>{pct:.1f}%</span></span>'
                "</li>"
            )
        cat_body = f'<ol class="hbar-list eval-hbar-list" aria-label="按类别通过率分布">{"".join(cat_rows)}</ol>'
    else:
        cat_body = '<p class="panel-note">当前报告暂无分类通过率数据。</p>'

    extra_notes: list[str] = []
    val_errors = summary["validation_errors"]
    if val_errors:
        items_li = "".join(f'<li>{compact_item(_esc(err), f"<p>{_esc(err)}</p>")}</li>' for err in val_errors)
        extra_notes.append(
            '<div class="eval-reasons-box" style="margin-top:12px">'
            f"<strong>Schema / 语料锚点校验错误（{len(val_errors)}）</strong>"
            f'<ul class="eval-reasons-list">{items_li}</ul>'
            "</div>"
        )
    report_gap_warnings = summary["corpus_gap_warnings"]
    if report_gap_warnings:
        items_li = "".join(f'<li>{compact_item(_esc(w), f"<p>{_esc(w)}</p>")}</li>' for w in report_gap_warnings)
        extra_notes.append(
            '<div class="form-notice form-notice--warn" style="margin-top:12px;margin-bottom:0">'
            f"<strong>语料缺口升级提示（{len(report_gap_warnings)}）</strong>"
            f'<ul class="eval-reasons-list">{items_li}</ul>'
            "</div>"
        )

    cat_panel = (
        '<section class="panel panel--span-7" aria-labelledby="eval-cat-title">'
        '<div class="panel-head">'
        '<div><h2 id="eval-cat-title">分类通过率</h2></div>'
        f'<span class="period-chip">{_esc(_SPLIT_LABELS.get(summary["split"], summary["split"] or "—"))}</span>'
        "</div>"
        f'{cat_body}{"".join(extra_notes)}'
        "</section>"
    )

    # Right panel: History reports switcher
    active_report_id = summary["report_id"]
    history_items = [h for h in history_reports if isinstance(h, Mapping)]
    if history_items:
        h_lis: list[str] = []
        for h in history_items:
            rid = str(h.get("report_id") or "").strip()
            created = str(h.get("created_at") or "").strip()
            h_layer = str(h.get("layer") or "").strip()
            h_split = str(h.get("split") or "").strip()
            h_incomplete = bool(h.get("incomplete", False))
            h_passed = bool(h.get("passed", False))
            h_summary = str(h.get("summary_text") or "").strip()
            h_state = "INCOMPLETE" if h_incomplete else ("PASS" if h_passed else "FAIL")
            is_current = bool(rid and rid == active_report_id)
            current_attr = ' aria-current="true"' if is_current else ""
            current_badge = '<span class="badge good">当前报告</span> ' if is_current else ""
            href = f"/dashboard/eval?tab=runs&report_id={_url_q(rid)}"
            if clean_status != "all":
                href += f"&status={_url_q(clean_status)}"
            h_title = (
                f'{current_badge}{_gate_badge_html(h_state)} {_esc(rid or "report")} · '
                f'{_esc(h_layer or "eval")} · {_esc(h_split or "all")}'
            )
            h_body = (
                f'<p class="eval-history-sub">{_esc(rid or "report")} · {_esc(h_layer or "eval")} · {_esc(h_split or "all")}</p>'
                f'<p class="eval-history-sub">{_esc(h_summary or created or "点击查看该次评测明细")}</p>'
                f'{f"<span class=\"queue-time\">{_esc(created)}</span>" if (created and h_summary) else ""}'
            )
            h_lis.append(
                f'<li>{compact_item(h_title, h_body)}'
                f'<a class="icon-btn" href="{_esc(href)}"{current_attr} '
                f'aria-label="查看报告 {_esc(rid)}" title="查看报告">'
                '<svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" '
                'stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
                '<path d="M3 1.5h6l4 4v9H3zM9 1.5v4h4M5.5 8.5h5M5.5 11.5h3"/>'
                '</svg></a></li>'
            )
        history_body = f'<ul class="eval-history-list">{"".join(h_lis)}</ul>'
    else:
        history_body = '<p class="panel-note">暂无历史评测报告记录。</p>'

    history_panel = (
        '<section class="panel panel--span-5" aria-labelledby="eval-history-title">'
        '<div class="panel-head">'
        '<h2 id="eval-history-title">历史报告切换</h2>'
        f'<span class="period-chip">{len(history_items)} 份</span>'
        "</div>"
        f"{history_body}"
        "</section>"
    )

    # Bottom panel: Per-case diagnostic table
    all_rows = summary["rows"]
    cnt_all = len(all_rows)
    cnt_fail = sum(1 for r in all_rows if r["status"] == "fail")
    cnt_infra = sum(1 for r in all_rows if r["status"] == "infra_error")
    cnt_gap = sum(
        1 for r in all_rows if r["abstain_reason"] == "corpus_gap" or bool(r["gap_topic"])
    )

    def _matches_filter(row: Mapping[str, Any]) -> bool:
        if clean_status == "fail":
            return row["status"] == "fail"
        if clean_status == "infra_error":
            return row["status"] == "infra_error"
        if clean_status == "corpus_gap":
            return row["abstain_reason"] == "corpus_gap" or bool(row["gap_topic"])
        return True

    filtered_rows = [r for r in all_rows if _matches_filter(r)]

    rid_param = f"&report_id={_url_q(active_report_id)}" if active_report_id else ""
    pill_specs = (
        ("all", f"全部 ({cnt_all})"),
        ("fail", f"仅失败 ({cnt_fail})"),
        ("infra_error", f"infra_error ({cnt_infra})"),
        ("corpus_gap", f"corpus_gap ({cnt_gap})"),
    )
    pill_links: list[str] = []
    for key, label in pill_specs:
        href = f"/dashboard/eval?tab=runs{rid_param}&status={_url_q(key)}"
        cur = ' aria-current="true"' if clean_status == key else ""
        pill_links.append(f'<a href="{_esc(href)}"{cur}>{_esc(label)}</a>')
    filter_pills_html = (
        f'<div class="case-filter-toggle" role="navigation" aria-label="题目诊断筛选">{"".join(pill_links)}</div>'
    )

    if not summary["has_report"]:
        diag_body = '<p class="panel-note">尚未加载评测报告。点击「配置评测」发起评测，或从历史报告中选择一份。</p>'
    elif not filtered_rows:
        diag_body = '<p class="panel-note">当前筛选条件下没有需要展示的题目记录。</p>'
    else:
        diag_items: list[str] = []
        for row in filtered_rows:
            cid = row["case_id"] or "—"
            q_text = row["question"] or "（无文本输入 / 事件消息）"
            exp_act = row["expected_action"] or "—"
            act_act = row["actual_action"] or "—"
            stage = row["stage_path"] or "—"
            ms_str = _fmt_ms(row["total_ms"])
            status_badge = _status_badge_html(row["status"])
            gap_badge = (
                f'<span class="badge ochre">gap:{_esc(row["gap_topic"] or "corpus_gap")}</span>'
                if (row["abstain_reason"] == "corpus_gap" or row["gap_topic"])
                else ""
            )

            # Decision confidence & route
            dec_route = row["decision_route"] or "—"
            conf_raw = row["decision_confidence"]
            conf_str = f"{_safe_float(conf_raw):.2f}" if conf_raw is not None else "—"
            dec_ms_str = _fmt_ms(row["decision_duration_ms"])

            # Citation rendering
            src_url = row["source_url"]
            sec_title = row["section_title"]
            preset_id = row["preset_id"] or row["decision_preset_id"]
            citation_parts: list[str] = []
            if preset_id:
                citation_parts.append(f'预设模板：<code class="eval-code">{_esc(preset_id)}</code>')
            if sec_title:
                citation_parts.append(f"小节：<strong>{_esc(sec_title)}</strong>")
            if src_url:
                if _is_safe_http_url(src_url):
                    citation_parts.append(
                        f'来源：<a class="eval-link-ext" href="{_esc(src_url)}" '
                        f'target="_blank" rel="noopener noreferrer">{_esc(src_url)}</a>'
                    )
                else:
                    citation_parts.append(f'来源：<code class="eval-code">{_esc(src_url)}</code>')
            citation_html = " · ".join(citation_parts) if citation_parts else '<span class="panel-note">无出处元数据</span>'

            # Citation & facts match badges
            match_badges: list[str] = []
            if row["matched_citation"] is True:
                match_badges.append('<span class="badge good">出处匹配</span>')
            elif row["matched_citation"] is False:
                match_badges.append('<span class="badge urgent">出处不匹配</span>')
            if row["matched_facts"] is True:
                match_badges.append('<span class="badge good">事实锚点全命中</span>')
            elif row["matched_facts"] is False:
                match_badges.append('<span class="badge urgent">事实锚点缺失/命中禁词</span>')
            if row["create_staff_todo"] is True:
                match_badges.append('<span class="badge ochre">建人工待办</span>')
            elif row["create_staff_todo"] is False:
                match_badges.append('<span class="badge muted">未建待办</span>')
            if row["top_score"] is not None:
                match_badges.append(
                    f'<span class="badge eval-badge-teal">TopScore {_safe_float(row["top_score"]):.3f}</span>'
                )
            dec_err_code = str(row.get("decision_error_code") or "").strip()
            t2_err_code = str(row.get("tier2_error_code") or "").strip()
            if dec_err_code:
                match_badges.append(
                    f'<span class="badge urgent">Decision错误: {_esc(dec_err_code)}</span>'
                )
            if t2_err_code:
                match_badges.append(
                    f'<span class="badge urgent">Tier2错误: {_esc(t2_err_code)}</span>'
                )

            reasons_html = ""
            if row["reasons"]:
                r_lis = "".join(f"<li>{_esc(reason)}</li>" for reason in row["reasons"])
                reasons_html = (
                    '<div class="eval-reasons-box">'
                    "<strong>失败 / 异常诊断原因</strong>"
                    f'<ul class="eval-reasons-list">{r_lis}</ul>'
                    "</div>"
                )

            judge_html = ""
            if row["judge"]:
                j_verdict_raw = row["judge"].get("verdict")
                if j_verdict_raw is None:
                    j_verdict_raw = row["judge"].get("passed")
                j_verdict = "" if j_verdict_raw is None else str(j_verdict_raw)
                j_reason = str(row["judge"].get("reason") or row["judge"].get("explanation") or "")
                judge_html = (
                    '<div class="eval-detail-card">'
                    '<span class="eval-detail-label">LLM 语义复核 (--judge)</span>'
                    f'<p class="panel-note"><strong>{_esc(j_verdict)}</strong>'
                    f'{f" · {_esc(j_reason)}" if j_reason else ""}</p>'
                    "</div>"
                )

            retrieved_chunks = row.get("retrieved") or []
            if row["reply_text"]:
                right_card_label = "系统回复预览"
                reply_block = f'<pre class="eval-pre">{_esc(row["reply_text"])}</pre>'
            elif retrieved_chunks:
                right_card_label = "向量召回 Top-K 命中明细"
                chunk_lines: list[str] = []
                for entry in retrieved_chunks:
                    r_rank = entry.get("rank", "?")
                    r_file = str(entry.get("file_name") or "—")
                    r_sec = str(entry.get("section_title") or "—")
                    r_score = entry.get("score")
                    score_txt = f"{_safe_float(r_score):.4f}" if r_score is not None else "—"
                    hit_mark = " ✓" if (row["matched_rank"] is not None and r_rank == row["matched_rank"]) else ""
                    chunk_lines.append(f"#{r_rank} [{score_txt}] {r_file} / {r_sec}{hit_mark}")
                reply_block = f'<pre class="eval-pre">{_esc(chr(10).join(chunk_lines))}</pre>'
            else:
                right_card_label = "系统回复预览"
                reply_block = '<p class="panel-note">（无回复正文 / 已静默忽略）</p>'

            diag_summary = f'{status_badge} <code class="eval-code">{_esc(cid)}</code> · {_esc(q_text)}'
            diag_detail = (
                '<div class="eval-diag-body">'
                f"{reasons_html}"
                '<div class="eval-kv-chips">'
                f'<span>题号：<code class="eval-code">{_esc(cid)}</code></span>{status_badge}'
                f'<span>预期：<code class="eval-code">{_esc(exp_act)}</code></span>'
                f'<span>实际：<code class="eval-code">{_esc(act_act)}</code></span>'
                f'{gap_badge}<span>耗时：{_esc(ms_str)}</span>'
                f'<span>切分：<code class="eval-code">{_esc(row["split"] or "—")}</code></span>'
                f'<span>类别：<code class="eval-code">{_esc(_CATEGORY_LABELS.get(row["category"], row["category"] or "—"))}</code></span>'
                f'<span>阶段路径：<code class="eval-code">{_esc(stage)}</code></span>'
                f'<span>决策路由：<code class="eval-code">{_esc(dec_route)}</code>（置信度 {_esc(conf_str)} · {_esc(dec_ms_str)}）</span>'
                f'{"".join(match_badges)}'
                "</div>"
                '<div class="eval-detail-grid">'
                '<div class="eval-detail-card">'
                '<span class="eval-detail-label">测试提问与出处核对</span>'
                f'<p class="eval-case-question" style="margin-bottom:8px">{_esc(q_text)}</p>'
                f'<div class="panel-note">{citation_html}</div>'
                "</div>"
                '<div class="eval-detail-card">'
                f'<span class="eval-detail-label">{_esc(right_card_label)}</span>'
                f"{reply_block}"
                "</div>"
                "</div>"
                f"{judge_html}"
                "</div>"
            )
            diag_items.append(f'<li class="eval-diag-item">{compact_item(diag_summary, diag_detail)}</li>')

        diag_body = f'<ul class="eval-diag-list">{"".join(diag_items)}</ul>'

    diag_panel = (
        '<section class="panel panel--span-12" aria-labelledby="eval-diag-title">'
        '<div class="panel-head">'
        '<div><h2 id="eval-diag-title">题目明细</h2>'
        f'<span class="period-chip">{len(filtered_rows)} / {cnt_all} 题</span></div>'
        f"{filter_pills_html}"
        "</div>"
        f"{diag_body}"
        "</section>"
    )

    return f'{kpi_html}<div class="dashboard-grid">{action_panel}{cat_panel}{history_panel}{diag_panel}</div>'


def _format_prefill_must_include(raw: Any) -> str:
    if isinstance(raw, str):
        return raw.strip()
    if isinstance(raw, Sequence):
        lines: list[str] = []
        for grp in raw:
            if isinstance(grp, str) and grp.strip():
                lines.append(grp.strip())
            elif isinstance(grp, Sequence):
                parts = [str(x).strip() for x in grp if str(x).strip()]
                if parts:
                    lines.append("|".join(parts))
        return "\n".join(lines)
    return ""


def _format_prefill_csv(raw: Any) -> str:
    if isinstance(raw, str):
        return raw.strip()
    if isinstance(raw, Sequence):
        return ", ".join(str(x).strip() for x in raw if str(x).strip())
    return ""


def _case_icon(path: str) -> str:
    return (
        '<svg width="17" height="17" viewBox="0 0 16 16" fill="none" stroke="currentColor" '
        'stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
        f'<path d="{path}"/></svg>'
    )


def _render_cases_tab(
    *,
    cases: Sequence[EvalCase],
    corpus_gap_warnings: Sequence[str],
    prefill_case: Mapping[str, Any] | None,
    split_filter: str,
    category_filter: str,
    query_filter: str,
    form_error: str = "",
) -> str:
    # 1. Corpus gap upgrade banner
    gap_banner_html = ""
    clean_warnings = [str(w).strip() for w in corpus_gap_warnings if str(w).strip()]
    if clean_warnings:
        gap_items: list[str] = []
        for warn in clean_warnings:
            m = _CASE_ID_PREFIX_RE.match(warn)
            cid_hint = m.group(1) if m else ""
            upgrade_href = (
                f"/dashboard/eval?tab=cases&prefill_case_id={_url_q(cid_hint)}&prefill_action=answer#eval-case-editor"
                if cid_hint
                else "/dashboard/eval?tab=cases&prefill_action=answer#eval-case-editor"
            )
            gap_body = (
                f'<p class="eval-case-question">{_esc(warn)}</p>'
                f'<a class="button button--quiet button--xs" href="{_esc(upgrade_href)}">升级为可答题</a>'
            )
            gap_items.append(f'<li>{compact_item(_esc(warn), gap_body)}</li>')
        gap_banner_html = (
            '<section class="eval-gap-banner" aria-labelledby="eval-gap-title">'
            '<div class="eval-gap-head">'
            f'<h2 id="eval-gap-title">语料缺口升级提醒（{len(clean_warnings)} 项）</h2>'
            '<span class="badge ochre">新语料已覆盖原 corpus_gap 主题</span>'
            "</div>"
            f'<ul class="eval-gap-list">{"".join(gap_items)}</ul>'
            "</section>"
        )

    # 2. Summary counts & filtering
    all_cases = list(cases)
    dev_total = sum(1 for c in all_cases if c.split == "dev")
    holdout_total = sum(1 for c in all_cases if c.split == "holdout")

    clean_split = split_filter if split_filter in VALID_SPLITS else "all"
    clean_cat = category_filter if category_filter in VALID_CATEGORIES else "all"
    clean_q = str(query_filter or "").strip()
    q_lower = clean_q.casefold()

    filtered_cases: list[EvalCase] = []
    for c in all_cases:
        if clean_split != "all" and c.split != clean_split:
            continue
        if clean_cat != "all" and c.category != clean_cat:
            continue
        if q_lower:
            haystack = " ".join(
                [
                    c.case_id,
                    c.question,
                    c.intent_group,
                    c.expected_action,
                    c.gap_topic,
                    c.notes,
                    c.fixture.original_question,
                    c.fixture.clarify_prompt,
                    c.fixture.case_summary,
                    " ".join(c.expected_preset_ids),
                    " ".join(c.gap_keywords),
                ]
            ).casefold()
            if q_lower not in haystack:
                continue
        filtered_cases.append(c)

    # Filter bar panel
    split_opts = [
        f'<option value="all"{" selected" if clean_split == "all" else ""}>全部切分 ({len(all_cases)})</option>',
        f'<option value="dev"{" selected" if clean_split == "dev" else ""}>dev 调参集 ({dev_total})</option>',
        f'<option value="holdout"{" selected" if clean_split == "holdout" else ""}>holdout 验收集 ({holdout_total})</option>',
    ]
    cat_opts = [
        f'<option value="all"{" selected" if clean_cat == "all" else ""}>全部类别</option>'
    ]
    for cat in _CATEGORY_ORDER:
        sel = " selected" if clean_cat == cat else ""
        cat_opts.append(f'<option value="{_esc(cat)}"{sel}>{_esc(_CATEGORY_LABELS.get(cat, cat))} ({cat})</option>')

    filter_panel = (
        '<section class="panel panel--span-12" aria-labelledby="eval-cases-filter-title">'
        '<div class="panel-head">'
        '<h2 id="eval-cases-filter-title">题库检索与统计</h2>'
        '<div class="eval-summary-badges">'
        f'<span class="badge muted">总计 {len(all_cases)} 题</span>'
        f'<span class="badge eval-badge-teal">dev {dev_total}</span>'
        f'<span class="badge ochre">holdout {holdout_total}</span>'
        "</div>"
        "</div>"
        '<form class="eval-filter-bar" method="get" action="/dashboard/eval">'
        '<input type="hidden" name="tab" value="cases">'
        '<label class="eval-field">切分 (split)'
        f'<select class="form-control" name="split">{"".join(split_opts)}</select></label>'
        '<label class="eval-field">类别 (category)'
        f'<select class="form-control" name="category">{"".join(cat_opts)}</select></label>'
        '<label class="eval-field eval-field--grow">关键词搜索'
        f'<input class="form-control" type="search" name="q" value="{_esc(clean_q)}" '
        'placeholder="搜索题号、问题正文、intent_group、gap_topic…"></label>'
        '<div class="eval-run-actions">'
        '<button class="button button--quiet" type="submit">筛选</button>'
        '<a class="button button--quiet" href="/dashboard/eval?tab=cases">重置</a>'
        '<a class="button button--quiet" href="/dashboard/eval/cases/export" download>导出题库 (.jsonl)</a>'
        "</div>"
        "</form>"
        "</section>"
    )

    # 3. Add/override form with optional prefill
    pf = prefill_case if isinstance(prefill_case, Mapping) else {}
    has_prefill = any(
        str(pf.get(k) or "").strip()
        for k in ("case_id", "question", "expected_action", "intent_group", "gap_topic")
    )
    pf_case_id = str(pf.get("case_id") or "").strip()
    pf_split = str(pf.get("split") or "dev").strip()
    if pf_split not in VALID_SPLITS:
        pf_split = "dev"
    pf_cat = str(pf.get("category") or "answer").strip()
    if pf_cat not in VALID_CATEGORIES:
        pf_cat = "answer"
    pf_intent = str(pf.get("intent_group") or "").strip()
    pf_question = str(pf.get("question") or "").strip()
    pf_msg_type = str(pf.get("msg_type") or "text").strip()
    pf_event = str(pf.get("event") or "").strip()
    pf_action = str(pf.get("expected_action") or "answer").strip()
    if pf_action not in VALID_ACTIONS:
        pf_action = "answer"
    pf_presets = _format_prefill_csv(pf.get("expected_preset_ids"))
    pf_ev_file = str(pf.get("evidence_file") or "").strip()
    pf_ev_sec = str(pf.get("evidence_section") or "").strip()
    if not pf_ev_file and isinstance(pf.get("evidence_refs"), Sequence) and pf.get("evidence_refs"):
        first_ref = pf["evidence_refs"][0]
        if isinstance(first_ref, Mapping):
            pf_ev_file = str(first_ref.get("file_name") or "").strip()
            pf_ev_sec = str(first_ref.get("section_title") or "").strip()
    pf_mia = _format_prefill_must_include(pf.get("must_include_any"))
    pf_mni = _format_prefill_csv(pf.get("must_not_include"))
    pf_abstain = str(pf.get("abstain_reason") or "").strip()
    if pf_abstain not in VALID_ABSTAIN_REASONS:
        pf_abstain = ""
    pf_gap_topic = str(pf.get("gap_topic") or "").strip()
    pf_gap_kw = _format_prefill_csv(pf.get("gap_keywords"))
    pf_todo_raw = pf.get("expect_staff_todo")
    if pf_todo_raw is True or str(pf_todo_raw).strip().lower() == "true":
        pf_todo = "true"
    elif pf_todo_raw is False or str(pf_todo_raw).strip().lower() == "false":
        pf_todo = "false"
    else:
        pf_todo = ""

    pf_fixture = pf.get("fixture") if isinstance(pf.get("fixture"), Mapping) else {}
    pf_fkind = str(pf.get("fixture_kind") or pf_fixture.get("kind") or "").strip()
    pf_forig = str(pf.get("original_question") or pf_fixture.get("original_question") or "").strip()
    pf_fclarify = str(pf.get("clarify_prompt") or pf_fixture.get("clarify_prompt") or "").strip()
    pf_fcstatus = str(pf.get("case_status") or pf_fixture.get("case_status") or "replied").strip()
    pf_fcsummary = str(pf.get("case_summary") or pf_fixture.get("case_summary") or "").strip()
    pf_fstaff = str(pf.get("last_staff_reply") or "").strip()
    if not pf_fstaff and isinstance(pf_fixture.get("recent_messages"), Sequence):
        for msg in reversed(pf_fixture["recent_messages"]):
            if isinstance(msg, Mapping) and str(msg.get("role") or "").strip() == "staff":
                pf_fstaff = str(msg.get("content") or "").strip()
                if pf_fstaff:
                    break

    editor_cat_opts = "".join(
        f'<option value="{_esc(c)}"{" selected" if pf_cat == c else ""}>{_esc(_CATEGORY_LABELS.get(c, c))} ({_esc(c)})</option>'
        for c in _CATEGORY_ORDER
    )
    editor_action_opts = "".join(
        f'<option value="{_esc(a)}"{" selected" if pf_action == a else ""}>{_esc(_ACTION_LABELS.get(a, a))}</option>'
        for a in _ACTION_ORDER
    )
    editor_abstain_opts = "".join(
        f'<option value="{_esc(r)}"{" selected" if pf_abstain == r else ""}>{_esc(_ABSTAIN_REASON_LABELS.get(r, r))}</option>'
        for r in ("", "corpus_gap", "permanent_abstain")
    )
    editor_msg_type_opts = "".join(
        f'<option value="{_esc(t)}"{" selected" if pf_msg_type == t else ""}>{_esc(_MSG_TYPE_LABELS.get(t, t))}</option>'
        for t in dict.fromkeys((*_MSG_TYPE_LABELS, pf_msg_type))
    )

    editor_form = (
        _render_notice(form_error, "error")
        + '<form class="eval-editor-body" method="post" action="/dashboard/eval/cases/save">'
        '<div class="eval-form-grid">'
        '<label class="eval-field">题号 (case_id)*'
        f'<input class="form-control" name="case_id" value="{_esc(pf_case_id)}" required placeholder="如 eval_069 或 eval_043">'
        "</label>"
        '<label class="eval-field">切分 (split)*'
        '<select class="form-control" name="split">'
        f'<option value="dev"{" selected" if pf_split == "dev" else ""}>dev（调参集）</option>'
        f'<option value="holdout"{" selected" if pf_split == "holdout" else ""}>holdout（验收集）</option>'
        "</select></label>"
        '<label class="eval-field">类别 (category)*'
        f'<select class="form-control" name="category">{editor_cat_opts}</select></label>'
        '<label class="eval-field">意图组 (intent_group)*'
        f'<input class="form-control" name="intent_group" value="{_esc(pf_intent)}" required placeholder="同组不可跨 dev/holdout">'
        "</label>"
        '<label class="eval-field">预期动作 (expected_action)*'
        f'<select class="form-control" name="expected_action">{editor_action_opts}</select></label>'
        '<label class="eval-field">是否预期建人工待办 (expect_staff_todo)'
        '<select class="form-control" name="expect_staff_todo">'
        f'<option value=""{" selected" if pf_todo == "" else ""}>不限 (null)</option>'
        f'<option value="false"{" selected" if pf_todo == "false" else ""}>否 (false)</option>'
        f'<option value="true"{" selected" if pf_todo == "true" else ""}>是 (true)</option>'
        "</select></label>"
        "</div>"
        '<div class="eval-form-grid">'
        '<label class="eval-field">消息类型 (msg_type)'
        f'<select class="form-control" id="eval-case-msg-type" name="msg_type">{editor_msg_type_opts}</select></label>'
        '<label class="eval-field">事件类型 (event)'
        f'<input class="form-control" name="event" value="{_esc(pf_event)}" placeholder="如 VIEW / CLICK / subscribe">'
        '</label></div>'
        '<label class="eval-field">测试问题正文（文本消息必填）'
        f'<textarea class="form-control" name="question" rows="2"{" required" if pf_msg_type == "text" else ""} '
        f'placeholder="输入脱敏后的读者提问文本">{_esc(pf_question)}</textarea>'
        "</label>"
        '<div class="eval-form-grid">'
        '<label class="eval-field">允许预设模板 ID（逗号分隔 expected_preset_ids）'
        f'<input class="form-control" name="expected_preset_ids" value="{_esc(pf_presets)}" placeholder="如 preset_book_renewal">'
        "</label>"
        '<label class="eval-field">0.* 语料证据文件 (evidence_file)'
        f'<input class="form-control" name="evidence_file" value="{_esc(pf_ev_file)}" placeholder="如 0. 常见问题.md">'
        "</label>"
        '<label class="eval-field">证据小节标题 (evidence_section)'
        f'<input class="form-control" name="evidence_section" value="{_esc(pf_ev_sec)}" placeholder="如 书刊借阅 (15)">'
        "</label>"
        "</div>"
        '<div class="eval-form-grid">'
        '<label class="eval-field">必备关键事实词组（每行一组同义词，用 | 分隔 must_include_any）'
        f'<textarea class="form-control" name="must_include_any" rows="3" placeholder="15天|15 天&#10;续借一次|续借1次">{_esc(pf_mia)}</textarea>'
        "</label>"
        '<label class="eval-field">禁止幻觉词（逗号分隔 must_not_include）'
        f'<textarea class="form-control" name="must_not_include" rows="3" placeholder="已为您办理, 免费免交">{_esc(pf_mni)}</textarea>'
        "</label>"
        "</div>"
        '<div class="eval-form-grid">'
        '<label class="eval-field">拒答子原因 (abstain_reason)'
        f'<select class="form-control" name="abstain_reason">{editor_abstain_opts}</select></label>'
        '<label class="eval-field">语料缺口主题 (gap_topic)'
        f'<input class="form-control" name="gap_topic" value="{_esc(pf_gap_topic)}" placeholder="如 silent_pod / locker">'
        "</label>"
        '<label class="eval-field">缺口检测关键词（逗号分隔 gap_keywords）'
        f'<input class="form-control" name="gap_keywords" value="{_esc(pf_gap_kw)}" placeholder="如 静音舱, 静音仓">'
        "</label>"
        "</div>"
        '<fieldset class="eval-fieldset">'
        "<legend>可选多轮状态夹具 (fixture)</legend>"
        '<div class="eval-form-grid">'
        '<label class="eval-field">夹具类型 (fixture_kind)'
        '<select class="form-control" name="fixture_kind">'
        f'<option value=""{" selected" if not pf_fkind else ""}>无夹具（单轮提问）</option>'
        f'<option value="active_clarification"{" selected" if pf_fkind == "active_clarification" else ""}>active_clarification · 澄清二轮</option>'
        f'<option value="active_staff_case"{" selected" if pf_fkind == "active_staff_case" else ""}>active_staff_case · 活跃工单续接</option>'
        "</select></label>"
        '<label class="eval-field">首轮原问题 (original_question)'
        f'<textarea class="form-control" name="original_question" rows="2" placeholder="澄清夹具首轮问题，如 预约">{_esc(pf_forig)}</textarea>'
        "</label>"
        '<label class="eval-field">系统追问语 (clarify_prompt)'
        f'<textarea class="form-control" name="clarify_prompt" rows="2" placeholder="澄清夹具系统追问文本">{_esc(pf_fclarify)}</textarea>'
        "</label>"
        '<label class="eval-field">工单状态 (case_status)'
        '<select class="form-control" name="case_status">'
        f'<option value="replied"{" selected" if pf_fcstatus != "open" else ""}>replied（已回复）</option>'
        f'<option value="open"{" selected" if pf_fcstatus == "open" else ""}>open（待处理）</option>'
        "</select></label>"
        '<label class="eval-field">工单摘要 (case_summary)'
        f'<textarea class="form-control" name="case_summary" rows="2" placeholder="活跃工单主题摘要">{_esc(pf_fcsummary)}</textarea>'
        "</label>"
        '<label class="eval-field">最近馆员回复 (last_staff_reply)'
        f'<textarea class="form-control" name="last_staff_reply" rows="2" placeholder="用于 active_staff_case 上下文">{_esc(pf_fstaff)}</textarea>'
        "</label>"
        "</div>"
        "</fieldset>"
        '<div class="eval-run-actions">'
        '<button class="button" type="submit">保存评测题</button>'
        "</div>"
        "</form>"
    )
    edit_icon = _case_icon("M2 14l3.5-.8L14 4.7 11.3 2 2.8 10.5zM9.5 3.8l2.7 2.7")
    run_icon = _case_icon("M4 2l9 6-9 6z")
    delete_icon = _case_icon("M2 4h12M6 4V2h4v2M3.5 4l.8 10h7.4l.8-10M6.5 7v4M9.5 7v4")
    editor_dialog = action_dialog(
        "eval-case-editor", "新增评测题", editor_form, icon_svg=_case_icon("M2 8h12M8 2v12"),
        title="新增 / 编辑评测题", opened=has_prefill or bool(form_error),
    )

    # 4. Compact cases list
    if not filtered_cases:
        list_body = '<p class="panel-note">当前筛选条件下没有匹配的评测题。</p>'
    else:
        rows_html: list[str] = []
        for c in filtered_cases:
            split_badge = (
                '<span class="badge eval-badge-teal">dev</span>'
                if c.split == "dev"
                else '<span class="badge ochre">holdout</span>'
            )
            cat_badge = f'<span class="badge muted">{_esc(_CATEGORY_LABELS.get(c.category, c.category))}</span>'
            action_badge = f'<span class="badge good">{_esc(c.expected_action)}</span>'
            gap_badge = ""
            if c.abstain_reason == "corpus_gap":
                gap_badge = f'<span class="badge ochre">corpus_gap:{_esc(c.gap_topic or "gap")}</span>'
            elif c.abstain_reason == "permanent_abstain":
                gap_badge = '<span class="badge muted">permanent_abstain</span>'
            fixture_badge = (
                f'<span class="badge eval-badge-teal">fixture:{_esc(c.fixture.kind)}</span>'
                if c.fixture.kind
                else ""
            )

            edit_href = (
                f"/dashboard/eval?tab=cases&split={_url_q(clean_split)}"
                f"&category={_url_q(clean_cat)}&q={_url_q(clean_q)}"
                f"&prefill_case_id={_url_q(c.case_id)}#eval-case-editor"
            )
            delete_dialog = action_dialog(
                f"eval-delete-{len(rows_html)}", f"删除 {c.case_id}",
                '<form method="post" action="/dashboard/eval/cases/delete">'
                f'<input type="hidden" name="case_id" value="{_esc(c.case_id)}">'
                f'<p>{_esc(c.question or c.case_id)}</p>'
                '<button class="button button--danger-quiet" type="submit">确认删除</button></form>',
                title=f"删除评测题 {c.case_id}？", icon_svg=delete_icon, danger=True,
            )

            sandbox_href = f"/dashboard/eval?tab=sandbox&q={_url_q(c.question)}"
            display_q = (
                c.question
                if c.question
                else f"[非文本事件 msg_type={c.msg_type}, event={c.event or '—'}]"
            )

            detail_bits: list[str] = [
                f'<span>意图组：<code class="eval-code">{_esc(c.intent_group)}</code></span>',
            ]
            if c.expected_preset_ids:
                detail_bits.append(
                    f'<span>预设 ID：<code class="eval-code">{_esc(", ".join(c.expected_preset_ids))}</code></span>'
                )
            if c.evidence_refs:
                refs_txt = "；".join(f"{r.file_name} § {r.section_title}" for r in c.evidence_refs)
                detail_bits.append(f"<span>证据出处：{_esc(refs_txt)}</span>")
            if c.must_include_any:
                mia_txt = " 且 ".join("(" + " | ".join(g) + ")" for g in c.must_include_any)
                detail_bits.append(f"<span>必备事实：{_esc(mia_txt)}</span>")
            if c.must_not_include:
                detail_bits.append(f"<span>禁词：{_esc(', '.join(c.must_not_include))}</span>")
            if c.expect_staff_todo is not None:
                detail_bits.append(f"<span>预期人工待办：{_esc('是' if c.expect_staff_todo else '否')}</span>")
            if c.fixture.kind == "active_clarification":
                detail_bits.append(
                    f"<span>澄清夹具：首轮「{_esc(c.fixture.original_question)}」，追问「{_esc(c.fixture.clarify_prompt)}」</span>"
                )
            elif c.fixture.kind == "active_staff_case":
                detail_bits.append(
                    f"<span>工单夹具：[{_esc(c.fixture.case_status)}] {_esc(c.fixture.case_summary)}</span>"
                )

            case_summary = f'<code class="eval-code">{_esc(c.case_id)}</code> {split_badge} · {_esc(display_q)}'
            case_body = (
                '<div class="eval-case-badges">'
                f'<code class="eval-code">{_esc(c.case_id)}</code>'
                f"{split_badge}{cat_badge}{action_badge}{gap_badge}{fixture_badge}"
                "</div>"
                f'<p class="eval-case-question">{_esc(display_q)}</p>'
                f'<div class="eval-kv-chips">{"".join(detail_bits)}</div>'
            )
            rows_html.append(
                f'<li>{compact_item(case_summary, case_body)}<div class="eval-case-ops">'
                f'<a href="{_esc(edit_href)}" title="编辑" aria-label="编辑 {_esc(c.case_id)}">{edit_icon}</a>'
                f'<a href="{_esc(sandbox_href)}" title="沙盒试跑" aria-label="沙盒试跑 {_esc(c.case_id)}">{run_icon}</a>'
                f'{delete_dialog}</div></li>'
            )
        list_body = f'<ul class="eval-case-list eval-bank">{"".join(rows_html)}</ul>'

    list_panel = (
        '<section class="panel panel--span-12" aria-labelledby="eval-cases-list-title">'
        '<div class="panel-head">'
        '<div class="eval-bank-title"><h2 id="eval-cases-list-title">基准评测题库列表</h2>'
        f'{editor_dialog}</div>'
        f'<span class="period-chip">显示 {len(filtered_cases)} / {len(all_cases)} 题</span>'
        f'</div>{list_body}</section>'
    )

    return f'{gap_banner_html}<div class="dashboard-grid">{filter_panel}{list_panel}</div>'


def _render_sandbox_tab(
    *,
    sandbox_result: Mapping[str, Any] | None,
    sandbox_form_defaults: Mapping[str, str] | None,
    form_error: str = "",
) -> str:
    defaults = sandbox_form_defaults if isinstance(sandbox_form_defaults, Mapping) else {}
    res = sandbox_result if isinstance(sandbox_result, Mapping) else {}

    q_val = str(defaults.get("question") or res.get("question") or "").strip()
    msg_type_val = str(defaults.get("msg_type") or res.get("msg_type") or "text").strip()
    event_val = str(defaults.get("event") or res.get("event") or "").strip()
    fkind_val = str(defaults.get("fixture_kind") or res.get("fixture_kind") or "none").strip() or "none"
    orig_q_val = str(defaults.get("original_question") or "").strip()
    clarify_val = str(defaults.get("clarify_prompt") or "").strip()
    cstatus_val = str(defaults.get("case_status") or "replied").strip()
    csummary_val = str(defaults.get("case_summary") or "").strip()
    staff_reply_val = str(defaults.get("last_staff_reply") or "").strip()

    fixture_open = " open" if fkind_val != "none" else ""

    sandbox_form = (
        _render_notice(form_error, "error")
        + '<form class="eval-editor-body" method="post" action="/dashboard/eval/sandbox" '
        'data-pending-immediate="1" data-pending-title="正在执行沙盒全链路试跑" '
        'data-pending-desc="正在隔离临时库中模拟运行 Filter → Tier 1 → Tier 2 RAG 完整决策链路，通常需要数秒，请稍候…">'
        '<label class="eval-field">读者提问内容 (question)'
        f'<textarea class="form-control" name="question" rows="3" placeholder="输入读者问题，例如：借来的书快到期了能延期几天呀？">{_esc(q_val)}</textarea>'
        "</label>"
        '<div class="eval-form-grid">'
        '<label class="eval-field">消息类型 (msg_type)'
        '<select class="form-control" name="msg_type">'
        f'<option value="text"{" selected" if msg_type_val != "event" else ""}>text · 文本消息</option>'
        f'<option value="event"{" selected" if msg_type_val == "event" else ""}>event · 微信事件</option>'
        "</select></label>"
        '<label class="eval-field">事件类型 (event，msg_type=event 时填写)'
        f'<input class="form-control" name="event" value="{_esc(event_val)}" placeholder="如 VIEW / CLICK / subscribe">'
        "</label>"
        '<label class="eval-field">前置对话夹具 (fixture_kind)'
        '<select class="form-control" name="fixture_kind">'
        f'<option value="none"{" selected" if fkind_val == "none" else ""}>none · 无夹具（单轮）</option>'
        f'<option value="active_clarification"{" selected" if fkind_val == "active_clarification" else ""}>active_clarification · 澄清二轮</option>'
        f'<option value="active_staff_case"{" selected" if fkind_val == "active_staff_case" else ""}>active_staff_case · 活跃工单续接</option>'
        "</select></label>"
        "</div>"
        f'<details class="queue-details"{fixture_open}>'
        "<summary>配置多轮澄清 / 活跃工单夹具参数（可选）</summary>"
        '<div class="eval-fieldset">'
        '<div class="eval-form-grid">'
        '<label class="eval-field">首轮原问题 (original_question)'
        f'<input class="form-control" name="original_question" value="{_esc(orig_q_val)}" placeholder="如 预约">'
        "</label>"
        '<label class="eval-field">系统追问语 (clarify_prompt)'
        f'<input class="form-control" name="clarify_prompt" value="{_esc(clarify_val)}" placeholder="请问您想咨询图书预约还是座位预约？">'
        "</label>"
        '<label class="eval-field">活跃工单状态 (case_status)'
        '<select class="form-control" name="case_status">'
        f'<option value="replied"{" selected" if cstatus_val != "open" else ""}>replied（已回复）</option>'
        f'<option value="open"{" selected" if cstatus_val == "open" else ""}>open（待处理）</option>'
        "</select></label>"
        '<label class="eval-field">工单摘要 (case_summary)'
        f'<input class="form-control" name="case_summary" value="{_esc(csummary_val)}" placeholder="如 静音舱预约操作咨询">'
        "</label>"
        '<label class="eval-field">馆员最近一条回复 (last_staff_reply)'
        f'<input class="form-control" name="last_staff_reply" value="{_esc(staff_reply_val)}" placeholder="如 请切换东海岸馆区后重试">'
        "</label>"
        "</div>"
        "</div>"
        "</details>"
        '<div class="eval-run-actions">'
        '<button class="button" type="submit">沙盒试跑（零写入、不发微信）</button>'
        "</div>"
        "</form>"
    )
    sandbox_dialog = action_dialog(
        "eval-sandbox-config", "配置沙盒试跑", sandbox_form,
        opened=bool(form_error or (q_val and not res)),
    )
    form_panel = (
        '<section class="panel panel--span-12" aria-labelledby="eval-sandbox-title">'
        '<div class="panel-head">'
        '<h2 id="eval-sandbox-title">单题试跑</h2>'
        '<div class="eval-run-actions">'
        '<span class="badge good">零写入 · 隔离执行</span>'
        f'{sandbox_dialog}</div></div></section>'
    )

    # Trace result panel
    if not res:
        trace_panel = (
            '<section class="panel panel--span-12" aria-labelledby="eval-trace-title">'
            '<div class="panel-head"><h2 id="eval-trace-title">管线执行轨迹与回复预览</h2></div>'
            '<p class="panel-note">通过「配置沙盒试跑」提交后，此处将展示 4 阶段决策链路（Filter → Tier 1a → Tier 1b /v1/systemone → Tier 2 RAG）、置信度、耗时拆解、出处核对及完整回复气泡。</p>'
            "</section>"
        )
        return f'<div class="dashboard-grid">{form_panel}{trace_panel}</div>'

    err_text = str(res.get("error") or "").strip()
    err_html = (
        f'<p class="form-notice form-notice--error" role="alert">沙盒执行异常：{_esc(err_text)}</p>'
        if err_text
        else ""
    )

    f_cat = str(res.get("filter_category") or "—").strip()
    f_reason = str(res.get("filter_reason") or "").strip()
    stage = str(res.get("stage_path") or "").strip()
    dec_route = str(res.get("decision_route") or "").strip()
    dec_err_code = str(res.get("decision_error_code") or "").strip()
    t2_err_code = str(res.get("tier2_error_code") or "").strip()
    dec_preset = str(res.get("decision_preset_id") or "").strip()
    dec_conf = res.get("decision_confidence")
    dec_ms = res.get("decision_duration_ms")
    preset_id = str(res.get("preset_id") or "").strip()
    src_url = str(res.get("source_url") or "").strip()
    sec_title = str(res.get("section_title") or "").strip()
    reply_text = str(res.get("reply_text") or "").strip()
    staff_todo = bool(res.get("create_staff_todo", False))
    total_ms = res.get("total_ms")

    # Classify step visual states
    filter_cls = "eval-step eval-step--hit" if f_cat == "question" else "eval-step eval-step--warn"
    t1a_cls = "eval-step eval-step--hit" if stage == "exact_alias" else "eval-step"
    if dec_route in {"timeout", "error"}:
        t1b_cls = "eval-step eval-step--error"
    elif stage.startswith("decision_"):
        t1b_cls = "eval-step eval-step--hit"
    elif dec_route:
        t1b_cls = "eval-step eval-step--active"
    else:
        t1b_cls = "eval-step"

    if stage in {"tier2_error_fallback", "tier2_unavailable_fallback"}:
        t2_cls = "eval-step eval-step--error"
    elif stage in {"tier2_short", "tier2_long"}:
        t2_cls = "eval-step eval-step--hit"
    elif stage.startswith("tier2_"):
        t2_cls = "eval-step eval-step--warn"
    else:
        t2_cls = "eval-step"

    conf_str = f"{_safe_float(dec_conf):.2f}" if dec_conf is not None else "—"
    t1b_meta = (
        f"route={dec_route or '未触发'} · conf={conf_str} · {_fmt_ms(dec_ms)}"
        + (f" · preset={dec_preset}" if dec_preset else "")
        + (f" · error={dec_err_code}" if dec_err_code else "")
    )
    t2_meta = (
        f"stage={stage or '未进入'}"
        + (f" · 小节「{sec_title}」" if sec_title else "")
        + (f" · error={t2_err_code}" if t2_err_code else "")
    )

    pipeline_html = (
        '<div class="eval-pipeline" aria-label="四阶段执行管线">'
        f'<div class="{filter_cls}">'
        '<span class="eval-step-num">Stage 1 · Filter</span>'
        '<h3 class="eval-step-title">前置过滤</h3>'
        f'<p class="eval-step-meta">category={_esc(f_cat)}{f" · {_esc(f_reason)}" if f_reason else ""}</p>'
        "</div>"
        f'<div class="{t1a_cls}">'
        '<span class="eval-step-num">Stage 2 · Tier 1a</span>'
        '<h3 class="eval-step-title">精确别名匹配</h3>'
        f'<p class="eval-step-meta">{"命中 " + _esc(preset_id) if stage == "exact_alias" else "未精确命中，交由后续阶段"}</p>'
        "</div>"
        f'<div class="{t1b_cls}">'
        '<span class="eval-step-num">Stage 3 · Tier 1b</span>'
        '<h3 class="eval-step-title">/v1/systemone 联合决策</h3>'
        f'<p class="eval-step-meta">{_esc(t1b_meta)}</p>'
        "</div>"
        f'<div class="{t2_cls}">'
        '<span class="eval-step-num">Stage 4 · Tier 2</span>'
        '<h3 class="eval-step-title">RAG 向量检索与出处核对</h3>'
        f'<p class="eval-step-meta">{_esc(t2_meta)}</p>'
        "</div>"
        "</div>"
    )

    todo_badge = (
        '<span class="badge urgent">create_staff_todo = True（将建人工待办）</span>'
        if staff_todo
        else '<span class="badge good">create_staff_todo = False（无需人工待办）</span>'
    )

    cite_html = ""
    if src_url or sec_title or preset_id:
        bits: list[str] = []
        if preset_id:
            bits.append(f'预设：<code class="eval-code">{_esc(preset_id)}</code>')
        if sec_title:
            bits.append(f"小节：<strong>{_esc(sec_title)}</strong>")
        if src_url:
            if _is_safe_http_url(src_url):
                bits.append(
                    f'链接：<a class="eval-link-ext" href="{_esc(src_url)}" '
                    f'target="_blank" rel="noopener noreferrer">{_esc(src_url)}</a>'
                )
            else:
                bits.append(f'链接：<code class="eval-code">{_esc(src_url)}</code>')
        cite_html = f'<p class="panel-note" style="margin:8px 0 12px">出处元数据：{" · ".join(bits)}</p>'

    reader_display = str(res.get("question") or q_val or "[事件消息]").strip()
    bot_bubble = (
        f'<p class="eval-bubble eval-bubble--bot">{_esc(reply_text)}</p>'
        if reply_text
        else '<p class="eval-bubble eval-bubble--bot">（本次分诊未生成回复正文，例如已被 Filter 静默忽略）</p>'
    )

    chat_html = (
        '<div class="eval-chat-preview" aria-label="回复效果预览">'
        '<div class="eval-bubble-row eval-bubble-row--reader">'
        '<span class="eval-bubble-who">读者输入</span>'
        f'<p class="eval-bubble eval-bubble--reader">{_esc(reader_display)}</p>'
        "</div>"
        '<div class="eval-bubble-row eval-bubble-row--bot">'
        '<span class="eval-bubble-who">智能客服拟发送回复</span>'
        f"{bot_bubble}"
        "</div>"
        "</div>"
    )

    trace_panel = (
        '<section class="panel panel--span-12" aria-labelledby="eval-trace-title">'
        '<div class="panel-head">'
        '<div><h2 id="eval-trace-title">管线执行轨迹与回复预览</h2>'
        f'<p class="panel-note">最终阶段：<code class="eval-code">{_esc(stage or f_cat)}</code> · 总耗时 {_esc(_fmt_ms(total_ms))} · 决策耗时 {_esc(_fmt_ms(dec_ms))}</p></div>'
        f"{todo_badge}"
        "</div>"
        f"{err_html}{pipeline_html}{cite_html}{chat_html}"
        "</section>"
    )

    return f'<div class="dashboard-grid">{form_panel}{trace_panel}</div>'


def _render_candidates_tab(*, candidates: Sequence[Mapping[str, Any]], form_error: str = "") -> str:
    scan_form = (
        _render_notice(form_error, "error")
        + '<p class="status-note" role="status">'
        "安全保护：扫描严格以只读 URI（<code>?mode=ro</code>）访问生产 SQLite，自动剥离读者 OpenID 与精确时间戳，"
        "并对手机号、邮箱、学号/证件号等敏感字段执行正则脱敏后再展示。"
        "</p>"
        '<form class="eval-run-form" method="post" action="/dashboard/eval/candidates/scan" '
        'data-pending-immediate="1" data-pending-title="正在扫描并脱敏提取候选样本" '
        'data-pending-desc="正在以只读模式扫描近期会话并执行敏感信息脱敏，请稍候…">'
        '<label class="eval-field">回溯天数 (days)'
        '<select class="form-control" name="days">'
        '<option value="7">最近 7 天</option>'
        '<option value="14" selected>最近 14 天</option>'
        '<option value="30">最近 30 天</option>'
        "</select></label>"
        '<label class="eval-field">返回上限 (limit)'
        '<select class="form-control" name="limit">'
        '<option value="50" selected>最多 50 条</option>'
        '<option value="100">最多 100 条</option>'
        "</select></label>"
        '<label class="eval-field">低置信度阈值 (min_confidence)'
        '<input class="form-control" type="number" name="min_confidence" value="0.75" min="0" max="1" step="0.05">'
        "</label>"
        '<div class="eval-run-actions">'
        '<button class="button" type="submit">只读扫描并脱敏提取</button>'
        "</div>"
        "</form>"
    )
    scan_dialog = action_dialog(
        "eval-cand-scan", "配置样本扫描", scan_form, opened=bool(form_error),
        icon_svg=_case_icon("M2 6V2h4M10 2h4v4M14 10v4h-4M6 14H2v-4M2 8h12"),
    )
    scan_panel = (
        '<section class="panel panel--span-12" aria-labelledby="eval-cand-scan-title">'
        '<div class="panel-head">'
        '<div class="eval-bank-title"><h2 id="eval-cand-scan-title">异常样本扫描</h2>'
        f'{scan_dialog}</div>'
        '<span class="badge good">SQLite ?mode=ro 只读</span></div></section>'
    )

    cand_items = [c for c in candidates if isinstance(c, Mapping)]
    if not cand_items:
        list_body = '<p class="panel-note">暂无待审核的脱敏失败样本。点击「配置样本扫描」开始扫描。</p>'
    else:
        rows: list[str] = []
        convert_icon = _case_icon("M8 14H2V2h8l3 3v3M5 6h4M5 9h2M12 9v6M9 12h6")
        for idx, cand in enumerate(cand_items, start=1):
            question = str(
                cand.get("question")
                or cand.get("scrubbed_question")
                or cand.get("scrubbed_text")
                or cand.get("text")
                or ""
            ).strip()
            date_bucket = str(cand.get("date_bucket") or "近期").strip()
            reasons = _normalize_str_list(cand.get("candidate_reasons"))
            redactions = _normalize_str_list(cand.get("redaction_tags"))
            suggested = str(cand.get("suggested_action") or "abstain").strip()
            if suggested not in VALID_ACTIONS:
                suggested = "abstain"
            occurrences = _safe_int(
                cand.get("occurrence_count", cand.get("count", cand.get("occurrences"))),
                0,
            )

            reason_badges = "".join(
                f'<span class="badge urgent">{_esc(r)}</span>' for r in reasons
            )
            redact_badges = "".join(
                f'<span class="badge eval-badge-teal">已脱敏:{_esc(tag)}</span>'
                for tag in redactions
            )
            occ_html = f'<span class="badge muted">出现 {occurrences} 次</span>' if occurrences > 1 else ""
            convert_href = (
                f"/dashboard/eval?tab=cases&prefill_q={_url_q(question)}"
                f"&prefill_action={_url_q(suggested)}#eval-case-editor"
            )

            cand_summary = f'<span class="draft-id">#{idx}</span> {_esc(date_bucket)} · {_esc(question or "（空文本）")}'
            cand_body = (
                '<div class="eval-case-head">'
                '<div class="eval-case-badges">'
                f'<span class="draft-id">#{idx}</span>'
                f'<span class="badge muted">{_esc(date_bucket)}</span>'
                f"{occ_html}"
                "</div>"
                f'<span class="badge ochre">建议动作：{_esc(suggested)}</span>'
                "</div>"
                f'<p class="eval-case-question">{_esc(question or "（空文本）")}</p>'
                '<div class="eval-candidate-tags">'
                f"{reason_badges}{redact_badges}"
                "</div>"
                '<div class="eval-candidate-foot">'
                '<span class="panel-note">已剥离 OpenID · 人工复核后入库</span>'
                "</div>"
            )
            rows.append(
                f'<li>{compact_item(cand_summary, cand_body)}<div class="eval-case-ops">'
                f'<a href="{_esc(convert_href)}" title="转为评测题" aria-label="转为评测题 #{idx}">'
                f'{convert_icon}</a></div></li>'
            )
        list_body = f'<ul class="eval-case-list">{"".join(rows)}</ul>'

    list_panel = (
        '<section class="panel panel--span-12" aria-labelledby="eval-cand-list-title">'
        '<div class="panel-head">'
        '<h2 id="eval-cand-list-title">脱敏候选样本池</h2>'
        f'<span class="period-chip">共 {len(cand_items)} 条</span>'
        "</div>"
        f"{list_body}"
        "</section>"
    )

    return f'<div class="dashboard-grid">{scan_panel}{list_panel}</div>'


def render_eval_workbench(
    *,
    active_tab: str = "runs",
    active_report: Mapping[str, Any] | None = None,
    history_reports: Sequence[Mapping[str, Any]] = (),
    history_count: int | None = None,
    running_job: Mapping[str, Any] | None = None,
    cases: Sequence[EvalCase] = (),
    custom_case_ids: set[str] | frozenset[str] = frozenset(),
    corpus_gap_warnings: Sequence[str] = (),
    sandbox_result: Mapping[str, Any] | None = None,
    sandbox_form_defaults: Mapping[str, str] | None = None,
    candidates: Sequence[Mapping[str, Any]] = (),
    candidates_count: int | None = None,
    prefill_case: Mapping[str, Any] | None = None,
    split_filter: str = "all",
    category_filter: str = "all",
    status_filter: str = "all",
    query_filter: str = "",
    notice: str = "",
    notice_kind: str = "info",
    current_username: str = "admin",
) -> str:
    """Render pure HTML fragment (inner ``<main>``) for the 4-tab Evaluation Workbench."""
    tab = active_tab if active_tab in _VALID_TABS else "runs"
    clean_user = str(current_username or "admin").strip()

    page_head = (
        '<section class="page-head page-head--compact" aria-labelledby="eval-page-title">'
        '<div class="page-title-group">'
        '<h1 id="eval-page-title">评测工作台</h1>'
        "</div>"
        '<div class="page-meta">'
        f'<span class="updated-at">操作员：{_esc(clean_user)}</span>'
        "</div>"
        "</section>"
    )

    resolved_history_count = (
        max(0, int(history_count))
        if history_count is not None
        else sum(1 for h in history_reports if isinstance(h, Mapping))
    )
    resolved_cand_count = (
        max(0, int(candidates_count))
        if candidates_count is not None
        else sum(1 for c in candidates if isinstance(c, Mapping))
    )
    tabs_spec: tuple[tuple[str, str, str, int | None], ...] = (
        ("runs", "/dashboard/eval?tab=runs", "评测报告", resolved_history_count),
        ("cases", "/dashboard/eval?tab=cases", "基准题库", len(cases)),
        ("sandbox", "/dashboard/eval?tab=sandbox", "单题试跑", None),
        ("candidates", "/dashboard/eval?tab=candidates", "异常样本", resolved_cand_count),
    )
    tab_links: list[str] = []
    for key, href, label, cnt in tabs_spec:
        current_attr = ' aria-current="page"' if tab == key else ""
        cnt_html = f' <span class="view-tab-count">{cnt}</span>' if cnt is not None else ""
        tab_links.append(f'<a href="{href}"{current_attr}>{_esc(label)}{cnt_html}</a>')
    tabs_html = f'<nav class="view-tabs" aria-label="评测工作台视图">{"".join(tab_links)}</nav>'
    form_error = notice if notice_kind == "error" else ""
    notice_html = "" if form_error else _render_notice(notice, notice_kind)

    if tab == "cases":
        body_html = _render_cases_tab(
            cases=cases,
            corpus_gap_warnings=corpus_gap_warnings,
            prefill_case=prefill_case,
            split_filter=split_filter,
            category_filter=category_filter,
            query_filter=query_filter,
            form_error=form_error,
        )
    elif tab == "sandbox":
        effective_sandbox_defaults = sandbox_form_defaults
        if effective_sandbox_defaults is None and str(query_filter or "").strip():
            effective_sandbox_defaults = {"question": str(query_filter).strip()}
        body_html = _render_sandbox_tab(
            sandbox_result=sandbox_result,
            sandbox_form_defaults=effective_sandbox_defaults,
            form_error=form_error,
        )
    elif tab == "candidates":
        body_html = _render_candidates_tab(candidates=candidates, form_error=form_error)
    else:
        body_html = _render_runs_tab(
            active_report=active_report,
            history_reports=history_reports,
            running_job=running_job,
            status_filter=status_filter,
            cases=cases,
            form_error=form_error,
        )

    return f"{page_head}{tabs_html}{notice_html}{body_html}"

