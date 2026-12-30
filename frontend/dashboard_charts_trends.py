from __future__ import annotations

from typing import (
    Any,
    Mapping,
)
from .dashboard_charts_primitives import (
    _escape,
    _fmt_count,
    _fmt_num,
    _nice_axis_max,
    _nonneg_float,
    _nonneg_int,
    _safe_int,
)

def _extract_day_display(date_str: str, fallback_label: str) -> str:
    parts = date_str.split("-")
    if len(parts) == 3 and parts[2].isdigit():
        return f"{int(parts[2])}日"
    return fallback_label or date_str
def render_daily_trend_chart(daily_inbound: list[dict[str, Any]], *, avg: float) -> str:
    """Render the 7-day inbound trend SVG (`viewBox="0 0 360 148"`) and legend."""
    plot_top = 18.0
    plot_bottom = 120.0
    plot_height = plot_bottom - plot_top
    plot_right = 348.0
    avg_val = _nonneg_float(avg)

    rows: list[tuple[str, str, int]] = []
    for item in daily_inbound:
        if not isinstance(item, Mapping):
            continue
        date_str = str(item.get("date", ""))
        label = str(item.get("label", "")) or date_str[-2:]
        count = _nonneg_int(item.get("count", 0))
        rows.append((date_str, label, count))

    if not rows:
        svg = (
            '<svg class="chart-svg" viewBox="0 0 360 148" role="img" aria-label="近7日暂无入站记录">'
            '<line class="svg-grid" x1="28" y1="18" x2="348" y2="18" />'
            '<line class="svg-grid" x1="28" y1="52" x2="348" y2="52" />'
            '<line class="svg-grid" x1="28" y1="86" x2="348" y2="86" />'
            '<line class="svg-axis" x1="28" y1="120" x2="348" y2="120" />'
            '<text class="svg-label" x="22" y="21" text-anchor="end">3</text>'
            '<text class="svg-label" x="22" y="55" text-anchor="end">2</text>'
            '<text class="svg-label" x="22" y="89" text-anchor="end">1</text>'
            '<text class="svg-label" x="22" y="123" text-anchor="end">0</text>'
            '<text class="svg-label" x="188" y="72" text-anchor="middle">暂无记录</text>'
            "</svg>"
        )
        legend = (
            '<div class="chart-legend">'
            '<span class="legend-item"><span class="swatch c-green"></span>每日原始消息</span>'
            '<span class="legend-item"><span class="swatch swatch--line"></span>7日均值 0.0</span>'
            "</div>"
        )
        return f'<figure class="chart-figure">{svg}{legend}</figure>'

    counts = [c for _, _, c in rows]
    max_count = max(counts)
    y_max = _nice_axis_max(max(float(max_count), avg_val), intervals=3)
    tick_values = [y_max, (y_max * 2) // 3, y_max // 3, 0]
    tick_ys = [18.0, 52.0, 86.0, 120.0]

    max_tick_len = max(len(_fmt_count(t)) for t in tick_values)
    plot_left = max(28.0, 8.0 + max_tick_len * 6.0)
    tick_x = plot_left - 6.0

    elements: list[str] = []
    for y in tick_ys[:3]:
        elements.append(
            f'<line class="svg-grid" x1="{_fmt_num(plot_left)}" y1="{_fmt_num(y)}" '
            f'x2="{_fmt_num(plot_right)}" y2="{_fmt_num(y)}" />'
        )
    elements.append(
        f'<line class="svg-axis" x1="{_fmt_num(plot_left)}" y1="{_fmt_num(plot_bottom)}" '
        f'x2="{_fmt_num(plot_right)}" y2="{_fmt_num(plot_bottom)}" />'
    )

    if avg_val > 0 and max_count > 0:
        avg_y = max(plot_top, min(plot_bottom, plot_bottom - (avg_val / y_max) * plot_height))
        elements.append(
            f'<line class="svg-avg" x1="{_fmt_num(plot_left)}" y1="{_fmt_num(avg_y)}" '
            f'x2="{_fmt_num(plot_right)}" y2="{_fmt_num(avg_y)}" />'
        )

    for tick_val, y in zip(tick_values, tick_ys):
        elements.append(
            f'<text class="svg-label" x="{_fmt_num(tick_x)}" y="{_fmt_num(y + 3.0)}" '
            f'text-anchor="end">{_fmt_count(tick_val)}</text>'
        )

    n = len(rows)
    slot_w = (plot_right - plot_left) / n
    bar_w = min(20.0, max(6.0, slot_w * 0.44))
    peak_idx = counts.index(max_count) if max_count > 0 else -1

    points: list[tuple[float, float]] = []
    bars: list[str] = []
    dots: list[str] = []
    val_labels: list[str] = []
    x_labels: list[str] = []

    for idx, (date_str, label, count) in enumerate(rows):
        cx = plot_left + slot_w * (idx + 0.5)
        bar_h = (count / y_max) * plot_height if y_max > 0 else 0.0
        y = plot_bottom - bar_h
        points.append((cx, y))
        is_peak = idx == peak_idx

        if count > 0:
            bar_x = cx - bar_w / 2.0
            if is_peak:
                bars.append(
                    f'<rect class="svg-bar--peak" x="{_fmt_num(bar_x)}" y="{_fmt_num(y)}" '
                    f'width="{_fmt_num(bar_w)}" height="{_fmt_num(bar_h)}" rx="1.5" opacity="0.24" />'
                )
            else:
                bars.append(
                    f'<rect class="svg-bar" x="{_fmt_num(bar_x)}" y="{_fmt_num(y)}" '
                    f'width="{_fmt_num(bar_w)}" height="{_fmt_num(bar_h)}" rx="1.5" />'
                )

        if is_peak:
            dots.append(f'<circle class="svg-dot--peak" cx="{_fmt_num(cx)}" cy="{_fmt_num(y)}" r="3.6" />')
            val_cls = "svg-val svg-val--peak"
            val_y = max(11.0, y - 7.5)
        else:
            dots.append(f'<circle class="svg-dot" cx="{_fmt_num(cx)}" cy="{_fmt_num(y)}" r="2.8" />')
            val_cls = "svg-val"
            val_y = max(11.0, y - 7.0)

        val_labels.append(
            f'<text class="{val_cls}" x="{_fmt_num(cx)}" y="{_fmt_num(val_y)}" '
            f'text-anchor="middle">{_fmt_count(count)}</text>'
        )
        x_labels.append(
            f'<text class="svg-label" x="{_fmt_num(cx)}" y="136" '
            f'text-anchor="middle">{_escape(label)}</text>'
        )

    elements.extend(bars)

    if max_count > 0:
        if len(points) >= 2:
            line_pts = " ".join(f"{_fmt_num(x)},{_fmt_num(y)}" for x, y in points)
            area_pts = (
                f"{line_pts} {_fmt_num(points[-1][0])},{_fmt_num(plot_bottom)} "
                f"{_fmt_num(points[0][0])},{_fmt_num(plot_bottom)}"
            )
            elements.append(f'<polygon class="svg-area" points="{area_pts}" />')
            elements.append(f'<polyline class="svg-line" points="{line_pts}" />')
        elements.extend(dots)
        elements.extend(val_labels)
    else:
        if len(points) >= 2:
            flat_pts = " ".join(f"{_fmt_num(x)},{_fmt_num(plot_bottom)}" for x, _ in points)
            elements.append(f'<polyline class="svg-axis" points="{flat_pts}" />')
        mid_x = (plot_left + plot_right) / 2.0
        elements.append(
            f'<text class="svg-label" x="{_fmt_num(mid_x)}" y="72" text-anchor="middle">暂无记录</text>'
        )

    elements.extend(x_labels)

    aria_parts = [f"{label}{_fmt_count(count)}条" for _, label, count in rows]
    aria_label = f"近{n}日每日入站消息趋势：{'，'.join(aria_parts)}"
    svg = (
        f'<svg class="chart-svg" viewBox="0 0 360 148" role="img" '
        f'aria-label="{_escape(aria_label)}">{"".join(elements)}</svg>'
    )

    legend_items = [
        '<span class="legend-item"><span class="swatch c-green"></span>每日原始消息</span>',
        f'<span class="legend-item"><span class="swatch swatch--line"></span>7日均值 {avg_val:.1f}</span>',
    ]
    if peak_idx >= 0:
        peak_date, peak_label, peak_count = rows[peak_idx]
        peak_day = _extract_day_display(peak_date, peak_label)
        legend_items.append(
            '<span class="legend-item"><span class="swatch c-ink"></span>'
            f'峰值 {_escape(peak_day)} ({_fmt_count(peak_count)})</span>'
        )
    else:
        legend_items.append(
            '<span class="legend-item"><span class="swatch c-muted"></span>暂无入站记录</span>'
        )
    return f'<figure class="chart-figure">{svg}<div class="chart-legend">{"".join(legend_items)}</div></figure>'
def _format_hour_clock(hour_val: int | None, label: str) -> str:
    if hour_val is not None:
        return f"{hour_val:02d}:00"
    stripped = label.strip()
    if ":" in stripped:
        return stripped
    if stripped.isdigit():
        return f"{int(stripped):02d}:00"
    return stripped
def render_hourly_bar_chart(hourly_rows: list[dict[str, Any]]) -> str:
    """Render today's hourly inbound bar chart (`viewBox="0 0 280 148"`) and legend."""
    plot_top = 20.0
    plot_bottom = 120.0
    plot_height = plot_bottom - plot_top
    plot_right = 272.0

    rows: list[tuple[int | None, str, int]] = []
    for item in hourly_rows:
        if not isinstance(item, Mapping):
            continue
        raw_hour = item.get("hour")
        hour_int = _safe_int(raw_hour) if raw_hour is not None else None
        label = str(item.get("label", "")) or (f"{hour_int:02d}" if hour_int is not None else "")
        count = _nonneg_int(item.get("count", 0))
        rows.append((hour_int, label, count))

    if not rows:
        svg = (
            '<svg class="chart-svg" viewBox="0 0 280 148" role="img" aria-label="今日暂无分时入站记录">'
            '<line class="svg-grid" x1="22" y1="20" x2="272" y2="20" />'
            '<line class="svg-grid" x1="22" y1="70" x2="272" y2="70" />'
            '<line class="svg-axis" x1="22" y1="120" x2="272" y2="120" />'
            '<text class="svg-label" x="17" y="23" text-anchor="end">2</text>'
            '<text class="svg-label" x="17" y="73" text-anchor="end">1</text>'
            '<text class="svg-label" x="17" y="123" text-anchor="end">0</text>'
            '<text class="svg-label" x="147" y="74" text-anchor="middle">暂无记录</text>'
            "</svg>"
        )
        legend = '<div class="chart-legend"><span class="legend-item"><span class="swatch c-muted"></span>今日暂无入站记录</span></div>'
        return f'<figure class="chart-figure">{svg}{legend}</figure>'

    counts = [c for _, _, c in rows]
    max_count = max(counts)
    total = sum(counts)
    y_max = _nice_axis_max(float(max_count), intervals=2)
    tick_values = [y_max, y_max // 2, 0]
    tick_ys = [20.0, 70.0, 120.0]

    max_tick_len = max(len(_fmt_count(t)) for t in tick_values)
    plot_left = max(22.0, 7.0 + max_tick_len * 6.0)
    tick_x = plot_left - 5.0

    elements: list[str] = [
        f'<line class="svg-grid" x1="{_fmt_num(plot_left)}" y1="20" x2="{_fmt_num(plot_right)}" y2="20" />',
        f'<line class="svg-grid" x1="{_fmt_num(plot_left)}" y1="70" x2="{_fmt_num(plot_right)}" y2="70" />',
        f'<line class="svg-axis" x1="{_fmt_num(plot_left)}" y1="120" x2="{_fmt_num(plot_right)}" y2="120" />',
    ]
    for tick_val, y in zip(tick_values, tick_ys):
        elements.append(
            f'<text class="svg-label" x="{_fmt_num(tick_x)}" y="{_fmt_num(y + 3.0)}" '
            f'text-anchor="end">{_fmt_count(tick_val)}</text>'
        )

    n = len(rows)
    slot_w = (plot_right - plot_left) / n
    bar_w = min(16.0, max(4.0, slot_w * 0.62))
    skip_x_labels = n > 14
    peak_idx = counts.index(max_count) if max_count > 0 else -1

    bars: list[str] = []
    val_labels: list[str] = []
    x_labels: list[str] = []

    for idx, (_, label, count) in enumerate(rows):
        cx = plot_left + slot_w * (idx + 0.5)
        if count > 0 and max_count > 0:
            bar_h = max(2.0, (count / y_max) * plot_height)
            y = plot_bottom - bar_h
            bar_x = cx - bar_w / 2.0
            is_peak = idx == peak_idx
            if is_peak:
                bars.append(
                    f'<rect class="svg-bar--peak" x="{_fmt_num(bar_x)}" y="{_fmt_num(y)}" '
                    f'width="{_fmt_num(bar_w)}" height="{_fmt_num(bar_h)}" rx="1.5" />'
                )
            else:
                opacity = 0.48 + 0.42 * (count / max_count)
                bars.append(
                    f'<rect class="svg-bar--solid" x="{_fmt_num(bar_x)}" y="{_fmt_num(y)}" '
                    f'width="{_fmt_num(bar_w)}" height="{_fmt_num(bar_h)}" rx="1.5" opacity="{opacity:.2f}" />'
                )
            if not skip_x_labels or is_peak or idx % 2 == 0:
                val_cls = "svg-val svg-val--peak" if is_peak else "svg-val"
                val_y = max(12.0, y - 5.5)
                val_labels.append(
                    f'<text class="{val_cls}" x="{_fmt_num(cx)}" y="{_fmt_num(val_y)}" '
                    f'text-anchor="middle">{_fmt_count(count)}</text>'
                )

        if not skip_x_labels or idx % 2 == 0:
            x_labels.append(
                f'<text class="svg-label" x="{_fmt_num(cx)}" y="136" '
                f'text-anchor="middle">{_escape(label)}</text>'
            )

    elements.extend(bars)
    elements.extend(val_labels)
    if max_count == 0:
        mid_x = (plot_left + plot_right) / 2.0
        elements.append(
            f'<text class="svg-label" x="{_fmt_num(mid_x)}" y="74" text-anchor="middle">暂无记录</text>'
        )
    elements.extend(x_labels)

    aria_parts = [f"{label}时{_fmt_count(count)}条" for _, label, count in rows]
    aria_label = f"今日分时入站条数：{'，'.join(aria_parts)}"
    svg = (
        f'<svg class="chart-svg" viewBox="0 0 280 148" role="img" '
        f'aria-label="{_escape(aria_label)}">{"".join(elements)}</svg>'
    )

    legend_items: list[str] = []
    if peak_idx >= 0:
        peak_h, peak_l, peak_c = rows[peak_idx]
        legend_items.append(
            '<span class="legend-item"><span class="swatch c-ink"></span>'
            f'高峰 {_escape(_format_hour_clock(peak_h, peak_l))} ({_fmt_count(peak_c)})</span>'
        )
        other_nonzero = [
            (idx, h_val, lbl, cnt)
            for idx, (h_val, lbl, cnt) in enumerate(rows)
            if idx != peak_idx and cnt > 0
        ]
        if other_nonzero:
            _, sec_h, sec_l, sec_c = max(other_nonzero, key=lambda item: item[3])
            legend_items.append(
                '<span class="legend-item"><span class="swatch c-green"></span>'
                f'次峰 {_escape(_format_hour_clock(sec_h, sec_l))} ({_fmt_count(sec_c)})</span>'
            )
        else:
            legend_items.append(
                f'<span class="legend-item"><span class="swatch c-green"></span>今日共 {_fmt_count(total)} 条</span>'
            )
    else:
        legend_items.append(
            '<span class="legend-item"><span class="swatch c-muted"></span>今日暂无入站记录</span>'
        )
    return f'<figure class="chart-figure">{svg}<div class="chart-legend">{"".join(legend_items)}</div></figure>'
def render_grouped_pace_chart(
    hourly_pace: list[dict[str, Any]],
    *,
    total_created: int,
    total_closed: int,
) -> str:
    """Render the librarian '今日入队 vs 已结' grouped bar chart (`viewBox="0 0 420 104"`)."""
    plot_top = 14.0
    plot_bottom = 80.0
    plot_height = plot_bottom - plot_top
    plot_right = 408.0
    tot_created = _nonneg_int(total_created)
    tot_closed = _nonneg_int(total_closed)

    rows: list[tuple[int | None, str, int, int]] = []
    for item in hourly_pace:
        if not isinstance(item, Mapping):
            continue
        raw_hour = item.get("hour")
        hour_int = _safe_int(raw_hour) if raw_hour is not None else None
        label = str(item.get("label", "")) or (f"{hour_int:02d}:00" if hour_int is not None else "")
        created = _nonneg_int(item.get("created", 0))
        closed = _nonneg_int(item.get("closed", 0))
        rows.append((hour_int, label, created, closed))

    if not rows:
        svg = (
            '<svg class="chart-svg" viewBox="0 0 420 104" role="img" aria-label="今日暂无入队与已结记录">'
            '<line class="svg-grid" x1="24" y1="14" x2="408" y2="14" />'
            '<line class="svg-grid" x1="24" y1="47" x2="408" y2="47" />'
            '<line class="svg-axis" x1="24" y1="80" x2="408" y2="80" />'
            '<text class="svg-label" x="18" y="17" text-anchor="end">2</text>'
            '<text class="svg-label" x="18" y="50" text-anchor="end">1</text>'
            '<text class="svg-label" x="18" y="83" text-anchor="end">0</text>'
            '<text class="svg-label" x="216" y="51" text-anchor="middle">暂无记录</text>'
            "</svg>"
        )
        legend = (
            '<div class="chart-legend">'
            f'<span class="legend-item"><span class="swatch c-muted"></span>入队 {_fmt_count(tot_created)}</span>'
            f'<span class="legend-item"><span class="swatch c-green"></span>已结 {_fmt_count(tot_closed)}</span>'
            "</div>"
        )
        return f'<figure class="chart-figure">{svg}{legend}</figure>'

    max_val = max(max(c, d) for _, _, c, d in rows)
    y_max = _nice_axis_max(float(max_val), intervals=2)
    tick_values = [y_max, y_max // 2, 0]
    tick_ys = [14.0, 47.0, 80.0]

    max_tick_len = max(len(_fmt_count(t)) for t in tick_values)
    plot_left = max(24.0, 8.0 + max_tick_len * 6.0)
    tick_x = plot_left - 6.0

    elements: list[str] = [
        f'<line class="svg-grid" x1="{_fmt_num(plot_left)}" y1="14" x2="{_fmt_num(plot_right)}" y2="14" />',
        f'<line class="svg-grid" x1="{_fmt_num(plot_left)}" y1="47" x2="{_fmt_num(plot_right)}" y2="47" />',
        f'<line class="svg-axis" x1="{_fmt_num(plot_left)}" y1="80" x2="{_fmt_num(plot_right)}" y2="80" />',
    ]
    for tick_val, y in zip(tick_values, tick_ys):
        elements.append(
            f'<text class="svg-label" x="{_fmt_num(tick_x)}" y="{_fmt_num(y + 3.0)}" '
            f'text-anchor="end">{_fmt_count(tick_val)}</text>'
        )

    n = len(rows)
    slot_w = (plot_right - plot_left) / n
    group_gap = 2.0 if slot_w >= 20.0 else 1.0
    bar_w = min(13.0, max(2.5, (slot_w * 0.62 - group_gap) / 2.0))
    skip_x_labels = n > 12

    bars: list[str] = []
    x_labels: list[str] = []
    for idx, (_, label, created, closed) in enumerate(rows):
        cx = plot_left + slot_w * (idx + 0.5)
        left_x = cx - group_gap / 2.0 - bar_w
        right_x = cx + group_gap / 2.0

        if created > 0 and y_max > 0:
            c_h = max(2.0, (created / y_max) * plot_height)
            bars.append(
                f'<rect class="svg-bar--secondary" x="{_fmt_num(left_x)}" y="{_fmt_num(plot_bottom - c_h)}" '
                f'width="{_fmt_num(bar_w)}" height="{_fmt_num(c_h)}" rx="1.5" />'
            )
        if closed > 0 and y_max > 0:
            d_h = max(2.0, (closed / y_max) * plot_height)
            bars.append(
                f'<rect class="svg-bar--solid" x="{_fmt_num(right_x)}" y="{_fmt_num(plot_bottom - d_h)}" '
                f'width="{_fmt_num(bar_w)}" height="{_fmt_num(d_h)}" rx="1.5" />'
            )

        if not skip_x_labels or idx % 2 == 0:
            x_labels.append(
                f'<text class="svg-label" x="{_fmt_num(cx)}" y="96" '
                f'text-anchor="middle">{_escape(label)}</text>'
            )

    elements.extend(bars)
    if max_val == 0:
        mid_x = (plot_left + plot_right) / 2.0
        elements.append(
            f'<text class="svg-label" x="{_fmt_num(mid_x)}" y="51" text-anchor="middle">暂无记录</text>'
        )
    elements.extend(x_labels)

    first_lbl = rows[0][1]
    last_lbl = rows[-1][1]
    aria_label = (
        f"{first_lbl}至{last_lbl}每小时入队与已结数量对比，"
        f"累计入队{_fmt_count(tot_created)}项，已结{_fmt_count(tot_closed)}项"
    )
    svg = (
        f'<svg class="chart-svg" viewBox="0 0 420 104" role="img" '
        f'aria-label="{_escape(aria_label)}">{"".join(elements)}</svg>'
    )

    legend_items = [
        f'<span class="legend-item"><span class="swatch c-muted"></span>入队 {_fmt_count(tot_created)}</span>',
        f'<span class="legend-item"><span class="swatch c-green"></span>已结 {_fmt_count(tot_closed)}</span>',
    ]
    max_created = max(c for _, _, c, _ in rows)
    if max_created > 0:
        peak_rows = [(h_val, lbl) for h_val, lbl, c, _ in rows if c == max_created]
        if len(peak_rows) >= 2 and all(h is not None for h, _ in peak_rows):
            hours = [h for h, _ in peak_rows if h is not None]
            peak_text = f"{min(hours):02d}–{max(hours):02d}h 为入队高峰"
        else:
            h_val, lbl = peak_rows[0]
            peak_text = f"{_format_hour_clock(h_val, lbl)} 为入队高峰"
        legend_items.append(
            f'<span class="legend-item"><span class="swatch c-ochre"></span>{_escape(peak_text)}</span>'
        )
    return f'<figure class="chart-figure">{svg}<div class="chart-legend">{"".join(legend_items)}</div></figure>'
