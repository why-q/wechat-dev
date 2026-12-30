"""Dashboard request settings, form limits and navigation state."""

from __future__ import annotations

from typing import Any
from collections.abc import Callable, Mapping
from dataclasses import dataclass
import logging
import re
from datetime import (
    timedelta,
    timezone,
)

from fastapi import Request

PAGE_SIZE = 50
MIN_PAGE_SIZE = 5
MAX_PAGE_SIZE = 100
PAGE_SIZE_PRESETS: tuple[int, ...] = (20, 30, 50, 100)


def normalize_page_size(value: object, *, default: int = PAGE_SIZE) -> int:
    """Parse and clamp per-page item count to [MIN_PAGE_SIZE, MAX_PAGE_SIZE]."""
    try:
        parsed = int(str(value).strip())
    except (TypeError, ValueError):
        return default
    return max(MIN_PAGE_SIZE, min(parsed, MAX_PAGE_SIZE))


_SESSION_COOKIE_NAME = "library_dashboard_session"

_SESSION_TTL_SECONDS = 12 * 3600

_SSO_COOKIE_NAME = "__Host-library_dashboard_sso"

_SSO_TTL_SECONDS = 300

_SSO_CALLBACK = "/dashboard/login/sso/callback"

_STAFF_ACCESS_PATH = "/dashboard/account/access"

_STAFF_DEPARTMENT_PATH = "/dashboard/account/department"

_LOGIN_ANNOUNCE_COOKIE_NAME = "library_dashboard_login_announce"

_LOGIN_ANNOUNCE_TTL_SECONDS = 120

_THEME_COOKIE_NAME = "library_dashboard_theme"

_PAGE_SIZE_COOKIE_NAME = "library_dashboard_page_size"

_THEME_TTL_SECONDS = 365 * 24 * 3600

_VALID_THEMES = frozenset({"system", "light", "dark"})

_MAX_REPLY_UTF8_BYTES = 1800

_MAX_REPLY_IMAGES = 5

_MAX_REPLY_MULTIPART_BYTES = 52 * 1024 * 1024

_MAX_STAFF_FEEDBACK_MULTIPART_BYTES = 84 * 1024 * 1024

_STAFF_FEEDBACK_RATE_LIMIT_MAX = 10

_STAFF_FEEDBACK_RATE_LIMIT_WINDOW_SECONDS = 300.0

_LOGGER = logging.getLogger("uvicorn.error")

CLEAR_HISTORY_CONFIRM_PHRASE = "我明白此操作不可逆，确认清空全部历史记录"

VALID_FEEDBACK_EXPORT_FORMATS = frozenset({"md", "csv"})

_UTC8 = timezone(timedelta(hours=8))

_FEEDBACK_EXPORT_STATUS_LABELS = {
    "recorded": "已记录",
    "open": "待阅",
    "new": "待阅",
    "pending": "待阅",
    "reviewed": "已阅",
    "closed": "已处理",
    "resolved": "已处理",
}

_MAX_FORM_BYTES = 4096

_MAX_RICH_FORM_BYTES = 65536

_MAX_UPLOAD_REQUEST_BYTES = 4 * 1024 * 1024

_MAX_IDENTIFIER_LENGTH = 255

_MAX_NOTE_LENGTH = 500

_MAX_SQLITE_INTEGER = 2**63 - 1

def _inbox_batch_seqs(form: Mapping[str, str]) -> tuple[int, ...] | None:
    """Missing means single message. Never downgrade an invalid group to a single action."""
    raw = form.get("batch_seqs")
    if raw is None:
        return None
    if not re.fullmatch(r"[1-9][0-9]{0,18}(?:,[1-9][0-9]{0,18})+", raw):
        return ()
    seqs = tuple(map(int, raw.split(",")))
    if seqs[-1] > _MAX_SQLITE_INTEGER or any(a >= b for a, b in zip(seqs, seqs[1:])):
        return ()
    return seqs

def _reply_reader_event_snapshot(form: Mapping[str, str]) -> int | None:
    raw = form.get("reader_event_snapshot")
    if raw is None:
        return None
    if re.fullmatch(r"0|[1-9][0-9]{0,18}", raw):
        seq = int(raw)
        if seq <= _MAX_SQLITE_INTEGER:
            return seq
    return -1

_VALID_LIBRARIAN_VIEWS = frozenset({"all", "cases", "inbox", "feedback"})

_LIBRARIAN_QUEUE_PAGE_KEYS = ("cases_page", "emergency_page", "closed_page")

_VALID_PRESET_TABS = frozenset({"draft", "published", "rejected", "active"})

PresetLlmFn = Callable[[str, str], dict[str, Any]]

@dataclass(frozen=True)
class _DashboardSettings:
    public_origin: str | None
    admin_password: str
    librarian_password: str
    sso_enabled: bool

    @property
    def enabled(self) -> bool:
        return bool(self.public_origin and (self.admin_password or self.librarian_password))

def _normalize_theme(value: str | None) -> str:
    cleaned = (value or "").strip().lower()
    return cleaned if cleaned in _VALID_THEMES else "system"

def _theme_from_request(request: Request) -> str:
    return _normalize_theme(request.cookies.get(_THEME_COOKIE_NAME))

def _page_size_from_request(request: Request) -> tuple[int, bool]:
    raw_query = request.query_params.get("page_size")
    if raw_query is not None and raw_query.strip():
        return normalize_page_size(raw_query, default=PAGE_SIZE), True
    raw_cookie = request.cookies.get(_PAGE_SIZE_COOKIE_NAME)
    if raw_cookie is not None and raw_cookie.strip():
        return normalize_page_size(raw_cookie, default=PAGE_SIZE), False
    return PAGE_SIZE, False

def _parse_positive_page(raw: str | None, *, maximum: int = 10000) -> int:
    try:
        parsed = int(str(raw or "").strip())
    except ValueError:
        return 1
    return max(1, min(parsed, maximum))

def _parse_inbox_page(raw: str | None) -> tuple[int, int | None]:
    # The page and anchor travel together through inbox navigation and polling.
    raw_page, _, raw_seq = (raw or "").partition(":")
    if raw_seq:
        try:
            through_seq = int(raw_seq)
        except ValueError:
            through_seq = 0
        if 1 <= through_seq <= _MAX_SQLITE_INTEGER:
            page = _parse_positive_page(raw_page)
            return page, through_seq if page > 1 else None
    return _parse_positive_page(raw), None

def _current_path_from_request(request: Request, *, default: str = "/dashboard/librarian") -> str:
    raw = request.url.path
    if request.url.query:
        raw = f"{raw}?{request.url.query}"
    return _safe_next_path(raw, default=default)

def _safe_next_path(value: str, *, default: str = "/dashboard/librarian") -> str:
    raw = (value or "").strip()
    if raw.startswith("/dashboard/") and not raw.startswith("//") and "\r" not in raw and "\n" not in raw:
        return raw
    return default
