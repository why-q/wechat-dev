from __future__ import annotations

import math
from typing import Sequence
from support_backend.shared import escape_html

_SAFE_BADGE_CLASSES = frozenset({"good", "muted", "ochre", "urgent"})
_ALERT_KIND_DEFAULTS: dict[str, tuple[str, str]] = {
    "reply_failed": ("发信失败", "urgent"),
    "reply_unknown": ("发送结果未确认", "ochre"),
    "send_failed": ("发信失败", "urgent"),
    "failed": ("发信失败", "urgent"),
    "emergency": ("紧急事件", "urgent"),
    "staff_fallback": ("馆员兜底", "muted"),
    "fallback": ("馆员兜底", "muted"),
    "shadow": ("影子模式", "ochre"),
}
_REPLY_OUTCOMES = (
    ("sent", "实际发送", "green"),
    ("shadow", "影子模式", "slate"),
    ("failed", "发送失败", "rust"),
    ("unknown", "发送结果未确认", "ochre"),
    ("pending", "待发送", "muted"),
    ("sending", "发送中", "teal"),
    ("cancelled", "已取消", "ink"),
)
_escape = escape_html
def _safe_float(value: object, default: float = 0.0) -> float:
    if isinstance(value, bool):
        return float(int(value))
    try:
        result = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        return default
    return result if math.isfinite(result) else default
def _safe_int(value: object, default: int = 0) -> int:
    num = _safe_float(value, float(default))
    try:
        return int(round(num))
    except (ValueError, OverflowError):
        return default
def _nonneg_int(value: object) -> int:
    return max(0, _safe_int(value, 0))
def _nonneg_float(value: object) -> float:
    return max(0.0, _safe_float(value, 0.0))
def _fmt_count(value: int | float) -> str:
    num = _safe_int(value, 0)
    return f"{num:,}"
def _fmt_pct(part: float, total: float, *, decimals: int = 1) -> str:
    if total <= 0 or not math.isfinite(part) or not math.isfinite(total):
        return f"{0.0:.{decimals}f}%"
    pct = max(0.0, (part / total) * 100.0)
    return f"{pct:.{decimals}f}%"
def _fmt_num(value: float) -> str:
    """Format an SVG coordinate cleanly with at most one decimal place."""
    if not math.isfinite(value):
        return "0"
    rounded = round(value, 1)
    if rounded == 0.0:
        return "0"
    if abs(rounded - round(rounded)) < 1e-9:
        return str(int(round(rounded)))
    return f"{rounded:.1f}"
def _nice_axis_max(max_val: float, *, intervals: int = 3) -> int:
    """Return a clean rounded integer Y-axis ceiling divisible by ``intervals``."""
    intervals = max(1, int(intervals))
    if not math.isfinite(max_val) or max_val <= 0:
        return intervals
    raw_step = max_val / intervals
    if raw_step <= 1.0:
        step = 1
    else:
        magnitude = 10 ** int(math.floor(math.log10(raw_step)))
        normalized = raw_step / magnitude
        if normalized <= 1.0:
            mult = 1
        elif normalized <= 2.0:
            mult = 2
        elif normalized <= 5.0:
            mult = 5
        else:
            mult = 10
        step = int(mult * magnitude)
    top = step * intervals
    while top < max_val:
        top += step
    return max(intervals, top)
def _proportional_widths(counts: Sequence[float], *, min_pct: float = 2.0) -> list[float]:
    """Compute percentage widths summing to 100%, keeping tiny positive slices visible."""
    cleaned = [max(0.0, _safe_float(c, 0.0)) for c in counts]
    total = sum(cleaned)
    if total <= 0:
        return [0.0 for _ in cleaned]

    pos_indices = [idx for idx, val in enumerate(cleaned) if val > 0]
    if len(pos_indices) == 1:
        widths = [0.0 for _ in cleaned]
        widths[pos_indices[0]] = 100.0
        return widths

    effective_min = min(min_pct, 100.0 / len(pos_indices))
    widths = [(val / total) * 100.0 for val in cleaned]

    small = [idx for idx in pos_indices if widths[idx] < effective_min]
    if not small:
        return widths

    large = [idx for idx in pos_indices if widths[idx] >= effective_min]
    reserved = effective_min * len(small)
    remaining = max(0.0, 100.0 - reserved)
    large_sum = sum(widths[idx] for idx in large)

    adjusted = [0.0 for _ in cleaned]
    for idx in small:
        adjusted[idx] = effective_min
    if large and large_sum > 0:
        for idx in large:
            adjusted[idx] = (widths[idx] / large_sum) * remaining
    elif large:
        share = remaining / len(large)
        for idx in large:
            adjusted[idx] = share
    return adjusted
def _render_stack_bar_html(segments: Sequence[tuple[str, int | float]]) -> str:
    """Render a `.stack-bar` track with proportional color segments."""
    counts = [_nonneg_float(count) for _, count in segments]
    if sum(counts) <= 0:
        return '<div class="stack-bar" aria-hidden="true"></div>'
    widths = _proportional_widths(counts, min_pct=1.5)
    spans = [
        f'<span class="{_escape(color_cls)}" style="--w: {w:.1f}%"></span>'
        for (color_cls, _), count, w in zip(segments, counts, widths)
        if count > 0 and w > 0
    ]
    return f'<div class="stack-bar" aria-hidden="true">{"".join(spans)}</div>'
def render_sparkline(
    values: list[int | float],
    *,
    width: int = 64,
    height: int = 24,
) -> str:
    """Render an inline SVG sparkline matching `.metric-spark`."""
    w = max(16, _safe_int(width, 64))
    h = max(10, _safe_int(height, 24))
    pad_x = 2.0
    pad_top = 4.0
    baseline_y = float(h - 2)
    pad_bottom = max(pad_top + 1.0, float(h - 5))
    flat_y = max(pad_top, float(h - 4))

    cleaned = [_nonneg_float(v) for v in values]
    if not cleaned or max(cleaned) <= 0:
        return (
            f'<svg class="metric-spark" viewBox="0 0 {w} {h}" aria-hidden="true">'
            f'<line class="svg-axis" x1="{_fmt_num(pad_x)}" y1="{_fmt_num(flat_y)}" '
            f'x2="{_fmt_num(w - pad_x)}" y2="{_fmt_num(flat_y)}" />'
            "</svg>"
        )

    if len(cleaned) == 1:
        mid_y = (pad_top + pad_bottom) / 2.0
        coords = [(pad_x, mid_y), (float(w) - pad_x, mid_y)]
    else:
        min_v = min(cleaned)
        max_v = max(cleaned)
        span = max_v - min_v
        step_x = (float(w) - 2.0 * pad_x) / (len(cleaned) - 1)
        coords = []
        for idx, val in enumerate(cleaned):
            x = pad_x + idx * step_x
            if span <= 0:
                y = (pad_top + pad_bottom) / 2.0
            else:
                ratio = (val - min_v) / span
                y = pad_bottom - ratio * (pad_bottom - pad_top)
            coords.append((x, y))

    line_points = " ".join(f"{_fmt_num(x)},{_fmt_num(y)}" for x, y in coords)
    first_x = coords[0][0]
    last_x, last_y = coords[-1]
    area_points = (
        f"{line_points} {_fmt_num(last_x)},{_fmt_num(baseline_y)} "
        f"{_fmt_num(first_x)},{_fmt_num(baseline_y)}"
    )
    return (
        f'<svg class="metric-spark" viewBox="0 0 {w} {h}" aria-hidden="true">'
        f'<polygon class="svg-area" points="{area_points}" />'
        f'<polyline class="svg-line" points="{line_points}" />'
        f'<circle cx="{_fmt_num(last_x)}" cy="{_fmt_num(last_y)}" r="2.3" fill="var(--ink)" />'
        "</svg>"
    )
def render_micro_bar(
    segments: list[tuple[str, int | float]],
    *,
    normalize: bool = True,
) -> str:
    """Render a `.micro-bar` track; empty track when total is 0.

    When ``normalize`` is True (default), positive segments are scaled proportionally
    to fill 100%. When ``normalize`` is False, each segment value is clamped directly
    to ``0.0..100.0`` so single-segment percentages keep their true bar width.
    """
    counts = [_nonneg_float(count) for _, count in segments]
    if sum(counts) <= 0:
        return '<div class="micro-bar" aria-hidden="true"></div>'
    if normalize:
        widths = _proportional_widths(counts, min_pct=2.0)
    else:
        widths = [min(100.0, max(0.0, count)) for count in counts]
    spans = [
        f'<span class="{_escape(color_cls)}" style="--w: {w:.1f}%"></span>'
        for (color_cls, _), count, w in zip(segments, counts, widths)
        if count > 0 and w > 0
    ]
    return f'<div class="micro-bar" aria-hidden="true">{"".join(spans)}</div>'
def render_donut(
    segments: list[tuple[str, str, str, int]],
    *,
    center_num: str,
    center_sub: str,
    aria_label: str,
    small: bool = False,
    stack: bool = False,
) -> str:
    """Render an inline SVG donut chart paired with `.donut-legend`."""
    if small:
        size = 100
        cx = cy = 50
        radius = 36
        stroke_width = 11
        svg_cls = "donut-svg donut-svg--sm"
        num_y = 49
        sub_y = 62
        base_font_size = 18
    else:
        size = 116
        cx = cy = 58
        radius = 42
        stroke_width = 13
        svg_cls = "donut-svg"
        num_y = 57
        sub_y = 71
        base_font_size = 20

    circumference = 2.0 * math.pi * radius
    counts = [_nonneg_int(count) for _, _, _, count in segments]
    total = sum(counts)

    arcs_html = ""
    if total > 0:
        positive_count = sum(1 for c in counts if c > 0)
        gap = 2.0 if positive_count >= 2 else 0.0
        widths = _proportional_widths([float(c) for c in counts], min_pct=2.0)
        offset = 0.0
        arc_parts: list[str] = []
        for (_, _, stroke_var, _), count, pct in zip(segments, counts, widths):
            if count <= 0:
                continue
            seg_len = (pct / 100.0) * circumference
            dash = max(1.5, seg_len - gap) if gap > 0 else circumference
            dash_offset_str = "0" if offset == 0.0 else f"-{offset:.2f}"
            arc_parts.append(
                f'<circle cx="{cx}" cy="{cy}" r="{radius}" fill="none" '
                f'stroke="{_escape(stroke_var)}" stroke-width="{stroke_width}" '
                f'stroke-dasharray="{dash:.1f} {circumference:.2f}" '
                f'stroke-dashoffset="{dash_offset_str}" />'
            )
            offset += seg_len
        arcs_html = f'<g transform="rotate(-90 {cx} {cy})">{"".join(arc_parts)}</g>'

    num_text = str(center_num)
    if len(num_text) >= 6:
        font_attr = f' font-size="{max(12, base_font_size - 6)}"'
    elif len(num_text) >= 4:
        font_attr = f' font-size="{max(14, base_font_size - 3)}"'
    elif small:
        font_attr = f' font-size="{base_font_size}"'
    else:
        font_attr = ""

    svg_html = (
        f'<svg class="{svg_cls}" viewBox="0 0 {size} {size}" role="img" '
        f'aria-label="{_escape(aria_label)}">'
        f'<circle class="donut-track" cx="{cx}" cy="{cy}" r="{radius}" stroke-width="{stroke_width}" />'
        f"{arcs_html}"
        f'<text class="donut-center-num" x="{cx}" y="{num_y}"{font_attr}>{_escape(num_text)}</text>'
        f'<text class="donut-center-sub" x="{cx}" y="{sub_y}">{_escape(center_sub)}</text>'
        "</svg>"
    )

    if segments:
        legend_items = []
        for (name, swatch_cls, _, _), count in zip(segments, counts):
            pct_text = _fmt_pct(float(count), float(total), decimals=1)
            legend_items.append(
                "<li>"
                f'<span class="swatch {_escape(swatch_cls)}"></span>'
                f'<span class="donut-name">{_escape(name)}</span>'
                f'<span class="donut-val">{_fmt_count(count)}</span>'
                f'<span class="donut-pct">{pct_text}</span>'
                "</li>"
            )
        legend_html = f'<ul class="donut-legend">{"".join(legend_items)}</ul>'
    else:
        legend_html = '<p class="panel-note">暂无记录</p>'

    layout_cls = "donut-layout donut-layout--stack" if stack else "donut-layout"
    return f'<div class="{layout_cls}">{svg_html}{legend_html}</div>'
def render_stack_hbar_list(
    items: list[tuple[str, str, int]],
    *,
    denominator: int | None = None,
    wide_label: bool = False,
    show_stack_bar: bool = True,
    aria_label: str = "",
) -> str:
    """Render an optional `.stack-bar` followed by a proportional `.hbar-list`."""
    if not items:
        prefix = '<div class="stack-bar" aria-hidden="true"></div>' if show_stack_bar else ""
        return f'{prefix}<p class="panel-note">暂无记录</p>'

    cleaned = [(label, color_cls, _nonneg_int(count)) for label, color_cls, count in items]
    items_total = sum(count for _, _, count in cleaned)
    denom = _nonneg_int(denominator) if denominator is not None else items_total

    stack_html = ""
    if show_stack_bar:
        stack_html = _render_stack_bar_html([(color_cls, count) for _, color_cls, count in cleaned])

    row_cls = "hbar-row hbar-row--wide-label" if wide_label else "hbar-row"
    rows_html: list[str] = []
    for label, color_cls, count in cleaned:
        escaped_cls = _escape(color_cls)
        if denom > 0 and count > 0:
            raw_pct = (count / denom) * 100.0
            bar_pct = min(100.0, max(2.0, raw_pct))
            pct_text = f"{raw_pct:.1f}%"
        else:
            bar_pct = 0.0
            pct_text = "0.0%"
        fill_cls = "bar-fill" if color_cls == "c-green" else f"bar-fill {escaped_cls}"
        rows_html.append(
            f'<li class="{row_cls}">'
            f'<span class="hbar-label"><span class="swatch {escaped_cls}"></span>{_escape(label)}</span>'
            f'<span class="bar-track" aria-hidden="true"><span class="{fill_cls}" style="--bar-size: {bar_pct:.1f}%"></span></span>'
            f'<span class="hbar-val">{_fmt_count(count)}<span>{pct_text}</span></span>'
            "</li>"
        )

    aria_attr = f' aria-label="{_escape(aria_label)}"' if aria_label else ""
    return f'{stack_html}<ol class="hbar-list"{aria_attr}>{"".join(rows_html)}</ol>'
