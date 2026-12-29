"""Admin Runtime System Logs Reading Room SSR renderer, JSON serializer, CSS, and JS.

Pure server-rendered HTML with strict escaping, CSS custom properties only (Light/Dark/System
theme compatible), zero inline event handlers, and a compact SHA-256 CSP-hashable progressive
enhancement script using safe DOM APIs only (never innerHTML).
"""

from __future__ import annotations

from .dashboard_logs_common import (
    UTC_PLUS_8,
    LOGS_BASE_PATH,
    LOGS_FEED_PATH,
    LOGS_EXPORT_PATH,
    LOGS_PURGE_PATH,
    VALID_LOG_PAGE_SIZES,
    VALID_LOG_EXPORT_FORMATS,
    DEFAULT_LOG_EXPORT_LIMIT,
    LOG_WINDOW_OPTIONS,
    LOG_WINDOW_SECONDS,
    VALID_LOG_WINDOWS,
)
from .dashboard_logs_script import (
    LOGS_SCRIPT,
)
from .dashboard_logs_styles import (
    LOGS_EXTRA_CSS,
)
from .dashboard_logs_exports import (
    serialize_log_item,
    build_log_export_filename,
    format_logs_export,
)

from .dashboard_logs_entries import (
    render_admin_logs_page,
)

