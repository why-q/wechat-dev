"""Librarian inbox rendering (compact list with optional 48h direct reply)."""

from __future__ import annotations

from .dashboard_inbox_common import (
    WECHAT_UNSUPPORTED_FRIENDLY_TEXT,
    PAGE_SIZE,
    MIN_PAGE_SIZE,
    MAX_PAGE_SIZE,
    PAGE_SIZE_PRESETS,
    normalize_page_size,
    render_link_card_html,
    render_attachment_html,
    render_reply_media_bar_html,
    render_reply_composer_html,
    _format_operator_identity_label,
)
from .dashboard_inbox_history import (
    format_inbox_history_payload,
)
from .dashboard_inbox_rows import (
    format_utc8_short,
    _inbox_operation,
    _row_actions,
    _history_reply_trigger,
)
from .dashboard_inbox_operations import (
    _emergency_ignore_confirmation,
    _department_transfer_fields,
)
from .dashboard_inbox_page import (
    render_inbox,
)

