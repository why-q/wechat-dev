"""Register dashboard routes for inbox actions in declaration order."""

from __future__ import annotations

from .filters import FEEDBACK_RECEIVED_REPLY
from .auth import (
    PERM_CLOSE_CASE,
    PERM_REPLY_READER,
)
from fastapi import Request
from fastapi.responses import Response
from .dashboard_page_support import (
    _MAX_SQLITE_INTEGER,
    _inbox_batch_seqs,
)
from .dashboard_request_utils import (
    _active_template_catalog,
    _csrf_valid,
    _librarian_redirect_kwargs,
    _redirect_librarian,
)
from .dashboard_security import (
    _plain_error,
    _store_from_request,
)
import asyncio

def register_routes(router, dependencies):
    from . import dashboard as compat_dashboard

    _auth = dependencies['_auth']
    _reschedule_detached_batch = dependencies['_reschedule_detached_batch']
    router = dependencies['router']
    settings = dependencies['settings']

    @router.post("/dashboard/librarian/inbox/{event_seq}/to-feedback")
    async def convert_inbox_to_feedback(request: Request, event_seq: int) -> Response:
        pipeline = getattr(request.app.state, "support_pipeline", None)
        store = _store_from_request(request)
        epoch = pipeline.staff_reply_epoch() if store is not None else None
        principal, error = await _auth(
            request,
            required_permission=PERM_CLOSE_CASE,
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
        if event_seq < 1 or event_seq > _MAX_SQLITE_INTEGER:
            return _redirect_librarian("invalid", **redir_kw)

        send_receipt = form.get("send_receipt", "").strip().lower() == "yes"
        if send_receipt and not principal.has_permission(PERM_REPLY_READER):
            return _plain_error(403, "reply permission required")
        if epoch is None:
            return _redirect_librarian("not-found", **redir_kw)

        target = store.get_inbox_event_target(event_seq)
        if target is None:
            return _redirect_librarian("not-found", **redir_kw)
        reader = (target["account_id"], target["reader_id"])
        reply_context = (
            pipeline.staff_reply_context(*reader, expected_epoch=epoch) if send_receipt
            else pipeline.reader_reply_locks.acquire(*reader)
        )
        async with reply_context as admitted_epoch:
            if send_receipt and admitted_epoch is None:
                return _redirect_librarian("not-found", **redir_kw)
            receipt_text = ""
            if send_receipt:
                tpl_cat = _active_template_catalog(request, store)
                receipt_text = (
                    (tpl_cat.get_reply("feedback") if tpl_cat is not None else "")
                    or store.get_builtin_template_overrides().get("feedback")
                    or FEEDBACK_RECEIVED_REPLY
                )
            converted = await asyncio.to_thread(
                store.convert_inbound_event_to_feedback,
                event_seq,
                batch_seqs=_inbox_batch_seqs(form),
                operator_username=principal.username,
                receipt_text=receipt_text or None,
                expected_maintenance_epoch=admitted_epoch if send_receipt else epoch,
            )
            if converted is None:
                return _redirect_librarian("not-found", **redir_kw)
            _reschedule_detached_batch(pipeline, converted)
            if not send_receipt:
                return _redirect_librarian(
                    "inbox-already-feedback" if converted.get("already_existed") else "inbox-to-feedback",
                    **redir_kw,
                )
            receipt_reply_id = converted.get("receipt_reply_id")
            receipt_status = converted.get("receipt_status")
            if receipt_reply_id is None:
                return _redirect_librarian("inbox-already-feedback", **redir_kw)
            if receipt_status == "sent":
                return _redirect_librarian(
                    "inbox-already-feedback" if converted.get("already_existed") else "inbox-to-feedback-sent",
                    **redir_kw,
                )
            if receipt_status in {"unknown", "sending"}:
                return _redirect_librarian("send-unknown", **redir_kw)
            if receipt_status == "failed":
                return _redirect_librarian("inbox-feedback-receipt-failed", **redir_kw)
            delivery = await pipeline.deliver_pending_feedback_receipt(
                int(receipt_reply_id), expected_maintenance_epoch=admitted_epoch,
            )
            if not delivery.get("ok"):
                return _redirect_librarian(
                    "send-unknown" if delivery.get("status") == "unknown"
                    else "inbox-feedback-receipt-failed",
                    **redir_kw,
                )
        return _redirect_librarian("inbox-to-feedback-sent", **redir_kw)

    @router.post("/dashboard/librarian/inbox/{event_seq}/to-staff")
    async def escalate_inbox_to_staff(request: Request, event_seq: int) -> Response:
        pipeline = getattr(request.app.state, "support_pipeline", None)
        epoch = pipeline.staff_reply_epoch() if pipeline is not None else None
        principal, error = await _auth(
            request,
            required_permission=PERM_CLOSE_CASE,
        )
        if error is not None or principal is None:
            return error or _plain_error(403, "permission denied")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await compat_dashboard._read_form(request, max_bytes=8192, max_fields=16)
        if form is None:
            return _plain_error(400, "invalid form")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")

        redir_kw = _librarian_redirect_kwargs(form, request.query_params)
        batch_seqs = _inbox_batch_seqs(form)
        if event_seq < 1 or event_seq > _MAX_SQLITE_INTEGER or batch_seqs == ():
            return _redirect_librarian("invalid", **redir_kw)

        if epoch is None:
            return _redirect_librarian("not-found", **redir_kw)
        target = store.get_inbox_event_target(event_seq, batch_seqs=batch_seqs)
        if target is None:
            return _redirect_librarian("not-found", **redir_kw)
        async with pipeline.staff_reply_context(target["account_id"], target["reader_id"], epoch) as admitted:
            if admitted is None:
                return _redirect_librarian("not-found", **redir_kw)
            if not principal.is_admin and not store.can_access_inbox_event(event_seq, principal.department or "", write=True):
                return _plain_error(404, "not found")
            escalated = await asyncio.to_thread(
                store.escalate_inbound_event_to_staff_case,
                event_seq,
                operator_username=principal.username,
                expected_department=None if principal.is_admin else (principal.department or ""),
                batch_seqs=batch_seqs,
            )
        if escalated is None:
            return _redirect_librarian("not-found", **redir_kw)
        return _redirect_librarian(
            "inbox-already-staff" if escalated.get("already_existed") else "inbox-to-staff",
            **redir_kw,
        )
