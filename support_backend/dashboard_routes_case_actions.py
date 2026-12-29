"""Register dashboard routes for case actions in declaration order."""

from __future__ import annotations

from typing import Any
from .auth import (
    DEPARTMENT_LABELS,
    PERM_CLOSE_CASE,
)
from .db import (
    IgnoreConfirmationRequired,
    StaleIgnoreConfirmation,
)
from fastapi import Request
from fastapi.responses import Response
from .dashboard_page_support import (
    _MAX_SQLITE_INTEGER,
    _inbox_batch_seqs,
)
from .dashboard_request_utils import (
    _csrf_valid,
    _librarian_redirect_kwargs,
    _redirect_librarian,
    _valid_resolution_note,
)
from .dashboard_security import (
    _plain_error,
    _store_from_request,
)
from .runtime_logs import log_info

def register_routes(router, dependencies):
    from . import dashboard as compat_dashboard

    _auth = dependencies['_auth']
    _request_history_epoch = dependencies['_request_history_epoch']
    router = dependencies['router']
    settings = dependencies['settings']

    async def _transfer(request: Request, identifier: int, *, inbox: bool) -> Response:
        pipeline = getattr(request.app.state, "support_pipeline", None)
        epoch = pipeline.staff_reply_epoch() if pipeline is not None else None
        principal, error = await _auth(request, required_permission=PERM_CLOSE_CASE)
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
        batch_seqs = _inbox_batch_seqs(form) if inbox else None
        destination = form.get("target_department", "").strip()
        reason = form.get("reason", "").strip()
        source = form.get("expected_department", "").strip()
        try:
            expected_version = int(form.get("expected_version", ""))
        except ValueError:
            return _redirect_librarian("invalid", **redir_kw)
        if (identifier < 1 or identifier > _MAX_SQLITE_INTEGER or destination not in DEPARTMENT_LABELS
            or source not in DEPARTMENT_LABELS or not 0 <= expected_version <= _MAX_SQLITE_INTEGER
            or not _valid_resolution_note(reason) or batch_seqs == ()):
            return _redirect_librarian("invalid", **redir_kw)
        if epoch is None:
            return _redirect_librarian("not-found", **redir_kw)
        target = store.get_inbox_event_target(identifier, batch_seqs=batch_seqs) if inbox else store.get_staff_case_target(identifier)
        if target is None:
            return _redirect_librarian("not-found", **redir_kw)
        async with pipeline.staff_reply_context(target["account_id"], target["reader_id"], epoch) as admitted:
            if admitted is None:
                return _redirect_librarian("not-found", **redir_kw)
            target = store.get_inbox_event_target(identifier, batch_seqs=batch_seqs) if inbox else store.get_staff_case_target(identifier)
            if target is None:
                return _redirect_librarian("not-found", **redir_kw)
            if not inbox and target.get("department") != source:
                return _redirect_librarian("not-found", **redir_kw)
            if not principal.is_admin and (not principal.department or principal.department != source):
                return _plain_error(404, "not found")
            if inbox and not principal.is_admin and not store.can_access_inbox_event(identifier, principal.department or "", write=True):
                return _plain_error(404, "not found")
            if source == "circulation":
                valid_move = destination != "circulation"
            else:
                valid_move = bool(source and destination == "circulation" and reason)
            if not valid_move:
                return _redirect_librarian("invalid", **redir_kw)
            transfer = store.transfer_inbox_event if inbox else store.transfer_staff_case
            moved = transfer(
                identifier, expected_department=source, target_department=destination,
                expected_version=expected_version,
                actor=principal.username, reason=reason, is_admin=principal.is_admin,
                **({"batch_seqs": batch_seqs} if inbox else {}),
            )
        return _redirect_librarian("transferred" if moved else "not-found", **redir_kw)

    @router.post("/dashboard/librarian/cases/{case_id}/transfer")
    async def transfer_case(request: Request, case_id: int) -> Response:
        return await _transfer(request, case_id, inbox=False)

    @router.post("/dashboard/librarian/inbox/{event_seq}/transfer")
    async def transfer_inbox(request: Request, event_seq: int) -> Response:
        return await _transfer(request, event_seq, inbox=True)

    @router.post("/dashboard/librarian/cases/{case_id}/close")
    async def close_case_from_dashboard(request: Request, case_id: int) -> Response:
        epoch = _request_history_epoch(request)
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
        if case_id < 1 or case_id > _MAX_SQLITE_INTEGER:
            return _redirect_librarian("invalid", **redir_kw)
        if form.get("confirm") != "yes":
            return _redirect_librarian("invalid", **redir_kw)
        resolution_note = form.get("resolution_note", "").strip()
        if not _valid_resolution_note(resolution_note):
            return _redirect_librarian("invalid", **redir_kw)

        target = store.get_staff_case_target(case_id)
        if target is None or target.get("status") not in ("open", "replied") or (not principal.is_admin and not store.can_access_case(case_id, principal.department or "")):
            return _redirect_librarian("not-found", **redir_kw)
        closed = store.apply_to_history(
            epoch, store.close_staff_case, case_id,
            resolution_note=resolution_note,
            closed_by=principal.username,
            expected_department=None if principal.is_admin else (principal.department or ""),
        )
        if closed is None or closed.status != "closed":
            return _redirect_librarian("not-found", **redir_kw)
        log_info(
            "case",
            "case.manual_closed",
            f"馆员手动结案工单 #{case_id}",
            flow_stage="馆员面板 → 手动结案",
            case_id=case_id,
            detail={"operator": principal.username, "has_note": bool(resolution_note)},
            store=store,
        )
        return _redirect_librarian("closed", **redir_kw)

    @router.post("/dashboard/librarian/cases/{case_id}/ignore")
    async def ignore_case_from_dashboard(request: Request, case_id: int) -> Response:
        epoch = _request_history_epoch(request)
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
        if case_id < 1 or case_id > _MAX_SQLITE_INTEGER:
            return _redirect_librarian("invalid", **redir_kw)
        reason = form.get("reason", "").strip()
        if not _valid_resolution_note(reason):
            return _redirect_librarian("invalid", **redir_kw)

        try:
            ignored = store.apply_to_history(
                epoch, store.ignore_staff_case, case_id,
                reason=reason,
                ignored_by=principal.username,
                ignore_version=form.get("ignore_version", "") if form.get("confirm") == "yes" else None,
                expected_department=None if principal.is_admin else (principal.department or ""),
            )
        except IgnoreConfirmationRequired:
            return _redirect_librarian("invalid", **redir_kw)
        except StaleIgnoreConfirmation:
            return _redirect_librarian("ignore-stale", **redir_kw)
        if ignored is None or ignored.status != "ignored":
            return _redirect_librarian("not-found", **redir_kw)
        log_info(
            "case",
            "case.ignored",
            f"馆员忽略工单 #{case_id}",
            flow_stage="馆员面板 → 忽略无需回复",
            case_id=case_id,
            detail={
                "operator": principal.username,
                "case_kind": ignored.case_kind,
                "has_reason": bool(reason),
            },
            store=store,
        )
        return _redirect_librarian("ignored", **redir_kw)

    @router.post("/dashboard/librarian/cases/{case_id}/restore")
    async def restore_case_from_dashboard(request: Request, case_id: int) -> Response:
        epoch = _request_history_epoch(request)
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
        if case_id < 1 or case_id > _MAX_SQLITE_INTEGER:
            return _redirect_librarian("invalid", **redir_kw)

        target = store.get_staff_case_target(case_id)
        if target is None or target.get("status") != "ignored" or (not principal.is_admin and not store.can_access_case(case_id, principal.department or "")):
            return _redirect_librarian("not-found", **redir_kw)
        try:
            restored = store.apply_to_history(
                epoch, store.restore_ignored_staff_case, case_id,
                ignore_version=form.get("ignore_version"),
                expected_department=None if principal.is_admin else (principal.department or ""),
            )
        except (IgnoreConfirmationRequired, StaleIgnoreConfirmation):
            return _redirect_librarian("restore-stale", **redir_kw)
        if restored is None or restored.status != "open":
            return _redirect_librarian("not-found", **redir_kw)
        log_info(
            "case",
            "case.restored",
            f"馆员恢复已忽略工单 #{case_id}",
            flow_stage="馆员面板 → 恢复待办",
            case_id=case_id,
            detail={"operator": principal.username},
            store=store,
        )
        return _redirect_librarian("restored", **redir_kw)

    def _reschedule_detached_batch(pipeline: Any, result: dict[str, Any]) -> None:
        batch_id = result.get("batch_id")
        if batch_id is None:
            return
        status = result["status"]
        if status == "open":
            pipeline.notify_scheduler()
        elif status == "processing" or (status == "flushed" and not pipeline.store.merge_enabled):
            # Emptying the active batch can unblock a queued batch for this reader.
            pipeline._cancel_batch_task(batch_id)
            pipeline._defer_immediate_batches(epoch=pipeline.store.maintenance_epoch, first_id=batch_id)

    @router.post("/dashboard/librarian/inbox/{event_seq}/ignore")
    async def ignore_inbox_from_dashboard(request: Request, event_seq: int) -> Response:
        return await _change_inbox_ignore(request, event_seq, ignored=True)

    @router.post("/dashboard/librarian/inbox/{event_seq}/restore")
    async def restore_inbox_from_dashboard(request: Request, event_seq: int) -> Response:
        return await _change_inbox_ignore(request, event_seq, ignored=False)

    async def _change_inbox_ignore(request: Request, event_seq: int, *, ignored: bool) -> Response:
        epoch = _request_history_epoch(request)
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
        if event_seq < 1 or event_seq > _MAX_SQLITE_INTEGER:
            return _redirect_librarian("invalid", **redir_kw)
        if not principal.is_admin and not store.can_access_inbox_event(event_seq, principal.department or "", write=True):
            return _plain_error(404, "not found")

        department = None if principal.is_admin else (principal.department or "")
        confirmed = form.get("confirm") == "yes"
        session = "session_version" in form
        try:
            if session:
                if not form["session_version"] or "batch_seqs" in form or "history_single" in form:
                    return _redirect_librarian("invalid", **redir_kw)
                result = store.apply_to_history(
                    epoch, store.set_inbox_session_ignored, event_seq,
                    session_version=form["session_version"], ignored=ignored, ignored_by=principal.username,
                    confirmed=confirmed, expected_department=department,
                )
            else:
                version = form.get("ignore_version")
                if ignored:
                    version = (version or "") if confirmed else None
                result = store.apply_to_history(
                    epoch, store.ignore_inbox_event if ignored else store.restore_ignored_inbox_event, event_seq,
                    require_unlinked=form.get("history_single") == "yes", batch_seqs=_inbox_batch_seqs(form),
                    ignore_version=version, expected_department=department,
                    **({"ignored_by": principal.username} if ignored else {}),
                )
        except IgnoreConfirmationRequired:
            return _redirect_librarian("invalid" if ignored else "restore-stale", **redir_kw)
        except StaleIgnoreConfirmation:
            return _redirect_librarian("ignore-stale" if ignored else "restore-stale", **redir_kw)
        if result is None:
            return _redirect_librarian("not-found", **redir_kw)
        if ignored:
            for batch in result["batches"] if session else (result,):
                _reschedule_detached_batch(request.app.state.support_pipeline, batch)
        action = "ignored" if ignored else "restored"
        label = "忽略" if ignored else "撤销忽略"
        case_key = action + "_case_id"
        log_info(
            "case", f"inbox.{action}", f"馆员{label}读者{'会话' if session else '私信'} #{event_seq}",
            flow_stage=f"馆员面板 → {label}私信", seq=event_seq, case_id=result.get(case_key),
            detail={"operator": principal.username, case_key: result.get(case_key),
                    "already_ignored": bool(result.get("already_ignored")), "session": session},
            store=store,
        )
        return _redirect_librarian(f"inbox-{action}", **redir_kw)
    dependencies['_reschedule_detached_batch'] = _reschedule_detached_batch
