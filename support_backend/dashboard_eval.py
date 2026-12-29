"""Server-rendered HTML workbench for Step 6 Evaluation.

Pure Python string rendering with strict ``html.escape(..., quote=True)`` on all
untrusted data, zero inline event handlers (strict CSP compatible), accessible
semantic HTML5, and full reuse of ``docs/dashboard-demo/dashboard.css`` tokens.
"""

from __future__ import annotations

from .dashboard_eval_constants import (
    _VALID_TABS,
    _VALID_STATUS_FILTERS,
    _LAYER_LABELS,
    _SPLIT_LABELS,
    _CATEGORY_LABELS,
    _CATEGORY_ORDER,
    _ACTION_LABELS,
    _ACTION_ORDER,
    _ABSTAIN_REASON_LABELS,
    _CASE_ID_PREFIX_RE,
    _MSG_TYPE_LABELS,
)
from .dashboard_eval_styles import (
    EVAL_EXTRA_CSS,
)
from .dashboard_eval_reports import (
    _esc,
    _url_q,
    _safe_float,
    _safe_int,
    _fmt_ms,
    _is_safe_http_url,
    _render_notice,
    _normalize_str_list,
    _percentile,
    _extract_report_rows,
    _summarize_report,
)
from .dashboard_eval_kpis import (
    _gate_badge_html,
    _status_badge_html,
    _render_kpi_strip,
)
from .dashboard_eval_runs import (
    _render_runs_tab,
)
from .dashboard_eval_cases import (
    _format_prefill_must_include,
    _format_prefill_csv,
    _case_icon,
    _render_cases_tab,
)
from .dashboard_eval_sandbox import (
    _render_sandbox_tab,
    _render_candidates_tab,
)
from .dashboard_eval_page import (
    render_eval_workbench,
)

