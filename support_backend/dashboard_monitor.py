"""Admin Service & API Monitor Reading Room SSR renderer, inline SVG charts, CSS, and JS.

Pure server-rendered HTML with strict escaping, CSS custom properties only (Day/Night/System
theme compatible), zero inline event handlers, and a compact SHA-256 CSP-hashable progressive
enhancement script.
"""

from __future__ import annotations

from .dashboard_monitor_common import (
    UTC_PLUS_8,
    PROBE_ACTION_PATH,
    _STATUS_LABELS,
    _STATUS_BADGE_CLASSES,
    _OVERALL_HEADINGS,
    _MODE_LABELS,
    _GROUP_META,
)
from .dashboard_monitor_script import (
    MONITOR_SCRIPT,
)
from .dashboard_monitor_styles import (
    MONITOR_EXTRA_CSS,
)
from .dashboard_monitor_metrics import (
    _escape,
    _safe_float,
    _safe_int,
    _fmt_num,
    _normalize_status,
    _normalize_mode,
    _format_mode_label,
    _format_latency,
    _format_utc8,
    _format_poll_cadence,
    _format_detail_value,
    _render_status_badge,
    render_latency_sparkline_svg,
)
from .dashboard_monitor_probes import (
    render_heartbeat_strip,
    _render_probe_form,
    _render_notice,
)
from .dashboard_monitor_page import (
    _render_hero,
    _render_kpi_strip,
    _render_service_diagnostics,
    _render_service_card,
    _render_service_groups,
    _merge_recent_log_rows,
    _render_recent_logs_panel,
    render_admin_monitor_page,
)

