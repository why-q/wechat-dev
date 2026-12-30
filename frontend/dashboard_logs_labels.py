from support_backend.shared import escape_html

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
