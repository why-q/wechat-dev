from __future__ import annotations

import asyncio
import sqlite3
import threading
from .filters import HUMAN_HANDOFF_REPLY
from .media import (
    MediaValidationError,
    finish_pending_uploads,
)
from .runtime_logs import (
    format_exception_detail,
    log_info,
    log_warning,
    mask_reader_id,
)
from .pipeline_support import (
    _INBOUND_REPLY_TEMPLATES,
    _LOGGER,
)

class PipelineMediaMixin:
    """Media methods for SupportPipeline."""

    async def _recover_pending_inbound_replies(self, pending: list[sqlite3.Row], epoch: int) -> None:
        for work in pending:
            if self._stop_requested or epoch != self.store.maintenance_epoch:
                return
            await self._process_pending_inbound_reply(work, epoch)

    async def _process_pending_inbound_reply(self, work: sqlite3.Row, epoch: int) -> None:
        seq = work["event_seq"]
        kind = work["reply_kind"]
        trigger_kind = kind
        if kind in ("gray_enroll_added", "gray_enroll_removed"):
            trigger_kind = "gray_enroll"
            enrolled = kind == "gray_enroll_added"
            log_info(
                "filter", "gray.allowlist_updated",
                "已加入自动回复白名单" if enrolled else "已退出自动回复白名单",
                flow_stage="灰度口令 → 名单更新", seq=seq,
                detail={"enrolled": enrolled, "reader_hash": mask_reader_id(work["reader_id"])},
                store=self.store, also_stdlib=False,
            )
        ref_id = work["reply_ref_id"]
        await self.deliver_reply(
            account_id=work["account_id"],
            reader_id=work["reader_id"],
            trigger_kind=trigger_kind,
            trigger_ref_id=ref_id,
            content=HUMAN_HANDOFF_REPLY if kind == "fallback_staff" else self._resolve_template_reply(
                kind, _INBOUND_REPLY_TEMPLATES[kind],
            ),
            case_id=ref_id if kind in ("fallback_staff", "emergency") else None,
            seq=seq,
            inbound_epoch=epoch,
        )

    def _notify_inbound_media(self, epoch: int) -> None:
        self._media_pending_epoch = epoch
        self._start_inbound_media_worker()

    def _start_inbound_media_worker(self) -> None:
        epoch = self._media_pending_epoch
        if (
            self._loop is not None and not self._stop_requested and not self._media_paused
            and epoch is not None and not self._media_tasks and self._media_io is None
        ):
            self._start_media_task(epoch)

    def _start_media_task(self, epoch: int, *, event_seq: int | None = None) -> asyncio.Task[None]:
        task = asyncio.create_task(self._drain_inbound_media(epoch, event_seq), name="support-inbound-media")
        self._media_tasks.add(task)
        task.add_done_callback(self._media_task_done)
        return task

    def _media_task_done(self, task: asyncio.Task[None]) -> None:
        self._media_tasks.discard(task)
        self._start_inbound_media_worker()

    async def _drain_inbound_media(self, epoch: int, event_seq: int | None) -> None:
        try:
            if event_seq is not None:
                await self._run_inbound_media_download(epoch, event_seq=event_seq)
                return
            while not self._stop_requested:
                if self._media_pending_epoch == epoch:
                    self._media_pending_epoch = None
                if not await self._run_inbound_media_download(epoch):
                    return
        except sqlite3.Error as exc:
            _LOGGER.warning("Inbound media queue claim failed: reason=%s", type(exc).__name__)

    async def _download_inbound_media(self, event_seq: int, expected_epoch: int) -> None:
        """Run one committed download for a caller without a running scheduler."""
        stop_requested = self._stop_requested
        while self._media_tasks or self._media_io is not None:
            waitables = self._media_tasks if self._media_tasks else (self._media_io,)
            await asyncio.wait(waitables, return_when=asyncio.FIRST_COMPLETED)
            if self._stop_requested != stop_requested or self.store.maintenance_epoch != expected_epoch:
                return
        if self._media_paused:
            return

        task = self._start_media_task(expected_epoch, event_seq=event_seq)
        try:
            await task
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if current is not None and current.cancelling():
                raise

    async def _run_inbound_media_download(self, epoch: int, *, event_seq: int | None = None) -> bool:
        cancelled = threading.Event()
        self._media_io = asyncio.get_running_loop().run_in_executor(
            None, self._consume_inbound_image, epoch, event_seq, cancelled,
        )
        self._media_io.add_done_callback(self._media_io_done)
        try:
            return await asyncio.shield(self._media_io)
        except asyncio.CancelledError:
            # A failed maintenance transaction keeps this claim. A committed one
            # changes the epoch, so the worker will discard the old image.
            if not self._media_paused or self._stop_requested:
                cancelled.set()
            raise

    def _media_io_done(self, work: asyncio.Future[bool]) -> None:
        self._media_io = None
        if not work.cancelled():
            work.exception()
        self._start_inbound_media_worker()

    def _consume_inbound_image(self, expected_epoch: int, event_seq: int | None, cancelled: threading.Event) -> bool:
        with self.store._lock:
            if cancelled.is_set() or (event_seq is None and self._stop_requested):
                return False
            work = self.store.claim_pending_inbound_image(expected_epoch, event_seq=event_seq)
        if work is None:
            return False
        self._fetch_and_save_inbound_image(work, expected_epoch, cancelled)
        return True

    def _fetch_and_save_inbound_image(self, work: sqlite3.Row, expected_epoch: int, cancelled: threading.Event) -> None:
        attachment_id = work["attachment_id"]
        seq = work["event_seq"]
        wechat_media_id = work["wechat_media_id"]
        pic_url = work["source_url"]
        media_store = self.store.media_store
        fetch_media = self.fetch_media_fn

        try:
            if cancelled.is_set() or self.store.maintenance_epoch != expected_epoch:
                return
            if fetch_media is None or media_store is None:
                self.store.update_media_attachment_fetched(
                    attachment_id,
                    status="failed",
                    error="media_fetch_unavailable",
                    expected_maintenance_epoch=expected_epoch,
                    expected_event_seq=seq,
                    expected_wechat_media_id=wechat_media_id,
                )
                return
            try:
                raw_bytes = fetch_media(wechat_media_id, pic_url)
            except (TimeoutError, ConnectionError):
                # The WeChat client already retries its wrapped transport failures.
                if cancelled.is_set() or self._stop_requested or self.store.maintenance_epoch != expected_epoch:
                    return
                raw_bytes = fetch_media(wechat_media_id, pic_url)

            with self.store._lock:
                if raw_bytes is None or cancelled.is_set() or self.store.maintenance_epoch != expected_epoch:
                    return
                stored = media_store.save_bytes(raw_bytes, pending=True)
                storage_names = (stored.storage_name,)
                try:
                    updated = self.store.update_media_attachment_fetched(
                        attachment_id,
                        status="ready",
                        mime_type=stored.mime_type,
                        byte_size=stored.byte_size,
                        storage_name=stored.storage_name,
                        sha256=stored.sha256,
                        error="",
                        expected_maintenance_epoch=expected_epoch,
                        expected_event_seq=seq,
                        expected_wechat_media_id=wechat_media_id,
                    )
                except Exception:
                    finish_pending_uploads(media_store.root_dir, storage_names, committed=False)
                    raise
                finish_pending_uploads(media_store.root_dir, storage_names, committed=updated)
            if not updated:
                return
            log_info(
                "pipeline",
                "media.inbound_saved",
                f"入站图片已下载并持久化（attachment #{attachment_id}，{stored.mime_type}，{stored.byte_size}B）",
                flow_stage="入站媒体 → 本地持久化",
                seq=seq,
                detail={
                    "attachment_id": attachment_id,
                    "mime_type": stored.mime_type,
                    "byte_size": stored.byte_size,
                    "is_gif": stored.is_gif,
                },
                store=self.store,
                also_stdlib=False,
            )
        except Exception as exc:
            err_code = str(exc) if isinstance(exc, MediaValidationError) else type(exc).__name__
            updated = False
            with self.store._lock:
                if cancelled.is_set() or self.store.maintenance_epoch != expected_epoch:
                    return
                try:
                    updated = self.store.update_media_attachment_fetched(
                        attachment_id,
                        status="failed",
                        error=err_code,
                        expected_maintenance_epoch=expected_epoch,
                        expected_event_seq=seq,
                        expected_wechat_media_id=wechat_media_id,
                    )
                except Exception:
                    pass
            if not updated:
                return
            log_warning(
                "pipeline",
                "media.inbound_failed",
                f"入站图片下载或校验失败（attachment #{attachment_id}：{err_code}）",
                flow_stage="入站媒体 → 下载失败",
                seq=seq,
                detail={
                    **format_exception_detail(exc),
                    "attachment_id": attachment_id,
                },
                store=self.store,
                also_stdlib=False,
            )
            _LOGGER.warning(
                "Inbound media fetch failed: attachment_id=%d seq=%s reason=%s",
                attachment_id,
                seq if seq is not None else "-",
                err_code,
                extra={"_runtime_log_recorded": True},
            )
