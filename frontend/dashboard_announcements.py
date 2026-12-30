"""Server-rendered Bulletin Board (公告板) HTML components, librarian reminder trigger, and modal script."""

from __future__ import annotations

from .dashboard_announcements_common import (
    ANNOUNCEMENT_TITLE_MAX_LEN,
    ANNOUNCEMENT_CONTENT_MAX_LEN,
    VALID_ANNOUNCEMENT_FILTERS,
    ANNOUNCEMENT_RESULT_NOTICES,
    render_librarian_announcement_trigger,
)
from .dashboard_announcements_script import (
    ANNOUNCEMENT_MODAL_SCRIPT,
    ANNOUNCEMENT_MODAL_SCRIPT_SHA256,
)
from .dashboard_announcements_views import (
    render_announcements_page,
)

