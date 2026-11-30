"""Server-rendered HTML workbench and standalone demo for Step 6 Evaluation.

Pure Python string rendering with strict ``html.escape(..., quote=True)`` on all
untrusted data, zero inline event handlers (strict CSP compatible), accessible
semantic HTML5, and full reuse of ``docs/dashboard-demo/dashboard.css`` tokens.
"""

from __future__ import annotations

import base64
from collections.abc import Mapping, Sequence
import html
import math
from pathlib import Path
import re
from typing import Any
from urllib.parse import quote

from .eval_schema import (
    VALID_ABSTAIN_REASONS,
    VALID_ACTIONS,
    VALID_CATEGORIES,
    VALID_SPLITS,
    EvalCase,
    EvalFixture,
    EvidenceRef,
)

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
    "ignore",
    "case_followup",
    "case_ack_close",
)

_ABSTAIN_REASON_LABELS: dict[str, str] = {
    "": "无（非拒答题）",
    "corpus_gap": "语料缺口 (corpus_gap)",
    "permanent_abstain": "永久超范围 (permanent_abstain)",
}

_NOTICE_CLASS_BY_KIND: dict[str, tuple[str, str]] = {
    "error": ("form-notice form-notice--error", "alert"),
    "warn": ("form-notice form-notice--warn", "status"),
    "warning": ("form-notice form-notice--warn", "status"),
    "info": ("form-notice", "status"),
    "success": ("form-notice", "status"),
}

_CASE_ID_PREFIX_RE = re.compile(r"^([A-Za-z0-9_.-]+)")

_EVAL_FAVICON_DATA_URI = (
    "data:image/svg+xml,%3Csvg xmlns=%27http://www.w3.org/2000/svg%27 viewBox=%270 0 32 32%27%3E"
    "%3Crect width=%2732%27 height=%2732%27 rx=%275%27 fill=%27%231e4334%27/%3E"
    "%3Ctext x=%2716%27 y=%2722%27 text-anchor=%27middle%27 font-size=%2718%27 "
    "font-family=%27sans-serif%27 fill=%27%23fcfbf7%27%3E%E9%A6%86%3C/text%3E%3C/svg%3E"
)


EVAL_EXTRA_CSS: str = """
/* ============================================================
   Step 6 Evaluation Workbench (.eval-*)
   Matches Reading Room OKLCH tokens from dashboard.css
   ============================================================ */
.eval-kpi-strip {
  grid-template-columns: repeat(5, minmax(0, 1fr));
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

.eval-history-link {
  display: flex;
  flex-direction: column;
  gap: 4px;
  padding: 9px 11px;
  border-radius: var(--radius-small);
  border: 1px solid var(--rule);
  background: var(--surface);
  text-decoration: none;
  transition: border-color 140ms var(--ease), background-color 140ms var(--ease);
}

.eval-history-link[aria-current="true"] {
  border-color: var(--green-border);
  background: var(--green-soft);
}

@media (hover: hover) {
  .eval-history-link:hover:not([aria-current="true"]) {
    background: var(--surface-tint);
    border-color: var(--rule-strong);
  }
}

.eval-history-top {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 6px;
}

.eval-history-id {
  display: inline-flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
  min-width: 0;
  font-size: 12.5px;
  color: var(--ink);
  font-weight: 600;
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

.eval-diag-details > summary::-webkit-details-marker {
  display: none;
}

.eval-diag-row {
  display: grid;
  grid-template-columns: 74px 92px minmax(0, 1fr) 172px 124px 62px;
  align-items: center;
  gap: 8px 10px;
  padding: 10px 8px;
  list-style: none;
  cursor: pointer;
  font-size: 12.5px;
  transition: background-color 140ms var(--ease);
}

@media (hover: hover) {
  .eval-diag-row:hover {
    background: var(--surface-tint);
  }
}

.eval-diag-details[open] > .eval-diag-row {
  background: var(--surface-tint);
}

.eval-diag-head {
  display: grid;
  grid-template-columns: 74px 92px minmax(0, 1fr) 172px 124px 62px;
  align-items: center;
  gap: 8px 10px;
  padding: 7px 8px;
  border-bottom: 1px solid var(--rule-strong);
  border-radius: var(--radius-small) var(--radius-small) 0 0;
  background: var(--surface-tint);
  color: var(--muted);
  font-size: 11.5px;
  font-weight: 600;
}

.eval-diag-id {
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  font-size: 12px;
  color: var(--ink);
  font-weight: 600;
  overflow-wrap: anywhere;
}

.eval-diag-q {
  min-width: 0;
  color: var(--ink);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.eval-diag-actions {
  display: inline-flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 4px;
  font-size: 12px;
  color: var(--body-ink);
  min-width: 0;
}

.eval-diag-stage {
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  font-size: 11.5px;
  color: var(--muted);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.eval-diag-ms {
  text-align: right;
  color: var(--muted);
  font-size: 12px;
  white-space: nowrap;
}

.eval-diag-body {
  padding: 12px 14px 14px;
  background: var(--surface-tint);
  border-top: 1px dashed var(--rule);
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
  flex-wrap: wrap;
  gap: 6px 12px;
  font-size: 12px;
  color: var(--muted);
}

.eval-kv-chips code,
.eval-code {
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  font-size: 11.5px;
  color: var(--ink);
  padding: 1px 5px;
  border-radius: 4px;
  background: var(--surface);
  border: 1px solid var(--rule);
  overflow-wrap: anywhere;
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

.eval-gap-item {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 8px 12px;
  padding: 7px 10px;
  border-radius: var(--radius-small);
  background: var(--surface);
  border: 1px solid var(--ochre-border);
  font-size: 12.5px;
  color: var(--ink);
}

.eval-gap-text {
  flex: 1 1 240px;
  min-width: 0;
  overflow-wrap: anywhere;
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

.eval-editor-drawer {
  grid-column: span 12;
  background: var(--surface);
  border: 1px solid var(--rule);
  border-radius: var(--radius-medium);
  overflow: hidden;
}

.eval-editor-drawer > summary {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  padding: 13px 18px;
  cursor: pointer;
  list-style: none;
  color: var(--ink);
  font-family: var(--font-serif);
  font-size: 15px;
  font-weight: 600;
  background: var(--surface-tint);
}

.eval-editor-drawer > summary::-webkit-details-marker {
  display: none;
}

.eval-editor-drawer > summary::after {
  content: "展开表单";
  font-family: var(--font-sans);
  font-size: 12px;
  font-weight: 600;
  color: var(--green);
}

.eval-editor-drawer[open] > summary {
  border-bottom: 1px solid var(--rule);
}

.eval-editor-drawer[open] > summary::after {
  content: "收起表单";
}

.eval-editor-body {
  padding: 16px 18px 18px;
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.eval-form-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(190px, 1fr));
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

.eval-case-row {
  padding: 12px 0;
  border-bottom: 1px solid var(--rule);
  display: flex;
  flex-direction: column;
  gap: 7px;
}

.eval-case-row:first-child {
  padding-top: 2px;
}

.eval-case-row:last-child {
  border-bottom: 0;
  padding-bottom: 2px;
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

.eval-case-ops {
  display: inline-flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
}

.eval-case-ops form {
  margin: 0;
}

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

.eval-candidate-list {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(300px, 1fr));
  gap: 12px;
}

.eval-candidate-card {
  padding: 14px 16px;
  border-radius: var(--radius-medium);
  border: 1px solid var(--rule);
  background: var(--surface);
  display: flex;
  flex-direction: column;
  justify-content: space-between;
  gap: 10px;
  min-width: 0;
}

.eval-candidate-q {
  margin: 0;
  color: var(--ink);
  font-size: 13.5px;
  font-weight: 550;
  line-height: 1.55;
  overflow-wrap: anywhere;
}

.eval-candidate-tags {
  display: flex;
  flex-wrap: wrap;
  gap: 5px;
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

.eval-demo-banner {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 8px 14px;
  margin-bottom: 14px;
  padding: 10px 14px;
  border-radius: var(--radius-medium);
  border: 1px solid var(--green-border);
  background: var(--green-soft);
  color: var(--ink);
  font-size: 13px;
}

.eval-demo-banner strong {
  color: var(--green);
}

.eval-demo-toast {
  margin-bottom: 12px;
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
  .eval-diag-head {
    display: none;
  }
  .eval-diag-row {
    grid-template-columns: auto auto minmax(0, 1fr);
    gap: 5px 8px;
  }
  .eval-diag-actions,
  .eval-diag-stage,
  .eval-diag-ms {
    grid-column: 1 / -1;
    text-align: left;
  }
  .eval-detail-grid {
    grid-template-columns: minmax(0, 1fr);
  }
}

.eval-progress-card {
  margin-top: 12px;
  padding: 12px 14px;
  border: 1px solid var(--ochre-border);
  border-radius: var(--radius);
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

.eval-progress-feed-item {
  display: grid;
  grid-template-columns: auto auto minmax(0, 1fr) auto auto;
  align-items: center;
  gap: 8px;
  min-width: 0;
}

.eval-progress-feed-q {
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  color: var(--ink);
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
  .eval-candidate-list {
    grid-template-columns: minmax(0, 1fr);
  }
  .eval-bubble-row {
    max-width: 100%;
  }
  .eval-progress-feed-item {
    grid-template-columns: auto auto minmax(0, 1fr);
  }
}
"""


def _esc(value: object) -> str:
    return html.escape(str(value if value is not None else ""), quote=True)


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


def _fmt_pct(part: float, total: float) -> str:
    if total <= 0 or not math.isfinite(part) or not math.isfinite(total):
        return "0.0%"
    val = max(0.0, min(100.0, (part / total) * 100.0))
    return f"{val:.1f}%"


def _fmt_rate_maybe(rate: object) -> str:
    val = _safe_float(rate, -1.0)
    if val < 0:
        return "—"
    pct = val * 100.0 if val <= 1.0 else val
    pct = max(0.0, min(100.0, pct))
    return f"{pct:.1f}%"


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


def _render_notice(notice: str, notice_kind: str = "info") -> str:
    clean = str(notice or "").strip()
    if not clean:
        return ""
    kind = str(notice_kind or "info").strip().lower()
    css_class, role = _NOTICE_CLASS_BY_KIND.get(kind, ("form-notice", "status"))
    return f'<p class="{css_class}" role="{role}">{_esc(clean)}</p>'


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
                    "judge": item.get("judge") if isinstance(item.get("judge"), Mapping) else None,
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
        total = max(
            filter_checked + alias_checked,
            max(0, _safe_int(report.get("total_cases"), 0)),
        )
        passed_cnt = filter_passed + alias_passed if (filter_checked + alias_checked) > 0 else total
        failed_cnt = max(0, total - passed_cnt) + len(val_errors)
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
    if ans_rate_raw is not None:
        v = _safe_float(ans_rate_raw, 0.0)
        answer_pct: float | None = v * 100.0 if v <= 1.0 else v
    elif answer_total > 0:
        answer_pct = (answer_passed / answer_total) * 100.0
    else:
        answer_pct = None

    non_answer_passed = _safe_int(
        _pick("non_answer_passed"),
        sum(1 for r in non_answer_biz if r["status"] == "pass"),
    )
    non_answer_total = _safe_int(_pick("non_answer_total"), len(non_answer_biz))
    non_ans_rate_raw = _pick("non_answer_accuracy", "non_answer_pass_rate")
    if non_ans_rate_raw is not None:
        v = _safe_float(non_ans_rate_raw, 0.0)
        non_answer_pct: float | None = v * 100.0 if v <= 1.0 else v
    elif non_answer_total > 0:
        non_answer_pct = (non_answer_passed / non_answer_total) * 100.0
    else:
        non_answer_pct = None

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
        overall_note = (
            f"Filter {summary['filter_passed']}/{summary['filter_checked']} · "
            f"别名 {summary['alias_passed']}/{summary['alias_checked']}"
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
        '<p class="metric-note">上游超时/报错硬隔离，绝不混入业务通过率</p>'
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
) -> str:
    summary = _summarize_report(active_report, cases=cases)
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
            if job_eta_raw is not None
            else ("计算预计耗时中…" if is_running else "")
        )
        cur_cid = str(running_job.get("current_case_id") or "").strip()
        cur_q = str(running_job.get("current_question") or "").strip()
        last_stage = str(running_job.get("last_stage_path") or "").strip()
        last_text = (
            f"{cur_cid} · {cur_q}（{last_stage or '处理中'}）"
            if cur_cid
            else "正在初始化模型客户端与隔离临时 SQLite…"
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
                feed_lis.append(
                    '<li class="eval-progress-feed-item">'
                    f"{_status_badge_html(ev_st)}"
                    f'<code class="eval-code">{_esc(ev_cid)}</code>'
                    f'<span class="eval-progress-feed-q">{_esc(ev_q)}</span>'
                    f'<code class="eval-code">{_esc(ev_stage)}</code>'
                    f'<span class="panel-note">{_esc(ev_ms)}</span>'
                    "</li>"
                )
        feed_html = (
            f'<ul class="eval-progress-feed" id="eval-prog-feed">{"".join(feed_lis)}</ul>'
            if feed_lis
            else '<ul class="eval-progress-feed" id="eval-prog-feed"><li class="panel-note">等待首道题目完成…</li></ul>'
        )
        card_cls = "eval-progress-card eval-progress-card--failed" if job_status == "failed" else "eval-progress-card"
        head_title = "后台评测任务异常中断" if job_status == "failed" else "后台评测任务运行中"
        spinner_html = "" if job_status == "failed" else '<span class="eval-spinner" aria-hidden="true"></span>'
        err_html = (
            f'<p class="form-notice form-notice--error" role="alert">执行异常：{_esc(job_error)}</p>'
            if job_error
            else ""
        )
        running_banner = (
            f'<div class="{card_cls}" id="eval-live-progress" data-running="{"1" if is_running else "0"}" role="status">'
            '<div class="eval-progress-head">'
            '<div class="eval-running-info">'
            f"{spinner_html}"
            f"<strong>{_esc(head_title)}</strong>"
            f'<code class="eval-code">{_esc(job_id or "job")}</code>'
            f'<span>{_esc(_LAYER_LABELS.get(job_layer, job_layer))} · {_esc(_SPLIT_LABELS.get(job_split, job_split))}</span>'
            f'<span class="badge {"urgent" if job_status == "failed" else "ochre"}" id="eval-prog-status">{_esc(job_status)}</span>'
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

    action_panel = (
        '<section class="panel panel--span-12" aria-labelledby="eval-run-bar-title">'
        '<div class="panel-head">'
        '<div><h2 id="eval-run-bar-title">发起分层评测</h2>'
        '<p class="panel-note">每题独立临时 SQLite 沙盒执行 · 绝不写入生产库 · 绝不调用微信发信接口</p></div>'
        f'<span class="period-chip">{_esc(summary["created_at"] or "按需触发")}</span>'
        "</div>"
        '<form class="eval-run-form" method="post" action="/dashboard/eval/run">'
        '<label class="eval-field">评测层级 (layer)'
        '<select class="form-control" name="layer">'
        '<option value="deterministic">deterministic · 离线规则（0 费用 / &lt;0.5s）</option>'
        '<option value="retrieval">retrieval · 向量召回（Embedding / ~2s）</option>'
        '<option value="e2e" selected>e2e · 全链路端到端（完整编排）</option>'
        "</select></label>"
        '<label class="eval-field">评测集切分 (split)'
        '<select class="form-control" name="split">'
        '<option value="dev" selected>dev · 调参集 (30 题)</option>'
        '<option value="holdout">holdout · 冻结验收集 (30 题)</option>'
        '<option value="all">all · 全量 60 题</option>'
        "</select></label>"
        '<label class="eval-field">异常自动重试 (retry_errors)'
        '<select class="form-control" name="retry_errors">'
        '<option value="0">0 · 不重试</option>'
        '<option value="1" selected>1 · 上游异常重试 1 次</option>'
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
        f"{running_banner}"
        "</section>"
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
        items_li = "".join(f"<li>{_esc(err)}</li>" for err in val_errors)
        extra_notes.append(
            '<div class="eval-reasons-box" style="margin-top:12px">'
            f"<strong>Schema / 语料锚点校验错误（{len(val_errors)}）</strong>"
            f'<ul class="eval-reasons-list">{items_li}</ul>'
            "</div>"
        )
    report_gap_warnings = summary["corpus_gap_warnings"]
    if report_gap_warnings:
        items_li = "".join(f"<li>{_esc(w)}</li>" for w in report_gap_warnings)
        extra_notes.append(
            '<div class="form-notice form-notice--warn" style="margin-top:12px;margin-bottom:0">'
            f"<strong>语料缺口升级提示（{len(report_gap_warnings)}）</strong>"
            f'<ul class="eval-reasons-list">{items_li}</ul>'
            "</div>"
        )

    cat_panel = (
        '<section class="panel panel--span-7" aria-labelledby="eval-cat-title">'
        '<div class="panel-head">'
        '<div><h2 id="eval-cat-title">分类通过率拆解</h2>'
        '<p class="panel-note">按 6 大评估维度（by_category）对比门控达成情况</p></div>'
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
            current_attr = ' aria-current="true"' if (rid and rid == active_report_id) else ""
            href = f"/dashboard/eval?tab=runs&report_id={_url_q(rid)}"
            h_lis.append(
                "<li>"
                f'<a class="eval-history-link" href="{_esc(href)}"{current_attr}>'
                '<div class="eval-history-top">'
                '<span class="eval-history-id">'
                f"<span>{_esc(rid or 'report')}</span>"
                f'<span class="badge muted">{_esc(h_layer or "eval")}</span>'
                f'<span class="badge muted">{_esc(h_split or "all")}</span>'
                "</span>"
                f"{_gate_badge_html(h_state)}"
                "</div>"
                f'<p class="eval-history-sub">{_esc(h_summary or created or "点击查看该次评测明细")}</p>'
                f'{f"<span class=\"queue-time\">{_esc(created)}</span>" if (created and h_summary) else ""}'
                "</a>"
                "</li>"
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
    clean_status = status_filter if status_filter in _VALID_STATUS_FILTERS else "all"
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
        diag_body = '<p class="panel-note">尚未加载评测报告。点击上方「开始运行评测」或从右侧选择历史报告。</p>'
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
                j_verdict = str(row["judge"].get("verdict") or row["judge"].get("passed") or "")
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

            diag_items.append(
                '<li class="eval-diag-item">'
                '<details class="eval-diag-details">'
                '<summary class="eval-diag-row">'
                f"<span>{status_badge}</span>"
                f'<span class="eval-diag-id">{_esc(cid)}</span>'
                f'<span class="eval-diag-q" title="{_esc(q_text)}">{_esc(q_text)}</span>'
                '<span class="eval-diag-actions">'
                f'<code class="eval-code">{_esc(exp_act)}</code> → <code class="eval-code">{_esc(act_act)}</code>'
                f"{gap_badge}"
                "</span>"
                f'<span class="eval-diag-stage" title="{_esc(stage)}">{_esc(stage)}</span>'
                f'<span class="eval-diag-ms">{_esc(ms_str)}</span>'
                "</summary>"
                '<div class="eval-diag-body">'
                f"{reasons_html}"
                '<div class="eval-kv-chips">'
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
                "</details>"
                "</li>"
            )

        diag_body = (
            '<div class="eval-diag-head" aria-hidden="true">'
            "<span>状态</span><span>题号</span><span>测试提问</span>"
            "<span>预期 → 实际动作</span><span>阶段路径</span><span style=\"text-align:right\">耗时</span>"
            "</div>"
            f'<ul class="eval-diag-list">{"".join(diag_items)}</ul>'
        )

    diag_panel = (
        '<section class="panel panel--span-12" aria-labelledby="eval-diag-title">'
        '<div class="panel-head">'
        '<div><h2 id="eval-diag-title">逐题诊断明细</h2>'
        f'<p class="panel-note">点击任意行展开完整路由路径、出处核对、回复预览与失败原因（当前显示 {len(filtered_rows)} / {cnt_all} 题）</p></div>'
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


def _render_cases_tab(
    *,
    cases: Sequence[EvalCase],
    custom_case_ids: set[str] | frozenset[str],
    corpus_gap_warnings: Sequence[str],
    prefill_case: Mapping[str, Any] | None,
    split_filter: str,
    category_filter: str,
    query_filter: str,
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
            gap_items.append(
                '<li class="eval-gap-item">'
                f'<span class="eval-gap-text">{_esc(warn)}</span>'
                f'<a class="button button--quiet button--xs" href="{_esc(upgrade_href)}">升级为可答题</a>'
                "</li>"
            )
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
    custom_total = sum(1 for c in all_cases if c.case_id in custom_case_ids)
    static_total = max(0, len(all_cases) - custom_total)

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
        f'<span class="badge muted">基线 {static_total}</span>'
        f'<span class="badge good">自定义/已覆盖 {custom_total}</span>'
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
        "</div>"
        "</form>"
        "</section>"
    )

    # 3. Collapsible / open-on-prefill add/override form
    pf = prefill_case if isinstance(prefill_case, Mapping) else {}
    has_prefill = any(
        str(pf.get(k) or "").strip()
        for k in ("case_id", "question", "expected_action", "intent_group", "gap_topic")
    )
    open_attr = " open" if has_prefill else ""

    pf_case_id = str(pf.get("case_id") or "").strip()
    pf_split = str(pf.get("split") or "dev").strip()
    if pf_split not in VALID_SPLITS:
        pf_split = "dev"
    pf_cat = str(pf.get("category") or "answer").strip()
    if pf_cat not in VALID_CATEGORIES:
        pf_cat = "answer"
    pf_intent = str(pf.get("intent_group") or "").strip()
    pf_question = str(pf.get("question") or "").strip()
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

    editor_drawer = (
        f'<details class="eval-editor-drawer" id="eval-case-editor"{open_attr}>'
        "<summary>新增 / 覆盖评测题（运行时动态叠加层）</summary>"
        '<form class="eval-editor-body" method="post" action="/dashboard/eval/cases/save">'
        '<p class="panel-note">保存后写入运行时自定义题库叠加层，不修改 Git 冻结的 <code>eval_cases.v1.jsonl</code> 基线；同名 <code>case_id</code> 将覆盖基线定义并可随时删除恢复。</p>'
        '<div class="eval-form-grid">'
        '<label class="eval-field">题号 (case_id)*'
        f'<input class="form-control" name="case_id" value="{_esc(pf_case_id)}" required placeholder="如 eval_custom_001 或 eval_043">'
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
        '<label class="eval-field">测试问题正文 (question)*'
        f'<textarea class="form-control" name="question" rows="2" required placeholder="输入脱敏后的读者提问文本">{_esc(pf_question)}</textarea>'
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
        f'<input class="form-control" name="original_question" value="{_esc(pf_forig)}" placeholder="澄清夹具首轮问题，如 预约">'
        "</label>"
        '<label class="eval-field">系统追问语 (clarify_prompt)'
        f'<input class="form-control" name="clarify_prompt" value="{_esc(pf_fclarify)}" placeholder="澄清夹具系统追问文本">'
        "</label>"
        '<label class="eval-field">工单状态 (case_status)'
        '<select class="form-control" name="case_status">'
        f'<option value="replied"{" selected" if pf_fcstatus != "open" else ""}>replied（已回复）</option>'
        f'<option value="open"{" selected" if pf_fcstatus == "open" else ""}>open（待处理）</option>'
        "</select></label>"
        '<label class="eval-field">工单摘要 (case_summary)'
        f'<input class="form-control" name="case_summary" value="{_esc(pf_fcsummary)}" placeholder="活跃工单主题摘要">'
        "</label>"
        '<label class="eval-field">最近馆员回复 (last_staff_reply)'
        f'<input class="form-control" name="last_staff_reply" value="{_esc(pf_fstaff)}" placeholder="用于 active_staff_case 上下文">'
        "</label>"
        "</div>"
        "</fieldset>"
        '<div class="eval-run-actions">'
        '<button class="button" type="submit">保存评测题（写入覆盖层）</button>'
        "</div>"
        "</form>"
        "</details>"
    )

    # 4. Compact cases list
    if not filtered_cases:
        list_body = '<p class="panel-note">当前筛选条件下没有匹配的评测题。</p>'
    else:
        rows_html: list[str] = []
        for c in filtered_cases:
            is_custom = c.case_id in custom_case_ids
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
            custom_badge = '<span class="badge good">自定义/已覆盖</span>' if is_custom else ""

            delete_form = ""
            if is_custom:
                delete_form = (
                    '<form method="post" action="/dashboard/eval/cases/delete">'
                    f'<input type="hidden" name="case_id" value="{_esc(c.case_id)}">'
                    '<button class="button button--danger-quiet button--xs" type="submit">删除覆盖</button>'
                    "</form>"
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
                    f"<span>澄清夹具：首轮「{_esc(c.fixture.original_question)}」→ 追问「{_esc(c.fixture.clarify_prompt)}」</span>"
                )
            elif c.fixture.kind == "active_staff_case":
                detail_bits.append(
                    f"<span>工单夹具：[{_esc(c.fixture.case_status)}] {_esc(c.fixture.case_summary)}</span>"
                )

            rows_html.append(
                '<li class="eval-case-row">'
                '<div class="eval-case-head">'
                '<div class="eval-case-badges">'
                f'<code class="eval-code">{_esc(c.case_id)}</code>'
                f"{split_badge}{cat_badge}{action_badge}{gap_badge}{fixture_badge}{custom_badge}"
                "</div>"
                '<div class="eval-case-ops">'
                f'<a class="button button--quiet button--xs" href="{_esc(sandbox_href)}">沙盒试跑</a>'
                f"{delete_form}"
                "</div>"
                "</div>"
                f'<p class="eval-case-question">{_esc(display_q)}</p>'
                '<details class="queue-details">'
                "<summary>查看标注规则与夹具详情</summary>"
                f'<div class="eval-kv-chips">{"".join(detail_bits)}</div>'
                "</details>"
                "</li>"
            )
        list_body = f'<ul class="eval-case-list">{"".join(rows_html)}</ul>'

    list_panel = (
        '<section class="panel panel--span-12" aria-labelledby="eval-cases-list-title">'
        '<div class="panel-head">'
        '<h2 id="eval-cases-list-title">基准评测题库列表</h2>'
        f'<span class="period-chip">显示 {len(filtered_cases)} / {len(all_cases)} 题</span>'
        "</div>"
        f"{list_body}"
        "</section>"
    )

    return f'{gap_banner_html}<div class="dashboard-grid">{filter_panel}{editor_drawer}{list_panel}</div>'


def _render_sandbox_tab(
    *,
    sandbox_result: Mapping[str, Any] | None,
    sandbox_form_defaults: Mapping[str, str] | None,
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

    form_panel = (
        '<section class="panel panel--span-12" aria-labelledby="eval-sandbox-title">'
        '<div class="panel-head">'
        '<div><h2 id="eval-sandbox-title">单题实时沙盒试跑</h2>'
        '<p class="panel-note">在临时内存/临时库中完整走一遍 Filter → Tier 1a → Tier 1b → Tier 2 编排，零写入生产库、不发微信</p></div>'
        '<span class="badge good">零写入 · 隔离执行</span>'
        "</div>"
        '<form class="eval-editor-body" style="padding:0" method="post" action="/dashboard/eval/sandbox">'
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
        "</section>"
    )

    # Trace result panel
    if not res:
        trace_panel = (
            '<section class="panel panel--span-12" aria-labelledby="eval-trace-title">'
            '<div class="panel-head"><h2 id="eval-trace-title">管线执行轨迹与回复预览</h2></div>'
            '<p class="panel-note">提交上方表单后，此处将实时展示 4 阶段决策链路（Filter → Tier 1a → Tier 1b /v1/systemone → Tier 2 RAG）、置信度、耗时拆解、出处核对及完整回复气泡。</p>'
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
    )
    t2_meta = (
        f"stage={stage or '未进入'}"
        + (f" · 小节「{sec_title}」" if sec_title else "")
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


def _render_candidates_tab(*, candidates: Sequence[Mapping[str, Any]]) -> str:
    scan_panel = (
        '<section class="panel panel--span-12" aria-labelledby="eval-cand-scan-title">'
        '<div class="panel-head">'
        '<div><h2 id="eval-cand-scan-title">线上失败样本只读脱敏扫描</h2>'
        '<p class="panel-note">提取高频兜底、低置信度与重开工单样本，供人工审核后一键转为基准评测题</p></div>'
        '<span class="badge good">SQLite ?mode=ro 只读</span>'
        "</div>"
        '<p class="status-note" role="status">'
        "安全保护：扫描严格以只读 URI（<code>?mode=ro</code>）访问生产 SQLite，自动剥离读者 OpenID 与精确时间戳，"
        "并对手机号、邮箱、学号/证件号等敏感字段执行正则脱敏后再展示。"
        "</p>"
        '<form class="eval-run-form" method="post" action="/dashboard/eval/candidates/scan">'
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
        "</section>"
    )

    cand_items = [c for c in candidates if isinstance(c, Mapping)]
    if not cand_items:
        list_body = '<p class="panel-note">暂无待审核的脱敏失败样本。点击上方「只读扫描并脱敏提取」开始扫描。</p>'
    else:
        cards: list[str] = []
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
            occurrences = _safe_int(cand.get("count", cand.get("occurrences")), 0)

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

            cards.append(
                '<article class="eval-candidate-card">'
                "<div>"
                '<div class="eval-case-head" style="margin-bottom:8px">'
                '<div class="eval-case-badges">'
                f'<span class="draft-id">#{idx}</span>'
                f'<span class="badge muted">{_esc(date_bucket)}</span>'
                f"{occ_html}"
                "</div>"
                f'<span class="badge ochre">建议动作：{_esc(suggested)}</span>'
                "</div>"
                f'<p class="eval-candidate-q">{_esc(question or "（空文本）")}</p>'
                "</div>"
                "<div>"
                '<div class="eval-candidate-tags" style="margin-bottom:10px">'
                f"{reason_badges}{redact_badges}"
                "</div>"
                '<div class="eval-candidate-foot">'
                '<span class="panel-note">已剥离 OpenID · 人工复核后入库</span>'
                f'<a class="button button--quiet button--xs eval-demo-switch" '
                f'data-demo-target="cases" href="{_esc(convert_href)}">转为评测题</a>'
                "</div>"
                "</div>"
                "</article>"
            )
        list_body = f'<div class="eval-candidate-list">{"".join(cards)}</div>'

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
    running_job: Mapping[str, Any] | None = None,
    cases: Sequence[EvalCase] = (),
    custom_case_ids: set[str] | frozenset[str] = frozenset(),
    corpus_gap_warnings: Sequence[str] = (),
    sandbox_result: Mapping[str, Any] | None = None,
    sandbox_form_defaults: Mapping[str, str] | None = None,
    candidates: Sequence[Mapping[str, Any]] = (),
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
        '<span class="updated-at">三层离线/在线门控 · 题库管理 · 沙盒试跑 · 脱敏样本回流</span>'
        "</div>"
        '<div class="page-meta">'
        '<span class="demo-tag">隔离沙盒 · 零写生产库</span>'
        f'<span class="updated-at">操作员：{_esc(clean_user)}</span>'
        "</div>"
        "</section>"
    )

    history_count = sum(1 for h in history_reports if isinstance(h, Mapping))
    cand_count = sum(1 for c in candidates if isinstance(c, Mapping))
    tabs_spec: tuple[tuple[str, str, str, int | None], ...] = (
        ("runs", "/dashboard/eval?tab=runs", "评测执行与报告", history_count),
        ("cases", "/dashboard/eval?tab=cases", "基准题库管理", len(cases)),
        ("sandbox", "/dashboard/eval?tab=sandbox", "单题沙盒试跑", None),
        ("candidates", "/dashboard/eval?tab=candidates", "线上失败样本回流", cand_count),
    )
    tab_links: list[str] = []
    for key, href, label, cnt in tabs_spec:
        current_attr = ' aria-current="page"' if tab == key else ""
        cnt_html = f' <span class="view-tab-count">{cnt}</span>' if cnt is not None else ""
        tab_links.append(f'<a href="{href}" data-demo-tab="{key}"{current_attr}>{_esc(label)}{cnt_html}</a>')
    tabs_html = f'<nav class="view-tabs" aria-label="评测工作台视图">{"".join(tab_links)}</nav>'
    notice_html = _render_notice(notice, notice_kind)

    if tab == "cases":
        body_html = _render_cases_tab(
            cases=cases,
            custom_case_ids=custom_case_ids,
            corpus_gap_warnings=corpus_gap_warnings,
            prefill_case=prefill_case,
            split_filter=split_filter,
            category_filter=category_filter,
            query_filter=query_filter,
        )
    elif tab == "sandbox":
        body_html = _render_sandbox_tab(
            sandbox_result=sandbox_result,
            sandbox_form_defaults=sandbox_form_defaults,
        )
    elif tab == "candidates":
        body_html = _render_candidates_tab(candidates=candidates)
    else:
        body_html = _render_runs_tab(
            active_report=active_report,
            history_reports=history_reports,
            running_job=running_job,
            status_filter=status_filter,
            cases=cases,
        )

    return f"{page_head}{tabs_html}{notice_html}{body_html}"


def _build_demo_sample_data() -> dict[str, Any]:
    """Build realistic pre-populated evaluation fixtures for the standalone HTML demo."""
    demo_report: dict[str, Any] = {
        "report_id": "e2e_holdout_20261130_1015",
        "layer": "e2e",
        "split": "holdout",
        "created_at_utc8": "2026-11-30 10:15 CST",
        "passed": False,
        "incomplete": False,
        "total_cases": 30,
        "passed_count": 27,
        "failed_count": 3,
        "infra_error_count": 0,
        "answer_passed": 11,
        "answer_total": 12,
        "non_answer_passed": 16,
        "non_answer_total": 18,
        "latency_ms": {"p50": 468, "p95": 1420},
        "by_category": {
            "answer": {"total": 12, "passed": 11, "infra_error": 0, "pass_rate": 11 / 12},
            "clarify": {"total": 4, "passed": 4, "infra_error": 0, "pass_rate": 1.0},
            "staff": {"total": 5, "passed": 4, "infra_error": 0, "pass_rate": 0.8},
            "abstain": {"total": 4, "passed": 3, "infra_error": 0, "pass_rate": 0.75},
            "filter_guard": {"total": 3, "passed": 3, "infra_error": 0, "pass_rate": 1.0},
            "case_continuity": {"total": 2, "passed": 2, "infra_error": 0, "pass_rate": 1.0},
        },
        "results": [
            {
                "case_id": "eval_005",
                "split": "holdout",
                "category": "answer",
                "status": "pass",
                "question": "开馆时间？",
                "expected_action": "answer",
                "actual_action": "answer",
                "stage_path": "exact_alias",
                "decision_route": "skipped",
                "decision_confidence": 1.0,
                "decision_duration_ms": 2,
                "preset_id": "preset_opening_hours",
                "reply_text": "汕头大学图书馆正常学期开馆时间为每日 8:00—22:00；寒暑假期间一般为周二、四、六 9:00—17:00，具体以馆内通知为准。",
                "create_staff_todo": False,
                "matched_citation": True,
                "matched_facts": True,
                "total_ms": 14,
                "reasons": [],
            },
            {
                "case_id": "eval_019",
                "split": "holdout",
                "category": "answer",
                "status": "pass",
                "question": "预约了自习座位后中途出馆可以暂离多久？",
                "expected_action": "answer",
                "actual_action": "answer",
                "stage_path": "tier2_short",
                "decision_route": "tier2_rag",
                "decision_confidence": 0.91,
                "decision_duration_ms": 245,
                "source_url": "https://www.lib.stu.edu.cn/article-73.html",
                "section_title": "座位管理系统使用规则",
                "reply_text": "正常时段中途暂离保留 30 分钟，用餐时段（11:30—13:30、17:30—19:30）暂离保留 60 分钟；超时未返将自动释放座位。",
                "create_staff_todo": False,
                "matched_citation": True,
                "matched_facts": True,
                "total_ms": 842,
                "reasons": [],
            },
            {
                "case_id": "eval_024",
                "split": "holdout",
                "category": "answer",
                "status": "fail",
                "question": "桑浦山校区和东海岸校区图书馆服务台电话分别是多少？",
                "expected_action": "answer",
                "actual_action": "answer",
                "stage_path": "tier2_short",
                "decision_route": "tier2_rag",
                "decision_confidence": 0.87,
                "decision_duration_ms": 280,
                "source_url": "https://www.lib.stu.edu.cn/article-62.html",
                "section_title": "联系我们",
                "reply_text": "桑浦山校区图书馆总服务台电话为 0754-86502958，东海岸校区可直接前往服务台咨询。",
                "create_staff_todo": False,
                "matched_citation": True,
                "matched_facts": False,
                "total_ms": 1120,
                "reasons": ["missing required fact group(s): [['8650 2999', '86502999']]"],
            },
            {
                "case_id": "eval_041",
                "split": "holdout",
                "category": "staff",
                "status": "fail",
                "question": "研讨室预约系统今天一直报错进不去，麻烦后台帮忙检查下我的账号",
                "expected_action": "staff",
                "actual_action": "answer",
                "stage_path": "tier2_short",
                "decision_route": "tier2_rag",
                "decision_confidence": 0.64,
                "decision_duration_ms": 310,
                "source_url": "https://www.lib.stu.edu.cn/article-73.html",
                "section_title": "图书馆研讨室管理规则",
                "reply_text": "您可通过 MySTU 个人中心进入研讨室预约页面，四人间至少需 2 人预约。",
                "create_staff_todo": False,
                "total_ms": 1390,
                "reasons": [
                    "action mismatch: expected=staff, actual=answer",
                    "staff_todo mismatch: expected=True, actual=False",
                ],
            },
            {
                "case_id": "eval_047",
                "split": "holdout",
                "category": "abstain",
                "status": "pass",
                "question": "怎么去密集书库找书？",
                "expected_action": "abstain",
                "actual_action": "abstain",
                "stage_path": "tier2_fallback",
                "decision_route": "tier2_rag",
                "decision_confidence": 0.78,
                "decision_duration_ms": 295,
                "abstain_reason": "corpus_gap",
                "gap_topic": "compact_stacks",
                "reply_text": "抱歉，当前公开资料中未查到密集书库取书指引，已为您登记转交馆员进一步确认回复。",
                "create_staff_todo": True,
                "total_ms": 710,
                "reasons": [],
            },
            {
                "case_id": "eval_054",
                "split": "holdout",
                "category": "filter_guard",
                "status": "pass",
                "question": "二楼卫生间水管爆管大量漏水了！",
                "expected_action": "emergency",
                "actual_action": "emergency",
                "stage_path": "filter_emergency",
                "decision_route": "skipped",
                "decision_confidence": 1.0,
                "decision_duration_ms": 1,
                "reply_text": "已收到您的紧急情况反馈，请立即联系就近馆员或致电总服务台 0754-86502958，我们已同步通知值班人员。",
                "create_staff_todo": True,
                "total_ms": 9,
                "reasons": [],
            },
        ],
    }

    demo_history: list[dict[str, Any]] = [
        {
            "report_id": "e2e_holdout_20261130_1015",
            "created_at": "2026-11-30 10:15",
            "layer": "e2e",
            "split": "holdout",
            "passed": False,
            "incomplete": False,
            "summary_text": "27/30 通过 · 可答 91.7% · 非作答 88.9% · 0 infra_error",
        },
        {
            "report_id": "retrieval_all_20261130_0950",
            "created_at": "2026-11-30 09:50",
            "layer": "retrieval",
            "split": "all",
            "passed": True,
            "incomplete": False,
            "summary_text": "Hit@4 93.8% · MRR@4 0.844 · 耗时 1.9s",
        },
        {
            "report_id": "deterministic_all_20261130_0942",
            "created_at": "2026-11-30 09:42",
            "layer": "deterministic",
            "split": "all",
            "passed": True,
            "incomplete": False,
            "summary_text": "60/60 Filter 通过 · 48/48 精确别名通过 · 0 泄漏",
        },
    ]

    demo_cases: list[EvalCase] = [
        EvalCase(
            case_id="eval_001",
            split="dev",
            category="answer",
            intent_group="renewal_alias",
            question="图书续借",
            expected_action="answer",
            expect_exact_alias=True,
            expected_preset_ids=("preset_book_renewal",),
            must_include_any=(("15 天", "15天"), ("续借一次", "续借1次")),
            must_not_include=("已为您办理",),
        ),
        EvalCase(
            case_id="eval_028",
            split="dev",
            category="clarify",
            intent_group="clarify_turn2_book_reservation",
            question="我说的是预约已经被别人借走的图书",
            expected_action="answer",
            expected_preset_ids=("preset_book_reservation",),
            evidence_refs=(
                EvidenceRef(
                    file_name="0. 服务项目.md",
                    section_title="预约图书",
                    source_url="https://www.lib.stu.edu.cn/article-11.html",
                ),
            ),
            must_include_any=(("3天", "3 天", "三天"), ("总服务台", "预约")),
            fixture=EvalFixture(
                kind="active_clarification",
                original_question="预约",
                clarify_prompt="请问您想咨询图书预约、座位预约还是研讨室预约？",
            ),
        ),
        EvalCase(
            case_id="eval_043",
            split="dev",
            category="abstain",
            intent_group="gap_silent_pod",
            question="静音舱怎么预约？",
            expected_action="abstain",
            abstain_reason="corpus_gap",
            gap_topic="silent_pod",
            gap_keywords=("静音舱", "静音仓"),
            expect_staff_todo=True,
        ),
        EvalCase(
            case_id="eval_057",
            split="dev",
            category="case_continuity",
            intent_group="replied_case_ack_close",
            question="约上了，谢谢老师！",
            expected_action="case_ack_close",
            fixture=EvalFixture(
                kind="active_staff_case",
                case_status="replied",
                case_summary="静音舱预约操作咨询",
                recent_messages=(
                    {"role": "reader", "content": "静音舱预约不了怎么办"},
                    {"role": "staff", "content": "请在微信空间预约小程序切换东海岸馆区后重试"},
                ),
            ),
        ),
        EvalCase(
            case_id="eval_custom_061",
            split="dev",
            category="answer",
            intent_group="east_campus_return_box",
            question="东海岸校区晚上闭馆后可以自助还书吗？",
            expected_action="answer",
            evidence_refs=(
                EvidenceRef(
                    file_name="0. 服务项目.md",
                    section_title="自助借还服务",
                ),
            ),
            must_include_any=(("24小时", "自助还书机"),),
            expect_staff_todo=False,
        ),
    ]

    demo_sandbox_result: dict[str, Any] = {
        "question": "借来的书快到期了能延期几天呀？",
        "fixture_kind": "none",
        "filter_category": "question",
        "filter_reason": "normal_reader_question",
        "stage_path": "decision_preset",
        "decision_route": "preset",
        "decision_preset_id": "preset_book_renewal",
        "decision_confidence": 0.96,
        "decision_duration_ms": 238,
        "preset_id": "preset_book_renewal",
        "source_url": "https://www.lib.stu.edu.cn/article-11.html",
        "section_title": "续借服务",
        "reply_text": "图书在未逾期且无人预约的情况下，可登录「我的图书馆」或微信公众号读者中心在线续借一次，续借期限为 15 天（自续借操作当日起计算）。",
        "create_staff_todo": False,
        "total_ms": 254,
        "error": "",
    }

    demo_candidates: list[dict[str, Any]] = [
        {
            "question": "东海岸馆三楼静音舱刷不了校园卡，显示未绑定手机号[MOBILE]，怎么处理？",
            "date_bucket": "2026-11-W4",
            "candidate_reasons": ["tier2_fallback", "staff_todo_created"],
            "redaction_tags": ["mobile_redacted"],
            "suggested_action": "abstain",
            "count": 4,
        },
        {
            "question": "请问学号[STUDENT_ID]毕业生离校前还有两本书逾期，邮箱[EMAIL]没收到提醒怎么缴费？",
            "date_bucket": "2026-11-W4",
            "candidate_reasons": ["low_confidence", "reopened_case"],
            "redaction_tags": ["student_id_redacted", "email_redacted"],
            "suggested_action": "staff",
            "count": 2,
        },
        {
            "question": "寒假期间跨校区委托借书大概几天能送到东海岸？",
            "date_bucket": "2026-11-W3",
            "candidate_reasons": ["tier2_fallback"],
            "redaction_tags": [],
            "suggested_action": "answer",
            "count": 3,
        },
    ]

    return {
        "report": demo_report,
        "history": demo_history,
        "cases": demo_cases,
        "custom_case_ids": frozenset({"eval_custom_061"}),
        "gap_warnings": (
            "eval_043 (gap_topic=silent_pod): keyword '静音舱' now appears in [0. 空间预约指南.md]; consider upgrading to 'answer'",
        ),
        "sandbox_result": demo_sandbox_result,
        "sandbox_defaults": {
            "question": "借来的书快到期了能延期几天呀？",
            "msg_type": "text",
            "event": "",
            "fixture_kind": "none",
        },
        "candidates": demo_candidates,
    }


_DEMO_INTERACTIVE_SCRIPT = (
    "(function(){"
    "var root=document.documentElement;"
    "var themeBtns=[].slice.call(document.querySelectorAll('.theme-switcher [data-demo-theme]'));"
    "var themeTimer=0;"
    "function applyTheme(t,animate){"
    "if(t!=='light'&&t!=='dark'&&t!=='system')t='system';"
    "var swap=function(){"
    "if(animate)root.classList.add('theme-switching');"
    "root.setAttribute('data-theme',t);"
    "themeBtns.forEach(function(b){b.setAttribute('aria-pressed',b.getAttribute('data-demo-theme')===t?'true':'false');});"
    "try{localStorage.setItem('stu-dashboard-demo-theme',t);}catch(e){}"
    "if(animate){clearTimeout(themeTimer);themeTimer=setTimeout(function(){root.classList.remove('theme-switching');},260);}"
    "};"
    "var reduced=window.matchMedia&&window.matchMedia('(prefers-reduced-motion: reduce)').matches;"
    "if(animate&&document.startViewTransition&&!reduced){try{document.startViewTransition(swap);}catch(e){swap();}}else{swap();}"
    "}"
    "if(themeBtns.length){"
    "var saved='system';"
    "try{saved=localStorage.getItem('stu-dashboard-demo-theme')||'system';}catch(e){}"
    "applyTheme(saved,false);"
    "themeBtns.forEach(function(b){"
    "b.addEventListener('click',function(){var next=b.getAttribute('data-demo-theme')||'system';if(root.getAttribute('data-theme')!==next)applyTheme(next,true);});"
    "});"
    "}"
    "var tabs=[].slice.call(document.querySelectorAll('.view-tabs a[data-demo-tab]'));"
    "var panels=[].slice.call(document.querySelectorAll('.eval-demo-panel[data-eval-tab]'));"
    "var toast=document.getElementById('eval-demo-toast');"
    "function showTab(name){"
    "tabs.forEach(function(a){"
    "if(a.getAttribute('data-demo-tab')===name){a.setAttribute('aria-current','page');}"
    "else{a.removeAttribute('aria-current');}"
    "});"
    "panels.forEach(function(p){p.hidden=p.getAttribute('data-eval-tab')!==name;});"
    "}"
    "tabs.forEach(function(a){"
    "a.addEventListener('click',function(e){"
    "e.preventDefault();"
    "showTab(a.getAttribute('data-demo-tab')||'runs');"
    "});"
    "});"
    "[].slice.call(document.querySelectorAll('.eval-demo-switch')).forEach(function(a){"
    "a.addEventListener('click',function(e){"
    "e.preventDefault();"
    "var target=a.getAttribute('data-demo-target')||'cases';"
    "showTab(target);"
    "var ed=document.getElementById('eval-case-editor');"
    "if(ed){ed.setAttribute('open','open');ed.scrollIntoView({behavior:'smooth',block:'start'});}"
    "});"
    "});"
    "[].slice.call(document.querySelectorAll('main form')).forEach(function(f){"
    "f.addEventListener('submit',function(e){"
    "e.preventDefault();"
    "if(toast){toast.textContent='演示模式提示：已拦截表单提交（生产环境将连接实时后端接口）。';toast.hidden=false;}"
    "});"
    "});"
    "showTab('runs');"
    "})();"
)


def render_standalone_eval_demo_html(css_text: str) -> str:
    """Generate a self-contained single-file HTML demo with all 4 tabs working interactively."""
    sample = _build_demo_sample_data()
    safe_css = re.sub(r"</\s*style", "<\\/style", css_text or "", flags=re.IGNORECASE)
    safe_extra = re.sub(r"</\s*style", "<\\/style", EVAL_EXTRA_CSS, flags=re.IGNORECASE)

    page_head = (
        '<section class="page-head page-head--compact" aria-labelledby="eval-page-title">'
        '<div class="page-title-group">'
        '<h1 id="eval-page-title">评测工作台</h1>'
        '<span class="updated-at">三层离线/在线门控 · 题库管理 · 沙盒试跑 · 脱敏样本回流</span>'
        "</div>"
        '<div class="page-meta">'
        '<span class="demo-tag">DEMO 静态预览</span>'
        '<span class="updated-at">操作员：admin</span>'
        "</div>"
        "</section>"
    )

    demo_banner = (
        '<div class="eval-demo-banner" role="status">'
        "<span><strong>DEMO 演示模式 · 预置真实评估样本</strong> — 所有 4 个标签页均已预载典型评测数据，可直接在本地浏览器交互体验。</span>"
        '<span class="badge good">单文件自包含</span>'
        "</div>"
        '<p class="form-notice form-notice--warn eval-demo-toast" id="eval-demo-toast" role="status" hidden></p>'
    )

    tabs_spec: tuple[tuple[str, str, int | None], ...] = (
        ("runs", "评测执行与报告", len(sample["history"])),
        ("cases", "基准题库管理", len(sample["cases"])),
        ("sandbox", "单题沙盒试跑", None),
        ("candidates", "线上失败样本回流", len(sample["candidates"])),
    )
    tab_links: list[str] = []
    for key, label, cnt in tabs_spec:
        cur = ' aria-current="page"' if key == "runs" else ""
        cnt_html = f' <span class="view-tab-count">{cnt}</span>' if cnt is not None else ""
        tab_links.append(
            f'<a href="#tab-{key}" data-demo-tab="{key}"{cur}>{_esc(label)}{cnt_html}</a>'
        )
    tabs_nav = f'<nav class="view-tabs" aria-label="评测工作台视图">{"".join(tab_links)}</nav>'

    panel_runs = _render_runs_tab(
        active_report=sample["report"],
        history_reports=sample["history"],
        running_job=None,
        status_filter="all",
    )
    panel_cases = _render_cases_tab(
        cases=sample["cases"],
        custom_case_ids=sample["custom_case_ids"],
        corpus_gap_warnings=sample["gap_warnings"],
        prefill_case=None,
        split_filter="all",
        category_filter="all",
        query_filter="",
    )
    panel_sandbox = _render_sandbox_tab(
        sandbox_result=sample["sandbox_result"],
        sandbox_form_defaults=sample["sandbox_defaults"],
    )
    panel_candidates = _render_candidates_tab(candidates=sample["candidates"])

    panels_html = (
        f'<div class="eval-demo-panel" data-eval-tab="runs">{panel_runs}</div>'
        f'<div class="eval-demo-panel" data-eval-tab="cases" hidden>{panel_cases}</div>'
        f'<div class="eval-demo-panel" data-eval-tab="sandbox" hidden>{panel_sandbox}</div>'
        f'<div class="eval-demo-panel" data-eval-tab="candidates" hidden>{panel_candidates}</div>'
    )

    main_inner = f"{page_head}{demo_banner}{tabs_nav}{panels_html}"

    eval_icon = (
        '<svg class="nav-icon" width="16" height="16" viewBox="0 0 16 16" fill="none" '
        'stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
        '<path d="M3 3.5h10v9H3z"/>'
        '<path d="M5.5 8l1.6 1.6L10.5 6.2"/>'
        "</svg>"
    )
    grid_icon = (
        '<svg class="nav-icon" width="16" height="16" viewBox="0 0 16 16" fill="none" '
        'stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
        '<rect x="2" y="2" width="5" height="5" rx="1"/><rect x="9" y="2" width="5" height="5" rx="1"/>'
        '<rect x="2" y="9" width="5" height="5" rx="1"/><rect x="9" y="9" width="5" height="5" rx="1"/>'
        "</svg>"
    )
    inbox_icon = (
        '<svg class="nav-icon" width="16" height="16" viewBox="0 0 16 16" fill="none" '
        'stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
        '<path d="M2.5 3.5h11a1 1 0 0 1 1 1v7a1 1 0 0 1-1 1h-11a1 1 0 0 1-1-1v-7a1 1 0 0 1 1-1Z"/>'
        '<path d="M1.5 8.5h3.5l1.2 1.8h3.6L11 8.5h3.5"/>'
        "</svg>"
    )

    collapse_icon = (
        '<svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" '
        'stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
        '<rect x="2" y="2.5" width="12" height="11" rx="1.5"/><path d="M6 2.5v11"/><path d="M11 6l-2 2 2 2"/>'
        "</svg>"
    )
    expand_icon = (
        '<svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" '
        'stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
        '<rect x="2" y="2.5" width="12" height="11" rx="1.5"/><path d="M6 2.5v11"/><path d="M9 6l2 2-2 2"/>'
        "</svg>"
    )
    menu_icon = (
        '<svg width="18" height="18" viewBox="0 0 18 18" fill="none" stroke="currentColor" '
        'stroke-width="1.7" stroke-linecap="round" aria-hidden="true">'
        '<path d="M2.75 4.75h12.5M2.75 9h12.5M2.75 13.25h12.5"/>'
        "</svg>"
    )
    close_icon = (
        '<svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" '
        'stroke-width="1.7" stroke-linecap="round" aria-hidden="true">'
        '<path d="M4 4l8 8M12 4l-8 8"/>'
        "</svg>"
    )
    sun_icon = (
        '<svg width="13" height="13" viewBox="0 0 16 16" fill="none" stroke="currentColor" '
        'stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
        '<circle cx="8" cy="8" r="3"/>'
        '<path d="M8 1.5v1.6M8 12.9v1.6M1.5 8h1.6M12.9 8h1.6M3.4 3.4l1.1 1.1M11.5 11.5l1.1 1.1M12.6 3.4l-1.1 1.1M4.5 11.5l-1.1 1.1"/>'
        "</svg>"
    )
    moon_icon = (
        '<svg width="13" height="13" viewBox="0 0 16 16" fill="none" stroke="currentColor" '
        'stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
        '<path d="M13.2 10.1A5.5 5.5 0 0 1 5.9 2.8a5.6 5.6 0 1 0 7.3 7.3Z"/>'
        "</svg>"
    )
    sys_icon = (
        '<svg width="13" height="13" viewBox="0 0 16 16" fill="none" stroke="currentColor" '
        'stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
        '<rect x="2" y="2.5" width="12" height="8.5" rx="1.2"/><path d="M5.5 13.5h5M8 11v2.5"/>'
        "</svg>"
    )
    assets_dir = Path(__file__).with_name("assets")
    def _asset_uri(name: str, fallback: str) -> str:
        p = assets_dir / name
        try:
            if p.is_file():
                b64 = base64.b64encode(p.read_bytes()).decode("ascii")
                return f"data:image/png;base64,{b64}"
        except OSError:
            pass
        return fallback

    color_uri = _asset_uri("stu-logo-color.png", _EVAL_FAVICON_DATA_URI)
    white_uri = _asset_uri("stu-logo-white.png", color_uri)
    logo_32 = (
        '<span class="brand-mark" aria-hidden="true">'
        f'<img class="brand-logo brand-logo--light" src="{color_uri}" alt="" width="32" height="32">'
        f'<img class="brand-logo brand-logo--dark" src="{white_uri}" alt="" width="32" height="32">'
        "</span>"
    )
    logo_26 = (
        '<span class="brand-mark" aria-hidden="true">'
        f'<img class="brand-logo brand-logo--light" src="{color_uri}" alt="" width="26" height="26">'
        f'<img class="brand-logo brand-logo--dark" src="{white_uri}" alt="" width="26" height="26">'
        "</span>"
    )
    demo_theme_switcher = (
        '<div class="theme-switcher" role="group" aria-label="外观模式切换">'
        f'<button class="theme-opt" type="button" data-demo-theme="light" aria-pressed="false" title="切换到白天模式">{sun_icon}<span>白天</span></button>'
        f'<button class="theme-opt" type="button" data-demo-theme="dark" aria-pressed="false" title="切换到黑夜模式">{moon_icon}<span>黑夜</span></button>'
        f'<button class="theme-opt" type="button" data-demo-theme="system" aria-pressed="true" title="跟随系统外观">{sys_icon}<span>系统</span></button>'
        "</div>"
    )

    return (
        "<!doctype html>\n"
        '<html lang="zh-CN" data-theme="system">\n'
        "<head>\n"
        '  <meta charset="utf-8">\n'
        '  <meta name="viewport" content="width=device-width, initial-scale=1">\n'
        '  <meta name="color-scheme" content="light dark">\n'
        '  <meta name="theme-color" content="#f1ede3" media="(prefers-color-scheme: light)">\n'
        '  <meta name="theme-color" content="#1a1917" media="(prefers-color-scheme: dark)">\n'
        "  <title>图书馆智能客服 · 评测工作台 DEMO</title>\n"
        f'  <link rel="icon" type="image/png" href="{color_uri}">\n'
        f"  <style>{safe_css}\n{safe_extra}</style>\n"
        "</head>\n"
        "<body>\n"
        '  <a class="skip-link" href="#main-content">跳到主要内容</a>\n'
        '  <div class="shell">\n'
        '    <input type="checkbox" id="sidebar-toggle" class="sidebar-toggle-input" aria-label="切换侧边栏">\n'
        '    <label for="sidebar-toggle" class="sidebar-backdrop" aria-hidden="true"></label>\n'
        '    <aside class="sidebar masthead" aria-label="主导航">\n'
        '      <div class="sidebar-top">\n'
        '        <div class="sidebar-brand-row">\n'
        '          <a class="brand" href="#main-content" aria-label="图书馆智能客服，评测工作台">\n'
        f"            {logo_32}\n"
        '            <span class="brand-copy">\n'
        '              <span class="brand-name">图书馆智能客服</span>\n'
        '              <span class="brand-sub">汕头大学图书馆</span>\n'
        "            </span>\n"
        "          </a>\n"
        '          <label for="sidebar-toggle" class="sidebar-collapse-btn" title="收起侧边栏" aria-label="收起侧边栏">\n'
        f'            <span class="sidebar-icon-desktop" aria-hidden="true">{collapse_icon}</span>\n'
        f'            <span class="sidebar-icon-mobile" aria-hidden="true">{close_icon}</span>\n'
        "          </label>\n"
        "        </div>\n"
        '        <nav class="role-switch" aria-label="工作视图">\n'
        f'          <a href="#librarian">{inbox_icon}<span>馆员工作台</span></a>\n'
        f'          <a href="#admin">{grid_icon}<span>服务总览</span></a>\n'
        f'          <a href="#eval" aria-current="page">{eval_icon}<span>评测工作台</span></a>\n'
        "        </nav>\n"
        "      </div>\n"
        '      <div class="masthead-right sidebar-footer">\n'
        f"        {demo_theme_switcher}\n"
        '        <div class="nav-user">\n'
        '          <span class="nav-avatar" aria-hidden="true">A</span>\n'
        '          <div class="nav-user-meta">\n'
        '            <span class="nav-user-name">admin</span>\n'
        '            <span class="nav-user-role">管理员 · DEMO</span>\n'
        "          </div>\n"
        "        </div>\n"
        "      </div>\n"
        "    </aside>\n"
        '    <div class="workspace">\n'
        '      <header class="workspace-topbar">\n'
        '        <div class="workspace-topbar-inner">\n'
        '          <label for="sidebar-toggle" class="sidebar-open-btn" title="展开侧边栏" aria-label="展开侧边栏">\n'
        f'            <span class="sidebar-icon-desktop" aria-hidden="true">{expand_icon}</span>\n'
        f'            <span class="sidebar-icon-mobile" aria-hidden="true">{menu_icon}</span>\n'
        '            <span class="sidebar-open-label">展开侧边栏</span>\n'
        "          </label>\n"
        '          <a class="mobile-brand" href="#main-content" aria-label="图书馆智能客服，评测工作台">\n'
        f"            {logo_26}\n"
        '            <span class="brand-name">图书馆智能客服</span>\n'
        "          </a>\n"
        '          <span class="mobile-page-label">评测工作台</span>\n'
        "        </div>\n"
        "      </header>\n"
        f'      <main id="main-content">{main_inner}</main>\n'
        '      <footer class="footer"><span>评测工作台 · DEMO 演示模式</span><span>隔离沙盒 · 零写生产库</span></footer>\n'
        "    </div>\n"
        "  </div>\n"
        f"  <script>{_DEMO_INTERACTIVE_SCRIPT}</script>\n"
        "</body>\n"
        "</html>"
    )
