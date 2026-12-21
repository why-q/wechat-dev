"""Authenticated self-hosted receiver and outbound reply tester for WeChat Cloud Hosting relay."""

from __future__ import annotations

import asyncio
import codecs
import hmac
import http.client
import inspect
import json
import logging
import math
import os
import re
import sqlite3
import stat
import tempfile
import threading
import time
import traceback
import uuid
from collections import deque
from contextlib import AbstractContextManager, AsyncExitStack, asynccontextmanager, closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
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
    IngestResult,
    PresetCatalog,
    ServiceMonitor,
    SupportPipeline,
    SupportResponder,
    SupportStore,
    Tier2KnowledgeResponder,
)

from support_backend.articles import ArticleArchiveError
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
    MediaValidationError,
    StaffFeedbackMediaStore,
    is_allowed_wechat_pic_url,
    recover_pending_uploads,
    validate_image_bytes,
)
from support_backend.model_config import ModelRegistry
from support_backend.monitor import MAX_BACKUP_RELAY_BYTES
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


class WeChatCredentialsMissingError(RuntimeError):
    """Raised when direct WeChat API credentials are unavailable."""


class WeChatTransportError(RuntimeError):
    """Raised when a direct WeChat API request fails without a valid errcode."""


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


class _WeChatDirectClient:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._access_token: str | None = None
        self._expires_at = 0.0

    def reset_cache(self) -> None:
        with self._lock:
            self._access_token = None
            self._expires_at = 0.0

    def invalidate_if_matches(self, failed_token: str) -> None:
        with self._lock:
            if self._access_token == failed_token:
                self._access_token = None
                self._expires_at = 0.0

    def _get_access_token(self, *, force_refresh: bool = False) -> str:
        with self._lock:
            if not force_refresh and self._access_token and time.monotonic() < self._expires_at:
                return self._access_token
            if not _APP_ID or not _APP_SECRET:
                raise WeChatCredentialsMissingError("WeChat API credentials are unavailable")
            query = urlencode({
                "grant_type": "client_credential",
                "appid": _APP_ID,
                "secret": _APP_SECRET,
            })
            try:
                result = _request_json(f"https://api.weixin.qq.com/cgi-bin/token?{query}")
            except Exception as exc:
                raise WeChatTransportError(type(exc).__name__) from None
            errcode = result.get("errcode", 0)
            if isinstance(errcode, bool) or errcode != 0:
                raise WeChatTransportError(
                    f"token_errcode_{errcode}" if type(errcode) is int else "token_rejected"
                )
            token = result.get("access_token")
            expires_in = result.get("expires_in")
            if not isinstance(token, str) or not token or type(expires_in) is not int or expires_in <= 0:
                raise WeChatTransportError("token_incomplete")
            self._access_token = token
            self._expires_at = time.monotonic() + max(
                expires_in - _ACCESS_TOKEN_REFRESH_MARGIN_SECONDS, 1
            )
            return token

    _TRANSIENT_SEND_RETRY_DELAY_SECONDS = 0.5

    def _download_wechat_pic_url(
        self,
        pic_url: str,
        *,
        max_bytes: int = MAX_IMAGE_BYTES,
        retry_transient: bool = True,
    ) -> bytes:
        clean_url = pic_url.strip() if isinstance(pic_url, str) else ""
        if (
            not clean_url
            or not clean_url.lower().startswith(("http://", "https://"))
            or not is_allowed_wechat_pic_url(clean_url)
        ):
            raise WeChatTransportError("disallowed_pic_url")
        req = URLRequest(
            clean_url,
            headers={"User-Agent": "WeChatRelay/1.0"},
            method="GET",
        )
        opener = build_ssrf_safe_opener(allow_private=False)
        while True:
            try:
                with opener.open(req, timeout=_PIC_URL_HTTP_TIMEOUT_SECONDS) as response:
                    raw = response.read(max_bytes + 1)
                break
            except Exception as exc:
                reason = exc.reason if isinstance(exc, URLError) else exc
                if not retry_transient or not isinstance(reason, (TimeoutError, ConnectionError, http.client.IncompleteRead)):
                    raise WeChatTransportError(f"pic_url_{type(exc).__name__}") from None
                retry_transient = False
                if self._TRANSIENT_SEND_RETRY_DELAY_SECONDS > 0:
                    time.sleep(self._TRANSIENT_SEND_RETRY_DELAY_SECONDS)
        if len(raw) > max_bytes:
            raise WeChatTransportError("pic_url_image_too_large")
        try:
            validate_image_bytes(raw, max_bytes=max_bytes)
        except MediaValidationError as exc:
            raise WeChatTransportError(f"pic_url_{exc}") from None
        return bytes(raw)

    def download_media(self, media_id: str, pic_url: str = "") -> bytes:
        clean_media_id = media_id.strip() if isinstance(media_id, str) else ""
        clean_pic_url = pic_url.strip() if isinstance(pic_url, str) else ""
        last_error = ""
        creds_missing = False
        retry_pic_url = True

        if clean_media_id:
            for attempt in range(2):
                retry_pic_url = attempt == 0
                try:
                    token = self._get_access_token()
                except WeChatCredentialsMissingError:
                    creds_missing = True
                    last_error = "credentials_missing"
                    break
                except WeChatTransportError as exc:
                    last_error = str(exc) or "token_error"
                    break
                query = urlencode({"access_token": token, "media_id": clean_media_id})
                req = URLRequest(
                    f"https://api.weixin.qq.com/cgi-bin/media/get?{query}",
                    headers={"Accept": "*/*"},
                    method="GET",
                )
                try:
                    with urlopen(req, timeout=_MEDIA_HTTP_TIMEOUT_SECONDS) as response:
                        headers_obj = getattr(response, "headers", None)
                        raw_ct = ""
                        if headers_obj is not None:
                            val = headers_obj.get("Content-Type") or headers_obj.get("content-type") or ""
                            if isinstance(val, str):
                                raw_ct = val.strip().lower()
                        raw = response.read(MAX_IMAGE_BYTES + 1)
                except (TimeoutError, URLError, OSError, http.client.HTTPException) as exc:
                    if attempt == 0:
                        if self._TRANSIENT_SEND_RETRY_DELAY_SECONDS > 0:
                            time.sleep(self._TRANSIENT_SEND_RETRY_DELAY_SECONDS)
                        continue
                    last_error = f"media_get_{type(exc).__name__}"
                    break
                except Exception as exc:
                    last_error = f"media_get_{type(exc).__name__}"
                    break

                looks_json = (
                    raw_ct.startswith("application/json")
                    or raw_ct.startswith("text/plain")
                    or raw.lstrip()[:1] == b"{"
                )
                if looks_json:
                    if len(raw) > MAX_UPSTREAM_RESPONSE_BYTES:
                        last_error = "media_get_error"
                        break
                    try:
                        parsed = json.loads(raw.decode("utf-8"))
                    except (UnicodeDecodeError, ValueError):
                        last_error = "media_get_error"
                        break
                    if isinstance(parsed, dict):
                        errcode = parsed.get("errcode")
                        if type(errcode) is int and errcode in _RETRYABLE_TOKEN_ERRCODES and attempt == 0:
                            self.invalidate_if_matches(token)
                            continue
                        last_error = (
                            f"media_get_errcode_{errcode}"
                            if type(errcode) is int
                            else "media_get_error"
                        )
                    else:
                        last_error = "media_get_error"
                    break

                if len(raw) > MAX_IMAGE_BYTES:
                    last_error = "media_get_image_too_large"
                    break
                try:
                    validate_image_bytes(raw, max_bytes=MAX_IMAGE_BYTES)
                except MediaValidationError as exc:
                    last_error = f"media_get_{exc}"
                    break
                return bytes(raw)

        if clean_pic_url:
            if is_allowed_wechat_pic_url(clean_pic_url):
                return self._download_wechat_pic_url(clean_pic_url, retry_transient=retry_pic_url)
            if not last_error:
                last_error = "disallowed_pic_url"

        if creds_missing and not clean_pic_url:
            raise WeChatCredentialsMissingError("WeChat API credentials are unavailable")
        raise WeChatTransportError(last_error or "missing_media_id")

    def upload_image_media(
        self,
        image_bytes: bytes,
        *,
        filename: str = "reply.png",
        mime_type: str = "",
    ) -> dict[str, Any]:
        detected_mime, _ = validate_image_bytes(
            image_bytes,
            max_bytes=MAX_IMAGE_BYTES,
            outbound_wechat_only=True,
        )
        body, content_type = _build_multipart_image_body(
            bytes(image_bytes),
            filename=filename,
            mime_type=detected_mime,
        )
        started_at = time.monotonic()
        for attempt in range(2):
            token = self._get_access_token()
            query = urlencode({"access_token": token, "type": "image"})
            req = URLRequest(
                f"https://api.weixin.qq.com/cgi-bin/media/upload?{query}",
                data=body,
                headers={
                    "Content-Type": content_type,
                    "Accept": "application/json",
                },
                method="POST",
            )
            try:
                with urlopen(req, timeout=_MEDIA_HTTP_TIMEOUT_SECONDS) as response:
                    raw = response.read(MAX_UPSTREAM_RESPONSE_BYTES + 1)
                if len(raw) > MAX_UPSTREAM_RESPONSE_BYTES:
                    raise ValueError(f"WeChat API response exceeded {MAX_UPSTREAM_RESPONSE_BYTES} bytes")
                result = json.loads(raw.decode("utf-8"))
                if not isinstance(result, dict):
                    raise ValueError("WeChat API returned a non-object response")
            except (TimeoutError, URLError, OSError, http.client.HTTPException) as exc:
                if attempt == 0:
                    if self._TRANSIENT_SEND_RETRY_DELAY_SECONDS > 0:
                        time.sleep(self._TRANSIENT_SEND_RETRY_DELAY_SECONDS)
                    continue
                raise WeChatTransportError(type(exc).__name__) from None
            except Exception as exc:
                raise WeChatTransportError(type(exc).__name__) from None

            raw_errcode = result.get("errcode")
            raw_media_id = result.get("media_id")
            media_id = raw_media_id.strip() if isinstance(raw_media_id, str) else ""
            if raw_errcode is None:
                if not media_id:
                    raise WeChatTransportError("media_upload_incomplete")
                errcode = 0
            else:
                if type(raw_errcode) is not int:
                    raise WeChatTransportError("invalid_errcode")
                errcode = raw_errcode
            if errcode in _RETRYABLE_TOKEN_ERRCODES and attempt == 0:
                self.invalidate_if_matches(token)
                continue
            if errcode == 0 and not media_id:
                raise WeChatTransportError("media_upload_incomplete")
            return {
                "ok": errcode == 0,
                "media_id": media_id if errcode == 0 else "",
                "errcode": errcode,
                "errmsg": wechat_delivery_reason(ok=errcode == 0, errcode=errcode),
                "duration_ms": round((time.monotonic() - started_at) * 1000),
            }
        raise WeChatTransportError("retry_exhausted")

    def _send_custom_message(
        self,
        payload: dict[str, object],
        *,
        started_at: float | None = None,
    ) -> dict[str, Any]:
        t0 = time.monotonic() if started_at is None else started_at
        for attempt in range(2):
            token = self._get_access_token()
            query = urlencode({"access_token": token})
            try:
                result = _request_json(
                    f"https://api.weixin.qq.com/cgi-bin/message/custom/send?{query}",
                    payload,
                )
            except Exception as exc:
                raise WeChatTransportError(type(exc).__name__) from None
            errcode = result.get("errcode")
            if type(errcode) is not int:
                raise WeChatTransportError("invalid_errcode")
            if errcode in _RETRYABLE_TOKEN_ERRCODES and attempt == 0:
                self.invalidate_if_matches(token)
                continue
            return {
                "ok": errcode == 0,
                "errcode": errcode,
                "errmsg": wechat_delivery_reason(ok=errcode == 0, errcode=errcode),
                "duration_ms": round((time.monotonic() - t0) * 1000),
                "mode": "direct_https",
            }
        raise WeChatTransportError("retry_exhausted")

    def send_text(self, to_user: str, content: str) -> dict[str, Any]:
        payload: dict[str, object] = {
            "touser": to_user,
            "msgtype": "text",
            "text": {"content": _truncate_utf8(content, MAX_CUSTOMER_MESSAGE_BYTES)},
        }
        return self._send_custom_message(payload)

    def send_image(
        self,
        to_user: str,
        image_bytes: bytes,
        filename: str = "reply.png",
        mime_type: str = "",
        *,
        before_send: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        started_at = time.monotonic()
        upload = self.upload_image_media(
            image_bytes,
            filename=filename,
            mime_type=mime_type,
        )
        if not upload.get("ok") or not upload.get("media_id"):
            raw_errcode = upload.get("errcode")
            errcode = raw_errcode if type(raw_errcode) is int else None
            return {
                "ok": False,
                "errcode": errcode,
                "errmsg": wechat_delivery_reason(ok=False, errcode=errcode),
                "duration_ms": upload.get("duration_ms", round((time.monotonic() - started_at) * 1000)),
                "mode": "direct_https",
                "wechat_media_id": "",
            }
        if before_send is not None and not before_send():
            return {
                "ok": False,
                "errcode": None,
                "errmsg": "stale_reply_context",
                "duration_ms": round((time.monotonic() - started_at) * 1000),
                "mode": "direct_https",
                "wechat_media_id": "",
            }
        media_id = str(upload["media_id"])
        payload: dict[str, object] = {
            "touser": to_user,
            "msgtype": "image",
            "image": {"media_id": media_id},
        }
        sent = self._send_custom_message(payload, started_at=started_at)
        sent["wechat_media_id"] = media_id
        return sent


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


class RelayEventStore:
    """Retained callback log with a private disk index and pending SQLite imports."""

    def __init__(
        self, log_path: Path, *, max_recent: int = _MAX_RECENT_EVENTS, recover_epoch: int | None = None,
        restore_epoch: int | None = None,
    ) -> None:
        self.log_path = log_path
        self._index_path = log_path.with_name(f".{log_path.name}.sqlite3")
        self._max_recent = max_recent
        self._lock = threading.RLock()
        self._next_seq = 0
        self._recent: deque[dict[str, Any]] = deque(maxlen=max_recent)
        self._ensure_secure_parent()
        fd = os.open(self._index_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            os.fchmod(fd, 0o600)
        finally:
            os.close(fd)
        with closing(self._open_index()) as index:
            index.executescript("""
                CREATE TABLE IF NOT EXISTS log_checkpoint (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    device INTEGER NOT NULL,
                    inode INTEGER NOT NULL,
                    size INTEGER NOT NULL,
                    high_seq TEXT NOT NULL,
                    discard_on_replace INTEGER NOT NULL
                );
                INSERT OR IGNORE INTO log_checkpoint VALUES (1, 0, 0, 0, '0', 1);
                CREATE TABLE IF NOT EXISTS log_entries (
                    offset INTEGER PRIMARY KEY,
                    seq TEXT,
                    msg_id BLOB
                );
                CREATE INDEX IF NOT EXISTS log_entries_msg_id ON log_entries(msg_id);
                CREATE INDEX IF NOT EXISTS log_entries_seq ON log_entries(seq);
                CREATE TABLE IF NOT EXISTS pending_ingest (
                    seq TEXT PRIMARY KEY,
                    payload TEXT NOT NULL,
                    client_ip TEXT NOT NULL,
                    received_at_epoch REAL NOT NULL,
                    maintenance_epoch INTEGER NOT NULL,
                    relay_id TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS restore_pending_ingest (
                    seq TEXT PRIMARY KEY,
                    payload TEXT NOT NULL,
                    client_ip TEXT NOT NULL,
                    received_at_epoch REAL NOT NULL,
                    maintenance_epoch INTEGER NOT NULL,
                    relay_id TEXT NOT NULL
                );
            """)
            # Refreshing against the temporary empty log would discard unimported callbacks.
            if recover_epoch is not None:
                self.restore_history_clear(recover_epoch)
            if restore_epoch is not None:
                self.restore_history_restore(restore_epoch)
            if not self._refresh_index(index):
                self._load_recent(index)

    def _open_index(self) -> sqlite3.Connection:
        index = sqlite3.connect(self._index_path)
        try:
            index.row_factory = sqlite3.Row
            index.execute("PRAGMA secure_delete = ON")
            return index
        except BaseException:
            index.close()
            raise

    @staticmethod
    def _parse_line(line: bytes) -> dict[str, Any] | None:
        try:
            item = json.loads(line.decode("utf-8").strip())
        except ValueError:
            return None
        return item if isinstance(item, dict) else None

    def _load_recent(self, index: sqlite3.Connection) -> None:
        offsets = index.execute(
            "SELECT offset FROM log_entries ORDER BY offset DESC LIMIT ?", (self._max_recent,)
        ).fetchall()
        self._recent.clear()
        if offsets:
            with self.log_path.open("rb") as handle:
                for (offset,) in reversed(offsets):
                    handle.seek(offset)
                    item = self._parse_line(handle.readline())
                    if item is not None:
                        self._recent.append(item)

    @staticmethod
    def _write_checkpoint(
        index: sqlite3.Connection, device: int, inode: int, size: int, high_seq: int
    ) -> None:
        index.execute(
            "UPDATE log_checkpoint SET device=?, inode=?, size=?, high_seq=?, discard_on_replace=1",
            (device, inode, size, str(high_seq)),
        )

    def _refresh_index(self, index: sqlite3.Connection) -> bool:
        old_dev, old_inode, old_size, stored_seq, discard = index.execute(
            "SELECT device, inode, size, high_seq, discard_on_replace FROM log_checkpoint"
        ).fetchone()
        high_seq = int(stored_seq)
        self._next_seq = max(self._next_seq, high_seq)
        try:
            stat = self.log_path.stat()
        except FileNotFoundError:
            device = inode = size = 0
        else:
            device, inode, size = stat.st_dev, stat.st_ino, stat.st_size
        if (device, inode, size) == (old_dev, old_inode, old_size):
            if not discard:
                # An interrupted compaction never replaced this file.
                with index:
                    self._write_checkpoint(index, device, inode, size, high_seq)
            return False

        replaced = (device, inode) != (old_dev, old_inode)
        truncated = not replaced and size < old_size
        start = 0 if replaced or truncated else old_size
        with index:
            if replaced or truncated:
                index.execute("DELETE FROM log_entries")
            if truncated or (replaced and discard):
                index.execute("DELETE FROM pending_ingest")
            if inode:
                with self.log_path.open("rb") as handle:
                    handle.seek(start)
                    while (offset := handle.tell()) < size:
                        line = handle.readline()
                        item = self._parse_line(line)
                        if item is None:
                            if not line.endswith(b"\n"):
                                # Drop a torn append so later callbacks and backups stay readable.
                                os.truncate(self.log_path, offset)
                                size = offset
                            continue
                        seq = item.get("seq")
                        msg_id = item.get("msg_id")
                        if type(seq) is int:
                            high_seq = max(high_seq, seq)
                            seq_text = str(seq)
                        else:
                            seq_text = None
                        msg_key = (
                            msg_id.encode("utf-8", "surrogatepass")
                            if seq_text is not None and isinstance(msg_id, str) and msg_id else None
                        )
                        index.execute("INSERT INTO log_entries VALUES (?, ?, ?)", (offset, seq_text, msg_key))
            self._write_checkpoint(index, device, inode, size, high_seq)
            index.execute(
                """
                DELETE FROM pending_ingest WHERE NOT EXISTS (
                    SELECT 1 FROM log_entries WHERE log_entries.seq = pending_ingest.seq
                )
                """
            )
        self._next_seq = max(self._next_seq, high_seq)
        self._load_recent(index)
        return True

    def _ensure_secure_parent(self) -> None:
        parent = self.log_path.parent
        if not parent.exists():
            parent.mkdir(parents=True, exist_ok=True)
            os.chmod(parent, 0o700)

    def _fsync_log_parent(self) -> None:
        fd = os.open(self.log_path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    def record_event(self, payload: dict[str, Any], *, client_ip: str) -> tuple[bool, int]:
        """Persist a forwarded callback once per non-empty MsgId and return (duplicate, seq)."""
        with self._lock, closing(self._open_index()) as index:
            return self._record_event(index, payload, client_ip, None)

    def _record_event(
        self, index: sqlite3.Connection, payload: dict[str, Any], client_ip: str, maintenance_epoch: int | None
    ) -> tuple[bool, int]:
        self._refresh_index(index)
        raw_msg_id = payload.get("msg_id")
        if isinstance(raw_msg_id, str):
            msg_id = raw_msg_id
        elif type(raw_msg_id) is int:
            msg_id = str(raw_msg_id)
        else:
            msg_id = ""
        msg_key = msg_id.encode("utf-8", "surrogatepass") if msg_id else None
        if msg_key:
            duplicate = index.execute(
                "SELECT seq FROM log_entries WHERE msg_id=? ORDER BY offset LIMIT 1", (msg_key,)
            ).fetchone()
            if duplicate is not None:
                return True, int(duplicate[0])

        seq = self._next_seq + 1
        seq_text = str(seq)
        received = datetime.now(timezone.utc)
        record = {
            "seq": seq,
            "relay_received_at_utc": received.isoformat(timespec="seconds"),
            "client_ip": client_ip,
            "schema_version": payload.get("schema_version"),
            "transport": payload.get("transport") if isinstance(payload.get("transport"), str) else "",
            "received_at_utc": (
                payload.get("received_at_utc") if isinstance(payload.get("received_at_utc"), str) else ""
            ),
            "content_type": (
                payload.get("content_type") if isinstance(payload.get("content_type"), str) else ""
            ),
            "msg_type": payload.get("msg_type") if isinstance(payload.get("msg_type"), str) else "",
            "msg_id": msg_id or None,
            "from_user": payload.get("from_user") if isinstance(payload.get("from_user"), str) else "",
            "to_user": payload.get("to_user") if isinstance(payload.get("to_user"), str) else "",
            "create_time": payload.get("create_time") if isinstance(payload.get("create_time"), str) else "",
            "content": payload.get("content") if isinstance(payload.get("content"), str) else "",
            "event": payload.get("event") if isinstance(payload.get("event"), str) else "",
            "wx_headers": payload.get("wx_headers") if isinstance(payload.get("wx_headers"), dict) else {},
            "raw_body": payload.get("raw_body") if isinstance(payload.get("raw_body"), str) else "",
        }
        line = (json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        fd = os.open(self.log_path, os.O_RDWR | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.fchmod(fd, 0o600)
            stat = os.fstat(fd)
            size = stat.st_size
            if maintenance_epoch is not None:
                # Persist the source identity and full callback before appending to the log.
                with index:
                    if not size:
                        self._write_checkpoint(index, stat.st_dev, stat.st_ino, size, self._next_seq)
                    index.execute(
                        "INSERT OR REPLACE INTO pending_ingest VALUES (?, ?, ?, ?, ?, ?)",
                        (
                            seq_text, json.dumps(payload, separators=(",", ":")), client_ip,
                            received.timestamp(), maintenance_epoch, uuid.uuid4().hex,
                        ),
                    )
            prefix = b"\n" if size and os.pread(fd, 1, size - 1) != b"\n" else b""
            try:
                if os.write(fd, prefix + line) != len(prefix) + len(line):
                    raise OSError("incomplete relay log write")
                os.fsync(fd)
                if not size:
                    self._fsync_log_parent()
            except OSError:
                os.ftruncate(fd, size)
                raise
        finally:
            os.close(fd)

        with index:
            offset = size + len(prefix)
            index.execute("INSERT INTO log_entries VALUES (?, ?, ?)", (offset, seq_text, msg_key))
            self._write_checkpoint(index, stat.st_dev, stat.st_ino, offset + len(line), seq)
            if maintenance_epoch is None:
                index.execute("DELETE FROM pending_ingest WHERE seq=?", (seq_text,))
        self._next_seq = seq
        self._recent.append(record)
        return False, seq

    def record_and_ingest(
        self, pipeline: SupportPipeline, payload: dict[str, Any], *, client_ip: str
    ) -> tuple[bool, int, IngestResult | None, dict[str, Any]]:
        with self._lock, closing(self._open_index()) as index:
            duplicate, seq = self._record_event(index, payload, client_ip, pipeline.store.maintenance_epoch)
            pending = index.execute("SELECT * FROM pending_ingest WHERE seq=?", (str(seq),)).fetchone()
            if pending is None:
                return duplicate, seq, None, payload
            original = json.loads(pending["payload"]) if duplicate else payload
            result = self._ingest_pending(index, pipeline, pending, original)
            return duplicate, seq, result, original

    @staticmethod
    def _ingest_pending(
        index: sqlite3.Connection, pipeline: SupportPipeline, pending: sqlite3.Row, payload: dict[str, Any]
    ) -> IngestResult | None:
        store = pipeline.store
        # Check the generation under the same lock as the business write.
        with store._lock:
            result = None
            if pending["maintenance_epoch"] == store.maintenance_epoch:
                result = pipeline.ingest_sync(
                    payload, client_ip=pending["client_ip"], received_at_epoch=pending["received_at_epoch"],
                    relay_id=pending["relay_id"],
                )
        with index:
            index.execute("DELETE FROM pending_ingest WHERE seq=?", (pending["seq"],))
        return result

    def recover_pending(self, pipeline: SupportPipeline) -> None:
        """Import only committed JSONL records from the current history generation."""
        with self._lock, closing(self._open_index()) as index:
            with index:
                index.execute(
                    """
                    DELETE FROM pending_ingest
                    WHERE maintenance_epoch != ? OR NOT EXISTS (
                        SELECT 1 FROM log_entries WHERE log_entries.seq = pending_ingest.seq
                    )
                    """,
                    (pipeline.store.maintenance_epoch,),
                )
            while pending := index.execute("SELECT * FROM pending_ingest ORDER BY rowid LIMIT 1").fetchone():
                self._ingest_pending(index, pipeline, pending, json.loads(pending["payload"]))

    def recent_events(self, *, limit: int = 20) -> list[dict[str, Any]]:
        """Return up to `limit` newest stored events."""
        bounded = max(1, min(limit, self._max_recent))
        with self._lock:
            items = list(self._recent)
        items.reverse()
        return items[:bounded]

    def get_event(self, seq: int) -> dict[str, Any] | None:
        """Read the record at its indexed offset under the same lock as clear and restore."""
        with self._lock, closing(self._open_index()) as index:
            self._refresh_index(index)
            row = index.execute(
                "SELECT offset FROM log_entries WHERE seq=? ORDER BY offset LIMIT 1", (str(seq),)
            ).fetchone()
            if row is None:
                return None
            with self.log_path.open("rb") as handle:
                handle.seek(row["offset"])
                return self._parse_line(handle.readline())

    def purge_expired(
        self, retention_seconds: float | None = None, *, now_epoch: float | None = None
    ) -> int:
        """Remove expired JSONL events atomically after their business import has finished."""
        if retention_seconds is None:
            retention_seconds = _RELAY_LOG_RETENTION_SECONDS
        if retention_seconds <= 0:
            return 0
        cutoff = (time.time() if now_epoch is None else now_epoch) - retention_seconds
        with self._lock, closing(self._open_index()) as index:
            self._refresh_index(index)
            if not self.log_path.exists():
                return 0
            pending = {seq for (seq,) in index.execute("SELECT seq FROM pending_ingest")}

            def expired(line: bytes) -> bool:
                item = self._parse_line(line)
                return item is not None and _record_expired(item, cutoff) and str(item.get("seq")) not in pending

            with self.log_path.open("rb") as source:
                for line in source:
                    if expired(line):
                        break
                else:
                    return 0
                offset = source.tell()
                prefix_size = offset - len(line)

                temp = tempfile.NamedTemporaryFile(
                    dir=self.log_path.parent, prefix=f".{self.log_path.name}.", suffix=".tmp", delete=False,
                )
                replacement = Path(temp.name)
                purged = 1
                try:
                    with temp:
                        # Copy the prefix only once we know the log needs a replacement.
                        source.seek(0)
                        while prefix_size:
                            chunk = source.read(min(prefix_size, 64 * 1024))
                            if not chunk:
                                raise OSError("relay log changed during compaction")
                            temp.write(chunk)
                            prefix_size -= len(chunk)
                        source.seek(offset)
                        for line in source:
                            if expired(line):
                                purged += 1
                            else:
                                temp.write(line)
                        temp.flush()
                        os.fsync(temp.fileno())
                    self._publish_log(index, lambda: replacement.replace(self.log_path), discard_pending=False)
                finally:
                    replacement.unlink(missing_ok=True)
            return purged

    def history_guard(self) -> AbstractContextManager[Any]:
        """Acquire before any SQLite store lock; release in the same synchronous worker."""
        return self._lock

    def snapshot_bytes(self, *, max_bytes: int | None = None) -> bytes | None:
        """Return a thread-safe raw byte snapshot of the JSONL relay log, or None if absent."""
        with self._lock:
            try:
                with self.log_path.open("rb") as stream:
                    size = os.fstat(stream.fileno()).st_size
                    if max_bytes is not None and size > max_bytes:
                        raise ValueError("backup_too_large")
                    return stream.read(size)
            except FileNotFoundError:
                return None

    def _replace_log(self, index: sqlite3.Connection, text: str, *, discard_pending: bool) -> None:
        self._publish_log(
            index, lambda: _atomic_write_text(self.log_path, text, mode=0o600, dir_mode=0o700),
            discard_pending=discard_pending,
        )

    def _publish_log(
        self, index: sqlite3.Connection, replace: Callable[[], Path], *, discard_pending: bool
    ) -> None:
        # Retain pending entries only when the replacement contains their log generation.
        with index:
            index.execute("UPDATE log_checkpoint SET discard_on_replace=?", (discard_pending,))
        try:
            replace()
        except OSError:
            if not discard_pending:
                with index:
                    index.execute("UPDATE log_checkpoint SET discard_on_replace=1")
            raise
        self._fsync_log_parent()
        self._refresh_index(index)

    def _history_restore_paths(self) -> tuple[Path, Path, Path]:
        stem = f".{self.log_path.name}.history-restore"
        return (
            self.log_path.with_name(f"{stem}.json"),
            self.log_path.with_name(f"{stem}.target"),
            self.log_path.with_name(f"{stem}.previous"),
        )

    @staticmethod
    def _normalized_restore_text(raw_bytes: bytes) -> tuple[str, int]:
        try:
            text = raw_bytes.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError("invalid_relay_log_encoding") from exc
        cutoff = time.time() - _RELAY_LOG_RETENTION_SECONDS
        lines: list[str] = []
        for line in text.split("\n"):
            stripped = line.strip()
            if not stripped:
                continue
            try:
                item = json.loads(stripped)
            except ValueError as exc:
                raise ValueError("invalid_relay_log_json") from exc
            if not isinstance(item, dict):
                raise ValueError("invalid_relay_log_json")
            if not _record_expired(item, cutoff):
                lines.append(stripped + "\n")
        return "".join(lines), len(lines)

    @staticmethod
    def _write_restore_manifest(path: Path, data: dict[str, Any]) -> None:
        _atomic_write_text(path, json.dumps(data, separators=(",", ":")), mode=0o600, dir_mode=0o700)

    def _read_restore_manifest(self, path: Path) -> dict[str, Any] | None:
        if path.is_symlink():
            raise OSError("invalid_relay_history_restore_manifest")
        try:
            info = path.lstat()
        except FileNotFoundError:
            return None
        if not stat.S_ISREG(info.st_mode):
            raise OSError("invalid_relay_history_restore_manifest")
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, UnicodeDecodeError) as exc:
            raise OSError("invalid_relay_history_restore_manifest") from exc
        if (
            not isinstance(data, dict)
            or type(data.get("epoch")) is not int
            or data["epoch"] < 1
            or data.get("state") not in {"commit", "rollback", "done"}
            or type(data.get("previous_exists")) is not bool
            or type(data.get("rollback_epoch", 0)) is not int
            or type(data.get("replace_log", True)) is not bool
        ):
            raise OSError("invalid_relay_history_restore_manifest")
        return data

    def _stage_previous_log(self, previous: Path, max_bytes: int) -> bool:
        try:
            source_fd = os.open(self.log_path, os.O_RDONLY | os.O_NONBLOCK)
        except FileNotFoundError:
            return False
        with os.fdopen(source_fd, "rb") as source:
            info = os.fstat(source.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise OSError("invalid_relay_history_log")
            if info.st_size > max_bytes:
                raise ValueError("backup_too_large")
            fd = os.open(previous, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as snapshot:
                remaining = max_bytes
                decoder = codecs.getincrementaldecoder("utf-8")()
                try:
                    while chunk := source.read(min(64 * 1024, remaining + 1)):
                        remaining -= len(chunk)
                        if remaining < 0:
                            raise ValueError("backup_too_large")
                        decoder.decode(chunk)
                        snapshot.write(chunk)
                    decoder.decode(b"", final=True)
                except UnicodeDecodeError as exc:
                    raise ValueError("invalid_relay_log_encoding") from exc
                snapshot.flush()
                os.fsync(snapshot.fileno())
        return True

    def _replace_log_from_stage(
        self, index: sqlite3.Connection, stage: Path, *, discard_pending: bool,
    ) -> int:
        try:
            source_fd = os.open(stage, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError as exc:
            raise OSError("missing_relay_history_restore_stage") from exc
        except OSError as exc:
            raise OSError("invalid_relay_history_restore_stage") from exc
        publish = self._history_restore_paths()[0].with_suffix(".publish")
        with os.fdopen(source_fd, "rb") as source:
            if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
                raise OSError("invalid_relay_history_restore_stage")
            # Keep the durable stage intact until the manifest records completion.
            publish.unlink(missing_ok=True)
            fd = os.open(publish, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                count = 0
                with os.fdopen(fd, "wb") as replacement:
                    decoder = codecs.getincrementaldecoder("utf-8")()
                    while chunk := source.read(64 * 1024):
                        decoder.decode(chunk)
                        replacement.write(chunk)
                        count += chunk.count(b"\n")
                    decoder.decode(b"", final=True)
                    replacement.flush()
                    os.fsync(replacement.fileno())
                self._publish_log(index, lambda: publish.replace(self.log_path), discard_pending=discard_pending)
            except UnicodeDecodeError as exc:
                raise OSError("invalid_relay_history_restore_stage") from exc
            finally:
                publish.unlink(missing_ok=True)
        return count

    def _cleanup_history_restore(self, index: sqlite3.Connection, paths: tuple[Path, Path, Path]) -> None:
        with index:
            index.execute("DELETE FROM restore_pending_ingest")
        manifest, target, previous = paths
        for path in (target, previous, manifest.with_suffix(".publish"), manifest):
            if path.is_symlink():
                raise OSError("invalid_relay_history_restore_stage")
            try:
                info = path.lstat()
            except FileNotFoundError:
                continue
            if not stat.S_ISREG(info.st_mode):
                raise OSError("invalid_relay_history_restore_stage")
            path.unlink()
        self._fsync_log_parent()

    def stage_history_restore(
        self, epoch: int, raw_bytes: bytes | None, *, max_bytes: int = MAX_BACKUP_RELAY_BYTES,
    ) -> int:
        """Stage bounded rollback state before SQLite commits. None leaves the live JSONL in place."""
        if type(epoch) is not int or epoch < 1:
            raise ValueError("invalid_history_restore_epoch")
        target_text, count = (
            self._normalized_restore_text(raw_bytes) if raw_bytes is not None else (None, 0)
        )
        paths = self._history_restore_paths()
        manifest, target, previous = paths
        with self._lock, closing(self._open_index()) as index:
            if self._read_restore_manifest(manifest) is not None:
                raise FileExistsError("history_restore_stage_exists")
            self._cleanup_history_restore(index, paths)
            try:
                # Pending callbacks need their own rollback copy even when the restore keeps the live JSONL.
                pending_bytes = index.execute(
                    """
                    SELECT COALESCE(SUM(length(CAST(seq AS BLOB)) + length(CAST(payload AS BLOB))
                        + length(CAST(client_ip AS BLOB)) + length(CAST(relay_id AS BLOB)) + 16), 0)
                    FROM pending_ingest WHERE maintenance_epoch = ?
                    """,
                    (epoch - 1,),
                ).fetchone()[0]
                if pending_bytes > max_bytes:
                    raise ValueError("backup_too_large")
                previous_exists = False
                if target_text is not None:
                    previous_exists = self._stage_previous_log(previous, max_bytes - pending_bytes)
                    _atomic_write_text(target, target_text, mode=0o600, dir_mode=0o700)
                self._refresh_index(index)
                # Publishing another log clears the live queue. Keep its committed callbacks for rollback.
                with index:
                    index.execute(
                        """
                        INSERT INTO restore_pending_ingest
                        SELECT seq, payload, client_ip, received_at_epoch, maintenance_epoch, relay_id
                        FROM pending_ingest
                        WHERE maintenance_epoch = ? AND EXISTS (
                            SELECT 1 FROM log_entries WHERE log_entries.seq = pending_ingest.seq
                        ) ORDER BY rowid
                        """,
                        (epoch - 1,),
                    )
                self._write_restore_manifest(manifest, {
                    "epoch": epoch, "state": "commit", "previous_exists": previous_exists,
                    "rollback_epoch": 0, "replace_log": target_text is not None,
                })
                self._fsync_log_parent()
            except BaseException:
                self._cleanup_history_restore(index, paths)
                raise
        return count

    def publish_history_restore(self, epoch: int) -> int:
        """Publish staged relay bytes while keeping the journal available for restart retries."""
        paths = self._history_restore_paths()
        with self._lock, closing(self._open_index()) as index:
            data = self._read_restore_manifest(paths[0])
            if data is None or data["epoch"] != epoch or data["state"] != "commit":
                raise RuntimeError("history_restore_stage_mismatch")
            if not data.get("replace_log", True):
                return 0
            return self._replace_log_from_stage(index, paths[1], discard_pending=True)

    def mark_history_restore_rollback(self, epoch: int, rollback_epoch: int) -> None:
        paths = self._history_restore_paths()
        with self._lock:
            data = self._read_restore_manifest(paths[0])
            if data is None or data["epoch"] != epoch:
                raise RuntimeError("history_restore_stage_mismatch")
            data.update(state="rollback", rollback_epoch=rollback_epoch)
            self._write_restore_manifest(paths[0], data)
            self._fsync_log_parent()

    def finish_history_restore(self, epoch: int) -> None:
        paths = self._history_restore_paths()
        with self._lock, closing(self._open_index()) as index:
            data = self._read_restore_manifest(paths[0])
            if data is None or data["epoch"] != epoch:
                raise RuntimeError("history_restore_stage_mismatch")
            data["state"] = "done"
            self._write_restore_manifest(paths[0], data)
            self._fsync_log_parent()
            try:
                self._cleanup_history_restore(index, paths)
            except (OSError, sqlite3.Error):
                # A completed generation is durable; startup can safely remove leftover staged state.
                pass

    def restore_history_restore(self, committed_epoch: int) -> None:
        """Resolve an interrupted staged restore against SQLite's committed history generation."""
        paths = self._history_restore_paths()
        with self._lock, closing(self._open_index()) as index:
            data = self._read_restore_manifest(paths[0])
            if data is not None and data["state"] != "done":
                epoch = data["epoch"]
                replace_log = data.get("replace_log", True)
                if data["state"] == "rollback" and committed_epoch == data.get("rollback_epoch", epoch + 1):
                    legacy = "replace_log" not in data
                    if replace_log:
                        if data["previous_exists"]:
                            self._replace_log_from_stage(index, paths[2], discard_pending=not legacy)
                        else:
                            self._replace_log(index, "", discard_pending=not legacy)
                    else:
                        self._refresh_index(index)
                    with index:
                        if legacy:
                            # Older journals have only the pending entries that survived publication.
                            index.execute(
                                "UPDATE pending_ingest SET maintenance_epoch = ? WHERE maintenance_epoch = ?",
                                (committed_epoch, epoch - 1),
                            )
                        else:
                            index.execute(
                                """
                                INSERT OR REPLACE INTO pending_ingest
                                SELECT seq, payload, client_ip, received_at_epoch, ?, relay_id
                                FROM restore_pending_ingest
                                WHERE maintenance_epoch = ? AND EXISTS (
                                    SELECT 1 FROM log_entries WHERE log_entries.seq = restore_pending_ingest.seq
                                ) ORDER BY rowid
                                """,
                                (committed_epoch, epoch - 1),
                            )
                elif committed_epoch == epoch and replace_log:
                    self._replace_log_from_stage(index, paths[1], discard_pending=True)
                data["state"] = "done"
                self._write_restore_manifest(paths[0], data)
                self._fsync_log_parent()
            self._cleanup_history_restore(index, paths)

    def _history_clear_path(self, epoch: int) -> Path:
        if type(epoch) is not int or epoch < 1:
            raise ValueError("invalid_history_clear_epoch")
        return self.log_path.with_name(f".history-clear-{epoch}-{self.log_path.name}")

    def stage_history_clear(self, epoch: int) -> int:
        """Isolate the old log and publish an empty one before the SQLite clear commits."""
        stage = self._history_clear_path(epoch)
        with self._lock, closing(self._open_index()) as index:
            self._refresh_index(index)
            if stage.exists() or stage.is_symlink():
                raise FileExistsError("history_clear_stage_exists")
            try:
                stat_result = self.log_path.lstat()
            except FileNotFoundError:
                return 0
            if not stat.S_ISREG(stat_result.st_mode) or stat_result.st_nlink != 1:
                raise OSError("invalid_relay_history_log")

            cleared = int(index.execute("SELECT COUNT(*) FROM log_entries").fetchone()[0])
            with index:
                index.execute("UPDATE log_checkpoint SET discard_on_replace=1")
            self.log_path.replace(stage)
            fd = -1
            try:
                fd = os.open(self.log_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                os.fchmod(fd, 0o600)
                os.fsync(fd)
                os.close(fd)
                fd = -1
                self._fsync_log_parent()
            except BaseException:
                if fd >= 0:
                    os.close(fd)
                self.log_path.unlink(missing_ok=True)
                stage.replace(self.log_path)
                with index:
                    index.execute("UPDATE log_checkpoint SET discard_on_replace=0")
                self._refresh_index(index)
                raise
            return cleared

    def has_staged_history_clear(self, epoch: int) -> bool:
        stage = self._history_clear_path(epoch)
        return stage.is_file() and not stage.is_symlink()

    def restore_history_clear(self, epoch: int) -> None:
        """Restore a staged relay log when another store fails before its database commit."""
        stage = self._history_clear_path(epoch)
        with self._lock, closing(self._open_index()) as index:
            if not stage.exists() and not stage.is_symlink():
                return
            if stage.is_symlink() or not stat.S_ISREG(stage.lstat().st_mode):
                raise OSError("invalid_relay_history_stage")
            try:
                live = self.log_path.lstat()
            except FileNotFoundError:
                pass
            else:
                if not stat.S_ISREG(live.st_mode) or live.st_size:
                    raise FileExistsError("history_clear_relay_target_exists")
            stage.replace(self.log_path)
            with index:
                index.execute("UPDATE log_checkpoint SET discard_on_replace=0")
            self._refresh_index(index)
            self._fsync_log_parent()

    def commit_history_clear(self, epoch: int) -> None:
        """Refresh index and recent events only after SQLite history has committed."""
        if not self.has_staged_history_clear(epoch):
            return
        with self._lock, closing(self._open_index()) as index:
            self._refresh_index(index)

    def cleanup_staged_history_clear(self, epoch: int) -> int:
        """Delete only the log isolated by this committed history-clear generation."""
        stage = self._history_clear_path(epoch)
        with self._lock:
            if not stage.exists() and not stage.is_symlink():
                return 0
            if stage.is_symlink() or not stat.S_ISREG(stage.lstat().st_mode):
                raise OSError("invalid_relay_history_stage")
            stage.unlink()
            self._fsync_log_parent()
            return 1

    def clear_all(self) -> int:
        """Atomically empty the JSONL relay log and pending imports while keeping seq monotonic."""
        with self._lock, closing(self._open_index()) as index:
            self._refresh_index(index)
            cleared = index.execute("SELECT COUNT(*) FROM log_entries").fetchone()[0]
            if self.log_path.exists():
                self._replace_log(index, "", discard_pending=True)
            return cleared

    def restore_bytes(self, raw_bytes: bytes) -> int:
        """Replace the relay log with archived history without queueing it for import."""
        text, count = self._normalized_restore_text(raw_bytes)
        with self._lock, closing(self._open_index()) as index:
            self._refresh_index(index)
            self._replace_log(index, text, discard_pending=True)
            return count


def _effective_ingest_token() -> str:
    return _INGEST_TOKEN.strip() or _AUTH_TOKEN


def _effective_admin_token() -> str:
    return _ADMIN_TOKEN.strip() or _AUTH_TOKEN


def _verify_bearer_token(request: Request, *, scope: str = "admin") -> None:
    expected = _effective_ingest_token() if scope == "ingest" else _effective_admin_token()
    if not expected:
        raise HTTPException(503, "relay authentication is not configured")
    scheme, separator, supplied = request.headers.get("authorization", "").partition(" ")
    if (
        scheme.lower() != "bearer"
        or not separator
        or not supplied
        or not hmac.compare_digest(supplied.encode("utf-8"), expected.encode("utf-8"))
    ):
        raise HTTPException(
            401,
            "invalid bearer token",
            headers={"WWW-Authenticate": "Bearer"},
        )


def _get_store(application: FastAPI) -> RelayEventStore:
    store = getattr(application.state, "relay_store", None)
    if store is None:
        store = RelayEventStore(_LOG_PATH)
        application.state.relay_store = store
    return store


def _resolve_articles_dir(db_path: Path | None = None) -> Path:
    if _SUPPORT_ARTICLES_DIR_RAW:
        return Path(_SUPPORT_ARTICLES_DIR_RAW)
    if db_path is not None:
        return db_path.parent / "articles"
    if _SUPPORT_DB_PATH_RAW:
        return Path(_SUPPORT_DB_PATH_RAW).parent / "articles"
    return _LOG_PATH.parent / "articles"


def _resolve_media_dir(db_path: Path | None = None) -> Path:
    if _SUPPORT_MEDIA_DIR_RAW:
        return Path(_SUPPORT_MEDIA_DIR_RAW)
    if db_path is not None:
        return db_path.parent / "media"
    if _SUPPORT_DB_PATH_RAW:
        return Path(_SUPPORT_DB_PATH_RAW).parent / "media"
    return _LOG_PATH.parent / "media"


def _resolve_staff_feedback_media_dir(db_path: Path | None = None) -> Path:
    if _SUPPORT_STAFF_FEEDBACK_MEDIA_DIR_RAW:
        return Path(_SUPPORT_STAFF_FEEDBACK_MEDIA_DIR_RAW)
    if db_path is not None:
        return db_path.parent / "staff-feedback-media"
    if _SUPPORT_DB_PATH_RAW:
        return Path(_SUPPORT_DB_PATH_RAW).parent / "staff-feedback-media"
    return _LOG_PATH.parent / "staff-feedback-media"


def _accepted_init_params(cls: type[Any]) -> tuple[frozenset[str], bool]:
    params = inspect.signature(cls.__init__).parameters
    has_var_kw = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())
    return frozenset(params.keys()), has_var_kw


def _build_support_store_kwargs(
    *,
    max_wait_seconds: float,
    media_store: MediaStore,
    staff_feedback_media_store: StaffFeedbackMediaStore | None = None,
    store_cls: type[Any] | None = None,
) -> dict[str, Any]:
    target_cls = SupportStore if store_cls is None else store_cls
    kwargs: dict[str, Any] = {
        "quiet_seconds": _SUPPORT_QUIET_SECONDS,
        "max_wait_seconds": max_wait_seconds,
        "merge_enabled": _SUPPORT_MERGE_ENABLED,
        "max_preempts": _SUPPORT_IMMEDIATE_MAX_PREEMPTS,
        "defer_case_routing_to_triage": True,
    }
    accepted, has_var_kw = _accepted_init_params(target_cls)
    if has_var_kw or "context_media_window_seconds" in accepted:
        kwargs["context_media_window_seconds"] = _SUPPORT_CONTEXT_MEDIA_WINDOW_SECONDS
    if has_var_kw or "media_store" in accepted:
        kwargs["media_store"] = media_store
    if staff_feedback_media_store is not None and (
        has_var_kw or "staff_feedback_media_store" in accepted
    ):
        kwargs["staff_feedback_media_store"] = staff_feedback_media_store
    return kwargs


def _build_support_pipeline_kwargs(
    *,
    triage_fn: Any,
    on_purge: Any,
    pipeline_cls: type[Any] | None = None,
) -> dict[str, Any]:
    target_cls = SupportPipeline if pipeline_cls is None else pipeline_cls
    kwargs: dict[str, Any] = {
        "send_text_fn": _DIRECT_CLIENT.send_text,
        "auto_reply_enabled": _SUPPORT_AUTO_REPLY_ENABLED,
        "auto_reply_allowlist": _SUPPORT_AUTO_REPLY_ALLOWLIST,
        "gray_enroll_keyword": _SUPPORT_GRAY_ENROLL_KEYWORD,
        "triage_fn": triage_fn,
        "on_purge": on_purge,
        "max_concurrent_triage": _SUPPORT_MAX_CONCURRENT_TRIAGE,
        "log_retention_seconds": _SUPPORT_LOG_RETENTION_DAYS * 86400.0,
        "log_debug_retention_seconds": _SUPPORT_LOG_DEBUG_RETENTION_DAYS * 86400.0,
        "log_max_rows": _SUPPORT_LOG_MAX_ROWS,
    }
    accepted, has_var_kw = _accepted_init_params(target_cls)
    if has_var_kw or "auto_reply_shadow_level" in accepted:
        kwargs["auto_reply_shadow_level"] = _SUPPORT_AUTO_REPLY_SHADOW_LEVEL
    if has_var_kw or "fetch_media_fn" in accepted:
        kwargs["fetch_media_fn"] = _DIRECT_CLIENT.download_media
    if has_var_kw or "send_image_fn" in accepted:
        kwargs["send_image_fn"] = _DIRECT_CLIENT.send_image
    return kwargs


def _get_article_store(application: FastAPI) -> ArticleArchiveStore:
    store = getattr(application.state, "article_store", None)
    if isinstance(store, ArticleArchiveStore):
        return store
    responder = getattr(application.state, "support_responder", None)
    policy_getter = getattr(responder, "get_policy_catalog", None) if responder is not None else None
    store = ArticleArchiveStore(
        _resolve_articles_dir(),
        policy_catalog_getter=policy_getter if callable(policy_getter) else None,
    )
    application.state.article_store = store
    return store


def _get_support_pipeline(application: FastAPI) -> SupportPipeline | None:
    pipeline = getattr(application.state, "support_pipeline", None)
    return pipeline if isinstance(pipeline, SupportPipeline) else None


def _require_support_pipeline(application: FastAPI) -> SupportPipeline:
    pipeline = _get_support_pipeline(application)
    if pipeline is None:
        raise HTTPException(503, "support pipeline is not initialized")
    return pipeline


def _require_authed_pipeline(request: Request) -> SupportPipeline:
    _verify_bearer_token(request, scope="admin")
    return _require_support_pipeline(request.app)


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


@asynccontextmanager
async def _lifespan(application: FastAPI):
    if not _effective_ingest_token() and not _effective_admin_token():
        raise RuntimeError(
            "RELAY_AUTH_TOKEN (or RELAY_INGEST_TOKEN / RELAY_ADMIN_TOKEN) must be set before starting the relay receiver"
        )
    support_store: SupportStore | None = None
    pipeline: SupportPipeline | None = None
    service_monitor: ServiceMonitor | None = None
    try:
        db_path = (
            Path(_SUPPORT_DB_PATH_RAW)
            if _SUPPORT_DB_PATH_RAW
            else (_LOG_PATH.parent / "library-support.db")
        )
        media_store = MediaStore(_resolve_media_dir(db_path))
        application.state.media_store = media_store
        staff_feedback_media_store = StaffFeedbackMediaStore(
            _resolve_staff_feedback_media_dir(db_path)
        )
        application.state.staff_feedback_media_store = staff_feedback_media_store
        max_wait_seconds = max(_SUPPORT_MAX_WAIT_SECONDS, _SUPPORT_QUIET_SECONDS)
        support_store = SupportStore(
            db_path,
            **_build_support_store_kwargs(
                max_wait_seconds=max_wait_seconds,
                media_store=media_store,
                staff_feedback_media_store=staff_feedback_media_store,
            ),
        )
        # Only the next generation can have been staged without a committed SQLite clear.
        recover_epoch = support_store.maintenance_epoch + 1
        await asyncio.to_thread(media_store.restore_history_clear, recover_epoch)
        reader_root = media_store.root_dir
        feedback_root = staff_feedback_media_store.root_dir
        reader_names = support_store.list_retained_media_storage_names
        feedback_names = support_store.list_staff_feedback_media_storage_names
        shared_root = os.path.realpath(reader_root) == os.path.realpath(feedback_root)

        def shared_names() -> list[str]:
            return reader_names() + feedback_names()

        for root, load_names in ((reader_root, reader_names), (feedback_root, feedback_names)):
            try:
                await asyncio.to_thread(recover_pending_uploads, root, shared_names if shared_root else load_names)
            except OSError as exc:
                log_warning(
                    "storage", "media.upload_recovery_failed",
                    "未完成的附件上传清理失败，将在下次启动重试",
                    detail={"errno": exc.errno}, store=support_store,
                )
        relay_store = await asyncio.to_thread(
            RelayEventStore, _LOG_PATH, recover_epoch=recover_epoch,
            restore_epoch=support_store.maintenance_epoch,
        )
        application.state.relay_store = relay_store
        attach_log_store(support_store)
        install_stdlib_log_handler()
        corpus_dir = Path(_SUPPORT_CORPUS_DIR_RAW)
        dynamic_corpus_raw = os.environ.get("SUPPORT_DYNAMIC_CORPUS_DIR", "").strip()
        dynamic_corpus_dir = (
            Path(dynamic_corpus_raw)
            if dynamic_corpus_raw
            else (db_path.parent / "corpus")
        )
        dynamic_presets_raw = os.environ.get("SUPPORT_DYNAMIC_PRESETS_DIR", "").strip()
        dynamic_presets_dir = (
            Path(dynamic_presets_raw)
            if dynamic_presets_raw
            else (db_path.parent / "presets")
        )
        runtime_index_raw = os.environ.get("SUPPORT_RUNTIME_INDEX_DIR", "").strip()
        runtime_index_dir = (
            Path(runtime_index_raw)
            if runtime_index_raw
            else (db_path.parent / "index_v2")
        )
        templates_dir_raw = os.environ.get("SUPPORT_TEMPLATES_DIR", "").strip()
        templates_dir = (
            Path(templates_dir_raw)
            if templates_dir_raw
            else (db_path.parent / "templates")
        )
        filters_dir_raw = os.environ.get("SUPPORT_FILTERS_DIR", "").strip()
        filters_dir = (
            Path(filters_dir_raw)
            if filters_dir_raw
            else (db_path.parent / "filters")
        )
        prompts_dir_raw = os.environ.get("SUPPORT_PROMPTS_DIR", "").strip()
        prompts_dir = (
            Path(prompts_dir_raw)
            if prompts_dir_raw
            else (db_path.parent / "prompts")
        )
        policies_dir_raw = os.environ.get("SUPPORT_POLICIES_DIR", "").strip()
        policies_dir = (
            Path(policies_dir_raw)
            if policies_dir_raw
            else (db_path.parent / "policies")
        )
        seed_assets_raw = os.environ.get("SUPPORT_SEED_ASSETS_DIR", "").strip()
        seed_assets_dir = (
            Path(seed_assets_raw)
            if seed_assets_raw
            else (Path(__file__).resolve().parent / "data" / "seed-assets")
        )
        eval_dir_raw = os.environ.get("SUPPORT_EVAL_DIR", "").strip()
        eval_dir = (
            Path(eval_dir_raw)
            if eval_dir_raw
            else (db_path.parent / "eval")
        )
        await asyncio.to_thread(
            recover_asset_restore, db_path, support_store.maintenance_epoch, {
                "corpus": dynamic_corpus_dir,
                "presets": dynamic_presets_dir,
                "templates": templates_dir,
                "filters": filters_dir,
                "prompts": prompts_dir,
                "policies": policies_dir,
                "eval": eval_dir,
            },
        )

        try:
            migration_report = migrate_runtime_assets(
                runtime_root=db_path.parent,
                static_corpus_dir=corpus_dir,
                dynamic_corpus_dir=dynamic_corpus_dir,
                dynamic_presets_dir=dynamic_presets_dir,
                templates_dir=templates_dir,
                filters_dir=filters_dir,
                prompts_dir=prompts_dir,
                policies_dir=policies_dir,
                eval_dir=eval_dir,
                seed_assets_dir=seed_assets_dir if seed_assets_dir.is_dir() else None,
                db_path=db_path,
            )
            seeded_now = []
            for category, info in migration_report["categories"].items():
                errors = info["errors"]
                if errors:
                    log_warning(
                        "system",
                        "assets.migration_failed",
                        f"运行时资产迁移不完整（{category}，{len(errors)} 个文件失败）",
                        flow_stage="系统启动 → 动态资产迁移异常",
                        detail={
                            "category": category,
                            "failed_count": len(errors),
                            "files": [error.partition(": ")[0] for error in errors[:10]],
                        },
                        store=support_store,
                    )
                elif info["seeded_now"]:
                    seeded_now.append(category)
            if seeded_now:
                log_info(
                    "system",
                    "assets.migrated",
                    f"运行时动态资产初始化完成（seeded={','.join(seeded_now)}）",
                    flow_stage="系统启动 → 动态资产初始化",
                    detail={"seeded_categories": seeded_now, "runtime_root": str(db_path.parent)},
                    store=support_store,
                    also_stdlib=False,
                )
        except Exception as exc:
            log_warning(
                "system",
                "assets.migration_failed",
                f"运行时动态资产迁移跳过（{type(exc).__name__}）",
                flow_stage="系统启动 → 动态资产迁移异常",
                detail=format_exception_detail(exc),
                store=support_store,
                also_stdlib=False,
            )
            _LOGGER.warning(
                "Runtime asset migration skipped: reason=%s",
                type(exc).__name__,
                extra={"_runtime_log_recorded": True},
            )

        active_static_presets, active_dynamic_presets = resolve_active_presets_dirs(
            corpus_dir, dynamic_presets_dir
        )
        preset_catalog = PresetCatalog.from_corpus_dirs(
            active_static_presets, active_dynamic_presets
        )
        try:
            fallback_template_overrides = support_store.get_builtin_template_overrides()
        except Exception:
            fallback_template_overrides = {}
        template_catalog = TemplateCatalog.from_dir(
            templates_dir,
            fallback_overrides=fallback_template_overrides,
        )
        filter_rule_catalog = FilterRuleCatalog.from_dir(filters_dir)
        prompt_catalog = PromptCatalog.from_dir(prompts_dir)
        policy_catalog = PolicyCatalog.from_dir(policies_dir)

        models_config_raw = os.environ.get("SUPPORT_MODELS_CONFIG_PATH", "").strip()
        models_config_path = (
            Path(models_config_raw)
            if models_config_raw
            else (db_path.parent / "models.json")
        )
        model_registry = ModelRegistry(models_config_path)
        model_router = UnifiedModelRouter(model_registry)
        application.state.model_registry = model_registry
        application.state.model_router = model_router

        knowledge_responder: Tier2KnowledgeResponder | None = None
        baseline_index_dir = Path(_SUPPORT_INDEX_DIR_RAW)
        try:
            recover_tier2_index(runtime_index_dir, allow_legacy_backup=True)
            recover_tier2_index(baseline_index_dir)
        except OSError as exc:
            _LOGGER.warning("Tier 2 index recovery failed: reason=%s", type(exc).__name__)
        index_dir = (
            runtime_index_dir
            if (runtime_index_dir / "docstore.json").is_file()
            else baseline_index_dir
        )
        if _SUPPORT_TIER2_ENABLED and index_dir.is_dir() and any(index_dir.iterdir()):
            try:
                knowledge_responder = Tier2KnowledgeResponder(
                    index_dir=index_dir,
                    top_k=_SUPPORT_TIER2_TOP_K,
                    min_score=_SUPPORT_TIER2_MIN_SCORE,
                    long_threshold=_SUPPORT_LONG_ANSWER_CHARS,
                    model_router=model_router,
                    prompt_catalog_getter=lambda: prompt_catalog,
                    policy_catalog_getter=lambda: policy_catalog,
                )
            except Exception as exc:
                frames = traceback.extract_tb(exc.__traceback__)
                loc = f"{Path(frames[-1].filename).name}:{frames[-1].lineno}" if frames else "-"
                reason = getattr(exc, "code", type(exc).__name__)
                log_warning(
                    "tier2",
                    "tier2.init_skipped",
                    f"Tier 2 知识库初始化跳过（reason={reason}）",
                    flow_stage="系统启动 → Tier 2 初始化跳过",
                    detail={"reason": reason, "loc": loc},
                    store=support_store,
                    also_stdlib=False,
                )
                _LOGGER.warning(
                    "Tier 2 knowledge initialization skipped: reason=%s loc=%s",
                    reason,
                    loc,
                    extra={"_runtime_log_recorded": True},
                )

        responder = SupportResponder(
            store=support_store,
            preset_catalog=preset_catalog,
            decision_client=None,
            model_router=model_router,
            knowledge_responder=knowledge_responder,
            clarify_generator=knowledge_responder.generate_clarify_question if knowledge_responder is not None else None,
            preset_min_confidence=_SUPPORT_PRESET_MIN_CONFIDENCE,
            case_relation_min_confidence=_SUPPORT_CASE_RELATION_MIN_CONFIDENCE,
            route_direct_min_confidence=_SUPPORT_ROUTE_DIRECT_MIN_CONFIDENCE,
            route_feedback_min_confidence=_SUPPORT_ROUTE_FEEDBACK_MIN_CONFIDENCE,
            route_preset_min_confidence=_SUPPORT_ROUTE_PRESET_MIN_CONFIDENCE,
            route_clarify_min_confidence=_SUPPORT_ROUTE_CLARIFY_MIN_CONFIDENCE,
            route_emergency_min_confidence=_SUPPORT_ROUTE_EMERGENCY_MIN_CONFIDENCE,
            replied_continuity_window_seconds=_SUPPORT_REPLIED_CONTINUITY_WINDOW_SECONDS,
            closed_reopen_window_seconds=_SUPPORT_CLOSED_REOPEN_WINDOW_SECONDS,
            tier2_top_k=_SUPPORT_TIER2_TOP_K,
            tier2_min_score=_SUPPORT_TIER2_MIN_SCORE,
            tier2_long_threshold=_SUPPORT_LONG_ANSWER_CHARS,
            corpus_dir=corpus_dir,
            dynamic_corpus_dir=dynamic_corpus_dir,
            dynamic_presets_dir=dynamic_presets_dir,
            templates_dir=templates_dir,
            filters_dir=filters_dir,
            prompts_dir=prompts_dir,
            policies_dir=policies_dir,
            seed_assets_dir=seed_assets_dir,
            template_catalog=template_catalog,
            filter_rule_catalog=filter_rule_catalog,
            prompt_catalog=prompt_catalog,
            policy_catalog=policy_catalog,
            runtime_index_dir=runtime_index_dir,
            baseline_index_dir=baseline_index_dir if _SUPPORT_INDEX_DIR_RAW else None,
            tier2_enabled=_SUPPORT_TIER2_ENABLED,
            auto_learn_enabled=_SUPPORT_AUTO_LEARN_ENABLED,
            learn_auto_min_confidence=_SUPPORT_LEARN_AUTO_MIN_CONFIDENCE,
            learn_auto_min_readers=_SUPPORT_LEARN_AUTO_MIN_READERS,
            gray_enroll_keyword=_SUPPORT_GRAY_ENROLL_KEYWORD,
            rag_preset_scan_enabled=_SUPPORT_RAG_PRESET_SCAN_ENABLED,
        )

        support_store.set_filter_rules_getter(responder.get_filter_rule_catalog)
        application.state.templates_dir = templates_dir
        application.state.filters_dir = filters_dir
        application.state.prompts_dir = prompts_dir
        application.state.policies_dir = policies_dir
        application.state.seed_assets_dir = seed_assets_dir

        async def _compact_relay_log() -> None:
            try:
                purged_relay = await asyncio.to_thread(
                    relay_store.purge_expired, now_epoch=support_store.now(),
                )
                if purged_relay > 0:
                    _LOGGER.info("Relay event log compacted: purged_events=%d", purged_relay)
            except Exception as exc:
                _LOGGER.warning("Relay event log compaction failed: reason=%s", type(exc).__name__)

        pipeline = SupportPipeline(
            support_store,
            **_build_support_pipeline_kwargs(
                triage_fn=responder.triage,
                on_purge=_compact_relay_log,
            ),
        )
        pipeline.commit_handler = lambda outcome, plan: responder.apply_committed_plan(
            outcome, plan, deliver_reply_fn=pipeline.deliver_reply
        )
        application.state.support_responder = responder
        application.state.support_pipeline = pipeline
        articles_dir = _resolve_articles_dir(db_path)
        application.state.article_store = ArticleArchiveStore(
            articles_dir,
            policy_catalog_getter=responder.get_policy_catalog,
        )
        application.state.rag_promotion_manager = RagPromotionManager(
            corpus_dir=corpus_dir,
            dynamic_corpus_dir=dynamic_corpus_dir,
            runtime_index_dir=runtime_index_dir,
            staged_dir=articles_dir,
            reload_index_fn=responder.reload_knowledge_index,
            db_path=db_path,
        )
        if _SUPPORT_TIER2_ENABLED:
            application.state.rag_promotion_manager.resume_pending_index_rebuild()
        application.state.eval_dir = eval_dir
        service_monitor = ServiceMonitor(
            support_store,
            pipeline=pipeline,
            responder=responder,
            model_registry=model_registry,
            index_dir=index_dir,
            relay_log_path=_LOG_PATH,
            wechat_token_getter=(
                (lambda force_refresh=False: _DIRECT_CLIENT._get_access_token(force_refresh=force_refresh))
                if (_APP_ID and _APP_SECRET)
                else None
            ),
            interval_seconds=_SUPPORT_MONITOR_INTERVAL_SECONDS,
            retention_days=_SUPPORT_MONITOR_RETENTION_DAYS,
            enabled=_SUPPORT_MONITOR_ENABLED,
        )
        application.state.service_monitor = service_monitor
        await asyncio.to_thread(relay_store.recover_pending, pipeline)
        await pipeline.start(wait_for_recovery=False)
        await service_monitor.start()
        effective_allowlist_count = len(
            support_store.active_static_readers(pipeline.auto_reply_allowlist) | support_store.allowlist_reader_ids()
        )
        log_info(
            "system",
            "system.ready",
            f"中继与客服后端服务就绪（presets={len(preset_catalog.presets)}，decision={responder.has_decision_router}，tier2={knowledge_responder is not None}）",
            flow_stage="系统启动 → 服务就绪",
            detail={
                "merge_enabled": _SUPPORT_MERGE_ENABLED,
                "max_preempts": _SUPPORT_IMMEDIATE_MAX_PREEMPTS,
                "presets": len(preset_catalog.presets),
                "decision_ready": responder.has_decision_router,
                "tier2_ready": knowledge_responder is not None,
                "has_direct_creds": bool(_APP_ID and _APP_SECRET),
                "auto_reply": _SUPPORT_AUTO_REPLY_ENABLED,
                "allowlist_count": effective_allowlist_count,
                "gray_enroll": bool(pipeline.gray_enroll_keyword),
                "monitor_enabled": _SUPPORT_MONITOR_ENABLED,
                "monitor_interval_s": _SUPPORT_MONITOR_INTERVAL_SECONDS,
                "cloud_header_checks": bool(_CLOUD_EXPECTED_SOURCE or _CLOUD_EXPECTED_ENV or _CLOUD_EXPECTED_APPID),
                "log_retention_days": _SUPPORT_LOG_RETENTION_DAYS,
                "log_debug_retention_days": _SUPPORT_LOG_DEBUG_RETENTION_DAYS,
                "log_max_rows": _SUPPORT_LOG_MAX_ROWS,
            },
            store=support_store,
            also_stdlib=False,
        )
        _LOGGER.info(
            "Relay receiver ready: log_path=%s db_path=%s articles_dir=%s merge_enabled=%s max_preempts=%s presets=%d decision_ready=%s tier2_ready=%s has_direct_creds=%s auto_reply=%s allowlist_count=%d gray_enroll=%s monitor_enabled=%s monitor_interval=%.0fs cloud_header_checks=%s direct_echo=%s cloud_echo=%s",
            _LOG_PATH,
            db_path,
            articles_dir,
            str(_SUPPORT_MERGE_ENABLED).lower(),
            _SUPPORT_IMMEDIATE_MAX_PREEMPTS,
            len(preset_catalog.presets),
            str(responder.has_decision_router).lower(),
            str(knowledge_responder is not None).lower(),
            str(bool(_APP_ID and _APP_SECRET)).lower(),
            str(_SUPPORT_AUTO_REPLY_ENABLED).lower(),
            effective_allowlist_count,
            str(bool(pipeline.gray_enroll_keyword)).lower(),
            str(_SUPPORT_MONITOR_ENABLED).lower(),
            _SUPPORT_MONITOR_INTERVAL_SECONDS,
            str(bool(_CLOUD_EXPECTED_SOURCE or _CLOUD_EXPECTED_ENV or _CLOUD_EXPECTED_APPID)).lower(),
            str(bool(_DIRECT_ECHO_TEXT)).lower(),
            str(bool(_CLOUD_ECHO_TEXT)).lower(),
            extra={"_runtime_log_recorded": True},
        )
        yield
    finally:
        async with AsyncExitStack() as cleanup:
            cleanup.callback(_clear_application_state, application)
            if support_store is not None:
                cleanup.callback(support_store.close)
                cleanup.callback(detach_log_store, support_store)
                cleanup.callback(uninstall_stdlib_log_handler)
            if pipeline is not None:
                cleanup.push_async_callback(pipeline.stop)
            if service_monitor is not None:
                cleanup.push_async_callback(service_monitor.stop)
            if support_store is not None:
                log_info(
                    "system",
                    "system.shutdown",
                    "中继与客服后端服务正在停止",
                    flow_stage="系统关闭 → 优雅停机",
                    store=support_store,
                    also_stdlib=False,
                )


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


@app.post("/relay/heartbeat", status_code=204, response_class=Response)
async def receive_cloud_heartbeat(request: Request) -> Response:
    _verify_bearer_token(request, scope="ingest")
    store = _require_support_pipeline(request.app).store
    await asyncio.to_thread(store.record_cloud_heartbeat)
    return Response(status_code=204, headers=_HEADERS)


@app.post("/relay/wechat", response_class=JSONResponse)
async def receive_forwarded_wechat(
    request: Request, background_tasks: BackgroundTasks
) -> JSONResponse:
    _verify_bearer_token(request, scope="ingest")
    payload = await _read_json_object(request, max_bytes=MAX_WECHAT_ENVELOPE_BYTES)
    _verify_cloud_headers(payload)

    msg_type = payload.get("msg_type")
    if not isinstance(msg_type, str) or not msg_type.strip():
        raise HTTPException(422, "msg_type must be a non-empty string")

    client_ip = request.client.host if request.client else ""
    store = _get_store(request.app)
    pipeline = _get_support_pipeline(request.app)
    support_store_ref = pipeline.store if pipeline is not None else None
    if pipeline is None:
        duplicate, relay_seq = await asyncio.to_thread(store.record_event, payload, client_ip=client_ip)
        log_seq = relay_seq
    else:
        duplicate, relay_seq, ingest_result, original = await asyncio.to_thread(
            store.record_and_ingest, pipeline, payload, client_ip=client_ip
        )
        log_seq = relay_seq
        if ingest_result is not None:
            log_seq = ingest_result.seq
            if ingest_result.duplicate:
                duplicate = True
            else:
                background_tasks.add_task(pipeline.process_ingest_side_effects, ingest_result, original)
        elif duplicate:
            existing = await asyncio.to_thread(pipeline.store.find_inbound_message, payload)
            if existing is not None:
                log_seq = existing["seq"]
                log_debug(
                    "filter", "filter.duplicate", f"检测到重复消息并跳过处理（seq={log_seq}）",
                    flow_stage="入站 → 重复消息去重", seq=log_seq,
                    batch_id=existing["batch_id"], case_id=existing["staff_case_id"],
                    detail={"category": existing["filter_category"], "reason": existing["filter_reason"],
                            "reader_hash": mask_reader_id(existing["reader_id"])},
                    store=support_store_ref,
                )

    wx_headers = payload.get("wx_headers")
    wx_source = ""
    if isinstance(wx_headers, dict) and isinstance(wx_headers.get("x-wx-source"), str):
        wx_source = _safe_token(wx_headers["x-wx-source"])
    transport = payload.get("transport") if isinstance(payload.get("transport"), str) else "unknown"
    from_user = payload.get("from_user") if isinstance(payload.get("from_user"), str) else ""
    content_raw = payload.get("content") if isinstance(payload.get("content"), str) else ""
    event_raw = payload.get("event") if isinstance(payload.get("event"), str) else ""
    raw_msg_id = payload.get("msg_id")
    has_msg_id = bool(isinstance(raw_msg_id, str) and raw_msg_id.strip()) or (type(raw_msg_id) is int)
    wx_header_keys = sorted(str(k) for k in wx_headers.keys()) if isinstance(wx_headers, dict) else []
    safe_msg_type = _safe_token(msg_type) or "unknown"
    safe_transport = _safe_token(transport) or "unknown"

    log_info(
        "relay",
        "wechat.inbound",
        f"接收微信回调（seq={log_seq}，type={safe_msg_type}，duplicate={str(duplicate).lower()}）",
        flow_stage="微信云托管 → 入站接收",
        seq=log_seq,
        detail={
            "msg_type": safe_msg_type,
            "transport": safe_transport,
            "duplicate": duplicate,
            "relay_seq": relay_seq,
            "wx_source": wx_source or "-",
            "reader_hash": mask_reader_id(from_user),
            "text_len": len(content_raw),
        },
        store=support_store_ref,
        also_stdlib=False,
    )
    log_debug(
        "relay",
        "wechat.inbound.detail",
        f"微信回调元信息详情（seq={log_seq}）",
        seq=log_seq,
        detail={
            "relay_seq": relay_seq,
            "event": _safe_token(event_raw),
            "has_msg_id": has_msg_id,
            "wx_header_keys": wx_header_keys,
            "client_ip": client_ip,
        },
        store=support_store_ref,
    )
    _LOGGER.info(
        "Relay event accepted: seq=%d relay_seq=%d msg_type=%s transport=%s duplicate=%s wx_source=%s",
        log_seq,
        relay_seq,
        safe_msg_type,
        safe_transport,
        str(duplicate).lower(),
        wx_source or "-",
        extra={"_runtime_log_recorded": True},
    )

    if not duplicate and msg_type == "text" and _DIRECT_ECHO_TEXT and from_user:
        background_tasks.add_task(_run_direct_echo, log_seq, from_user, _DIRECT_ECHO_TEXT)

    response_payload: dict[str, Any] = {
        "ok": True,
        "accepted": True,
        "duplicate": duplicate,
        "seq": relay_seq,
    }
    if not duplicate and msg_type == "text" and _CLOUD_ECHO_TEXT:
        response_payload["cloud_test_reply"] = _CLOUD_ECHO_TEXT
    return JSONResponse(response_payload, headers=_HEADERS)


@app.get("/relay/events", response_class=JSONResponse)
async def list_forwarded_events(
    request: Request,
    limit: int = Query(default=20, ge=1, le=100),
) -> JSONResponse:
    _verify_bearer_token(request, scope="admin")
    store = _get_store(request.app)
    events = await asyncio.to_thread(store.recent_events, limit=limit)
    return JSONResponse({"count": len(events), "events": events}, headers=_HEADERS)


@app.post("/relay/send-test", response_class=JSONResponse)
async def send_test_reply(request: Request) -> JSONResponse:
    _verify_bearer_token(request, scope="admin")
    payload = await _read_json_object(request)

    text = payload.get("text")
    if not isinstance(text, str) or not text.strip():
        raise HTTPException(422, "text must be a non-empty string")
    if len(text) > MAX_TEST_REPLY_CHARS:
        raise HTTPException(413, "text is too long")

    seq = payload.get("seq")
    to_user = payload.get("to_user")
    resolved_seq: int | None = None
    if seq is not None:
        if type(seq) is not int or seq < 1:
            raise HTTPException(422, "seq must be a positive integer")
        event = await asyncio.to_thread(_get_store(request.app).get_event, seq)
        if event is None:
            raise HTTPException(404, "event not found")
        target_user = event.get("from_user")
        if not isinstance(target_user, str) or not target_user:
            raise HTTPException(422, "event does not contain from_user")
        resolved_seq = seq
    elif isinstance(to_user, str) and to_user.strip():
        target_user = to_user.strip()
        if len(target_user) > MAX_USER_ID_CHARS:
            raise HTTPException(422, f"to_user must be at most {MAX_USER_ID_CHARS} characters")
    else:
        raise HTTPException(422, "either seq or to_user is required")

    pipeline = _get_support_pipeline(request.app)
    support_store_ref = pipeline.store if pipeline is not None else None
    try:
        result = await asyncio.to_thread(_DIRECT_CLIENT.send_text, target_user, text)
    except WeChatCredentialsMissingError:
        log_error(
            "outbound",
            "send_test.credentials_missing",
            "测试发送失败：微信直连凭据未配置",
            flow_stage="测试发送 → 凭据缺失",
            seq=resolved_seq,
            detail={"reader_hash": mask_reader_id(target_user), "text_len": len(text)},
            store=support_store_ref,
            also_stdlib=False,
        )
        raise HTTPException(503, "WeChat API credentials are not configured") from None
    except WeChatTransportError as exc:
        reason = str(exc) or "transport_error"
        log_error(
            "outbound",
            "send_test.transport_error",
            f"测试发送传输异常：{reason}",
            flow_stage="测试发送 → 传输异常",
            seq=resolved_seq,
            detail={"reason": reason, "reader_hash": mask_reader_id(target_user), "text_len": len(text)},
            store=support_store_ref,
            also_stdlib=False,
        )
        _LOGGER.warning(
            "Relay send-test transport error: seq=%s reason=%s",
            resolved_seq if resolved_seq is not None else "-",
            reason,
            extra={"_runtime_log_recorded": True},
        )
        raise HTTPException(502, {"code": "wechat_api_transport_error", "reason": str(exc)}) from None

    if result["ok"]:
        log_info(
            "outbound",
            "send_test.sent",
            "手动测试发送微信消息成功",
            flow_stage="测试发送 → 微信出站成功",
            seq=resolved_seq,
            duration_ms=result["duration_ms"],
            detail={
                "ok": True,
                "errcode": result["errcode"],
                "mode": result.get("mode", "direct_https"),
                "reader_hash": mask_reader_id(target_user),
                "text_len": len(text),
            },
            store=support_store_ref,
            also_stdlib=False,
        )
    else:
        log_warning(
            "outbound",
            "send_test.rejected",
            f"手动测试发送被微信接口拒收（errcode={result['errcode']}）",
            flow_stage="测试发送 → 接口拒收",
            seq=resolved_seq,
            duration_ms=result["duration_ms"],
            detail={
                "ok": False,
                "errcode": result["errcode"],
                "reason": wechat_delivery_reason(ok=False, errcode=result["errcode"]),
                "mode": result.get("mode", "direct_https"),
                "reader_hash": mask_reader_id(target_user),
                "text_len": len(text),
            },
            store=support_store_ref,
            also_stdlib=False,
        )
    _LOGGER.info(
        "Relay send-test finished: seq=%s ok=%s errcode=%d duration_ms=%d",
        resolved_seq if resolved_seq is not None else "-",
        str(result["ok"]).lower(),
        result["errcode"],
        result["duration_ms"],
        extra={"_runtime_log_recorded": True},
    )
    return JSONResponse({"seq": resolved_seq, **result}, headers=_HEADERS)


@app.get("/relay/support/overview", response_class=JSONResponse)
async def support_overview(request: Request) -> JSONResponse:
    pipeline = _require_authed_pipeline(request)
    responder = getattr(request.app.state, "support_responder", None)
    active_readers, metrics = await asyncio.to_thread(
        lambda: (
            pipeline.store.active_static_readers(pipeline.auto_reply_allowlist) | pipeline.store.allowlist_reader_ids(),
            pipeline.store.overview_metrics(),
        )
    )
    return JSONResponse(
        {
            "auto_reply_enabled": pipeline.auto_reply_enabled,
            "auto_reply_shadow_level": pipeline.auto_reply_shadow_level,
            "auto_reply_allowlist_count": len(active_readers),
            "gray_enroll_enabled": bool(pipeline.gray_enroll_keyword),
            "preset_count": len(responder.preset_catalog.presets) if responder is not None else 0,
            "decision_router_ready": bool(responder is not None and responder.has_decision_router),
            "tier2_ready": bool(responder is not None and responder.knowledge_responder is not None),
            **metrics,
        },
        headers=_HEADERS,
    )


@app.get("/relay/support/allowlist", response_class=JSONResponse)
async def list_support_allowlist(
    request: Request,
    limit: int = Query(default=200, ge=1, le=200),
) -> JSONResponse:
    pipeline = _require_authed_pipeline(request)
    entries = await asyncio.to_thread(pipeline.store.list_allowlist, limit=limit)
    return JSONResponse(
        {
            "static_count": len(await asyncio.to_thread(pipeline.store.active_static_readers, pipeline.auto_reply_allowlist)),
            "count": len(entries),
            "gray_enroll_enabled": bool(pipeline.gray_enroll_keyword),
            "entries": entries,
        },
        headers=_HEADERS,
    )


@app.post("/relay/support/allowlist/remove", response_class=JSONResponse)
async def remove_support_allowlist(request: Request) -> JSONResponse:
    pipeline = _require_authed_pipeline(request)
    payload = await _read_json_object(request)
    reader_id = payload.get("reader_id")
    if not isinstance(reader_id, str) or not reader_id.strip():
        raise HTTPException(422, "reader_id must be a non-empty string")
    raw_account = payload.get("account_id")
    account_id = raw_account.strip() if isinstance(raw_account, str) and raw_account.strip() else None
    removed = await asyncio.to_thread(
        pipeline.store.remove_allowlist, reader_id.strip(), account_id=account_id
    )
    return JSONResponse({"removed": removed}, headers=_HEADERS)


@app.post("/relay/support/allowlist/clear", response_class=JSONResponse)
async def clear_support_allowlist(request: Request) -> JSONResponse:
    pipeline = _require_authed_pipeline(request)
    removed = await asyncio.to_thread(pipeline.store.clear_allowlist)
    return JSONResponse({"removed": removed}, headers=_HEADERS)


@app.get("/relay/support/events", response_class=JSONResponse)
async def list_support_events(
    request: Request,
    limit: int = Query(default=20, ge=1, le=200),
    category: str | None = Query(default=None),
) -> JSONResponse:
    pipeline = _require_authed_pipeline(request)
    events = await asyncio.to_thread(pipeline.store.list_events, limit=limit, category=category)
    return JSONResponse({"count": len(events), "events": events}, headers=_HEADERS)


@app.get("/relay/support/batches", response_class=JSONResponse)
async def list_support_batches(
    request: Request,
    limit: int = Query(default=20, ge=1, le=200),
    status: str | None = Query(default=None),
) -> JSONResponse:
    pipeline = _require_authed_pipeline(request)
    batches = await asyncio.to_thread(pipeline.store.list_batches, limit=limit, status=status)
    return JSONResponse({"count": len(batches), "batches": batches}, headers=_HEADERS)


@app.get("/relay/support/feedbacks", response_class=JSONResponse)
async def list_support_feedbacks(
    request: Request,
    limit: int = Query(default=20, ge=1, le=200),
) -> JSONResponse:
    pipeline = _require_authed_pipeline(request)
    feedbacks = await asyncio.to_thread(pipeline.store.list_feedbacks, limit=limit)
    return JSONResponse({"count": len(feedbacks), "feedbacks": feedbacks}, headers=_HEADERS)


@app.get("/relay/support/cases", response_class=JSONResponse)
async def list_support_cases(
    request: Request,
    limit: int = Query(default=20, ge=1, le=200),
    status: str | None = Query(default=None),
    cursor: str | None = Query(default=None, max_length=80),
) -> JSONResponse:
    """Pass `next_cursor` as `cursor` with the same status filter until it is null."""
    pipeline = _require_authed_pipeline(request)
    before = None
    if cursor is not None:
        try:
            timestamp, raw_case_id = cursor.split(":")
            updated_at, case_id = float(timestamp), int(raw_case_id)
            if not math.isfinite(updated_at) or not 1 <= case_id <= 2**63 - 1:
                raise ValueError
        except ValueError:
            raise HTTPException(422, "invalid staff case cursor") from None
        before = (updated_at, case_id)
    cases, has_more = await asyncio.to_thread(
        pipeline.store.list_staff_cases, limit=limit, status=status, before=before, with_has_more=True
    )
    next_cursor = None
    if has_more:
        last = cases[-1]
        next_cursor = f"{last['updated_at_epoch']}:{last['case_id']}"
    return JSONResponse({"count": len(cases), "cases": cases, "next_cursor": next_cursor}, headers=_HEADERS)


@app.post("/relay/support/cases", response_class=JSONResponse)
async def create_support_case(request: Request) -> JSONResponse:
    pipeline = _require_authed_pipeline(request)
    payload = await _read_json_object(request)
    reader_id = payload.get("reader_id")
    summary = payload.get("summary")
    account_id = payload.get("account_id") if isinstance(payload.get("account_id"), str) else "default"
    if not isinstance(reader_id, str) or not reader_id.strip():
        raise HTTPException(422, "reader_id must be a non-empty string")
    if not isinstance(summary, str) or not summary.strip():
        raise HTTPException(422, "summary must be a non-empty string")
    cleaned_reader_id = reader_id.strip()
    cleaned_summary = summary.strip()
    if len(cleaned_reader_id) > MAX_USER_ID_CHARS:
        raise HTTPException(422, f"reader_id must be at most {MAX_USER_ID_CHARS} characters")
    if len(cleaned_summary) > MAX_CASE_SUMMARY_CHARS:
        raise HTTPException(422, f"summary must be at most {MAX_CASE_SUMMARY_CHARS} characters")
    latest_message = (
        payload.get("latest_message").strip()
        if isinstance(payload.get("latest_message"), str)
        else ""
    )
    if len(latest_message) > MAX_CASE_MESSAGE_CHARS:
        raise HTTPException(
            422, f"latest_message must be at most {MAX_CASE_MESSAGE_CHARS} characters"
        )
    cleaned_account_id = account_id.strip() or "default"
    if len(cleaned_account_id) > MAX_USER_ID_CHARS:
        raise HTTPException(422, f"account_id must be at most {MAX_USER_ID_CHARS} characters")
    created = await asyncio.to_thread(
        pipeline.store.create_staff_case,
        account_id=cleaned_account_id,
        reader_id=cleaned_reader_id,
        summary=cleaned_summary,
        latest_message=latest_message,
    )
    return JSONResponse({"case": created.to_dict()}, headers=_HEADERS)


@app.post("/relay/support/cases/{case_id}/close", response_class=JSONResponse)
async def close_support_case(request: Request, case_id: int) -> JSONResponse:
    pipeline = _require_authed_pipeline(request)
    if case_id < 1 or case_id > (2**63 - 1):
        raise HTTPException(404, "staff case not found")
    payload = await _read_json_object(request, allow_empty=True)
    resolution_note = payload.get("resolution_note") if isinstance(payload.get("resolution_note"), str) else ""
    closed = await asyncio.to_thread(
        pipeline.store.close_staff_case, case_id, resolution_note=resolution_note
    )
    if closed is None:
        raise HTTPException(404, "staff case not found")
    return JSONResponse({"case": closed.to_dict()}, headers=_HEADERS)


@app.get("/relay/support/replies", response_class=JSONResponse)
async def list_support_replies(
    request: Request,
    limit: int = Query(default=20, ge=1, le=200),
) -> JSONResponse:
    pipeline = _require_authed_pipeline(request)
    replies = await asyncio.to_thread(pipeline.store.list_outbound_replies, limit=limit)
    return JSONResponse({"count": len(replies), "replies": replies}, headers=_HEADERS)


@app.post("/relay/support/flush-due", response_class=JSONResponse)
async def flush_due_support_batches(request: Request) -> JSONResponse:
    pipeline = _require_authed_pipeline(request)
    outcomes = await pipeline.flush_due_now()
    return JSONResponse(
        {
            "flushed_count": len(outcomes),
            "outcomes": [item.to_dict() for item in outcomes],
        },
        headers=_HEADERS,
    )


@app.post("/relay/support/purge-expired", response_class=JSONResponse)
async def purge_expired_support_events(request: Request) -> JSONResponse:
    pipeline = _require_authed_pipeline(request)
    deleted = await pipeline.purge_expired_now()
    if getattr(pipeline, "on_purge", None) is None:
        purged_relay = await asyncio.to_thread(
            _get_store(request.app).purge_expired, now_epoch=pipeline.store.now(),
        )
        if purged_relay > 0:
            _LOGGER.info("Relay event log compacted: purged_events=%d", purged_relay)
    return JSONResponse(
        {"ok": True, "purged_events": deleted},
        headers=_HEADERS,
    )


@app.get("/relay/support/triage-runs", response_class=JSONResponse)
async def list_support_triage_runs(
    request: Request,
    limit: int = Query(default=20, ge=1, le=200),
) -> JSONResponse:
    pipeline = _require_authed_pipeline(request)
    runs = await asyncio.to_thread(pipeline.store.list_triage_runs, limit=limit)
    return JSONResponse({"count": len(runs), "runs": runs}, headers=_HEADERS)


@app.get("/relay/articles", response_class=JSONResponse)
async def list_archived_articles(
    request: Request,
    limit: int = Query(default=50, ge=1, le=500),
    include_empty: bool = Query(default=True),
) -> JSONResponse:
    _verify_bearer_token(request, scope="admin")
    store = _get_article_store(request.app)
    try:
        result = await asyncio.to_thread(
            store.list_articles,
            limit=limit,
            include_empty=include_empty,
        )
    except ArticleArchiveError:
        _LOGGER.warning("Relay articles list failed: reason=article_manifest_corrupt")
        raise HTTPException(503, "article manifest corrupt", headers=_HEADERS) from None
    return JSONResponse(result, headers=_HEADERS)


@app.get("/relay/support/presets", response_class=JSONResponse)
async def list_support_presets(request: Request) -> JSONResponse:
    _require_authed_pipeline(request)
    responder = getattr(request.app.state, "support_responder", None)
    presets = (
        [
            {
                "preset_id": item.preset_id,
                "title": item.title,
                "aliases": list(item.aliases),
                "applicability": item.applicability,
            }
            for item in responder.preset_catalog.presets
        ]
        if responder is not None
        else []
    )
    return JSONResponse({"count": len(presets), "presets": presets}, headers=_HEADERS)
