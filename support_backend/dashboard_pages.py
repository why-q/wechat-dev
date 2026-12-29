from __future__ import annotations

"""Pure server-rendered HTML pages for dashboard login, RBAC user admin, and `1.` preset dual-review."""

from .dashboard_pages_login import (
    _VALID_PRESET_TABS,
    render_staff_department_page,
    _PRESET_EMPTY_NOTES,
    _safe_path_segment,
    _safe_draft_id,
    _normalize_str_list,
    _render_permission_checkboxes,
    _render_department_select,
    render_login_page,
)
from .dashboard_pages_users import (
    render_admin_users_page,
    render_account_password_page,
)
from .dashboard_pages_presets import (
    _normalize_active_preset,
    _render_alias_tags,
    _render_ai_review_badge,
    _render_audit_box,
    _render_merge_diff_box,
    _render_active_presets_panel,
    render_presets_review_page,
)

