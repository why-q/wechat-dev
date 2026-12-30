"""Server-rendered HTML workbench for Step 6 Evaluation.

Pure Python string rendering with strict ``html.escape(..., quote=True)`` on all
untrusted data, zero inline event handlers (strict CSP compatible), accessible
semantic HTML5, and full reuse of ``frontend/styles/dashboard.css`` tokens.
"""

from __future__ import annotations


from .dashboard_eval_styles import (
    EVAL_EXTRA_CSS,
)





from .dashboard_eval_page import (
    render_eval_workbench,
)

