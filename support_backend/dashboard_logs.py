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
    _LOG_EXPORT_MEDIA_TYPES,
    _CSV_FORMULA_PREFIXES,
    _EXPORT_CSV_FIELDNAMES,
    _SAFE_FILENAME_TOKEN_RE,
    LOG_WINDOW_OPTIONS,
    LOG_WINDOW_SECONDS,
    VALID_LOG_WINDOWS,
    _LEVEL_BADGE_TEXT,
    _LEVEL_BADGE_CLASS,
    _KPI_SPECS,
    _TAB_SPECS,
    _escape,
)
from .dashboard_logs_script import (
    LOGS_SCRIPT,
)
from .dashboard_logs_styles import (
    LOGS_EXTRA_CSS,
)
from .dashboard_logs_exports import (
    _safe_int,
    _safe_float,
    _format_utc8_ms,
    _extract_item_mapping,
    serialize_log_item,
    _sanitize_csv_cell,
    _safe_filename_token,
    build_log_export_filename,
    _collapse_txt_field,
    format_logs_export,
    _build_logs_url,
    _normalize_counts,
)
from .dashboard_logs_controls import (
    _render_kpi_strip,
    _render_level_tabs,
    _render_trace_banner,
    _format_retention_duration,
    _render_controls_panel,
)
from .dashboard_logs_entries import (
    _render_log_entry,
    _render_pagination,
    render_admin_logs_page,
)

