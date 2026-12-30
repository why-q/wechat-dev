"""Admin Runtime System Logs Reading Room SSR renderer, CSS, and JS.

Pure server-rendered HTML with strict escaping, CSS custom properties only (Light/Dark/System
theme compatible), zero inline event handlers, and a compact SHA-256 CSP-hashable progressive
enhancement script using safe DOM APIs only (never innerHTML).
"""

from __future__ import annotations

from .dashboard_logs_script import (
    LOGS_SCRIPT,
)
from .dashboard_logs_styles import (
    LOGS_EXTRA_CSS,
)
from .dashboard_logs_entries import (
    render_admin_logs_page,
)

