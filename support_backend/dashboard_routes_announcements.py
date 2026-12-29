"""Register dashboard routes for announcements in declaration order."""

from __future__ import annotations

from .dashboard_announcements import (
    ANNOUNCEMENT_RESULT_NOTICES,
    render_announcements_page,
)
from fastapi.responses import (
    JSONResponse,
    RedirectResponse,
    Response,
)
from fastapi import Request
from .dashboard_page_support import (
    _MAX_RICH_FORM_BYTES,
    _MAX_SQLITE_INTEGER,
    _current_path_from_request,
    _theme_from_request,
)
from .dashboard_csp import (
    _PAGE_SECURITY_HEADERS,
    _SECURITY_HEADERS,
)
from .dashboard_request_utils import (
    _announcement_filters,
    _csrf_valid,
    _redirect_announcements,
    _site_branding_from_request,
)
from .dashboard_admin_views import _compact_page_head
from .dashboard_security import (
    _default_home_for_principal,
    _plain_error,
    _store_from_request,
)
from .dashboard_shell import (
    _open_case_counts,
    _page_frame,
    _response,
    _staff_feedback_badge_count,
)
import asyncio
import math
from .runtime_logs import log_info

def register_routes(router, dependencies):
    from . import dashboard as compat_dashboard

    _auth = dependencies['_auth']
    router = dependencies['router']
    settings = dependencies['settings']

    @router.get("/dashboard/announcements")
    async def announcements_board_page(request: Request) -> Response:
        principal, error = await _auth(request)
        if error is not None or principal is None:
            return error or _plain_error(401, "authentication required")
        if not principal.is_admin:
            home = _default_home_for_principal(principal)
            sep = "&" if "?" in home else "?"
            return RedirectResponse(
                f"{home}{sep}announcements=open",
                status_code=303,
                headers=_SECURITY_HEADERS,
            )
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")
        active_filter, requested_page = _announcement_filters(request.query_params)

        def load_page():
            page_size = 200
            counts = store.count_announcements()
            count = counts["pinned" if active_filter == "pinned" else "total"]
            page_count = max(1, (count + page_size - 1) // page_size)
            page = min(requested_page, page_count)
            announcements = store.list_announcements(
                pinned_only=active_filter == "pinned",
                limit=page_size,
                offset=(page - 1) * page_size,
            )
            return announcements, counts, page, page_count

        announcements, counts, page, page_count = await asyncio.to_thread(load_page)
        result = request.query_params.get("result", "").strip().lower()
        raw_edit_id = request.query_params.get("edit", "")
        edit_id = int(raw_edit_id) if raw_edit_id.isascii() and raw_edit_id.isdigit() and len(raw_edit_id) <= 19 else 0
        notice, notice_kind = ANNOUNCEMENT_RESULT_NOTICES.get(
            result,
            ("", "info"),
        )
        main = (
            _compact_page_head(title="公告板")
            + render_announcements_page(
                announcements,
                counts=counts,
                is_admin=True,
                active_filter=active_filter,
                page=page,
                page_count=page_count,
                notice=notice,
                notice_kind=notice_kind,
                edit_id=edit_id if result == "invalid" else 0,
                open_composer=result == "invalid" and request.query_params.get("compose") == "1",
            )
        )
        return _response(
            _page_frame(
                principal=principal,
                active="announcements",
                main=main,
                footer="公告板",
                theme=_theme_from_request(request),
                current_path=_current_path_from_request(request, default="/dashboard/announcements"),
                open_case_counts=_open_case_counts(store, principal),
                staff_feedback_badge_count=_staff_feedback_badge_count(principal, store),
                site_branding=_site_branding_from_request(request, store),
            ),
            headers=_PAGE_SECURITY_HEADERS,
        )

    @router.get("/dashboard/announcements/status")
    async def announcements_status(request: Request) -> Response:
        principal, error = await _auth(request)
        if error is not None or principal is None:
            return error or _plain_error(401, "authentication required")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")
        payload = await asyncio.to_thread(
            store.get_announcement_status_summary,
            principal.username,
        )
        return JSONResponse(payload, headers=_SECURITY_HEADERS)

    announcement_page_size = 100

    @router.get("/dashboard/announcements/feed")
    async def announcements_feed(request: Request) -> Response:
        principal, error = await _auth(request)
        if error is not None or principal is None:
            return error or _plain_error(401, "authentication required")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")
        raw_cursor = request.query_params.get("cursor")
        raw_focus = request.query_params.get("focus_id")
        cursor = None
        focus_id = None
        try:
            if raw_cursor is not None:
                if len(raw_cursor) > 160 or raw_focus is not None:
                    raise ValueError
                revision, snapshot, direction, pin, pin_time, published, aid = raw_cursor.split(":")
                cursor = (int(revision), int(snapshot), direction, int(pin), float(pin_time), float(published), int(aid))
                if (
                    not 0 <= cursor[0] <= _MAX_SQLITE_INTEGER
                    or not 0 <= cursor[1] <= _MAX_SQLITE_INTEGER
                    or direction not in {"prev", "next"}
                    or cursor[3] not in {0, 1}
                    or not math.isfinite(cursor[4]) or not math.isfinite(cursor[5])
                    or not 1 <= cursor[6] <= _MAX_SQLITE_INTEGER
                ):
                    raise ValueError
            elif raw_focus is not None:
                focus_id = int(raw_focus)
                if not 1 <= focus_id <= _MAX_SQLITE_INTEGER:
                    raise ValueError
        except ValueError:
            return _plain_error(400, "invalid announcement page")
        try:
            payload = await asyncio.to_thread(
                store.list_announcements_for_user,
                principal.username,
                limit=announcement_page_size,
                cursor=cursor,
                focus_id=focus_id,
            )
        except ValueError:
            return _plain_error(409, "announcement order changed")
        return JSONResponse(payload, headers=_SECURITY_HEADERS)

    @router.post("/dashboard/announcements/read")
    async def announcements_mark_read(request: Request) -> Response:
        principal, error = await _auth(request)
        if error is not None or principal is None:
            return error or _plain_error(401, "authentication required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await compat_dashboard._read_form(request, max_bytes=4096, max_fields=1)
        if not form:
            return _plain_error(400, "invalid form")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")
        try:
            if "publish_seqs" in form:
                versions = form["publish_seqs"].split(",")
                if len(versions) > announcement_page_size or not all(
                    version.isascii() and version.isdecimal() and len(version) <= 19 for version in versions
                ):
                    raise ValueError
                publish_seqs = [int(version) for version in versions]
                if not all(1 <= seq <= _MAX_SQLITE_INTEGER for seq in publish_seqs):
                    raise ValueError
                status = await asyncio.to_thread(
                    store.mark_displayed_announcements_read, principal.username, publish_seqs,
                )
            elif "up_to_seq" in form:
                up_to_seq = int(form["up_to_seq"])
                if not 0 <= up_to_seq <= _MAX_SQLITE_INTEGER:
                    raise ValueError
                # Old clients can use a prefix only when that many versions could all fit on a page.
                await asyncio.to_thread(
                    store.mark_announcements_read, principal.username,
                    up_to_seq=up_to_seq, max_prefix=announcement_page_size,
                )
                status = await asyncio.to_thread(store.get_announcement_status_summary, principal.username)
            else:
                raise ValueError
        except ValueError:
            return _plain_error(400, "invalid announcement read receipt")
        return JSONResponse({"ok": True, **status}, headers=_SECURITY_HEADERS)

    @router.post("/dashboard/admin/announcements/create")
    async def admin_create_announcement(request: Request) -> Response:
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "administrator access required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await compat_dashboard._read_form(request, max_bytes=_MAX_RICH_FORM_BYTES, max_fields=12)
        if form is None:
            return _plain_error(400, "invalid form")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")
        title = form.get("title", "")
        content = form.get("content", "")
        is_pinned = form.get("is_pinned", "").strip().lower() in {"1", "true", "on", "yes"}
        try:
            created = await asyncio.to_thread(
                store.create_announcement,
                title=title,
                content=content,
                is_pinned=is_pinned,
                author_username=principal.username,
                author_display_name=principal.display_name,
            )
        except ValueError:
            return _redirect_announcements("invalid", compose=True)
        log_info(
            "dashboard",
            "announcement.created",
            f"管理员发布公告 #{created['announcement_id']}：{created['title']}",
            flow_stage="公告板 → 发布公告",
            detail={
                "announcement_id": created["announcement_id"],
                "is_pinned": created["is_pinned"],
                "publish_seq": created["publish_seq"],
                "operator": principal.username,
            },
            store=store,
        )
        return _redirect_announcements("created", anchor_id=int(created["announcement_id"]))

    @router.post("/dashboard/admin/announcements/{announcement_id}/edit")
    async def admin_edit_announcement(request: Request, announcement_id: int) -> Response:
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "administrator access required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await compat_dashboard._read_form(request, max_bytes=_MAX_RICH_FORM_BYTES, max_fields=12)
        if form is None:
            return _plain_error(400, "invalid form")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")
        active_filter, page = _announcement_filters(form)
        if announcement_id < 1 or announcement_id > _MAX_SQLITE_INTEGER:
            return _redirect_announcements("not-found", active_filter=active_filter, page=page)
        submit_action = form.get("submit_action", "resend").strip().lower()
        if submit_action not in {"resend", "save"}:
            return _redirect_announcements("invalid", active_filter=active_filter, page=page, edit_id=announcement_id)
        resend = submit_action != "save"
        is_pinned = form.get("is_pinned", "").strip().lower() in {"1", "true", "on", "yes"}
        try:
            updated = await asyncio.to_thread(
                store.update_announcement,
                announcement_id,
                title=form.get("title", ""),
                content=form.get("content", ""),
                is_pinned=is_pinned,
                operator_username=principal.username,
                operator_display_name=principal.display_name,
                resend=resend,
            )
        except ValueError:
            return _redirect_announcements("invalid", active_filter=active_filter, page=page, edit_id=announcement_id)
        if updated is None:
            return _redirect_announcements("not-found", active_filter=active_filter, page=page)
        log_info(
            "dashboard",
            "announcement.resent" if resend else "announcement.updated",
            (
                f"管理员编辑并重新发送公告 #{announcement_id}（第 {updated['send_count']} 次发送）：{updated['title']}"
                if resend
                else f"管理员保存公告修改 #{announcement_id}：{updated['title']}"
            ),
            flow_stage="公告板 → 编辑并重新发送" if resend else "公告板 → 保存公告修改",
            detail={
                "announcement_id": announcement_id,
                "resend": resend,
                "is_pinned": updated["is_pinned"],
                "publish_seq": updated["publish_seq"],
                "send_count": updated["send_count"],
                "operator": principal.username,
            },
            store=store,
        )
        dest_filter = active_filter if (updated["is_pinned"] or active_filter != "pinned") else "all"
        return _redirect_announcements(
            "resent" if resend else "saved",
            active_filter=dest_filter,
            page=page if dest_filter == active_filter else 1,
            anchor_id=announcement_id,
        )

    @router.post("/dashboard/admin/announcements/{announcement_id}/pin")
    async def admin_pin_announcement(request: Request, announcement_id: int) -> Response:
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
        active_filter, page = _announcement_filters(form)
        if announcement_id < 1 or announcement_id > _MAX_SQLITE_INTEGER:
            return _redirect_announcements("not-found", active_filter=active_filter, page=page)
        raw_pin = form.get("is_pinned", "").strip().lower()
        if raw_pin not in {"1", "0", "true", "false"}:
            return _redirect_announcements("invalid", active_filter=active_filter, page=page)
        is_pinned = raw_pin in {"1", "true"}
        updated = await asyncio.to_thread(
            store.set_announcement_pinned,
            announcement_id,
            is_pinned=is_pinned,
            operator_username=principal.username,
            operator_display_name=principal.display_name,
        )
        if updated is None:
            return _redirect_announcements("not-found", active_filter=active_filter, page=page)
        log_info(
            "dashboard",
            "announcement.pinned" if is_pinned else "announcement.unpinned",
            f"管理员{'置顶' if is_pinned else '取消置顶'}公告 #{announcement_id}：{updated['title']}",
            flow_stage="公告板 → 置顶管理",
            detail={
                "announcement_id": announcement_id,
                "is_pinned": is_pinned,
                "operator": principal.username,
            },
            store=store,
        )
        anchor_id = announcement_id if (is_pinned or active_filter != "pinned") else None
        return _redirect_announcements(
            "pinned" if is_pinned else "unpinned",
            active_filter=active_filter,
            page=page,
            anchor_id=anchor_id,
        )

    @router.post("/dashboard/admin/announcements/{announcement_id}/delete")
    async def admin_delete_announcement(request: Request, announcement_id: int) -> Response:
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
        active_filter, page = _announcement_filters(form)
        if announcement_id < 1 or announcement_id > _MAX_SQLITE_INTEGER:
            return _redirect_announcements("not-found", active_filter=active_filter, page=page)
        if form.get("confirm", "").strip().lower() != "yes":
            return _redirect_announcements("invalid", active_filter=active_filter, page=page)
        deleted = await asyncio.to_thread(store.delete_announcement, announcement_id)
        if not deleted:
            return _redirect_announcements("not-found", active_filter=active_filter, page=page)
        log_info(
            "dashboard",
            "announcement.deleted",
            f"管理员删除公告 #{announcement_id}",
            flow_stage="公告板 → 删除公告",
            detail={
                "announcement_id": announcement_id,
                "operator": principal.username,
            },
            store=store,
        )
        return _redirect_announcements("deleted", active_filter=active_filter, page=page)
