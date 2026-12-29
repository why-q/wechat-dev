"""Authenticated self-hosted receiver and outbound reply tester for WeChat Cloud Hosting relay."""

from __future__ import annotations

import http.client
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

from fastapi import BackgroundTasks, FastAPI, Query, Request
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
    ServiceMonitor as ServiceMonitor,
    SupportPipeline,
    SupportResponder as SupportResponder,
    SupportStore,
)

from support_backend.dashboard import router as _dashboard_router
from support_backend.assets_migration import migrate_runtime_assets
from support_backend.learned_rules import DEFAULT_LEARN_AUTO_MIN_READERS
from support_backend.media import (
    DEFAULT_CONTEXT_MEDIA_WINDOW_SECONDS,
    MAX_IMAGE_BYTES,
    MediaStore,
    StaffFeedbackMediaStore,
    is_allowed_wechat_pic_url,
    validate_image_bytes,
)
from support_backend.relay_event_store import RelayEventStoreCore as _RelayEventStoreCore
from support_backend.relay_history_store import RelayEventHistoryMixin as _RelayEventHistoryMixin
from support_backend.runtime_logs import format_exception_detail, log_error, log_warning

from support_backend.shared import (
    atomic_write_text as _atomic_write_text,
    MAX_CUSTOMER_MESSAGE_BYTES,
    build_ssrf_safe_opener,
    env_bool as _env_bool,
    env_float as _env_float,
    env_int as _env_int,
    parse_allowlist as _parse_allowlist,
    truncate_utf8 as _truncate_utf8,
    wechat_delivery_reason,
)


import support_backend.relay_client as _relay_client
from support_backend.relay_client import (
    RelayClientDependencies as _RelayClientDependencies,
    RelayClientSettings as _RelayClientSettings,
    WeChatCredentialsMissingError as WeChatCredentialsMissingError,
    WeChatDirectClient as _WeChatDirectClientCore,
    WeChatTransportError as WeChatTransportError,
)


import support_backend.relay_routes as _relay_routes
from support_backend.relay_routes import RelayRouteHooks as _RelayRouteHooks


import support_backend.relay_lifecycle as _relay_lifecycle
from support_backend.relay_lifecycle import (
    RelayLifecycleFlags as _RelayLifecycleFlags,
    RelayLifecycleHooks as _RelayLifecycleHooks,
    RelayLifecycleSettings as _RelayLifecycleSettings,
    RelayPathSettings as _RelayPathSettings,
    RelaySupportSettings as _RelaySupportSettings,
)


import support_backend.relay_runtime as _relay_runtime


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
MAX_WECHAT_ENVELOPE_BYTES = _relay_routes.MAX_WECHAT_ENVELOPE_BYTES
MAX_UPSTREAM_RESPONSE_BYTES = 1 * 1024 * 1024
MAX_TEST_REPLY_CHARS = _relay_routes.MAX_TEST_REPLY_CHARS
MAX_USER_ID_CHARS = _relay_routes.MAX_USER_ID_CHARS
MAX_CASE_SUMMARY_CHARS = _relay_routes.MAX_CASE_SUMMARY_CHARS
MAX_CASE_MESSAGE_CHARS = _relay_routes.MAX_CASE_MESSAGE_CHARS
_MAX_RECENT_EVENTS = 200
_HTTP_TIMEOUT_SECONDS = 5
_MEDIA_HTTP_TIMEOUT_SECONDS = 15
_PIC_URL_HTTP_TIMEOUT_SECONDS = 10
_ACCESS_TOKEN_REFRESH_MARGIN_SECONDS = 60
_HEADERS = _relay_routes.HEADERS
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
    return _relay_client.sanitize_multipart_filename(
        filename,
        mime_type=mime_type,
        mime_to_ext=_MULTIPART_MIME_TO_EXT,
        safe_filename_re=_SAFE_FILENAME_RE,
    )


def _build_multipart_image_body(
    image_bytes: bytes,
    *,
    filename: str,
    mime_type: str,
    field_name: str = "media",
) -> tuple[bytes, str]:
    return _relay_client.build_multipart_image_body(
        image_bytes,
        filename=filename,
        mime_type=mime_type,
        field_name=field_name,
        mime_to_ext=_MULTIPART_MIME_TO_EXT,
        safe_filename_re=_SAFE_FILENAME_RE,
        safe_mime_re=_SAFE_MIME_RE,
        uuid4=uuid.uuid4,
    )








def _request_json(
    url: str,
    payload: dict[str, object] | None = None,
    *,
    max_bytes: int = MAX_UPSTREAM_RESPONSE_BYTES,
) -> dict[str, object]:
    return _relay_client.request_json(
        url,
        payload,
        max_bytes=max_bytes,
        http_timeout_seconds=_HTTP_TIMEOUT_SECONDS,
        url_request=URLRequest,
        urlopen=urlopen,
    )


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


def _effective_ingest_token() -> str:
    return _relay_runtime.effective_ingest_token(_INGEST_TOKEN, _AUTH_TOKEN)


def _effective_admin_token() -> str:
    return _relay_runtime.effective_admin_token(_ADMIN_TOKEN, _AUTH_TOKEN)


def _verify_bearer_token(request: Request, *, scope: str = "admin") -> None:
    expected = _effective_ingest_token() if scope == "ingest" else _effective_admin_token()
    _relay_runtime.verify_bearer_token(request, expected_token=expected)


def _get_store(application: FastAPI) -> RelayEventStore:
    return _relay_runtime.get_store(application, store_cls=RelayEventStore, log_path=_LOG_PATH)


def _resolve_articles_dir(db_path: Path | None = None) -> Path:
    return _relay_runtime.resolve_articles_dir(
        configured_dir=_SUPPORT_ARTICLES_DIR_RAW,
        db_path=db_path,
        support_db_path=_SUPPORT_DB_PATH_RAW,
        log_path=_LOG_PATH,
    )


def _resolve_media_dir(db_path: Path | None = None) -> Path:
    return _relay_runtime.resolve_media_dir(
        configured_dir=_SUPPORT_MEDIA_DIR_RAW,
        db_path=db_path,
        support_db_path=_SUPPORT_DB_PATH_RAW,
        log_path=_LOG_PATH,
    )


def _resolve_staff_feedback_media_dir(db_path: Path | None = None) -> Path:
    return _relay_runtime.resolve_staff_feedback_media_dir(
        configured_dir=_SUPPORT_STAFF_FEEDBACK_MEDIA_DIR_RAW,
        db_path=db_path,
        support_db_path=_SUPPORT_DB_PATH_RAW,
        log_path=_LOG_PATH,
    )


def _accepted_init_params(cls: type[Any]) -> tuple[frozenset[str], bool]:
    return _relay_runtime.accepted_init_params(cls)


def _build_support_store_kwargs(
    *,
    max_wait_seconds: float,
    media_store: MediaStore,
    staff_feedback_media_store: StaffFeedbackMediaStore | None = None,
    store_cls: type[Any] | None = None,
) -> dict[str, Any]:
    return _relay_runtime.build_support_store_kwargs(
        default_store_cls=SupportStore,
        store_cls=store_cls,
        quiet_seconds=_SUPPORT_QUIET_SECONDS,
        max_wait_seconds=max_wait_seconds,
        merge_enabled=_SUPPORT_MERGE_ENABLED,
        max_preempts=_SUPPORT_IMMEDIATE_MAX_PREEMPTS,
        context_media_window_seconds=_SUPPORT_CONTEXT_MEDIA_WINDOW_SECONDS,
        media_store=media_store,
        staff_feedback_media_store=staff_feedback_media_store,
    )


def _build_support_pipeline_kwargs(
    *,
    triage_fn: Any,
    on_purge: Any,
    pipeline_cls: type[Any] | None = None,
) -> dict[str, Any]:
    return _relay_runtime.build_support_pipeline_kwargs(
        default_pipeline_cls=SupportPipeline,
        pipeline_cls=pipeline_cls,
        direct_client=_DIRECT_CLIENT,
        auto_reply_enabled=_SUPPORT_AUTO_REPLY_ENABLED,
        auto_reply_allowlist=_SUPPORT_AUTO_REPLY_ALLOWLIST,
        gray_enroll_keyword=_SUPPORT_GRAY_ENROLL_KEYWORD,
        triage_fn=triage_fn,
        on_purge=on_purge,
        max_concurrent_triage=_SUPPORT_MAX_CONCURRENT_TRIAGE,
        log_retention_days=_SUPPORT_LOG_RETENTION_DAYS,
        log_debug_retention_days=_SUPPORT_LOG_DEBUG_RETENTION_DAYS,
        log_max_rows=_SUPPORT_LOG_MAX_ROWS,
        auto_reply_shadow_level=_SUPPORT_AUTO_REPLY_SHADOW_LEVEL,
    )


def _get_article_store(application: FastAPI) -> ArticleArchiveStore:
    responder = getattr(application.state, "support_responder", None)
    policy_getter = getattr(responder, "get_policy_catalog", None) if responder is not None else None
    return _relay_runtime.get_article_store(
        application,
        store_cls=ArticleArchiveStore,
        articles_dir=_resolve_articles_dir(),
        policy_catalog_getter=policy_getter if callable(policy_getter) else None,
    )


def _get_support_pipeline(application: FastAPI) -> SupportPipeline | None:
    return _relay_runtime.get_support_pipeline(application, pipeline_cls=SupportPipeline)


def _require_support_pipeline(application: FastAPI) -> SupportPipeline:
    return _relay_runtime.require_support_pipeline(application, pipeline_cls=SupportPipeline)


def _require_authed_pipeline(request: Request) -> SupportPipeline:
    _verify_bearer_token(request, scope="admin")
    return _relay_runtime.require_support_pipeline(request.app, pipeline_cls=SupportPipeline)


async def _run_direct_echo(seq: int, to_user: str, text: str) -> None:
    await _relay_routes.run_direct_echo(
        seq,
        to_user,
        text,
        send_text=_DIRECT_CLIENT.send_text,
        logger=_LOGGER,
    )


async def _read_json_object(
    request: Request,
    *,
    allow_empty: bool = False,
    max_bytes: int = MAX_BODY_BYTES,
) -> dict[str, Any]:
    return await _relay_routes.read_json_object(
        request,
        allow_empty=allow_empty,
        max_bytes=max_bytes,
    )


def _relay_lifecycle_settings() -> _RelayLifecycleSettings:
    return _RelayLifecycleSettings(
        paths=_RelayPathSettings(
            module_file=__file__,
            log_path=_LOG_PATH,
            support_db_path_raw=_SUPPORT_DB_PATH_RAW,
            corpus_dir_raw=_SUPPORT_CORPUS_DIR_RAW,
            index_dir_raw=_SUPPORT_INDEX_DIR_RAW,
        ),
        support=_RelaySupportSettings(
            auto_learn_enabled=_SUPPORT_AUTO_LEARN_ENABLED,
            auto_reply_enabled=_SUPPORT_AUTO_REPLY_ENABLED,
            case_relation_min_confidence=_SUPPORT_CASE_RELATION_MIN_CONFIDENCE,
            closed_reopen_window_seconds=_SUPPORT_CLOSED_REOPEN_WINDOW_SECONDS,
            gray_enroll_keyword=_SUPPORT_GRAY_ENROLL_KEYWORD,
            immediate_max_preempts=_SUPPORT_IMMEDIATE_MAX_PREEMPTS,
            learn_auto_min_confidence=_SUPPORT_LEARN_AUTO_MIN_CONFIDENCE,
            learn_auto_min_readers=_SUPPORT_LEARN_AUTO_MIN_READERS,
            log_debug_retention_days=_SUPPORT_LOG_DEBUG_RETENTION_DAYS,
            log_max_rows=_SUPPORT_LOG_MAX_ROWS,
            log_retention_days=_SUPPORT_LOG_RETENTION_DAYS,
            long_answer_chars=_SUPPORT_LONG_ANSWER_CHARS,
            max_wait_seconds=_SUPPORT_MAX_WAIT_SECONDS,
            merge_enabled=_SUPPORT_MERGE_ENABLED,
            monitor_enabled=_SUPPORT_MONITOR_ENABLED,
            monitor_interval_seconds=_SUPPORT_MONITOR_INTERVAL_SECONDS,
            monitor_retention_days=_SUPPORT_MONITOR_RETENTION_DAYS,
            preset_min_confidence=_SUPPORT_PRESET_MIN_CONFIDENCE,
            quiet_seconds=_SUPPORT_QUIET_SECONDS,
            rag_preset_scan_enabled=_SUPPORT_RAG_PRESET_SCAN_ENABLED,
            replied_continuity_window_seconds=_SUPPORT_REPLIED_CONTINUITY_WINDOW_SECONDS,
            route_clarify_min_confidence=_SUPPORT_ROUTE_CLARIFY_MIN_CONFIDENCE,
            route_direct_min_confidence=_SUPPORT_ROUTE_DIRECT_MIN_CONFIDENCE,
            route_emergency_min_confidence=_SUPPORT_ROUTE_EMERGENCY_MIN_CONFIDENCE,
            route_feedback_min_confidence=_SUPPORT_ROUTE_FEEDBACK_MIN_CONFIDENCE,
            route_preset_min_confidence=_SUPPORT_ROUTE_PRESET_MIN_CONFIDENCE,
            tier2_enabled=_SUPPORT_TIER2_ENABLED,
            tier2_min_score=_SUPPORT_TIER2_MIN_SCORE,
            tier2_top_k=_SUPPORT_TIER2_TOP_K,
        ),
        flags=_RelayLifecycleFlags(
            auth_configured=bool(_effective_ingest_token() or _effective_admin_token()),
            direct_credentials_configured=bool(_APP_ID and _APP_SECRET),
            cloud_header_checks=bool(
                _CLOUD_EXPECTED_SOURCE or _CLOUD_EXPECTED_ENV or _CLOUD_EXPECTED_APPID
            ),
            direct_echo_enabled=bool(_DIRECT_ECHO_TEXT),
            cloud_echo_enabled=bool(_CLOUD_ECHO_TEXT),
        ),
    )


def _relay_lifecycle_hooks() -> _RelayLifecycleHooks:
    return _RelayLifecycleHooks(
        relay_event_store_cls=RelayEventStore,
        support_store_cls=SupportStore,
        migrate_runtime_assets=migrate_runtime_assets,
        direct_client=_DIRECT_CLIENT,
        build_support_pipeline_kwargs=_build_support_pipeline_kwargs,
        build_support_store_kwargs=_build_support_store_kwargs,
        resolve_articles_dir=_resolve_articles_dir,
        resolve_media_dir=_resolve_media_dir,
        resolve_staff_feedback_media_dir=_resolve_staff_feedback_media_dir,
    )


@asynccontextmanager
async def _lifespan(application: FastAPI):
    async with _relay_lifecycle.lifespan(
        application,
        _relay_lifecycle_settings(),
        _relay_lifecycle_hooks(),
    ):
        yield


def _clear_application_state(application: FastAPI) -> None:
    _relay_lifecycle.clear_application_state(application)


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
    _relay_routes.verify_cloud_headers(
        payload,
        expected_source=_CLOUD_EXPECTED_SOURCE,
        expected_env=_CLOUD_EXPECTED_ENV,
        expected_appid=_CLOUD_EXPECTED_APPID,
        log_warning=log_warning,
        logger=_LOGGER,
    )


async def _run_direct_echo_hook(seq: int, to_user: str, text: str) -> None:
    await _run_direct_echo(seq, to_user, text)


_ROUTE_HOOKS = _RelayRouteHooks(
    cloud_echo_text=lambda: _CLOUD_ECHO_TEXT,
    direct_echo_text=lambda: _DIRECT_ECHO_TEXT,
    send_text=lambda to_user, text: _DIRECT_CLIENT.send_text(to_user, text),
    _get_article_store=lambda application: _get_article_store(application),
    _get_store=lambda application: _get_store(application),
    _get_support_pipeline=lambda application: _get_support_pipeline(application),
    _read_json_object=lambda request, **kwargs: _read_json_object(request, **kwargs),
    _require_authed_pipeline=lambda request: _require_authed_pipeline(request),
    _require_support_pipeline=lambda application: _require_support_pipeline(application),
    _run_direct_echo=_run_direct_echo_hook,
    _verify_bearer_token=lambda request, **kwargs: _verify_bearer_token(request, **kwargs),
    _verify_cloud_headers=lambda payload: _verify_cloud_headers(payload),
)


@app.post("/relay/heartbeat", status_code=204, response_class=Response)
async def receive_cloud_heartbeat(request: Request) -> Response:
    return await _relay_routes.receive_cloud_heartbeat(_ROUTE_HOOKS, request)


@app.post("/relay/wechat", response_class=JSONResponse)
async def receive_forwarded_wechat(
    request: Request, background_tasks: BackgroundTasks
) -> JSONResponse:
    return await _relay_routes.receive_forwarded_wechat(
        _ROUTE_HOOKS, request, background_tasks
    )


@app.get("/relay/events", response_class=JSONResponse)
async def list_forwarded_events(
    request: Request,
    limit: int = Query(default=20, ge=1, le=100),
) -> JSONResponse:
    return await _relay_routes.list_forwarded_events(_ROUTE_HOOKS, request, limit)


@app.post("/relay/send-test", response_class=JSONResponse)
async def send_test_reply(request: Request) -> JSONResponse:
    return await _relay_routes.send_test_reply(_ROUTE_HOOKS, request)


@app.get("/relay/support/overview", response_class=JSONResponse)
async def support_overview(request: Request) -> JSONResponse:
    return await _relay_routes.support_overview(_ROUTE_HOOKS, request)


@app.get("/relay/support/allowlist", response_class=JSONResponse)
async def list_support_allowlist(
    request: Request,
    limit: int = Query(default=200, ge=1, le=200),
) -> JSONResponse:
    return await _relay_routes.list_support_allowlist(_ROUTE_HOOKS, request, limit)


@app.post("/relay/support/allowlist/remove", response_class=JSONResponse)
async def remove_support_allowlist(request: Request) -> JSONResponse:
    return await _relay_routes.remove_support_allowlist(_ROUTE_HOOKS, request)


@app.post("/relay/support/allowlist/clear", response_class=JSONResponse)
async def clear_support_allowlist(request: Request) -> JSONResponse:
    return await _relay_routes.clear_support_allowlist(_ROUTE_HOOKS, request)


@app.get("/relay/support/events", response_class=JSONResponse)
async def list_support_events(
    request: Request,
    limit: int = Query(default=20, ge=1, le=200),
    category: str | None = Query(default=None),
) -> JSONResponse:
    return await _relay_routes.list_support_events(
        _ROUTE_HOOKS, request, limit, category
    )


@app.get("/relay/support/batches", response_class=JSONResponse)
async def list_support_batches(
    request: Request,
    limit: int = Query(default=20, ge=1, le=200),
    status: str | None = Query(default=None),
) -> JSONResponse:
    return await _relay_routes.list_support_batches(
        _ROUTE_HOOKS, request, limit, status
    )


@app.get("/relay/support/feedbacks", response_class=JSONResponse)
async def list_support_feedbacks(
    request: Request,
    limit: int = Query(default=20, ge=1, le=200),
) -> JSONResponse:
    return await _relay_routes.list_support_feedbacks(_ROUTE_HOOKS, request, limit)


@app.get("/relay/support/cases", response_class=JSONResponse)
async def list_support_cases(
    request: Request,
    limit: int = Query(default=20, ge=1, le=200),
    status: str | None = Query(default=None),
    cursor: str | None = Query(default=None, max_length=80),
) -> JSONResponse:
    return await _relay_routes.list_support_cases(
        _ROUTE_HOOKS, request, limit, status, cursor
    )


@app.post("/relay/support/cases", response_class=JSONResponse)
async def create_support_case(request: Request) -> JSONResponse:
    return await _relay_routes.create_support_case(_ROUTE_HOOKS, request)


@app.post("/relay/support/cases/{case_id}/close", response_class=JSONResponse)
async def close_support_case(request: Request, case_id: int) -> JSONResponse:
    return await _relay_routes.close_support_case(_ROUTE_HOOKS, request, case_id)


@app.get("/relay/support/replies", response_class=JSONResponse)
async def list_support_replies(
    request: Request,
    limit: int = Query(default=20, ge=1, le=200),
) -> JSONResponse:
    return await _relay_routes.list_support_replies(_ROUTE_HOOKS, request, limit)


@app.post("/relay/support/flush-due", response_class=JSONResponse)
async def flush_due_support_batches(request: Request) -> JSONResponse:
    return await _relay_routes.flush_due_support_batches(_ROUTE_HOOKS, request)


@app.post("/relay/support/purge-expired", response_class=JSONResponse)
async def purge_expired_support_events(request: Request) -> JSONResponse:
    return await _relay_routes.purge_expired_support_events(_ROUTE_HOOKS, request)


@app.get("/relay/support/triage-runs", response_class=JSONResponse)
async def list_support_triage_runs(
    request: Request,
    limit: int = Query(default=20, ge=1, le=200),
) -> JSONResponse:
    return await _relay_routes.list_support_triage_runs(_ROUTE_HOOKS, request, limit)


@app.get("/relay/articles", response_class=JSONResponse)
async def list_archived_articles(
    request: Request,
    limit: int = Query(default=50, ge=1, le=500),
    include_empty: bool = Query(default=True),
) -> JSONResponse:
    return await _relay_routes.list_archived_articles(
        _ROUTE_HOOKS, request, limit, include_empty
    )


@app.get("/relay/support/presets", response_class=JSONResponse)
async def list_support_presets(request: Request) -> JSONResponse:
    return await _relay_routes.list_support_presets(_ROUTE_HOOKS, request)
