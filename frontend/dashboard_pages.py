"""Pure server-rendered HTML pages for dashboard login, RBAC user admin, and `1.` preset dual-review."""

from __future__ import annotations

from .dashboard_pages_login import (
    render_staff_access_page,
    render_staff_department_page,
    render_login_page,
)
from .dashboard_pages_users import (
    render_admin_users_page,
    render_account_password_page,
)
from .dashboard_pages_presets import (
    render_presets_review_page,
)

