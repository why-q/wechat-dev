from __future__ import annotations

import asyncio
from collections.abc import Sequence
import inspect
import threading
from typing import Any
from .media import (
    MediaValidationError,
    finish_pending_uploads,
    validate_image_bytes,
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
    _guard_staff_send,
)

class PipelineStaffMediaMixin:
    """Staff media methods for SupportPipeline."""

    @_guard_staff_send
    async def deliver_staff_image_reply(
        self,
        *,
        account_id: str,
        reader_id: str,
        trigger_ref_id: int | None,
        image_bytes: bytes,
        filename: str = "reply.png",
        operator_username: str = "",
        trigger_kind: str = "staff_dashboard_reply",
        seq: int | None = None,
        case_id: int | None = None,
        expected_department: str | None = None,
        expected_maintenance_epoch: int | None = None,
        reader_event_snapshot: int | None = None,
        batch_seqs: tuple[int, ...] | None = None,
    ) -> dict[str, Any]:
        """Validate, deliver via WeChat custom/send image API, and locally persist a staff image reply."""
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

        try:
            mime_type, _ext = validate_image_bytes(image_bytes, outbound_wechat_only=True)
        except MediaValidationError as exc:
            return {
                "ok": False,
                "status": "failed",
                "errcode": None,
                "errmsg": str(exc),
                "reply_id": None,
                "attachment_id": None,
            }
        if reader_event_snapshot is None:
            reader_event_snapshot = resolved_seq if trigger_kind == "staff_dashboard_reply" else self.store.latest_reader_event_seq(account_id, reader_id)

        def _record_reply(
            status: str, *, errmsg: str = "", errcode: int | None = None,
            duration_ms: int | None = None, delivery_mode: str = "direct_https",
        ) -> int:
            return self.store.record_outbound_reply(
                account_id=account_id,
                reader_id=reader_id,
                trigger_kind=trigger_kind,
                trigger_ref_id=trigger_ref_id,
                content="[图片回复]",
                delivery_mode=delivery_mode,
                status=status,
                errmsg=errmsg,
                errcode=errcode,
                duration_ms=duration_ms,
                operator_username=operator_username,
                msg_type="image",
                expected_maintenance_epoch=epoch,
                outbox_event_seq=resolved_seq,
                outbox_case_id=resolved_case_id,
                outbox_expected_department=expected_department,
                outbox_clear_ignored_seq=resolved_seq,
                outbox_reader_event_seq=reader_event_snapshot,
                batch_seqs=batch_seqs,
            )

        sender = self.send_image_fn
        if sender is None:
            reply_id = _record_reply("failed", errmsg="send_client_unavailable")
            if reply_id:
                log_error(
                    "outbound",
                    "outbound.failed",
                    "馆员图片回复发送失败：微信图片发送客户端未就绪",
                    flow_stage="微信出站 → 发送异常",
                    seq=resolved_seq,
                    case_id=resolved_case_id,
                    reply_id=reply_id,
                    detail={
                        "reason": "send_client_unavailable",
                        "msg_type": "image",
                        "trigger_kind": trigger_kind,
                        "operator": operator_username or "-",
                        "byte_size": len(image_bytes),
                        "mime_type": mime_type,
                        "reader_hash": reader_hash,
                    },
                    store=self.store,
                )
            return {
                "ok": False,
                "status": "failed",
                "reply_id": reply_id or None,
                "attachment_id": None,
                "errcode": None,
                "errmsg": "send_client_unavailable" if reply_id else "stale_reply_context",
            }

        send_guard = threading.Lock()
        cancelled = False
        reply_id: int | None = None

        def _before_send() -> bool:
            nonlocal reply_id
            with send_guard:
                if cancelled:
                    return False
                reply_id = _record_reply("sending")
                return bool(reply_id)

        try:
            if "before_send" in inspect.signature(sender).parameters:
                result = await self.run_staff_action_in_thread(
                    sender, reader_id, image_bytes, filename, mime_type, before_send=_before_send,
                )
            elif _before_send():
                result = await self.run_staff_action_in_thread(sender, reader_id, image_bytes, filename, mime_type)
            else:
                result = {"ok": False, "errmsg": "stale_reply_context"}
        except (Exception, asyncio.CancelledError) as exc:
            # Cancelling to_thread does not stop an upload already running in the worker.
            with send_guard:
                cancelled = isinstance(exc, asyncio.CancelledError)
            errmsg = type(exc).__name__
            status = "unknown" if reply_id else "failed"
            if reply_id:
                if not self.store.finish_outbound_reply(reply_id, status=status, errmsg=errmsg, expected_epoch=epoch):
                    reply_id = None
            elif reply_id is None:
                reply_id = _record_reply("failed", errmsg=errmsg)
            if reply_id:
                log_error(
                    "outbound",
                    "outbound.failed",
                    f"馆员图片回复微信送达状态未知：{errmsg}" if status == "unknown" else f"馆员图片上传异常：{errmsg}",
                    flow_stage="微信出站 → 送达状态未知" if status == "unknown" else "微信出站 → 发送异常",
                    seq=resolved_seq,
                    case_id=resolved_case_id,
                    reply_id=reply_id,
                    detail={
                        **format_exception_detail(exc, include_error_detail=False),
                        "status": status,
                        "msg_type": "image",
                        "trigger_kind": trigger_kind,
                        "operator": operator_username or "-",
                        "byte_size": len(image_bytes),
                        "mime_type": mime_type,
                        "reader_hash": reader_hash,
                    },
                    store=self.store,
                    also_stdlib=False,
                )
                _LOGGER.warning(
                    "Staff image reply interrupted: reply_id=%d ref_id=%s status=%s reason=%s",
                    reply_id,
                    trigger_ref_id if trigger_ref_id is not None else "-",
                    status,
                    errmsg,
                    extra={"_runtime_log_recorded": True},
                )
            if cancelled:
                raise
            return {
                "ok": False,
                "status": status,
                "reply_id": reply_id or None,
                "attachment_id": None,
                "errcode": None,
                "errmsg": errmsg,
            }

        ok = bool(result.get("ok"))
        errcode = result.get("errcode") if type(result.get("errcode")) is int else None
        errmsg = wechat_delivery_reason(ok=ok, errcode=errcode)
        duration_ms = result.get("duration_ms") if type(result.get("duration_ms")) is int else None
        delivery_mode = result.get("mode") if isinstance(result.get("mode"), str) else "direct_https"
        status = "sent" if ok else "failed"
        if not ok and errcode is None and result.get("errmsg") == "stale_reply_context":
            errmsg = "stale_reply_context"
        media_store = self.store.media_store

        def _finish_image_reply(rep_id: int) -> tuple[int | None, int | None]:
            with self.store._lock:
                if self.store.maintenance_epoch != epoch:
                    return None, None
                image_attachment: dict[str, Any] | None = None
                storage_names: tuple[str, ...] = ()
                if ok and media_store is not None:
                    wechat_media_id = ""
                    for media_key in ("wechat_media_id", "media_id"):
                        raw_media_id = result.get(media_key)
                        if isinstance(raw_media_id, str) and raw_media_id.strip():
                            wechat_media_id = raw_media_id.strip()
                            break
                    try:
                        stored = media_store.save_bytes(image_bytes, outbound_wechat_only=True, pending=True)
                        storage_names = (stored.storage_name,)
                        image_attachment = {
                            "mime_type": stored.mime_type,
                            "byte_size": stored.byte_size,
                            "storage_name": stored.storage_name,
                            "sha256": stored.sha256,
                            "wechat_media_id": wechat_media_id,
                        }
                    except Exception as exc:
                        log_warning(
                            "outbound",
                            "media.outbound_save_failed",
                            f"馆员图片回复已送达微信，但本地留存失败：{type(exc).__name__}",
                            flow_stage="馆员图片回复 → 本地留存异常",
                            seq=resolved_seq,
                            case_id=resolved_case_id,
                            detail=format_exception_detail(exc),
                            store=self.store,
                            also_stdlib=False,
                        )
                recorded = self.store.finish_outbound_reply(
                    rep_id,
                    delivery_mode=delivery_mode,
                    status=status,
                    errcode=errcode,
                    errmsg=errmsg,
                    duration_ms=duration_ms,
                    expected_epoch=epoch,
                    outbound_image=image_attachment,
                    batch_seqs=batch_seqs,
                )
                att_id: int | None = None
                if storage_names:
                    if recorded:
                        row = self.store._conn.execute(
                            "SELECT attachment_id FROM media_attachments WHERE reply_id = ? AND direction = 'outbound'",
                            (rep_id,),
                        ).fetchone()
                        att_id = int(row["attachment_id"]) if row is not None else None
                    finish_pending_uploads(media_store.root_dir, storage_names, committed=recorded)
                return (rep_id, att_id) if recorded else (None, None)

        attachment_id = None
        if reply_id is None:
            reply_id = _record_reply(
                status, errmsg=errmsg, errcode=errcode, duration_ms=duration_ms, delivery_mode=delivery_mode,
            )
        elif reply_id:
            if ok and media_store is not None:
                reply_id, attachment_id = await self.run_staff_action_in_thread(_finish_image_reply, reply_id)
            else:
                reply_id, attachment_id = _finish_image_reply(reply_id)
        delivery = {
            "ok": ok,
            "status": status,
            "reply_id": reply_id or None,
            "attachment_id": attachment_id,
            "errcode": errcode,
            "errmsg": errmsg,
            "duration_ms": duration_ms,
        }
        if not reply_id:
            return delivery
        if ok:
            log_info(
                "outbound",
                "outbound.sent",
                f"馆员图片回复微信出站成功（reply #{reply_id}）",
                flow_stage="馆员直复 → 微信图片出站成功",
                seq=resolved_seq,
                case_id=resolved_case_id,
                reply_id=reply_id,
                duration_ms=duration_ms,
                detail={
                    "msg_type": "image",
                    "attachment_id": attachment_id,
                    "mime_type": mime_type,
                    "byte_size": len(image_bytes),
                    "trigger_kind": trigger_kind,
                    "delivery_mode": delivery_mode,
                    "errcode": errcode,
                    "operator": operator_username or "-",
                    "reader_hash": reader_hash,
                },
                store=self.store,
                also_stdlib=False,
            )
        else:
            log_warning(
                "outbound",
                "outbound.rejected",
                f"馆员图片回复被微信接口拒收（errcode={errcode if errcode is not None else '-'}）",
                flow_stage="微信出站 → 接口拒收",
                seq=resolved_seq,
                case_id=resolved_case_id,
                reply_id=reply_id,
                duration_ms=duration_ms,
                detail={
                    "msg_type": "image",
                    "errcode": errcode,
                    "reason": errmsg,
                    "trigger_kind": trigger_kind,
                    "delivery_mode": delivery_mode,
                    "operator": operator_username or "-",
                    "byte_size": len(image_bytes),
                    "mime_type": mime_type,
                    "reader_hash": reader_hash,
                },
                store=self.store,
                also_stdlib=False,
            )
        _LOGGER.info(
            "Staff image reply finished: reply_id=%d attachment_id=%s ref_id=%s ok=%s errcode=%s duration_ms=%s",
            reply_id,
            attachment_id if attachment_id is not None else "-",
            trigger_ref_id if trigger_ref_id is not None else "-",
            str(ok).lower(),
            errcode if errcode is not None else "-",
            duration_ms if duration_ms is not None else "-",
            extra={"_runtime_log_recorded": True},
        )
        return delivery

    async def deliver_staff_multimodal_reply(
        self,
        *,
        account_id: str,
        reader_id: str,
        trigger_ref_id: int | None,
        text: str = "",
        image_bytes: bytes | None = None,
        image_filename: str = "reply.png",
        images: Sequence[tuple[str, bytes]] | None = None,
        operator_username: str = "",
        trigger_kind: str = "staff_dashboard_reply",
        seq: int | None = None,
        case_id: int | None = None,
        expected_department: str | None = None,
        batch_seqs: tuple[int, ...] | None = None,
        reader_event_snapshot: int | None = None,
    ) -> dict[str, Any]:
        """Deliver an optional staff text message followed by zero or more staff image messages."""
        clean_text = (text or "").strip()
        has_text = bool(clean_text)
        if images is not None:
            image_items = [
                (str(fname or "").strip() or "reply.png", bytes(data))
                for fname, data in images
                if data
            ]
        elif image_bytes is not None:
            image_items = [(image_filename or "reply.png", image_bytes)]
        else:
            image_items = []
        expected_count = (1 if has_text else 0) + len(image_items)
        text_result: dict[str, Any] | None = None
        image_results: list[dict[str, Any]] = []
        errs: list[str] = []
        original_case_status: str | None = None
        sent_count = 0
        unknown_count = 0
        partial_sent = False
        reply_case_id = (case_id or trigger_ref_id) if trigger_kind == "staff_case_reply" else None
        if not expected_count:
            errs.append("empty_reply")
        else:
            if reader_event_snapshot is None:
                reader_event_snapshot = (
                    (seq or trigger_ref_id) if trigger_kind == "staff_dashboard_reply"
                    else self.store.latest_reader_event_seq(account_id, reader_id)
                )
            async with self.staff_reply_context(account_id, reader_id) as epoch:
                if epoch is None:
                    errs.append("stale_reply_context")
                else:
                    if reply_case_id is not None:
                        target = self.store.get_staff_case_target(reply_case_id)
                        if target is not None:
                            original_case_status = str(target.get("status") or "")
                    if has_text:
                        text_result = await self.deliver_staff_reply(
                            account_id=account_id,
                            reader_id=reader_id,
                            trigger_ref_id=trigger_ref_id,
                            content=clean_text,
                            operator_username=operator_username,
                            trigger_kind=trigger_kind,
                            seq=seq,
                            case_id=case_id,
                            expected_department=expected_department,
                            expected_maintenance_epoch=epoch,
                            reader_event_snapshot=reader_event_snapshot,
                            batch_seqs=batch_seqs,
                        )
                    last_result = text_result
                    for img_fname, img_data in image_items:
                        if batch_seqs is not None and last_result and last_result.get("errmsg") == "stale_reply_context":
                            break
                        img_res = await self.deliver_staff_image_reply(
                            account_id=account_id,
                            reader_id=reader_id,
                            trigger_ref_id=trigger_ref_id,
                            image_bytes=img_data,
                            filename=img_fname,
                            operator_username=operator_username,
                            trigger_kind=trigger_kind,
                            seq=seq,
                            case_id=case_id,
                            expected_department=expected_department,
                            expected_maintenance_epoch=epoch,
                            reader_event_snapshot=reader_event_snapshot,
                            batch_seqs=batch_seqs,
                        )
                        image_results.append(img_res)
                        last_result = img_res

                    sent_count = (
                        (1 if (text_result is not None and text_result.get("ok")) else 0)
                        + sum(1 for item in image_results if item.get("ok"))
                    )
                    unknown_count = (
                        (1 if text_result is not None and text_result.get("status") == "unknown" else 0)
                        + sum(1 for item in image_results if item.get("status") == "unknown")
                    )
                    partial_sent = 0 < sent_count < expected_count
                    if (
                        partial_sent
                        and unknown_count == 0
                        and original_case_status == "open"
                        and reply_case_id is not None
                    ):
                        with self.store._lock, self.store._conn:
                            self.store._conn.execute(
                                "UPDATE staff_cases SET status = 'open' WHERE case_id = ? AND status = 'replied'",
                                (reply_case_id,),
                            )

        ok = expected_count > 0 and sent_count == expected_count

        if text_result is not None and not text_result.get("ok"):
            errs.append(str(text_result.get("errmsg") or "text_send_failed"))
        for item in image_results:
            if not item.get("ok"):
                errs.append(str(item.get("errmsg") or "image_send_failed"))
        return {
            "ok": ok,
            "status": "sent" if ok else "unknown" if unknown_count else "failed",
            "partial_sent": partial_sent,
            "sent_count": sent_count,
            "unknown_count": unknown_count,
            "expected_count": expected_count,
            "text_result": text_result,
            "image_result": image_results[0] if image_results else None,
            "image_results": image_results,
            "errmsg": "; ".join(e for e in errs if e),
        }
