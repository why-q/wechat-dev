"""Register dashboard routes for auth in declaration order."""

from __future__ import annotations

from fastapi import (
    APIRouter,
    Request,
)
from typing import Any
from .auth import (
    DashboardPrincipal,
    generate_session_token,
    hash_session_token,
)
from collections import OrderedDict
from fastapi.responses import (
    RedirectResponse,
    Response,
)
from .db import SupportStore
from .dashboard_page_support import (
    _DASHBOARD_ASSET_FILES,
    _DASHBOARD_FONT_FILES,
    _DASHBOARD_VERSIONED_SERIF_FONT,
    _DashboardSettings,
    _FAVICON_DATA_URI,
    _FONT_HEADERS,
    _FONT_REVALIDATE_HEADERS,
    _LOGIN_ANNOUNCE_COOKIE_NAME,
    _LOGIN_ANNOUNCE_TTL_SECONDS,
    _SESSION_COOKIE_NAME,
    _SESSION_TTL_SECONDS,
    _SSO_CALLBACK,
    _SSO_COOKIE_NAME,
    _SSO_TTL_SECONDS,
    _STAFF_FEEDBACK_RATE_LIMIT_MAX,
    _STAFF_FEEDBACK_RATE_LIMIT_WINDOW_SECONDS,
    _THEME_COOKIE_NAME,
    _THEME_TTL_SECONDS,
    _current_path_from_request,
    _find_asset_path,
    _find_font_path,
    _font_preload_tag,
    _inline_css_tag,
    _load_asset_cached,
    _load_font_cached,
    _load_stylesheet,
    _normalize_theme,
    _render_brand_logo,
    _safe_next_path,
    _theme_from_request,
)
from .dashboard_security import (
    _LoginRateLimiter,
    _authenticate_principal,
    _awaiting_permissions,
    _clamp_destination_for_principal,
    _client_ip_from_request,
    _env_session_tag,
    _normalize_https_origin,
    _plain_error,
    _principal_from_session,
    _secure_public_request,
    _store_from_request,
    _verify_credentials,
)
from .dashboard_csp import (
    _SECURITY_HEADERS,
    _THEME_SECURITY_HEADERS,
)
from .dashboard_scripts import _THEME_SWITCH_SCRIPT
from .dashboard_request_utils import (
    _csrf_valid,
    _site_branding_from_request,
)
from .dashboard_shell import (
    _render_theme_switcher,
    _response,
)
import asyncio
import os
import re
import time
from . import cas
from .runtime_logs import (
    log_info,
    log_warning,
)
from urllib.parse import quote
from .dashboard_pages import render_login_page

def register_routes(router, dependencies):
    from . import dashboard as compat_dashboard

    admin_password = dependencies['admin_password']
    librarian_password = dependencies['librarian_password']
    public_origin = dependencies['public_origin']
    sso_enabled = dependencies['sso_enabled']
    settings = _DashboardSettings(
        public_origin=_normalize_https_origin(public_origin),
        admin_password=admin_password,
        librarian_password=librarian_password,
        sso_enabled=sso_enabled,
    )
    login_rate_limiter = _LoginRateLimiter()
    sso_rate_limiter = _LoginRateLimiter()
    # The single relay process consumes each challenge before starting network I/O.
    pending_sso: OrderedDict[str, tuple[float, str]] = OrderedDict()
    password_change_rate_limiter = _LoginRateLimiter(max_failures=5)
    staff_feedback_rate_limiter = _LoginRateLimiter(
        max_failures=_STAFF_FEEDBACK_RATE_LIMIT_MAX,
        window_seconds=_STAFF_FEEDBACK_RATE_LIMIT_WINDOW_SECONDS,
    )
    staff_feedback_read_key = os.urandom(32)
    preset_publish_lock = asyncio.Lock()
    templates_lock = asyncio.Lock()
    filters_lock = asyncio.Lock()
    prompts_lock = asyncio.Lock()
    policies_lock = asyncio.Lock()
    router = APIRouter()

    async def _auth(
        request: Request,
        *,
        require_admin: bool = False,
        required_permission: str | None = None,
        any_permissions: tuple[str, ...] = (),
    ) -> tuple[DashboardPrincipal | None, Response | None]:
        return await _authenticate_principal(
            request,
            settings,
            require_admin=require_admin,
            required_permission=required_permission,
            any_permissions=any_permissions,
            rate_limiter=login_rate_limiter,
        )

    async def _auto_scan_authorized(
        *, pipeline: Any, principal: DashboardPrincipal, account_id: str, reader_id: str, epoch: int, **kwargs: Any
    ) -> None:
        store = kwargs["store"]
        async with pipeline.staff_reply_context(account_id, reader_id, epoch) as admitted:
            if admitted is None:
                return
            if not principal.is_admin:
                department = principal.department or ""
                case_id = kwargs.get("source_case_id")
                if case_id is not None and not store.can_access_case(case_id, department):
                    return
            await pipeline.run_staff_action_in_thread(compat_dashboard._auto_scan_preset_draft_sync, **kwargs)

    @router.get("/dashboard/static/dashboard.css")
    async def dashboard_stylesheet(request: Request) -> Response:
        if not _secure_public_request(request, settings):
            return _plain_error(404, "not found")
        stylesheet = compat_dashboard._find_stylesheet_path()
        if stylesheet is None:
            return _plain_error(404, "not found")
        try:
            content = _load_stylesheet(stylesheet)
        except OSError:
            return _plain_error(404, "not found")
        return Response(content=content, media_type="text/css; charset=utf-8", headers=_SECURITY_HEADERS)

    @router.get("/dashboard/static/fonts/{name}")
    async def dashboard_font(request: Request, name: str) -> Response:
        if not _secure_public_request(request, settings):
            return _plain_error(404, "not found")
        media_type = _DASHBOARD_FONT_FILES.get(name)
        versioned = _DASHBOARD_VERSIONED_SERIF_FONT.fullmatch(name) is not None
        if media_type is None and not versioned:
            return _plain_error(404, "not found")
        if versioned:
            media_type = "font/woff2"
        font_path = _find_font_path(name)
        if font_path is None:
            return _plain_error(404, "not found")
        try:
            stat = font_path.stat()
            content = _load_font_cached(str(font_path), stat.st_mtime_ns, stat.st_size)
        except OSError:
            return _plain_error(404, "not found")
        headers = _FONT_HEADERS if versioned else _FONT_REVALIDATE_HEADERS
        return Response(content=content, media_type=media_type, headers=headers)

    @router.get("/dashboard/static/assets/{name}")
    async def dashboard_asset(request: Request, name: str) -> Response:
        if not _secure_public_request(request, settings):
            return _plain_error(404, "not found")
        media_type = _DASHBOARD_ASSET_FILES.get(name)
        if media_type is None:
            return _plain_error(404, "not found")
        asset_path = _find_asset_path(name)
        if asset_path is None:
            return _plain_error(404, "not found")
        try:
            stat = asset_path.stat()
            content = _load_asset_cached(str(asset_path), stat.st_mtime_ns, stat.st_size)
        except OSError:
            return _plain_error(404, "not found")
        return Response(content=content, media_type=media_type, headers=_FONT_HEADERS)

    @router.post("/dashboard/theme")
    async def switch_theme(request: Request) -> Response:
        if not _secure_public_request(request, settings):
            return _plain_error(404, "not found")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await compat_dashboard._read_form(request, max_bytes=2048, max_fields=6)
        if form is None:
            return _plain_error(400, "invalid form")
        theme = _normalize_theme(form.get("theme"))
        if request.headers.get("x-requested-with", "").strip().lower() == "fetch":
            resp: Response = Response(status_code=204, headers=_SECURITY_HEADERS)
        else:
            dest = _safe_next_path(form.get("next", ""), default="/dashboard/librarian")
            resp = RedirectResponse(dest, status_code=303, headers=_SECURITY_HEADERS)
        resp.set_cookie(
            key=_THEME_COOKIE_NAME,
            value=theme,
            max_age=_THEME_TTL_SECONDS,
            path="/dashboard/",
            secure=True,
            httponly=True,
            samesite="lax",
        )
        return resp

    @router.api_route("/", methods=["GET", "HEAD"])
    @router.api_route("/dashboard", methods=["GET", "HEAD"])
    @router.api_route("/dashboard/", methods=["GET", "HEAD"])
    async def dashboard_entry(request: Request) -> Response:
        if not _secure_public_request(request, settings):
            return _plain_error(404, "not found")
        return RedirectResponse("/dashboard/login", status_code=303, headers=_SECURITY_HEADERS)

    def _login_form(
        request: Request, store: SupportStore | None, next_path: str, *,
        error: str = "", notice: str = "", status_code: int = 200, retry_after: str = "",
    ) -> Response:
        theme = _theme_from_request(request)
        current_path = _current_path_from_request(request, default="/dashboard/login")
        branding = _site_branding_from_request(request, store)
        return _response(
            render_login_page(
                next_path=next_path or "/dashboard/librarian",
                sso_enabled=sso_enabled,
                error=error,
                notice=notice,
                style_tag=_inline_css_tag(),
                favicon_uri=_FAVICON_DATA_URI,
                font_preload_tag=_font_preload_tag(),
                theme=theme,
                brand_logo_html=_render_brand_logo(40),
                theme_switcher_html=_render_theme_switcher(theme=theme, next_path=current_path),
                script=_THEME_SWITCH_SCRIPT,
                site_name=branding.site_name,
                organization_name=branding.organization_name,
                login_title=branding.login_title,
            ),
            status_code=status_code,
            headers={**_THEME_SECURITY_HEADERS, "Retry-After": retry_after} if retry_after else _THEME_SECURITY_HEADERS,
        )

    @router.get("/dashboard/login")
    async def login_page(request: Request) -> Response:
        if not _secure_public_request(request, settings):
            return _plain_error(404, "not found")
        store = _store_from_request(request)
        raw_next = _safe_next_path(request.query_params.get("next", ""), default="")
        principal = _principal_from_session(request, settings=settings, store=store)
        if principal is not None:
            dest = _clamp_destination_for_principal(raw_next, principal)
            return RedirectResponse(dest, status_code=303, headers=_SECURITY_HEADERS)
        errors = {
            "invalid": "账号或密码错误，或该账号已被停用。",
            "sso-expired": "单点登录请求无效或已过期，请重新登录。",
            "sso-denied": "未找到可用的馆员账号，请联系管理员核对名单、绑定和启用状态。",
            "sso-unavailable": "暂时无法完成单点登录，请稍后重试或使用工作台密码登录。",
            "sso-limited": "单点登录尝试过多，请 5 分钟后重试。",
        }
        notices = {"pw-changed": "密码已修改，请使用新密码重新登录。"}
        return _login_form(
            request, store, raw_next,
            error=errors.get(request.query_params.get("err", "").strip(), ""),
            notice=notices.get(request.query_params.get("notice", "").strip(), ""),
        )

    @router.post("/dashboard/login")
    async def login_submit(request: Request) -> Response:
        if not _secure_public_request(request, settings):
            return _plain_error(404, "not found")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await compat_dashboard._read_form(request)
        if form is None:
            return _plain_error(400, "invalid form")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")

        username = form.get("username", "").strip()
        password = form.get("password", "")
        next_path = _safe_next_path(form.get("next", ""), default="")
        client_ip = _client_ip_from_request(request)
        reservation = login_rate_limiter.reserve_attempt(client_ip=client_ip, username=username)
        if reservation is None:
            log_warning(
                "auth",
                "auth.rate_limited",
                f"后台登录触发限流：账号 {username or 'unknown'}",
                flow_stage="后台鉴权 → 触发限流",
                detail={"username": username or "unknown"},
                store=store,
            )
            return _login_form(
                request, store, next_path, error="登录失败次数过多，请 5 分钟后再试。",
                status_code=429, retry_after=str(max(1, int(login_rate_limiter.window_seconds))),
            )
        verified = await asyncio.to_thread(
            _verify_credentials,
            username,
            password,
            settings=settings,
            store=store,
        )
        raw_token = None
        if verified is not None:
            raw_token = store.create_dashboard_session(
                verified.principal.username,
                verified.principal.role,
                ttl_seconds=_SESSION_TTL_SECONDS,
                expected_password_hash=verified.password_hash,
            )
        if verified is None or raw_token is None:
            login_rate_limiter.record_failure(client_ip=client_ip, username=username, reservation=reservation)
            log_warning(
                "auth",
                "auth.login_failed",
                f"后台登录失败：账号 {username or 'unknown'}",
                flow_stage="后台鉴权 → 登录失败",
                detail={"username": username or "unknown"},
                store=store,
            )
            return _login_form(
                request, store, next_path, error="账号或密码错误，或该账号已被停用。", status_code=401,
            )
        login_rate_limiter.record_success(client_ip=client_ip, username=username, reservation=reservation)
        return _login_success(request, store, verified.principal, raw_token, next_path, method="password")

    def _login_success(
        request: Request, store: SupportStore, principal: DashboardPrincipal, raw_token: str,
        next_path: str, *, method: str,
    ) -> Response:
        if principal.source == "env_admin" and settings.admin_password:
            cookie_val = f"{raw_token}.{_env_session_tag(settings.admin_password, raw_token)}"
        elif principal.source == "env_librarian" and settings.librarian_password:
            cookie_val = f"{raw_token}.{_env_session_tag(settings.librarian_password, raw_token)}"
        else:
            cookie_val = raw_token
        log_info(
            "auth",
            "auth.login_ok",
            f"后台登录成功：{principal.username}（{principal.role}）",
            flow_stage="后台鉴权 → 登录成功",
            detail={"username": principal.username, "role": principal.role, "method": method},
            store=store,
        )
        dest = _clamp_destination_for_principal(next_path, principal)
        resp = RedirectResponse(dest, status_code=303, headers=_SECURITY_HEADERS)
        if sso_enabled and _SSO_COOKIE_NAME in request.cookies:
            _clear_sso(request, resp)
        if not principal.is_admin and not _awaiting_permissions(principal):
            resp.set_cookie(
                key=_LOGIN_ANNOUNCE_COOKIE_NAME,
                value="1",
                max_age=_LOGIN_ANNOUNCE_TTL_SECONDS,
                path="/dashboard/",
                secure=True,
                httponly=True,
                samesite="lax",
            )
        resp.set_cookie(
            key=_SESSION_COOKIE_NAME,
            value=cookie_val,
            max_age=_SESSION_TTL_SECONDS,
            path="/dashboard/",
            secure=True,
            httponly=True,
            samesite="lax",
        )
        return resp

    def _clear_sso(request: Request, resp: Response) -> None:
        pending_sso.pop(hash_session_token(request.cookies[_SSO_COOKIE_NAME]), None)
        resp.delete_cookie(_SSO_COOKIE_NAME, path="/", secure=True, httponly=True, samesite="lax")

    def _sso_service(state: str) -> str:
        return f"{settings.public_origin}{_SSO_CALLBACK}?state={state}"

    @router.get("/dashboard/login/sso")
    async def sso_login(request: Request) -> Response:
        if not sso_enabled or not _secure_public_request(request, settings):
            return _plain_error(404, "not found")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")
        next_path = _safe_next_path(request.query_params.get("next", ""), default="")
        principal = _principal_from_session(request, settings=settings, store=store)
        if principal is not None:
            dest = _clamp_destination_for_principal(next_path, principal)
            return RedirectResponse(dest, status_code=303, headers=_SECURITY_HEADERS)

        # Only the challenge goes to CAS; the browser secret and return path stay local.
        secret = generate_session_token()
        state = hash_session_token(secret)
        now = time.monotonic()
        while pending_sso and (len(pending_sso) >= 1024 or next(iter(pending_sso.values()))[0] <= now):
            pending_sso.popitem(last=False)
        pending_sso[state] = (now + _SSO_TTL_SECONDS, next_path)
        resp = RedirectResponse(cas.login_url(_sso_service(state)), status_code=303, headers=_SECURITY_HEADERS)
        resp.set_cookie(
            _SSO_COOKIE_NAME, secret, max_age=_SSO_TTL_SECONDS, path="/", secure=True, httponly=True, samesite="lax",
        )
        return resp

    @router.get(_SSO_CALLBACK)
    async def sso_callback(request: Request) -> Response:
        if not sso_enabled or not _secure_public_request(request, settings):
            return _plain_error(404, "not found")
        secret = request.cookies.get(_SSO_COOKIE_NAME, "")
        state = hash_session_token(secret)
        pending = pending_sso.pop(state, None) if request.query_params.getlist("state") == [state] else None
        next_path = pending[1] if pending else ""

        def failed(code: str) -> Response:
            target = f"/dashboard/login?err=sso-{code}"
            if next_path:
                target += f"&next={quote(next_path, safe='/')}"
            resp = RedirectResponse(target, status_code=303, headers=_SECURITY_HEADERS)
            if pending:
                _clear_sso(request, resp)
            return resp

        tickets = request.query_params.getlist("ticket")
        if (not pending or pending[0] <= time.monotonic() or len(tickets) != 1
                or not re.fullmatch(r"[!-~]{1,1024}", tickets[0])):
            return failed("expired")
        store = _store_from_request(request)
        if store is None:
            return failed("unavailable")
        if _principal_from_session(request, settings=settings, store=store) is not None:
            return failed("expired")
        client_ip = _client_ip_from_request(request)
        reservation = sso_rate_limiter.reserve_attempt(client_ip=client_ip, username="")
        if reservation is None:
            return failed("limited")
        try:
            identity = await asyncio.to_thread(cas.validate_ticket, _sso_service(state), tickets[0])
        except cas.CasError:
            result = "unavailable"
        else:
            result = "expired"
            if identity is not None:
                campus_id, email = identity
                session = store.create_dashboard_sso_session(campus_id, email=email, ttl_seconds=_SESSION_TTL_SECONDS)
                if session is not None:
                    sso_rate_limiter.record_success(client_ip=client_ip, username="", reservation=reservation)
                    principal, raw_token = session
                    return _login_success(request, store, principal, raw_token, next_path, method="cas")
                result = "denied"
        sso_rate_limiter.record_failure(client_ip=client_ip, username="", reservation=reservation)
        log_warning(
            "auth", "auth.login_failed", "汕大单点登录失败", flow_stage="后台鉴权 → 登录失败",
            detail={"method": "cas", "reason": result}, store=store,
        )
        return failed(result)
    dependencies['_auth'] = _auth
    dependencies['_auto_scan_authorized'] = _auto_scan_authorized
    dependencies['_clear_sso'] = _clear_sso
    dependencies['_login_success'] = _login_success
    dependencies['filters_lock'] = filters_lock
    dependencies['password_change_rate_limiter'] = password_change_rate_limiter
    dependencies['policies_lock'] = policies_lock
    dependencies['preset_publish_lock'] = preset_publish_lock
    dependencies['prompts_lock'] = prompts_lock
    dependencies['router'] = router
    dependencies['settings'] = settings
    dependencies['staff_feedback_rate_limiter'] = staff_feedback_rate_limiter
    dependencies['staff_feedback_read_key'] = staff_feedback_read_key
    dependencies['templates_lock'] = templates_lock
