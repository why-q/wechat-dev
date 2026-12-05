"""Admin Service & API Monitor Reading Room SSR renderer, inline SVG charts, CSS, and JS.

Pure server-rendered HTML with strict escaping, CSS custom properties only (Day/Night/System
theme compatible), zero inline event handlers, and a compact SHA-256 CSP-hashable progressive
enhancement script.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta, timezone
import json
import math
from typing import Any

from .shared import escape_html, render_notice_html


UTC_PLUS_8 = timezone(timedelta(hours=8))

PROBE_ACTION_PATH = "/dashboard/admin/monitor/probe"

_STATUS_LABELS: dict[str, str] = {
    "ok": "正常",
    "degraded": "降级",
    "down": "异常",
    "unconfigured": "未配置",
    "unknown": "待检测",
}

_STATUS_BADGE_CLASSES: dict[str, str] = {
    "ok": "badge good",
    "degraded": "badge ochre",
    "down": "badge urgent",
    "unconfigured": "badge muted",
    "unknown": "badge muted",
}

_OVERALL_HEADINGS: dict[str, str] = {
    "ok": "全部核心服务运行正常",
    "down": "存在异常依赖，请尽快排查",
    "degraded": "部分服务响应降级",
    "unknown": "等待首次检测数据",
}

_MODE_LABELS: dict[str, str] = {
    "light": "轻量",
    "deep": "深度",
}

_GROUP_META: tuple[tuple[str, str, str], ...] = (
    ("external_api", "外部 API 与网络服务", "微信接口、AI 推理与外部转发链路"),
    ("local_runtime", "本地核心组件与运行态", "本地存储、向量索引与消息调度管道"),
)


MONITOR_SCRIPT: str = (
    "(function(){"
    "var fb=document.getElementById('monitor-log-filter-bar');"
    "if(fb){"
    "var btns=[].slice.call(fb.querySelectorAll('[data-filter]'));"
    "var rows=[].slice.call(document.querySelectorAll('.monitor-log-row'));"
    "var filterInputs=[].slice.call(document.querySelectorAll('form[data-probe-form=\"1\"] input[name=\"filter\"]'));"
    "var emptyRow=document.getElementById('monitor-log-empty-filter');"
    "btns.forEach(function(btn){"
    "btn.addEventListener('click',function(){"
    "var mode=btn.getAttribute('data-filter')||'all';"
    "var vis=0;"
    "btns.forEach(function(x){x.setAttribute('aria-pressed',x===btn?'true':'false');});"
    "filterInputs.forEach(function(inp){inp.value=mode;});"
    "rows.forEach(function(r){"
    "var hide=(mode==='abnormal'&&r.getAttribute('data-abnormal')!=='1');"
    "r.hidden=hide;"
    "if(!hide)vis++;"
    "});"
    "if(emptyRow)emptyRow.hidden=vis>0;"
    "});"
    "});"
    "}"
    "var forms=[].slice.call(document.querySelectorAll('form[data-probe-form]'));"
    "forms.forEach(function(form){"
    "form.addEventListener('submit',function(){"
    "if(form.getAttribute('data-submitting')==='1')return;"
    "form.setAttribute('data-submitting','1');"
    "var active=form.querySelector('button[type=\"submit\"]');"
    "if(active)active.textContent='检测中…';"
    "var allBtns=[].slice.call(document.querySelectorAll('form[data-probe-form] button[type=\"submit\"]'));"
    "allBtns.forEach(function(b){b.disabled=true;});"
    "});"
    "});"
    "if(typeof window!=='undefined'&&window.addEventListener){"
    "window.addEventListener('pageshow',function(){"
    "forms.forEach(function(form){form.removeAttribute('data-submitting');});"
    "var allBtns=[].slice.call(document.querySelectorAll('form[data-probe-form] button[type=\"submit\"]'));"
    "allBtns.forEach(function(b){b.disabled=false;});"
    "});"
    "}"
    "})();"
)


MONITOR_EXTRA_CSS: str = """
/* ============================================================
   Admin Service & API Monitor (.monitor-*, .kpi-strip)
   Reading Room tokens only — zero hardcoded colors
   ============================================================ */
.monitor-page {
  display: flex;
  flex-direction: column;
  gap: 16px;
  min-width: 0;
}

.monitor-hero {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 14px 20px;
  padding: 16px 18px;
  background: var(--surface);
  border: 1px solid var(--rule);
  border-left-width: 3px;
  border-radius: var(--radius-medium);
  min-width: 0;
}

.monitor-hero--ok {
  border-left-color: var(--green);
}

.monitor-hero--degraded {
  border-left-color: var(--ochre);
  background: var(--ochre-soft);
  border-color: var(--ochre-border);
  border-left-color: var(--ochre);
}

.monitor-hero--down {
  border-left-color: var(--rust);
  background: var(--rust-soft);
  border-color: var(--rust-border);
  border-left-color: var(--rust);
}

.monitor-hero--unknown {
  border-left-color: var(--rule-strong);
}

.monitor-hero-main {
  display: flex;
  flex-direction: column;
  gap: 6px;
  min-width: 0;
  flex: 1 1 320px;
}

.monitor-hero-title-row {
  display: flex;
  align-items: center;
  gap: 10px;
  min-width: 0;
}

.monitor-dot {
  width: 9px;
  height: 9px;
  border-radius: 999px;
  flex-shrink: 0;
  background: var(--muted);
}

.monitor-dot--ok {
  background: var(--green);
}

.monitor-dot--degraded {
  background: var(--ochre);
}

.monitor-dot--down {
  background: var(--rust);
}

.monitor-dot--unknown {
  background: var(--rule-strong);
}

.monitor-hero-title {
  margin: 0;
  font-family: var(--font-serif);
  font-size: 18px;
  font-weight: 600;
  line-height: 1.3;
  letter-spacing: 0.015em;
  color: var(--ink);
}

.monitor-hero--down .monitor-hero-title {
  color: var(--rust-ink);
}

.monitor-hero--degraded .monitor-hero-title {
  color: var(--ochre-ink);
}

.monitor-hero-meta {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px 14px;
  margin: 0;
  color: var(--muted);
  font-size: 12.5px;
  line-height: 1.45;
  font-variant-numeric: tabular-nums;
}

.monitor-hero--down .monitor-hero-meta {
  color: var(--rust-ink);
}

.monitor-hero--degraded .monitor-hero-meta {
  color: var(--ochre-ink);
}

.monitor-hero-sep {
  color: var(--rule-strong);
  user-select: none;
}

.monitor-hero-actions {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  flex-shrink: 0;
}

.monitor-probe-form {
  display: inline-flex;
  margin: 0;
}

/* 4-Card KPI Strip (Reading Room hairline cards) */
.kpi-strip {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 12px;
  min-width: 0;
}

.kpi {
  display: flex;
  flex-direction: column;
  gap: 4px;
  padding: 13px 16px 12px;
  background: var(--surface);
  border: 1px solid var(--rule);
  border-radius: var(--radius-medium);
  min-width: 0;
}

.kpi--warn {
  border-color: var(--ochre-border);
  background: var(--ochre-soft);
}

.kpi--alert {
  border-color: var(--rust-border);
  background: var(--rust-soft);
}

.kpi-label {
  margin: 0;
  color: var(--muted);
  font-size: 12.5px;
  font-weight: 550;
  line-height: 1.35;
}

.kpi-value {
  margin: 0;
  color: var(--ink);
  font-family: var(--font-serif);
  font-size: 25px;
  font-weight: 600;
  line-height: 1.2;
  letter-spacing: -0.01em;
  font-variant-numeric: lining-nums tabular-nums;
  word-break: break-word;
}

.kpi-value--good {
  color: var(--green-ink);
}

.kpi-value--warn {
  color: var(--ochre-ink);
}

.kpi-value--alert {
  color: var(--rust-ink);
}

.kpi-sub {
  margin: 2px 0 0;
  color: var(--muted);
  font-size: 12px;
  line-height: 1.4;
  font-variant-numeric: tabular-nums;
  overflow-wrap: anywhere;
}

.kpi--warn .kpi-sub,
.kpi--warn .kpi-label {
  color: var(--ochre-ink);
}

.kpi--alert .kpi-sub,
.kpi--alert .kpi-label {
  color: var(--rust-ink);
}

/* Grouped Service Sections */
.monitor-section {
  min-width: 0;
}

.monitor-section-sub {
  margin: 2px 0 0;
  color: var(--muted);
  font-size: 12px;
}

.monitor-card-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 14px;
  min-width: 0;
}

.monitor-card {
  display: flex;
  flex-direction: column;
  gap: 10px;
  padding: 14px 16px;
  background: var(--surface);
  border: 1px solid var(--rule);
  border-radius: var(--radius-medium);
  min-width: 0;
}

.monitor-card--degraded {
  border-left: 3px solid var(--ochre);
}

.monitor-card--down {
  border-left: 3px solid var(--rust);
}

.monitor-card--unconfigured {
  background: var(--surface-tint);
}

.monitor-card-head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 8px 10px;
  min-width: 0;
}

.monitor-card-title-group {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px 8px;
  min-width: 0;
}

.monitor-card-name {
  margin: 0;
  font-family: var(--font-sans);
  font-size: 14.5px;
  font-weight: 650;
  color: var(--ink);
  line-height: 1.3;
  overflow-wrap: anywhere;
}

.monitor-card-metrics {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  flex-shrink: 0;
}

.monitor-latency {
  font-size: 13px;
  font-weight: 600;
  color: var(--ink);
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}

.monitor-latency--muted {
  color: var(--muted);
  font-weight: 500;
}

.monitor-mode-tag {
  display: inline-flex;
  align-items: center;
  padding: 1px 6px;
  border-radius: 3px;
  border: 1px solid var(--rule);
  background: var(--surface-tint);
  color: var(--muted);
  font-size: 11px;
  font-weight: 550;
  white-space: nowrap;
}

.monitor-mode-tag--deep {
  border-color: var(--teal);
  background: var(--teal-soft);
  color: var(--teal);
}

.monitor-card-desc {
  margin: -4px 0 0;
  color: var(--muted);
  font-size: 12.5px;
  line-height: 1.45;
  overflow-wrap: anywhere;
}

.monitor-card-meta {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px 10px;
  color: var(--muted);
  font-size: 12px;
  line-height: 1.4;
  min-width: 0;
}

.monitor-endpoint {
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  font-size: 11.5px;
  color: var(--body-ink);
  background: var(--surface-tint);
  border: 1px solid var(--rule);
  padding: 1px 6px;
  border-radius: 3px;
  max-width: 100%;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.monitor-model-badge {
  display: inline-flex;
  align-items: center;
  padding: 1px 6px;
  border-radius: 3px;
  background: var(--teal-soft);
  color: var(--teal);
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  font-size: 11px;
  max-width: 100%;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.monitor-meta-stat {
  color: var(--muted);
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}

.monitor-time {
  color: var(--muted);
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}

/* Telemetry: Heartbeat Strip + Latency Sparkline */
.monitor-telemetry {
  display: flex;
  flex-direction: column;
  gap: 6px;
  padding: 9px 11px;
  border-radius: var(--radius-small);
  background: var(--canvas);
  border: 1px solid var(--rule);
  min-width: 0;
}

.monitor-telemetry-head {
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  justify-content: space-between;
  gap: 4px 10px;
  font-size: 11.5px;
  color: var(--muted);
}

.monitor-telemetry-stats {
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}

.monitor-viz-row {
  display: flex;
  align-items: center;
  gap: 12px;
  min-width: 0;
}

.monitor-hb-strip {
  display: flex;
  align-items: flex-end;
  gap: 2px;
  flex: 1 1 auto;
  height: 24px;
  min-width: 0;
}

.monitor-hb-bar {
  flex: 1 1 0;
  min-width: 2px;
  height: 18px;
  border-radius: 1.5px;
  background: var(--track);
}

.monitor-hb-bar--ok {
  height: 22px;
  background: var(--green);
}

.monitor-hb-bar--degraded {
  height: 16px;
  background: var(--ochre);
}

.monitor-hb-bar--down {
  height: 22px;
  background: var(--rust);
}

.monitor-hb-bar--muted {
  height: 10px;
  background: var(--rule-strong);
}

.monitor-hb-bar--empty {
  height: 6px;
  background: var(--track);
}

.monitor-spark {
  display: block;
  width: 108px;
  height: 26px;
  flex-shrink: 0;
}

.monitor-spark-area {
  fill: var(--green-soft);
}

.monitor-spark--degraded .monitor-spark-area {
  fill: var(--ochre-soft);
}

.monitor-spark--down .monitor-spark-area {
  fill: var(--rust-soft);
}

.monitor-spark-line {
  fill: none;
  stroke: var(--green);
  stroke-width: 1.6;
  stroke-linecap: round;
  stroke-linejoin: round;
}

.monitor-spark--degraded .monitor-spark-line {
  stroke: var(--ochre);
}

.monitor-spark--down .monitor-spark-line {
  stroke: var(--rust);
}

.monitor-spark-dot {
  fill: var(--green);
}

.monitor-spark--degraded .monitor-spark-dot {
  fill: var(--ochre);
}

.monitor-spark--down .monitor-spark-dot {
  fill: var(--rust);
}

.monitor-spark--empty .monitor-spark-dot {
  fill: var(--muted);
}

.monitor-spark-empty-line {
  stroke: var(--rule-strong);
  stroke-width: 1.1;
  stroke-dasharray: 2.5 2.5;
}

/* Card Footer Actions & Diagnostics Details */
.monitor-card-foot {
  display: flex;
  flex-wrap: wrap;
  align-items: flex-start;
  justify-content: space-between;
  gap: 8px 12px;
  padding-top: 8px;
  border-top: 1px solid var(--rule);
  min-width: 0;
}

.monitor-card-actions {
  display: inline-flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
}

.monitor-diag {
  flex: 1 1 140px;
  min-width: 0;
}

.monitor-diag-summary {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  color: var(--green-ink);
  font-size: 12.5px;
  font-weight: 550;
  cursor: pointer;
  list-style: none;
  padding: 4px 0;
  user-select: none;
}

.monitor-diag-summary::-webkit-details-marker {
  display: none;
}

.monitor-diag-summary::before {
  content: "";
  display: inline-block;
  width: 5px;
  height: 5px;
  border-right: 1.5px solid currentColor;
  border-bottom: 1.5px solid currentColor;
  transform: rotate(-45deg);
  transition: transform 150ms ease;
}

.monitor-diag[open] > .monitor-diag-summary::before {
  transform: rotate(45deg);
}

.monitor-diag-body {
  margin-top: 8px;
  padding: 10px 12px;
  border-radius: var(--radius-small);
  background: var(--surface-tint);
  border: 1px solid var(--rule);
  font-size: 12px;
  color: var(--body-ink);
  display: flex;
  flex-direction: column;
  gap: 6px;
  min-width: 0;
}

.monitor-diag-line {
  margin: 0;
  line-height: 1.45;
  overflow-wrap: anywhere;
}

.monitor-diag-code {
  display: inline-block;
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  font-size: 11.5px;
  padding: 1px 5px;
  border-radius: 3px;
  background: var(--canvas);
  border: 1px solid var(--rule);
  color: var(--rust-ink);
  word-break: break-all;
}

.monitor-diag-dl {
  display: grid;
  grid-template-columns: auto minmax(0, 1fr);
  gap: 4px 12px;
  margin: 2px 0 0;
  padding-top: 6px;
  border-top: 1px solid var(--rule);
}

.monitor-diag-dl dt {
  color: var(--muted);
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  font-size: 11.5px;
  white-space: nowrap;
}

.monitor-diag-dl dd {
  margin: 0;
  color: var(--body-ink);
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  font-size: 11.5px;
  overflow-wrap: anywhere;
}

/* Recent Check & Incident Table */
.monitor-log-table {
  min-width: 640px;
}

.monitor-log-table td {
  color: var(--body-ink);
}

.monitor-log-time {
  white-space: nowrap;
  font-variant-numeric: tabular-nums;
  color: var(--muted);
}

.monitor-log-svc {
  font-weight: 550;
  color: var(--ink);
  white-space: nowrap;
}

.monitor-log-lat {
  text-align: right;
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}

.monitor-log-http {
  white-space: nowrap;
  font-variant-numeric: tabular-nums;
}

.monitor-log-summary {
  max-width: 340px;
  overflow-wrap: anywhere;
  line-height: 1.4;
}

.monitor-log-empty-row td {
  text-align: center;
  color: var(--muted);
  padding: 18px 10px;
}

.monitor-empty {
  padding: 12px 0 4px;
}

/* Responsive Breakpoints (320px/390px mobile zero overflow) */
@media (max-width: 960px) {
  .kpi-strip {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }

  .monitor-card-grid {
    grid-template-columns: minmax(0, 1fr);
  }
}

@media (max-width: 560px) {
  .monitor-hero {
    padding: 14px;
  }

  .monitor-hero-actions {
    width: 100%;
  }

  .monitor-hero-actions .monitor-probe-form,
  .monitor-hero-actions .button {
    flex: 1 1 auto;
  }

  .kpi {
    padding: 11px 12px;
  }

  .kpi-value {
    font-size: 21px;
  }

  .monitor-viz-row {
    flex-direction: column;
    align-items: stretch;
    gap: 8px;
  }

  .monitor-spark {
    width: 100%;
    height: 28px;
  }

  .monitor-diag-dl {
    grid-template-columns: minmax(0, 1fr);
    gap: 2px;
  }
}
"""


_escape = escape_html


def _safe_float(value: object, default: float | None = None) -> float | None:
    if value is None or isinstance(value, bool):
        return default
    try:
        num = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        return default
    return num if math.isfinite(num) else default


def _safe_int(value: object, default: int | None = None) -> int | None:
    num = _safe_float(value, None)
    if num is None:
        return default
    try:
        return int(round(num))
    except (ValueError, OverflowError):
        return default


def _fmt_num(value: float) -> str:
    if not math.isfinite(value):
        return "0"
    rounded = round(value, 1)
    if rounded == 0.0:
        return "0"
    if abs(rounded - round(rounded)) < 1e-9:
        return str(int(round(rounded)))
    return f"{rounded:.1f}"


def _normalize_status(raw: object) -> str:
    val = str(raw or "").strip().lower()
    if val in _STATUS_LABELS:
        return val
    return "unknown"


def _normalize_mode(raw: object) -> str:
    val = str(raw or "").strip().lower()
    if val in _MODE_LABELS:
        return val
    return "light"


def _format_mode_label(raw: object) -> str:
    return _MODE_LABELS.get(_normalize_mode(raw), "轻量")


def _format_latency(raw: object) -> str:
    ms = _safe_int(raw, None)
    if ms is None or ms < 0:
        return "—"
    return f"{ms:,} ms"


def _format_utc8(
    utc_str: object = None,
    epoch: object = None,
    *,
    include_seconds: bool = True,
) -> str:
    dt: datetime | None = None
    if isinstance(utc_str, str) and utc_str.strip():
        text = utc_str.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            parsed = None
        if parsed is not None:
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            dt = parsed.astimezone(UTC_PLUS_8)

    if dt is None:
        ep = _safe_float(epoch, None)
        if ep is not None and ep > 0:
            try:
                dt = datetime.fromtimestamp(ep, tz=timezone.utc).astimezone(UTC_PLUS_8)
            except (OverflowError, OSError, ValueError):
                dt = None

    if dt is None:
        return "—"
    return dt.strftime("%m-%d %H:%M:%S" if include_seconds else "%m-%d %H:%M")


def _format_poll_cadence(seconds: object) -> str:
    sec = _safe_float(seconds, None)
    if sec is None or sec <= 0:
        return "手动触发巡检"
    if sec < 60:
        return f"每 {int(round(sec))} 秒自动轻量探活"
    minutes = sec / 60.0
    if abs(minutes - round(minutes)) < 1e-6:
        return f"每 {int(round(minutes))} 分钟自动轻量探活"
    return f"每 {minutes:.1f} 分钟自动轻量探活"


def _format_detail_value(value: object) -> str:
    if value is None:
        return "—"
    if isinstance(value, bool):
        return "是" if value else "否"
    if isinstance(value, (dict, list, tuple)):
        try:
            return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        except (TypeError, ValueError):
            return str(value)
    return str(value)


def _render_status_badge(status: str) -> str:
    norm = _normalize_status(status)
    cls = _STATUS_BADGE_CLASSES.get(norm, "badge muted")
    label = _STATUS_LABELS.get(norm, "待检测")
    return f'<span class="{cls}">{_escape(label)}</span>'


def render_latency_sparkline_svg(history: Sequence[Mapping[str, Any]]) -> str:
    """Render a compact inline SVG latency sparkline with graceful empty state."""
    width = 120.0
    height = 30.0
    pad_x = 4.0
    pad_top = 5.0
    pad_bottom = 24.0
    baseline_y = 27.0

    points: list[tuple[float, str]] = []
    for item in history:
        if not isinstance(item, Mapping):
            continue
        lat = _safe_float(item.get("latency_ms"), None)
        if lat is None or lat < 0:
            continue
        points.append((lat, _normalize_status(item.get("status"))))

    if len(points) < 2:
        dot_html = (
            '<circle class="monitor-spark-dot" cx="60" cy="15" r="2.2" />'
            if len(points) == 1
            else ""
        )
        aria = (
            f"延迟趋势：仅 1 次样本（{int(round(points[0][0]))} ms）"
            if len(points) == 1
            else "延迟趋势：样本不足"
        )
        return (
            '<svg class="monitor-spark monitor-spark--empty" viewBox="0 0 120 30" '
            f'role="img" aria-label="{_escape(aria)}">'
            '<line class="monitor-spark-empty-line" x1="4" y1="15" x2="116" y2="15" />'
            f"{dot_html}"
            "</svg>"
        )

    vals = [p[0] for p in points]
    min_v = min(vals)
    max_v = max(vals)
    span = max_v - min_v
    step_x = (width - 2.0 * pad_x) / (len(vals) - 1)

    coords: list[tuple[float, float]] = []
    for idx, val in enumerate(vals):
        x = pad_x + idx * step_x
        if span <= 0:
            y = (pad_top + pad_bottom) / 2.0
        else:
            ratio = (val - min_v) / span
            y = pad_bottom - ratio * (pad_bottom - pad_top)
        coords.append((x, y))

    line_pts = " ".join(f"{_fmt_num(x)},{_fmt_num(y)}" for x, y in coords)
    first_x = coords[0][0]
    last_x, last_y = coords[-1]
    area_pts = (
        f"{line_pts} {_fmt_num(last_x)},{_fmt_num(baseline_y)} "
        f"{_fmt_num(first_x)},{_fmt_num(baseline_y)}"
    )

    last_status = points[-1][1]
    tone_cls = ""
    if last_status == "down":
        tone_cls = " monitor-spark--down"
    elif last_status == "degraded":
        tone_cls = " monitor-spark--degraded"

    aria = (
        f"近 {len(vals)} 次延迟趋势：最小 {int(round(min_v))} ms，"
        f"最大 {int(round(max_v))} ms，最新 {int(round(vals[-1]))} ms"
    )
    return (
        f'<svg class="monitor-spark{tone_cls}" viewBox="0 0 120 30" '
        f'role="img" aria-label="{_escape(aria)}">'
        f'<polygon class="monitor-spark-area" points="{area_pts}" />'
        f'<polyline class="monitor-spark-line" points="{line_pts}" />'
        f'<circle class="monitor-spark-dot" cx="{_fmt_num(last_x)}" cy="{_fmt_num(last_y)}" r="2.4" />'
        "</svg>"
    )


def render_heartbeat_strip(
    history: Sequence[Mapping[str, Any]],
    *,
    max_bars: int = 36,
) -> str:
    """Render vertical hairline heartbeat bars representing recent probes (oldest -> newest)."""
    slots = max(1, _safe_int(max_bars, 36) or 36)
    valid_items = [item for item in history if isinstance(item, Mapping)][-slots:]
    pad_count = max(0, slots - len(valid_items))

    bars: list[str] = []
    for _ in range(pad_count):
        bars.append(
            '<span class="monitor-hb-bar monitor-hb-bar--empty" '
            'data-status="empty" title="暂无探活记录"></span>'
        )

    ok_n = 0
    degraded_n = 0
    down_n = 0

    for item in valid_items:
        status = _normalize_status(item.get("status"))
        if status == "ok":
            bar_mod = "ok"
            ok_n += 1
        elif status == "degraded":
            bar_mod = "degraded"
            degraded_n += 1
        elif status == "down":
            bar_mod = "down"
            down_n += 1
        else:
            bar_mod = "muted"

        ts_text = _format_utc8(
            item.get("checked_at_utc"),
            item.get("checked_at_epoch"),
            include_seconds=True,
        )
        mode_text = _format_mode_label(item.get("probe_mode"))
        status_text = _STATUS_LABELS.get(status, "待检测")
        lat_text = _format_latency(item.get("latency_ms"))

        tip_parts = [ts_text, mode_text, status_text, lat_text]
        err_code = str(item.get("error_code") or "").strip()
        summary = str(item.get("summary") or "").strip()
        if err_code and summary:
            tip_parts.append(f"{err_code}: {summary}")
        elif err_code:
            tip_parts.append(err_code)
        elif summary:
            tip_parts.append(summary)

        tooltip = " · ".join(tip_parts)
        bars.append(
            f'<span class="monitor-hb-bar monitor-hb-bar--{bar_mod}" '
            f'data-status="{_escape(status)}" title="{_escape(tooltip)}"></span>'
        )

    if valid_items:
        aria = (
            f"近 {len(valid_items)} 次探活记录：正常 {ok_n} 次，降级 {degraded_n} 次，异常 {down_n} 次"
        )
    else:
        aria = "近 36 次探活历史：暂无记录"

    return f'<div class="monitor-hb-strip" role="img" aria-label="{_escape(aria)}">{"".join(bars)}</div>'


def _render_probe_form(
    service_key: str,
    mode: str,
    label: str,
    *,
    btn_class: str = "button button--xs button--quiet",
    title: str = "",
    filter_mode: str = "all",
) -> str:
    clean_filter = "abnormal" if str(filter_mode or "").strip().lower() == "abnormal" else "all"
    title_attr = f' title="{_escape(title)}"' if title else ""
    return (
        f'<form method="post" action="{PROBE_ACTION_PATH}" class="monitor-probe-form" data-probe-form="1" '
        f'data-pending-immediate="1" data-pending-title="正在执行{_escape(label)}" '
        'data-pending-desc="正在逐项探测微信接口、AI 模型与本地运行组件连通状态，通常需要数秒，请稍候…">'
        f'<input type="hidden" name="service_key" value="{_escape(service_key)}" />'
        f'<input type="hidden" name="mode" value="{_escape(mode)}" />'
        f'<input type="hidden" name="filter" value="{_escape(clean_filter)}" />'
        f'<button type="submit" class="{_escape(btn_class)}"{title_attr}>{_escape(label)}</button>'
        "</form>"
    )


_render_notice = render_notice_html


def _render_hero(
    payload: Mapping[str, Any],
    *,
    filter_mode: str = "all",
    can_probe: bool = True,
) -> str:
    overall = _normalize_status(payload.get("overall_status"))
    hero_mod = overall if overall in ("ok", "degraded", "down") else "unknown"
    heading = _OVERALL_HEADINGS.get(hero_mod, _OVERALL_HEADINGS["unknown"])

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
    triage_fallback = max(0, _safe_int(rt_map.get("triage_infra_fallback_24h"), 0) or 0)
    decision_errors = max(0, _safe_int(rt_map.get("decision_errors_24h"), 0) or 0)
    total_rt_errors = max(
        0,
        _safe_int(
            rt_map.get("total_runtime_errors_24h"),
            outbound_failed + triage_fallback + decision_errors,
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

    return (
        '<section class="kpi-strip" aria-label="关键运行指标">'
        '<div class="kpi">'
        '<p class="kpi-label">24h 综合在线率</p>'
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
        body = '<p class="monitor-diag-line">尚无探活诊断记录，可点击「探活」立即检测。</p>'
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

    return (
        '<details class="monitor-diag">'
        '<summary class="monitor-diag-summary">诊断详情</summary>'
        f'<div class="monitor-diag-body">{body}</div>'
        "</details>"
    )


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
    uptime_label = f"24h 在线 {uptime_pct:.1f}%" if uptime_pct is not None else "24h 在线 —"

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

    actions_html = _render_probe_form(key, "light", "探活", filter_mode=filter_mode)
    if supports_deep:
        actions_html += _render_probe_form(
            key,
            "deep",
            "深度验证",
            title="发送最小真实校验请求验证可用性",
            filter_mode=filter_mode,
        )

    hb_html = render_heartbeat_strip(history, max_bars=36)
    spark_html = render_latency_sparkline_svg(history)
    diag_html = _render_service_diagnostics(latest)

    foot_parts = []
    if can_probe and actions_html:
        foot_parts.append(f'<div class="monitor-card-actions">{actions_html}</div>')
    if diag_html:
        foot_parts.append(diag_html)
    foot_html = f'<div class="monitor-card-foot">{"".join(foot_parts)}</div>' if foot_parts else ""

    return (
        f'<article class="monitor-card monitor-card--{_escape(status)}" '
        f'data-service-key="{_escape(key)}">'
        '<div class="monitor-card-head">'
        '<div class="monitor-card-title-group">'
        f'<h3 class="monitor-card-name">{_escape(name)}</h3>'
        f"{_render_status_badge(status)}"
        "</div>"
        '<div class="monitor-card-metrics">'
        f'<span class="{lat_cls}">{_escape(latency_str)}</span>'
        f"{mode_tag}"
        "</div>"
        "</div>"
        f"{desc_html}"
        f'<div class="monitor-card-meta">{"".join(meta_parts)}</div>'
        '<div class="monitor-telemetry">'
        '<div class="monitor-telemetry-head">'
        "<span>近 36 次探活历史</span>"
        f'<span class="monitor-telemetry-stats">{_escape(telemetry_stats)}</span>'
        "</div>"
        f'<div class="monitor-viz-row">{hb_html}{spark_html}</div>'
        "</div>"
        f"{foot_html}"
        "</article>"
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
            f'<div class="monitor-card-grid">{cards_html}</div>'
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

        http_status = _safe_int(row.get("http_status"), None)
        http_parts: list[str] = []
        if http_status is not None:
            http_parts.append(f"HTTP {http_status}")
        if err_code:
            http_parts.append(f'<code class="monitor-diag-code">{_escape(err_code)}</code>')
        http_cell = " ".join(http_parts) if http_parts else "—"

        summary = str(row.get("summary") or "").strip() or "—"
        hidden_attr = " hidden" if (mode_norm == "abnormal" and not is_abnormal) else ""

        row_html_parts.append(
            f'<tr class="monitor-log-row" data-abnormal="{"1" if is_abnormal else "0"}"{hidden_attr}>'
            f'<td class="monitor-log-time">{_escape(ts_str)}</td>'
            f'<td class="monitor-log-svc">{_escape(svc_name)}</td>'
            f'<td><span class="{mode_cls}">{_escape(_format_mode_label(mode_val))}</span></td>'
            f"<td>{_render_status_badge(status)}</td>"
            f'<td class="monitor-log-lat">{_escape(lat_str)}</td>'
            f'<td class="monitor-log-http">{http_cell}</td>'
            f'<td class="monitor-log-summary">{_escape(summary)}</td>'
            "</tr>"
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
            '<div class="table-wrap">'
            '<table class="data-table monitor-log-table">'
            "<thead><tr>"
            "<th>时间 (UTC+8)</th>"
            "<th>服务</th>"
            "<th>模式</th>"
            "<th>状态</th>"
            '<th class="monitor-log-lat">耗时</th>'
            "<th>HTTP / 错误码</th>"
            "<th>摘要</th>"
            "</tr></thead>"
            "<tbody>"
            f'{"".join(row_html_parts)}'
            f'<tr id="monitor-log-empty-filter" class="monitor-log-empty-row"{empty_filter_hidden}>'
            '<td colspan="7">当前筛选条件下暂无异常记录。</td>'
            "</tr>"
            "</tbody>"
            "</table>"
            "</div>"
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
