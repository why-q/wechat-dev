"""Server-rendered Staff Feedback (馆员问题反馈 / 馆员反馈) HTML components and client script."""

from __future__ import annotations

from .dashboard_staff_feedback_common import (
    STAFF_FEEDBACK_TITLE_MAX_LEN,
    STAFF_FEEDBACK_CONTENT_MAX_LEN,
    STAFF_FEEDBACK_CONTEXT_MAX_LEN,
    STAFF_FEEDBACK_REPLY_MAX_LEN,
    VALID_STAFF_FEEDBACK_CATEGORIES,
    VALID_STAFF_FEEDBACK_STATUSES,
    VALID_STAFF_FEEDBACK_STATUS_FILTERS,
    VALID_STAFF_FEEDBACK_CATEGORY_FILTERS,
    STAFF_FEEDBACK_CATEGORY_META,
    STAFF_FEEDBACK_STATUS_META,
    STAFF_FEEDBACK_RESULT_NOTICES,
)
from .dashboard_staff_feedback_views import (
    render_staff_feedback_page,
)
from .dashboard_staff_feedback_script import (
    STAFF_FEEDBACK_SCRIPT,
    STAFF_FEEDBACK_SCRIPT_SHA256,
)

