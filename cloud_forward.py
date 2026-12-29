from __future__ import annotations

import asyncio
import json
import os
import time
from dataclasses import dataclass
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request as URLRequest

from fastapi import HTTPException

def send_forward_heartbeat(url: str, token: str, *, urlopen, timeout: float, logger) -> None:
    try:
        request = URLRequest(
            url, data=b"", headers={"Authorization": f"Bearer {token}"}, method="POST"
        )
        try:
            response = urlopen(request, timeout=timeout)
        except HTTPError as exc:
            response = exc
        with response:
            status = response.status
    except Exception:
        logger.warning("WeChat forward heartbeat failed")
        return
    if status != 204:
        logger.warning("WeChat forward heartbeat failed: status=%d", status)

async def run_forward_heartbeat(
    stop: asyncio.Event,
    *,
    forward_url: str,
    forward_token: str,
    interval_seconds: float,
    send_heartbeat,
) -> None:
    url = urlsplit(forward_url)._replace(path="/relay/heartbeat", query="", fragment="").geturl()
    token = forward_token
    loop = asyncio.get_running_loop()
    while not stop.is_set():
        deadline = loop.time() + interval_seconds
        await asyncio.to_thread(send_heartbeat, url, token)
        try:
            async with asyncio.timeout_at(deadline):
                await stop.wait()
        except TimeoutError:
            pass

def forward_callback(
    envelope: dict[str, object],
    *,
    target_url: str,
    forward_token: str,
    urlopen,
    timeout: float,
    max_bytes: int,
    read_bounded_response,
    definite_rejection_statuses,
    safe_msg_type,
    logger,
    monotonic=time.monotonic,
) -> tuple[bool | None, dict[str, object] | None]:
    if not target_url:
        return True, None
    safe_type = safe_msg_type(str(envelope.get("msg_type", "")))
    transport = "cloud" if envelope.get("transport") == "cloud" else "signed"
    started_at = monotonic()
    logger.info("WeChat callback forward started: type=%s transport=%s", safe_type, transport)

    headers = {
        "Content-Type": "application/json; charset=utf-8",
        "Accept": "application/json",
        "User-Agent": "WeChatRelay/1.0",
    }
    if forward_token:
        headers["Authorization"] = f"Bearer {forward_token}"
    data = json.dumps(envelope, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    req = URLRequest(target_url, data=data, headers=headers, method="POST")
    try:
        with urlopen(req, timeout=timeout) as response:
            status = getattr(response, "status", 200)
            response_body = read_bounded_response(response, max_bytes)
    except HTTPError as exc:
        duration_ms = round((monotonic() - started_at) * 1000)
        logger.warning(
            "WeChat callback forward failed: status=%d error_type=HTTPError duration_ms=%d",
            exc.code,
            duration_ms,
        )
        return (False if exc.code in definite_rejection_statuses else None), None
    except URLError as exc:
        duration_ms = round((monotonic() - started_at) * 1000)
        reason = exc.reason
        reason_type = type(reason).__name__ if reason is not None else "unknown"
        reason_errno = getattr(reason, "errno", None)
        logger.warning(
            "WeChat callback forward failed: status=none error_type=URLError reason_type=%s errno=%s duration_ms=%d",
            reason_type,
            reason_errno if type(reason_errno) is int else "-",
            duration_ms,
        )
        return None, None
    except Exception as exc:
        duration_ms = round((monotonic() - started_at) * 1000)
        logger.warning(
            "WeChat callback forward failed: status=none error_type=%s duration_ms=%d",
            type(exc).__name__,
            duration_ms,
        )
        return None, None

    duration_ms = round((monotonic() - started_at) * 1000)
    if not (200 <= status < 300):
        logger.warning(
            "WeChat callback forward failed: status=%d error_type=UnexpectedStatus duration_ms=%d",
            status,
            duration_ms,
        )
        return (False if status in definite_rejection_statuses else None), None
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
        logger.warning(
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
        logger.warning(
            "WeChat callback forward uncertain: status=%d error_type=InvalidReceipt duration_ms=%d",
            status,
            duration_ms,
        )
        return None, None
    logger.info(
        "WeChat callback forward succeeded: status=%d duration_ms=%d",
        status,
        duration_ms,
    )
    return True, parsed_response

@dataclass
class ForwardAttemptState:
    failures: int = 0
    in_flight: int = 0
    unknown: bool = False
    accepted: bool = False
    maintenance: str | None = None
    finished_at: float = 0.0

def begin_forward_attempt(
    message_id: str | None,
    failure_counts,
    lock,
    *,
    max_size: int,
    receipt_ttl_seconds: int,
    monotonic=time.monotonic,
) -> bool | None:
    key = (message_id or "").strip()
    if not key:
        return None
    with lock:
        state = failure_counts.get(key)
        if state is not None:
            failure_counts.move_to_end(key)
            if state.accepted or state.maintenance == "sent":
                return False
            if state.in_flight or state.maintenance is not None:
                raise HTTPException(502, "callback receipt not confirmed")
            state.in_flight = 1
            return True
        if len(failure_counts) >= max_size:
            cutoff = monotonic() - receipt_ttl_seconds
            for old_key, old_state in failure_counts.items():
                if old_state.in_flight or old_state.maintenance == "sending":
                    continue
                protected = old_state.unknown or old_state.accepted or old_state.maintenance is not None
                if not protected or old_state.finished_at <= cutoff:
                    del failure_counts[old_key]
                    break
            else:
                return None
        failure_counts[key] = ForwardAttemptState(in_flight=1)
        return True

def finish_forward_attempt(
    message_id: str | None,
    outcome: str,
    failure_counts,
    lock,
    *,
    fallback_max_retries: int,
    can_send_maintenance: bool = False,
    monotonic=time.monotonic,
) -> int | None:
    key = (message_id or "").strip()
    if not key:
        return None
    with lock:
        state = failure_counts.get(key)
        if state is None:
            return None
        state.in_flight -= 1
        state.finished_at = monotonic()
        failure_counts.move_to_end(key)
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
            state.failures >= fallback_max_retries
            and can_send_maintenance
            and not state.in_flight
        ):
            state.maintenance = "sending"
            return state.failures
        return None

def send_forward_maintenance_reply(
    message_id: str,
    to_user: str,
    failure_counts,
    lock,
    *,
    send_customer_message,
    fallback_reply: str,
    logger,
    monotonic=time.monotonic,
) -> bool:
    reply_text = (
        os.environ.get("WECHAT_MAINTENANCE_FALLBACK_REPLY", "").strip()
        or fallback_reply
    )
    sent = None
    try:
        sent = send_customer_message(to_user, reply_text)
    except Exception as exc:
        logger.warning(
            "WeChat forward maintenance fallback failed: error_type=%s",
            type(exc).__name__,
        )
    finally:
        key = message_id.strip()
        with lock:
            state = failure_counts[key]
            if sent is False:
                state.maintenance = None
            else:
                state.maintenance = "sent" if sent is True else "unknown"
            state.finished_at = monotonic()
            failure_counts.move_to_end(key)
    logger.info(
        "WeChat forward maintenance fallback finished: sent=%s",
        "unknown" if sent is None else str(sent).lower(),
    )
    return sent is True

async def send_forward_test_reply(to_user: str, content: str, *, send_customer_message, logger) -> None:
    try:
        sent = await asyncio.to_thread(send_customer_message, to_user, content)
    except Exception as exc:
        logger.warning(
            "WeChat forward test reply failed: error_type=%s",
            type(exc).__name__,
        )
        return
    logger.info("WeChat forward test reply finished: sent=%s", str(sent).lower())
