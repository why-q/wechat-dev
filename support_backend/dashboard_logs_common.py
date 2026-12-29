from __future__ import annotations

from datetime import (
    timedelta,
    timezone,
)
import re
from .shared import escape_html

UTC_PLUS_8 = timezone(timedelta(hours=8))
LOGS_BASE_PATH = "/dashboard/admin/logs"
LOGS_FEED_PATH = "/dashboard/admin/logs/feed"
LOGS_EXPORT_PATH = "/dashboard/admin/logs/export"
LOGS_PURGE_PATH = "/dashboard/admin/logs/purge"
VALID_LOG_PAGE_SIZES: tuple[int, ...] = (50, 100, 200)
VALID_LOG_EXPORT_FORMATS: tuple[str, ...] = ("jsonl", "csv", "txt")
DEFAULT_LOG_EXPORT_LIMIT = 10_000
_LOG_EXPORT_MEDIA_TYPES: dict[str, str] = {
    "jsonl": "application/x-ndjson; charset=utf-8",
    "csv": "text/csv; charset=utf-8",
    "txt": "text/plain; charset=utf-8",
}
_CSV_FORMULA_PREFIXES: tuple[str, ...] = ("=", "+", "-", "@", "\t", "\r", "\n")
_EXPORT_CSV_FIELDNAMES: tuple[str, ...] = (
    "log_id",
    "time_utc8",
    "created_at_utc",
    "level",
    "component",
    "component_label",
    "flow_stage",
    "event",
    "summary",
    "duration_ms",
    "seq",
    "batch_id",
    "case_id",
    "reply_id",
    "trace_id",
    "detail_json",
)
_SAFE_FILENAME_TOKEN_RE = re.compile(r"[^a-zA-Z0-9_-]+")
LOG_WINDOW_OPTIONS: tuple[tuple[str, str, float | None], ...] = (
    ("all", "全部保留", None),
    ("1h", "近 1 小时", 3600.0),
    ("6h", "近 6 小时", 6 * 3600.0),
    ("24h", "近 24 小时", 24 * 3600.0),
    ("7d", "近 7 天", 7 * 24 * 3600.0),
)
LOG_WINDOW_SECONDS: dict[str, float | None] = {
    key: seconds for key, _, seconds in LOG_WINDOW_OPTIONS
}
VALID_LOG_WINDOWS: frozenset[str] = frozenset(LOG_WINDOW_SECONDS.keys())
_LEVEL_BADGE_TEXT: dict[str, str] = {
    "debug": "DEBUG",
    "info": "INFO",
    "warning": "WARN",
    "error": "ERROR",
}
_LEVEL_BADGE_CLASS: dict[str, str] = {
    "debug": "badge muted log-level-badge",
    "info": "badge log-badge-info log-level-badge",
    "warning": "badge ochre log-level-badge",
    "error": "badge urgent log-level-badge",
}
_KPI_SPECS: tuple[tuple[str, str, str], ...] = (
    ("", "all", "全部日志"),
    ("info", "info", "INFO · 重要信息流"),
    ("debug", "debug", "DEBUG · 详细信息"),
    ("warning", "warning", "WARNING · 警告"),
    ("error", "error", "ERROR · 严重错误"),
)
_TAB_SPECS: tuple[tuple[str, str, str], ...] = (
    ("", "all", "全部"),
    ("info", "info", "INFO 信息流"),
    ("debug", "debug", "DEBUG 详情"),
    ("warning", "warning", "WARNING 警告"),
    ("error", "error", "ERROR 严重错误"),
)
_escape = escape_html
