"""Step 7 M3a: Pure server-rendered Admin Model & Fallback Configuration page.

Renders the `/dashboard/admin/models` `<main>` fragment using Reading Room OKLCH
tokens from `dashboard.css`, strict HTML escaping on every untrusted field,
zero inline JS event handlers, zero plaintext API key disclosure, and responsive
layout down to 375px mobile without horizontal overflow.
"""

from __future__ import annotations

from .dashboard_models_common import (
    MODELS_BASE_PATH,
    CUSTOM_PROVIDER_SENTINEL,
)
from .dashboard_models_styles import (
    MODELS_EXTRA_CSS,
)
from .dashboard_models_controls import (
    _render_probe_result_card,
)

from .dashboard_models_providers import (
    render_models_config_page,
)

