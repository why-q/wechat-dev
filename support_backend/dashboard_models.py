from __future__ import annotations

"""Step 7 M3a: Pure server-rendered Admin Model & Fallback Configuration page.

Renders the `/dashboard/admin/models` `<main>` fragment using Reading Room OKLCH
tokens from `dashboard.css`, strict HTML escaping on every untrusted field,
zero inline JS event handlers, zero plaintext API key disclosure, and responsive
layout down to 375px mobile without horizontal overflow.
"""

from .dashboard_models_common import (
    MODELS_BASE_PATH,
    CUSTOM_PROVIDER_SENTINEL,
    _icon,
    _EDIT_ICON,
    _PROBE_ICON,
    _DELETE_ICON,
    _PROTOCOL_LABELS,
    _PROTOCOL_OPTIONS,
    _CAPABILITY_OPTIONS,
    _REASONING_EFFORT_OPTIONS,
    _REASONING_STYLE_OPTIONS,
    _REASONING_STYLE_SHORT,
)
from .dashboard_models_styles import (
    MODELS_EXTRA_CSS,
)
from .dashboard_models_controls import (
    _esc,
    _encode_query_value,
    _render_notice,
    _protocol_label,
    _protocol_badge,
    _capability_badge,
    _effort_badge,
    _format_number,
    _render_page_header,
    _render_probe_result_card,
    _render_slot_select,
    _render_slots_section,
)
from .dashboard_models_models import (
    _render_model_editor,
    _entry_actions,
    _render_models_section,
)
from .dashboard_models_providers import (
    _render_provider_editor,
    _render_providers_section,
    render_models_config_page,
)

