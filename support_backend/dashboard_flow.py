"""Standalone live airport-style message routing flight-map page for /dashboard/flow.

Pure server-rendered HTML + inline SVG airspace topology with strict escaping,
Reading Room CSS custom properties (Light/Dark/System theme compatible),
zero inline event handlers, zero cross-tab navigation jumps, rich in-place
message details, live speed regulation, and a compact SHA-256 CSP-hashable
progressive enhancement script using safe DOM APIs only (never innerHTML).
"""

from __future__ import annotations

from .dashboard_flow_common import (
    _escape,
    FLOW_PAGE_PATH,
    FLOW_FEED_PATH,
    SPEED_OPTIONS,
    _SVG_W,
    _SVG_H,
    FLOW_SECTORS,
    FLOW_HUBS,
    FLOW_GATES,
    FLOW_HUB_BY_ID,
    FLOW_GATE_BY_ID,
    FLOW_NODE_LABEL_BY_ID,
    FLOW_EDGES,
    FLOW_EDGE_BY_ID,
    _STAGE_SPECS,
    _GRAY_ENROLL_REDACTED_TEXT,
    _UNSUPPORTED_PLACEHOLDER_FRIENDLY_TEXT,
    _NON_TEXT_MSG_TYPE_LABELS,
    _FILTER_LABELS,
    _FILTER_REASON_ZH,
    _DECISION_ROUTE_ZH,
    _OUTBOUND_STATUS_ZH,
    _CASE_KIND_ZH,
    _CASE_STATUS_ZH,
)
from .dashboard_flow_data import (
    resolve_flight_plan,
    compute_corridor_counts,
    build_flow_feed_payload,
)
from .dashboard_flow_views import (
    _edge_stroke_width,
    _render_airspace_svg,
    _render_detail_inspector_html,
    _render_flight_strip_rows,
    render_flow_radar_panel,
)
from .dashboard_flow_styles import (
    FLOW_EXTRA_CSS,
)
from .dashboard_flow_script import (
    FLOW_SCRIPT,
    FLOW_SCRIPT_SHA256,
)

