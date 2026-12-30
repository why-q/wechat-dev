"""Dashboard stylesheet composition, font and image lookup, and head fragments."""

from functools import lru_cache
from pathlib import Path
import re

from support_backend.dashboard_page_support import _normalize_theme

_ROOT = Path(__file__).resolve().parent
_BASE_STYLESHEET = _ROOT / "styles" / "dashboard.css"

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


def _find_stylesheet_path() -> Path | None:
    try:
        if _BASE_STYLESHEET.is_file() and _BASE_STYLESHEET.stat().st_size > 0:
            return _BASE_STYLESHEET
    except OSError:
        return None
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
_DASHBOARD_STYLE_PATHS = tuple(_ROOT / "styles" / name for name in _DASHBOARD_STYLE_PARTS)

# Bundled CSS is immutable at runtime; only dashboard.css needs mtime invalidation.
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
    if path == _BASE_STYLESHEET:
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
    candidate = _ROOT / "images" / name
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
    return (_ROOT / "fonts" / name,)

def _find_font_path(name: str) -> Path | None:
    if (
        name not in _DASHBOARD_FONT_FILES
        and not _DASHBOARD_VERSIONED_SERIF_FONT.fullmatch(name)
    ):
        return None
    for candidate in _font_candidates(name):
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
    font_name = _DASHBOARD_SERIF_FONT
    stylesheet = _find_stylesheet_path()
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
