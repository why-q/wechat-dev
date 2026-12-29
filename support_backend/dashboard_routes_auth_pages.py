"""Register dashboard routes for auth pages in declaration order."""

from __future__ import annotations

from .auth import (
    ALL_LIBRARIAN_PERMISSIONS,
    DEPARTMENT_LABELS,
    DashboardPrincipal,
    PERM_VIEW_WORKBENCH,
    normalize_permissions,
    valid_password,
)
from fastapi.responses import (
    JSONResponse,
    RedirectResponse,
    Response,
)
from fastapi import Request
from .dashboard_admin_views import (
    _ACCOUNT_PASSWORD_NOTICES,
    _compact_page_head,
)
from .dashboard_page_support import (
    _MAX_SQLITE_INTEGER,
    _SESSION_COOKIE_NAME,
    _SESSION_TTL_SECONDS,
    _SSO_COOKIE_NAME,
    _STAFF_ACCESS_PATH,
    _STAFF_DEPARTMENT_PATH,
    _current_path_from_request,
    _inline_css_tag,
    _render_brand_logo,
    _theme_from_request,
    _theme_meta_tags,
)
from .dashboard_csp import (
    _PAGE_SECURITY_HEADERS,
    _SECURITY_HEADERS,
)
from .dashboard_security import (
    _awaiting_department,
    _awaiting_permissions,
    _client_ip_from_request,
    _default_home_for_principal,
    _plain_error,
    _secure_public_request,
    _split_session_cookie,
    _store_from_request,
)
from .dashboard_shell import (
    _clear_login_announce_cookie,
    _dashboard_notification_scope,
    _librarian_announcement_state,
    _open_case_counts,
    _page_frame,
    _response,
    _staff_feedback_badge_count,
)
from .dashboard_request_utils import (
    _csrf_valid,
    _site_branding_from_request,
)
import asyncio
from .shared import escape_html
from .runtime_logs import (
    log_info,
    log_warning,
)
from urllib.parse import quote
from .dashboard_pages import (
    render_account_password_page,
    render_staff_department_page,
)

def register_routes(router, dependencies):
    from . import dashboard as compat_dashboard

    _auth = dependencies['_auth']
    _clear_sso = dependencies['_clear_sso']
    _login_success = dependencies['_login_success']
    password_change_rate_limiter = dependencies['password_change_rate_limiter']
    router = dependencies['router']
    settings = dependencies['settings']
    sso_enabled = dependencies['sso_enabled']

    @router.post("/dashboard/logout")
    async def logout_submit(request: Request) -> Response:
        if not _secure_public_request(request, settings):
            return _plain_error(404, "not found")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        store = _store_from_request(request)
        raw_token, _ = _split_session_cookie((request.cookies.get(_SESSION_COOKIE_NAME) or "").strip())
        if store is not None and raw_token:
            store.delete_dashboard_session(raw_token)
        resp = RedirectResponse("/dashboard/login", status_code=303, headers=_SECURITY_HEADERS)
        if sso_enabled and _SSO_COOKIE_NAME in request.cookies:
            _clear_sso(request, resp)
        resp.delete_cookie(key=_SESSION_COOKIE_NAME, path="/dashboard/", secure=True, httponly=True, samesite="lax")
        _clear_login_announce_cookie(resp)
        return resp

    @router.get(_STAFF_DEPARTMENT_PATH)
    async def staff_department_page(request: Request) -> Response:
        principal, error = await _auth(request)
        if error is not None or principal is None:
            return error or _plain_error(401, "authentication required")
        if not _awaiting_department(principal):
            return RedirectResponse(_default_home_for_principal(principal, prefer_admin=True), status_code=303, headers=_SECURITY_HEADERS)
        theme = _theme_from_request(request)
        return _response(
            f'<!doctype html><html lang="zh-CN" data-theme="{theme}"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width, initial-scale=1">'
            f'<title>选择所属部门 · 馆员工作台</title>{_theme_meta_tags(theme)}{_inline_css_tag()}</head>'
            '<body><div class="login-shell"><main class="login-card">'
            f'{render_staff_department_page(display_name=principal.display_name)}'
            '<form method="post" action="/dashboard/logout">'
            '<button class="button button--quiet login-submit" type="submit">退出登录</button></form>'
            '</main></div></body></html>'
        )

    @router.post(_STAFF_DEPARTMENT_PATH)
    async def staff_department_submit(request: Request) -> Response:
        principal, error = await _auth(request)
        if error is not None or principal is None:
            return error or _plain_error(401, "authentication required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")
        form = await compat_dashboard._read_form(request, max_bytes=4096, max_fields=2)
        department = (form or {}).get("department", "").strip()
        if department not in DEPARTMENT_LABELS:
            theme = _theme_from_request(request)
            return _response(
                f'<!doctype html><html lang="zh-CN" data-theme="{theme}"><head><meta charset="utf-8">'
                '<meta name="viewport" content="width=device-width, initial-scale=1">'
                f'<title>选择所属部门 · 馆员工作台</title>{_theme_meta_tags(theme)}{_inline_css_tag()}</head>'
                '<body><div class="login-shell"><main class="login-card">'
                f'{render_staff_department_page(display_name=principal.display_name, error="请选择所属部门。")}'
                '<form method="post" action="/dashboard/logout">'
                '<button class="button button--quiet login-submit" type="submit">退出登录</button></form>'
                '</main></div></body></html>',
                status_code=400,
            )
        updated = await asyncio.to_thread(store.set_dashboard_user_department, principal.username, department)
        if updated is None:
            return _plain_error(409, "department selection is no longer available")
        raw_token = await asyncio.to_thread(
            store.create_dashboard_session, principal.username, principal.role, ttl_seconds=_SESSION_TTL_SECONDS
        )
        if raw_token is None:
            return _plain_error(409, "account is no longer active")
        fresh = DashboardPrincipal(
            username=updated["username"],
            display_name=updated["display_name"],
            role=updated["role"],
            permissions=frozenset(ALL_LIBRARIAN_PERMISSIONS if updated["role"] == "admin" else normalize_permissions(updated["permissions"])),
            source="roster",
            department=updated["department"] or "",
        )
        return _login_success(request, store, fresh, raw_token, "", method="department")

    @router.get(_STAFF_ACCESS_PATH)
    async def staff_access(request: Request) -> Response:
        principal, error = await _auth(request)
        if error is not None or principal is None:
            return error or _plain_error(401, "authentication required")
        if _awaiting_department(principal):
            return RedirectResponse(_STAFF_DEPARTMENT_PATH, status_code=303, headers=_SECURITY_HEADERS)
        if not _awaiting_permissions(principal):
            dest = _default_home_for_principal(principal, prefer_admin=True)
            return RedirectResponse(dest, status_code=303, headers=_SECURITY_HEADERS)
        name = escape_html(principal.display_name)
        theme = _theme_from_request(request)
        return _response(
            f'<!doctype html><html lang="zh-CN" data-theme="{theme}"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width, initial-scale=1">'
            f'<title>等待分配权限 · 馆员工作台</title>{_theme_meta_tags(theme)}{_inline_css_tag()}</head>'
            '<body><div class="login-shell"><main class="login-card">'
            f'<div class="login-brand">{_render_brand_logo(40)}<h1>等待分配权限</h1></div>'
            f'<p class="staff-access-note">{name}，你已通过汕大认证且已选择部门。请联系管理员分配工作台权限。</p>'
            f'<a class="button login-submit" href="{_STAFF_ACCESS_PATH}">刷新权限</a>'
            '<form method="post" action="/dashboard/logout">'
            '<button class="button button--quiet login-submit" type="submit">退出登录</button></form>'
            '</main></div></body></html>'
        )

    def _redirect_account_password(result: str) -> RedirectResponse:
        return RedirectResponse(
            f"/dashboard/account/password?result={quote(result, safe='')}",
            status_code=303,
            headers=_SECURITY_HEADERS,
        )

    @router.get("/dashboard/account/password")
    async def account_password_page(request: Request) -> Response:
        principal, error = await _auth(request)
        if error is not None or principal is None:
            return error or _plain_error(401, "authentication required")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")
        notice, notice_kind = _ACCOUNT_PASSWORD_NOTICES.get(
            request.query_params.get("result", "").strip().lower(),
            ("", "info"),
        )
        main = _compact_page_head(title="修改密码") + render_account_password_page(
            username=principal.username,
            display_name=principal.display_name,
            role=principal.role,
            can_change_password=(principal.source == "db"),
            source=principal.source,
            notice=notice,
            notice_kind=notice_kind,
        )
        open_counts = (
            _open_case_counts(store, principal)
            if principal.has_permission(PERM_VIEW_WORKBENCH)
            else None
        )
        ann_status, auto_open_ann, clear_ann_cookie = _librarian_announcement_state(
            request, principal, store
        )
        resp = _response(
            _page_frame(
                principal=principal,
                active="account",
                main=main,
                footer="修改密码",
                theme=_theme_from_request(request),
                current_path=_current_path_from_request(
                    request, default="/dashboard/account/password"
                ),
                open_case_counts=open_counts,
                staff_feedback_badge_count=_staff_feedback_badge_count(principal, store),
                announcement_status=ann_status,
                auto_open_announcements=auto_open_ann,
                site_branding=_site_branding_from_request(request, store),
            ),
            headers=_PAGE_SECURITY_HEADERS,
        )
        if clear_ann_cookie:
            _clear_login_announce_cookie(resp)
        return resp

    @router.post("/dashboard/account/password")
    async def account_password_submit(request: Request) -> Response:
        principal, error = await _auth(request)
        if error is not None or principal is None:
            return error or _plain_error(401, "authentication required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await compat_dashboard._read_form(request)
        if form is None:
            return _plain_error(400, "invalid form")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")
        if principal.source != "db":
            return _redirect_account_password("env-managed")

        current_password = form.get("current_password", "")
        new_password = form.get("new_password", "")
        confirm_password = form.get("confirm_password", "")

        if not current_password:
            return _redirect_account_password("wrong-current")
        if new_password != confirm_password:
            return _redirect_account_password("mismatch")
        if not valid_password(new_password):
            return _redirect_account_password("invalid")

        client_ip = _client_ip_from_request(request)
        reservation = password_change_rate_limiter.reserve_attempt(
            client_ip=client_ip, username=principal.username
        )
        if reservation is None:
            log_warning(
                "auth",
                "auth.password_change_rate_limited",
                f"修改密码校验触发限流：{principal.username}",
                flow_stage="后台鉴权 → 修改密码限流",
                detail={"username": principal.username, "role": principal.role},
                store=store,
            )
            return _redirect_account_password("rate-limited")

        try:
            outcome = await asyncio.to_thread(
                store.change_dashboard_user_password,
                principal.username,
                current_password,
                new_password,
            )
        except ValueError:
            password_change_rate_limiter.release_attempt(
                client_ip=client_ip, username=principal.username, reservation=reservation
            )
            return _redirect_account_password("invalid")

        if outcome == "wrong_current":
            password_change_rate_limiter.record_failure(
                client_ip=client_ip, username=principal.username, reservation=reservation
            )
            log_warning(
                "auth",
                "auth.password_change_failed",
                f"修改密码原密码校验失败：{principal.username}",
                flow_stage="后台鉴权 → 修改密码失败",
                detail={"username": principal.username, "role": principal.role},
                store=store,
            )
            return _redirect_account_password("wrong-current")
        if outcome not in ("ok", "same_password"):
            password_change_rate_limiter.release_attempt(
                client_ip=client_ip, username=principal.username, reservation=reservation
            )
            return _redirect_account_password("not-found")

        password_change_rate_limiter.record_success(
            client_ip=client_ip, username=principal.username, reservation=reservation
        )
        if outcome == "same_password":
            return _redirect_account_password("same")
        log_info(
            "auth",
            "auth.password_changed",
            f"账号已自行修改密码：{principal.username}（{principal.role}）",
            flow_stage="后台鉴权 → 自助修改密码",
            detail={"username": principal.username, "role": principal.role},
            store=store,
        )
        resp = RedirectResponse(
            "/dashboard/login?notice=pw-changed",
            status_code=303,
            headers=_SECURITY_HEADERS,
        )
        resp.delete_cookie(
            key=_SESSION_COOKIE_NAME,
            path="/dashboard/",
            secure=True,
            httponly=True,
            samesite="lax",
        )
        return resp

    @router.get("/dashboard/notifications/poll")
    async def poll_dashboard_notifications(request: Request) -> Response:
        principal, error = await _auth(
            request,
            any_permissions=(PERM_VIEW_WORKBENCH,),
        )
        if error is not None or principal is None:
            return error or _plain_error(403, "permission denied")
        scope = _dashboard_notification_scope(principal)
        if request.headers.get("x-dashboard-notification-scope", scope) != scope:
            return _plain_error(403, "notification scope changed")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")

        after_values = request.query_params.getlist("after_id")
        if len(after_values) > 1:
            return _plain_error(400, "invalid notification cursor")
        after_id: int | None = None
        if after_values and after_values[0].strip() != "":
            try:
                after_id = int(after_values[0].strip())
            except ValueError:
                return _plain_error(400, "invalid notification cursor")
            if after_id < 0 or after_id > _MAX_SQLITE_INTEGER:
                return _plain_error(400, "invalid notification cursor")

        limit_raw = request.query_params.get("limit", "20").strip()
        try:
            limit = int(limit_raw) if limit_raw else 20
        except ValueError:
            return _plain_error(400, "invalid notification limit")
        limit = max(1, min(50, limit))

        after_mon_values = request.query_params.getlist("after_monitor_id")
        if len(after_mon_values) > 1:
            return _plain_error(400, "invalid monitor cursor")
        after_monitor_id: int | None = None
        if after_mon_values and after_mon_values[0].strip() != "":
            try:
                after_monitor_id = int(after_mon_values[0].strip())
            except ValueError:
                return _plain_error(400, "invalid monitor cursor")
            if after_monitor_id < 0 or after_monitor_id > _MAX_SQLITE_INTEGER:
                return _plain_error(400, "invalid monitor cursor")

        after_inb_values = request.query_params.getlist("after_inbound_id")
        if len(after_inb_values) > 1:
            return _plain_error(400, "invalid inbound cursor")
        after_inbound_id: int | None = None
        if after_inb_values and after_inb_values[0].strip() != "":
            try:
                after_inbound_id = int(after_inb_values[0].strip())
            except ValueError:
                return _plain_error(400, "invalid inbound cursor")
            if after_inbound_id < 0 or after_inbound_id > _MAX_SQLITE_INTEGER:
                return _plain_error(400, "invalid inbound cursor")

        after_ann_values = request.query_params.getlist("after_announcement_seq")
        if len(after_ann_values) > 1:
            return _plain_error(400, "invalid announcement cursor")
        after_announcement_seq: int | None = None
        if after_ann_values and after_ann_values[0].strip() != "":
            try:
                after_announcement_seq = int(after_ann_values[0].strip())
            except ValueError:
                return _plain_error(400, "invalid announcement cursor")
            if after_announcement_seq < 0 or after_announcement_seq > _MAX_SQLITE_INTEGER:
                return _plain_error(400, "invalid announcement cursor")

        after_sfb_values = request.query_params.getlist("after_staff_feedback_id")
        if len(after_sfb_values) > 1:
            return _plain_error(400, "invalid staff feedback cursor")
        after_staff_feedback_id: int | None = None
        if after_sfb_values and after_sfb_values[0].strip() != "":
            try:
                after_staff_feedback_id = int(after_sfb_values[0].strip())
            except ValueError:
                return _plain_error(400, "invalid staff feedback cursor")
            if after_staff_feedback_id < 0 or after_staff_feedback_id > _MAX_SQLITE_INTEGER:
                return _plain_error(400, "invalid staff feedback cursor")

        department = None if principal.is_admin else (principal.department or "")
        if department is None:
            payload = await asyncio.to_thread(store.poll_manual_reply_notifications, after_id=after_id, limit=limit)
        else:
            payload = await asyncio.to_thread(store.poll_department_notifications, department, after_id=after_id, limit=limit)
        mon_payload = await asyncio.to_thread(
            store.poll_service_down_notifications,
            after_check_id=after_monitor_id,
        )
        inb_payload = await asyncio.to_thread(
            store.poll_inbound_message_notifications, department=department,
            after_seq=after_inbound_id, limit=limit,
        )
        ann_payload = await asyncio.to_thread(
            store.poll_announcement_notifications,
            after_seq=after_announcement_seq,
            limit=limit,
            exclude_operator=principal.username,
            reader_username=principal.username,
        )
        payload["monitor_latest_id"] = mon_payload["latest_check_id"]
        payload["monitor_has_more"] = mon_payload["has_more"]
        payload["monitor_alerts"] = mon_payload["items"]
        payload["inbound_latest_id"] = inb_payload["latest_seq"]
        payload["inbound_has_more"] = inb_payload["has_more"]
        payload["inbound_items"] = inb_payload["items"]
        payload["announcement_latest_seq"] = ann_payload["latest_seq"]
        payload["announcement_has_more"] = ann_payload["has_more"]
        payload["announcement_items"] = ann_payload["items"]
        payload["announcement_unread_count"] = ann_payload["unread_count"]
        payload["announcement_total_count"] = ann_payload["total_count"]
        payload["announcement_latest_id"] = ann_payload["latest_id"]
        payload["announcement_latest_title"] = ann_payload["latest_title"]
        if principal.is_admin:
            sfb_payload = await asyncio.to_thread(
                store.poll_staff_feedback_notifications,
                after_id=after_staff_feedback_id,
                limit=limit,
                exclude_submitter=principal.username,
            )
            payload["staff_feedback_latest_id"] = sfb_payload["latest_id"]
            payload["staff_feedback_has_more"] = sfb_payload["has_more"]
            payload["staff_feedback_items"] = sfb_payload["items"]
            payload["staff_feedback_open_count"] = sfb_payload["open_count"]
        else:
            payload.update(await asyncio.to_thread(store.staff_feedback_updates, principal.username))
        return JSONResponse(payload, headers=_SECURITY_HEADERS)

    @router.get("/dashboard/staff-feedback/updates")
    async def staff_feedback_updates(request: Request) -> Response:
        principal, error = await _auth(request)
        if error is not None or principal is None:
            return error or _plain_error(401, "authentication required")
        scope = _dashboard_notification_scope(principal, feedback_only=True)
        if request.headers.get("x-dashboard-notification-scope", scope) != scope:
            return _plain_error(403, "notification scope changed")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")
        updates = await asyncio.to_thread(store.staff_feedback_updates, principal.username)
        return JSONResponse(updates, headers=_SECURITY_HEADERS)
