"""Register dashboard routes for librarian in declaration order."""

from __future__ import annotations

from .media import (
    ALLOWED_INBOUND_IMAGE_MIMES,
    MediaValidationError,
    detect_image_mime,
    is_safe_storage_name,
    validate_image_bytes,
)
from fastapi import (
    BackgroundTasks,
    Request,
)
from fastapi.responses import (
    JSONResponse,
    Response,
)
from collections.abc import Mapping
from .auth import (
    PERM_CLOSE_CASE,
    PERM_DRAFT_PRESET,
    PERM_REPLY_READER,
    PERM_VIEW_WORKBENCH,
)
from .dashboard_page_support import (
    _LIBRARIAN_QUEUE_PAGE_KEYS,
    _MAX_REPLY_IMAGES,
    _MAX_SQLITE_INTEGER,
    _PAGE_SIZE_COOKIE_NAME,
    _VALID_LIBRARIAN_VIEWS,
    _current_path_from_request,
    _page_size_from_request,
    _parse_inbox_page,
    _parse_positive_page,
    _reply_reader_event_snapshot,
    _theme_from_request,
)
from .dashboard_csp import (
    _LIBRARIAN_SECURITY_HEADERS,
    _SECURITY_HEADERS,
)
from .dashboard_request_utils import (
    _active_policy_catalog,
    _active_preset_catalog,
    _active_prompt_catalog,
    _csrf_valid,
    _filter_supported_kwargs,
    _inbox_quick_templates,
    _librarian_redirect_kwargs,
    _read_form_multidict,
    _redirect_librarian,
    _resolve_preset_llm_fn,
    _site_branding_from_request,
    _valid_reply_text,
)
from .dashboard_shell import (
    _clear_login_announce_cookie,
    _librarian_announcement_state,
    _response,
)
from .dashboard_admin_views import _librarian_dashboard
from .dashboard_uploads import (
    _librarian_delivery_error,
    _librarian_reply_response,
    _librarian_reply_success_code,
)
from .dashboard_security import (
    _plain_error,
    _responder_from_request,
    _store_from_request,
)
import asyncio
from .dashboard_inbox import (
    format_inbox_history_payload,
    render_inbox,
)
from .preset_workflow import generate_preset_proposal
from .db import normalize_inbox_filter
from .dashboard_librarian import (
    render_librarian_emergency_banners,
    render_librarian_queue_panel,
)

def register_routes(router, dependencies):
    from . import dashboard as compat_dashboard

    _auth = dependencies['_auth']
    _auto_scan_authorized = dependencies['_auto_scan_authorized']
    preset_generator_llm_fn = dependencies['preset_generator_llm_fn']
    router = dependencies['router']
    settings = dependencies['settings']

    @router.get("/dashboard/librarian")
    async def librarian_dashboard(request: Request) -> Response:
        principal, error = await _auth(
            request,
            required_permission=PERM_VIEW_WORKBENCH,
        )
        if error is not None or principal is None:
            return error or _plain_error(401, "authentication required")
        pipeline = getattr(request.app.state, "support_pipeline", None)
        store = _store_from_request(request)
        if pipeline is None or store is None:
            return _plain_error(503, "dashboard data unavailable")

        before_values = request.query_params.getlist("before")
        if len(before_values) > 1:
            return _plain_error(400, "invalid inbox cursor")
        before = None
        if before_values:
            try:
                before = int(before_values[0])
            except ValueError:
                return _plain_error(400, "invalid inbox cursor")
            if before < 1 or before > _MAX_SQLITE_INTEGER:
                return _plain_error(400, "invalid inbox cursor")

        active_view = request.query_params.get("view", "all").strip().lower()
        if before is not None and active_view not in ("all", "inbox"):
            active_view = "inbox"
        show_closed = request.query_params.get("show", "").strip().lower() == "all"
        inbox_filter = normalize_inbox_filter(request.query_params.get("inbox_filter"))
        page_size, explicit_page_size = _page_size_from_request(request)
        raw_queue_pages = {key: request.query_params.get(key) for key in _LIBRARIAN_QUEUE_PAGE_KEYS}
        queue_pages = {
            key: _parse_positive_page(raw, maximum=_MAX_SQLITE_INTEGER)
            for key, raw in raw_queue_pages.items()
        }
        explicit_queue_pages = frozenset(key for key, raw in raw_queue_pages.items() if raw and raw.strip())
        focus_case: int | None = None
        raw_focus_case = (request.query_params.get("focus_case") or "").strip()
        if raw_focus_case:
            try:
                parsed_focus = int(raw_focus_case)
            except ValueError:
                parsed_focus = 0
            if 1 <= parsed_focus <= _MAX_SQLITE_INTEGER:
                focus_case = parsed_focus
        inbox_page, inbox_through_seq = _parse_inbox_page(request.query_params.get("inbox_page"))
        result = request.query_params.get("result", "").strip().lower()
        ann_status, auto_open_ann, clear_ann_cookie = _librarian_announcement_state(
            request, principal, store
        )
        resp = _response(
            await asyncio.to_thread(
                _librarian_dashboard,
                pipeline,
                store,
                principal=principal,
                before=before,
                page_size=page_size,
                **queue_pages,
                explicit_queue_pages=explicit_queue_pages,
                focus_case=focus_case,
                inbox_page=inbox_page,
                inbox_through_seq=inbox_through_seq,
                active_view=active_view,
                show_closed=show_closed,
                inbox_filter=inbox_filter,
                result=result,
                theme=_theme_from_request(request),
                current_path=_current_path_from_request(request, default="/dashboard/librarian"),
                announcement_status=ann_status,
                auto_open_announcements=auto_open_ann,
                site_branding=_site_branding_from_request(request, store),
                quick_templates=_inbox_quick_templates(request, store) if principal.has_permission(PERM_REPLY_READER) else (),
            ),
            headers=_LIBRARIAN_SECURITY_HEADERS,
        )
        if clear_ann_cookie:
            _clear_login_announce_cookie(resp)
        if explicit_page_size:
            resp.delete_cookie(
                _PAGE_SIZE_COOKIE_NAME,
                path="/dashboard",
                secure=True,
                httponly=True,
                samesite="lax",
            )
            resp.set_cookie(
                _PAGE_SIZE_COOKIE_NAME,
                str(page_size),
                max_age=365 * 24 * 3600,
                httponly=True,
                secure=True,
                samesite="lax",
                path="/dashboard/",
            )
        return resp

    @router.post("/dashboard/librarian/chat")
    async def librarian_chat(request: Request) -> Response:
        principal, error = await _auth(request, required_permission=PERM_VIEW_WORKBENCH)
        if error is not None or principal is None:
            return error or _plain_error(401, "authentication required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "invalid origin")
        form = await _read_form_multidict(request, max_fields=7)
        if not form or form.keys() - {"question", "history"} or len(form.get("question", ())) != 1:
            return _plain_error(400, "invalid chat request")
        question = form["question"][0].strip()
        turns = form.get("history", [])
        if len(turns) % 2 or any(not text.strip() or len(text) > 1000 for text in (question, *turns)):
            return _plain_error(400, "invalid chat message")
        responder = _responder_from_request(request)
        if responder is None:
            return _plain_error(503, "chat unavailable")
        history = list(zip(turns[::2], turns[1::2]))
        try:
            answer = await responder.answer_staff_chat(question, history)
        except RuntimeError:
            return _plain_error(503, "chat unavailable")
        return JSONResponse({"answer": answer}, headers=_SECURITY_HEADERS)

    @router.get("/dashboard/librarian/inbox/{event_seq}/history")
    async def librarian_inbox_history(request: Request, event_seq: int) -> Response:
        principal, error = await _auth(
            request,
            required_permission=PERM_VIEW_WORKBENCH,
        )
        if error is not None or principal is None:
            return error or _plain_error(403, "permission denied")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")
        if event_seq < 1 or event_seq > _MAX_SQLITE_INTEGER:
            return JSONResponse(
                {"error": "invalid_event_seq"},
                status_code=400,
                headers=_SECURITY_HEADERS,
            )
        can_ignore = principal.has_permission(PERM_CLOSE_CASE)
        raw_history = await asyncio.to_thread(
            store.get_inbox_message_history, event_seq,
            department=None if principal.is_admin else (principal.department or ""),
            include_actions=can_ignore,
            scope="session" if request.query_params.get("scope") == "session" else "topic",
        )
        if raw_history is None:
            return JSONResponse(
                {"error": "not_found"},
                status_code=404,
                headers=_SECURITY_HEADERS,
            )
        return JSONResponse(
            format_inbox_history_payload(
                raw_history,
                can_reply=principal.has_permission(PERM_REPLY_READER),
                can_draft_preset=principal.has_permission(PERM_DRAFT_PRESET),
                can_ignore=can_ignore,
            ),
            headers=_SECURITY_HEADERS,
        )

    @router.get("/dashboard/librarian/reply-updates")
    async def librarian_reply_updates(
        request: Request, event_seq: int, after_seq: int, case_id: int | None = None,
    ) -> Response:
        principal, error = await _auth(request, required_permission=PERM_VIEW_WORKBENCH)
        if error is not None or principal is None:
            return error or _plain_error(403, "permission denied")
        if not principal.has_permission(PERM_REPLY_READER):
            return _plain_error(403, "permission denied")
        if (not 0 <= event_seq <= _MAX_SQLITE_INTEGER or not 0 <= after_seq <= _MAX_SQLITE_INTEGER
                or (case_id is not None and not 0 < case_id <= _MAX_SQLITE_INTEGER)
                or (not event_seq and not case_id)):
            return _plain_error(400, "invalid cursor")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")
        can_ignore = principal.has_permission(PERM_CLOSE_CASE)
        updates = await asyncio.to_thread(
            store.get_reply_updates, event_seq, after_seq, case_id=case_id,
            department=None if principal.is_admin else (principal.department or ""), include_actions=can_ignore,
        )
        if updates is None:
            return _plain_error(404, "not found")
        if not updates:
            return Response(status_code=204, headers=_SECURITY_HEADERS)
        payload = format_inbox_history_payload(updates, can_reply=True, can_ignore=can_ignore)
        return JSONResponse({"anchor": updates["seq"], "items": payload["items"]}, headers=_SECURITY_HEADERS)

    @router.get("/dashboard/librarian/inbox-fragment")
    async def librarian_inbox_fragment(request: Request) -> Response:
        principal, error = await _auth(
            request,
            required_permission=PERM_VIEW_WORKBENCH,
        )
        if error is not None or principal is None:
            return error or _plain_error(403, "permission denied")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")

        before_values = request.query_params.getlist("before")
        if len(before_values) > 1:
            return _plain_error(400, "invalid inbox cursor")
        before = None
        if before_values:
            try:
                before = int(before_values[0])
            except ValueError:
                return _plain_error(400, "invalid inbox cursor")
            if before < 1 or before > _MAX_SQLITE_INTEGER:
                return _plain_error(400, "invalid inbox cursor")

        active_view = request.query_params.get("view", "all").strip().lower()
        if active_view not in _VALID_LIBRARIAN_VIEWS:
            active_view = "all"
        show_closed = request.query_params.get("show", "").strip().lower() == "all"
        inbox_filter = normalize_inbox_filter(request.query_params.get("inbox_filter"))
        page_size, _ = _page_size_from_request(request)
        queue_pages = {
            key: _parse_positive_page(request.query_params.get(key), maximum=_MAX_SQLITE_INTEGER)
            for key in _LIBRARIAN_QUEUE_PAGE_KEYS
        }
        inbox_page, inbox_through_seq = _parse_inbox_page(request.query_params.get("inbox_page"))
        fragment = await asyncio.to_thread(
            render_inbox,
            store,
            before=before,
            page=inbox_page,
            through_seq=inbox_through_seq,
            page_size=page_size,
            **queue_pages,
            can_reply=principal.has_permission(PERM_REPLY_READER),
            can_ignore=principal.has_permission(PERM_CLOSE_CASE),
            active_view=active_view,
            show_closed=show_closed,
            inbox_filter=inbox_filter,
            department=None if principal.is_admin else (principal.department or ""),
        )
        return _response(fragment, headers=_SECURITY_HEADERS)

    @router.get("/dashboard/librarian/lists-fragment")
    async def librarian_lists_fragment(request: Request) -> Response:
        principal, error = await _auth(
            request,
            required_permission=PERM_VIEW_WORKBENCH,
        )
        if error is not None or principal is None:
            return error or _plain_error(403, "permission denied")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")

        before_values = request.query_params.getlist("before")
        if len(before_values) > 1:
            return _plain_error(400, "invalid inbox cursor")
        before = None
        if before_values:
            try:
                before = int(before_values[0])
            except ValueError:
                return _plain_error(400, "invalid inbox cursor")
            if before < 1 or before > _MAX_SQLITE_INTEGER:
                return _plain_error(400, "invalid inbox cursor")

        active_view = request.query_params.get("view", "all").strip().lower()
        if active_view not in _VALID_LIBRARIAN_VIEWS:
            active_view = "all"
        show_closed = request.query_params.get("show", "").strip().lower() == "all"
        inbox_filter = normalize_inbox_filter(request.query_params.get("inbox_filter"))
        page_size, explicit_page_size = _page_size_from_request(request)
        queue_pages = {
            key: _parse_positive_page(request.query_params.get(key), maximum=_MAX_SQLITE_INTEGER)
            for key in _LIBRARIAN_QUEUE_PAGE_KEYS
        }
        inbox_page, inbox_through_seq = _parse_inbox_page(request.query_params.get("inbox_page"))
        only = request.query_params.get("only", "").strip().lower()

        can_reply = principal.has_permission(PERM_REPLY_READER)
        can_close = principal.has_permission(PERM_CLOSE_CASE)
        can_draft = principal.has_permission(PERM_DRAFT_PRESET)
        department = None if principal.is_admin else (principal.department or "")

        def _build_payload() -> dict[str, Any]:
            queue_html = ""
            urgent_html = ""
            inbox_html = ""
            open_total: int | None = None
            render_pages = queue_pages
            if only != "inbox":
                analytics = store.dashboard_librarian_analytics(
                    include_closed=show_closed, department=department, page_size=page_size, **queue_pages,
                )
                render_pages = {key: analytics[key] for key in _LIBRARIAN_QUEUE_PAGE_KEYS}
                open_counts = analytics.get("open_counts") if isinstance(analytics.get("open_counts"), Mapping) else {}
                try:
                    open_total = max(0, int(open_counts.get("total", 0)))
                except (TypeError, ValueError):
                    open_total = 0
                queue_html = render_librarian_queue_panel(
                    analytics,
                    active_view=active_view,
                    show_closed=show_closed,
                    inbox_filter=inbox_filter,
                    page_size=page_size,
                    **render_pages,
                    inbox_page=inbox_page,
                    can_reply=can_reply,
                    can_close=can_close,
                    can_draft_preset=can_draft,
                    department=department,
                )
                urgent_html = render_librarian_emergency_banners(
                    analytics,
                    active_view=active_view,
                    show_closed=show_closed,
                    inbox_filter=inbox_filter,
                    page_size=page_size,
                    **render_pages,
                    inbox_page=inbox_page,
                    can_reply=can_reply,
                    can_close=can_close,
                    can_draft_preset=can_draft,
                    department=department,
                )
            if only != "queue":
                inbox_html = render_inbox(
                    store,
                    before=before,
                    page=inbox_page,
                    through_seq=inbox_through_seq,
                    page_size=page_size,
                    **render_pages,
                    can_reply=can_reply,
                    can_ignore=can_close,
                    active_view=active_view,
                    show_closed=show_closed,
                    inbox_filter=inbox_filter,
                    department=department,
                )
            return {
                "page_size": page_size,
                **render_pages,
                "queue_html": queue_html,
                "urgent_html": urgent_html,
                "inbox_html": inbox_html,
                "open_total": open_total,
            }

        payload = await asyncio.to_thread(_build_payload)
        resp = JSONResponse(payload, headers=_SECURITY_HEADERS)
        if explicit_page_size:
            resp.delete_cookie(
                _PAGE_SIZE_COOKIE_NAME,
                path="/dashboard",
                secure=True,
                httponly=True,
                samesite="lax",
            )
            resp.set_cookie(
                _PAGE_SIZE_COOKIE_NAME,
                str(page_size),
                max_age=365 * 24 * 3600,
                httponly=True,
                secure=True,
                samesite="lax",
                path="/dashboard/",
            )
        return resp

    @router.get("/dashboard/media/{attachment_id}")
    async def serve_dashboard_media(request: Request, attachment_id: int) -> Response:
        principal, error = await _auth(
            request,
            any_permissions=(PERM_VIEW_WORKBENCH,),
        )
        if error is not None or principal is None:
            return error or _plain_error(403, "permission denied")
        if (request.headers.get("sec-fetch-site") or "").strip().lower() == "cross-site":
            return _plain_error(403, "same-origin request required")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")
        if attachment_id < 1 or attachment_id > _MAX_SQLITE_INTEGER:
            return _plain_error(404, "not found")
        if not principal.is_admin and not store.can_access_attachment(attachment_id, principal.department or ""):
            return _plain_error(404, "not found")
        att = await asyncio.to_thread(store.get_media_attachment, attachment_id)
        if att is None or str(att.get("fetch_status") or "").strip().lower() != "ready":
            return _plain_error(404, "not found")
        storage_name = str(att.get("storage_name") or "").strip()
        mime_type = str(att.get("mime_type") or "").strip().lower()
        if not storage_name or not is_safe_storage_name(storage_name):
            return _plain_error(404, "not found")
        if mime_type not in ALLOWED_INBOUND_IMAGE_MIMES:
            return _plain_error(404, "not found")
        media_store = getattr(store, "media_store", None)
        if media_store is None or not hasattr(media_store, "read_bytes"):
            return _plain_error(404, "not found")
        raw = await asyncio.to_thread(
            media_store.read_bytes, storage_name, retained_names=(storage_name,),
        )
        if raw is None:
            return _plain_error(404, "not found")
        detected = detect_image_mime(raw)
        if detected is None or detected[0] not in ALLOWED_INBOUND_IMAGE_MIMES:
            return _plain_error(404, "not found")
        if not principal.is_admin and not store.can_access_attachment(attachment_id, principal.department or ""):
            return _plain_error(404, "not found")
        return Response(
            content=raw,
            media_type=detected[0],
            headers={
                **_SECURITY_HEADERS,
                "Cache-Control": "private, no-store",
                "Content-Disposition": "inline",
            },
        )

    @router.post("/dashboard/librarian/cases/{case_id}/reply")
    async def reply_case_from_dashboard(
        request: Request,
        case_id: int,
        background_tasks: BackgroundTasks,
    ) -> Response:
        pipeline = getattr(request.app.state, "support_pipeline", None)
        store = _store_from_request(request)
        epoch = pipeline.staff_reply_epoch() if store is not None else None
        principal, error = await _auth(
            request,
            required_permission=PERM_REPLY_READER,
        )
        if error is not None or principal is None:
            return error or _plain_error(403, "permission denied")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        fields, image_uploads, parse_status = await compat_dashboard._parse_librarian_reply_submission(request)
        if parse_status not in (200, 413):
            return _plain_error(400, "invalid form")
        if pipeline is None or store is None:
            return _plain_error(503, "dashboard data unavailable")

        redir_kw = _librarian_redirect_kwargs(fields, request.query_params)
        wants_json = "application/json" in (request.headers.get("accept") or "").lower()

        def _reply_result(code: str, *, message_override: str = "") -> Response:
            return _librarian_reply_response(
                code,
                wants_json=wants_json,
                redir_kw=redir_kw,
                message_override=message_override,
            )

        if parse_status == 413:
            return _reply_result("image-too-large")
        reader_event_snapshot = _reply_reader_event_snapshot(fields)
        if case_id < 1 or case_id > _MAX_SQLITE_INTEGER or reader_event_snapshot == -1:
            return _reply_result("invalid")

        reply_text = (fields.get("reply_text") or "").strip()
        has_text = bool(reply_text)
        has_images = bool(image_uploads)
        if not has_text and not has_images:
            return _reply_result("invalid")
        if has_text and not _valid_reply_text(reply_text):
            return _reply_result("invalid")
        if len(image_uploads) > _MAX_REPLY_IMAGES:
            return _reply_result("too-many-images")

        for _img_name, img_bytes in image_uploads:
            try:
                validate_image_bytes(
                    img_bytes,
                    max_bytes=compat_dashboard.MAX_IMAGE_BYTES,
                    outbound_wechat_only=True,
                )
            except MediaValidationError as exc:
                if str(exc) == "image_too_large":
                    return _reply_result("image-too-large")
                return _reply_result("image-invalid")

        if epoch is None:
            return _reply_result("not-found")
        target = store.get_staff_case_target(case_id)
        if target is None:
            return _reply_result("not-found")

        needed_quota = (1 if has_text else 0) + len(image_uploads)
        async with pipeline.staff_reply_context(target["account_id"], target["reader_id"], epoch) as admitted_epoch:
            if admitted_epoch is None:
                return _reply_result("not-found")
            target = store.get_staff_case_target(case_id)
            if target is None:
                return _reply_result("not-found")
            if not principal.is_admin and not store.can_access_case(case_id, principal.department or ""):
                return _plain_error(404, "not found")
            if reader_event_snapshot is None:
                return _reply_result("reply-stale")
            if reader_event_snapshot > store.latest_reader_event_seq(target["account_id"], target["reader_id"]):
                return _reply_result("invalid")
            quota = store.get_reader_reply_quota(target["account_id"], target["reader_id"])
            if not quota.get("can_reply"):
                return _reply_result("quota-blocked")
            remaining = int(
                quota.get(
                    "remaining_quota",
                    max(0, int(quota.get("quota_limit", 5)) - int(quota.get("sent_in_window", 0))),
                )
            )
            if remaining < needed_quota:
                return _reply_result(
                    "quota-insufficient",
                    message_override=f"本次回复需要消耗 {needed_quota} 条回复额度，当前仅剩 {remaining} 条，请减少图片数量或分开发送。",
                )

            delivery = await pipeline.deliver_staff_multimodal_reply(
                account_id=target["account_id"], reader_id=target["reader_id"],
                trigger_ref_id=case_id, text=reply_text, images=image_uploads,
                operator_username=principal.username, trigger_kind="staff_case_reply", case_id=case_id,
                expected_department=None if principal.is_admin else (principal.department or ""),
                reader_event_snapshot=reader_event_snapshot,
            )
            if not delivery.get("ok"):
                return _librarian_delivery_error(delivery, _reply_result)
            success_code = _librarian_reply_success_code(store, case_id)

        if has_text and principal.has_permission(PERM_DRAFT_PRESET):
            catalog = _active_preset_catalog(request)
            question = target["latest_message"] or target["summary"]
            background_tasks.add_task(
                _auto_scan_authorized,
                pipeline=pipeline,
                epoch=admitted_epoch,
                principal=principal,
                account_id=target["account_id"],
                reader_id=target["reader_id"],
                store=store,
                catalog=catalog,
                question=question,
                staff_reply=reply_text,
                created_by=principal.username,
                source_case_id=case_id,
                llm_fn=_resolve_preset_llm_fn(request, preset_generator_llm_fn),
                prompt_catalog=_active_prompt_catalog(request, store),
                policy_catalog=_active_policy_catalog(request, store),
            )
        ok_msg = ""
        if success_code == "replied" and wants_json and has_images and not has_text:
            ok_msg = (
                f"已发送 {len(image_uploads)} 张微信图片回复，工单已标记为「已处理」。"
                if len(image_uploads) > 1
                else "微信图片回复已发送，工单已标记为「已处理」。"
            )
        return _reply_result(success_code, message_override=ok_msg)

    @router.post("/dashboard/librarian/cases/{case_id}/draft-preset")
    async def draft_preset_from_case(request: Request, case_id: int) -> Response:
        pipeline = getattr(request.app.state, "support_pipeline", None)
        epoch = pipeline.staff_reply_epoch() if pipeline is not None else None
        principal, error = await _auth(
            request,
            required_permission=PERM_DRAFT_PRESET,
        )
        if error is not None or principal is None:
            return error or _plain_error(403, "permission denied")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await compat_dashboard._read_form(request, max_fields=16)
        if form is None:
            return _plain_error(400, "invalid form")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")

        redir_kw = _librarian_redirect_kwargs(form, request.query_params)
        if case_id < 1 or case_id > _MAX_SQLITE_INTEGER:
            return _redirect_librarian("invalid", **redir_kw)
        if epoch is None:
            return _redirect_librarian("not-found", **redir_kw)
        target = store.get_staff_case_target(case_id)
        if target is None or (not principal.is_admin and not store.can_access_case(case_id, principal.department or "")):
            return _redirect_librarian("not-found", **redir_kw)

        async with pipeline.staff_reply_context(target["account_id"], target["reader_id"], epoch) as admitted:
            if admitted is None:
                return _redirect_librarian("not-found", **redir_kw)
            if not principal.is_admin and not store.can_access_case(case_id, principal.department or ""):
                return _plain_error(404, "not found")
            staff_reply = await asyncio.to_thread(store.get_latest_confirmed_staff_reply, case_id)
            if not staff_reply:
                return _redirect_librarian("invalid", **redir_kw)

            catalog = _active_preset_catalog(request)
            question = target["latest_message"] or target["summary"]
            proposal_extra = _filter_supported_kwargs(
                generate_preset_proposal,
                {
                    "prompt_catalog": _active_prompt_catalog(request, store),
                    "policy_catalog": _active_policy_catalog(request, store),
                },
            )
            proposal = await asyncio.to_thread(
                generate_preset_proposal,
                question=question,
                staff_reply=staff_reply,
                catalog=catalog,
                llm_fn=_resolve_preset_llm_fn(request, preset_generator_llm_fn),
                **proposal_extra,
            )
            store.create_preset_draft(
                source_case_id=case_id,
                source_question=question,
                staff_reply=staff_reply,
                mode=proposal.mode,
                target_preset_id=proposal.target_preset_id,
                preset_id=proposal.preset_id,
                title=proposal.title,
                aliases=proposal.aliases,
                applicability=proposal.applicability,
                body=proposal.body,
                ai_generation_note=proposal.note,
                created_by=principal.username,
            )
        return _redirect_librarian("draft-created", **redir_kw)
