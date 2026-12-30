from __future__ import annotations

from collections.abc import (
    Mapping,
    Sequence,
)
from typing import Any
from .dashboard_controls import render_notice_html
from .dashboard_monitor_common import (
    PROBE_ACTION_PATH,
    _STATUS_LABELS,
)
from .dashboard_monitor_metrics import (
    _escape,
    _format_latency,
    _format_mode_label,
    _format_utc8,
    _normalize_status,
    _safe_int,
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
        f'<button type="submit" class="{_escape(btn_class)}" data-probe-label="{_escape(label)}"'
        f'{title_attr}>{_escape(label)}</button>'
        "</form>"
    )
_render_notice = render_notice_html
