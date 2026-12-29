from __future__ import annotations

"""Server-rendered HTML & scoped CSS for unified Templates & Learned Lexicon UI."""

from .dashboard_learned_common import (
    _icon,
    _EDIT_ICON,
    _action_row,
    _STATUS_META,
    _SOURCE_LABELS,
    LEARNED_RESULT_NOTICES,
)
from .dashboard_learned_styles import (
    LEARNED_EXTRA_CSS,
)
from .dashboard_learned_rows import (
    _format_confidence,
    _render_target_options,
    _render_status_options,
    _render_rule_row,
    _render_template_row,
)
from .dashboard_learned_page import (
    render_learned_rules_page,
)

