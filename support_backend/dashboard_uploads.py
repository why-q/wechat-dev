"""Dashboard uploads helpers."""

from __future__ import annotations

from email.parser import BytesHeaderParser
from fastapi.responses import JSONResponse
from frontend.dashboard_admin_views import (
    _LIBRARIAN_RESULT_NOTICES,
)
from .dashboard_page_support import _MAX_UPLOAD_REQUEST_BYTES
from .dashboard_csp import _SECURITY_HEADERS
from .dashboard_request_utils import (
    _read_form,
    _redirect_librarian,
)
import asyncio
import base64
import binascii
import quopri
from email.policy import default as email_default_policy

from typing import Any
from collections.abc import (
    Callable,
    Mapping,
)
from fastapi import Request
from fastapi.responses import Response
from .db import SupportStore

_MAX_MULTIPART_PARTS = 256

_MAX_MULTIPART_PART_HEADER_BYTES = 64 * 1024

def _extract_multipart_boundary(content_type: str) -> bytes | None:
    """Extract RFC 2046 boundary bytes from a ``multipart/form-data`` Content-Type header."""
    raw_ct = (content_type or "").strip()
    if not raw_ct or "\r" in raw_ct or "\n" in raw_ct:
        return None
    if not raw_ct.lower().startswith("multipart/form-data"):
        return None
    try:
        header_msg = BytesHeaderParser(policy=email_default_policy).parsebytes(
            f"Content-Type: {raw_ct}\r\nMIME-Version: 1.0\r\n\r\n".encode("latin-1")
        )
        if header_msg.get_content_type() != "multipart/form-data":
            return None
        boundary = header_msg.get_boundary()
    except Exception:
        return None
    if (
        not isinstance(boundary, str)
        or not boundary
        or not boundary.strip()
        or "\r" in boundary
        or "\n" in boundary
    ):
        return None
    try:
        return boundary.encode("latin-1")
    except UnicodeEncodeError:
        return None

def _match_multipart_delimiter_tail(
    body: bytearray, after_delim: int, body_len: int
) -> tuple[str | None, int]:
    """Classify bytes immediately following ``--<boundary>`` as ``'part'``, ``'close'``, or ``None``."""
    if after_delim + 2 <= body_len and body[after_delim] == 45 and body[after_delim + 1] == 45:
        pos = after_delim + 2
        while pos < body_len and body[pos] in (32, 9):
            pos += 1
        if (
            pos == body_len
            or body[pos] == 10
            or (body[pos] == 13 and (pos + 1 == body_len or body[pos + 1] == 10))
        ):
            return "close", pos
        return None, -1
    pos = after_delim
    while pos < body_len and body[pos] in (32, 9):
        pos += 1
    if pos + 1 < body_len and body[pos] == 13 and body[pos + 1] == 10:
        return "part", pos + 2
    if pos < body_len and body[pos] == 10:
        return "part", pos + 1
    return None, -1

def _decode_multipart_payload(part_view: memoryview, cte: str) -> bytes | None:
    if cte == "base64":
        compact = part_view.tobytes().translate(None, b" \t\r\n")
        try:
            return base64.b64decode(compact, validate=True)
        except (binascii.Error, ValueError):
            return None
    if cte == "quoted-printable":
        return quopri.decodestring(part_view.tobytes())
    return part_view.tobytes()

def _parse_multipart_body(
    body: bytearray,
    boundary: bytes,
    *,
    file_field: str | None = None,
) -> tuple[dict[str, str], list[tuple[str, bytes]], int]:
    """Scan a buffered ``multipart/form-data`` payload directly in bytes without decoding bodies to ``str``."""
    delimiter = b"--" + boundary
    delim_len = len(delimiter)
    nl_delim = b"\n" + delimiter
    body_len = len(body)
    header_parser = BytesHeaderParser(policy=email_default_policy)

    mv = memoryview(body)
    try:
        search_pos = 0
        part_start = -1
        while True:
            idx = body.find(delimiter, search_pos)
            if idx == -1:
                return {}, [], 400
            if idx == 0 or body[idx - 1] == 10:
                kind, next_pos = _match_multipart_delimiter_tail(body, idx + delim_len, body_len)
                if kind == "part":
                    part_start = next_pos
                    break
                if kind == "close":
                    return {}, [], 400
            search_pos = idx + 1

        fields: dict[str, str] = {}
        uploads: list[tuple[str, bytes]] = []
        parts_seen = 0

        while True:
            parts_seen += 1
            if parts_seen > _MAX_MULTIPART_PARTS or part_start >= body_len:
                return {}, [], 400

            if part_start + 1 < body_len and body[part_start] == 13 and body[part_start + 1] == 10:
                header_end = part_start
                payload_start = part_start + 2
            elif body[part_start] == 10:
                header_end = part_start
                payload_start = part_start + 1
            else:
                header_limit = min(body_len, part_start + _MAX_MULTIPART_PART_HEADER_BYTES)
                crlf_sep = body.find(b"\r\n\r\n", part_start, header_limit)
                lf_sep = body.find(b"\n\n", part_start, header_limit)
                if crlf_sep != -1 and (lf_sep == -1 or crlf_sep < lf_sep):
                    header_end = crlf_sep
                    payload_start = crlf_sep + 4
                elif lf_sep != -1:
                    header_end = lf_sep
                    payload_start = lf_sep + 2
                else:
                    return {}, [], 400

                hdr_scan = part_start - 1
                while True:
                    d_nl = body.find(nl_delim, hdr_scan, header_end)
                    if d_nl == -1:
                        break
                    d_kind, _ = _match_multipart_delimiter_tail(body, d_nl + 1 + delim_len, body_len)
                    if d_kind is not None:
                        return {}, [], 400
                    hdr_scan = d_nl + 1

            scan_pos = payload_start - 1
            next_kind: str | None = None
            next_pos = -1
            payload_end = -1
            while True:
                nl_idx = body.find(nl_delim, scan_pos)
                if nl_idx == -1:
                    return {}, [], 400
                cand_kind, cand_next = _match_multipart_delimiter_tail(
                    body, nl_idx + 1 + delim_len, body_len
                )
                if cand_kind is not None:
                    next_kind = cand_kind
                    next_pos = cand_next
                    if nl_idx < payload_start:
                        payload_end = payload_start
                    elif nl_idx > payload_start and body[nl_idx - 1] == 13:
                        payload_end = nl_idx - 1
                    else:
                        payload_end = nl_idx
                    break
                scan_pos = nl_idx + 1

            if header_end > part_start:
                try:
                    part_headers = header_parser.parsebytes(mv[part_start:header_end].tobytes() + b"\r\n")
                    field_name = part_headers.get_param("name", header="content-disposition")
                    filename = part_headers.get_filename()
                    cte = str(part_headers.get("content-transfer-encoding") or "").strip().lower()
                except Exception:
                    return {}, [], 400
                if isinstance(field_name, str) and field_name:
                    if not (filename is not None and file_field is not None and field_name != file_field):
                        payload_bytes = _decode_multipart_payload(mv[payload_start:payload_end], cte)
                        if payload_bytes is None:
                            return {}, [], 400
                        if filename is not None:
                            if filename.strip() or payload_bytes:
                                uploads.append((filename, payload_bytes))
                        else:
                            fields[field_name] = payload_bytes.decode("utf-8", errors="replace").strip()

            if next_kind == "close":
                return fields, uploads, 200
            part_start = next_pos
    finally:
        mv.release()
        body.clear()

async def _read_multipart_uploads(
    request: Request,
    *,
    max_bytes: int = _MAX_UPLOAD_REQUEST_BYTES,
    file_field: str | None = None,
) -> tuple[dict[str, str], list[tuple[str, bytes]], int]:
    """Parse ``multipart/form-data`` via binary boundary scanning with strict size cap."""
    boundary = _extract_multipart_boundary(request.headers.get("content-type", ""))
    if boundary is None:
        return {}, [], 400
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > max_bytes:
            body.clear()
            return {}, [], 413
        body.extend(chunk)
    if not body:
        return {}, [], 400
    from . import dashboard as compat_dashboard

    return await asyncio.to_thread(
        compat_dashboard._parse_multipart_body,
        body,
        boundary,
        file_field=file_field,
    )

async def _parse_librarian_reply_submission(
    request: Request,
) -> tuple[dict[str, str], list[tuple[str, bytes]], int]:
    """Parse either urlencoded or multipart librarian reply submission (zero or more `reply_image` files)."""
    from . import dashboard as compat_dashboard

    content_type = (request.headers.get("content-type") or "").strip().lower()
    if content_type.startswith("multipart/form-data"):
        fields, uploads, status = await _read_multipart_uploads(
            request,
            max_bytes=compat_dashboard._MAX_REPLY_MULTIPART_BYTES,
            file_field="reply_image",
        )
        if status != 200:
            return {}, [], status
        image_uploads: list[tuple[str, bytes]] = []
        for idx, (filename, payload_bytes) in enumerate(uploads, start=1):
            if payload_bytes:
                clean_name = (filename or "").strip() or f"reply-{idx}.png"
                image_uploads.append((clean_name, payload_bytes))
        return fields, image_uploads, 200

    form = await _read_form(request, max_bytes=16384, max_fields=16)
    if form is None:
        return {}, [], 400
    return form, [], 200

_LIBRARIAN_REPLY_JSON_STATUS_MAP: dict[str, int] = {
    "replied": 200,
    "replied-campus-pending": 200,
    "reply-stale": 409,
    "reply-sent-followup": 200,
    "reply-sent-closed": 200,
    "invalid": 400,
    "image-invalid": 400,
    "too-many-images": 400,
    "not-found": 404,
    "quota-blocked": 409,
    "quota-insufficient": 409,
    "image-too-large": 413,
    "send-failed": 502,
    "send-unknown": 502,
    "partial-sent": 502,
}


def _librarian_reply_response(
    code: str,
    *,
    wants_json: bool,
    redir_kw: Mapping[str, Any],
    message_override: str = "",
) -> Response:
    if not wants_json:
        return _redirect_librarian(code, **redir_kw)
    msg, kind = _LIBRARIAN_RESULT_NOTICES.get(code, ("操作已完成。", "info"))
    if message_override:
        msg = message_override
    status_code = _LIBRARIAN_REPLY_JSON_STATUS_MAP.get(code, 400)
    return JSONResponse(
        {
            "ok": status_code == 200,
            "result": code,
            "message": msg,
            "kind": kind,
        },
        status_code=status_code,
        headers=_SECURITY_HEADERS,
    )

def _librarian_delivery_error(delivery: Mapping[str, Any], reply_result: Callable[..., Response]) -> Response:
    if delivery.get("unknown_count") or delivery.get("status") == "unknown":
        return reply_result("send-unknown")
    if delivery.get("partial_sent"):
        return reply_result(
            "partial-sent",
            message_override=f"已成功发送 {delivery['sent_count']}/{delivery['expected_count']} 条回复，其余内容发送失败，请稍后单独补发。",
        )
    return reply_result("send-failed")

def _librarian_reply_success_code(store: SupportStore, case_id: int | None) -> str:
    case = store.get_staff_case_target(case_id) if case_id is not None else None
    if case:
        if case["status"] == "closed":
            return "reply-sent-closed"
        if case["status"] == "open" and case["needs_campus"] and not case["campus"]:
            return "replied-campus-pending"
        if case["status"] == "open":
            return "reply-sent-followup"
    return "replied"
