"""Structured 4-level runtime logging hub (debug / info / warning / error) with redaction.

Provides:
- Thread-safe, reentrancy-guarded structured log recording into SQLite WAL (`SupportStore`)
  with a bounded in-memory ring buffer fallback when no store is attached.
- Defensive redaction of secrets, Bearer/API tokens, URL query parameters, and reader OpenIDs
  (converted to deterministic short hashes `r#<8hex>` so flows remain traceable without PII).
- Optional stdlib `logging.Handler` bridge (`RuntimeLogHandler`) capturing legacy `_LOGGER`
  and unhandled framework log records without duplicating structured emissions.
"""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
import hashlib
import logging
import math
from pathlib import Path
import re
import sqlite3
import threading
import time
import traceback
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from .schema import SystemLogSnapshot, utc_iso

VALID_LOG_LEVELS: tuple[str, ...] = ("debug", "info", "warning", "error")
_VALID_LOG_LEVEL_SET: frozenset[str] = frozenset(VALID_LOG_LEVELS)

LOG_LEVEL_LABELS: dict[str, str] = {
    "debug": "DEBUG",
    "info": "INFO",
    "warning": "WARNING",
    "error": "ERROR",
}

LOG_COMPONENT_LABELS: dict[str, str] = {
    "relay": "微信入站",
    "filter": "Filter 分流",
    "pipeline": "合批管道",
    "responder": "智能分诊",
    "tier1": "Tier 1 路由",
    "tier2": "Tier 2 RAG",
    "llm": "模型路由",
    "outbound": "微信出站",
    "case": "工单流转",
    "rag": "RAG 知识库",
    "preset": "标准模板",
    "monitor": "服务监控",
    "models": "模型配置",
    "dashboard": "管理面板",
    "auth": "后台鉴权",
    "articles": "公众号同步",
    "eval": "评测引擎",
    "system": "系统运行",
}

_MODULE_COMPONENT_MAP: dict[str, str] = {
    "relay_receiver": "relay",
    "filters": "filter",
    "pipeline": "pipeline",
    "responder": "responder",
    "presets": "preset",
    "preset_workflow": "preset",
    "decision_client": "tier1",
    "knowledge": "tier2",
    "llm_client": "llm",
    "model_config": "models",
    "rag_pipeline": "rag",
    "monitor": "monitor",
    "dashboard": "dashboard",
    "dashboard_logs": "dashboard",
    "dashboard_monitor": "monitor",
    "dashboard_models": "models",
    "dashboard_rag": "rag",
    "dashboard_eval": "eval",
    "dashboard_librarian": "dashboard",
    "dashboard_inbox": "dashboard",
    "dashboard_pages": "dashboard",
    "dashboard_charts": "dashboard",
    "auth": "auth",
    "articles": "articles",
    "obsidian_cleaner": "articles",
    "eval_runner": "eval",
    "eval_workspace": "eval",
    "eval_export": "eval",
    "db": "system",
    "app": "relay",
}

_SENSITIVE_KEY_TOKENS: tuple[str, ...] = (
    "secret",
    "password",
    "passwd",
    "api_key",
    "apikey",
    "access_token",
    "refresh_token",
    "session_token",
    "token",
    "authorization",
    "cookie",
    "credential",
    "private_key",
)

_READER_ID_KEY_NAMES: frozenset[str] = frozenset(
    {
        "reader_id",
        "from_user",
        "openid",
        "open_id",
        "to_user_openid",
        "target_user",
    }
)

_BEARER_RE = re.compile(r"\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{6,}", re.IGNORECASE)
_SK_KEY_RE = re.compile(r"\bsk-[A-Za-z0-9_-]{8,}")
_KV_SECRET_RE = re.compile(
    r"(?i)(?P<kq>['\"]?)\b(?P<key>access_token|api_key|apikey|appsecret|secret|password|passwd|token|authorization)\b(?P=kq)"
    r"(?P<sep>\s*[:=]\s*)"
    r"(?:(?P<dq>\")(?P<dval>(?:[^\"\\\r\n]|\\.)+)\"|(?P<sq>')(?P<sval>(?:[^'\\\r\n]|\\.)+)'|(?P<uval>[^\s,;\"'&}]+))"
)
_URL_RE = re.compile(r"https?://[^\s<>\"'()]+", re.IGNORECASE)
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

_KV_INT_PATTERNS: dict[str, re.Pattern[str]] = {
    "seq": re.compile(r"\bseq=(\d+)\b"),
    "batch_id": re.compile(r"\bbatch_id=(\d+)\b"),
    "case_id": re.compile(r"\bcase_id=(\d+)\b"),
    "reply_id": re.compile(r"\breply_id=(\d+)\b"),
    "duration_ms": re.compile(r"\bduration_ms=(\d+)\b"),
}

_STDLIB_LEVEL_MAP: dict[str, int] = {
    "debug": logging.DEBUG,
    "info": logging.INFO,
    "warning": logging.WARNING,
    "error": logging.ERROR,
}

_MAX_SUMMARY_CHARS = 500
_MAX_FLOW_STAGE_CHARS = 120
_MAX_DETAIL_STRING_CHARS = 600
_MAX_DETAIL_DEPTH = 4
_MAX_DETAIL_ITEMS = 40
_MAX_RING_BUFFER = 500

_LOGGER = logging.getLogger("uvicorn.error")
_LOG_STORE_OVERRIDE_UNSET = object()
_LOG_STORE_OVERRIDE: ContextVar[Any] = ContextVar(
    "support_backend_log_store_override",
    default=_LOG_STORE_OVERRIDE_UNSET,
)


@contextmanager
def override_log_store(store: Any | None = None) -> Iterator[None]:
    """Temporarily override the fallback log store for this context (None suppresses DB writes)."""
    token = _LOG_STORE_OVERRIDE.set(store)
    try:
        yield
    finally:
        _LOG_STORE_OVERRIDE.reset(token)


def normalize_log_level(level: str | int | None) -> str:
    """Normalize a string or stdlib numeric log level to debug/info/warning/error."""
    if isinstance(level, int) and not isinstance(level, bool):
        if level >= logging.ERROR:
            return "error"
        if level >= logging.WARNING:
            return "warning"
        if level >= logging.INFO:
            return "info"
        return "debug"
    cleaned = str(level or "").strip().lower()
    if cleaned in _VALID_LOG_LEVEL_SET:
        return cleaned
    if cleaned in {"warn"}:
        return "warning"
    if cleaned in {"err", "critical", "fatal"}:
        return "error"
    return "info"


def normalize_component(component: str | None) -> str:
    """Sanitize a component identifier to a short lowercase ASCII token."""
    raw = str(component or "").strip().lower()
    cleaned = "".join(ch for ch in raw if ch.isascii() and (ch.isalnum() or ch in {"_", "-"}))[:32]
    return cleaned or "system"


def normalize_event_name(event: str | None) -> str:
    """Sanitize an event identifier to a short ASCII dot/underscore token."""
    raw = str(event or "").strip()
    cleaned = "".join(ch for ch in raw if ch.isascii() and (ch.isalnum() or ch in {".", "_", "-", ":"}))[:80]
    return cleaned or "runtime.event"


def mask_reader_id(reader_id: str | None) -> str:
    """Convert a reader OpenID to a non-reversible deterministic 8-hex correlation hash."""
    raw = str(reader_id or "").strip()
    if not raw:
        return ""
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:8]
    return f"r#{digest}"


def _strip_url_query(match: re.Match[str]) -> str:
    raw_url = match.group(0)
    try:
        parsed = urlsplit(raw_url)
    except ValueError:
        return "[invalid-url]"
    if not parsed.scheme or not parsed.netloc:
        return raw_url
    host = parsed.hostname or ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    try:
        port = parsed.port
    except ValueError:
        port = None
    netloc = f"{host}:{port}" if port is not None else host
    return urlunsplit((parsed.scheme, netloc, parsed.path, "", ""))


def _redact_kv_secret(match: re.Match[str]) -> str:
    kq = match.group("kq") or ""
    vq = match.group("dq") or match.group("sq") or ""
    val = match.group("dval") or match.group("sval") or match.group("uval") or ""
    if vq:
        if val.lower() in {"bearer [redacted]", "basic [redacted]"}:
            return match.group(0)
    elif val.lower() in {"bearer", "basic"} and match.string[match.end() :].startswith(" [REDACTED]"):
        return match.group(0)
    return f"{kq}{match.group('key')}{kq}{match.group('sep')}{vq}[REDACTED]{vq}"


def sanitize_log_text(text: Any, *, max_chars: int = _MAX_SUMMARY_CHARS) -> str:
    """Redact credentials, tokens, URL query strings, and control chars from a log string."""
    if text is None:
        return ""
    s = str(text)
    s = _CONTROL_CHARS_RE.sub(" ", s).strip()
    if not s:
        return ""
    s = _BEARER_RE.sub(r"\1 [REDACTED]", s)
    s = _SK_KEY_RE.sub("sk-[REDACTED]", s)
    s = _URL_RE.sub(_strip_url_query, s)
    s = _KV_SECRET_RE.sub(_redact_kv_secret, s)
    if len(s) > max_chars:
        s = s[: max(1, max_chars - 1)] + "…"
    return s


def _is_sensitive_key(key: str) -> bool:
    lowered = key.strip().lower()
    if not lowered:
        return False
    # Allow benign metric keys like `token_count`, `tokens_used`, `has_token`, `max_tokens`.
    if lowered in {"token_count", "tokens_used", "prompt_tokens", "completion_tokens", "max_tokens", "has_token"}:
        return False
    return any(tok in lowered for tok in _SENSITIVE_KEY_TOKENS)


def _sanitize_value(value: Any, *, key: str = "", depth: int = 0) -> Any:
    key_lower = key.strip().lower()
    if key_lower in _READER_ID_KEY_NAMES:
        return mask_reader_id(str(value or ""))
    if _is_sensitive_key(key_lower):
        return "[REDACTED]" if value not in (None, "") else ""
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, float):
        return round(value, 4) if math.isfinite(value) else None
    if isinstance(value, Path):
        return sanitize_log_text(str(value), max_chars=_MAX_DETAIL_STRING_CHARS)
    if isinstance(value, str):
        return sanitize_log_text(value, max_chars=_MAX_DETAIL_STRING_CHARS)
    if depth >= _MAX_DETAIL_DEPTH:
        return sanitize_log_text(repr(value), max_chars=200)
    if isinstance(value, Mapping):
        out: dict[str, Any] = {}
        for idx, (k, v) in enumerate(value.items()):
            if idx >= _MAX_DETAIL_ITEMS:
                out["_truncated"] = True
                break
            clean_k = sanitize_log_text(str(k), max_chars=80)
            if not clean_k:
                continue
            out[clean_k] = _sanitize_value(v, key=clean_k, depth=depth + 1)
        return out
    if isinstance(value, Sequence) and not isinstance(value, (bytes, bytearray)):
        items = list(value)
        capped = [_sanitize_value(item, depth=depth + 1) for item in items[:_MAX_DETAIL_ITEMS]]
        if len(items) > _MAX_DETAIL_ITEMS:
            capped.append(f"...(+{len(items) - _MAX_DETAIL_ITEMS})")
        return capped
    return sanitize_log_text(str(value), max_chars=_MAX_DETAIL_STRING_CHARS)


def sanitize_log_detail(detail: Mapping[str, Any] | None) -> dict[str, Any]:
    """Sanitize a structured log detail dict so no secrets or raw OpenIDs persist."""
    if not isinstance(detail, Mapping) or not detail:
        return {}
    sanitized = _sanitize_value(detail, depth=0)
    return sanitized if isinstance(sanitized, dict) else {}


def format_exception_detail(exc: BaseException, *, include_error_detail: bool = True) -> dict[str, Any]:
    """Extract safe diagnostic metadata from an exception without dumping raw secrets."""
    tb = exc.__traceback__
    frames = traceback.extract_tb(tb) if tb is not None else []
    tail_frames = [
        f"{Path(frame.filename).name}:{frame.lineno} in {frame.name}"
        for frame in frames[-4:]
    ]
    detail: dict[str, Any] = {"error_type": type(exc).__name__}
    if include_error_detail:
        detail["error_msg"] = sanitize_log_text(str(exc), max_chars=300)
        code = getattr(exc, "code", None) or getattr(exc, "reason_code", None)
        if isinstance(code, str) and code.strip():
            detail["error_code"] = sanitize_log_text(code, max_chars=80)
    if tail_frames:
        detail["loc"] = tail_frames[-1]
        detail["frames"] = tail_frames
    return detail


def build_trace_id(
    *,
    trace_id: str = "",
    seq: int | None = None,
    batch_id: int | None = None,
    case_id: int | None = None,
    reply_id: int | None = None,
) -> str:
    """Derive a compact correlation token from explicit trace_id or primary entity IDs."""
    if trace_id and trace_id.strip():
        return sanitize_log_text(trace_id.strip(), max_chars=64)
    if batch_id is not None:
        return f"batch:{int(batch_id)}"
    if seq is not None:
        return f"seq:{int(seq)}"
    if case_id is not None:
        return f"case:{int(case_id)}"
    if reply_id is not None:
        return f"reply:{int(reply_id)}"
    return ""


class RuntimeLogHub:
    """Central thread-safe structured log collector backed by SupportStore + memory fallback."""

    def __init__(self, *, max_buffer: int = _MAX_RING_BUFFER) -> None:
        self._lock = threading.RLock()
        self._store: Any = None
        self._buffer: deque[SystemLogSnapshot] = deque(maxlen=max(10, int(max_buffer)))
        self._mem_seq = 0
        self._local = threading.local()

    def attach_store(self, store: Any | None, *, flush_buffer: bool = False) -> None:
        """Bind the active SupportStore for durable SQLite log persistence."""
        with self._lock:
            self._store = store
            if not flush_buffer or store is None:
                return
            while self._buffer:
                item = self._buffer[0]
                try:
                    snapshot = store.record_system_log(
                        level=item.level,
                        component=item.component,
                        event=item.event,
                        flow_stage=item.flow_stage,
                        summary=item.summary,
                        detail=item.detail,
                        seq=item.seq,
                        batch_id=item.batch_id,
                        case_id=item.case_id,
                        reply_id=item.reply_id,
                        trace_id=item.trace_id,
                        duration_ms=item.duration_ms,
                        created_at_epoch=item.created_at_epoch,
                    )
                except Exception:
                    break
                if snapshot is None:
                    break
                self._buffer.popleft()

    def detach_store(self, store: Any | None = None) -> None:
        """Detach the bound SupportStore (only if matching when `store` is supplied)."""
        with self._lock:
            if store is None or self._store is store:
                self._store = None

    def clear_buffer(self) -> None:
        """Clear the in-memory ring buffer."""
        with self._lock:
            self._buffer.clear()

    def buffered_logs(self) -> list[SystemLogSnapshot]:
        """Return buffered logs newest-first (for diagnostics/fallback when DB is absent)."""
        with self._lock:
            return list(reversed(self._buffer))

    def emit(
        self,
        level: str | int,
        component: str,
        event: str,
        summary: str,
        *,
        detail: Mapping[str, Any] | None = None,
        flow_stage: str = "",
        seq: int | None = None,
        batch_id: int | None = None,
        case_id: int | None = None,
        reply_id: int | None = None,
        trace_id: str = "",
        duration_ms: int | None = None,
        store: Any | None = None,
        also_stdlib: bool = True,
        created_at_epoch: float | None = None,
    ) -> SystemLogSnapshot | None:
        """Record one sanitized structured log entry safely without ever raising to callers."""
        if getattr(self._local, "emitting", False):
            return None
        self._local.emitting = True
        try:
            clean_level = normalize_log_level(level)
            clean_component = normalize_component(component)
            clean_event = normalize_event_name(event)
            clean_flow = sanitize_log_text(flow_stage, max_chars=_MAX_FLOW_STAGE_CHARS)
            clean_summary = sanitize_log_text(summary, max_chars=_MAX_SUMMARY_CHARS)
            if not clean_summary:
                clean_summary = clean_event
            clean_detail = sanitize_log_detail(detail)
            safe_seq = int(seq) if seq is not None and type(seq) is int else None
            safe_batch = int(batch_id) if batch_id is not None and type(batch_id) is int else None
            safe_case = int(case_id) if case_id is not None and type(case_id) is int else None
            safe_reply = int(reply_id) if reply_id is not None and type(reply_id) is int else None
            safe_duration = (
                max(0, int(duration_ms))
                if isinstance(duration_ms, (int, float))
                and not isinstance(duration_ms, bool)
                and math.isfinite(duration_ms)
                else None
            )
            clean_trace = build_trace_id(
                trace_id=trace_id,
                seq=safe_seq,
                batch_id=safe_batch,
                case_id=safe_case,
                reply_id=safe_reply,
            )

            override = _LOG_STORE_OVERRIDE.get()
            has_override = override is not _LOG_STORE_OVERRIDE_UNSET
            uses_attached_store = store is None and not has_override
            # Keep attached-store writes and their fallback in order with a buffer flush.
            with self._lock if uses_attached_store else nullcontext():
                if store is not None:
                    target_store = store
                elif has_override:
                    target_store = override
                else:
                    target_store = self._store
                snapshot: SystemLogSnapshot | None = None
                if target_store is not None and hasattr(target_store, "record_system_log"):
                    try:
                        snapshot = target_store.record_system_log(
                            level=clean_level,
                            component=clean_component,
                            event=clean_event,
                            flow_stage=clean_flow,
                            summary=clean_summary,
                            detail=clean_detail,
                            seq=safe_seq,
                            batch_id=safe_batch,
                            case_id=safe_case,
                            reply_id=safe_reply,
                            trace_id=clean_trace,
                            duration_ms=safe_duration,
                            created_at_epoch=created_at_epoch,
                        )
                    except sqlite3.ProgrammingError:
                        # Handle closed database gracefully during teardown/test switches.
                        if uses_attached_store:
                            self.detach_store(target_store)
                    except Exception:
                        snapshot = None

                if snapshot is None:
                    now_val = float(time.time() if created_at_epoch is None else created_at_epoch)
                    with nullcontext() if has_override or uses_attached_store else self._lock:
                        if not has_override:
                            self._mem_seq += 1
                        snapshot = SystemLogSnapshot(
                            log_id=0 if has_override else -self._mem_seq,
                            level=clean_level,
                            component=clean_component,
                            event=clean_event,
                            flow_stage=clean_flow,
                            summary=clean_summary,
                            detail=clean_detail,
                            seq=safe_seq,
                            batch_id=safe_batch,
                            case_id=safe_case,
                            reply_id=safe_reply,
                            trace_id=clean_trace,
                            duration_ms=safe_duration,
                            created_at_epoch=now_val,
                            created_at_utc=utc_iso(now_val),
                        )
                        if not has_override:
                            self._buffer.append(snapshot)

            if also_stdlib:
                self._forward_to_stdlib(snapshot)
            return snapshot
        finally:
            self._local.emitting = False

    @staticmethod
    def _forward_to_stdlib(snapshot: SystemLogSnapshot) -> None:
        stdlib_level = _STDLIB_LEVEL_MAP.get(snapshot.level, logging.INFO)
        if not _LOGGER.isEnabledFor(stdlib_level):
            return
        parts = [f"[{snapshot.component}]"]
        if snapshot.flow_stage:
            parts.append(f"({snapshot.flow_stage})")
        parts.append(snapshot.summary)
        ids: list[str] = []
        if snapshot.seq is not None:
            ids.append(f"seq={snapshot.seq}")
        if snapshot.batch_id is not None:
            ids.append(f"batch_id={snapshot.batch_id}")
        if snapshot.case_id is not None:
            ids.append(f"case_id={snapshot.case_id}")
        if snapshot.reply_id is not None:
            ids.append(f"reply_id={snapshot.reply_id}")
        if snapshot.duration_ms is not None:
            ids.append(f"duration_ms={snapshot.duration_ms}")
        if ids:
            parts.append(" ".join(ids))
        _LOGGER.log(
            stdlib_level,
            "%s",
            " ".join(parts),
            extra={"_runtime_log_recorded": True},
        )


class RuntimeLogHandler(logging.Handler):
    """Bridge standard Python logging records into RuntimeLogHub without duplication."""

    def __init__(self, hub: RuntimeLogHub) -> None:
        super().__init__(level=logging.DEBUG)
        self.hub = hub

    def emit(self, record: logging.LogRecord) -> None:
        if getattr(record, "_runtime_log_recorded", False):
            return
        try:
            message = record.getMessage()
        except Exception:
            message = str(record.msg)
        level = normalize_log_level(record.levelno)
        module_name = str(getattr(record, "module", "") or "").strip().lower()
        component = _MODULE_COMPONENT_MAP.get(module_name)
        if not component:
            logger_tail = str(record.name or "").rsplit(".", 1)[-1].lower()
            component = _MODULE_COMPONENT_MAP.get(logger_tail, "system")

        extracted: dict[str, int | None] = {}
        for field_name, pattern in _KV_INT_PATTERNS.items():
            m = pattern.search(message)
            extracted[field_name] = int(m.group(1)) if m else None

        detail: dict[str, Any] = {
            "logger": record.name,
            "module": module_name or "-",
            "func": getattr(record, "funcName", "") or "-",
            "line": int(getattr(record, "lineno", 0) or 0),
        }
        if record.exc_info and record.exc_info[1] is not None:
            detail["exception"] = format_exception_detail(record.exc_info[1])

        self.hub.emit(
            level,
            component,
            f"stdlib.{module_name or 'log'}",
            message,
            detail=detail,
            seq=extracted["seq"],
            batch_id=extracted["batch_id"],
            case_id=extracted["case_id"],
            reply_id=extracted["reply_id"],
            duration_ms=extracted["duration_ms"],
            also_stdlib=False,
            created_at_epoch=float(record.created) if record.created else None,
        )


_DEFAULT_HUB = RuntimeLogHub()
_HANDLER_LOCK = threading.Lock()
_INSTALLED_HANDLER: RuntimeLogHandler | None = None
_ATTACHED_LOGGER_NAMES: tuple[str, ...] = ("uvicorn.error", "support_backend")


def get_log_hub() -> RuntimeLogHub:
    return _DEFAULT_HUB


def attach_log_store(store: Any, *, flush_buffer: bool = False) -> None:
    _DEFAULT_HUB.attach_store(store, flush_buffer=flush_buffer)


def detach_log_store(store: Any | None = None) -> None:
    _DEFAULT_HUB.detach_store(store)


def install_stdlib_log_handler(
    *,
    logger_names: Sequence[str] = _ATTACHED_LOGGER_NAMES,
    hub: RuntimeLogHub | None = None,
) -> RuntimeLogHandler:
    """Attach RuntimeLogHandler to target stdlib loggers idempotently."""
    global _INSTALLED_HANDLER
    target_hub = hub or _DEFAULT_HUB
    with _HANDLER_LOCK:
        if _INSTALLED_HANDLER is not None and _INSTALLED_HANDLER.hub is target_hub:
            handler = _INSTALLED_HANDLER
        else:
            if _INSTALLED_HANDLER is not None:
                uninstall_stdlib_log_handler_locked()
            handler = RuntimeLogHandler(target_hub)
            _INSTALLED_HANDLER = handler
        for name in logger_names:
            logger = logging.getLogger(name)
            if handler not in logger.handlers:
                logger.addHandler(handler)
        return handler


def uninstall_stdlib_log_handler_locked(
    logger_names: Sequence[str] = _ATTACHED_LOGGER_NAMES,
) -> None:
    global _INSTALLED_HANDLER
    handler = _INSTALLED_HANDLER
    if handler is None:
        return
    for name in logger_names:
        logger = logging.getLogger(name)
        if handler in logger.handlers:
            logger.removeHandler(handler)
    _INSTALLED_HANDLER = None


def uninstall_stdlib_log_handler(
    *,
    logger_names: Sequence[str] = _ATTACHED_LOGGER_NAMES,
) -> None:
    with _HANDLER_LOCK:
        uninstall_stdlib_log_handler_locked(logger_names)


async def write_log_async(write: Callable[..., Any], /, *args: Any, **kwargs: Any) -> None:
    """Run a log write without blocking the event loop or cancelling the write."""
    writer = asyncio.create_task(asyncio.to_thread(write, *args, **kwargs))
    try:
        await asyncio.shield(writer)
    except asyncio.CancelledError:
        # Shutdown can cancel a task that is already draining this log write.
        while not writer.done():
            try:
                await asyncio.shield(writer)
            except asyncio.CancelledError:
                continue
        writer.result()
        raise


def emit_log(
    level: str | int,
    component: str,
    event: str,
    summary: str,
    *,
    detail: Mapping[str, Any] | None = None,
    flow_stage: str = "",
    seq: int | None = None,
    batch_id: int | None = None,
    case_id: int | None = None,
    reply_id: int | None = None,
    trace_id: str = "",
    duration_ms: int | None = None,
    store: Any | None = None,
    also_stdlib: bool = True,
) -> SystemLogSnapshot | None:
    return _DEFAULT_HUB.emit(
        level,
        component,
        event,
        summary,
        detail=detail,
        flow_stage=flow_stage,
        seq=seq,
        batch_id=batch_id,
        case_id=case_id,
        reply_id=reply_id,
        trace_id=trace_id,
        duration_ms=duration_ms,
        store=store,
        also_stdlib=also_stdlib,
    )


def log_debug(
    component: str,
    event: str,
    summary: str,
    *,
    detail: Mapping[str, Any] | None = None,
    flow_stage: str = "",
    seq: int | None = None,
    batch_id: int | None = None,
    case_id: int | None = None,
    reply_id: int | None = None,
    trace_id: str = "",
    duration_ms: int | None = None,
    store: Any | None = None,
    also_stdlib: bool = False,
) -> SystemLogSnapshot | None:
    """Record a detailed debug entry (default also_stdlib=False to keep journald concise)."""
    return emit_log(
        "debug",
        component,
        event,
        summary,
        detail=detail,
        flow_stage=flow_stage,
        seq=seq,
        batch_id=batch_id,
        case_id=case_id,
        reply_id=reply_id,
        trace_id=trace_id,
        duration_ms=duration_ms,
        store=store,
        also_stdlib=also_stdlib,
    )


def log_info(
    component: str,
    event: str,
    summary: str,
    *,
    detail: Mapping[str, Any] | None = None,
    flow_stage: str = "",
    seq: int | None = None,
    batch_id: int | None = None,
    case_id: int | None = None,
    reply_id: int | None = None,
    trace_id: str = "",
    duration_ms: int | None = None,
    store: Any | None = None,
    also_stdlib: bool = True,
) -> SystemLogSnapshot | None:
    """Record an important information-flow entry."""
    return emit_log(
        "info",
        component,
        event,
        summary,
        detail=detail,
        flow_stage=flow_stage,
        seq=seq,
        batch_id=batch_id,
        case_id=case_id,
        reply_id=reply_id,
        trace_id=trace_id,
        duration_ms=duration_ms,
        store=store,
        also_stdlib=also_stdlib,
    )


def log_warning(
    component: str,
    event: str,
    summary: str,
    *,
    detail: Mapping[str, Any] | None = None,
    flow_stage: str = "",
    seq: int | None = None,
    batch_id: int | None = None,
    case_id: int | None = None,
    reply_id: int | None = None,
    trace_id: str = "",
    duration_ms: int | None = None,
    store: Any | None = None,
    also_stdlib: bool = True,
) -> SystemLogSnapshot | None:
    """Record a recoverable warning / degradation / rejection."""
    return emit_log(
        "warning",
        component,
        event,
        summary,
        detail=detail,
        flow_stage=flow_stage,
        seq=seq,
        batch_id=batch_id,
        case_id=case_id,
        reply_id=reply_id,
        trace_id=trace_id,
        duration_ms=duration_ms,
        store=store,
        also_stdlib=also_stdlib,
    )


def log_error(
    component: str,
    event: str,
    summary: str,
    *,
    detail: Mapping[str, Any] | None = None,
    flow_stage: str = "",
    seq: int | None = None,
    batch_id: int | None = None,
    case_id: int | None = None,
    reply_id: int | None = None,
    trace_id: str = "",
    duration_ms: int | None = None,
    store: Any | None = None,
    also_stdlib: bool = True,
) -> SystemLogSnapshot | None:
    """Record a severe error / failure / outage."""
    return emit_log(
        "error",
        component,
        event,
        summary,
        detail=detail,
        flow_stage=flow_stage,
        seq=seq,
        batch_id=batch_id,
        case_id=case_id,
        reply_id=reply_id,
        trace_id=trace_id,
        duration_ms=duration_ms,
        store=store,
        also_stdlib=also_stdlib,
    )
