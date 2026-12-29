"""Admin Service & API Monitor Reading Room SSR renderer, inline SVG charts, CSS, and JS.

Pure server-rendered HTML with strict escaping, CSS custom properties only (Day/Night/System
theme compatible), zero inline event handlers, and a compact SHA-256 CSP-hashable progressive
enhancement script.
"""

from __future__ import annotations

from .dashboard_monitor_common import (
    UTC_PLUS_8,
    PROBE_ACTION_PATH,
)
from .dashboard_monitor_script import (
    MONITOR_SCRIPT,
)
from .dashboard_monitor_styles import (
    MONITOR_EXTRA_CSS,
)
from .dashboard_monitor_metrics import (
    render_latency_sparkline_svg,
)
from .dashboard_monitor_probes import (
    render_heartbeat_strip,
)
from .dashboard_monitor_page import (
    render_admin_monitor_page,
)

