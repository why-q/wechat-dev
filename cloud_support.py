from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import math
import os
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import partial
from ipaddress import IPv6Address, ip_address
from pathlib import Path
from typing import Callable
from urllib.parse import urlencode, urlsplit
from urllib.request import Request as URLRequest

from defusedxml import ElementTree as SafeET
from defusedxml.common import DefusedXmlException
from fastapi import HTTPException, Request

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

def _validate_forward_url(url: str) -> str:
    cleaned = url.strip()
    if not cleaned:
        return ""
    invalid_url = "WECHAT_FORWARD_URL must be a valid http or https URL without credentials"
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in cleaned):
        raise RuntimeError(invalid_url)
    try:
        parsed = urlsplit(cleaned)
        _ = parsed.port
    except ValueError:
        raise RuntimeError(invalid_url) from None
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.netloc
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or "@" in parsed.netloc
    ):
        raise RuntimeError(invalid_url)
    if parsed.scheme == "http" and not _is_loopback_authority(parsed.netloc):
        raise RuntimeError("WECHAT_FORWARD_URL must use HTTPS unless the destination is loopback")
    return cleaned

def _resolve_runtime_modes(forward_url: str, token: str) -> tuple[bool, bool, bool]:
    """Derive relay-only defaults when forwarding to an external backend."""
    relay_only = bool(forward_url)
    cloud_push = not token and _env_flag("WECHAT_CLOUD_PUSH_ENABLED", False)
    auto_reply = _env_flag("WECHAT_AUTO_REPLY_ENABLED", not relay_only)
    dashboard = _env_flag("DASHBOARD_ENABLED", not relay_only)
    return cloud_push, auto_reply, dashboard

def _rag_failure_details(exc: Exception, fallback_code: str) -> tuple[str, str, str]:
    code = getattr(exc, "code", None)
    message = getattr(exc, "public_message", None)
    cause_type = getattr(exc, "cause_type", None)
    if isinstance(code, str) and isinstance(message, str):
        return code, message, cause_type or type(exc).__name__
    return fallback_code, "RAG 查询遇到未分类错误。", type(exc).__name__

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

def limit_customer_message(text: str, max_bytes: int, truncate=_truncate_utf8) -> str:
    if len(text.encode("utf-8")) <= max_bytes:
        return text
    marker = "\n\n可核对来源：\n"
    if marker not in text:
        return truncate(text, max_bytes)
    answer, reference_text = text.split(marker, 1)
    references = reference_text.splitlines()
    footer_budget = max_bytes // 2
    refs_budget = max(0, footer_budget - len(marker.encode("utf-8")))
    per_reference = max(32, refs_budget // max(1, len(references)))
    shortened = []
    for reference in references:
        if len(reference.encode("utf-8")) <= per_reference:
            shortened.append(reference)
            continue
        label, separator, excerpt = reference.partition(" — ")
        if not separator:
            shortened.append(truncate(reference, per_reference))
            continue
        citation = re.match(r"\[\d+\]", label)
        citation_prefix = citation.group(0) if citation else ""
        safe_label = truncate(label, per_reference)
        if citation_prefix and not safe_label.startswith(citation_prefix):
            safe_label = truncate(citation_prefix, per_reference)
            shortened.append(safe_label)
            continue
        excerpt_budget = per_reference - len((safe_label + separator).encode("utf-8"))
        if excerpt_budget >= 6 and excerpt:
            shortened.append(safe_label + separator + truncate(excerpt, excerpt_budget))
        else:
            shortened.append(safe_label)
    footer = marker + "\n".join(shortened)
    if len(footer.encode("utf-8")) > footer_budget:
        footer = truncate(footer, footer_budget)
    answer_budget = max(
        0,
        max_bytes - len(footer.encode("utf-8")),
    )
    return truncate(
        truncate(answer, answer_budget) + footer, max_bytes
    )

_LOCAL_DASHBOARD_DIR = Path(__file__).resolve().parent / "frontend" / "local"
_LOCAL_DASHBOARD_HTML_TEMPLATE = (_LOCAL_DASHBOARD_DIR / "index.html").read_bytes().decode("utf-8")
_LOCAL_DASHBOARD_CSS = (_LOCAL_DASHBOARD_DIR / "dashboard.css").read_bytes().decode("utf-8")
_LOCAL_DASHBOARD_JS = (_LOCAL_DASHBOARD_DIR / "dashboard.js").read_bytes().decode("utf-8")
_DASHBOARD_HTML = (
    _LOCAL_DASHBOARD_HTML_TEMPLATE.replace("{{LOCAL_DASHBOARD_CSS}}", _LOCAL_DASHBOARD_CSS)
    .replace("{{LOCAL_DASHBOARD_JS}}", _LOCAL_DASHBOARD_JS)
)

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

def _parse_cloud_callback_fields(body: bytes, parse_xml=_parse_xml_callback_fields) -> _ParsedCallback | None:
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

    return parse_xml(body, allow_check=True)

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
    extract_wx_headers=_extract_wx_headers,
) -> dict[str, object]:
    wx_headers = extract_wx_headers(request)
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

def _read_bounded_response(response, max_bytes: int) -> bytes:
    raw = response.read(max_bytes + 1)
    if len(raw) > max_bytes:
        raise ValueError(f"upstream response exceeded {max_bytes} bytes")
    return raw

def request_json(
    url: str,
    payload: dict[str, object] | None = None,
    *,
    opener,
    timeout: float,
    max_bytes: int,
    read_response=_read_bounded_response,
) -> dict[str, object]:
    headers = {"Accept": "application/json"}
    data = None
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    request = URLRequest(url, data=data, headers=headers)
    with opener(request, timeout=timeout) as response:
        raw = read_response(response, max_bytes)
        result = json.loads(raw.decode("utf-8"))
    if not isinstance(result, dict):
        raise ValueError("WeChat API returned a non-object response")
    return result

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

def verify_cloud_headers(
    request: Request,
    *,
    expected_source: str,
    expected_env: str,
    expected_appid: str,
    logger,
) -> None:
    checks = (
        ("x-wx-source", expected_source),
        ("x-wx-env", expected_env),
        ("x-wx-appid", expected_appid),
    )
    for header_name, expected in checks:
        if not expected:
            continue
        actual = request.headers.get(header_name, "")
        if not actual or not hmac.compare_digest(actual.encode("utf-8"), expected.encode("utf-8")):
            logger.warning(
                "WeChat cloud callback rejected: reason=header_mismatch header=%s",
                header_name,
            )
            raise HTTPException(403, "invalid cloud push source")

def verify_signature(
    request: Request, *, token: str, signature_max_age_seconds: int, now
) -> None:
    if not token:
        raise HTTPException(503, "signature verification is unavailable")
    fields = [request.query_params.getlist(key) for key in ("timestamp", "nonce", "signature")]
    if any(len(values) != 1 or not values[0] for values in fields):
        raise HTTPException(403, "invalid signature")
    timestamp, nonce, signature = (values[0] for values in fields)
    expected = hashlib.sha1("".join(sorted((token, timestamp, nonce))).encode("utf-8")).hexdigest()
    if not hmac.compare_digest(expected.encode("ascii"), signature.encode("utf-8")):
        raise HTTPException(403, "invalid signature")
    if signature_max_age_seconds > 0:
        if not timestamp.isascii() or not timestamp.isdigit() or len(timestamp) > 15:
            raise HTTPException(403, "invalid signature timestamp")
        if abs(now() - int(timestamp)) > signature_max_age_seconds:
            raise HTTPException(403, "expired signature timestamp")
    if request.query_params.get("encrypt_type") not in (None, "raw"):
        raise HTTPException(400, "only plaintext messages are supported")

def get_access_token(
    access_token,
    expires_at,
    lock,
    *,
    app_id: str,
    app_secret: str,
    request_json,
    monotonic,
    refresh_margin: int,
    credentials_error,
) -> tuple[str, float]:
    with lock:
        if access_token and monotonic() < expires_at:
            return access_token, expires_at
        if not app_id or not app_secret:
            raise credentials_error("WeChat API credentials are unavailable")
        query = urlencode({
            "grant_type": "client_credential",
            "appid": app_id,
            "secret": app_secret,
        })
        result = request_json(f"https://api.weixin.qq.com/cgi-bin/token?{query}")
        errcode = result.get("errcode", 0)
        if isinstance(errcode, bool) or errcode != 0:
            raise ValueError("WeChat access token request was rejected")
        token = result.get("access_token")
        expires_in = result.get("expires_in")
        if not isinstance(token, str) or not token or type(expires_in) is not int or expires_in <= 0:
            raise ValueError("WeChat access token response was incomplete")
        access_token = token
        expires_at = monotonic() + max(
            expires_in - refresh_margin, 1
        )
        return token, expires_at

def send_customer_message(
    to_user: str,
    content: str,
    *,
    before_send: Callable[[], bool] | None = None,
    limit_message,
    resolve_open_api_mode,
    get_access_token,
    request_json,
    invalidate_token,
    retryable_token_errcodes,
    logger,
    monotonic,
) -> bool | None:
    payload = {
        "touser": to_user,
        "msgtype": "text",
        "text": {"content": limit_message(content)},
    }
    use_open_api = resolve_open_api_mode()
    mode = "cloud_open_api" if use_open_api else "access_token_api"
    request_started_at = monotonic()
    logger.info("WeChat customer message request started: mode=%s", mode)
    max_attempts = 1 if use_open_api else 2
    result: dict[str, object] = {}
    for attempt in range(max_attempts):
        access_token = ""
        send_started = False
        try:
            if use_open_api:
                url = "http://api.weixin.qq.com/cgi-bin/message/custom/send"
            else:
                access_token = get_access_token()
                query = urlencode({"access_token": access_token})
                url = f"https://api.weixin.qq.com/cgi-bin/message/custom/send?{query}"
            if attempt == 0 and before_send is not None and not before_send():
                return False
            send_started = True
            result = request_json(url, payload)
        except Exception as exc:
            logger.warning(
                "WeChat delayed reply failed: reason=api_request_error mode=%s error_type=%s duration_ms=%d",
                mode,
                type(exc).__name__,
                round((monotonic() - request_started_at) * 1000),
            )
            return None if send_started else False
        errcode = result.get("errcode")
        if (
            not use_open_api
            and type(errcode) is int
            and errcode in retryable_token_errcodes
            and attempt == 0
        ):
            invalidate_token(access_token)
            continue
        break
    errcode = result.get("errcode")
    if type(errcode) is not int or errcode != 0:
        duration_ms = round((monotonic() - request_started_at) * 1000)
        if type(errcode) is int:
            logger.warning(
                "WeChat delayed reply failed: mode=%s errcode=%d reason=wechat_api_rejected duration_ms=%d",
                mode,
                errcode,
                duration_ms,
            )
            return False
        logger.warning(
            "WeChat delayed reply failed: reason=invalid_errcode mode=%s duration_ms=%d",
            mode,
            duration_ms,
        )
        return None
    logger.info(
        "WeChat customer message API accepted: errcode=0 mode=%s duration_ms=%d",
        mode,
        round((monotonic() - request_started_at) * 1000),
    )
    return True

async def answer_then_send(
    responder,
    question: str,
    to_user: str,
    record_id: int,
    *,
    before_send: Callable[[], bool] | None = None,
    limit_message,
    rag_failure_details,
    error_reply: str,
    send_customer_message,
    set_message_result,
    logger,
    monotonic,
) -> None:
    started_at = monotonic()
    logger.info("WeChat reply task started: record_id=%d", record_id)
    try:
        logger.info("RAG reply generation started: record_id=%d", record_id)
        try:
            reply = limit_message(
                await asyncio.to_thread(responder.answer, question)
            )
        except Exception as exc:
            code, _, error_type = rag_failure_details(exc, "rag_query_unexpected_error")
            logger.warning(
                "RAG response unavailable: code=%s error_type=%s record_id=%d",
                code,
                error_type,
                record_id,
            )
            reply = error_reply
        else:
            logger.info(
                "RAG reply generation completed: record_id=%d duration_ms=%d",
                record_id,
                round((monotonic() - started_at) * 1000),
            )

        logger.info("WeChat reply send started: record_id=%d", record_id)
        send = send_customer_message
        if before_send is not None:
            send = partial(send, before_send=before_send)
        try:
            sent = await asyncio.to_thread(send, to_user, reply)
        except Exception as exc:
            logger.warning(
                "WeChat reply failed: reason=worker_error error_type=%s record_id=%d",
                type(exc).__name__,
                record_id,
            )
            sent = False
        status = "unknown" if sent is None else "accepted" if sent else "failed"
        set_message_result(record_id, reply, status)
        logger.info(
            "WeChat reply task finished: status=%s record_id=%d duration_ms=%d",
            status,
            record_id,
            round((monotonic() - started_at) * 1000),
        )
    except asyncio.CancelledError:
        logger.warning(
            "WeChat reply task cancelled: record_id=%d duration_ms=%d",
            record_id,
            round((monotonic() - started_at) * 1000),
        )
        raise
