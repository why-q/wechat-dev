"""Request-scoped dashboard state, counts and queue queries."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from fastapi import Request
from fastapi.responses import Response

from .auth import DashboardPrincipal
from .dashboard_page_support import _LOGIN_ANNOUNCE_COOKIE_NAME
from .db import SupportStore


def _open_case_counts(
    store: SupportStore | None, principal: DashboardPrincipal | None = None,
) -> dict[str, int]:
    if store is None:
        return {"open_count": 0, "emergency_count": 0, "todo_count": 0}
    department = (principal.department or "") if principal and not principal.is_admin else None
    try:
        return store.get_open_case_counts(department=department)
    except Exception:
        return {"open_count": 0, "emergency_count": 0, "todo_count": 0}

def _staff_feedback_badge_count(
    principal: DashboardPrincipal,
    store: SupportStore | None,
) -> int:
    if store is None:
        return 0
    try:
        if principal.is_admin:
            counts = store.count_staff_feedback()
            return max(0, int(counts.get("open", 0) or 0))
        counts = store.count_staff_feedback(submitter_username=principal.username)
        return max(0, int(counts.get("unread_reply", 0) or 0))
    except Exception:
        return 0

def _open_case_counts_from_analytics(
    raw_counts: object,
    store: SupportStore | None,
) -> dict[str, int]:
    if isinstance(raw_counts, Mapping):
        total = max(0, int(raw_counts.get("total", 0) or 0))
        emergency = max(0, int(raw_counts.get("emergency", 0) or 0))
        todo = max(0, int(raw_counts.get("staff_todo", max(0, total - emergency)) or 0))
        return {
            "open_count": total,
            "emergency_count": emergency,
            "todo_count": todo,
        }
    return _open_case_counts(store)

def _librarian_announcement_state(
    request: Request,
    principal: DashboardPrincipal,
    store: SupportStore | None,
) -> tuple[dict[str, int] | None, bool, bool]:
    """Return (unread_status, auto_open_modal, should_clear_login_cookie) for librarian pages."""
    has_cookie = (request.cookies.get(_LOGIN_ANNOUNCE_COOKIE_NAME) or "").strip() == "1"
    if principal.is_admin or store is None:
        return None, False, has_cookie
    try:
        status = store.get_announcement_unread_status(principal.username)
    except Exception:
        status = {"total": 0, "pinned": 0, "latest_seq": 0, "last_read_seq": 0, "unread_count": 0}
    query_open = request.query_params.get("announcements", "").strip().lower() == "open"
    auto_open = (has_cookie and int(status.get("total", 0) or 0) > 0) or query_open
    return status, auto_open, has_cookie

def _clear_login_announce_cookie(resp: Response) -> Response:
    resp.delete_cookie(
        key=_LOGIN_ANNOUNCE_COOKIE_NAME,
        path="/dashboard/",
        secure=True,
        httponly=True,
        samesite="lax",
    )
    return resp

def _dashboard_notification_scope(principal: DashboardPrincipal, *, feedback_only: bool = False) -> str:
    department = None if principal.is_admin else (principal.department or "")
    scope = (principal.username, department, feedback_only)
    return hashlib.sha256(json.dumps(scope).encode()).hexdigest()


@dataclass(frozen=True)
class AdminOverview:
    analytics: dict[str, Any]
    entries: list[dict[str, Any]]
    dynamic_total: int
    static_total: int
    pending_clear_epoch: int | None
    history_counts: dict[str, int]


def load_admin_overview(store: SupportStore, pipeline: object) -> AdminOverview:
    metrics = store.overview_metrics()
    analytics = store.dashboard_admin_analytics(include_triage_content=True)
    return AdminOverview(
        analytics=analytics,
        entries=store.list_allowlist(limit=200),
        dynamic_total=int(metrics.get("dynamic_allowlist_count", 0)),
        static_total=len(store.active_static_readers(getattr(pipeline, "auto_reply_allowlist", frozenset()))),
        pending_clear_epoch=store.history_clear_cleanup_epoch(),
        history_counts=store.history_table_counts(),
    )


def load_librarian_overview(
    store: SupportStore, *, view: str, department: str | None, safe_page_size: int,
    queue_pages: dict[str, int], explicit_queue_pages: frozenset[str], focus_case: int | None,
    show_closed: bool, before: int | None, inbox_through_seq: int | None, resolved_filter: str,
) -> tuple[dict[str, Any], bool, int | None]:
    if focus_case is not None and view in ("all", "cases"):
        position = store.get_librarian_case_queue_position(
            focus_case, department=department, page_size=safe_page_size,
        )
        if position is not None:
            key = f'{position["queue"]}_page'
            if key not in explicit_queue_pages:
                queue_pages[key] = int(position["page"])
            if key == "closed_page":
                show_closed = True
    analytics = store.dashboard_librarian_analytics(
        include_closed=show_closed, department=department, page_size=safe_page_size, **queue_pages,
    )
    if before is None and inbox_through_seq is None and view in ("all", "inbox"):
        inbox_through_seq = store.max_librarian_inbox_seq()
    inbox_total = store.count_librarian_inbox(
        group_sessions=True,
        inbox_filter=resolved_filter, through_seq=inbox_through_seq if before is None else None,
    )
    analytics["inbox_count"] = inbox_total
    return analytics, show_closed, inbox_through_seq


@dataclass(frozen=True)
class InboxPage:
    rows: list[dict[str, Any]]
    current_page: int
    total_pages: int
    total: int
    through_seq: int | None
    has_older: bool


def load_inbox_page(
    store: SupportStore, *, before: int | None, through_seq: int | None, total_count: int | None,
    requested_page: int, safe_size: int, resolved_filter: str, department: str | None,
) -> InboxPage:
    if before is not None:
        through_seq = None
    elif through_seq is None:
        through_seq = store.max_librarian_inbox_seq()
    resolved_total = (
        max(0, int(total_count))
        if total_count is not None
        else store.count_librarian_inbox(inbox_filter=resolved_filter, through_seq=through_seq, group_sessions=True)
    )
    total_pages = max(1, (resolved_total + safe_size - 1) // safe_size)

    if before is not None:
        rows = store.list_librarian_inbox(
            department=department,
            before=before,
            limit=safe_size + 1,
            inbox_filter=resolved_filter,
            group_sessions=True,
        )
        has_older = len(rows) > safe_size
        page_rows = rows[:safe_size]
        current_page = 1
    else:
        current_page = min(requested_page, total_pages)
        page_rows = store.list_librarian_inbox(
            department=department,
            through_seq=through_seq,
            limit=safe_size,
            offset=(current_page - 1) * safe_size,
            inbox_filter=resolved_filter,
            group_sessions=True,
        )
        has_older = current_page < total_pages
    return InboxPage(page_rows, current_page, total_pages, resolved_total, through_seq, has_older)
