"""WeChat callback with citation-grounded LlamaIndex replies."""

import asyncio
import hmac
import json
import logging
import os
import sqlite3
import threading
import time
from collections import OrderedDict, deque
from collections.abc import Callable
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from urllib.request import HTTPRedirectHandler, build_opener, urlopen

from fastapi import BackgroundTasks, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse

import cloud_forward as _cloud_forward
import cloud_queue as _cloud_queue
import cloud_support as _cloud_support

_env_flag = _cloud_support._env_flag
_env_float = _cloud_support._env_float
_env_int = _cloud_support._env_int
_is_loopback_ip = _cloud_support._is_loopback_ip
_is_loopback_authority = _cloud_support._is_loopback_authority
_validate_forward_url = _cloud_support._validate_forward_url
_resolve_runtime_modes = _cloud_support._resolve_runtime_modes

class _NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None

# Keep credentials on the configured origin and transport.
_forward_urlopen = build_opener(_NoRedirects()).open

_TOKEN = os.environ.get("WECHAT_TOKEN", "")
_APP_ID = os.environ.get("WECHAT_APP_ID", "")
_APP_SECRET = os.environ.get("WECHAT_APP_SECRET", "")
_FORWARD_URL = _validate_forward_url(os.environ.get("WECHAT_FORWARD_URL", ""))
_FORWARD_TOKEN = os.environ.get("WECHAT_FORWARD_TOKEN", "")
_FORWARD_TIMEOUT_SECONDS = _env_float(
    "WECHAT_FORWARD_TIMEOUT_SECONDS", 3.0, min_value=0.2, max_value=4.5
)
_FORWARD_HEARTBEAT_INTERVAL_SECONDS = 60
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
_RAG_DEBUG_TOKEN = os.environ.get("RAG_DEBUG_TOKEN", "")
_SIGNATURE_MAX_AGE_SECONDS = _env_int(
    "WECHAT_SIGNATURE_MAX_AGE_SECONDS", 300, min_value=0, max_value=86400
)
if not _TOKEN and not _CLOUD_PUSH_ENABLED:
    raise RuntimeError("WECHAT_TOKEN must be set unless Cloud Hosting push mode is enabled")

MAX_BODY_BYTES = 256 * 1024
MAX_DEBUG_BODY_BYTES = 64 * 1024
MAX_UPSTREAM_JSON_BYTES = 1 * 1024 * 1024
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
    heartbeat_worker = None
    if _FORWARD_URL and _FORWARD_TOKEN:
        heartbeat_stop = asyncio.Event()
        heartbeat_worker = asyncio.create_task(_run_forward_heartbeat(heartbeat_stop))
    try:
        yield
    finally:
        if heartbeat_worker is not None:
            heartbeat_stop.set()
            await heartbeat_worker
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

_rag_failure_details = _cloud_support._rag_failure_details
_truncate_utf8 = _cloud_support._truncate_utf8

def _limit_customer_message(text: str) -> str:
    return _cloud_support.limit_customer_message(
        text, MAX_CUSTOMER_MESSAGE_BYTES, truncate=_truncate_utf8
    )

# Self-contained UTF-8 bounding helper (app.py runs standalone inside the Cloud Hosting image).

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

_read_bounded_response = _cloud_support._read_bounded_response

def _request_json(url: str, payload: dict[str, object] | None = None) -> dict[str, object]:
    return _cloud_support.request_json(
        url,
        payload,
        opener=urlopen,
        timeout=_HTTP_TIMEOUT_SECONDS,
        max_bytes=MAX_UPSTREAM_JSON_BYTES,
        read_response=_read_bounded_response,
    )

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
    _ACCESS_TOKEN, _ACCESS_TOKEN_EXPIRES_AT = _cloud_support.get_access_token(
        _ACCESS_TOKEN,
        _ACCESS_TOKEN_EXPIRES_AT,
        _ACCESS_TOKEN_LOCK,
        app_id=_APP_ID,
        app_secret=_APP_SECRET,
        request_json=_request_json,
        monotonic=time.monotonic,
        refresh_margin=_ACCESS_TOKEN_REFRESH_MARGIN_SECONDS,
        credentials_error=_WeChatCredentialsError,
    )
    return _ACCESS_TOKEN

def _resolve_open_api_mode() -> bool:
    return _WECHAT_OPEN_API_ENABLED or (_CLOUD_PUSH_ENABLED and not (_APP_ID and _APP_SECRET))

def _send_customer_message(
    to_user: str, content: str, *, before_send: Callable[[], bool] | None = None
) -> bool | None:
    return _cloud_support.send_customer_message(
        to_user,
        content,
        before_send=before_send,
        limit_message=_limit_customer_message,
        resolve_open_api_mode=_resolve_open_api_mode,
        get_access_token=_get_access_token,
        request_json=_request_json,
        invalidate_token=_invalidate_access_token_if_matches,
        retryable_token_errcodes=_RETRYABLE_TOKEN_ERRCODES,
        logger=_LOGGER,
        monotonic=time.monotonic,
    )

async def _answer_then_send(
    responder,
    question: str,
    to_user: str,
    record_id: int,
    *,
    before_send: Callable[[], bool] | None = None,
) -> None:
    await _cloud_support.answer_then_send(
        responder,
        question,
        to_user,
        record_id,
        before_send=before_send,
        limit_message=_limit_customer_message,
        rag_failure_details=_rag_failure_details,
        error_reply=_RAG_ERROR_REPLY,
        send_customer_message=_send_customer_message,
        set_message_result=_set_message_result,
        logger=_LOGGER,
        monotonic=time.monotonic,
    )

_DASHBOARD_HTML = _cloud_support._DASHBOARD_HTML

def _verify_cloud_headers(request: Request) -> None:
    _cloud_support.verify_cloud_headers(
        request,
        expected_source=_CLOUD_EXPECTED_SOURCE,
        expected_env=_CLOUD_EXPECTED_ENV,
        expected_appid=_CLOUD_EXPECTED_APPID,
        logger=_LOGGER,
    )

def _verify_signature(request: Request) -> None:
    _cloud_support.verify_signature(
        request,
        token=_TOKEN,
        signature_max_age_seconds=_SIGNATURE_MAX_AGE_SECONDS,
        now=time.time,
    )

_ParsedCallback = _cloud_support._ParsedCallback
_scalar_text = _cloud_support._scalar_text
_parse_xml_callback_fields = _cloud_support._parse_xml_callback_fields

def _parse_cloud_callback_fields(body: bytes) -> _ParsedCallback | None:
    return _cloud_support._parse_cloud_callback_fields(
        body, parse_xml=_parse_xml_callback_fields
    )

_LOCAL_REPLY_RECEIPT_TTL_SECONDS = _cloud_queue._LOCAL_REPLY_RECEIPT_TTL_SECONDS
_LOCAL_REPLY_MAX_RECEIPTS = _cloud_queue._LOCAL_REPLY_MAX_RECEIPTS
_LOCAL_REPLY_RETRY_BASE_SECONDS = _cloud_queue._LOCAL_REPLY_RETRY_BASE_SECONDS
_LOCAL_REPLY_RETRY_MAX_SECONDS = _cloud_queue._LOCAL_REPLY_RETRY_MAX_SECONDS
_LocalReplyQueue = _cloud_queue._LocalReplyQueue
_open_local_reply_db = _cloud_queue._open_local_reply_db
_expire_local_reply_receipts = _cloud_queue._expire_local_reply_receipts
_initialize_local_reply_db = _cloud_queue._initialize_local_reply_db
_enqueue_local_reply = _cloud_queue._enqueue_local_reply
_next_local_reply = _cloud_queue._next_local_reply
_local_reply_by_id = _cloud_queue._local_reply_by_id
_claim_local_reply_send = _cloud_queue._claim_local_reply_send

async def _resume_local_replies(queue: _LocalReplyQueue, responder) -> None:
    await _cloud_queue.resume_local_replies(
        queue,
        responder,
        store_message=_store_message,
        answer_then_send=_answer_then_send,
        logger=_LOGGER,
    )

_KNOWN_WECHAT_TYPES = _cloud_support._KNOWN_WECHAT_TYPES
_safe_msg_type = _cloud_support._safe_msg_type
_extract_wx_headers = _cloud_support._extract_wx_headers

def _build_forward_envelope(
    *,
    raw_body: bytes,
    parsed: _ParsedCallback,
    cloud_push: bool,
    request: Request,
) -> dict[str, object]:
    return _cloud_support._build_forward_envelope(
        raw_body=raw_body,
        parsed=parsed,
        cloud_push=cloud_push,
        request=request,
        extract_wx_headers=_extract_wx_headers,
    )

def _send_forward_heartbeat(url: str, token: str) -> None:
    _cloud_forward.send_forward_heartbeat(
        url,
        token,
        urlopen=_forward_urlopen,
        timeout=_FORWARD_TIMEOUT_SECONDS,
        logger=_LOGGER,
    )

async def _run_forward_heartbeat(stop: asyncio.Event) -> None:
    await _cloud_forward.run_forward_heartbeat(
        stop,
        forward_url=_FORWARD_URL,
        forward_token=_FORWARD_TOKEN,
        interval_seconds=_FORWARD_HEARTBEAT_INTERVAL_SECONDS,
        send_heartbeat=_send_forward_heartbeat,
    )

_FORWARD_DEFINITE_REJECTION_STATUSES = frozenset({400, 401, 403, 404, 405, 413, 422})

def _forward_callback(envelope: dict[str, object]) -> tuple[bool | None, dict[str, object] | None]:
    return _cloud_forward.forward_callback(
        envelope,
        target_url=_validate_forward_url(_FORWARD_URL),
        forward_token=_FORWARD_TOKEN,
        urlopen=_forward_urlopen,
        timeout=_FORWARD_TIMEOUT_SECONDS,
        max_bytes=MAX_UPSTREAM_JSON_BYTES,
        read_bounded_response=_read_bounded_response,
        definite_rejection_statuses=_FORWARD_DEFINITE_REJECTION_STATUSES,
        safe_msg_type=_safe_msg_type,
        logger=_LOGGER,
        monotonic=time.monotonic,
    )

_read_bounded_body = _cloud_support._read_bounded_body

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

_ForwardAttemptState = _cloud_forward.ForwardAttemptState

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
    return _cloud_forward.begin_forward_attempt(
        message_id,
        _FORWARD_FAIL_COUNTS,
        _FORWARD_FAIL_TRACKER_LOCK,
        max_size=_FORWARD_FAIL_TRACKER_MAX_SIZE,
        receipt_ttl_seconds=_FORWARD_RECEIPT_TTL_SECONDS,
        monotonic=time.monotonic,
    )

def _finish_forward_attempt(
    message_id: str | None,
    outcome: str,
    *,
    can_send_maintenance: bool = False,
) -> int | None:
    return _cloud_forward.finish_forward_attempt(
        message_id,
        outcome,
        _FORWARD_FAIL_COUNTS,
        _FORWARD_FAIL_TRACKER_LOCK,
        fallback_max_retries=_FORWARD_FALLBACK_MAX_RETRIES,
        can_send_maintenance=can_send_maintenance,
        monotonic=time.monotonic,
    )

def _send_forward_maintenance_reply(message_id: str, to_user: str) -> bool:
    return _cloud_forward.send_forward_maintenance_reply(
        message_id,
        to_user,
        _FORWARD_FAIL_COUNTS,
        _FORWARD_FAIL_TRACKER_LOCK,
        send_customer_message=_send_customer_message,
        fallback_reply=_FORWARD_MAINTENANCE_FALLBACK_REPLY,
        logger=_LOGGER,
        monotonic=time.monotonic,
    )

async def _send_forward_test_reply(to_user: str, content: str) -> None:
    await _cloud_forward.send_forward_test_reply(
        to_user, content, send_customer_message=_send_customer_message, logger=_LOGGER
    )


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
