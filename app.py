"""WeChat callback with citation-grounded LlamaIndex replies."""

import asyncio
import hashlib
import heapq
import hmac
import json
import logging
import math
import os
import re
import sqlite3
import threading
import time
import xml.etree.ElementTree as ET
from collections import OrderedDict, deque
from collections.abc import Callable
from contextlib import asynccontextmanager, closing, contextmanager, suppress
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import partial
from ipaddress import IPv6Address, ip_address
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, Request as URLRequest, build_opener, urlopen

from defusedxml import ElementTree as SafeET
from defusedxml.common import DefusedXmlException
from fastapi import BackgroundTasks, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse


def _env_flag(name: str, default: bool) -> bool:
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _env_float(name: str, default: float, *, min_value: float, max_value: float) -> float:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        parsed = float(raw.strip())
    except ValueError as exc:
        raise RuntimeError(f"{name} must be a number") from exc
    if not math.isfinite(parsed):
        raise RuntimeError(f"{name} must be a finite number")
    if parsed < min_value or parsed > max_value:
        return max(min_value, min(max_value, parsed))
    return parsed


def _env_int(name: str, default: int, *, min_value: int, max_value: int) -> int:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        parsed = int(raw.strip())
    except ValueError as exc:
        raise RuntimeError(f"{name} must be an integer") from exc
    if parsed < min_value or parsed > max_value:
        return max(min_value, min(max_value, parsed))
    return parsed


def _is_loopback_ip(host: str) -> bool:
    try:
        address = ip_address(host)
    except ValueError:
        return False
    if isinstance(address, IPv6Address) and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    return address.is_loopback


def _is_loopback_authority(authority: str) -> bool:
    match = re.fullmatch(
        r"(localhost\.?|[0-9.]+|\[[0-9a-f:.]*:[0-9a-f:.]*\])(?::([0-9]{1,5}))?",
        authority,
        re.IGNORECASE,
    )
    if match is None or (match[2] is not None and int(match[2]) > 65535):
        return False
    host = match[1]
    return host.lower().rstrip(".") == "localhost" or _is_loopback_ip(host.strip("[]"))


def _validate_forward_url(url: str, *, env_name: str = "WECHAT_FORWARD_URL") -> str:
    cleaned = url.strip()
    if not cleaned:
        return ""
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in cleaned):
        raise RuntimeError(f"{env_name} must be a valid http or https URL without credentials")
    try:
        parsed = urlsplit(cleaned)
        _ = parsed.port
    except ValueError:
        raise RuntimeError(
            f"{env_name} must be a valid http or https URL without credentials"
        ) from None
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.netloc
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or "@" in parsed.netloc
    ):
        raise RuntimeError(f"{env_name} must be a valid http or https URL without credentials")
    if parsed.scheme == "http" and not _is_loopback_authority(parsed.netloc):
        raise RuntimeError(f"{env_name} must use HTTPS unless the destination is loopback")
    return cleaned


class _NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


# Keep credentials on the configured origin and transport.
_forward_urlopen = build_opener(_NoRedirects()).open


def _resolve_runtime_modes(forward_url: str, token: str) -> tuple[bool, bool, bool]:
    """Derive relay-only defaults when forwarding to an external backend."""
    relay_only = bool(forward_url)
    cloud_push = not token and _env_flag("WECHAT_CLOUD_PUSH_ENABLED", False)
    auto_reply = _env_flag("WECHAT_AUTO_REPLY_ENABLED", not relay_only)
    dashboard = _env_flag("DASHBOARD_ENABLED", not relay_only)
    return cloud_push, auto_reply, dashboard


_TOKEN = os.environ.get("WECHAT_TOKEN", "")
_APP_ID = os.environ.get("WECHAT_APP_ID", "")
_APP_SECRET = os.environ.get("WECHAT_APP_SECRET", "")
_FORWARD_URL = _validate_forward_url(
    os.environ.get("WECHAT_FORWARD_URL", ""), env_name="WECHAT_FORWARD_URL"
)
_FORWARD_TOKEN = os.environ.get("WECHAT_FORWARD_TOKEN", "")
_FORWARD_TIMEOUT_SECONDS = _env_float(
    "WECHAT_FORWARD_TIMEOUT_SECONDS", 3.0, min_value=0.2, max_value=4.5
)
_FORWARD_FAIL_OPEN = _env_flag("WECHAT_FORWARD_FAIL_OPEN", False)
_FORWARD_ALLOW_TEST_REPLY = _env_flag("WECHAT_FORWARD_ALLOW_TEST_REPLY", False)
_CLOUD_PUSH_ENABLED, _AUTO_REPLY_ENABLED, _DASHBOARD_ENABLED = _resolve_runtime_modes(
    _FORWARD_URL, _TOKEN
)
_LOCAL_REPLY_STATE_DIR = os.environ.get("WECHAT_LOCAL_REPLY_STATE_DIR", "").strip()
_CLOUD_EXPECTED_SOURCE = os.environ.get("WECHAT_CLOUD_EXPECTED_SOURCE", "").strip()
_CLOUD_EXPECTED_ENV = os.environ.get("WECHAT_CLOUD_EXPECTED_ENV", "").strip()
_CLOUD_EXPECTED_APPID = os.environ.get("WECHAT_CLOUD_EXPECTED_APPID", "").strip()
_WECHAT_OPEN_API_ENABLED = _env_flag("WECHAT_OPEN_API_ENABLED", False)
_ARTICLE_SYNC_TOKEN = os.environ.get("WECHAT_ARTICLE_SYNC_TOKEN", "").strip()
_ARTICLE_INGEST_TOKEN = os.environ.get("WECHAT_ARTICLE_INGEST_TOKEN", "").strip()
_ARTICLE_INGEST_URL = _validate_forward_url(
    os.environ.get("WECHAT_ARTICLE_INGEST_URL", ""), env_name="WECHAT_ARTICLE_INGEST_URL"
)
_ARTICLE_SYNC_TIMEOUT_SECONDS = _env_float(
    "WECHAT_ARTICLE_SYNC_TIMEOUT_SECONDS", 30.0, min_value=1.0, max_value=120.0
)
_ARTICLE_API_TIMEOUT_SECONDS = _env_float(
    "WECHAT_ARTICLE_API_TIMEOUT_SECONDS", 15.0, min_value=1.0, max_value=60.0
)
# The relay and its Nginx route both cap article ingest bodies at 8 MiB.
_MAX_ARTICLE_INGEST_BODY_BYTES = 8 * 1024 * 1024
_RAG_DEBUG_TOKEN = os.environ.get("RAG_DEBUG_TOKEN", "")
_SIGNATURE_MAX_AGE_SECONDS = _env_int(
    "WECHAT_SIGNATURE_MAX_AGE_SECONDS", 300, min_value=0, max_value=86400
)
if not _TOKEN and not _CLOUD_PUSH_ENABLED:
    raise RuntimeError("WECHAT_TOKEN must be set unless Cloud Hosting push mode is enabled")

MAX_BODY_BYTES = 256 * 1024
MAX_DEBUG_BODY_BYTES = 64 * 1024
MAX_SYNC_BODY_BYTES = 64 * 1024
MAX_UPSTREAM_JSON_BYTES = 1 * 1024 * 1024
MAX_UPSTREAM_RESPONSE_BYTES = 16 * 1024 * 1024
_HEADERS = {"Cache-Control": "no-store"}
_DASHBOARD_HEADERS = {
    **_HEADERS,
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
}
_LOGGER = logging.getLogger("uvicorn.error")
_HTTP_TIMEOUT_SECONDS = 5

@asynccontextmanager
async def _lifespan(application: FastAPI):
    application.state.rag_responder = None
    application.state.local_reply_queue = None
    header_checks = sum(
        1
        for item in (_CLOUD_EXPECTED_SOURCE, _CLOUD_EXPECTED_ENV, _CLOUD_EXPECTED_APPID)
        if item
    )
    if _CLOUD_PUSH_ENABLED and header_checks == 0:
        _LOGGER.warning(
            "WeChat cloud push mode is enabled with all WECHAT_CLOUD_EXPECTED_* unset; "
            "restrict unsigned callbacks to trusted gateway traffic only"
        )
    if _FORWARD_URL:
        _LOGGER.info(
            "WeChat callback forwarder enabled: timeout_s=%.2f fail_open=%s has_token=%s allow_test_reply=%s cloud_header_checks=%d",
            _FORWARD_TIMEOUT_SECONDS,
            str(_FORWARD_FAIL_OPEN).lower(),
            str(bool(_FORWARD_TOKEN)).lower(),
            str(_FORWARD_ALLOW_TEST_REPLY).lower(),
            header_checks,
        )
    if _AUTO_REPLY_ENABLED:
        try:
            from rag_poc.cli import RagResponder

            application.state.rag_responder = RagResponder()
        except Exception as exc:
            code, _, error_type = _rag_failure_details(exc, "rag_initialization_failed")
            _LOGGER.error(
                "RAG startup failed: code=%s error_type=%s; text callbacks unavailable",
                code,
                error_type,
            )
        else:
            _LOGGER.info("RAG startup initialized")
    else:
        _LOGGER.info("RAG startup disabled")

    local_reply_worker = None
    if (
        _LOCAL_REPLY_STATE_DIR
        and not _FORWARD_URL
        and not _CLOUD_PUSH_ENABLED
        and application.state.rag_responder is not None
    ):
        queue = _LocalReplyQueue(Path(_LOCAL_REPLY_STATE_DIR) / "local-replies.sqlite3", asyncio.Event())
        await asyncio.to_thread(_initialize_local_reply_db, queue.database)
        application.state.local_reply_queue = queue
        local_reply_worker = asyncio.create_task(
            _resume_local_replies(queue, application.state.rag_responder)
        )
    try:
        yield
    finally:
        if local_reply_worker is not None:
            application.state.local_reply_queue = None
            local_reply_worker.cancel()
            with suppress(asyncio.CancelledError):
                await local_reply_worker


app = FastAPI(
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
    redirect_slashes=False,
    lifespan=_lifespan,
)


MAX_MESSAGES = 100
MAX_CUSTOMER_MESSAGE_BYTES = 1800
_RAG_ERROR_REPLY = "抱歉，我暂时无法处理这个问题，请稍后再试。"
MAX_RAG_DEBUG_QUESTION_CHARS = 2000
_ACCESS_TOKEN_REFRESH_MARGIN_SECONDS = 60
_ACCESS_TOKEN_LOCK = threading.Lock()
_ACCESS_TOKEN: str | None = None
_ACCESS_TOKEN_EXPIRES_AT = 0.0
_MESSAGE_LOCK = threading.Lock()
_ARTICLE_SYNC_LOCK = threading.Lock()


def _rag_failure_details(exc: Exception, fallback_code: str) -> tuple[str, str, str]:
    code = getattr(exc, "code", None)
    message = getattr(exc, "public_message", None)
    cause_type = getattr(exc, "cause_type", None)
    if isinstance(code, str) and isinstance(message, str):
        return code, message, cause_type or type(exc).__name__
    return fallback_code, "RAG 查询遇到未分类错误。", type(exc).__name__


# Self-contained UTF-8 bounding helper (app.py runs standalone inside the Cloud Hosting image).
def _truncate_utf8(text: str, byte_limit: int) -> str:
    if byte_limit <= 0:
        return ""
    if len(text.encode("utf-8")) <= byte_limit:
        return text
    ellipsis = "…"
    ellipsis_bytes = len(ellipsis.encode("utf-8"))
    use_ellipsis = byte_limit >= ellipsis_bytes
    remaining = byte_limit - ellipsis_bytes if use_ellipsis else byte_limit
    prefix = []
    for character in text:
        size = len(character.encode("utf-8"))
        if size > remaining:
            break
        prefix.append(character)
        remaining -= size
    return "".join(prefix) + (ellipsis if use_ellipsis else "")


def _limit_customer_message(text: str) -> str:
    if len(text.encode("utf-8")) <= MAX_CUSTOMER_MESSAGE_BYTES:
        return text
    marker = "\n\n可核对来源：\n"
    if marker not in text:
        return _truncate_utf8(text, MAX_CUSTOMER_MESSAGE_BYTES)
    answer, reference_text = text.split(marker, 1)
    references = reference_text.splitlines()
    footer_budget = MAX_CUSTOMER_MESSAGE_BYTES // 2
    refs_budget = max(0, footer_budget - len(marker.encode("utf-8")))
    per_reference = max(32, refs_budget // max(1, len(references)))
    shortened = []
    for reference in references:
        if len(reference.encode("utf-8")) <= per_reference:
            shortened.append(reference)
            continue
        label, separator, excerpt = reference.partition(" — ")
        if not separator:
            shortened.append(_truncate_utf8(reference, per_reference))
            continue
        citation = re.match(r"\[\d+\]", label)
        citation_prefix = citation.group(0) if citation else ""
        safe_label = _truncate_utf8(label, per_reference)
        if citation_prefix and not safe_label.startswith(citation_prefix):
            safe_label = _truncate_utf8(citation_prefix, per_reference)
            shortened.append(safe_label)
            continue
        excerpt_budget = per_reference - len((safe_label + separator).encode("utf-8"))
        if excerpt_budget >= 6 and excerpt:
            shortened.append(safe_label + separator + _truncate_utf8(excerpt, excerpt_budget))
        else:
            shortened.append(safe_label)
    footer = marker + "\n".join(shortened)
    if len(footer.encode("utf-8")) > footer_budget:
        footer = _truncate_utf8(footer, footer_budget)
    answer_budget = max(
        0,
        MAX_CUSTOMER_MESSAGE_BYTES - len(footer.encode("utf-8")),
    )
    return _truncate_utf8(
        _truncate_utf8(answer, answer_budget) + footer, MAX_CUSTOMER_MESSAGE_BYTES
    )


@dataclass
class _RecentMessage:
    record_id: int
    timestamp: str
    text: str
    reply: str
    reply_status: str
    message_id: str | None


_MESSAGES: deque[_RecentMessage] = deque(maxlen=MAX_MESSAGES)
_MESSAGE_IDS: set[str] = set()
_NEXT_RECORD_ID = 0


def _store_message(text: str, message_id: str | None) -> int | None:
    global _NEXT_RECORD_ID
    with _MESSAGE_LOCK:
        if message_id and message_id in _MESSAGE_IDS:
            return None
        if len(_MESSAGES) == MAX_MESSAGES:
            evicted = _MESSAGES[0]
            if evicted.message_id:
                _MESSAGE_IDS.discard(evicted.message_id)
        _NEXT_RECORD_ID += 1
        record = _RecentMessage(
            record_id=_NEXT_RECORD_ID,
            timestamp=datetime.now(timezone.utc).isoformat(timespec="seconds"),
            text=text,
            reply="",
            reply_status="pending",
            message_id=message_id or None,
        )
        _MESSAGES.append(record)
        if record.message_id:
            _MESSAGE_IDS.add(record.message_id)
        return record.record_id


def _set_message_result(record_id: int, reply: str, status: str) -> None:
    with _MESSAGE_LOCK:
        for record in _MESSAGES:
            if record.record_id == record_id:
                record.reply = reply
                record.reply_status = status
                return

def _recent_messages() -> list[dict[str, str]]:
    with _MESSAGE_LOCK:
        return [
            {
                "timestamp": item.timestamp,
                "text": item.text,
                "reply": item.reply,
                "reply_status": item.reply_status,
            }
            for item in reversed(_MESSAGES)
        ]


def _read_bounded_response(response, max_bytes: int) -> bytes:
    raw = response.read(max_bytes + 1)
    if len(raw) > max_bytes:
        raise ValueError(f"upstream response exceeded {max_bytes} bytes")
    return raw


def _request_json(
    url: str,
    payload: dict[str, object] | None = None,
    *,
    timeout: float = _HTTP_TIMEOUT_SECONDS,
    max_bytes: int | None = None,
) -> dict[str, object]:
    headers = {"Accept": "application/json"}
    data = None
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    if max_bytes is None:
        parsed_path = urlsplit(url).path
        if parsed_path.startswith(("/cgi-bin/freepublish/", "/cgi-bin/material/")):
            max_bytes = MAX_UPSTREAM_RESPONSE_BYTES
        else:
            max_bytes = MAX_UPSTREAM_JSON_BYTES
    request = URLRequest(url, data=data, headers=headers)
    with urlopen(request, timeout=timeout) as response:
        raw = _read_bounded_response(response, max_bytes)
        result = json.loads(raw.decode("utf-8"))
    if not isinstance(result, dict):
        raise ValueError("WeChat API returned a non-object response")
    return result


_RETRYABLE_TOKEN_ERRCODES = frozenset({40001, 40014, 42001})


class _WeChatCredentialsError(ValueError):
    """Raised when WeChat API credentials are missing."""


def _invalidate_access_token_if_matches(failed_token: str) -> None:
    global _ACCESS_TOKEN, _ACCESS_TOKEN_EXPIRES_AT
    with _ACCESS_TOKEN_LOCK:
        if _ACCESS_TOKEN == failed_token:
            _ACCESS_TOKEN = None
            _ACCESS_TOKEN_EXPIRES_AT = 0.0


def _get_access_token() -> str:
    global _ACCESS_TOKEN, _ACCESS_TOKEN_EXPIRES_AT
    with _ACCESS_TOKEN_LOCK:
        if _ACCESS_TOKEN and time.monotonic() < _ACCESS_TOKEN_EXPIRES_AT:
            return _ACCESS_TOKEN
        if not _APP_ID or not _APP_SECRET:
            raise _WeChatCredentialsError("WeChat API credentials are unavailable")
        query = urlencode({
            "grant_type": "client_credential",
            "appid": _APP_ID,
            "secret": _APP_SECRET,
        })
        result = _request_json(f"https://api.weixin.qq.com/cgi-bin/token?{query}")
        errcode = result.get("errcode", 0)
        if isinstance(errcode, bool) or errcode != 0:
            raise ValueError("WeChat access token request was rejected")
        token = result.get("access_token")
        expires_in = result.get("expires_in")
        if not isinstance(token, str) or not token or type(expires_in) is not int or expires_in <= 0:
            raise ValueError("WeChat access token response was incomplete")
        _ACCESS_TOKEN = token
        _ACCESS_TOKEN_EXPIRES_AT = time.monotonic() + max(
            expires_in - _ACCESS_TOKEN_REFRESH_MARGIN_SECONDS, 1
        )
        return token


def _safe_errmsg(value: object) -> str:
    if not isinstance(value, str):
        return ""
    cleaned = "".join(ch if (ch.isascii() and (ch.isalnum() or ch in " .,:;-_/()")) else " " for ch in value)
    return " ".join(cleaned.split())[:96]


def _resolve_open_api_mode(override: bool | None = None) -> bool:
    if override is not None:
        return override
    if _WECHAT_OPEN_API_ENABLED:
        return True
    if _CLOUD_PUSH_ENABLED and not (_APP_ID and _APP_SECRET):
        return True
    return False


def _send_customer_message(
    to_user: str, content: str, *, before_send: Callable[[], bool] | None = None
) -> bool | None:
    payload = {
        "touser": to_user,
        "msgtype": "text",
        "text": {"content": _limit_customer_message(content)},
    }
    use_open_api = _resolve_open_api_mode()
    mode = "cloud_open_api" if use_open_api else "access_token_api"
    request_started_at = time.monotonic()
    _LOGGER.info("WeChat customer message request started: mode=%s", mode)
    max_attempts = 1 if use_open_api else 2
    result: dict[str, object] = {}
    for attempt in range(max_attempts):
        access_token = ""
        send_started = False
        try:
            if use_open_api:
                url = "http://api.weixin.qq.com/cgi-bin/message/custom/send"
            else:
                access_token = _get_access_token()
                query = urlencode({"access_token": access_token})
                url = f"https://api.weixin.qq.com/cgi-bin/message/custom/send?{query}"
            if attempt == 0 and before_send is not None and not before_send():
                return False
            send_started = True
            result = _request_json(url, payload)
        except Exception as exc:
            _LOGGER.warning(
                "WeChat delayed reply failed: reason=api_request_error mode=%s error_type=%s duration_ms=%d",
                mode,
                type(exc).__name__,
                round((time.monotonic() - request_started_at) * 1000),
            )
            return None if send_started else False
        errcode = result.get("errcode")
        if (
            not use_open_api
            and type(errcode) is int
            and errcode in _RETRYABLE_TOKEN_ERRCODES
            and attempt == 0
        ):
            _invalidate_access_token_if_matches(access_token)
            continue
        break
    errcode = result.get("errcode")
    if type(errcode) is not int or errcode != 0:
        duration_ms = round((time.monotonic() - request_started_at) * 1000)
        if type(errcode) is int:
            errmsg = _safe_errmsg(result.get("errmsg"))
            _LOGGER.warning(
                "WeChat delayed reply failed: mode=%s errcode=%d errmsg=%s duration_ms=%d",
                mode,
                errcode,
                errmsg or "-",
                duration_ms,
            )
            return False
        _LOGGER.warning(
            "WeChat delayed reply failed: reason=invalid_errcode mode=%s duration_ms=%d",
            mode,
            duration_ms,
        )
        return None
    _LOGGER.info(
        "WeChat customer message API accepted: errcode=0 mode=%s duration_ms=%d",
        mode,
        round((time.monotonic() - request_started_at) * 1000),
    )
    return True


async def _answer_then_send(
    responder,
    question: str,
    to_user: str,
    record_id: int,
    *,
    before_send: Callable[[], bool] | None = None,
) -> None:
    started_at = time.monotonic()
    _LOGGER.info("WeChat reply task started: record_id=%d", record_id)
    try:
        _LOGGER.info("RAG reply generation started: record_id=%d", record_id)
        try:
            reply = _limit_customer_message(
                await asyncio.to_thread(responder.answer, question)
            )
        except Exception as exc:
            code, _, error_type = _rag_failure_details(exc, "rag_query_unexpected_error")
            _LOGGER.warning(
                "RAG response unavailable: code=%s error_type=%s record_id=%d",
                code,
                error_type,
                record_id,
            )
            reply = _RAG_ERROR_REPLY
        else:
            _LOGGER.info(
                "RAG reply generation completed: record_id=%d duration_ms=%d",
                record_id,
                round((time.monotonic() - started_at) * 1000),
            )

        _LOGGER.info("WeChat reply send started: record_id=%d", record_id)
        send = _send_customer_message
        if before_send is not None:
            send = partial(send, before_send=before_send)
        try:
            sent = await asyncio.to_thread(send, to_user, reply)
        except Exception as exc:
            _LOGGER.warning(
                "WeChat reply failed: reason=worker_error error_type=%s record_id=%d",
                type(exc).__name__,
                record_id,
            )
            sent = False
        status = "unknown" if sent is None else "accepted" if sent else "failed"
        _set_message_result(record_id, reply, status)
        _LOGGER.info(
            "WeChat reply task finished: status=%s record_id=%d duration_ms=%d",
            status,
            record_id,
            round((time.monotonic() - started_at) * 1000),
        )
    except asyncio.CancelledError:
        _LOGGER.warning(
            "WeChat reply task cancelled: record_id=%d duration_ms=%d",
            record_id,
            round((time.monotonic() - started_at) * 1000),
        )
        raise



_DASHBOARD_HTML = """<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta name="referrer" content="no-referrer">
  <title>公众号 · 馆藏 RAG</title>
  <style>
    :root { color-scheme: light; font-family: system-ui, -apple-system, "Segoe UI", sans-serif; color: #17211b; background: #f3f6f3; }
    body { max-width: 760px; margin: 0 auto; padding: 32px 18px 56px; }
    header, .notice, article { border: 1px solid #dce5de; border-radius: 14px; background: #fff; }
    header { padding: 24px; }
    .eyebrow { margin: 0; color: #16804a; font-size: .8rem; font-weight: 700; letter-spacing: .12em; text-transform: uppercase; }
    h1 { margin: 8px 0; font-size: clamp(1.5rem, 5vw, 2rem); }
    header p:last-child { margin-bottom: 0; color: #58665d; }
    .notice { margin: 16px 0 24px; padding: 14px 16px; border-color: #ecd9a9; background: #fff9e9; color: #604b1b; line-height: 1.6; }
    .list-heading { display: flex; align-items: baseline; justify-content: space-between; gap: 12px; }
    h2 { font-size: 1.15rem; }
    #status { color: #64736a; font-size: .9rem; }
    #messages { display: grid; gap: 12px; }
    article { padding: 16px; overflow-wrap: anywhere; }
    time { color: #718078; font-size: .82rem; }
    .label { margin: 12px 0 4px; color: #56645b; font-size: .84rem; font-weight: 650; }
    .message-text, .reply-text { margin: 0; white-space: pre-wrap; line-height: 1.55; }
    .reply-status { margin: 0 0 8px; color: #56645b; font-size: .84rem; }
    .reply { margin-top: 14px; padding-top: 12px; border-top: 1px solid #e8eee9; }
    @media (max-width: 480px) { body { padding: 16px 12px 36px; } header { padding: 18px; } .list-heading { display: block; } }
  </style>
</head>
<body>
  <header>
    <p class="eyebrow">Official account · 馆藏 RAG</p>
    <h1>公众号智能问答</h1>
    <p>页面显示本地收到的文字、RAG 回答与馆藏来源；回调确认后，后台检索馆藏并调用配置的远程模型 API 生成回答，再尝试通过微信客服消息接口发送。</p>
</header>
  <section aria-labelledby="messages-title">
  <aside class="notice"><strong>远程 AI 处理：</strong>真实问题正文和命中的馆藏片段会发送到配置的模型 API；答案与拒答能力尚未系统评测。页面未做登录认证，仅供受信任的本机用户访问；不得将看板或 <code>/messages</code> 公开。最多保留最近 100 条，服务重启后清空。</aside>
    <div class="list-heading"><h2 id="messages-title">最近消息</h2><span id="status" role="status">正在连接本机服务…</span></div>
    <div id="messages" aria-live="polite"></div>
  </section>
  <script>
    const list = document.querySelector("#messages");
    const status = document.querySelector("#status");

    function render(messages) {
      if (messages.length === 0) {
        const empty = document.createElement("p");
        empty.className = "empty";
        empty.textContent = "尚未收到文字消息。发送消息后，本页面会自动更新。";
        list.replaceChildren(empty);
        return;
      }
      const cards = messages.map((message) => {
        const card = document.createElement("article");
        const time = document.createElement("time");
        time.dateTime = message.timestamp;
        time.textContent = new Date(message.timestamp).toLocaleString();
        const incomingLabel = document.createElement("p");
        incomingLabel.className = "label";
        incomingLabel.textContent = "收到的消息";
        const incomingText = document.createElement("p");
        incomingText.className = "message-text";
        incomingText.textContent = message.text;
        const replyBox = document.createElement("div");
        replyBox.className = "reply";
        const replyLabel = document.createElement("p");
        replyLabel.className = "label";
        replyLabel.textContent = "RAG 回答";
        const replyStatus = document.createElement("p");
        replyStatus.className = "reply-status";
        const replyStatusLabels = { pending: "正在检索并生成回答", accepted: "客服接口已接受", failed: "生成或发送失败", unknown: "送达状态未确认" };
        replyStatus.textContent = `发送状态：${replyStatusLabels[message.reply_status] || "未知"}`;
        const replyText = document.createElement("p");
        replyText.className = "reply-text";
        replyText.textContent = message.reply;
        replyBox.append(replyLabel, replyStatus, replyText);
        card.append(time, incomingLabel, incomingText, replyBox);
        return card;
      });
      list.replaceChildren(...cards);
    }

    async function refresh() {
      try {
        const response = await fetch("/messages", { cache: "no-store" });
        if (!response.ok) throw new Error("message list unavailable");
        render(await response.json());
        status.textContent = "每 2 秒自动更新";
      } catch {
        status.textContent = "暂时无法连接本机服务";
      }
    }

    refresh();
    window.setInterval(refresh, 2000);
  </script>
</body>
</html>"""

def _verify_cloud_headers(request: Request) -> None:
    checks = (
        ("x-wx-source", _CLOUD_EXPECTED_SOURCE),
        ("x-wx-env", _CLOUD_EXPECTED_ENV),
        ("x-wx-appid", _CLOUD_EXPECTED_APPID),
    )
    for header_name, expected in checks:
        if not expected:
            continue
        actual = request.headers.get(header_name, "")
        if not actual or not hmac.compare_digest(actual.encode("utf-8"), expected.encode("utf-8")):
            _LOGGER.warning(
                "WeChat cloud callback rejected: reason=header_mismatch header=%s",
                header_name,
            )
            raise HTTPException(403, "invalid cloud push source")


def _verify_signature(request: Request) -> None:
    if not _TOKEN:
        raise HTTPException(503, "signature verification is unavailable")
    fields = [request.query_params.getlist(key) for key in ("timestamp", "nonce", "signature")]
    if any(len(values) != 1 or not values[0] for values in fields):
        raise HTTPException(403, "invalid signature")
    timestamp, nonce, signature = (values[0] for values in fields)
    expected = hashlib.sha1("".join(sorted((_TOKEN, timestamp, nonce))).encode("utf-8")).hexdigest()
    if not hmac.compare_digest(expected.encode("ascii"), signature.encode("utf-8")):
        raise HTTPException(403, "invalid signature")
    if _SIGNATURE_MAX_AGE_SECONDS > 0:
        if not timestamp.isascii() or not timestamp.isdigit() or len(timestamp) > 15:
            raise HTTPException(403, "invalid signature timestamp")
        if abs(time.time() - int(timestamp)) > _SIGNATURE_MAX_AGE_SECONDS:
            raise HTTPException(403, "expired signature timestamp")
    if request.query_params.get("encrypt_type") not in (None, "raw"):
        raise HTTPException(400, "only plaintext messages are supported")


@dataclass(frozen=True)
class _ParsedCallback:
    msg_type: str
    content: str
    from_user: str
    message_id: str | None
    to_user: str = ""
    create_time: str = ""
    event: str = ""

    def summary_tuple(self) -> tuple[str, str, str, str | None]:
        return (self.msg_type, self.content, self.from_user, self.message_id)


def _scalar_text(value: object) -> str:
    if isinstance(value, str):
        return value
    if type(value) is int:
        return str(value)
    return ""


def _parse_xml_callback_fields(body: bytes, *, allow_check: bool) -> _ParsedCallback | None:
    try:
        message = SafeET.fromstring(body.decode("utf-8"), forbid_dtd=True)
    except (UnicodeDecodeError, ET.ParseError, DefusedXmlException, ValueError):
        raise HTTPException(400, "invalid XML") from None
    if message.tag != "xml" or message.find("Encrypt") is not None:
        raise HTTPException(400, "only plaintext XML messages are supported")
    if allow_check and message.findtext("action") == "CheckContainerPath":
        return None
    return _ParsedCallback(
        msg_type=message.findtext("MsgType", ""),
        content=message.findtext("Content", ""),
        from_user=message.findtext("FromUserName", ""),
        message_id=message.findtext("MsgId"),
        to_user=message.findtext("ToUserName", ""),
        create_time=message.findtext("CreateTime", ""),
        event=message.findtext("Event", ""),
    )


def _parse_cloud_callback_fields(body: bytes) -> _ParsedCallback | None:
    if body.lstrip().startswith(b"{"):
        try:
            payload = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
            raise HTTPException(400, "invalid JSON") from None
        if not isinstance(payload, dict):
            raise HTTPException(400, "invalid JSON")
        if payload.get("action") == "CheckContainerPath":
            return None
        message_id = payload.get("MsgId")
        if message_id is not None and (type(message_id) is bool or not isinstance(message_id, (str, int))):
            raise HTTPException(400, "invalid message ID")
        return _ParsedCallback(
            msg_type=payload.get("MsgType") if isinstance(payload.get("MsgType"), str) else "",
            content=payload.get("Content") if isinstance(payload.get("Content"), str) else "",
            from_user=payload.get("FromUserName") if isinstance(payload.get("FromUserName"), str) else "",
            message_id=str(message_id) if message_id is not None else None,
            to_user=payload.get("ToUserName") if isinstance(payload.get("ToUserName"), str) else "",
            create_time=_scalar_text(payload.get("CreateTime")),
            event=payload.get("Event") if isinstance(payload.get("Event"), str) else "",
        )

    return _parse_xml_callback_fields(body, allow_check=True)


_LOCAL_REPLY_RECEIPT_TTL_SECONDS = 24 * 60 * 60
_LOCAL_REPLY_MAX_RECEIPTS = 4096
_LOCAL_REPLY_RETRY_BASE_SECONDS = 1.0
_LOCAL_REPLY_RETRY_MAX_SECONDS = 60.0


@dataclass(frozen=True)
class _LocalReplyQueue:
    database: Path
    wakeup: asyncio.Event


@contextmanager
def _open_local_reply_db(path: Path):
    with closing(sqlite3.connect(path, timeout=0.25)) as db, db:
        db.execute("PRAGMA synchronous = EXTRA")
        db.execute("PRAGMA secure_delete = ON")
        yield db


def _expire_local_reply_receipts(db: sqlite3.Connection) -> None:
    db.execute(
        "DELETE FROM local_replies WHERE send_started_at <= ?",
        (int(time.time()) - _LOCAL_REPLY_RECEIPT_TTL_SECONDS,),
    )


def _initialize_local_reply_db(path: Path) -> None:
    with _open_local_reply_db(path) as db:
        db.execute("PRAGMA journal_mode = DELETE")
        db.execute("""
            CREATE TABLE IF NOT EXISTS local_replies (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                digest BLOB NOT NULL UNIQUE,
                question TEXT,
                recipient TEXT,
                send_started_at INTEGER
            )
        """)
        db.execute("CREATE INDEX IF NOT EXISTS local_replies_by_send ON local_replies(send_started_at)")
        _expire_local_reply_receipts(db)


def _enqueue_local_reply(path: Path, callback: _ParsedCallback, notify: Callable[[], object]) -> bool:
    message_id = (callback.message_id or "").strip()
    if message_id:
        identity = ("id", callback.to_user, message_id)
    else:
        identity = ("text", callback.to_user, callback.from_user, callback.create_time, callback.content)
    digest = hashlib.sha256(json.dumps(identity, ensure_ascii=False).encode("utf-8")).digest()
    with _open_local_reply_db(path) as db:
        _expire_local_reply_receipts(db)
        inserted = db.execute(
            "INSERT INTO local_replies(digest, question, recipient) VALUES (?, ?, ?) "
            "ON CONFLICT(digest) DO NOTHING",
            (digest, callback.content, callback.from_user),
        ).rowcount == 1
    if inserted:
        notify()
    return inserted


def _next_local_reply(path: Path, after_id: int) -> tuple[int, str, str] | None:
    with _open_local_reply_db(path) as db:
        return db.execute(
            "SELECT id, question, recipient FROM local_replies "
            "WHERE send_started_at IS NULL AND id > ? ORDER BY id LIMIT 1",
            (after_id,),
        ).fetchone()


def _local_reply_by_id(path: Path, reply_id: int) -> tuple[int, str, str] | None:
    with _open_local_reply_db(path) as db:
        return db.execute(
            "SELECT id, question, recipient FROM local_replies "
            "WHERE id = ? AND send_started_at IS NULL",
            (reply_id,),
        ).fetchone()


def _claim_local_reply_send(path: Path, reply_id: int) -> bool:
    # Once the POST can reach WeChat, a restart must not replay it.
    with _open_local_reply_db(path) as db:
        claimed = db.execute(
            "UPDATE local_replies SET question = NULL, recipient = NULL, send_started_at = ? "
            "WHERE id = ? AND send_started_at IS NULL",
            (int(time.time()), reply_id),
        ).rowcount == 1
        if claimed:
            _expire_local_reply_receipts(db)
            db.execute(
                "DELETE FROM local_replies WHERE id IN ("
                "SELECT id FROM local_replies WHERE send_started_at IS NOT NULL "
                "ORDER BY send_started_at DESC, id DESC LIMIT -1 OFFSET ?)",
                (_LOCAL_REPLY_MAX_RECEIPTS,),
            )
    return claimed


async def _resume_local_replies(queue: _LocalReplyQueue, responder) -> None:
    last_id = 0
    retry_deadlines: list[tuple[float, int]] = []
    retry_delays: dict[int, float] = {}
    loop = asyncio.get_running_loop()
    while True:
        queue.wakeup.clear()
        try:
            row = await asyncio.to_thread(_next_local_reply, queue.database, last_id)
            if row is None and retry_deadlines and retry_deadlines[0][0] <= loop.time():
                _, retry_id = retry_deadlines[0]
                row = await asyncio.to_thread(_local_reply_by_id, queue.database, retry_id)
                heapq.heappop(retry_deadlines)
                if row is None:
                    retry_delays.pop(retry_id, None)
        except sqlite3.OperationalError as exc:
            _LOGGER.warning("WeChat local reply queue read failed: error_type=%s", type(exc).__name__)
            await asyncio.sleep(1)
            continue
        if row is None:
            if retry_deadlines:
                delay = max(0.0, retry_deadlines[0][0] - loop.time())
                try:
                    await asyncio.wait_for(queue.wakeup.wait(), timeout=delay)
                except TimeoutError:
                    pass
            else:
                await queue.wakeup.wait()
            continue
        reply_id, question, recipient = row
        last_id = max(last_id, reply_id)
        record_id = _store_message(question, None)
        assert record_id is not None
        _LOGGER.info("WeChat reply task scheduled: record_id=%d", record_id)
        claim_succeeded = False

        def claim_send() -> bool:
            nonlocal claim_succeeded
            claim_succeeded = _claim_local_reply_send(queue.database, reply_id)
            return claim_succeeded

        await _answer_then_send(
            responder, question, recipient, record_id, before_send=claim_send,
        )
        if claim_succeeded:
            retry_delays.pop(reply_id, None)
            continue
        try:
            pending = await asyncio.to_thread(_local_reply_by_id, queue.database, reply_id)
        except sqlite3.OperationalError as exc:
            _LOGGER.warning("WeChat local reply retry check failed: error_type=%s", type(exc).__name__)
            pending = row
        if pending is None:
            retry_delays.pop(reply_id, None)
            continue
        delay = retry_delays.get(reply_id, _LOCAL_REPLY_RETRY_BASE_SECONDS)
        heapq.heappush(retry_deadlines, (loop.time() + delay, reply_id))
        retry_delays[reply_id] = min(delay * 2, _LOCAL_REPLY_RETRY_MAX_SECONDS)


_KNOWN_WECHAT_TYPES = {
    "text",
    "image",
    "voice",
    "video",
    "shortvideo",
    "location",
    "link",
    "event",
}


def _safe_msg_type(msg_type: str) -> str:
    return msg_type if msg_type in _KNOWN_WECHAT_TYPES else "unknown"


def _extract_wx_headers(request: Request) -> dict[str, str]:
    wx_headers: dict[str, str] = {}
    for key, value in request.headers.items():
        lowered = key.lower()
        if lowered.startswith("x-wx-"):
            wx_headers[lowered[:128]] = value[:512]
            if len(wx_headers) >= 32:
                break
    return wx_headers


def _build_forward_envelope(
    *,
    raw_body: bytes,
    parsed: _ParsedCallback,
    cloud_push: bool,
    request: Request,
) -> dict[str, object]:
    wx_headers = _extract_wx_headers(request)
    return {
        "schema_version": 1,
        "transport": "cloud" if cloud_push else "signed",
        "received_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "content_type": (request.headers.get("content-type") or "")[:128],
        "msg_type": parsed.msg_type,
        "msg_id": parsed.message_id,
        "from_user": parsed.from_user,
        "to_user": parsed.to_user,
        "create_time": parsed.create_time,
        "content": parsed.content,
        "event": parsed.event,
        "wx_headers": wx_headers,
        "raw_body": raw_body.decode("utf-8", errors="replace"),
    }


_FORWARD_DEFINITE_REJECTION_STATUSES = frozenset({400, 401, 403, 404, 405, 413, 422})


def _forward_callback(envelope: dict[str, object]) -> tuple[bool | None, dict[str, object] | None]:
    target_url = _validate_forward_url(_FORWARD_URL, env_name="WECHAT_FORWARD_URL")
    if not target_url:
        return True, None
    safe_type = _safe_msg_type(str(envelope.get("msg_type", "")))
    transport = "cloud" if envelope.get("transport") == "cloud" else "signed"
    started_at = time.monotonic()
    _LOGGER.info("WeChat callback forward started: type=%s transport=%s", safe_type, transport)

    headers = {
        "Content-Type": "application/json; charset=utf-8",
        "Accept": "application/json",
        "User-Agent": "WeChatRelay/1.0",
    }
    if _FORWARD_TOKEN:
        headers["Authorization"] = f"Bearer {_FORWARD_TOKEN}"
    data = json.dumps(envelope, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    req = URLRequest(target_url, data=data, headers=headers, method="POST")
    try:
        with _forward_urlopen(req, timeout=_FORWARD_TIMEOUT_SECONDS) as response:
            status = getattr(response, "status", 200)
            response_body = _read_bounded_response(response, MAX_UPSTREAM_JSON_BYTES)
    except HTTPError as exc:
        duration_ms = round((time.monotonic() - started_at) * 1000)
        _LOGGER.warning(
            "WeChat callback forward failed: status=%d error_type=HTTPError duration_ms=%d",
            exc.code,
            duration_ms,
        )
        return (False if exc.code in _FORWARD_DEFINITE_REJECTION_STATUSES else None), None
    except URLError as exc:
        duration_ms = round((time.monotonic() - started_at) * 1000)
        reason = exc.reason
        reason_type = type(reason).__name__ if reason is not None else "unknown"
        reason_errno = getattr(reason, "errno", None)
        _LOGGER.warning(
            "WeChat callback forward failed: status=none error_type=URLError reason_type=%s errno=%s duration_ms=%d",
            reason_type,
            reason_errno if type(reason_errno) is int else "-",
            duration_ms,
        )
        return None, None
    except Exception as exc:
        duration_ms = round((time.monotonic() - started_at) * 1000)
        _LOGGER.warning(
            "WeChat callback forward failed: status=none error_type=%s duration_ms=%d",
            type(exc).__name__,
            duration_ms,
        )
        return None, None

    duration_ms = round((time.monotonic() - started_at) * 1000)
    if not (200 <= status < 300):
        _LOGGER.warning(
            "WeChat callback forward failed: status=%d error_type=UnexpectedStatus duration_ms=%d",
            status,
            duration_ms,
        )
        return (False if status in _FORWARD_DEFINITE_REJECTION_STATUSES else None), None
    try:
        parsed_response = json.loads(response_body.decode("utf-8"))
    except ValueError:
        parsed_response = None
    if (
        isinstance(parsed_response, dict)
        and parsed_response.get("accepted") is not True
        and (
            parsed_response.get("accepted") is False
            or parsed_response.get("ok") is False
        )
    ):
        _LOGGER.warning(
            "WeChat callback forward rejected: status=%d error_type=RejectedReceipt duration_ms=%d",
            status,
            duration_ms,
        )
        return False, parsed_response
    if (
        not isinstance(parsed_response, dict)
        or parsed_response.get("ok") is not True
        or parsed_response.get("accepted") is not True
    ):
        _LOGGER.warning(
            "WeChat callback forward uncertain: status=%d error_type=InvalidReceipt duration_ms=%d",
            status,
            duration_ms,
        )
        return None, None
    _LOGGER.info(
        "WeChat callback forward succeeded: status=%d duration_ms=%d",
        status,
        duration_ms,
    )
    return True, parsed_response


class _WeChatArticleSyncError(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        code: str = "article_sync_error",
        status_code: int = 502,
        errcode: int | None = None,
        next_offset: int | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.status_code = status_code
        self.errcode = errcode
        self.next_offset = next_offset


def _resolve_article_ingest_url() -> str:
    explicit = _validate_forward_url(_ARTICLE_INGEST_URL, env_name="WECHAT_ARTICLE_INGEST_URL")
    if explicit:
        return explicit
    forward_url = _validate_forward_url(_FORWARD_URL, env_name="WECHAT_FORWARD_URL")
    if not forward_url:
        return ""
    parsed = urlsplit(forward_url)
    return urlunsplit((parsed.scheme, parsed.netloc, "/relay/articles/ingest", "", ""))


def _fetch_wechat_articles_page(
    *,
    source: str,
    offset: int,
    count: int,
    use_open_api: bool,
) -> dict[str, object]:
    if source == "freepublish":
        api_path = "/cgi-bin/freepublish/batchget"
        body: dict[str, object] = {"offset": offset, "count": count, "no_content": 0}
    elif source == "material":
        api_path = "/cgi-bin/material/batchget_material"
        body = {"type": "news", "offset": offset, "count": count}
    else:
        raise _WeChatArticleSyncError(
            "source must be 'freepublish' or 'material'",
            code="invalid_source",
            status_code=422,
        )

    max_attempts = 1 if use_open_api else 2
    for attempt in range(max_attempts):
        access_token = ""
        if use_open_api:
            url = f"http://api.weixin.qq.com{api_path}"
        else:
            try:
                access_token = _get_access_token()
            except _WeChatCredentialsError:
                raise _WeChatArticleSyncError(
                    "WeChat credentials unavailable",
                    code="wechat_credentials_error",
                    status_code=503,
                ) from None
            except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
                raise _WeChatArticleSyncError(
                    "WeChat access token request returned an invalid response",
                    code="wechat_api_invalid_response",
                    status_code=502,
                ) from None
            except Exception as exc:
                raise _WeChatArticleSyncError(
                    f"WeChat access token request failed ({type(exc).__name__})",
                    code="wechat_api_transport_error",
                    status_code=502,
                ) from None
            query = urlencode({"access_token": access_token})
            url = f"https://api.weixin.qq.com{api_path}?{query}"

        try:
            result = _request_json(url, body, timeout=_ARTICLE_API_TIMEOUT_SECONDS)
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
            raise _WeChatArticleSyncError(
                "WeChat article API returned invalid JSON",
                code="wechat_api_invalid_response",
                status_code=502,
            ) from None
        except Exception as exc:
            raise _WeChatArticleSyncError(
                f"WeChat article API request failed ({type(exc).__name__})",
                code="wechat_api_transport_error",
                status_code=502,
            ) from None

        errcode = result.get("errcode", 0)
        if (
            not use_open_api
            and type(errcode) is int
            and errcode in _RETRYABLE_TOKEN_ERRCODES
            and attempt == 0
        ):
            _invalidate_access_token_if_matches(access_token)
            continue
        if isinstance(errcode, bool) or errcode != 0:
            safe_msg = _safe_errmsg(result.get("errmsg")) or "wechat api error"
            parsed_errcode = errcode if type(errcode) is int else None
            raise _WeChatArticleSyncError(
                f"WeChat API rejected request: errcode={errcode} errmsg={safe_msg}",
                code="wechat_api_rejected",
                status_code=502,
                errcode=parsed_errcode,
            )
        return result
    raise _WeChatArticleSyncError(
        "WeChat article API retry exhausted",
        code="wechat_api_transport_error",
        status_code=502,
    )


def _encode_article_json(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _forward_article_batch(target_url: str, payload: dict[str, object]) -> dict[str, object]:
    headers = {
        "Content-Type": "application/json; charset=utf-8",
        "Accept": "application/json",
        "User-Agent": "WeChatRelay/1.0",
    }
    ingest_token = _ARTICLE_INGEST_TOKEN or _FORWARD_TOKEN
    if ingest_token:
        headers["Authorization"] = f"Bearer {ingest_token}"
    data = _encode_article_json(payload)
    req = URLRequest(target_url, data=data, headers=headers, method="POST")
    try:
        with _forward_urlopen(req, timeout=_ARTICLE_SYNC_TIMEOUT_SECONDS) as response:
            status = getattr(response, "status", 200)
            raw_body = _read_bounded_response(response, MAX_UPSTREAM_JSON_BYTES)
    except HTTPError as exc:
        raise _WeChatArticleSyncError(
            f"Backend article ingest rejected batch with HTTP {exc.code}",
            code="backend_ingest_http_error",
            status_code=502,
        ) from None
    except ValueError:
        raise _WeChatArticleSyncError(
            "Backend article ingest response exceeded size limit",
            code="backend_ingest_invalid_response",
            status_code=502,
        ) from None
    except Exception as exc:
        raise _WeChatArticleSyncError(
            f"Backend article ingest request failed ({type(exc).__name__})",
            code="backend_ingest_transport_error",
            status_code=502,
        ) from None

    if not (200 <= status < 300):
        raise _WeChatArticleSyncError(
            f"Backend article ingest returned unexpected HTTP {status}",
            code="backend_ingest_http_error",
            status_code=502,
        )
    try:
        decoded = json.loads(raw_body.decode("utf-8"))
    except ValueError:
        raise _WeChatArticleSyncError(
            "Backend article ingest returned invalid JSON",
            code="backend_ingest_invalid_response",
            status_code=502,
        ) from None
    if not isinstance(decoded, dict) or decoded.get("ok") is not True:
        raise _WeChatArticleSyncError(
            "Backend article ingest did not confirm acceptance",
            code="backend_ingest_invalid_response",
            status_code=502,
        )
    return decoded


def _int_counter(mapping: dict[str, object], key: str) -> int:
    value = mapping.get(key)
    return value if type(value) is int and value >= 0 else 0


def _validate_and_count_news_items(items: list[object], *, offset: int) -> int:
    total = 0
    for index, entry in enumerate(items):
        if not isinstance(entry, dict):
            raise _WeChatArticleSyncError(
                f"WeChat article API returned a non-object item[{index}]",
                code="wechat_api_invalid_response",
                next_offset=offset,
            )
        content = entry.get("content")
        news_items = content.get("news_item") if isinstance(content, dict) else None
        if not isinstance(news_items, list) or not news_items:
            raise _WeChatArticleSyncError(
                f"WeChat article API returned an invalid item[{index}].content.news_item list",
                code="wechat_api_invalid_response",
                next_offset=offset,
            )
        for news_index, news in enumerate(news_items):
            if not isinstance(news, dict):
                raise _WeChatArticleSyncError(
                    f"WeChat article API returned a non-object item[{index}].content.news_item[{news_index}]",
                    code="wechat_api_invalid_response",
                    next_offset=offset,
                )
        total += len(news_items)
    return total


def _sync_wechat_articles(
    *,
    source: str = "freepublish",
    start_offset: int = 0,
    page_size: int = 20,
    max_pages: int = 50,
    forward_batch_size: int = 5,
    dry_run: bool = False,
    use_open_api: bool | None = None,
    wx_headers: dict[str, str] | None = None,
) -> dict[str, object]:
    started_at = time.monotonic()
    open_api_mode = _resolve_open_api_mode(use_open_api)
    mode_label = "cloud_open_api" if open_api_mode else "access_token_api"
    ingest_url = "" if dry_run else _resolve_article_ingest_url()
    if not dry_run and not ingest_url:
        raise _WeChatArticleSyncError(
            "WECHAT_ARTICLE_INGEST_URL or WECHAT_FORWARD_URL must be configured",
            code="ingest_url_missing",
            status_code=503,
        )

    sync_run_id = f"sync-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}-{int(time.time() * 1000) % 100000:05d}"
    offset = start_offset
    total_count = 0
    pages_fetched = 0
    items_fetched = 0
    articles_fetched = 0
    batches_forwarded = 0
    created = 0
    updated = 0
    unchanged = 0
    skipped = 0
    total_stored = 0

    _LOGGER.info(
        "WeChat article sync started: run_id=%s source=%s mode=%s start_offset=%d page_size=%d max_pages=%d dry_run=%s",
        sync_run_id,
        source,
        mode_label,
        start_offset,
        page_size,
        max_pages,
        str(dry_run).lower(),
    )

    bounded_wx_headers: dict[str, str] = {}
    if wx_headers:
        for key, value in wx_headers.items():
            if isinstance(key, str) and isinstance(value, str):
                bounded_wx_headers[key.lower()[:128]] = value[:512]
                if len(bounded_wx_headers) >= 32:
                    break

    while pages_fetched < max_pages:
        page = _fetch_wechat_articles_page(
            source=source,
            offset=offset,
            count=page_size,
            use_open_api=open_api_mode,
        )
        items = page.get("item")
        if not isinstance(items, list):
            raise _WeChatArticleSyncError(
                "WeChat article API returned an invalid item list",
                code="wechat_api_invalid_response",
                next_offset=offset,
            )
        pages_fetched += 1
        raw_total = page.get("total_count")
        if type(raw_total) is int and raw_total >= 0:
            total_count = raw_total
        if not items:
            break

        # Validate the whole page before the first batch can reach the archive.
        articles_fetched += _validate_and_count_news_items(items, offset=offset)
        items_fetched += len(items)

        item_sizes = [len(_encode_article_json(item)) for item in items]
        chunk_end = 0
        while chunk_end < len(items):
            chunk_start = chunk_end
            batch_offset = offset + chunk_start
            batch_payload: dict[str, object] = {
                "schema_version": 1,
                "origin_source": source,
                "sync_run_id": sync_run_id,
                "page_offset": batch_offset,
                "total_count": total_count,
                "items": [],
            }
            if bounded_wx_headers:
                batch_payload["wx_headers"] = bounded_wx_headers
            # The envelope already includes the list brackets. Only items and commas are missing.
            body_bytes = len(_encode_article_json(batch_payload))
            count_limit = min(chunk_start + forward_batch_size, len(items))
            while chunk_end < count_limit:
                candidate_bytes = body_bytes + item_sizes[chunk_end] + (chunk_end > chunk_start)
                if candidate_bytes > _MAX_ARTICLE_INGEST_BODY_BYTES:
                    if chunk_end == chunk_start:
                        raise _WeChatArticleSyncError(
                            f"WeChat article item at offset {batch_offset} needs {candidate_bytes} bytes "
                            f"but archive requests are limited to {_MAX_ARTICLE_INGEST_BODY_BYTES} bytes",
                            code="article_item_too_large",
                            next_offset=batch_offset,
                        )
                    break
                body_bytes = candidate_bytes
                chunk_end += 1

            if dry_run:
                continue
            batch_payload["items"] = items[chunk_start:chunk_end]
            try:
                ingest_result = _forward_article_batch(ingest_url, batch_payload)
            except _WeChatArticleSyncError as exc:
                exc.next_offset = batch_offset
                raise
            batches_forwarded += 1
            created += _int_counter(ingest_result, "created")
            updated += _int_counter(ingest_result, "updated")
            unchanged += _int_counter(ingest_result, "unchanged")
            skipped += _int_counter(ingest_result, "skipped")
            if type(ingest_result.get("total_stored")) is int:
                total_stored = ingest_result["total_stored"]

        offset += len(items)
        if total_count and offset >= total_count:
            break
        if len(items) < page_size:
            break

    has_more = bool(total_count and offset < total_count)
    duration_ms = round((time.monotonic() - started_at) * 1000)
    _LOGGER.info(
        "WeChat article sync finished: run_id=%s source=%s pages=%d items=%d articles=%d batches=%d created=%d updated=%d unchanged=%d skipped=%d has_more=%s duration_ms=%d",
        sync_run_id,
        source,
        pages_fetched,
        items_fetched,
        articles_fetched,
        batches_forwarded,
        created,
        updated,
        unchanged,
        skipped,
        str(has_more).lower(),
        duration_ms,
    )
    return {
        "ok": True,
        "sync_run_id": sync_run_id,
        "source": source,
        "mode": mode_label,
        "dry_run": dry_run,
        "total_count": total_count,
        "pages_fetched": pages_fetched,
        "items_fetched": items_fetched,
        "articles_fetched": articles_fetched,
        "batches_forwarded": batches_forwarded,
        "created": created,
        "updated": updated,
        "unchanged": unchanged,
        "skipped": skipped,
        "total_stored": total_stored,
        "next_offset": offset,
        "has_more": has_more,
        "duration_ms": duration_ms,
    }


async def _read_bounded_body(
    request: Request,
    max_bytes: int,
    *,
    too_large_detail: str | None = None,
) -> bytes:
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > max_bytes:
            limit_kib = max(1, max_bytes // 1024)
            raise HTTPException(
                413, too_large_detail or f"request body exceeds {limit_kib} KiB"
            )
        body.extend(chunk)
    return bytes(body)


def _require_local_dashboard(request: Request) -> None:
    client = request.client
    hosts = request.headers.getlist("host")
    # Uvicorn can rewrite the client address but leaves the proxy headers in scope.
    if (
        not _DASHBOARD_ENABLED
        or client is None
        or not _is_loopback_ip(client.host)
        or len(hosts) != 1
        or not _is_loopback_authority(hosts[0])
        or any(
            name.startswith(("x-forwarded-", "x-original-", "x-rewrite-", "x-envoy-"))
            or name in {"forwarded", "via", "x-real-ip"}
            for name in request.headers
        )
    ):
        raise HTTPException(404, "not found")


@app.get("/", response_class=HTMLResponse)
async def dashboard(request: Request) -> HTMLResponse:
    _require_local_dashboard(request)
    return HTMLResponse(_DASHBOARD_HTML, headers=_DASHBOARD_HEADERS)


@app.get("/messages", response_class=JSONResponse)
async def recent_messages(request: Request) -> JSONResponse:
    _require_local_dashboard(request)
    return JSONResponse(_recent_messages(), headers=_HEADERS)


@app.get("/healthz", response_class=PlainTextResponse)
async def health() -> PlainTextResponse:
    return PlainTextResponse("ok", headers=_HEADERS)


@app.post("/debug/rag/query", response_class=JSONResponse)
async def debug_rag_query(request: Request) -> JSONResponse:
    if not _AUTO_REPLY_ENABLED or not _RAG_DEBUG_TOKEN:
        raise HTTPException(404, "not found")
    scheme, separator, supplied_token = request.headers.get("authorization", "").partition(" ")
    if (
        scheme.lower() != "bearer"
        or not separator
        or not supplied_token
        or not hmac.compare_digest(supplied_token.encode("utf-8"), _RAG_DEBUG_TOKEN.encode("utf-8"))
    ):
        raise HTTPException(
            401,
            "invalid bearer token",
            headers={"WWW-Authenticate": "Bearer"},
        )

    raw_body = await _read_bounded_body(
        request, MAX_DEBUG_BODY_BYTES, too_large_detail="request body too large"
    )
    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
        raise HTTPException(400, "invalid JSON") from None
    if not isinstance(payload, dict):
        raise HTTPException(422, "JSON object required")
    question = payload.get("question")
    if not isinstance(question, str) or not question.strip():
        raise HTTPException(422, "question must be a non-empty string")
    if len(question) > MAX_RAG_DEBUG_QUESTION_CHARS:
        raise HTTPException(413, "question is too long")

    responder = getattr(app.state, "rag_responder", None)
    if responder is None:
        raise HTTPException(503, "RAG responder is not ready")
    try:
        answer = await asyncio.to_thread(responder.answer, question)
    except Exception as exc:
        code, message, error_type = _rag_failure_details(
            exc, "rag_query_unexpected_error"
        )
        _LOGGER.warning(
            "RAG debug query failed: code=%s error_type=%s",
            code,
            error_type,
        )
        raise HTTPException(
            502,
            {"code": code, "message": message},
        ) from None
    return JSONResponse({"answer": answer}, headers=_HEADERS)


@app.post("/sync/articles", response_class=JSONResponse)
async def sync_wechat_articles(request: Request) -> JSONResponse:
    expected_token = _ARTICLE_SYNC_TOKEN
    if not expected_token:
        raise HTTPException(404, "not found")
    scheme, separator, supplied_token = request.headers.get("authorization", "").partition(" ")
    if (
        scheme.lower() != "bearer"
        or not separator
        or not supplied_token
        or not hmac.compare_digest(supplied_token.encode("utf-8"), expected_token.encode("utf-8"))
    ):
        raise HTTPException(
            401,
            "invalid bearer token",
            headers={"WWW-Authenticate": "Bearer"},
        )

    raw_body = await _read_bounded_body(
        request, MAX_SYNC_BODY_BYTES, too_large_detail="sync request body too large"
    )
    if raw_body.strip():
        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
            raise HTTPException(400, "invalid JSON") from None
        if not isinstance(payload, dict):
            raise HTTPException(422, "JSON object required")
    else:
        payload = {}

    source = payload.get("source", "freepublish")
    if not isinstance(source, str) or source.strip().lower() not in {"freepublish", "material"}:
        raise HTTPException(422, "source must be 'freepublish' or 'material'")
    source = source.strip().lower()

    start_offset = payload.get("start_offset", 0)
    page_size = payload.get("page_size", 20)
    max_pages = payload.get("max_pages", 50)
    forward_batch_size = payload.get("forward_batch_size", 5)
    dry_run = payload.get("dry_run", False)
    use_open_api = payload.get("use_open_api", None)

    if type(start_offset) is not int or start_offset < 0:
        raise HTTPException(422, "start_offset must be a non-negative integer")
    if type(page_size) is not int or not (1 <= page_size <= 20):
        raise HTTPException(422, "page_size must be an integer between 1 and 20")
    if type(max_pages) is not int or not (1 <= max_pages <= 500):
        raise HTTPException(422, "max_pages must be an integer between 1 and 500")
    if type(forward_batch_size) is not int or not (1 <= forward_batch_size <= 20):
        raise HTTPException(422, "forward_batch_size must be an integer between 1 and 20")
    if type(dry_run) is not bool:
        raise HTTPException(422, "dry_run must be a boolean")
    if use_open_api is not None and type(use_open_api) is not bool:
        raise HTTPException(422, "use_open_api must be a boolean or null")

    wx_headers = _extract_wx_headers(request)

    def run_sync() -> dict[str, object]:
        # The worker can outlive the request, so it owns the lock until it exits.
        if not _ARTICLE_SYNC_LOCK.acquire(blocking=False):
            raise _WeChatArticleSyncError(
                "Article sync already in progress",
                code="article_sync_in_progress",
                status_code=409,
            )
        try:
            return _sync_wechat_articles(
                source=source,
                start_offset=start_offset,
                page_size=page_size,
                max_pages=max_pages,
                forward_batch_size=forward_batch_size,
                dry_run=dry_run,
                use_open_api=use_open_api,
                wx_headers=wx_headers or None,
            )
        finally:
            _ARTICLE_SYNC_LOCK.release()

    try:
        summary = await asyncio.to_thread(run_sync)
    except _WeChatArticleSyncError as exc:
        _LOGGER.warning(
            "WeChat article sync failed: code=%s errcode=%s",
            exc.code,
            exc.errcode if exc.errcode is not None else "-",
        )
        detail: dict[str, object] = {"code": exc.code, "message": str(exc)}
        if exc.errcode is not None:
            detail["errcode"] = exc.errcode
        if exc.next_offset is not None:
            detail["next_offset"] = exc.next_offset
        raise HTTPException(exc.status_code, detail) from None

    return JSONResponse(summary, headers=_HEADERS)


@app.get("/wechat", response_class=PlainTextResponse)
async def verify_callback(request: Request) -> PlainTextResponse:
    _verify_signature(request)
    echoes = request.query_params.getlist("echostr")
    if len(echoes) != 1:
        raise HTTPException(400, "exactly one echostr is required")
    return PlainTextResponse(echoes[0], headers=_HEADERS)


_FORWARD_CALLBACK_BUDGET_SECONDS = 4.8  # Leave time to write the callback response.
_FORWARD_FALLBACK_MAX_RETRIES = 3
_FORWARD_FAIL_TRACKER_MAX_SIZE = 500
_FORWARD_RECEIPT_TTL_SECONDS = 300
_FORWARD_FAIL_TRACKER_LOCK = threading.Lock()


@dataclass
class _ForwardAttemptState:
    failures: int = 0
    in_flight: int = 0
    unknown: bool = False
    accepted: bool = False
    maintenance: str | None = None
    finished_at: float = 0.0


_FORWARD_FAIL_COUNTS: OrderedDict[str, _ForwardAttemptState] = OrderedDict()
_DEFAULT_FORWARD_MAINTENANCE_FALLBACK_REPLY = (
    "抱歉，图书馆智能客服系统当前正在维护或网络波动，暂时无法处理您的消息。\n"
    "请稍后重试，或直接致电人工咨询：\n"
    "• 咨询台：0754-8650 3247（服务时间：8:15–11:45、14:30–17:00，节假日及寒暑假除外）\n"
    "• 桑浦山校区总服务台：0754-8650 2958\n"
    "• 东海岸校区服务台：0754-8650 2999"
)
_FORWARD_MAINTENANCE_FALLBACK_REPLY = (
    os.environ.get("WECHAT_MAINTENANCE_FALLBACK_REPLY", "").strip()
    or _DEFAULT_FORWARD_MAINTENANCE_FALLBACK_REPLY
)


def _begin_forward_attempt(message_id: str | None) -> bool | None:
    key = (message_id or "").strip()
    if not key:
        return None
    with _FORWARD_FAIL_TRACKER_LOCK:
        state = _FORWARD_FAIL_COUNTS.get(key)
        if state is not None:
            _FORWARD_FAIL_COUNTS.move_to_end(key)
            if state.accepted or state.maintenance == "sent":
                return False
            if state.in_flight or state.maintenance is not None:
                raise HTTPException(502, "callback receipt not confirmed")
            state.in_flight = 1
            return True
        if len(_FORWARD_FAIL_COUNTS) >= _FORWARD_FAIL_TRACKER_MAX_SIZE:
            cutoff = time.monotonic() - _FORWARD_RECEIPT_TTL_SECONDS
            for old_key, old_state in _FORWARD_FAIL_COUNTS.items():
                if old_state.in_flight or old_state.maintenance == "sending":
                    continue
                protected = old_state.unknown or old_state.accepted or old_state.maintenance is not None
                if not protected or old_state.finished_at <= cutoff:
                    del _FORWARD_FAIL_COUNTS[old_key]
                    break
            else:
                return None
        _FORWARD_FAIL_COUNTS[key] = _ForwardAttemptState(in_flight=1)
        return True


def _finish_forward_attempt(
    message_id: str | None,
    outcome: str,
    *,
    can_send_maintenance: bool = False,
) -> int | None:
    key = (message_id or "").strip()
    if not key:
        return None
    with _FORWARD_FAIL_TRACKER_LOCK:
        state = _FORWARD_FAIL_COUNTS.get(key)
        if state is None:
            return None
        state.in_flight -= 1
        state.finished_at = time.monotonic()
        _FORWARD_FAIL_COUNTS.move_to_end(key)
        if outcome == "accepted":
            state.accepted = True
            return None
        if state.accepted:
            return None
        if outcome == "unknown":
            state.unknown = True
            return None
        if state.unknown:
            return None
        state.failures += 1
        if (
            state.failures >= _FORWARD_FALLBACK_MAX_RETRIES
            and can_send_maintenance
            and not state.in_flight
        ):
            state.maintenance = "sending"
            return state.failures
        return None


def _send_forward_maintenance_reply(message_id: str, to_user: str) -> bool:
    reply_text = (
        os.environ.get("WECHAT_MAINTENANCE_FALLBACK_REPLY", "").strip()
        or _FORWARD_MAINTENANCE_FALLBACK_REPLY
    )
    sent = None
    try:
        sent = _send_customer_message(to_user, reply_text)
    except Exception as exc:
        _LOGGER.warning(
            "WeChat forward maintenance fallback failed: error_type=%s",
            type(exc).__name__,
        )
    finally:
        key = message_id.strip()
        with _FORWARD_FAIL_TRACKER_LOCK:
            state = _FORWARD_FAIL_COUNTS[key]
            if sent is False:
                state.maintenance = None
            else:
                state.maintenance = "sent" if sent is True else "unknown"
            state.finished_at = time.monotonic()
            _FORWARD_FAIL_COUNTS.move_to_end(key)
    _LOGGER.info(
        "WeChat forward maintenance fallback finished: sent=%s",
        "unknown" if sent is None else str(sent).lower(),
    )
    return sent is True


async def _send_forward_test_reply(to_user: str, content: str) -> None:
    try:
        sent = await asyncio.to_thread(_send_customer_message, to_user, content)
    except Exception as exc:
        _LOGGER.warning(
            "WeChat forward test reply failed: error_type=%s",
            type(exc).__name__,
        )
        return
    _LOGGER.info("WeChat forward test reply finished: sent=%s", str(sent).lower())


@app.post("/wechat")
async def receive_callback(
    request: Request, background_tasks: BackgroundTasks
) -> PlainTextResponse:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _FORWARD_CALLBACK_BUDGET_SECONDS
    # Only a trusted Cloud Hosting gateway may supply unsigned callbacks.
    cloud_push = _CLOUD_PUSH_ENABLED and not _TOKEN and bool(request.headers.get("x-wx-source"))
    if not cloud_push:
        _verify_signature(request)
    raw_body = await _read_bounded_body(
        request, MAX_BODY_BYTES, too_large_detail="message exceeds 256 KiB"
    )
    if cloud_push:
        parsed_fields = _parse_cloud_callback_fields(raw_body)
        if parsed_fields is None:
            return PlainTextResponse("success", headers=_HEADERS)
        _verify_cloud_headers(request)
    else:
        parsed_fields = _parse_xml_callback_fields(raw_body, allow_check=False)
        assert parsed_fields is not None
    msg_type, question, from_user, message_id = parsed_fields.summary_tuple()

    # Never log the URL, signature, OpenID, MsgId, or message content.
    _LOGGER.info(
        "WeChat callback accepted: type=%s transport=%s",
        _safe_msg_type(msg_type),
        "cloud" if cloud_push else "signed",
    )
    if _FORWARD_URL:
        tracked_attempt = _begin_forward_attempt(message_id) if not _FORWARD_FAIL_OPEN else None
        if tracked_attempt is False:
            return PlainTextResponse("success", headers=_HEADERS)
        envelope = _build_forward_envelope(
            raw_body=raw_body,
            parsed=parsed_fields,
            cloud_push=cloud_push,
            request=request,
        )
        forward_task = asyncio.create_task(asyncio.to_thread(_forward_callback, envelope))

        def finish_late_forward(task: asyncio.Task, finish_receipt: bool = bool(tracked_attempt)) -> None:
            try:
                late_forwarded, _ = task.result()
            except BaseException:
                outcome = "unknown"
            else:
                outcome = "accepted" if late_forwarded is True else "rejected" if late_forwarded is False else "unknown"
            if finish_receipt:
                _finish_forward_attempt(message_id, outcome)

        try:
            async with asyncio.timeout_at(deadline):
                forwarded, forward_response = await asyncio.shield(forward_task)
        except TimeoutError:
            if tracked_attempt:
                forward_task.add_done_callback(finish_late_forward)
                tracked_attempt = None
            forwarded, forward_response = None, None
        except BaseException:
            if tracked_attempt:
                forward_task.add_done_callback(finish_late_forward)
                tracked_attempt = None
            raise
        if forwarded is True:
            if tracked_attempt:
                _finish_forward_attempt(message_id, "accepted")
        elif not _FORWARD_FAIL_OPEN:
            fail_count = None
            if tracked_attempt:
                fail_count = _finish_forward_attempt(
                    message_id,
                    "rejected" if forwarded is False else "unknown",
                    can_send_maintenance=(
                        msg_type == "text" and bool(from_user) and loop.time() < deadline
                    ),
                )
            if fail_count is not None:
                assert message_id is not None
                _LOGGER.warning(
                    "WeChat forward failed %d times; sending static maintenance fallback",
                    fail_count,
                )
                # The send must record its receipt even if the callback stops waiting.
                send = loop.run_in_executor(
                    None, _send_forward_maintenance_reply, message_id, from_user
                )
                try:
                    async with asyncio.timeout_at(deadline):
                        if await asyncio.shield(send):
                            return PlainTextResponse("success", headers=_HEADERS)
                except TimeoutError:
                    pass
            raise HTTPException(502, "callback forward failed")
        if (
            forwarded
            and _FORWARD_ALLOW_TEST_REPLY
            and isinstance(forward_response, dict)
            and not forward_response.get("duplicate")
            and from_user
        ):
            test_reply = forward_response.get("cloud_test_reply")
            if isinstance(test_reply, str) and test_reply.strip():
                background_tasks.add_task(_send_forward_test_reply, from_user, test_reply)
    if msg_type == "text":
        if not _AUTO_REPLY_ENABLED:
            return PlainTextResponse("success", headers=_HEADERS)
        if not question.strip() or not from_user.strip():
            _LOGGER.warning("WeChat reply task skipped: reason=empty_question_or_sender")
            return PlainTextResponse("success", headers=_HEADERS)
        responder = getattr(app.state, "rag_responder", None)
        if responder is None:
            _LOGGER.error("WeChat text callback rejected: reason=rag_not_ready")
            raise HTTPException(503, "RAG responder is not ready")
        queue = getattr(app.state, "local_reply_queue", None)
        if queue is not None:
            try:
                async with asyncio.timeout_at(deadline):
                    inserted = await asyncio.to_thread(
                        _enqueue_local_reply,
                        queue.database,
                        parsed_fields,
                        partial(loop.call_soon_threadsafe, queue.wakeup.set),
                    )
            except (TimeoutError, sqlite3.Error) as exc:
                _LOGGER.warning("WeChat local reply enqueue failed: error_type=%s", type(exc).__name__)
                raise HTTPException(503, "local reply queue unavailable") from None
            if not inserted:
                _LOGGER.warning("WeChat reply task skipped: reason=duplicate_message")
            return PlainTextResponse("success", headers=_HEADERS)
        record_id = _store_message(question, message_id)
        if record_id is None:
            _LOGGER.warning("WeChat reply task skipped: reason=duplicate_message")
        else:
            background_tasks.add_task(
                _answer_then_send,
                responder,
                question,
                from_user,
                record_id,
            )
            _LOGGER.info("WeChat reply task scheduled: record_id=%d", record_id)
    return PlainTextResponse("success", headers=_HEADERS)
