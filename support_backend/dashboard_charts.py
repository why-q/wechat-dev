from __future__ import annotations

"""Pure inline SVG charts and admin overview renderers for the live dashboard.

Zero JavaScript, zero external dependencies, strict HTML/SVG escaping, and
complete zero/empty/extreme-value safety. Reuses the exact CSS classes from
``docs/dashboard-demo/dashboard.css``.
"""

from .dashboard_charts_primitives import (
    _SAFE_BADGE_CLASSES,
    _ALERT_KIND_DEFAULTS,
    _REPLY_OUTCOMES,
    _escape,
    _safe_float,
    _safe_int,
    _nonneg_int,
    _nonneg_float,
    _fmt_count,
    _fmt_pct,
    _fmt_num,
    _nice_axis_max,
    _proportional_widths,
    _render_stack_bar_html,
    render_sparkline,
    render_micro_bar,
    render_donut,
    render_stack_hbar_list,
)
from .dashboard_charts_trends import (
    _extract_day_display,
    render_daily_trend_chart,
    _format_hour_clock,
    render_hourly_bar_chart,
    render_grouped_pace_chart,
)
from .dashboard_charts_admin import (
    _dict,
    _list,
    _extract_hm,
    _render_alert_rows,
    _TRIAGE_FEEDBACK_OPTIONS,
    _TRIAGE_FEEDBACK_LABELS,
    _DECISION_ROUTE_LABELS,
    _localize_stage,
    _triage_icon,
    render_triage_audit_panel,
    render_admin_overview,
)

