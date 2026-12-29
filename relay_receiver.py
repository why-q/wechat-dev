"""Authenticated self-hosted receiver and outbound reply tester for WeChat Cloud Hosting relay."""

from __future__ import annotations

import asyncio
import hmac
import http.client
import json
import logging
import os
import re
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.error import URLError
from urllib.parse import urlencode
from urllib.request import Request as URLRequest, urlopen

from fastapi import BackgroundTasks, FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse, PlainTextResponse, Response

from support_backend import (
    ArticleArchiveStore,
    DEFAULT_CASE_RELATION_MIN_CONFIDENCE,
    DEFAULT_GRAY_ENROLL_KEYWORD,
    DEFAULT_LONG_ANSWER_CHARS,
    DEFAULT_MAX_WAIT_SECONDS,
    DEFAULT_MIN_SCORE,
    DEFAULT_MONITOR_INTERVAL_SECONDS,
    DEFAULT_MONITOR_RETENTION_DAYS,
    DEFAULT_PRESET_MIN_CONFIDENCE,
    DEFAULT_QUIET_SECONDS,
    DEFAULT_REPLIED_CONTINUITY_WINDOW_SECONDS,
    DEFAULT_ROUTE_CLARIFY_MIN_CONFIDENCE,
    DEFAULT_ROUTE_DIRECT_MIN_CONFIDENCE,
    DEFAULT_ROUTE_EMERGENCY_MIN_CONFIDENCE,
    DEFAULT_ROUTE_FEEDBACK_MIN_CONFIDENCE,
    DEFAULT_ROUTE_PRESET_MIN_CONFIDENCE,
    DEFAULT_TOP_K,
    PresetCatalog,
    ServiceMonitor,
    SupportPipeline,
    SupportResponder,
    SupportStore,
    Tier2KnowledgeResponder,
)

from support_backend.asset_restore import recover_asset_restore
from support_backend.assets_migration import (
    migrate_runtime_assets,
    resolve_active_presets_dirs,
)
from support_backend.dashboard import router as _dashboard_router
from support_backend.filter_rules import FilterRuleCatalog
from support_backend.knowledge import recover_tier2_index
from support_backend.learned_rules import DEFAULT_LEARN_AUTO_MIN_READERS
from support_backend.llm_client import UnifiedModelRouter
from support_backend.media import (
    DEFAULT_CONTEXT_MEDIA_WINDOW_SECONDS,
    MAX_IMAGE_BYTES,
    MediaStore,
    StaffFeedbackMediaStore,
    is_allowed_wechat_pic_url,
    recover_pending_uploads,
    validate_image_bytes,
)
from support_backend.model_config import ModelRegistry
from support_backend.relay_event_store import RelayEventStoreCore as _RelayEventStoreCore
from support_backend.relay_history_store import RelayEventHistoryMixin as _RelayEventHistoryMixin
from support_backend.policies import PolicyCatalog
from support_backend.prompts import PromptCatalog
from support_backend.rag_pipeline import RagPromotionManager
from support_backend.templates import TemplateCatalog
from support_backend.runtime_logs import (
    attach_log_store,
    detach_log_store,
    format_exception_detail,
    install_stdlib_log_handler,
    log_debug,
    log_error,
    log_info,
    log_warning,
    mask_reader_id,
    uninstall_stdlib_log_handler,
)

from support_backend.shared import (
    atomic_write_text as _atomic_write_text,
    MAX_CUSTOMER_MESSAGE_BYTES,
    build_ssrf_safe_opener,
    env_bool as _env_bool,
    env_float as _env_float,
    env_int as _env_int,
    parse_allowlist as _parse_allowlist,
    safe_token as _safe_token,
    truncate_utf8 as _truncate_utf8,
    wechat_delivery_reason,
)


from support_backend.relay_client import (
    RelayClientDependencies as _RelayClientDependencies,
    RelayClientSettings as _RelayClientSettings,
    WeChatCredentialsMissingError,
    WeChatDirectClient as _WeChatDirectClientCore,
    WeChatTransportError,
)


import support_backend.relay_routes as _relay_routes
from support_backend.relay_routes import RelayRouteDependencies as _RelayRouteDependencies


import support_backend.relay_lifecycle as _relay_lifecycle
from support_backend.relay_lifecycle import RelayLifecycleDependencies as _RelayLifecycleDependencies


import support_backend.relay_runtime as _relay_runtime
from support_backend.relay_runtime import RelayRuntimeDependencies as _RelayRuntimeDependencies


_AUTH_TOKEN = os.environ.get("RELAY_AUTH_TOKEN", "")
_INGEST_TOKEN = os.environ.get("RELAY_INGEST_TOKEN", "").strip()
_ADMIN_TOKEN = os.environ.get("RELAY_ADMIN_TOKEN", "").strip()
_LOG_PATH = Path(os.environ.get("RELAY_LOG_PATH", "data/relay-events.jsonl"))
_RELAY_LOG_RETENTION_SECONDS = (_env_int("RELAY_LOG_RETENTION_DAYS", 30) or 30) * 86400
_SUPPORT_DB_PATH_RAW = os.environ.get("SUPPORT_DB_PATH", "").strip()
_SUPPORT_QUIET_SECONDS = _env_float("SUPPORT_QUIET_SECONDS", DEFAULT_QUIET_SECONDS)
_SUPPORT_MAX_WAIT_SECONDS = _env_float("SUPPORT_MAX_WAIT_SECONDS", DEFAULT_MAX_WAIT_SECONDS)
_SUPPORT_MERGE_ENABLED = _env_bool("SUPPORT_MERGE_ENABLED", default=False)
_SUPPORT_IMMEDIATE_MAX_PREEMPTS: int | None = _env_int("SUPPORT_IMMEDIATE_MAX_PREEMPTS", -1)
if _SUPPORT_IMMEDIATE_MAX_PREEMPTS == -1:
    _SUPPORT_IMMEDIATE_MAX_PREEMPTS = None
_SUPPORT_AUTO_REPLY_ENABLED = _env_bool("SUPPORT_AUTO_REPLY_ENABLED", default=False)
_SUPPORT_AUTO_REPLY_SHADOW_LEVEL = os.environ.get("SUPPORT_AUTO_REPLY_SHADOW_LEVEL", "")
_SUPPORT_AUTO_REPLY_ALLOWLIST = _parse_allowlist(
    os.environ.get("SUPPORT_AUTO_REPLY_ALLOWLIST", "")
)
_SUPPORT_GRAY_ENROLL_KEYWORD = os.environ.get(
    "SUPPORT_GRAY_ENROLL_KEYWORD", DEFAULT_GRAY_ENROLL_KEYWORD
).strip()
_SUPPORT_CORPUS_DIR_RAW = os.environ.get("SUPPORT_CORPUS_DIR", "rag-poc/corpus").strip()
_SUPPORT_ARTICLES_DIR_RAW = os.environ.get("SUPPORT_ARTICLES_DIR", "").strip()
_SUPPORT_MEDIA_DIR_RAW = os.environ.get("SUPPORT_MEDIA_DIR", "").strip()
_SUPPORT_STAFF_FEEDBACK_MEDIA_DIR_RAW = os.environ.get(
    "SUPPORT_STAFF_FEEDBACK_MEDIA_DIR", ""
).strip()
_SUPPORT_INDEX_DIR_RAW = os.environ.get("SUPPORT_INDEX_DIR", "rag-poc/index_v2").strip()
_SUPPORT_CONTEXT_MEDIA_WINDOW_SECONDS = max(
    0.0,
    _env_float("SUPPORT_CONTEXT_MEDIA_WINDOW_SECONDS", DEFAULT_CONTEXT_MEDIA_WINDOW_SECONDS),
)
_SUPPORT_PRESET_MIN_CONFIDENCE = _env_float(
    "SUPPORT_PRESET_MIN_CONFIDENCE", DEFAULT_PRESET_MIN_CONFIDENCE
)
_SUPPORT_CASE_RELATION_MIN_CONFIDENCE = _env_float(
    "SUPPORT_CASE_RELATION_MIN_CONFIDENCE", DEFAULT_CASE_RELATION_MIN_CONFIDENCE
)
_SUPPORT_ROUTE_DIRECT_MIN_CONFIDENCE = _env_float(
    "SUPPORT_ROUTE_DIRECT_MIN_CONFIDENCE", DEFAULT_ROUTE_DIRECT_MIN_CONFIDENCE
)
_SUPPORT_ROUTE_FEEDBACK_MIN_CONFIDENCE = _env_float(
    "SUPPORT_ROUTE_FEEDBACK_MIN_CONFIDENCE", DEFAULT_ROUTE_FEEDBACK_MIN_CONFIDENCE
)
_SUPPORT_ROUTE_PRESET_MIN_CONFIDENCE = _env_float(
    "SUPPORT_ROUTE_PRESET_MIN_CONFIDENCE", DEFAULT_ROUTE_PRESET_MIN_CONFIDENCE
)
_SUPPORT_ROUTE_CLARIFY_MIN_CONFIDENCE = _env_float(
    "SUPPORT_ROUTE_CLARIFY_MIN_CONFIDENCE", DEFAULT_ROUTE_CLARIFY_MIN_CONFIDENCE
)
_SUPPORT_ROUTE_EMERGENCY_MIN_CONFIDENCE = _env_float(
    "SUPPORT_ROUTE_EMERGENCY_MIN_CONFIDENCE", DEFAULT_ROUTE_EMERGENCY_MIN_CONFIDENCE
)
_SUPPORT_AUTO_LEARN_ENABLED = _env_bool("SUPPORT_AUTO_LEARN_ENABLED", True)
_SUPPORT_RAG_PRESET_SCAN_ENABLED = _env_bool("SUPPORT_RAG_PRESET_SCAN_ENABLED", False)
_SUPPORT_LEARN_AUTO_MIN_CONFIDENCE = _env_float("SUPPORT_LEARN_AUTO_MIN_CONFIDENCE", 0.92)
# A quorum above the privacy limit leaves captures available for manual review.
_SUPPORT_LEARN_AUTO_MIN_READERS = max(
    1, _env_int("SUPPORT_LEARN_AUTO_MIN_READERS", DEFAULT_LEARN_AUTO_MIN_READERS)
)
_SUPPORT_REPLIED_CONTINUITY_WINDOW_SECONDS = _env_float(
    "SUPPORT_REPLIED_CONTINUITY_WINDOW_SECONDS", DEFAULT_REPLIED_CONTINUITY_WINDOW_SECONDS
)
_SUPPORT_CLOSED_REOPEN_WINDOW_SECONDS = _env_float(
    "SUPPORT_CLOSED_REOPEN_WINDOW_SECONDS", 259200.0
)
_SUPPORT_LONG_ANSWER_CHARS = _env_int("SUPPORT_LONG_ANSWER_CHARS", DEFAULT_LONG_ANSWER_CHARS)
_SUPPORT_TIER2_ENABLED = _env_bool("SUPPORT_TIER2_ENABLED", default=True)
_SUPPORT_TIER2_TOP_K = _env_int("SUPPORT_TIER2_TOP_K", DEFAULT_TOP_K) or DEFAULT_TOP_K
_SUPPORT_TIER2_MIN_SCORE = _env_float("SUPPORT_TIER2_MIN_SCORE", DEFAULT_MIN_SCORE)
_SUPPORT_MONITOR_ENABLED = _env_bool("SUPPORT_MONITOR_ENABLED", default=True)
_SUPPORT_MONITOR_INTERVAL_SECONDS = max(
    30.0,
    _env_float("SUPPORT_MONITOR_INTERVAL_SECONDS", DEFAULT_MONITOR_INTERVAL_SECONDS),
)
_SUPPORT_MONITOR_RETENTION_DAYS = max(
    1,
    _env_int("SUPPORT_MONITOR_RETENTION_DAYS", DEFAULT_MONITOR_RETENTION_DAYS),
)
_SUPPORT_LOG_RETENTION_DAYS = max(1, _env_int("SUPPORT_LOG_RETENTION_DAYS", 7))
_SUPPORT_LOG_DEBUG_RETENTION_DAYS = max(1, _env_int("SUPPORT_LOG_DEBUG_RETENTION_DAYS", 3))
_SUPPORT_LOG_MAX_ROWS = max(100, _env_int("SUPPORT_LOG_MAX_ROWS", 50000))
_SUPPORT_MAX_CONCURRENT_TRIAGE = max(1, _env_int("SUPPORT_MAX_CONCURRENT_TRIAGE", 4))
_APP_ID = os.environ.get("WECHAT_APP_ID", "")
_APP_SECRET = os.environ.get("WECHAT_APP_SECRET", "")
_CLOUD_EXPECTED_SOURCE = os.environ.get("WECHAT_CLOUD_EXPECTED_SOURCE", "").strip()
_CLOUD_EXPECTED_ENV = os.environ.get("WECHAT_CLOUD_EXPECTED_ENV", "").strip()
_CLOUD_EXPECTED_APPID = os.environ.get("WECHAT_CLOUD_EXPECTED_APPID", "").strip()
_DIRECT_ECHO_TEXT = os.environ.get("RELAY_DIRECT_ECHO_TEXT", "").strip()
_CLOUD_ECHO_TEXT = os.environ.get("RELAY_CLOUD_ECHO_TEXT", "").strip()

MAX_BODY_BYTES = 512 * 1024
# A 256 KiB callback can expand twice each in raw_body and parsed fields, plus headers.
MAX_WECHAT_ENVELOPE_BYTES = 2 * 1024 * 1024
MAX_UPSTREAM_RESPONSE_BYTES = 1 * 1024 * 1024
MAX_TEST_REPLY_CHARS = 2000
MAX_USER_ID_CHARS = 128
MAX_CASE_SUMMARY_CHARS = 512
MAX_CASE_MESSAGE_CHARS = 4096
_MAX_RECENT_EVENTS = 200
_HTTP_TIMEOUT_SECONDS = 5
_MEDIA_HTTP_TIMEOUT_SECONDS = 15
_PIC_URL_HTTP_TIMEOUT_SECONDS = 10
_ACCESS_TOKEN_REFRESH_MARGIN_SECONDS = 60
_HEADERS = {"Cache-Control": "no-store"}
_LOGGER = logging.getLogger("uvicorn.error")

_MULTIPART_MIME_TO_EXT: dict[str, str] = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/gif": ".gif",
    "image/webp": ".webp",
}
_SAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9_-]+")
_SAFE_MIME_RE = re.compile(r"^[A-Za-z0-9.+-]+/[A-Za-z0-9.+-]+$")


def _sanitize_multipart_filename(filename: str, *, mime_type: str) -> str:
    ext = _MULTIPART_MIME_TO_EXT.get((mime_type or "").strip().lower(), ".png")
    raw = str(filename or "").replace("\\", "/").rsplit("/", 1)[-1].strip()
    stem = raw.rsplit(".", 1)[0] if "." in raw else raw
    ascii_stem = "".join(ch for ch in stem if ch.isascii())
    cleaned = _SAFE_FILENAME_RE.sub("_", ascii_stem).strip("_-")[:64].strip("_-")
    if not cleaned:
        cleaned = "reply"
    return f"{cleaned}{ext}"


def _build_multipart_image_body(
    image_bytes: bytes,
    *,
    filename: str,
    mime_type: str,
    field_name: str = "media",
) -> tuple[bytes, str]:
    raw_mime = (mime_type or "").strip().lower()
    safe_mime = raw_mime if _SAFE_MIME_RE.match(raw_mime) else "application/octet-stream"
    safe_filename = _sanitize_multipart_filename(filename, mime_type=safe_mime)
    raw_field = "".join(ch for ch in str(field_name or "") if ch.isascii())
    safe_field = _SAFE_FILENAME_RE.sub("_", raw_field).strip("_-") or "media"
    payload = bytes(image_bytes)
    boundary = f"----WeChatRelayBoundary{uuid.uuid4().hex}"
    while boundary.encode("ascii") in payload:
        boundary = f"----WeChatRelayBoundary{uuid.uuid4().hex}"
    header = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="{safe_field}"; filename="{safe_filename}"\r\n'
        f"Content-Type: {safe_mime}\r\n"
        f"\r\n"
    ).encode("ascii")
    trailer = f"\r\n--{boundary}--\r\n".encode("ascii")
    return header + payload + trailer, f"multipart/form-data; boundary={boundary}"








def _request_json(
    url: str,
    payload: dict[str, object] | None = None,
    *,
    max_bytes: int = MAX_UPSTREAM_RESPONSE_BYTES,
) -> dict[str, object]:
    headers = {"Accept": "application/json"}
    data = None
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    req = URLRequest(url, data=data, headers=headers)
    with urlopen(req, timeout=_HTTP_TIMEOUT_SECONDS) as response:
        raw = response.read(max_bytes + 1)
        if len(raw) > max_bytes:
            raise ValueError(f"WeChat API response exceeded {max_bytes} bytes")
        result = json.loads(raw.decode("utf-8"))
    if not isinstance(result, dict):
        raise ValueError("WeChat API returned a non-object response")
    return result


_RETRYABLE_TOKEN_ERRCODES = frozenset({40001, 40014, 42001})


class _WeChatDirectClient(_WeChatDirectClientCore):
    def __init__(self) -> None:
        super().__init__(
            _RelayClientDependencies(
                app_id=lambda: _APP_ID,
                app_secret=lambda: _APP_SECRET,
                request_json=lambda *args, **kwargs: _request_json(*args, **kwargs),
                urlopen=lambda *args, **kwargs: urlopen(*args, **kwargs),
                url_request=lambda *args, **kwargs: URLRequest(*args, **kwargs),
                urlencode=lambda *args, **kwargs: urlencode(*args, **kwargs),
                http=http,
                url_error=URLError,
                time=time,
                settings=lambda: _RelayClientSettings(
                    access_token_refresh_margin_seconds=_ACCESS_TOKEN_REFRESH_MARGIN_SECONDS,
                    pic_url_http_timeout_seconds=_PIC_URL_HTTP_TIMEOUT_SECONDS,
                    media_http_timeout_seconds=_MEDIA_HTTP_TIMEOUT_SECONDS,
                    retryable_token_errcodes=_RETRYABLE_TOKEN_ERRCODES,
                    max_image_bytes=MAX_IMAGE_BYTES,
                    max_upstream_response_bytes=MAX_UPSTREAM_RESPONSE_BYTES,
                    max_customer_message_bytes=MAX_CUSTOMER_MESSAGE_BYTES,
                ),
                build_ssrf_safe_opener=lambda *args, **kwargs: build_ssrf_safe_opener(*args, **kwargs),
                is_allowed_wechat_pic_url=lambda *args, **kwargs: is_allowed_wechat_pic_url(*args, **kwargs),
                validate_image_bytes=lambda *args, **kwargs: validate_image_bytes(*args, **kwargs),
                wechat_delivery_reason=lambda *args, **kwargs: wechat_delivery_reason(*args, **kwargs),
                build_multipart_image_body=lambda *args, **kwargs: _build_multipart_image_body(*args, **kwargs),
                truncate_utf8=lambda *args, **kwargs: _truncate_utf8(*args, **kwargs),
            )
        )


_DIRECT_CLIENT = _WeChatDirectClient()


def _record_timestamp_epoch(item: dict[str, Any]) -> float | None:
    for field in ("relay_received_at_utc", "received_at_utc"):
        raw = item.get(field)
        if not isinstance(raw, str) or not raw.strip():
            continue
        cleaned = raw.strip()
        if cleaned.endswith("Z"):
            cleaned = cleaned[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(cleaned)
        except ValueError:
            continue
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.timestamp()
    return None


def _record_expired(item: dict[str, Any], cutoff: float) -> bool:
    timestamp = _record_timestamp_epoch(item)
    return timestamp is not None and timestamp < cutoff


class RelayEventStore(_RelayEventStoreCore, _RelayEventHistoryMixin):
    """Retained callback log with a private disk index and pending SQLite imports."""

    def __init__(
        self,
        log_path: Path,
        *,
        max_recent: int = _MAX_RECENT_EVENTS,
        recover_epoch: int | None = None,
        restore_epoch: int | None = None,
    ) -> None:
        self._datetime_module = lambda: datetime
        self._relay_log_retention_seconds = lambda: _RELAY_LOG_RETENTION_SECONDS
        self._record_expired = lambda item, cutoff: _record_expired(item, cutoff)
        self._atomic_write_text = lambda *args, **kwargs: _atomic_write_text(*args, **kwargs)
        super().__init__(
            log_path,
            max_recent=max_recent,
            recover_epoch=recover_epoch,
            restore_epoch=restore_epoch,
        )


def _relay_runtime_dependencies() -> _RelayRuntimeDependencies:
    return _RelayRuntimeDependencies(
        ArticleArchiveStore=ArticleArchiveStore,
        RelayEventStore=RelayEventStore,
        SupportPipeline=SupportPipeline,
        SupportStore=SupportStore,
        _ADMIN_TOKEN=_ADMIN_TOKEN,
        _AUTH_TOKEN=_AUTH_TOKEN,
        _DIRECT_CLIENT=_DIRECT_CLIENT,
        _INGEST_TOKEN=_INGEST_TOKEN,
        _LOG_PATH=_LOG_PATH,
        _SUPPORT_ARTICLES_DIR_RAW=_SUPPORT_ARTICLES_DIR_RAW,
        _SUPPORT_AUTO_REPLY_ALLOWLIST=_SUPPORT_AUTO_REPLY_ALLOWLIST,
        _SUPPORT_AUTO_REPLY_ENABLED=_SUPPORT_AUTO_REPLY_ENABLED,
        _SUPPORT_AUTO_REPLY_SHADOW_LEVEL=_SUPPORT_AUTO_REPLY_SHADOW_LEVEL,
        _SUPPORT_CONTEXT_MEDIA_WINDOW_SECONDS=_SUPPORT_CONTEXT_MEDIA_WINDOW_SECONDS,
        _SUPPORT_DB_PATH_RAW=_SUPPORT_DB_PATH_RAW,
        _SUPPORT_GRAY_ENROLL_KEYWORD=_SUPPORT_GRAY_ENROLL_KEYWORD,
        _SUPPORT_IMMEDIATE_MAX_PREEMPTS=_SUPPORT_IMMEDIATE_MAX_PREEMPTS,
        _SUPPORT_LOG_DEBUG_RETENTION_DAYS=_SUPPORT_LOG_DEBUG_RETENTION_DAYS,
        _SUPPORT_LOG_MAX_ROWS=_SUPPORT_LOG_MAX_ROWS,
        _SUPPORT_LOG_RETENTION_DAYS=_SUPPORT_LOG_RETENTION_DAYS,
        _SUPPORT_MAX_CONCURRENT_TRIAGE=_SUPPORT_MAX_CONCURRENT_TRIAGE,
        _SUPPORT_MEDIA_DIR_RAW=_SUPPORT_MEDIA_DIR_RAW,
        _SUPPORT_MERGE_ENABLED=_SUPPORT_MERGE_ENABLED,
        _SUPPORT_QUIET_SECONDS=_SUPPORT_QUIET_SECONDS,
        _SUPPORT_STAFF_FEEDBACK_MEDIA_DIR_RAW=_SUPPORT_STAFF_FEEDBACK_MEDIA_DIR_RAW,
    )


def _effective_ingest_token() -> str:
    return _relay_runtime._effective_ingest_token(_relay_runtime_dependencies())


def _effective_admin_token() -> str:
    return _relay_runtime._effective_admin_token(_relay_runtime_dependencies())


def _verify_bearer_token(request: Request, *, scope: str = "admin") -> None:
    return _relay_runtime._verify_bearer_token(_relay_runtime_dependencies(), request=request, scope=scope)


def _get_store(application: FastAPI) -> RelayEventStore:
    return _relay_runtime._get_store(_relay_runtime_dependencies(), application=application)


def _resolve_articles_dir(db_path: Path | None = None) -> Path:
    return _relay_runtime._resolve_articles_dir(_relay_runtime_dependencies(), db_path=db_path)


def _resolve_media_dir(db_path: Path | None = None) -> Path:
    return _relay_runtime._resolve_media_dir(_relay_runtime_dependencies(), db_path=db_path)


def _resolve_staff_feedback_media_dir(db_path: Path | None = None) -> Path:
    return _relay_runtime._resolve_staff_feedback_media_dir(_relay_runtime_dependencies(), db_path=db_path)


def _accepted_init_params(cls: type[Any]) -> tuple[frozenset[str], bool]:
    return _relay_runtime._accepted_init_params(_relay_runtime_dependencies(), cls=cls)


def _build_support_store_kwargs(
    *,
    max_wait_seconds: float,
    media_store: MediaStore,
    staff_feedback_media_store: StaffFeedbackMediaStore | None = None,
    store_cls: type[Any] | None = None,
) -> dict[str, Any]:
    return _relay_runtime._build_support_store_kwargs(
        _relay_runtime_dependencies(),
        max_wait_seconds=max_wait_seconds,
        media_store=media_store,
        staff_feedback_media_store=staff_feedback_media_store,
        store_cls=store_cls,
    )


def _build_support_pipeline_kwargs(
    *,
    triage_fn: Any,
    on_purge: Any,
    pipeline_cls: type[Any] | None = None,
) -> dict[str, Any]:
    return _relay_runtime._build_support_pipeline_kwargs(
        _relay_runtime_dependencies(),
        triage_fn=triage_fn,
        on_purge=on_purge,
        pipeline_cls=pipeline_cls,
    )


def _get_article_store(application: FastAPI) -> ArticleArchiveStore:
    return _relay_runtime._get_article_store(_relay_runtime_dependencies(), application=application)


def _get_support_pipeline(application: FastAPI) -> SupportPipeline | None:
    return _relay_runtime._get_support_pipeline(_relay_runtime_dependencies(), application=application)


def _require_support_pipeline(application: FastAPI) -> SupportPipeline:
    return _relay_runtime._require_support_pipeline(_relay_runtime_dependencies(), application=application)


def _require_authed_pipeline(request: Request) -> SupportPipeline:
    return _relay_runtime._require_authed_pipeline(_relay_runtime_dependencies(), request=request)


async def _run_direct_echo(seq: int, to_user: str, text: str) -> None:
    try:
        result = await asyncio.to_thread(_DIRECT_CLIENT.send_text, to_user, text)
    except WeChatCredentialsMissingError:
        _LOGGER.warning("Relay direct echo skipped: seq=%d reason=missing_credentials", seq)
        return
    except WeChatTransportError as exc:
        _LOGGER.warning("Relay direct echo failed: seq=%d reason=%s", seq, str(exc) or "transport_error")
        return
    _LOGGER.info(
        "Relay direct echo finished: seq=%d ok=%s errcode=%d duration_ms=%d",
        seq,
        str(result["ok"]).lower(),
        result["errcode"],
        result["duration_ms"],
    )


async def _read_json_object(
    request: Request,
    *,
    allow_empty: bool = False,
    max_bytes: int = MAX_BODY_BYTES,
) -> dict[str, Any]:
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > max_bytes:
            limit_kib = max(1, max_bytes // 1024)
            raise HTTPException(413, f"message exceeds {limit_kib} KiB")
        body.extend(chunk)
    if allow_empty and not body.strip():
        return {}
    try:
        payload = json.loads(bytes(body).decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
        raise HTTPException(400, "invalid JSON") from None
    if not isinstance(payload, dict):
        raise HTTPException(422, "JSON object required")
    return payload


def _relay_lifecycle_dependencies() -> _RelayLifecycleDependencies:
    return _RelayLifecycleDependencies(
        module_file=__file__,
        ArticleArchiveStore=ArticleArchiveStore,
        FilterRuleCatalog=FilterRuleCatalog,
        MediaStore=MediaStore,
        ModelRegistry=ModelRegistry,
        PolicyCatalog=PolicyCatalog,
        PresetCatalog=PresetCatalog,
        PromptCatalog=PromptCatalog,
        RagPromotionManager=RagPromotionManager,
        RelayEventStore=RelayEventStore,
        ServiceMonitor=ServiceMonitor,
        StaffFeedbackMediaStore=StaffFeedbackMediaStore,
        SupportPipeline=SupportPipeline,
        SupportResponder=SupportResponder,
        SupportStore=SupportStore,
        TemplateCatalog=TemplateCatalog,
        Tier2KnowledgeResponder=Tier2KnowledgeResponder,
        UnifiedModelRouter=UnifiedModelRouter,
        _APP_ID=_APP_ID,
        _APP_SECRET=_APP_SECRET,
        _CLOUD_ECHO_TEXT=_CLOUD_ECHO_TEXT,
        _CLOUD_EXPECTED_APPID=_CLOUD_EXPECTED_APPID,
        _CLOUD_EXPECTED_ENV=_CLOUD_EXPECTED_ENV,
        _CLOUD_EXPECTED_SOURCE=_CLOUD_EXPECTED_SOURCE,
        _DIRECT_CLIENT=_DIRECT_CLIENT,
        _DIRECT_ECHO_TEXT=_DIRECT_ECHO_TEXT,
        _LOGGER=_LOGGER,
        _LOG_PATH=_LOG_PATH,
        _SUPPORT_AUTO_LEARN_ENABLED=_SUPPORT_AUTO_LEARN_ENABLED,
        _SUPPORT_AUTO_REPLY_ENABLED=_SUPPORT_AUTO_REPLY_ENABLED,
        _SUPPORT_CASE_RELATION_MIN_CONFIDENCE=_SUPPORT_CASE_RELATION_MIN_CONFIDENCE,
        _SUPPORT_CLOSED_REOPEN_WINDOW_SECONDS=_SUPPORT_CLOSED_REOPEN_WINDOW_SECONDS,
        _SUPPORT_CORPUS_DIR_RAW=_SUPPORT_CORPUS_DIR_RAW,
        _SUPPORT_DB_PATH_RAW=_SUPPORT_DB_PATH_RAW,
        _SUPPORT_GRAY_ENROLL_KEYWORD=_SUPPORT_GRAY_ENROLL_KEYWORD,
        _SUPPORT_IMMEDIATE_MAX_PREEMPTS=_SUPPORT_IMMEDIATE_MAX_PREEMPTS,
        _SUPPORT_INDEX_DIR_RAW=_SUPPORT_INDEX_DIR_RAW,
        _SUPPORT_LEARN_AUTO_MIN_CONFIDENCE=_SUPPORT_LEARN_AUTO_MIN_CONFIDENCE,
        _SUPPORT_LEARN_AUTO_MIN_READERS=_SUPPORT_LEARN_AUTO_MIN_READERS,
        _SUPPORT_LOG_DEBUG_RETENTION_DAYS=_SUPPORT_LOG_DEBUG_RETENTION_DAYS,
        _SUPPORT_LOG_MAX_ROWS=_SUPPORT_LOG_MAX_ROWS,
        _SUPPORT_LOG_RETENTION_DAYS=_SUPPORT_LOG_RETENTION_DAYS,
        _SUPPORT_LONG_ANSWER_CHARS=_SUPPORT_LONG_ANSWER_CHARS,
        _SUPPORT_MAX_WAIT_SECONDS=_SUPPORT_MAX_WAIT_SECONDS,
        _SUPPORT_MERGE_ENABLED=_SUPPORT_MERGE_ENABLED,
        _SUPPORT_MONITOR_ENABLED=_SUPPORT_MONITOR_ENABLED,
        _SUPPORT_MONITOR_INTERVAL_SECONDS=_SUPPORT_MONITOR_INTERVAL_SECONDS,
        _SUPPORT_MONITOR_RETENTION_DAYS=_SUPPORT_MONITOR_RETENTION_DAYS,
        _SUPPORT_PRESET_MIN_CONFIDENCE=_SUPPORT_PRESET_MIN_CONFIDENCE,
        _SUPPORT_QUIET_SECONDS=_SUPPORT_QUIET_SECONDS,
        _SUPPORT_RAG_PRESET_SCAN_ENABLED=_SUPPORT_RAG_PRESET_SCAN_ENABLED,
        _SUPPORT_REPLIED_CONTINUITY_WINDOW_SECONDS=_SUPPORT_REPLIED_CONTINUITY_WINDOW_SECONDS,
        _SUPPORT_ROUTE_CLARIFY_MIN_CONFIDENCE=_SUPPORT_ROUTE_CLARIFY_MIN_CONFIDENCE,
        _SUPPORT_ROUTE_DIRECT_MIN_CONFIDENCE=_SUPPORT_ROUTE_DIRECT_MIN_CONFIDENCE,
        _SUPPORT_ROUTE_EMERGENCY_MIN_CONFIDENCE=_SUPPORT_ROUTE_EMERGENCY_MIN_CONFIDENCE,
        _SUPPORT_ROUTE_FEEDBACK_MIN_CONFIDENCE=_SUPPORT_ROUTE_FEEDBACK_MIN_CONFIDENCE,
        _SUPPORT_ROUTE_PRESET_MIN_CONFIDENCE=_SUPPORT_ROUTE_PRESET_MIN_CONFIDENCE,
        _SUPPORT_TIER2_ENABLED=_SUPPORT_TIER2_ENABLED,
        _SUPPORT_TIER2_MIN_SCORE=_SUPPORT_TIER2_MIN_SCORE,
        _SUPPORT_TIER2_TOP_K=_SUPPORT_TIER2_TOP_K,
        _build_support_pipeline_kwargs=_build_support_pipeline_kwargs,
        _build_support_store_kwargs=_build_support_store_kwargs,
        _clear_application_state=_clear_application_state,
        _effective_admin_token=_effective_admin_token,
        _effective_ingest_token=_effective_ingest_token,
        _resolve_articles_dir=_resolve_articles_dir,
        _resolve_media_dir=_resolve_media_dir,
        _resolve_staff_feedback_media_dir=_resolve_staff_feedback_media_dir,
        attach_log_store=attach_log_store,
        detach_log_store=detach_log_store,
        format_exception_detail=format_exception_detail,
        install_stdlib_log_handler=install_stdlib_log_handler,
        log_info=log_info,
        log_warning=log_warning,
        migrate_runtime_assets=migrate_runtime_assets,
        recover_asset_restore=recover_asset_restore,
        recover_pending_uploads=recover_pending_uploads,
        recover_tier2_index=recover_tier2_index,
        resolve_active_presets_dirs=resolve_active_presets_dirs,
        uninstall_stdlib_log_handler=uninstall_stdlib_log_handler,
    )


@asynccontextmanager
async def _lifespan(application: FastAPI):
    async with _relay_lifecycle.lifespan(application, _relay_lifecycle_dependencies()):
        yield


def _clear_application_state(application: FastAPI) -> None:
    application.state.service_monitor = None
    application.state.support_responder = None
    application.state.support_pipeline = None
    application.state.model_router = None
    application.state.model_registry = None
    application.state.article_store = None
    application.state.media_store = None
    application.state.relay_store = None
    application.state.rag_promotion_manager = None
    application.state.eval_workspace = None
    application.state.eval_dir = None
    application.state.templates_dir = None
    application.state.filters_dir = None
    application.state.prompts_dir = None
    application.state.policies_dir = None
    application.state.seed_assets_dir = None


app = FastAPI(
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
    redirect_slashes=False,
    lifespan=_lifespan,
)


@app.middleware("http")
async def _log_unhandled_http_errors(request: Request, call_next):
    try:
        return await call_next(request)
    except Exception as exc:
        pipeline = _get_support_pipeline(request.app)
        store = pipeline.store if pipeline is not None else None
        log_error(
            "relay",
            "http.unhandled_error",
            f"HTTP 请求未捕获异常：{request.method} {request.url.path} ({type(exc).__name__})",
            flow_stage="HTTP 请求 → 未捕获异常",
            detail={
                **format_exception_detail(exc),
                "method": request.method,
                "path": request.url.path,
            },
            store=store,
        )
        raise


app.include_router(_dashboard_router)


@app.get("/healthz", response_class=PlainTextResponse)
async def health() -> PlainTextResponse:
    return PlainTextResponse("ok", headers=_HEADERS)


def _verify_cloud_headers(payload: dict[str, Any]) -> None:
    checks = (
        ("x-wx-source", _CLOUD_EXPECTED_SOURCE),
        ("x-wx-env", _CLOUD_EXPECTED_ENV),
        ("x-wx-appid", _CLOUD_EXPECTED_APPID),
    )
    if not any(expected for _, expected in checks):
        return
    wx_headers = payload.get("wx_headers")
    for header_name, expected in checks:
        if not expected:
            continue
        actual = wx_headers.get(header_name, "") if isinstance(wx_headers, dict) else ""
        if (
            not isinstance(actual, str)
            or not actual
            or not hmac.compare_digest(actual.encode("utf-8"), expected.encode("utf-8"))
        ):
            log_warning(
                "relay",
                "wechat.cloud_header_rejected",
                f"云托管回调头校验未通过：{header_name}",
                flow_stage="微信云托管 → 校验拒绝",
                detail={"reason": "header_mismatch", "header": header_name},
                also_stdlib=False,
            )
            _LOGGER.warning(
                "Relay cloud callback rejected: reason=header_mismatch header=%s",
                header_name,
                extra={"_runtime_log_recorded": True},
            )
            raise HTTPException(403, "invalid cloud push source")


def _relay_route_dependencies() -> _RelayRouteDependencies:
    return _RelayRouteDependencies(
        MAX_CASE_MESSAGE_CHARS=MAX_CASE_MESSAGE_CHARS,
        MAX_CASE_SUMMARY_CHARS=MAX_CASE_SUMMARY_CHARS,
        MAX_TEST_REPLY_CHARS=MAX_TEST_REPLY_CHARS,
        MAX_USER_ID_CHARS=MAX_USER_ID_CHARS,
        MAX_WECHAT_ENVELOPE_BYTES=MAX_WECHAT_ENVELOPE_BYTES,
        _CLOUD_ECHO_TEXT=_CLOUD_ECHO_TEXT,
        _DIRECT_CLIENT=_DIRECT_CLIENT,
        _DIRECT_ECHO_TEXT=_DIRECT_ECHO_TEXT,
        _HEADERS=_HEADERS,
        _LOGGER=_LOGGER,
        _get_article_store=_get_article_store,
        _get_store=_get_store,
        _get_support_pipeline=_get_support_pipeline,
        _read_json_object=_read_json_object,
        _require_authed_pipeline=_require_authed_pipeline,
        _require_support_pipeline=_require_support_pipeline,
        _run_direct_echo=_run_direct_echo,
        _safe_token=_safe_token,
        _verify_bearer_token=_verify_bearer_token,
        _verify_cloud_headers=_verify_cloud_headers,
        log_debug=log_debug,
        log_error=log_error,
        log_info=log_info,
        log_warning=log_warning,
        mask_reader_id=mask_reader_id,
        wechat_delivery_reason=wechat_delivery_reason,
    )


@app.post("/relay/heartbeat", status_code=204, response_class=Response)
async def receive_cloud_heartbeat(request: Request) -> Response:
    return await _relay_routes.receive_cloud_heartbeat(_relay_route_dependencies(), request)


@app.post("/relay/wechat", response_class=JSONResponse)
async def receive_forwarded_wechat(
    request: Request, background_tasks: BackgroundTasks
) -> JSONResponse:
    return await _relay_routes.receive_forwarded_wechat(
        _relay_route_dependencies(), request, background_tasks
    )


@app.get("/relay/events", response_class=JSONResponse)
async def list_forwarded_events(
    request: Request,
    limit: int = Query(default=20, ge=1, le=100),
) -> JSONResponse:
    return await _relay_routes.list_forwarded_events(_relay_route_dependencies(), request, limit)


@app.post("/relay/send-test", response_class=JSONResponse)
async def send_test_reply(request: Request) -> JSONResponse:
    return await _relay_routes.send_test_reply(_relay_route_dependencies(), request)


@app.get("/relay/support/overview", response_class=JSONResponse)
async def support_overview(request: Request) -> JSONResponse:
    return await _relay_routes.support_overview(_relay_route_dependencies(), request)


@app.get("/relay/support/allowlist", response_class=JSONResponse)
async def list_support_allowlist(
    request: Request,
    limit: int = Query(default=200, ge=1, le=200),
) -> JSONResponse:
    return await _relay_routes.list_support_allowlist(_relay_route_dependencies(), request, limit)


@app.post("/relay/support/allowlist/remove", response_class=JSONResponse)
async def remove_support_allowlist(request: Request) -> JSONResponse:
    return await _relay_routes.remove_support_allowlist(_relay_route_dependencies(), request)


@app.post("/relay/support/allowlist/clear", response_class=JSONResponse)
async def clear_support_allowlist(request: Request) -> JSONResponse:
    return await _relay_routes.clear_support_allowlist(_relay_route_dependencies(), request)


@app.get("/relay/support/events", response_class=JSONResponse)
async def list_support_events(
    request: Request,
    limit: int = Query(default=20, ge=1, le=200),
    category: str | None = Query(default=None),
) -> JSONResponse:
    return await _relay_routes.list_support_events(
        _relay_route_dependencies(), request, limit, category
    )


@app.get("/relay/support/batches", response_class=JSONResponse)
async def list_support_batches(
    request: Request,
    limit: int = Query(default=20, ge=1, le=200),
    status: str | None = Query(default=None),
) -> JSONResponse:
    return await _relay_routes.list_support_batches(
        _relay_route_dependencies(), request, limit, status
    )


@app.get("/relay/support/feedbacks", response_class=JSONResponse)
async def list_support_feedbacks(
    request: Request,
    limit: int = Query(default=20, ge=1, le=200),
) -> JSONResponse:
    return await _relay_routes.list_support_feedbacks(_relay_route_dependencies(), request, limit)


@app.get("/relay/support/cases", response_class=JSONResponse)
async def list_support_cases(
    request: Request,
    limit: int = Query(default=20, ge=1, le=200),
    status: str | None = Query(default=None),
    cursor: str | None = Query(default=None, max_length=80),
) -> JSONResponse:
    return await _relay_routes.list_support_cases(
        _relay_route_dependencies(), request, limit, status, cursor
    )


@app.post("/relay/support/cases", response_class=JSONResponse)
async def create_support_case(request: Request) -> JSONResponse:
    return await _relay_routes.create_support_case(_relay_route_dependencies(), request)


@app.post("/relay/support/cases/{case_id}/close", response_class=JSONResponse)
async def close_support_case(request: Request, case_id: int) -> JSONResponse:
    return await _relay_routes.close_support_case(_relay_route_dependencies(), request, case_id)


@app.get("/relay/support/replies", response_class=JSONResponse)
async def list_support_replies(
    request: Request,
    limit: int = Query(default=20, ge=1, le=200),
) -> JSONResponse:
    return await _relay_routes.list_support_replies(_relay_route_dependencies(), request, limit)


@app.post("/relay/support/flush-due", response_class=JSONResponse)
async def flush_due_support_batches(request: Request) -> JSONResponse:
    return await _relay_routes.flush_due_support_batches(_relay_route_dependencies(), request)


@app.post("/relay/support/purge-expired", response_class=JSONResponse)
async def purge_expired_support_events(request: Request) -> JSONResponse:
    return await _relay_routes.purge_expired_support_events(_relay_route_dependencies(), request)


@app.get("/relay/support/triage-runs", response_class=JSONResponse)
async def list_support_triage_runs(
    request: Request,
    limit: int = Query(default=20, ge=1, le=200),
) -> JSONResponse:
    return await _relay_routes.list_support_triage_runs(_relay_route_dependencies(), request, limit)


@app.get("/relay/articles", response_class=JSONResponse)
async def list_archived_articles(
    request: Request,
    limit: int = Query(default=50, ge=1, le=500),
    include_empty: bool = Query(default=True),
) -> JSONResponse:
    return await _relay_routes.list_archived_articles(
        _relay_route_dependencies(), request, limit, include_empty
    )


@app.get("/relay/support/presets", response_class=JSONResponse)
async def list_support_presets(request: Request) -> JSONResponse:
    return await _relay_routes.list_support_presets(_relay_route_dependencies(), request)
