"""Register dashboard routes for staff feedback in declaration order."""

from __future__ import annotations

from fastapi.responses import (
    FileResponse,
    JSONResponse,
    RedirectResponse,
    Response,
)
from .media import (
    MediaValidationError,
    STAFF_FEEDBACK_MAX_ATTACHMENTS,
    STAFF_FEEDBACK_MAX_TOTAL_BYTES,
    STAFF_FEEDBACK_MAX_VIDEOS,
    StaffFeedbackMediaStore,
    detect_image_mime,
    detect_video_mime,
    finish_pending_uploads,
    is_safe_staff_feedback_storage_name,
)
from .auth import PERM_VIEW_WORKBENCH
from pathlib import Path
from fastapi import Request
from .dashboard_staff_feedback import (
    STAFF_FEEDBACK_RESULT_NOTICES,
    STAFF_FEEDBACK_SCRIPT,
    VALID_STAFF_FEEDBACK_CATEGORIES,
    VALID_STAFF_FEEDBACK_STATUSES,
    render_staff_feedback_page,
)
from .dashboard_page_support import (
    _MAX_RICH_FORM_BYTES,
    _MAX_SQLITE_INTEGER,
    _current_path_from_request,
    _theme_from_request,
)
from .dashboard_csp import (
    _SECURITY_HEADERS,
    _STAFF_FEEDBACK_SECURITY_HEADERS,
)
from .dashboard_shell import (
    _clear_login_announce_cookie,
    _librarian_announcement_state,
    _open_case_counts,
    _page_frame,
    _response,
)
from .dashboard_admin_views import _compact_page_head
from .dashboard_request_utils import (
    _csrf_valid,
    _redirect_staff_feedback,
    _safe_content_disposition,
    _site_branding_from_request,
    _staff_feedback_filters,
    _staff_feedback_read_tag,
    _staff_feedback_redirect_url,
)
from .dashboard_security import (
    _plain_error,
    _store_from_request,
)
from .dashboard_uploads import _read_multipart_uploads
import asyncio
import base64
import hmac
import json
import sqlite3
from .runtime_logs import log_info

def register_routes(router, dependencies):
    from . import dashboard as compat_dashboard

    _auth = dependencies['_auth']
    router = dependencies['router']
    settings = dependencies['settings']
    staff_feedback_rate_limiter = dependencies['staff_feedback_rate_limiter']
    staff_feedback_read_key = dependencies['staff_feedback_read_key']

    @router.get("/dashboard/staff-feedback")
    async def staff_feedback_page(request: Request) -> Response:
        principal, error = await _auth(request)
        if error is not None or principal is None:
            return error or _plain_error(401, "authentication required")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")
        active_status, active_category, page = _staff_feedback_filters(request.query_params)
        try:
            focus_id = int(request.query_params.get("focus", ""))
        except ValueError:
            focus_id = 0
        items, counts, page, page_count = await asyncio.to_thread(
            store.load_staff_feedback_page,
            status=active_status,
            category=active_category,
            submitter_username=None if principal.is_admin else principal.username,
            page=page,
            focus_id=focus_id if 1 <= focus_id <= _MAX_SQLITE_INTEGER else None,
        )
        unread_revisions = {
            row["feedback_id"]: store.staff_feedback_reply_revision(row)
            for row in items if row["submitter_unread_reply"]
        } if not principal.is_admin else {}
        read_snapshot = ""
        if unread_revisions:
            snapshot = base64.urlsafe_b64encode(
                json.dumps(unread_revisions, separators=(",", ":")).encode(),
            ).decode("ascii")
            tag = _staff_feedback_read_tag(
                staff_feedback_read_key, principal.username, (active_status, active_category, page), snapshot,
            )
            read_snapshot = f"{snapshot}.{tag}"
        notice, notice_kind = STAFF_FEEDBACK_RESULT_NOTICES.get(
            request.query_params.get("result", "").strip().lower(),
            ("", "info"),
        )
        ann_status, auto_open_ann, clear_ann_cookie = _librarian_announcement_state(
            request, principal, store
        )
        open_counts = (
            _open_case_counts(store, principal)
            if principal.has_permission(PERM_VIEW_WORKBENCH)
            else None
        )
        page_title = "馆员反馈" if principal.is_admin else "问题反馈"
        page_subtitle = (
            "" if principal.is_admin
            else "向管理员反馈 BUG（支持录屏演示流程）、申请工作权限或提出改进建议"
        )
        main = (
            _compact_page_head(title=page_title, subtitle=page_subtitle)
            + render_staff_feedback_page(
                items,
                counts=counts,
                is_admin=principal.is_admin,
                current_username=principal.username,
                active_status=active_status,
                active_category=active_category,
                page=page,
                page_count=page_count,
                notice=notice,
                notice_kind=notice_kind,
                unread_reply_ids=frozenset(unread_revisions),
                read_snapshot=read_snapshot,
            )
        )
        badge_cnt = counts["open" if principal.is_admin else "unread_reply"]
        resp = _response(
            _page_frame(
                principal=principal,
                active="staff_feedback",
                main=main,
                footer=page_title,
                script=STAFF_FEEDBACK_SCRIPT,
                theme=_theme_from_request(request),
                current_path=_current_path_from_request(
                    request, default="/dashboard/staff-feedback"
                ),
                open_case_counts=open_counts,
                staff_feedback_badge_count=badge_cnt,
                announcement_status=ann_status,
                auto_open_announcements=auto_open_ann,
                site_branding=_site_branding_from_request(request, store),
            ),
            headers=_STAFF_FEEDBACK_SECURITY_HEADERS,
        )
        if clear_ann_cookie:
            _clear_login_announce_cookie(resp)
        return resp

    @router.post("/dashboard/staff-feedback/mark-read")
    async def staff_feedback_mark_read(request: Request) -> Response:
        principal, error = await _auth(request)
        if error is not None or principal is None:
            return error or _plain_error(401, "authentication required")
        if principal.is_admin:
            return _plain_error(403, "librarian access required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await compat_dashboard._read_form(request, max_bytes=16 * 1024, max_fields=4)
        if form is None:
            return _plain_error(400, "invalid form")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")

        filters = _staff_feedback_filters(form, prefix="filter_")
        status, category, page = filters
        snapshot, separator, tag = form.get("read_snapshot", "").partition(".")
        if not snapshot or not separator:
            return _plain_error(400, "invalid feedback snapshot")
        expected = _staff_feedback_read_tag(staff_feedback_read_key, principal.username, filters, snapshot)
        if not hmac.compare_digest(expected.encode(), tag.encode()):
            return _redirect_staff_feedback("mark-read-stale", status=status, category=category, page=page)

        revisions = {
            int(fid): version for fid, version in json.loads(base64.urlsafe_b64decode(snapshot)).items()
        }
        await asyncio.to_thread(store.mark_staff_feedback_replies_seen, principal.username, revisions)
        return _redirect_staff_feedback("", status=status, category=category, page=page)

    @router.post("/dashboard/staff-feedback/submit")
    async def staff_feedback_submit(request: Request) -> Response:
        principal, error = await _auth(request)
        if error is not None or principal is None:
            return error or _plain_error(401, "authentication required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")

        wants_json = "application/json" in (request.headers.get("accept") or "").lower()

        def _submit_error(code: str, http_status: int) -> Response:
            msg, _ = STAFF_FEEDBACK_RESULT_NOTICES.get(code, ("提交失败，请稍后重试。", "error"))
            if wants_json:
                return JSONResponse(
                    {"ok": False, "result": code, "message": msg},
                    status_code=http_status,
                    headers=_SECURITY_HEADERS,
                )
            return _redirect_staff_feedback(code)

        if staff_feedback_rate_limiter.is_limited(client_ip="", username=principal.username):
            return _submit_error("rate-limited", 429)

        content_type = (request.headers.get("content-type") or "").strip().lower()
        uploads: list[tuple[str, bytes]] = []
        if content_type.startswith("multipart/form-data"):
            fields, raw_uploads, parse_status = await _read_multipart_uploads(
                request,
                max_bytes=compat_dashboard._MAX_STAFF_FEEDBACK_MULTIPART_BYTES,
                file_field="attachments",
            )
            if parse_status == 413:
                return _submit_error("too-large", 413)
            if parse_status != 200:
                return _plain_error(400, "invalid multipart form")
            for idx, (fname, payload_bytes) in enumerate(raw_uploads, start=1):
                clean_fname = (fname or "").strip()
                if not payload_bytes:
                    if clean_fname:
                        return _submit_error("unsupported-file", 400)
                    continue
                uploads.append((clean_fname or f"attachment-{idx}", payload_bytes))
        else:
            form = await compat_dashboard._read_form(request, max_bytes=_MAX_RICH_FORM_BYTES, max_fields=16)
            if form is None:
                return _plain_error(400, "invalid form")
            fields = form

        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")

        category = fields.get("category", "other").strip().lower()
        title = fields.get("title", "")
        content = fields.get("content", "")
        page_context = fields.get("page_context", "")

        title_clean = " ".join(title.split()).strip()
        content_clean = content.strip()
        if (
            category not in VALID_STAFF_FEEDBACK_CATEGORIES
            or not title_clean
            or len(title_clean) > 120
            or not content_clean
            or len(content_clean) > 4000
        ):
            return _submit_error("invalid", 400)

        if len(uploads) > STAFF_FEEDBACK_MAX_ATTACHMENTS:
            return _submit_error("too-many-files", 400)
        if sum(len(data) for _, data in uploads) > STAFF_FEEDBACK_MAX_TOTAL_BYTES:
            return _submit_error("too-large", 400)

        fb_media_store = getattr(store, "staff_feedback_media_store", None)
        if uploads and fb_media_store is None:
            return _submit_error("storage-unavailable", 503)

        def _persist_submission() -> dict[str, Any]:
            with store._lock:
                saved_records: list[dict[str, Any]] = []
                saved_storage_names: list[str] = []
                video_count = 0
                try:
                    for orig_name, data in uploads:
                        assert fb_media_store is not None
                        stored = fb_media_store.save_bytes(data, original_filename=orig_name, pending=True)
                        saved_storage_names.append(stored.storage_name)
                        if stored.kind == "video":
                            video_count += 1
                            if video_count > STAFF_FEEDBACK_MAX_VIDEOS:
                                raise MediaValidationError("too_many_videos")
                        saved_records.append(
                            {
                                "kind": stored.kind,
                                "original_filename": stored.original_filename,
                                "mime_type": stored.mime_type,
                                "byte_size": stored.byte_size,
                                "storage_name": stored.storage_name,
                                "sha256": stored.sha256,
                            }
                        )
                    feedback = store.create_staff_feedback(
                        category=category,
                        title=title,
                        content=content,
                        page_context=page_context,
                        submitter_username=principal.username,
                        submitter_display_name=principal.display_name,
                        attachments=saved_records,
                    )
                except Exception:
                    if fb_media_store is not None and saved_storage_names:
                        finish_pending_uploads(fb_media_store.root_dir, saved_storage_names, committed=False)
                    raise
                if fb_media_store is not None and saved_storage_names:
                    finish_pending_uploads(fb_media_store.root_dir, saved_storage_names, committed=True)
                return feedback

        try:
            created = await asyncio.to_thread(_persist_submission)
        except MediaValidationError as exc:
            err_code = str(exc)
            if err_code == "attachment_too_large":
                return _submit_error("too-large", 413)
            if err_code == "too_many_videos":
                return _submit_error("too-many-files", 400)
            if err_code == "media_dir_symlink_not_allowed":
                return _submit_error("storage-unavailable", 503)
            return _submit_error("unsupported-file", 400)
        except ValueError:
            return _submit_error("invalid", 400)

        staff_feedback_rate_limiter.record_failure(client_ip="", username=principal.username)
        fid = int(created["feedback_id"])
        att_cnt = len(created.get("attachments") or ())
        log_info(
            "dashboard",
            "staff_feedback.created",
            f"{principal.username} 提交馆员反馈 #{fid}（{category}，附件 {att_cnt} 个）：{created['title']}",
            flow_stage="馆员反馈 → 提交反馈",
            detail={
                "feedback_id": fid,
                "category": category,
                "attachment_count": att_cnt,
                "submitter": principal.username,
            },
            store=store,
        )
        redir_url = _staff_feedback_redirect_url("created", anchor_id=fid)
        if wants_json:
            ok_msg, _ = STAFF_FEEDBACK_RESULT_NOTICES["created"]
            return JSONResponse(
                {
                    "ok": True,
                    "feedback_id": fid,
                    "message": ok_msg,
                    "redirect_url": redir_url,
                },
                headers=_SECURITY_HEADERS,
            )
        return RedirectResponse(redir_url, status_code=303, headers=_SECURITY_HEADERS)

    @router.get("/dashboard/staff-feedback/attachments/{attachment_id}")
    async def serve_staff_feedback_attachment(
        request: Request, attachment_id: int
    ) -> Response:
        principal, error = await _auth(request)
        if error is not None or principal is None:
            return error or _plain_error(401, "authentication required")
        if (request.headers.get("sec-fetch-site") or "").strip().lower() == "cross-site":
            return _plain_error(403, "same-origin request required")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")
        if attachment_id < 1 or attachment_id > _MAX_SQLITE_INTEGER:
            return _plain_error(404, "not found")
        att = await asyncio.to_thread(store.get_staff_feedback_attachment, attachment_id)
        if att is None:
            return _plain_error(404, "not found")
        if not principal.is_admin and str(att.get("submitter_username") or "") != principal.username:
            return _plain_error(404, "not found")
        storage_name = str(att.get("storage_name") or "").strip()
        if not is_safe_staff_feedback_storage_name(storage_name):
            return _plain_error(404, "not found")
        fb_media_store = getattr(store, "staff_feedback_media_store", None)
        if fb_media_store is None or not hasattr(fb_media_store, "resolve_safe_path"):
            return _plain_error(404, "not found")
        file_path = await asyncio.to_thread(
            fb_media_store.resolve_safe_path, storage_name, feedback_id=att["feedback_id"]
        )
        if file_path is None:
            return _plain_error(404, "not found")

        kind = str(att.get("kind") or "file").strip().lower()
        stored_mime = str(att.get("mime_type") or "").strip().lower()
        head = await asyncio.to_thread(StaffFeedbackMediaStore.sniff_header, file_path, 128)
        if not head:
            return _plain_error(404, "not found")
        verified_mime = stored_mime
        if kind == "image":
            det = detect_image_mime(head)
            if det is None or det[0] != stored_mime:
                return _plain_error(404, "not found")
            verified_mime = det[0]
        elif kind == "video":
            det = detect_video_mime(head)
            if det is None or det[0] != stored_mime:
                return _plain_error(404, "not found")
            verified_mime = det[0]
        elif kind == "file":
            if stored_mime not in {
                "application/pdf",
                "text/plain",
                "text/csv",
                "application/json",
            }:
                return _plain_error(404, "not found")
            if stored_mime == "application/pdf" and not head.startswith(b"%PDF-"):
                return _plain_error(404, "not found")

        force_dl = request.query_params.get("download", "").strip() == "1"
        disposition = "attachment" if (kind == "file" or force_dl) else "inline"
        fallback_ext = Path(storage_name).suffix
        disp_header = _safe_content_disposition(
            disposition,
            str(att.get("original_filename") or ""),
            fallback_ext,
        )
        return FileResponse(
            path=str(file_path),
            media_type=verified_mime,
            headers={
                **_SECURITY_HEADERS,
                "Cache-Control": "no-store",
                "Content-Disposition": disp_header,
            },
        )

    @router.post("/dashboard/staff-feedback/{feedback_id}/delete")
    async def delete_or_withdraw_staff_feedback(
        request: Request, feedback_id: int
    ) -> Response:
        principal, error = await _auth(request)
        if error is not None or principal is None:
            return error or _plain_error(401, "authentication required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await compat_dashboard._read_form(request, max_bytes=4096, max_fields=8)
        if form is None:
            return _plain_error(400, "invalid form")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")
        filter_status, filter_cat, filter_page = _staff_feedback_filters(form, prefix="filter_")
        if feedback_id < 1 or feedback_id > _MAX_SQLITE_INTEGER:
            return _redirect_staff_feedback(
                "not-found", status=filter_status, category=filter_cat, page=filter_page,
            )
        if form.get("confirm", "").strip().lower() != "yes":
            return _redirect_staff_feedback(
                "invalid", status=filter_status, category=filter_cat, page=filter_page,
            )

        try:
            deleted, _ = await asyncio.to_thread(
                store.delete_staff_feedback,
                feedback_id,
                only_if_submitter=(None if principal.is_admin else principal.username),
                only_if_open=(not principal.is_admin),
            )
        except (OSError, sqlite3.Error):
            return _redirect_staff_feedback(
                "storage-unavailable", status=filter_status, category=filter_cat, page=filter_page,
            )
        if not deleted:
            return _redirect_staff_feedback(
                "not-found", status=filter_status, category=filter_cat, page=filter_page,
            )
        log_info(
            "dashboard",
            "staff_feedback.deleted" if principal.is_admin else "staff_feedback.withdrawn",
            f"{'管理员删除' if principal.is_admin else '馆员撤回'}反馈 #{feedback_id}",
            flow_stage="馆员反馈 → 删除反馈" if principal.is_admin else "馆员反馈 → 撤回反馈",
            detail={"feedback_id": feedback_id, "operator": principal.username},
            store=store,
        )
        return _redirect_staff_feedback(
            "deleted" if principal.is_admin else "withdrawn",
            status=filter_status,
            category=filter_cat,
            page=filter_page,
        )

    @router.post("/dashboard/admin/staff-feedback/{feedback_id}/update")
    async def admin_update_staff_feedback(
        request: Request, feedback_id: int
    ) -> Response:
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
        filter_status, filter_cat, filter_page = _staff_feedback_filters(form, prefix="filter_")
        if feedback_id < 1 or feedback_id > _MAX_SQLITE_INTEGER:
            return _redirect_staff_feedback(
                "not-found", status=filter_status, category=filter_cat, page=filter_page,
            )
        new_status = form.get("status", "").strip().lower()
        if new_status not in VALID_STAFF_FEEDBACK_STATUSES:
            return _redirect_staff_feedback(
                "invalid", status=filter_status, category=filter_cat, page=filter_page,
            )
        try:
            updated = await asyncio.to_thread(
                store.update_staff_feedback_admin,
                feedback_id,
                status=new_status,
                admin_reply=form.get("admin_reply", ""),
                operator_username=principal.username,
                operator_display_name=principal.display_name,
            )
        except ValueError:
            return _redirect_staff_feedback(
                "invalid", status=filter_status, category=filter_cat, page=filter_page,
            )
        if updated is None:
            return _redirect_staff_feedback(
                "not-found", status=filter_status, category=filter_cat, page=filter_page,
            )
        log_info(
            "dashboard",
            "staff_feedback.updated",
            f"管理员更新馆员反馈 #{feedback_id} 状态为 {new_status}",
            flow_stage="馆员反馈 → 处理与回复",
            detail={
                "feedback_id": feedback_id,
                "status": new_status,
                "has_reply": bool(updated.get("admin_reply")),
                "operator": principal.username,
            },
            store=store,
        )
        dest_status = (
            filter_status if (filter_status == "all" or filter_status == new_status) else "all"
        )
        return _redirect_staff_feedback(
            "updated",
            status=dest_status,
            category=filter_cat,
            anchor_id=feedback_id,
        )

    @router.post("/dashboard/admin/staff-feedback/{feedback_id}/delete")
    async def admin_delete_staff_feedback(
        request: Request, feedback_id: int
    ) -> Response:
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
        filter_status, filter_cat, filter_page = _staff_feedback_filters(form, prefix="filter_")
        if feedback_id < 1 or feedback_id > _MAX_SQLITE_INTEGER:
            return _redirect_staff_feedback(
                "not-found", status=filter_status, category=filter_cat, page=filter_page,
            )
        if form.get("confirm", "").strip().lower() != "yes":
            return _redirect_staff_feedback(
                "invalid", status=filter_status, category=filter_cat, page=filter_page,
            )
        try:
            deleted, _ = await asyncio.to_thread(store.delete_staff_feedback, feedback_id)
        except (OSError, sqlite3.Error):
            return _redirect_staff_feedback(
                "storage-unavailable", status=filter_status, category=filter_cat, page=filter_page,
            )
        if not deleted:
            return _redirect_staff_feedback(
                "not-found", status=filter_status, category=filter_cat, page=filter_page,
            )
        log_info(
            "dashboard",
            "staff_feedback.deleted",
            f"管理员删除馆员反馈 #{feedback_id}",
            flow_stage="馆员反馈 → 删除反馈",
            detail={"feedback_id": feedback_id, "operator": principal.username},
            store=store,
        )
        return _redirect_staff_feedback(
            "deleted", status=filter_status, category=filter_cat, page=filter_page,
        )
