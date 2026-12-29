"""Dashboard page support helpers."""

from __future__ import annotations

from typing import Any
from collections.abc import Callable, Mapping
from .dashboard_inbox import (
    PAGE_SIZE,
    normalize_page_size,
)
from pathlib import Path
from dataclasses import dataclass
import logging
import re
from functools import lru_cache
from datetime import (
    timedelta,
    timezone,
)

from fastapi import Request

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

_TRASH_ICON_SVG = (
    '<svg width="15" height="15" viewBox="0 0 16 16" fill="none" stroke="currentColor" '
    'stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
    '<path d="M2.5 4h11"/>'
    '<path d="M6 4V2.5h4V4"/>'
    '<path d="M4 4l.7 9.2a1 1 0 0 0 1 .8h4.6a1 1 0 0 0 1-.8L12 4"/>'
    '<path d="M6.6 7v4.2M9.4 7v4.2"/>'
    "</svg>"
)

_STU_LOGO_COLOR_URL = "/dashboard/static/assets/stu-logo-color.png"

_STU_LOGO_WHITE_URL = "/dashboard/static/assets/stu-logo-white.png"

_FAVICON_DATA_URI = _STU_LOGO_COLOR_URL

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

def _find_stylesheet_path() -> Path | None:
    root = Path(__file__).resolve().parents[1]
    candidates = (
        root / "dashboard.css",
        root / "docs" / "dashboard-demo" / "dashboard.css",
        Path(__file__).with_name("dashboard.css"),
    )
    for candidate in candidates:
        try:
            if candidate.is_file() and candidate.stat().st_size > 0:
                return candidate
        except OSError:
            continue
    return None

@lru_cache(maxsize=64)
def _minify_css(css_text: str) -> str:
    stripped = re.sub(r"@charset\s+[^;]+;\s*", "", css_text)
    stripped = re.sub(r"/\*.*?\*/", "", stripped, flags=re.DOTALL)
    stripped = re.sub(r"\s+", " ", stripped)
    stripped = re.sub(r"\s*([{}:;,>~])\s*", r"\1", stripped)
    stripped = stripped.replace(";}", "}")
    return stripped.strip()

_DASHBOARD_STYLE_PARTS = (
    "shell.css",
    "metrics-and-panels.css",
    "librarian-queue.css",
    "inbox-list.css",
    "inbox-history.css",
    "admin-overview.css",
    "accounts-and-presets.css",
    "login-and-responsive.css",
    "notifications-and-maintenance.css",
    "announcements.css",
    "message-media.css",
    "feedback-dialog.css",
    "staff-feedback.css",
)
_DASHBOARD_STYLE_DIR = Path(__file__).with_name("assets") / "dashboard_styles"
_DASHBOARD_STYLE_PATHS = tuple(_DASHBOARD_STYLE_DIR / name for name in _DASHBOARD_STYLE_PARTS)
_DASHBOARD_ROOT = Path(__file__).resolve().parents[1]
_DASHBOARD_BASE_STYLE_PATHS = frozenset((
    _DASHBOARD_ROOT / "dashboard.css",
    _DASHBOARD_ROOT / "docs" / "dashboard-demo" / "dashboard.css",
))

# Bundled CSS is immutable at runtime; only external dashboard.css needs mtime invalidation.
@lru_cache(maxsize=8)
def _load_packaged_stylesheet_cached(files: tuple[Path, ...]) -> bytes:
    return b"".join(path.read_bytes() for path in files)

@lru_cache(maxsize=4)
def _load_external_dashboard_stylesheet_cached(path: Path, mtime_ns: int, size: int) -> bytes:
    del mtime_ns, size
    return path.read_bytes() + _load_packaged_stylesheet_cached(_DASHBOARD_STYLE_PATHS)

@lru_cache(maxsize=4)
def _load_stylesheet_cached(files: tuple[tuple[Path, int, int], ...]) -> bytes:
    return b"".join(path.read_bytes() for path, _, _ in files)

def _load_stylesheet(path: Path | tuple[Path, ...]) -> bytes:
    if isinstance(path, tuple):
        return _load_packaged_stylesheet_cached(path)
    if path in _DASHBOARD_BASE_STYLE_PATHS:
        stat = path.stat()
        return _load_external_dashboard_stylesheet_cached(path, stat.st_mtime_ns, stat.st_size)
    stat = path.stat()
    return _load_stylesheet_cached(((path, stat.st_mtime_ns, stat.st_size),))

def _inline_css_tag(*, extra_css: str = "") -> str:
    extra_min = _minify_css(extra_css) if extra_css else ""
    stylesheet = _find_stylesheet_path()
    if stylesheet is None:
        link = '<link rel="stylesheet" href="/dashboard/static/dashboard.css">'
        return f"{link}<style>{extra_min}</style>" if extra_min else link
    try:
        minified = _minify_css(_load_stylesheet(stylesheet).decode("utf-8"))
    except OSError:
        link = '<link rel="stylesheet" href="/dashboard/static/dashboard.css">'
        return f"{link}<style>{extra_min}</style>" if extra_min else link
    if not minified:
        link = '<link rel="stylesheet" href="/dashboard/static/dashboard.css">'
        return f"{link}<style>{extra_min}</style>" if extra_min else link
    return f"<style>{minified}{extra_min}</style>"

_DASHBOARD_SERIF_FONT = "noto-serif-sc-600-subset.woff2"

_DASHBOARD_VERSIONED_SERIF_FONT = re.compile(r"noto-serif-sc-600-subset-[0-9a-f]{64}\.woff2\Z")

_DASHBOARD_FONT_URL = re.compile(r'url\("/dashboard/static/fonts/([^"]+)"\)')

_DASHBOARD_FONT_FILES: dict[str, str] = {_DASHBOARD_SERIF_FONT: "font/woff2"}

_DASHBOARD_ASSET_FILES: dict[str, str] = {
    "stu-logo-color.png": "image/png",
    "stu-logo-white.png": "image/png",
}

_FONT_HEADERS = {
    "Cache-Control": "public, max-age=2592000, immutable",
    "X-Content-Type-Options": "nosniff",
}

_FONT_REVALIDATE_HEADERS = {
    **_FONT_HEADERS,
    "Cache-Control": "public, no-cache",
}

def _find_asset_path(name: str) -> Path | None:
    if name not in _DASHBOARD_ASSET_FILES:
        return None
    candidate = Path(__file__).with_name("assets") / name
    try:
        if candidate.is_file() and candidate.stat().st_size > 0:
            return candidate
    except OSError:
        return None
    return None

@lru_cache(maxsize=8)
def _load_asset_cached(path_str: str, mtime_ns: int, size: int) -> bytes:
    del mtime_ns, size
    return Path(path_str).read_bytes()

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

def _theme_meta_tags(theme: str) -> str:
    safe_theme = _normalize_theme(theme)
    if safe_theme == "dark":
        return (
            '  <meta name="color-scheme" content="dark">\n'
            '  <meta name="theme-color" content="#1a1917">'
        )
    if safe_theme == "light":
        return (
            '  <meta name="color-scheme" content="light">\n'
            '  <meta name="theme-color" content="#f1ede3">'
        )
    return (
        '  <meta name="color-scheme" content="light dark">\n'
        '  <meta name="theme-color" content="#f1ede3" media="(prefers-color-scheme: light)">\n'
        '  <meta name="theme-color" content="#1a1917" media="(prefers-color-scheme: dark)">'
    )

def _render_brand_logo(size: int = 32) -> str:
    return (
        '<span class="brand-mark" aria-hidden="true">'
        f'<img class="brand-logo brand-logo--light" src="{_STU_LOGO_COLOR_URL}" alt="" width="{size}" height="{size}">'
        f'<img class="brand-logo brand-logo--dark" src="{_STU_LOGO_WHITE_URL}" alt="" width="{size}" height="{size}">'
        "</span>"
    )

def _font_candidates(name: str) -> tuple[Path, ...]:
    root = Path(__file__).resolve().parents[1]
    return (
        root / "fonts" / name,
        root / "docs" / "dashboard-demo" / "fonts" / name,
        Path(__file__).with_name("fonts") / name,
    )

def _find_font_path(name: str) -> Path | None:
    if (
        name not in _DASHBOARD_FONT_FILES
        and not _DASHBOARD_VERSIONED_SERIF_FONT.fullmatch(name)
    ):
        return None
    from . import dashboard as compat_dashboard

    for candidate in compat_dashboard._font_candidates(name):
        try:
            if candidate.is_file() and candidate.stat().st_size > 0:
                return candidate
        except OSError:
            continue
    return None

@lru_cache(maxsize=4)
def _load_font_cached(path_str: str, mtime_ns: int, size: int) -> bytes:
    del mtime_ns, size
    return Path(path_str).read_bytes()

def _font_preload_tag() -> str:
    from . import dashboard as compat_dashboard

    font_name = _DASHBOARD_SERIF_FONT
    stylesheet = compat_dashboard._find_stylesheet_path()
    if stylesheet is not None:
        try:
            css = _minify_css(_load_stylesheet(stylesheet).decode("utf-8"))
        except OSError:
            return ""
        match = _DASHBOARD_FONT_URL.search(css)
        if match is None:
            return ""
        font_name = match.group(1)
    if _find_font_path(font_name) is None:
        return ""
    return (
        f'<link rel="preload" href="/dashboard/static/fonts/{font_name}" '
        'as="font" type="font/woff2" crossorigin>'
    )

def _safe_next_path(value: str, *, default: str = "/dashboard/librarian") -> str:
    raw = (value or "").strip()
    if raw.startswith("/dashboard/") and not raw.startswith("//") and "\r" not in raw and "\n" not in raw:
        return raw
    return default
