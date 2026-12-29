from __future__ import annotations

import asyncio
import hmac
import json
import logging
import math
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from fastapi import BackgroundTasks, FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse

from support_backend import ArticleArchiveStore, SupportPipeline
from support_backend.articles import ArticleArchiveError
from support_backend.relay_client import WeChatCredentialsMissingError, WeChatTransportError
from support_backend.relay_event_store import RelayEventStoreCore
from support_backend.runtime_logs import log_debug, log_error, log_info, log_warning
from support_backend.shared import mask_reader_id, safe_token as _safe_token, wechat_delivery_reason

MAX_WECHAT_ENVELOPE_BYTES = 2 * 1024 * 1024
MAX_TEST_REPLY_CHARS = 2000
MAX_USER_ID_CHARS = 128
MAX_CASE_SUMMARY_CHARS = 512
MAX_CASE_MESSAGE_CHARS = 4096
HEADERS = {"Cache-Control": "no-store"}
LOGGER = logging.getLogger("uvicorn.error")


@dataclass(frozen=True)
class RelayRouteHooks:
    cloud_echo_text: Callable[[], str]
    direct_echo_text: Callable[[], str]
    send_text: Callable[[str, str], dict[str, object]]
    _get_article_store: Callable[[FastAPI], ArticleArchiveStore]
    _get_store: Callable[[FastAPI], RelayEventStoreCore]
    _get_support_pipeline: Callable[[FastAPI], SupportPipeline | None]
    _read_json_object: Callable[..., Awaitable[dict[str, Any]]]
    _require_authed_pipeline: Callable[[Request], SupportPipeline]
    _require_support_pipeline: Callable[[FastAPI], SupportPipeline]
    _run_direct_echo: Callable[[int, str, str], Awaitable[None]]
    _verify_bearer_token: Callable[..., None]
    _verify_cloud_headers: Callable[[dict[str, Any]], None]


_route_hooks: RelayRouteHooks | None = None


def configure_hooks(hooks: RelayRouteHooks) -> None:
    global _route_hooks
    _route_hooks = hooks


def get_hooks() -> RelayRouteHooks:
    if _route_hooks is None:
        raise RuntimeError("relay route hooks were not configured")
    return _route_hooks


async def run_direct_echo(
    seq: int,
    to_user: str,
    text: str,
    *,
    send_text: Callable[[str, str], dict[str, object]],
    logger: logging.Logger,
) -> None:
    try:
        result = await asyncio.to_thread(send_text, to_user, text)
    except WeChatCredentialsMissingError:
        logger.warning("Relay direct echo skipped: seq=%d reason=missing_credentials", seq)
        return
    except WeChatTransportError as exc:
        logger.warning("Relay direct echo failed: seq=%d reason=%s", seq, str(exc) or "transport_error")
        return
    logger.info(
        "Relay direct echo finished: seq=%d ok=%s errcode=%d duration_ms=%d",
        seq,
        str(result["ok"]).lower(),
        result["errcode"],
        result["duration_ms"],
    )


async def read_json_object(
    request: Request,
    *,
    allow_empty: bool = False,
    max_bytes: int,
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


def verify_cloud_headers(
    payload: dict[str, Any],
    *,
    expected_source: str,
    expected_env: str,
    expected_appid: str,
    log_warning: Callable[..., None],
    logger: logging.Logger,
) -> None:
    checks = (
        ("x-wx-source", expected_source),
        ("x-wx-env", expected_env),
        ("x-wx-appid", expected_appid),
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
            logger.warning(
                "Relay cloud callback rejected: reason=header_mismatch header=%s",
                header_name,
                extra={"_runtime_log_recorded": True},
            )
            raise HTTPException(403, "invalid cloud push source")


async def receive_cloud_heartbeat(deps: RelayRouteHooks, request: Request) -> Response:
    deps._verify_bearer_token(request, scope="ingest")
    store = deps._require_support_pipeline(request.app).store
    await asyncio.to_thread(store.record_cloud_heartbeat)
    return Response(status_code=204, headers=HEADERS)


async def receive_forwarded_wechat(
    deps: RelayRouteHooks, request: Request, background_tasks: BackgroundTasks
) -> JSONResponse:
    deps._verify_bearer_token(request, scope="ingest")
    payload = await deps._read_json_object(request, max_bytes=MAX_WECHAT_ENVELOPE_BYTES)
    deps._verify_cloud_headers(payload)

    msg_type = payload.get("msg_type")
    if not isinstance(msg_type, str) or not msg_type.strip():
        raise HTTPException(422, "msg_type must be a non-empty string")

    client_ip = request.client.host if request.client else ""
    store = deps._get_store(request.app)
    pipeline = deps._get_support_pipeline(request.app)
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
    LOGGER.info(
        "Relay event accepted: seq=%d relay_seq=%d msg_type=%s transport=%s duplicate=%s wx_source=%s",
        log_seq,
        relay_seq,
        safe_msg_type,
        safe_transport,
        str(duplicate).lower(),
        wx_source or "-",
        extra={"_runtime_log_recorded": True},
    )

    if not duplicate and msg_type == "text" and deps.direct_echo_text() and from_user:
        background_tasks.add_task(deps._run_direct_echo, log_seq, from_user, deps.direct_echo_text())

    response_payload: dict[str, Any] = {
        "ok": True,
        "accepted": True,
        "duplicate": duplicate,
        "seq": relay_seq,
    }
    if not duplicate and msg_type == "text" and deps.cloud_echo_text():
        response_payload["cloud_test_reply"] = deps.cloud_echo_text()
    return JSONResponse(response_payload, headers=HEADERS)


async def list_forwarded_events(
    deps: RelayRouteHooks, request: Request, limit: int = Query(default=20, ge=1, le=100)
) -> JSONResponse:
    deps._verify_bearer_token(request, scope="admin")
    store = deps._get_store(request.app)
    events = await asyncio.to_thread(store.recent_events, limit=limit)
    return JSONResponse({"count": len(events), "events": events}, headers=HEADERS)


async def send_test_reply(deps: RelayRouteHooks, request: Request) -> JSONResponse:
    deps._verify_bearer_token(request, scope="admin")
    payload = await deps._read_json_object(request)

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
        event = await asyncio.to_thread(deps._get_store(request.app).get_event, seq)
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

    pipeline = deps._get_support_pipeline(request.app)
    support_store_ref = pipeline.store if pipeline is not None else None
    try:
        result = await asyncio.to_thread(deps.send_text, target_user, text)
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
        LOGGER.warning(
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
    LOGGER.info(
        "Relay send-test finished: seq=%s ok=%s errcode=%d duration_ms=%d",
        resolved_seq if resolved_seq is not None else "-",
        str(result["ok"]).lower(),
        result["errcode"],
        result["duration_ms"],
        extra={"_runtime_log_recorded": True},
    )
    return JSONResponse({"seq": resolved_seq, **result}, headers=HEADERS)


async def support_overview(deps: RelayRouteHooks, request: Request) -> JSONResponse:
    pipeline = deps._require_authed_pipeline(request)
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
        headers=HEADERS,
    )


async def list_support_allowlist(
    deps: RelayRouteHooks, request: Request, limit: int = Query(default=200, ge=1, le=200)
) -> JSONResponse:
    pipeline = deps._require_authed_pipeline(request)
    entries = await asyncio.to_thread(pipeline.store.list_allowlist, limit=limit)
    return JSONResponse(
        {
            "static_count": len(
                await asyncio.to_thread(pipeline.store.active_static_readers, pipeline.auto_reply_allowlist)
            ),
            "count": len(entries),
            "gray_enroll_enabled": bool(pipeline.gray_enroll_keyword),
            "entries": entries,
        },
        headers=HEADERS,
    )


async def remove_support_allowlist(deps: RelayRouteHooks, request: Request) -> JSONResponse:
    pipeline = deps._require_authed_pipeline(request)
    payload = await deps._read_json_object(request)
    reader_id = payload.get("reader_id")
    if not isinstance(reader_id, str) or not reader_id.strip():
        raise HTTPException(422, "reader_id must be a non-empty string")
    raw_account = payload.get("account_id")
    account_id = raw_account.strip() if isinstance(raw_account, str) and raw_account.strip() else None
    removed = await asyncio.to_thread(
        pipeline.store.remove_allowlist, reader_id.strip(), account_id=account_id
    )
    return JSONResponse({"removed": removed}, headers=HEADERS)


async def clear_support_allowlist(deps: RelayRouteHooks, request: Request) -> JSONResponse:
    pipeline = deps._require_authed_pipeline(request)
    removed = await asyncio.to_thread(pipeline.store.clear_allowlist)
    return JSONResponse({"removed": removed}, headers=HEADERS)


async def list_support_events(
    deps: RelayRouteHooks,
    request: Request,
    limit: int = Query(default=20, ge=1, le=200),
    category: str | None = Query(default=None),
) -> JSONResponse:
    pipeline = deps._require_authed_pipeline(request)
    events = await asyncio.to_thread(pipeline.store.list_events, limit=limit, category=category)
    return JSONResponse({"count": len(events), "events": events}, headers=HEADERS)


async def list_support_batches(
    deps: RelayRouteHooks,
    request: Request,
    limit: int = Query(default=20, ge=1, le=200),
    status: str | None = Query(default=None),
) -> JSONResponse:
    pipeline = deps._require_authed_pipeline(request)
    batches = await asyncio.to_thread(pipeline.store.list_batches, limit=limit, status=status)
    return JSONResponse({"count": len(batches), "batches": batches}, headers=HEADERS)


async def list_support_feedbacks(
    deps: RelayRouteHooks, request: Request, limit: int = Query(default=20, ge=1, le=200)
) -> JSONResponse:
    pipeline = deps._require_authed_pipeline(request)
    feedbacks = await asyncio.to_thread(pipeline.store.list_feedbacks, limit=limit)
    return JSONResponse({"count": len(feedbacks), "feedbacks": feedbacks}, headers=HEADERS)


async def list_support_cases(
    deps: RelayRouteHooks,
    request: Request,
    limit: int = Query(default=20, ge=1, le=200),
    status: str | None = Query(default=None),
    cursor: str | None = Query(default=None, max_length=80),
) -> JSONResponse:
    """Pass `next_cursor` as `cursor` with the same status filter until it is null."""
    pipeline = deps._require_authed_pipeline(request)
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
    return JSONResponse({"count": len(cases), "cases": cases, "next_cursor": next_cursor}, headers=HEADERS)


async def create_support_case(deps: RelayRouteHooks, request: Request) -> JSONResponse:
    pipeline = deps._require_authed_pipeline(request)
    payload = await deps._read_json_object(request)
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
    return JSONResponse({"case": created.to_dict()}, headers=HEADERS)


async def close_support_case(deps: RelayRouteHooks, request: Request, case_id: int) -> JSONResponse:
    pipeline = deps._require_authed_pipeline(request)
    if case_id < 1 or case_id > (2**63 - 1):
        raise HTTPException(404, "staff case not found")
    payload = await deps._read_json_object(request, allow_empty=True)
    resolution_note = payload.get("resolution_note") if isinstance(payload.get("resolution_note"), str) else ""
    closed = await asyncio.to_thread(
        pipeline.store.close_staff_case, case_id, resolution_note=resolution_note
    )
    if closed is None:
        raise HTTPException(404, "staff case not found")
    return JSONResponse({"case": closed.to_dict()}, headers=HEADERS)


async def list_support_replies(
    deps: RelayRouteHooks, request: Request, limit: int = Query(default=20, ge=1, le=200)
) -> JSONResponse:
    pipeline = deps._require_authed_pipeline(request)
    replies = await asyncio.to_thread(pipeline.store.list_outbound_replies, limit=limit)
    return JSONResponse({"count": len(replies), "replies": replies}, headers=HEADERS)


async def flush_due_support_batches(deps: RelayRouteHooks, request: Request) -> JSONResponse:
    pipeline = deps._require_authed_pipeline(request)
    outcomes = await pipeline.flush_due_now()
    return JSONResponse(
        {
            "flushed_count": len(outcomes),
            "outcomes": [item.to_dict() for item in outcomes],
        },
        headers=HEADERS,
    )


async def purge_expired_support_events(deps: RelayRouteHooks, request: Request) -> JSONResponse:
    pipeline = deps._require_authed_pipeline(request)
    deleted = await pipeline.purge_expired_now()
    if getattr(pipeline, "on_purge", None) is None:
        purged_relay = await asyncio.to_thread(
            deps._get_store(request.app).purge_expired, now_epoch=pipeline.store.now(),
        )
        if purged_relay > 0:
            LOGGER.info("Relay event log compacted: purged_events=%d", purged_relay)
    return JSONResponse(
        {"ok": True, "purged_events": deleted},
        headers=HEADERS,
    )


async def list_support_triage_runs(
    deps: RelayRouteHooks, request: Request, limit: int = Query(default=20, ge=1, le=200)
) -> JSONResponse:
    pipeline = deps._require_authed_pipeline(request)
    runs = await asyncio.to_thread(pipeline.store.list_triage_runs, limit=limit)
    return JSONResponse({"count": len(runs), "runs": runs}, headers=HEADERS)


async def list_archived_articles(
    deps: RelayRouteHooks,
    request: Request,
    limit: int = Query(default=50, ge=1, le=500),
    include_empty: bool = Query(default=True),
) -> JSONResponse:
    deps._verify_bearer_token(request, scope="admin")
    store = deps._get_article_store(request.app)
    try:
        result = await asyncio.to_thread(
            store.list_articles,
            limit=limit,
            include_empty=include_empty,
        )
    except ArticleArchiveError:
        LOGGER.warning("Relay articles list failed: reason=article_manifest_corrupt")
        raise HTTPException(503, "article manifest corrupt", headers=HEADERS) from None
    return JSONResponse(result, headers=HEADERS)


async def list_support_presets(deps: RelayRouteHooks, request: Request) -> JSONResponse:
    deps._require_authed_pipeline(request)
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
    return JSONResponse({"count": len(presets), "presets": presets}, headers=HEADERS)
