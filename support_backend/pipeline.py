"""Asynchronous merge / immediate-preemption scheduler, Filter actions, and recovery pipeline."""

from __future__ import annotations

import asyncio

from collections import defaultdict, deque

from collections.abc import AsyncIterator, Iterable, Mapping, Sequence

from concurrent.futures import Future

import contextlib

from contextvars import copy_context

from functools import partial, wraps

import inspect

import json

import logging

import sqlite3

import threading

from typing import Any, Awaitable, Callable, TypeVar

from .campus import campus_reply

from .db import (
    DEFAULT_LOG_DEBUG_RETENTION_SECONDS,
    DEFAULT_LOG_MAX_ROWS,
    DEFAULT_LOG_RETENTION_SECONDS,
    BatchSnapshot,
    FlushOutcome,
    IngestResult,
    SupportStore,
    TriageTargetUnavailable,
)

from .filters import (
    DEFAULT_GRAY_ENROLL_KEYWORD,
    _ACTIVE_INCIDENT_OR_QUESTION_RE,
    EMERGENCY_CONTACT_REPLY,
    FEEDBACK_RECEIVED_REPLY,
    GRAY_ENROLL_ADDED_REPLY,
    GRAY_ENROLL_REMOVED_REPLY,
    GREETING_REPLY,
    classify_message,
    default_same_case_matcher,
    HUMAN_HANDOFF_REPLY,
)

from .media import MediaValidationError, finish_pending_uploads, validate_image_bytes

from .responder import WaitForSupplement

from .runtime_logs import (
    format_exception_detail,
    log_debug,
    log_error,
    log_info,
    log_warning,
    mask_reader_id,
)

from .shared import safe_token, wechat_delivery_reason

from .pipeline_support import (
    SendTextFn,
    FetchMediaFn,
    SendImageFn,
    BatchFlushedHook,
    CommitHandlerHook,
    OnPurgeHook,
    _T,
    _RecoveryWork,
    _LOGGER,
    DEFAULT_MAX_CONCURRENT_TRIAGE,
    _INBOUND_REPLY_TEMPLATES,
    _ReaderReplyLockPool,
    _safe_token,
    _guard_staff_send,
)

from .pipeline_maintenance import PipelineMaintenanceMixin as _PipelineMaintenanceMixin

from .pipeline_ingest import PipelineIngestMixin as _PipelineIngestMixin

from .pipeline_media import PipelineMediaMixin as _PipelineMediaMixin

from .pipeline_scheduler import PipelineSchedulerMixin as _PipelineSchedulerMixin

from .pipeline_batch_dispatch import PipelineBatchDispatchMixin as _PipelineBatchDispatchMixin

from .pipeline_staff_reply import PipelineStaffReplyMixin as _PipelineStaffReplyMixin

from .pipeline_staff_media import PipelineStaffMediaMixin as _PipelineStaffMediaMixin

from .pipeline_outbound import PipelineOutboundMixin as _PipelineOutboundMixin

class SupportPipeline(
    _PipelineMaintenanceMixin,
    _PipelineIngestMixin,
    _PipelineMediaMixin,
    _PipelineSchedulerMixin,
    _PipelineBatchDispatchMixin,
    _PipelineStaffReplyMixin,
    _PipelineStaffMediaMixin,
    _PipelineOutboundMixin
):
    """Coordinates Filter, debounce/immediate message dispatch, recovery, and async replies."""

    def __init__(
        self,
        store: SupportStore,
        *,
        send_text_fn: SendTextFn | None = None,
        fetch_media_fn: FetchMediaFn | None = None,
        send_image_fn: SendImageFn | None = None,
        auto_reply_enabled: bool = False,
        auto_reply_shadow_level: str = "",
        auto_reply_allowlist: Iterable[str] | None = None,
        gray_enroll_keyword: str = DEFAULT_GRAY_ENROLL_KEYWORD,
        triage_fn: BatchFlushedHook | None = None,
        commit_handler: CommitHandlerHook | None = None,
        on_batch_flushed: BatchFlushedHook | None = None,
        on_purge: OnPurgeHook | None = None,
        responder: Any = None,
        purge_interval_seconds: float = 3600.0,
        poll_interval_seconds: float = 0.25,
        stale_recovery_interval_seconds: float = 30.0,
        stale_processing_grace_seconds: float = 5.0,
        max_concurrent_triage: int = DEFAULT_MAX_CONCURRENT_TRIAGE,
        log_retention_seconds: float = DEFAULT_LOG_RETENTION_SECONDS,
        log_debug_retention_seconds: float = DEFAULT_LOG_DEBUG_RETENTION_SECONDS,
        log_max_rows: int = DEFAULT_LOG_MAX_ROWS,
    ) -> None:
        self.store = store
        self.reader_reply_locks = _ReaderReplyLockPool()
        self._staff_send_guard = threading.Lock()
        self._history_maintenance_active = False
        self._history_maintenance_lock: asyncio.Lock | None = None
        self._debounced_dispatches: dict[asyncio.Future[None], tuple[str, str]] = {}
        self._scheduled_debounces: dict[asyncio.Task[None], tuple[str, str]] = {}
        self._staff_send_epochs: dict[
            tuple[asyncio.Task[Any] | None, str, str], tuple[int, Future[None]]
        ] = {}
        self._pending_staff_sends: dict[Future[None], asyncio.Future[Any] | None] = {}
        # Serialize context reads through commit without blocking staff replies during model calls.
        self._batch_locks = _ReaderReplyLockPool()
        self.send_text_fn = send_text_fn
        self.fetch_media_fn = fetch_media_fn
        self.send_image_fn = send_image_fn
        self.auto_reply_enabled = auto_reply_enabled
        self.auto_reply_shadow_level = auto_reply_shadow_level.strip().lower()
        if self.auto_reply_shadow_level not in {"", "full", "templates"}:
            _LOGGER.warning("Invalid SUPPORT_AUTO_REPLY_SHADOW_LEVEL; using full shadow")
            self.auto_reply_shadow_level = "full"
        self.auto_reply_allowlist: frozenset[str] = (
            frozenset(item.strip() for item in auto_reply_allowlist if isinstance(item, str) and item.strip())
            if auto_reply_allowlist is not None
            else frozenset()
        )
        self.gray_enroll_keyword = gray_enroll_keyword.strip() if isinstance(gray_enroll_keyword, str) else ""
        self.triage_fn = triage_fn
        self.commit_handler = commit_handler
        self.on_batch_flushed = on_batch_flushed
        self.on_purge = on_purge
        self.responder = responder if responder is not None else getattr(triage_fn, "__self__", None)
        def allow_fallback_explanation(text: str, summary: str) -> bool:
            if getattr(self.responder, "has_decision_router", False) or not _ACTIVE_INCIDENT_OR_QUESTION_RE.search(text):
                return True
            same_case, _ = default_same_case_matcher(
                text, {"summary": summary}, now_epoch=self.store.now(), continuation_window_seconds=0,
                rule_catalog=self.responder.get_filter_rule_catalog()
                if self.responder is not None and hasattr(self.responder, "get_filter_rule_catalog") else None,
            )
            return same_case

        # Leave free-form explanations to semantic routing when available.
        self.store.set_campus_reply_parser(
            lambda text, existing, summary: campus_reply(
                text, existing, summary,
                allow_explanation=not getattr(self.responder, "has_decision_router", False),
                explanation_allowed=allow_fallback_explanation,
            )
        )
        self.purge_interval_seconds = float(purge_interval_seconds)
        self.poll_interval_seconds = max(0.01, float(poll_interval_seconds))
        self.stale_recovery_interval_seconds = max(0.0, float(stale_recovery_interval_seconds))
        self.stale_processing_grace_seconds = max(0.0, float(stale_processing_grace_seconds))
        self.max_concurrent_triage = max(1, int(max_concurrent_triage))
        self.log_retention_seconds = max(60.0, float(log_retention_seconds))
        self.log_debug_retention_seconds = max(60.0, float(log_debug_retention_seconds))
        self.log_max_rows = max(100, int(log_max_rows))

        self._loop: asyncio.AbstractEventLoop | None = None
        self._wakeup: asyncio.Event | None = None
        self._stop_requested = False
        self._scheduler_task: asyncio.Task[None] | None = None
        self._startup_recovery_done: asyncio.Future[None] | None = None
        self._startup_recovery_readers: dict[tuple[str, str], asyncio.Future[None] | None] = {}
        self._flush_lock: asyncio.Lock | None = None
        self._triage_sem: asyncio.Semaphore | None = None
        self._triage_sem_loop: asyncio.AbstractEventLoop | None = None
        self._active_tasks: dict[int, tuple[int, asyncio.Task[None]]] = {}
        self._immediate_tasks: set[asyncio.Task[None]] = set()
        # Only a cursor stays in memory when there are more eligible batches than slots.
        self._immediate_backlog: tuple[int, int, float | None] | None = None  # epoch, first ID, age cutoff
        self._draining_tasks: set[asyncio.Task[None]] = set()
        # One worker keeps image bytes and executor submissions bounded; SQLite holds the backlog.
        self._media_tasks: set[asyncio.Task[None]] = set()
        self._media_io: asyncio.Future[bool] | None = None
        self._media_pending_epoch: int | None = None
        self._media_paused = False
        self._pending_promoted_batches: set[int] = set()
        self._last_purge_epoch: float = 0.0
        self._last_stale_recovery_epoch: float = 0.0
