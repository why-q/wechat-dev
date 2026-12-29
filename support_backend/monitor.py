"""Built-in service health probing engine and background polling scheduler."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import shutil
import socket
import threading
import time
from typing import Any
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit, urlunsplit
from urllib.request import Request as URLRequest

from .db import SupportStore
from .decision_client import (
    DEFAULT_DECISION_MODEL,
    DecisionAnswer,
    DecisionClientError,
    SystemOneClient,
    build_systemone_url,
)
from .model_config import (
    CHAT_COMPATIBLE_PROTOCOLS,
    PROTOCOL_OPENAI_RESPONSES,
    SLOT_RAG_EMBEDDING,
    SLOT_TIER1_DECISION,
    SLOT_TIER2_RAG_CHAT,
    ModelRegistry,
    ResolvedModel,
    normalize_openai_base_url,
)
from .runtime_logs import (
    format_exception_detail,
    log_debug,
    log_error,
    log_warning,
)
from .schema import utc_iso
from .shared import build_ssrf_safe_opener, validate_http_base_url


from .monitor_support import (
    AI_DEEP_SERVICE_KEYS,
    BUILTIN_SERVICE_KEYS,
    BUILTIN_SERVICE_SPECS,
    DEFAULT_DEEP_PROBE_TIMEOUT_SECONDS,
    DEFAULT_MONITOR_INTERVAL_SECONDS,
    DEFAULT_MONITOR_RETENTION_DAYS,
    DEFAULT_PROBE_TIMEOUT_SECONDS,
    DecisionProbeFn,
    HttpProbeResponse,
    HttpRequestFn,
    SERVICE_SPECS_BY_KEY,
    ServiceSpec,
    WeChatTokenGetterFn,
    _BEARER_SECRET_RE,
    _CHAT_DEEP_PARAM_COMPAT_KEYWORDS,
    _LOGGER,
    _MAX_HTTP_RESPONSE_BYTES,
    _MONITOR_USER_AGENT,
    _NO_REDIRECT_OPENER,
    _QUERY_SECRET_RE,
    _WECHAT_DOMAIN_IP_URL,
    _WECHAT_ERRCODE_TOKEN_RE,
    _WECHAT_TOKEN_MARGIN_SECONDS,
    _WECHAT_TOKEN_URL,
    _default_http_request,
    _extract_model_ids,
    _is_chat_deep_param_rejection,
    _is_timeout_error,
    _normalize_http_response,
    _parse_json_body,
    _redact_text,
    _redact_value,
    sanitize_endpoint_url,
)

MAX_BACKUP_SQLITE_BYTES = 256 * 1024 * 1024
MAX_BACKUP_RELAY_BYTES = 64 * 1024 * 1024

from .monitor_runtime import MonitorRuntimeMixin as _MonitorRuntimeMixin
from .monitor_overview import MonitorOverviewMixin as _MonitorOverviewMixin
from .monitor_wechat import MonitorWechatMixin as _MonitorWechatMixin
from .monitor_models import MonitorModelsMixin as _MonitorModelsMixin
from .monitor_decision import MonitorDecisionMixin as _MonitorDecisionMixin
from .monitor_rag import MonitorRagMixin as _MonitorRagMixin
from .monitor_cloud import MonitorCloudMixin as _MonitorCloudMixin
from .monitor_storage import MonitorStorageMixin as _MonitorStorageMixin

class ServiceMonitor(_MonitorRuntimeMixin, _MonitorOverviewMixin, _MonitorWechatMixin, _MonitorModelsMixin, _MonitorDecisionMixin, _MonitorRagMixin, _MonitorCloudMixin, _MonitorStorageMixin):
    """Executes built-in service health probes, persists results, and manages periodic polling."""

    def __init__(
        self,
        store: SupportStore,
        *,
        env: Mapping[str, str] | None = None,
        pipeline: Any | None = None,
        responder: Any | None = None,
        model_registry: ModelRegistry | None = None,
        index_dir: Path | str | None = None,
        relay_log_path: Path | str | None = None,
        wechat_token_getter: WeChatTokenGetterFn | None = None,
        interval_seconds: float = DEFAULT_MONITOR_INTERVAL_SECONDS,
        retention_days: int = DEFAULT_MONITOR_RETENTION_DAYS,
        enabled: bool = True,
        probe_timeout_seconds: float = DEFAULT_PROBE_TIMEOUT_SECONDS,
        deep_timeout_seconds: float = DEFAULT_DEEP_PROBE_TIMEOUT_SECONDS,
        initial_delay_seconds: float = 2.0,
        http_request_fn: HttpRequestFn | None = None,
        decision_probe_fn: DecisionProbeFn | None = None,
    ) -> None:
        if float(interval_seconds) <= 0:
            raise ValueError("interval_seconds must be positive")
        if int(retention_days) <= 0:
            raise ValueError("retention_days must be positive")
        if float(probe_timeout_seconds) <= 0:
            raise ValueError("probe_timeout_seconds must be positive")
        if float(deep_timeout_seconds) <= 0:
            raise ValueError("deep_timeout_seconds must be positive")
        if float(initial_delay_seconds) < 0:
            raise ValueError("initial_delay_seconds must be non-negative")

        self.store = store
        self._env = dict(env) if env is not None else None
        self.pipeline = pipeline
        self.responder = responder
        self.model_registry = model_registry
        self.index_dir = Path(index_dir) if index_dir is not None else None
        self._docstore_counts_cache: tuple[bytes, tuple[int, int]] | None = None
        self.relay_log_path = Path(relay_log_path) if relay_log_path is not None else None
        self._wechat_token_getter = wechat_token_getter
        self.interval_seconds = float(interval_seconds)
        self.retention_days = int(retention_days)
        self.enabled = bool(enabled)
        self.probe_timeout_seconds = float(probe_timeout_seconds)
        self.deep_timeout_seconds = float(deep_timeout_seconds)
        self.initial_delay_seconds = float(initial_delay_seconds)
        self._http_request_fn = http_request_fn or _default_http_request
        self._decision_probe_fn = decision_probe_fn

        self._probe_lock: asyncio.Lock | None = None
        self._probe_lock_loop: asyncio.AbstractEventLoop | None = None
        self._probe_in_progress = False
        self._last_cycle_at_epoch: float | None = None
        self._last_cycle_at_utc: str | None = None
        self._task: asyncio.Task[None] | None = None
        self._stop_event: asyncio.Event | None = None

        self._wechat_token_lock = threading.Lock()
        self._wechat_access_token: str | None = None
        self._wechat_token_expires_at: float = 0.0

        self._executor_lock = threading.Lock()
        self._executor: ThreadPoolExecutor | None = None
        self._purge_lock = threading.Lock()
        self._last_purge_at_epoch: float = 0.0

    def _storage_warning(
        self, key: str, mode: str, path: Path, size: int, limit: int,
        detail: dict[str, Any], latency_ms: int | None,
    ) -> dict[str, Any] | None:
        try:
            free = shutil.disk_usage(path.parent).free
        except OSError:
            code, summary = "disk_usage_unavailable", "无法读取存储目录的可用空间"
        else:
            detail["disk_free_bytes"] = free
            if free < 512 * 1024 * 1024:
                code, summary = "disk_space_low", f"磁盘仅剩 {free // (1024 * 1024)} MiB，请及时扩容或离线归档"
            elif size * 10 >= limit * 9:
                name = "数据库" if key == "sqlite_store" else "中继日志"
                code = "backup_capacity_low"
                summary = f"{name}已达在线备份上限的 {size * 100 // limit}%，请安排离线归档"
            else:
                return None
        return self._make_result(
            service_key=key, probe_mode=mode, status="degraded", latency_ms=latency_ms,
            error_code=code, summary=summary, detail=detail,
        )

    def _probe_sqlite_store(self, mode: str) -> dict[str, Any]:
        deep = mode == "deep"
        started = time.monotonic()
        try:
            hc = self.store.quick_health_check(deep=deep)
        except Exception as exc:
            return self._make_result(
                service_key="sqlite_store",
                probe_mode=mode,
                status="down",
                latency_ms=round((time.monotonic() - started) * 1000),
                error_code=f"sqlite_{type(exc).__name__}",
                summary=f"SQLite 健康检查异常（{type(exc).__name__}）",
            )

        ok = bool(hc.get("ok"))
        latency_ms = hc.get("latency_ms")
        detail = {
            "journal_mode": str(hc.get("journal_mode", "")),
            "integrity": str(hc.get("integrity", "")),
            "schema_version": str(hc.get("schema_version", "")),
            "db_size_bytes": int(hc.get("db_size_bytes", 0)),
            "wal_size_bytes": int(hc.get("wal_size_bytes", 0)),
        }
        if not ok:
            return self._make_result(
                service_key="sqlite_store",
                probe_mode=mode,
                status="down",
                latency_ms=latency_ms,
                error_code="sqlite_integrity_failed" if deep else "sqlite_check_failed",
                summary=f"SQLite 自检失败（integrity={detail['integrity']}）",
                detail=detail,
            )

        warning = self._storage_warning(
            "sqlite_store", mode, self.store.db_path, detail["db_size_bytes"],
            MAX_BACKUP_SQLITE_BYTES, detail, latency_ms,
        )
        if warning:
            return warning

        summary = (
            f"SQLite WAL 读写正常，quick_check 通过（schema v{detail['schema_version']}）"
            if deep
            else f"SQLite WAL 读写正常（schema v{detail['schema_version']}）"
        )
        return self._make_result(
            service_key="sqlite_store",
            probe_mode=mode,
            status="ok",
            latency_ms=latency_ms,
            summary=summary,
            detail=detail,
        )

    def _read_docstore_counts(self, path: Path) -> tuple[int, int] | None:
        # In-place updates can preserve both size and timestamps within one filesystem tick.
        with path.open("rb") as docstore:
            signature = self._docstore_signature(path, os.fstat(docstore.fileno()))
            digest = hashlib.file_digest(docstore, "sha256").digest()
            if self._docstore_signature(path, path.stat()) != signature:
                raise OSError("docstore.json changed while opening")
            cached = self._docstore_counts_cache
            if cached is not None and cached[0] == digest:
                return cached[1]
            docstore.seek(0)
            raw_docstore = json.load(docstore)
            if self._docstore_signature(path, path.stat()) != signature:
                raise OSError("docstore.json changed while reading")

        nodes_map = raw_docstore.get("docstore/data") if isinstance(raw_docstore, dict) else None
        if not isinstance(nodes_map, dict):
            return None

        chunk_count = 0
        doc_names: set[str] = set()
        for entry in nodes_map.values():
            if not isinstance(entry, dict):
                continue
            chunk_count += 1
            inner = entry.get("__data__")
            if isinstance(inner, dict):
                meta = inner.get("metadata")
                if isinstance(meta, dict):
                    fname = str(meta.get("file_name") or meta.get("doc_title") or "").strip()
                    if fname:
                        doc_names.add(fname)

        ref_info = raw_docstore.get("docstore/ref_doc_info")
        doc_count = len(doc_names) if doc_names else (len(ref_info) if isinstance(ref_info, dict) else 0)
        counts = (doc_count, chunk_count)
        self._docstore_counts_cache = (digest, counts)
        return counts

    def _probe_relay_pipeline(self, mode: str) -> dict[str, Any]:
        started = time.monotonic()
        try:
            metrics = self.store.overview_metrics()
        except Exception as exc:
            return self._make_result(
                service_key="relay_pipeline",
                probe_mode="light",
                status="down",
                latency_ms=round((time.monotonic() - started) * 1000),
                error_code=f"metrics_{type(exc).__name__}",
                summary=f"读取管道运行指标失败（{type(exc).__name__}）",
            )

        open_batches = int(metrics.get("open_batches", 0) or 0)
        processing_batches = int(metrics.get("processing_batches", 0) or 0)
        queued_batches = int(metrics.get("queued_batches", 0) or 0)
        backlog = open_batches + queued_batches

        scheduler_running: bool | None = None
        auto_reply_enabled: bool | None = None
        if self.pipeline is not None:
            task = getattr(self.pipeline, "_scheduler_task", None)
            scheduler_running = bool(task is not None and not task.done())
            auto_reply_enabled = bool(getattr(self.pipeline, "auto_reply_enabled", False))

        relay_log_accessible: bool | None = None
        if self.relay_log_path is not None:
            if self.relay_log_path.exists():
                relay_log_accessible = os.access(self.relay_log_path, os.R_OK | os.W_OK)
            else:
                parent = self.relay_log_path.parent
                relay_log_accessible = parent.is_dir() and os.access(parent, os.R_OK | os.W_OK)

        latency_ms = round((time.monotonic() - started) * 1000)
        detail: dict[str, Any] = {
            "scheduler_running": scheduler_running,
            "auto_reply_enabled": auto_reply_enabled,
            "merge_enabled": bool(metrics.get("merge_enabled", False)),
            "open_batches": open_batches,
            "processing_batches": processing_batches,
            "queued_batches": queued_batches,
            "backlog_batches": backlog,
            "open_staff_cases": int(metrics.get("open_staff_cases", 0) or 0),
            "relay_log_accessible": relay_log_accessible,
        }

        if self.pipeline is not None and not scheduler_running:
            return self._make_result(
                service_key="relay_pipeline",
                probe_mode="light",
                status="down",
                latency_ms=latency_ms,
                error_code="scheduler_stopped",
                summary="消息合批调度协程未运行",
                detail=detail,
            )

        if relay_log_accessible is False:
            return self._make_result(
                service_key="relay_pipeline",
                probe_mode="light",
                status="degraded",
                latency_ms=latency_ms,
                error_code="relay_log_unwritable",
                summary="中继日志文件或目录不可读写",
                detail=detail,
            )

        if self.relay_log_path is not None:
            try:
                size = self.relay_log_path.stat().st_size
            except FileNotFoundError:
                size = 0
            detail["relay_log_bytes"] = size
            warning = self._storage_warning(
                "relay_pipeline", "light", self.relay_log_path, size, MAX_BACKUP_RELAY_BYTES, detail, latency_ms,
            )
            if warning:
                return warning

        if backlog > 20:
            return self._make_result(
                service_key="relay_pipeline",
                probe_mode="light",
                status="degraded",
                latency_ms=latency_ms,
                error_code="batch_backlog_high",
                summary=f"合批待处理队列积压偏高（{backlog} 批）",
                detail=detail,
            )

        return self._make_result(
            service_key="relay_pipeline",
            probe_mode="light",
            status="ok",
            latency_ms=latency_ms,
            summary=f"合批与调度管道正常（待处理 {backlog} 批，处理中 {processing_batches} 批）",
            detail=detail,
        )
