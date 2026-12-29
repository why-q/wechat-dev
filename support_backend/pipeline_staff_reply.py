from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from concurrent.futures import Future
import contextlib
from contextvars import copy_context
from functools import partial
from typing import (
    Any,
    Callable,
)
from .runtime_logs import (
    format_exception_detail,
    log_error,
    log_info,
    log_warning,
    mask_reader_id,
)
from .shared import wechat_delivery_reason
from .pipeline_support import (
    _LOGGER,
    _T,
    _guard_staff_send,
)

class PipelineStaffReplyMixin:
    """Staff reply methods for SupportPipeline."""

    def staff_reply_epoch(self) -> int | None:
        """Snapshot history for a new send only when maintenance is idle."""
        with self._staff_send_guard:
            return None if self._history_maintenance_active else self.store.maintenance_epoch

    @contextlib.asynccontextmanager
    async def staff_reply_context(
        self, account_id: str, reader_id: str, expected_epoch: int | None = None,
    ) -> AsyncIterator[int | None]:
        """Hold the reader's send context through delivery and local settlement."""
        key = (asyncio.current_task(), account_id, reader_id)
        with self._staff_send_guard:
            active = self._staff_send_epochs.get(key)
        if active is not None:
            active_epoch, _completion = active
            yield active_epoch if expected_epoch in (None, active_epoch) else None
            return
        epoch = self.staff_reply_epoch()
        if epoch is None or (expected_epoch is not None and expected_epoch != epoch):
            yield None
            return
        async with self.reader_reply_locks.acquire(account_id, reader_id):
            completion = None
            with self._staff_send_guard:
                if not self._history_maintenance_active and self.store.maintenance_epoch == epoch:
                    completion = Future[None]()
                    self._staff_send_epochs[key] = (epoch, completion)
                    self._pending_staff_sends[completion] = None
            if completion is None:
                yield None
                return
            try:
                yield epoch
            finally:
                with self._staff_send_guard:
                    pending = self._pending_staff_sends.get(completion)
                    self._staff_send_epochs.pop(key, None)
                    if pending is None:
                        self._pending_staff_sends.pop(completion, None)
                if pending is not None:
                    self.reader_reply_locks.defer_release(account_id, reader_id, completion)
                elif not completion.done():
                    completion.set_result(None)

    async def run_staff_action_in_thread(
        self, fn: Callable[..., _T], /, *args: Any,
        on_cancelled_finish: Callable[[], object] | None = None, **kwargs: Any,
    ) -> _T:
        call = partial(copy_context().run, fn, *args, **kwargs)
        worker = asyncio.get_running_loop().run_in_executor(None, call)
        task = asyncio.current_task()
        with self._staff_send_guard:
            active_key = next((key for key in self._staff_send_epochs if key[0] is task), None)
            active = self._staff_send_epochs.get(active_key) if active_key is not None else None
            completion = active[1] if active is not None else Future[None]()
            self._pending_staff_sends[completion] = worker
        try:
            result = await asyncio.shield(worker)
        except asyncio.CancelledError:
            # Keep the active reader context until the transport and cancellation settlement finish.
            def finish(result: asyncio.Future[_T]) -> None:
                try:
                    if not result.cancelled():
                        result.exception()
                    # Startup recovery settles interrupted sends after shutdown.
                    if on_cancelled_finish is not None and not self._stop_requested:
                        on_cancelled_finish()
                finally:
                    with self._staff_send_guard:
                        self._pending_staff_sends.pop(completion, None)
                    completion.set_result(None)

            worker.add_done_callback(finish)
            raise
        except BaseException:
            with self._staff_send_guard:
                if active is not None:
                    self._pending_staff_sends[completion] = None
                else:
                    self._pending_staff_sends.pop(completion, None)
                    if not completion.done():
                        completion.set_result(None)
            raise
        else:
            with self._staff_send_guard:
                if completion not in self._pending_staff_sends:
                    return result
                if active is not None:
                    self._pending_staff_sends[completion] = None
                else:
                    self._pending_staff_sends.pop(completion, None)
                    completion.set_result(None)
            return result

    async def deliver_pending_feedback_receipt(
        self, reply_id: int, *, expected_maintenance_epoch: int,
    ) -> dict[str, Any]:
        """Claim and send one durable feedback receipt through the staff direct-reply path."""
        pending = await asyncio.to_thread(self.store.get_feedback_receipt_reply, reply_id)
        if pending is None:
            return {"ok": False, "status": "failed", "reply_id": None, "errmsg": "receipt_not_found"}
        status = str(pending["status"])
        if status != "pending":
            return {
                "ok": status == "sent", "status": status, "reply_id": int(reply_id),
                "errmsg": "" if status == "sent" else str(pending.get("errmsg") or status),
            }
        return await self.deliver_staff_reply(
            account_id=str(pending["account_id"]), reader_id=str(pending["reader_id"]),
            trigger_ref_id=int(pending["trigger_ref_id"]), content=str(pending["content"]),
            operator_username=str(pending["operator_username"] or ""),
            trigger_kind="staff_feedback_receipt", seq=int(pending["outbox_event_seq"]),
            expected_maintenance_epoch=expected_maintenance_epoch, pending_reply_id=int(reply_id),
        )

    @_guard_staff_send
    async def deliver_staff_reply(
        self,
        *,
        account_id: str,
        reader_id: str,
        trigger_ref_id: int | None,
        content: str,
        operator_username: str = "",
        trigger_kind: str = "staff_dashboard_reply",
        seq: int | None = None,
        case_id: int | None = None,
        expected_department: str | None = None,
        expected_maintenance_epoch: int | None = None,
        reader_event_snapshot: int | None = None,
        pending_reply_id: int | None = None,
        batch_seqs: tuple[int, ...] | None = None,
    ) -> dict[str, Any]:
        """Send an explicit librarian reply directly via custom/send, bypassing auto-reply allowlist gating."""
        resolved_case_id = (case_id or trigger_ref_id) if trigger_kind == "staff_case_reply" else None
        resolved_seq = (
            seq
            if type(seq) is int
            else (
                trigger_ref_id
                if trigger_kind == "staff_dashboard_reply" and type(trigger_ref_id) is int
                else None
            )
        )
        reader_hash = mask_reader_id(reader_id)
        epoch = self.store.maintenance_epoch if expected_maintenance_epoch is None else expected_maintenance_epoch
        sender = self.send_text_fn
        if pending_reply_id is None:
            if reader_event_snapshot is None:
                reader_event_snapshot = resolved_seq if trigger_kind == "staff_dashboard_reply" else self.store.latest_reader_event_seq(account_id, reader_id)
            reply_id = self.store.record_outbound_reply(
                account_id=account_id,
                reader_id=reader_id,
                trigger_kind=trigger_kind,
                trigger_ref_id=trigger_ref_id,
                content=content,
                delivery_mode="direct_https",
                status="sending" if sender is not None else "failed",
                errmsg="" if sender is not None else "send_client_unavailable",
                operator_username=operator_username,
                expected_maintenance_epoch=epoch,
                outbox_event_seq=resolved_seq,
                outbox_case_id=resolved_case_id,
                outbox_expected_department=expected_department,
                outbox_clear_ignored_seq=resolved_seq,
                outbox_reader_event_seq=reader_event_snapshot,
                batch_seqs=batch_seqs,
            )
        else:
            claimed = self.store.claim_feedback_receipt(pending_reply_id, epoch)
            if claimed is None:
                current = self.store.get_feedback_receipt_reply(pending_reply_id)
                current_status = str(current["status"]) if current is not None else "failed"
                return {
                    "ok": current_status == "sent", "status": current_status,
                    "reply_id": pending_reply_id if current is not None else None,
                    "errcode": None,
                    "errmsg": "" if current_status == "sent" else str(current.get("errmsg") or current_status) if current else "receipt_not_found",
                }
            reply_id = int(claimed["reply_id"])
            if claimed["status"] != "sending":
                return {
                    "ok": False, "status": str(claimed["status"]), "reply_id": reply_id,
                    "errcode": None, "errmsg": str(claimed.get("errmsg") or claimed["status"]),
                }
            content = str(claimed["content"])
            trigger_ref_id = int(claimed["trigger_ref_id"])
            operator_username = str(claimed["operator_username"] or "")
            resolved_seq = int(claimed["outbox_event_seq"])
        if not reply_id:
            return {"ok": False, "status": "failed", "reply_id": None, "errcode": None, "errmsg": "stale_reply_context"}
        if sender is None:
            if pending_reply_id is not None:
                self.store.finish_outbound_reply(
                    reply_id, status="failed", errmsg="send_client_unavailable", expected_epoch=epoch,
                )
            log_error(
                "outbound",
                "outbound.failed",
                "馆员直复发送失败：微信发送客户端未就绪",
                flow_stage="微信出站 → 发送异常",
                seq=resolved_seq,
                case_id=resolved_case_id,
                reply_id=reply_id,
                detail={
                    "reason": "send_client_unavailable",
                    "trigger_kind": trigger_kind,
                    "operator": operator_username or "-",
                    "reply_len": len(content),
                    "reader_hash": reader_hash,
                },
                store=self.store,
            )
            return {
                "ok": False,
                "status": "failed",
                "reply_id": reply_id,
                "errcode": None,
                "errmsg": "send_client_unavailable",
            }
        try:
            result = await self.run_staff_action_in_thread(sender, reader_id, content)
        except (Exception, asyncio.CancelledError) as exc:
            errmsg = type(exc).__name__
            recorded = self.store.finish_outbound_reply(reply_id, status="unknown", errmsg=errmsg, expected_epoch=epoch)
            if recorded:
                log_error(
                    "outbound",
                    "outbound.failed",
                    f"馆员直复微信送达状态未知：{errmsg}",
                    flow_stage="微信出站 → 送达状态未知",
                    seq=resolved_seq,
                    case_id=resolved_case_id,
                    reply_id=reply_id,
                    detail={
                        **format_exception_detail(exc, include_error_detail=False),
                        "status": "unknown",
                        "trigger_kind": trigger_kind,
                        "operator": operator_username or "-",
                        "reply_len": len(content),
                        "reader_hash": reader_hash,
                    },
                    store=self.store,
                    also_stdlib=False,
                )
                _LOGGER.warning(
                    "Staff dashboard reply unconfirmed: reply_id=%d ref_id=%s reason=%s",
                    reply_id,
                    trigger_ref_id if trigger_ref_id is not None else "-",
                    errmsg,
                    extra={"_runtime_log_recorded": True},
                )
            if isinstance(exc, asyncio.CancelledError):
                raise
            return {
                "ok": False,
                "status": "unknown",
                "reply_id": reply_id if recorded else None,
                "errcode": None,
                "errmsg": errmsg,
            }

        ok = bool(result.get("ok"))
        errcode = result.get("errcode") if type(result.get("errcode")) is int else None
        errmsg = wechat_delivery_reason(ok=ok, errcode=errcode)
        duration_ms = result.get("duration_ms") if type(result.get("duration_ms")) is int else None
        delivery_mode = result.get("mode") if isinstance(result.get("mode"), str) else "direct_https"
        status = "sent" if ok else "failed"
        recorded = self.store.finish_outbound_reply(
            reply_id,
            delivery_mode=delivery_mode,
            status=status,
            errcode=errcode,
            errmsg=errmsg,
            duration_ms=duration_ms,
            expected_epoch=epoch,
            batch_seqs=batch_seqs,
        )
        delivery = {
            "ok": ok,
            "status": status,
            "reply_id": reply_id if recorded else None,
            "errcode": errcode,
            "errmsg": errmsg,
            "duration_ms": duration_ms,
        }
        if not recorded:
            return delivery
        if ok:
            log_info(
                "outbound",
                "outbound.sent",
                f"馆员直复微信出站成功（reply #{reply_id}）",
                flow_stage="馆员直复 → 微信出站成功",
                seq=resolved_seq,
                case_id=resolved_case_id,
                reply_id=reply_id,
                duration_ms=duration_ms,
                detail={
                    "trigger_kind": trigger_kind,
                    "delivery_mode": delivery_mode,
                    "errcode": errcode,
                    "operator": operator_username or "-",
                    "reply_len": len(content),
                    "reader_hash": reader_hash,
                },
                store=self.store,
                also_stdlib=False,
            )
        else:
            log_warning(
                "outbound",
                "outbound.rejected",
                f"馆员直复被微信接口拒收（errcode={errcode if errcode is not None else '-'}）",
                flow_stage="微信出站 → 接口拒收",
                seq=resolved_seq,
                case_id=resolved_case_id,
                reply_id=reply_id,
                duration_ms=duration_ms,
                detail={
                    "errcode": errcode,
                    "reason": errmsg,
                    "trigger_kind": trigger_kind,
                    "delivery_mode": delivery_mode,
                    "operator": operator_username or "-",
                    "reply_len": len(content),
                    "reader_hash": reader_hash,
                },
                store=self.store,
                also_stdlib=False,
            )
        _LOGGER.info(
            "Staff dashboard reply finished: reply_id=%d ref_id=%s ok=%s errcode=%s duration_ms=%s",
            reply_id,
            trigger_ref_id if trigger_ref_id is not None else "-",
            str(ok).lower(),
            errcode if errcode is not None else "-",
            duration_ms if duration_ms is not None else "-",
            extra={"_runtime_log_recorded": True},
        )
        return delivery
