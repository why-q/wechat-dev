"""Register dashboard routes for logs in declaration order."""

from __future__ import annotations

from fastapi import APIRouter

from .dashboard_logs_common import DEFAULT_LOG_EXPORT_LIMIT, VALID_LOG_EXPORT_FORMATS
from frontend.dashboard_logs import LOGS_EXTRA_CSS, LOGS_SCRIPT, render_admin_logs_page
from .dashboard_logs_exports import (
    build_log_export_filename,
    format_logs_export,
    serialize_log_item,
)
from fastapi.responses import (
    JSONResponse,
    Response,
)
from fastapi import Request
from .dashboard_csp import (
    _LOGS_SECURITY_HEADERS,
    _SECURITY_HEADERS,
)
from frontend.dashboard_controls import _compact_page_head
from .dashboard_request_utils import (
    _csrf_valid,
    _site_branding_from_request,
)
from .dashboard_page_support import (
    _current_path_from_request,
    _theme_from_request,
)
from .dashboard_security import (
    _log_retention_policy_from_request,
    _plain_error,
    _store_from_request,
)
from .dashboard_route_helpers import (
    _logs_notice_from_params,
    _parse_logs_query_params,
    _parse_optional_log_int,
    _redirect_logs,
)
from .dashboard_page_data import _open_case_counts, _staff_feedback_badge_count
from frontend.dashboard_shell import _page_frame
from .dashboard_csp import _response
import asyncio
from .runtime_logs import log_info

from typing import Any

def register_routes(router: APIRouter, *, _auth, settings):
    from . import dashboard as compat_dashboard


    @router.get("/dashboard/admin/logs")
    async def admin_logs_page(request: Request) -> Response:
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "administrator access required")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")
        parsed = _parse_logs_query_params(request.query_params, now_epoch=store.now())
        page_size = parsed["page_size"]

        def _query_page(page: int) -> dict[str, Any]:
            return store.query_system_logs(
                level=parsed["level"],
                component=parsed["component"],
                q=parsed["q"],
                seq=parsed["seq"],
                batch_id=parsed["batch_id"],
                case_id=parsed["case_id"],
                reply_id=parsed["reply_id"],
                trace_id=parsed["trace_id"],
                since_epoch=parsed["since_epoch"],
                limit=page_size,
                offset=(page - 1) * page_size,
                order=parsed["order"],
            )

        page = parsed["page"]
        query_res = await asyncio.to_thread(_query_page, page)
        total = query_res["total"]
        if page > 1 and (page - 1) * page_size >= total:
            page = max(1, (total + page_size - 1) // page_size)
            if total:
                query_res = await asyncio.to_thread(_query_page, page)
        retention_seconds, debug_retention_seconds, max_rows = _log_retention_policy_from_request(
            request
        )
        notice, notice_kind = _logs_notice_from_params(request.query_params)
        main = (
            _compact_page_head(
                title="系统运行日志",
            )
            + render_admin_logs_page(
                query_res,
                level=parsed["level"],
                component=parsed["component"],
                window=parsed["window"],
                q=parsed["q"],
                seq=parsed["seq"],
                batch_id=parsed["batch_id"],
                case_id=parsed["case_id"],
                reply_id=parsed["reply_id"],
                trace_id=parsed["trace_id"],
                order=parsed["order"],
                page=page,
                page_size=page_size,
                retention_seconds=retention_seconds,
                debug_retention_seconds=debug_retention_seconds,
                max_rows=max_rows,
                notice=notice,
                notice_kind=notice_kind,
            )
        )
        return _response(
            _page_frame(
                principal=principal,
                active="logs",
                main=main,
                footer="运行日志",
                script=LOGS_SCRIPT,
                extra_css=LOGS_EXTRA_CSS,
                theme=_theme_from_request(request),
                current_path=_current_path_from_request(request, default="/dashboard/admin/logs"),
                open_case_counts=_open_case_counts(store),
                staff_feedback_badge_count=_staff_feedback_badge_count(principal, store),
                site_branding=_site_branding_from_request(request, store),
            ),
            headers=_LOGS_SECURITY_HEADERS,
        )

    @router.get("/dashboard/admin/logs/feed")
    async def admin_logs_feed(request: Request) -> Response:
        _, error = await _auth(request, require_admin=True)
        if error is not None:
            return error
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")
        parsed = _parse_logs_query_params(request.query_params, now_epoch=store.now())
        after_id = _parse_optional_log_int(request.query_params.get("after_id"), allow_zero=True)
        raw_limit = _parse_optional_log_int(request.query_params.get("limit"))
        limit = max(1, min(raw_limit if raw_limit is not None else 50, 100))
        order = "asc" if after_id is not None else parsed["order"]
        query_res = await asyncio.to_thread(
            store.query_system_logs,
            level=parsed["level"],
            component=parsed["component"],
            q=parsed["q"],
            seq=parsed["seq"],
            batch_id=parsed["batch_id"],
            case_id=parsed["case_id"],
            reply_id=parsed["reply_id"],
            trace_id=parsed["trace_id"],
            since_epoch=parsed["since_epoch"],
            after_id=after_id,
            limit=limit,
            offset=0,
            order=order,
        )
        return JSONResponse(
            {
                "items": [serialize_log_item(item) for item in query_res["items"]],
                "total": int(query_res["total"]),
                "latest_log_id": int(query_res["latest_log_id"]),
                "counts_by_level": dict(query_res["counts_by_level"]),
                "counts_24h": dict(query_res["counts_24h"]),
                "has_more": bool(query_res["has_more"]),
            },
            headers=_SECURITY_HEADERS,
        )

    @router.get("/dashboard/admin/logs/export")
    async def admin_logs_export(request: Request) -> Response:
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "administrator access required")
        if (request.headers.get("sec-fetch-site") or "").strip().lower() == "cross-site":
            return _plain_error(403, "same-origin request required")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")

        fmt = (request.query_params.get("format") or "jsonl").strip().lower() or "jsonl"
        if fmt not in VALID_LOG_EXPORT_FORMATS:
            return _plain_error(400, "invalid export format")

        raw_limit = _parse_optional_log_int(request.query_params.get("limit"))
        limit = max(1, min(raw_limit if raw_limit is not None else DEFAULT_LOG_EXPORT_LIMIT, DEFAULT_LOG_EXPORT_LIMIT))

        now_epoch = store.now()
        parsed = _parse_logs_query_params(request.query_params, now_epoch=now_epoch)

        def _fetch_and_format() -> tuple[bytes, str, int, bool]:
            items, truncated = store.export_system_logs(
                level=parsed["level"],
                component=parsed["component"],
                q=parsed["q"],
                seq=parsed["seq"],
                batch_id=parsed["batch_id"],
                case_id=parsed["case_id"],
                reply_id=parsed["reply_id"],
                trace_id=parsed["trace_id"],
                since_epoch=parsed["since_epoch"],
                order=parsed["order"],
                limit=limit,
            )
            payload_text, media_type = format_logs_export(items, fmt=fmt)
            return payload_text.encode("utf-8"), media_type, len(items), truncated

        body_bytes, media_type, exported_count, truncated = await asyncio.to_thread(_fetch_and_format)
        filename = build_log_export_filename(
            fmt=fmt,
            now_epoch=now_epoch,
            level=parsed["level"],
            component=parsed["component"],
            seq=parsed["seq"],
            batch_id=parsed["batch_id"],
            case_id=parsed["case_id"],
            reply_id=parsed["reply_id"],
            trace_id=parsed["trace_id"],
        )

        # Record export audit event AFTER fetching so the download snapshot stays clean.
        log_info(
            "dashboard",
            "logs.exported",
            f"管理员导出运行日志：{exported_count} 条（{fmt.upper()}）",
            flow_stage="运行日志 → 导出日志",
            detail={
                "format": fmt,
                "count": exported_count,
                "truncated": truncated,
                "limit": limit,
                "level": parsed["level"] or "all",
                "component": parsed["component"] or "all",
                "window": parsed["window"],
                "order": parsed["order"],
                "operator": principal.username,
            },
            store=store,
        )

        headers = {
            **_SECURITY_HEADERS,
            "Content-Disposition": f'attachment; filename="{filename}"',
            "X-Export-Count": str(exported_count),
            "X-Export-Truncated": "true" if truncated else "false",
            "X-Export-Limit": str(limit),
        }
        return Response(content=body_bytes, media_type=media_type, headers=headers)

    @router.post("/dashboard/admin/logs/purge")
    async def admin_logs_purge(request: Request) -> Response:
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "administrator access required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await compat_dashboard._read_form(request, max_bytes=4096)
        if form is None:
            return _plain_error(400, "invalid form")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")
        action = form.get("action", "").strip().lower()
        if action not in {"expired", "debug"}:
            return _redirect_logs("invalid-action")
        try:
            if action == "expired":
                retention_seconds, debug_retention_seconds, max_rows = (
                    _log_retention_policy_from_request(request)
                )
                deleted = await asyncio.to_thread(
                    store.purge_expired_system_logs,
                    retention_seconds=retention_seconds,
                    debug_retention_seconds=debug_retention_seconds,
                    max_rows=max_rows,
                )
                log_info(
                    "dashboard",
                    "logs.purged",
                    f"管理员清理过期运行日志：删除 {deleted} 条",
                    flow_stage="运行日志 → 清理过期日志",
                    detail={
                        "action": "expired",
                        "deleted": deleted,
                        "retention_seconds": retention_seconds,
                        "debug_retention_seconds": debug_retention_seconds,
                        "max_rows": max_rows,
                        "operator": principal.username,
                    },
                    store=store,
                )
                return _redirect_logs("purged-expired", deleted=deleted)
            deleted = await asyncio.to_thread(store.clear_system_logs, level="debug")
            log_info(
                "dashboard",
                "logs.purged",
                f"管理员清空 DEBUG 运行日志：删除 {deleted} 条",
                flow_stage="运行日志 → 清空 DEBUG 日志",
                detail={"action": "debug", "deleted": deleted, "operator": principal.username},
                store=store,
            )
            return _redirect_logs("purged-debug", deleted=deleted)
        except Exception:
            return _redirect_logs("purge-failed")
