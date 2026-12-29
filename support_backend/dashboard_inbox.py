"""Librarian inbox rendering (compact list with optional 48h direct reply)."""

from __future__ import annotations

from .dashboard_inbox_common import (
    WECHAT_UNSUPPORTED_FRIENDLY_TEXT,
    _IMAGE_PLACEHOLDER_TEXTS,
    PAGE_SIZE,
    MIN_PAGE_SIZE,
    MAX_PAGE_SIZE,
    PAGE_SIZE_PRESETS,
    _SHANGHAI,
    normalize_page_size,
    _VALID_VIEWS,
    _NON_TEXT_TYPES,
    _UNSENT_LABELS,
    _AUTO_REPLY_KIND_LABELS,
    _HANDOFF_TRIGGER_KINDS,
    _safe_int,
    _normalize_link_meta,
    _normalize_attachment,
    render_link_card_html,
    render_attachment_html,
    _IMAGE_PICK_ICON_SVG,
    render_reply_media_bar_html,
    render_reply_composer_html,
    _format_remaining_short,
    _format_reply_hm,
    _format_operator_identity_label,
    _CASE_KIND_LABELS,
    _CASE_STATUS_LABELS,
    _format_utc8_pair,
    _case_badge,
)
from .dashboard_inbox_history import (
    format_inbox_history_payload,
)
from .dashboard_inbox_rows import (
    format_utc8_short,
    _inbox_paging_href,
    _render_inbox_filter_toggle,
    _row_auto_reply_info,
    _render_inbox_state,
    _inbox_form_state_inputs,
    _row_has_staff_reply,
    _render_auto_replies,
    _render_staff_replies,
    _inbox_operation,
    _row_actions,
    _history_reply_trigger,
)
from .dashboard_inbox_operations import (
    _EMERGENCY_CONFIRM_CHECKBOX,
    _emergency_ignore_preview,
    _emergency_ignore_confirmation,
    _render_inbox_ignore_control,
    _render_inbox_staff_control,
    _department_transfer_fields,
    _is_inbox_text_eligible,
    _render_inbox_message,
    _render_inbox_message_time,
    _render_session_cases,
    _render_session_state,
    _batch_seqs,
    _render_inbox_session,
)
from .dashboard_inbox_page import (
    render_inbox,
)

