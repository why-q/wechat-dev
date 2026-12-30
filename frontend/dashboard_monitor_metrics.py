from __future__ import annotations

from collections.abc import (
    Mapping,
    Sequence,
)
from datetime import (
    datetime,
    timezone,
)
import json
import math
from typing import Any
from support_backend.shared import escape_html
from .dashboard_monitor_common import (
    UTC_PLUS_8,
    _MODE_LABELS,
    _STATUS_BADGE_CLASSES,
    _STATUS_LABELS,
)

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
