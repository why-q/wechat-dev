"""Server-rendered Bulletin Board (公告板) HTML components, librarian reminder trigger, and modal script."""

from __future__ import annotations

from .dashboard_announcements_common import (
    ANNOUNCEMENT_TITLE_MAX_LEN,
    ANNOUNCEMENT_CONTENT_MAX_LEN,
    VALID_ANNOUNCEMENT_FILTERS,
    ANNOUNCEMENT_RESULT_NOTICES,
    _PIN_ICON_PATHS,
    _icon,
    _PIN_ICON_SVG,
    _UNPIN_ICON,
    _EDIT_ICON,
    _DELETE_ICON,
    _ANNOUNCEMENT_ICON_SVG,
    _int,
    _safe_announcement_id,
    _sender_name,
    _send_count,
    _published_at,
    render_librarian_announcement_trigger,
)
from .dashboard_announcements_script import (
    ANNOUNCEMENT_MODAL_SCRIPT,
    ANNOUNCEMENT_MODAL_SCRIPT_SHA256,
)
from .dashboard_announcements_views import (
    _render_filter_tabs,
    _render_composer_panel,
    _render_admin_actions,
    _render_announcement_item,
    render_announcements_page,
)

