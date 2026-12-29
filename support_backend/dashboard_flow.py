"""Standalone live airport-style message routing flight-map page for /dashboard/flow.

Pure server-rendered HTML + inline SVG airspace topology with strict escaping,
Reading Room CSS custom properties (Light/Dark/System theme compatible),
zero inline event handlers, zero cross-tab navigation jumps, rich in-place
message details, live speed regulation, and a compact SHA-256 CSP-hashable
progressive enhancement script using safe DOM APIs only (never innerHTML).
"""

from __future__ import annotations

from .dashboard_flow_common import (
    FLOW_PAGE_PATH,
    FLOW_FEED_PATH,
    SPEED_OPTIONS,
    FLOW_SECTORS,
    FLOW_HUBS,
    FLOW_GATES,
    FLOW_HUB_BY_ID,
    FLOW_GATE_BY_ID,
    FLOW_NODE_LABEL_BY_ID,
    FLOW_EDGES,
    FLOW_EDGE_BY_ID,
    _STAGE_SPECS,
)
from .dashboard_flow_data import (
    resolve_flight_plan,
    compute_corridor_counts,
    build_flow_feed_payload,
)
from .dashboard_flow_views import (
    render_flow_radar_panel,
)
from .dashboard_flow_styles import (
    FLOW_EXTRA_CSS,
)
from .dashboard_flow_script import (
    FLOW_SCRIPT,
    FLOW_SCRIPT_SHA256,
)

