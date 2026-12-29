"""Register dashboard routes for flow in declaration order."""

from __future__ import annotations

from .dashboard_flow import (
    FLOW_EXTRA_CSS,
    FLOW_FEED_PATH,
    FLOW_PAGE_PATH,
    FLOW_SCRIPT,
    build_flow_feed_payload,
    render_flow_radar_panel,
)
from fastapi.responses import (
    JSONResponse,
    Response,
)
from .auth import PERM_VIEW_WORKBENCH
from fastapi import Request
from .dashboard_csp import (
    _FLOW_SECURITY_HEADERS,
    _SECURITY_HEADERS,
)
from .dashboard_shell import (
    _clear_login_announce_cookie,
    _librarian_announcement_state,
    _open_case_counts,
    _page_frame,
    _response,
    _staff_feedback_badge_count,
)
from .dashboard_admin_views import _compact_page_head
from .dashboard_page_support import (
    _current_path_from_request,
    _theme_from_request,
)
from .dashboard_route_helpers import _parse_optional_log_int
from .dashboard_security import (
    _plain_error,
    _store_from_request,
)
from .dashboard_request_utils import _site_branding_from_request
import asyncio

def register_routes(router, dependencies):
    _auth = dependencies['_auth']
    router = dependencies['router']

    @router.get(FLOW_PAGE_PATH)
    async def dashboard_flow_page(request: Request) -> Response:
        principal, error = await _auth(request, any_permissions=(PERM_VIEW_WORKBENCH,))
        if error is not None or principal is None:
            return error or _plain_error(403, "permission denied")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")
        raw_flow = await asyncio.to_thread(
            store.list_flow_events,
            limit=24,
            include_content=True,
            department=None if principal.is_admin else (principal.department or ""),
        )
        flow_payload = build_flow_feed_payload(raw_flow)
        snapshot = str(flow_payload.get("snapshot_at_utc8") or "")
        main = (
            _compact_page_head(
                title="实时消息分流航图",
                snapshot=snapshot,
            )
            + '<div class="flow-page">'
            + render_flow_radar_panel(flow_payload)
            + "</div>"
        )
        ann_status, auto_open_ann, clear_ann_cookie = _librarian_announcement_state(
            request, principal, store
        )
        resp = _response(
            _page_frame(
                principal=principal,
                active="flow",
                main=main,
                footer="分流航图",
                script=FLOW_SCRIPT,
                extra_css=FLOW_EXTRA_CSS,
                theme=_theme_from_request(request),
                current_path=_current_path_from_request(request, default=FLOW_PAGE_PATH),
                open_case_counts=_open_case_counts(store, principal),
                staff_feedback_badge_count=_staff_feedback_badge_count(principal, store),
                announcement_status=ann_status,
                auto_open_announcements=auto_open_ann,
                site_branding=_site_branding_from_request(request, store),
            ),
            headers=_FLOW_SECURITY_HEADERS,
        )
        if clear_ann_cookie:
            _clear_login_announce_cookie(resp)
        return resp

    @router.get(FLOW_FEED_PATH)
    async def dashboard_flow_feed(request: Request) -> Response:
        principal, error = await _auth(request, any_permissions=(PERM_VIEW_WORKBENCH,))
        if error is not None or principal is None:
            return error or _plain_error(403, "permission denied")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")
        params = request.query_params
        after_seq = _parse_optional_log_int(params.get("after_seq"), allow_zero=True)
        after_run_id = _parse_optional_log_int(params.get("after_run_id"), allow_zero=True)
        raw_limit = _parse_optional_log_int(params.get("limit"))
        limit = max(1, min(raw_limit if raw_limit is not None else 24, 40))
        raw_flow = await asyncio.to_thread(
            store.list_flow_events,
            after_seq=after_seq,
            after_run_id=after_run_id,
            through_seq=_parse_optional_log_int(params.get("through_seq"), allow_zero=True),
            through_run_id=_parse_optional_log_int(params.get("through_run_id"), allow_zero=True),
            page_after_seq=_parse_optional_log_int(params.get("page_after_seq")) or 0,
            limit=limit,
            include_content=True,
            include_counts=after_seq is None and after_run_id is None and params.get("include_counts") != "0",
            department=None if principal.is_admin else (principal.department or ""),
        )
        return JSONResponse(
            build_flow_feed_payload(raw_flow),
            headers=_SECURITY_HEADERS,
        )
