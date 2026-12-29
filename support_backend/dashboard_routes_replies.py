"""Register dashboard routes for replies in declaration order."""

from __future__ import annotations

from fastapi import (
    BackgroundTasks,
    Request,
)
from .media import (
    MediaValidationError,
    validate_image_bytes,
)
from .auth import (
    PERM_DRAFT_PRESET,
    PERM_REPLY_READER,
)
from fastapi.responses import Response
from .dashboard_page_support import (
    _MAX_REPLY_IMAGES,
    _MAX_SQLITE_INTEGER,
    _inbox_batch_seqs,
    _reply_reader_event_snapshot,
)
from .dashboard_request_utils import (
    _active_policy_catalog,
    _active_preset_catalog,
    _active_prompt_catalog,
    _csrf_valid,
    _librarian_redirect_kwargs,
    _redirect_librarian,
    _resolve_preset_llm_fn,
    _valid_reply_text,
)
from .dashboard_uploads import (
    _librarian_delivery_error,
    _librarian_reply_response,
)
from .dashboard_security import (
    _plain_error,
    _store_from_request,
)

def register_routes(router, dependencies):
    from . import dashboard as compat_dashboard

    _auth = dependencies['_auth']
    _auto_scan_authorized = dependencies['_auto_scan_authorized']
    preset_generator_llm_fn = dependencies['preset_generator_llm_fn']
    router = dependencies['router']
    settings = dependencies['settings']

    @router.post("/dashboard/librarian/inbox/{event_seq}/reply")
    async def reply_inbox_from_dashboard(
        request: Request,
        event_seq: int,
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
        batch_seqs = _inbox_batch_seqs(fields)
        reader_event_snapshot = _reply_reader_event_snapshot(fields)
        if reader_event_snapshot is None:
            reader_event_snapshot = event_seq
        if (event_seq < 1 or event_seq > _MAX_SQLITE_INTEGER or batch_seqs == ()
                or reader_event_snapshot < event_seq):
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
        target = store.get_inbox_event_target(
            event_seq, batch_seqs=batch_seqs, reader_event_snapshot=reader_event_snapshot,
        )
        if target is None:
            return _reply_result("not-found")

        needed_quota = (1 if has_text else 0) + len(image_uploads)
        async with pipeline.staff_reply_context(target["account_id"], target["reader_id"], epoch) as admitted_epoch:
            if admitted_epoch is None:
                return _reply_result("not-found")
            target = store.get_inbox_event_target(
                event_seq, batch_seqs=batch_seqs, reader_event_snapshot=reader_event_snapshot,
            )
            if target is None:
                return _reply_result("not-found")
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
                trigger_ref_id=event_seq, text=reply_text, images=image_uploads,
                operator_username=principal.username, trigger_kind="staff_dashboard_reply",
                seq=event_seq, batch_seqs=batch_seqs, reader_event_snapshot=reader_event_snapshot,
            )
            if not delivery.get("ok"):
                if delivery.get("errmsg") == "stale_reply_context" and not delivery.get("sent_count"):
                    return _reply_result("not-found")
                return _librarian_delivery_error(delivery, _reply_result)

        will_scan_preset = (
            has_text
            and principal.has_permission(PERM_DRAFT_PRESET)
            and str(target.get("filter_category") or "").strip().lower() != "gray_enroll"
        )
        if will_scan_preset:
            catalog = _active_preset_catalog(request)
            question = str(target.get("content") or "")
            preset_source_case_id = (
                target["staff_case_id"] if principal.is_admin or target["department"] == principal.department else None
            )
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
                source_case_id=preset_source_case_id,
                source_event_seq=event_seq,
                llm_fn=_resolve_preset_llm_fn(request, preset_generator_llm_fn),
                prompt_catalog=_active_prompt_catalog(request, store),
                policy_catalog=_active_policy_catalog(request, store),
            )
        ok_msg = ""
        if has_images and not has_text:
            ok_msg = (
                f"已发送 {len(image_uploads)} 张微信图片回复。"
                if len(image_uploads) > 1
                else "微信图片回复已发送。"
            )
        elif will_scan_preset:
            ok_msg = "微信回复已发送，系统将自动检查是否可整理为常用模板。"
        return _reply_result("replied", message_override=ok_msg)

    @router.post("/dashboard/librarian/inbox/{event_seq}/shadow/{reply_id}/send")
    async def send_shadow_reply_from_dashboard(
        request: Request,
        event_seq: int,
        reply_id: int,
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
        form = await compat_dashboard._read_form(request, max_bytes=8192, max_fields=16)
        if form is None:
            return _plain_error(400, "invalid form")
        if pipeline is None or store is None:
            return _plain_error(503, "dashboard data unavailable")

        redir_kw = _librarian_redirect_kwargs(form, request.query_params)
        batch_seqs = _inbox_batch_seqs(form)
        if (
            event_seq < 1
            or event_seq > _MAX_SQLITE_INTEGER
            or reply_id < 1
            or reply_id > _MAX_SQLITE_INTEGER
            or batch_seqs == ()
            or form.get("confirm", "").strip() != "yes"
        ):
            return _redirect_librarian("invalid", **redir_kw)

        if epoch is None:
            return _redirect_librarian("not-found", **redir_kw)
        target = store.get_inbox_shadow_reply_target(event_seq, reply_id, batch_seqs=batch_seqs)
        if target is None:
            return _redirect_librarian("not-found", **redir_kw)

        expected_department = None if principal.is_admin else (principal.department or "")
        async with pipeline.staff_reply_context(target["account_id"], target["reader_id"], epoch) as admitted_epoch:
            if admitted_epoch is None:
                return _redirect_librarian("not-found", **redir_kw)
            fresh = store.get_inbox_shadow_reply_target(event_seq, reply_id, batch_seqs=batch_seqs)
            if fresh is None:
                return _redirect_librarian("not-found", **redir_kw)
            if fresh["status"] == "sent":
                return _redirect_librarian("shadow-already-sent", **redir_kw)
            if fresh["status"] != "shadow":
                return _redirect_librarian("not-found", **redir_kw)
            case_id = fresh["staff_case_id"]
            if fresh["trigger_kind"] == "campus_clarify" and expected_department is not None:
                if case_id is None or not store.can_access_case(case_id, expected_department):
                    return _plain_error(403, "permission denied")

            content = str(fresh["content"] or "").strip()
            if not content:
                return _redirect_librarian("invalid", **redir_kw)

            quota = store.get_reader_reply_quota(fresh["account_id"], fresh["reader_id"])
            if not quota.get("can_reply"):
                return _redirect_librarian("quota-blocked", **redir_kw)

            delivery = await pipeline.deliver_shadow_reply(
                reply_id=reply_id,
                account_id=fresh["account_id"],
                reader_id=fresh["reader_id"],
                trigger_kind=fresh["trigger_kind"],
                content=content,
                operator_username=principal.username,
                seq=event_seq,
                batch_id=fresh["batch_id"],
                case_id=case_id,
                expected_department=expected_department,
                batch_seqs=batch_seqs,
            )
            if not delivery.get("ok"):
                if delivery.get("status") == "permission_denied":
                    return _plain_error(403, "permission denied")
                if delivery.get("status") == "missing":
                    return _redirect_librarian("not-found", **redir_kw)
                if delivery.get("status") == "stale_reply_context":
                    return _redirect_librarian("shadow-stale", **redir_kw)
                code = "send-unknown" if delivery.get("status") == "unknown" else "send-failed"
                return _redirect_librarian(code, **redir_kw)
            if batch_seqs is None:
                store.clear_inbox_event_ignored(event_seq)

        return _redirect_librarian("shadow-sent", **redir_kw)
