"""Register dashboard routes for users in declaration order."""

from __future__ import annotations

from fastapi import APIRouter

from .auth import (
    ALL_LIBRARIAN_PERMISSIONS,
    DEPARTMENT_LABELS,
    DashboardPrincipal,
    RESERVED_BOOTSTRAP_USERNAMES,
    SSOUsernameError,
    StaffRosterError,
    normalize_permissions,
    parse_staff_roster,
    valid_password,
    valid_username,
)
from .db import (
    LastActiveAdminError,
    SupportStore,
)
from fastapi import Request
from fastapi.responses import Response
from frontend.dashboard_scripts import _ADMIN_USERS_SCRIPT
from .dashboard_csp import _USERS_SECURITY_HEADERS
from frontend.dashboard_admin_views import _USER_RESULT_NOTICES
from frontend.dashboard_controls import _compact_page_head
from .dashboard_request_utils import (
    _csrf_valid,
    _read_form_multidict,
    _redirect_users,
    _site_branding_from_request,
)
from .dashboard_page_data import _open_case_counts, _staff_feedback_badge_count
from frontend.dashboard_shell import _page_frame
from .dashboard_csp import _response
from .dashboard_security import (
    _plain_error,
    _store_from_request,
)
from .dashboard_page_support import _theme_from_request
import asyncio
import re
from .runtime_logs import log_info
from frontend.dashboard_pages import render_admin_users_page

def register_routes(router: APIRouter, *, _auth, settings, sso_enabled):
    from . import dashboard as compat_dashboard


    @router.get("/dashboard/admin/users")
    async def admin_users_page(request: Request) -> Response:
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "administrator access required")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")
        result = request.query_params.get("result", "").strip().lower()
        notice, notice_kind = _USER_RESULT_NOTICES.get(result, ("", "info"))
        imported = re.fullmatch(r"imported-([0-9]{1,4})-([0-9]{1,4})", result)
        if imported:
            notice = f"新增 {int(imported[1])} 人，跳过已有邮箱 {int(imported[2])} 人。已有账号保持不变。"
        return _users_page(request, store, principal, notice=notice, notice_kind=notice_kind)

    def _users_page(
        request: Request, store: SupportStore, principal: DashboardPrincipal, *,
        notice: str = "", notice_kind: str = "info", roster_error: str = "", roster_text: str = "",
    ) -> Response:
        main = (
            _compact_page_head(title="账号与权限")
            + render_admin_users_page(
                store.list_dashboard_users(),
                current_username=principal.username,
                sso_enabled=sso_enabled,
                roster_error=roster_error,
                roster_text=roster_text,
                notice=notice,
                notice_kind=notice_kind,
            )
        )
        return _response(
            _page_frame(
                principal=principal,
                active="users",
                main=main,
                footer="账号权限管理",
                script=_ADMIN_USERS_SCRIPT,
                theme=_theme_from_request(request),
                current_path="/dashboard/admin/users",
                open_case_counts=_open_case_counts(store),
                staff_feedback_badge_count=_staff_feedback_badge_count(principal, store),
                site_branding=_site_branding_from_request(request, store),
            ),
            status_code=400 if roster_error else 200,
            headers=_USERS_SECURITY_HEADERS,
        )

    @router.post("/dashboard/admin/users/import")
    async def admin_import_staff(request: Request) -> Response:
        if not sso_enabled:
            return _plain_error(404, "not found")
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "administrator access required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")
        form = await compat_dashboard._read_form(request, max_bytes=128 * 1024, max_fields=1)
        if form is None or "roster" not in form:
            return _users_page(request, store, principal, roster_error="名单过大或格式有误，请分批粘贴三列数据。")
        try:
            staff = parse_staff_roster(form["roster"])
        except StaffRosterError as exc:
            return _users_page(request, store, principal, roster_error=str(exc), roster_text=form["roster"])
        added, skipped = await asyncio.to_thread(store.import_dashboard_staff, staff)
        log_info(
            "dashboard", "user.roster_imported", "管理员导入馆员名单", flow_stage="账号权限 → 导入馆员名单",
            detail={"operator": principal.username, "added": added, "skipped": skipped}, store=store,
        )
        return _redirect_users(f"imported-{added}-{skipped}")

    @router.post("/dashboard/admin/users/create")
    async def admin_create_user(request: Request) -> Response:
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "administrator access required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await _read_form_multidict(request, max_bytes=8192, max_fields=32)
        if form is None:
            return _plain_error(400, "invalid form")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")

        username = (form.get("username") or [""])[0].strip()
        display_name = (form.get("display_name") or [""])[0].strip()
        password = (form.get("password") or [""])[0]
        role = (form.get("role") or ["librarian"])[0].strip().lower()
        department = (form.get("department") or [""])[0].strip()
        perms = normalize_permissions(form.get("perm") or ())
        if not valid_username(username) or not valid_password(password) or role not in ("admin", "librarian") or (department and department not in DEPARTMENT_LABELS):
            return _redirect_users("invalid")
        if username.lower() in RESERVED_BOOTSTRAP_USERNAMES:
            return _redirect_users("reserved")
        if store.get_dashboard_user(username) is not None:
            return _redirect_users("duplicate")
        try:
            created = await asyncio.to_thread(
                store.create_dashboard_user,
                username=username,
                password=password,
                display_name=display_name,
                role=role,
                permissions=ALL_LIBRARIAN_PERMISSIONS if role == "admin" else perms,
                department=department,
                is_active=True,
                sso_username=(form.get("sso_username") or [None])[0] if sso_enabled else None,
            )
        except SSOUsernameError:
            return _redirect_users("sso-invalid")
        except ValueError:
            return _redirect_users("duplicate")
        log_info(
            "dashboard", "user.created", "管理员创建账号",
            flow_stage="账号权限 → 创建账号",
            detail={
                "username": created["username"],
                "operator": principal.username,
                "role": created["role"],
                "permissions": created["permissions"],
                "department": created["department"],
                **({"sso_bound": True} if created["sso_username"] else {}),
            },
            store=store,
        )
        return _redirect_users("created")

    @router.post("/dashboard/admin/users/{username}/update")
    async def admin_update_user(request: Request, username: str) -> Response:
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "administrator access required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await _read_form_multidict(request, max_bytes=8192, max_fields=32)
        if form is None:
            return _plain_error(400, "invalid form")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")
        if not valid_username(username):
            return _redirect_users("invalid")

        role = (form.get("role") or ["librarian"])[0].strip().lower()
        is_active = (form.get("is_active") or ["1"])[0].strip() == "1"
        perms = normalize_permissions(form.get("perm") or ())
        if role not in ("admin", "librarian"):
            return _redirect_users("invalid")
        if username == principal.username and (not is_active or role != "admin"):
            return _redirect_users("self-protected")
        existing_user = store.get_dashboard_user(username)
        if existing_user is None:
            return _redirect_users("not-found")
        display_name = (form.get("display_name") or [existing_user["display_name"]])[0].strip()
        if existing_user["sso_email"] and (not display_name or len(display_name) > 64):
            return _redirect_users("invalid-name")
        department = (form.get("department") or [str(existing_user.get("department") or "")])[0].strip()
        if department and department not in DEPARTMENT_LABELS:
            return _redirect_users("invalid")
        try:
            updated = store.update_dashboard_user(
                username,
                display_name=display_name,
                role=role,
                permissions=ALL_LIBRARIAN_PERMISSIONS if role == "admin" else perms,
                department=department,
                is_active=is_active,
                sso_username=(form.get("sso_username") or [None])[0] if sso_enabled else None,
                has_bootstrap_admin=bool(settings.admin_password),
            )
        except SSOUsernameError:
            return _redirect_users("sso-invalid")
        except LastActiveAdminError:
            return _redirect_users("last-admin")
        if updated is None:
            return _redirect_users("not-found")
        log_info(
            "dashboard", "user.updated", "管理员更新账号权限",
            flow_stage="账号权限 → 更新账号权限",
            detail={
                "username": updated["username"],
                "operator": principal.username,
                "role": updated["role"],
                "permissions": updated["permissions"],
                "department": updated["department"],
                "is_active": updated["is_active"],
                **({"sso_bound": bool(updated["sso_username"])}
                   if updated["sso_username"] != existing_user["sso_username"] else {}),
            },
            store=store,
        )
        return _redirect_users("updated")

    @router.post("/dashboard/admin/users/{username}/delete")
    async def admin_delete_user(request: Request, username: str) -> Response:
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "administrator access required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await compat_dashboard._read_form(request, max_bytes=4096, max_fields=8)
        if form is None:
            return _plain_error(400, "invalid form")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")
        if not valid_username(username) or form.get("confirm", "").strip().lower() != "yes":
            return _redirect_users("invalid")
        if username.lower() in RESERVED_BOOTSTRAP_USERNAMES:
            return _redirect_users("reserved")
        result = store.delete_dashboard_user(
            username, operator=principal.username, has_bootstrap_admin=bool(settings.admin_password)
        )
        if result == "deleted":
            log_info(
                "dashboard", "user.deleted", "管理员删除账号",
                flow_stage="账号权限 → 删除账号",
                detail={"username": username, "operator": principal.username}, store=store,
            )
        return _redirect_users(result)

    @router.post("/dashboard/admin/users/{username}/password")
    async def admin_reset_user_password(request: Request, username: str) -> Response:
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "administrator access required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await compat_dashboard._read_form(request)
        if form is None:
            return _plain_error(400, "invalid form")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")
        new_password = form.get("new_password", "")
        if not valid_username(username) or not valid_password(new_password):
            return _redirect_users("invalid")
        try:
            ok = await asyncio.to_thread(store.set_dashboard_user_password, username, new_password)
        except ValueError:
            return _redirect_users("invalid")
        if ok:
            log_info(
                "dashboard", "user.password_reset", "管理员重置账号密码",
                flow_stage="账号权限 → 重置密码",
                detail={"username": username, "operator": principal.username}, store=store,
            )
        return _redirect_users("pw-updated" if ok else "not-found")
