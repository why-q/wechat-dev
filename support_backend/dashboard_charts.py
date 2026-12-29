"""Pure inline SVG charts and admin overview renderers for the live dashboard.

Zero JavaScript, zero external dependencies, strict HTML/SVG escaping, and
complete zero/empty/extreme-value safety. Reuses the exact CSS classes from
``docs/dashboard-demo/dashboard.css``.
"""

from __future__ import annotations

from .dashboard_charts_primitives import (
    render_sparkline,
    render_micro_bar,
    render_donut,
    render_stack_hbar_list,
)
from .dashboard_charts_trends import (
    render_daily_trend_chart,
    render_hourly_bar_chart,
    render_grouped_pace_chart,
)
from .dashboard_charts_admin import (
    render_triage_audit_panel,
    render_admin_overview,
)

