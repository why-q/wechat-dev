"""Dashboard csp helpers."""

from __future__ import annotations

from frontend.dashboard_announcements_script import ANNOUNCEMENT_MODAL_SCRIPT_SHA256
from frontend.dashboard_chat import CHAT_SCRIPT_SHA256
from frontend.dashboard_flow_script import FLOW_SCRIPT_SHA256
from frontend.dashboard_logs_script import LOGS_SCRIPT
from frontend.dashboard_monitor_script import MONITOR_SCRIPT
from frontend.notifications import (
    NOTICE_TOAST_SCRIPT_SHA256,
    NOTIFICATION_SCRIPT_SHA256,
)
from frontend.dashboard_rag_scripts import RAG_DRAWER_SCRIPT
from frontend.dashboard_staff_feedback_script import STAFF_FEEDBACK_SCRIPT_SHA256
from frontend.dashboard_scripts import (
    _ADMIN_SCRIPT_SHA256,
    _EVAL_SCRIPT_SHA256,
    _SOFT_NAV_SCRIPT_SHA256,
    _THEME_SCRIPT_SHA256,
    _USERS_SCRIPT_SHA256,
)
from frontend.dashboard_librarian_script import _LIBRARIAN_SCRIPT_SHA256
import base64
import hashlib
from fastapi.responses import HTMLResponse

_RAG_SCRIPT_SHA256 = base64.b64encode(
    hashlib.sha256(RAG_DRAWER_SCRIPT.encode("utf-8")).digest()
).decode("ascii")

_MONITOR_SCRIPT_SHA256 = base64.b64encode(
    hashlib.sha256(MONITOR_SCRIPT.encode("utf-8")).digest()
).decode("ascii")

_LOGS_SCRIPT_SHA256 = base64.b64encode(
    hashlib.sha256(LOGS_SCRIPT.encode("utf-8")).digest()
).decode("ascii")

_STAFF_FEEDBACK_SCRIPT_SHA256 = STAFF_FEEDBACK_SCRIPT_SHA256

_SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": (
        "default-src 'self'; style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data:; script-src 'none'; form-action 'self'; "
        "base-uri 'none'; frame-ancestors 'none'"
    ),
    "Referrer-Policy": "strict-origin",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Vary": "Authorization, Cookie",
}

def _csp_headers(
    *script_hashes: str,
    img_src: str = "img-src 'self' data:",
    media_src: str = "",
) -> dict[str, str]:
    if _SOFT_NAV_SCRIPT_SHA256 in script_hashes:
        script_hashes += (CHAT_SCRIPT_SHA256,)
    script_src = " ".join(f"'sha256-{h}'" for h in script_hashes) if script_hashes else "'none'"
    media_part = f"; {media_src}" if media_src else ""
    return {
        **_SECURITY_HEADERS,
        "Content-Security-Policy": (
            "default-src 'self'; style-src 'self' 'unsafe-inline'; "
            f"{img_src}{media_part}; script-src {script_src}; "
            "form-action 'self'; base-uri 'none'; frame-ancestors 'none'"
        ),
    }

_THEME_SECURITY_HEADERS = _csp_headers(_THEME_SCRIPT_SHA256)

_PAGE_SECURITY_HEADERS = _csp_headers(_THEME_SCRIPT_SHA256, _SOFT_NAV_SCRIPT_SHA256, NOTICE_TOAST_SCRIPT_SHA256, NOTIFICATION_SCRIPT_SHA256, ANNOUNCEMENT_MODAL_SCRIPT_SHA256)

_ADMIN_SECURITY_HEADERS = _csp_headers(_THEME_SCRIPT_SHA256, _SOFT_NAV_SCRIPT_SHA256, NOTICE_TOAST_SCRIPT_SHA256, NOTIFICATION_SCRIPT_SHA256, _ADMIN_SCRIPT_SHA256)

_USERS_SECURITY_HEADERS = _csp_headers(_THEME_SCRIPT_SHA256, _SOFT_NAV_SCRIPT_SHA256, NOTICE_TOAST_SCRIPT_SHA256, NOTIFICATION_SCRIPT_SHA256, _USERS_SCRIPT_SHA256)

_FLOW_SECURITY_HEADERS = _csp_headers(_THEME_SCRIPT_SHA256, _SOFT_NAV_SCRIPT_SHA256, NOTICE_TOAST_SCRIPT_SHA256, NOTIFICATION_SCRIPT_SHA256, ANNOUNCEMENT_MODAL_SCRIPT_SHA256, FLOW_SCRIPT_SHA256)

_LIBRARIAN_SECURITY_HEADERS = _csp_headers(
    _THEME_SCRIPT_SHA256, _SOFT_NAV_SCRIPT_SHA256, NOTICE_TOAST_SCRIPT_SHA256, NOTIFICATION_SCRIPT_SHA256,
    ANNOUNCEMENT_MODAL_SCRIPT_SHA256, _LIBRARIAN_SCRIPT_SHA256,
)

_EVAL_SECURITY_HEADERS = _csp_headers(_THEME_SCRIPT_SHA256, _SOFT_NAV_SCRIPT_SHA256, NOTICE_TOAST_SCRIPT_SHA256, NOTIFICATION_SCRIPT_SHA256, _EVAL_SCRIPT_SHA256)

_RAG_SECURITY_HEADERS = _csp_headers(_THEME_SCRIPT_SHA256, _SOFT_NAV_SCRIPT_SHA256, NOTICE_TOAST_SCRIPT_SHA256, NOTIFICATION_SCRIPT_SHA256, _RAG_SCRIPT_SHA256)

_MONITOR_SECURITY_HEADERS = _csp_headers(_THEME_SCRIPT_SHA256, _SOFT_NAV_SCRIPT_SHA256, NOTICE_TOAST_SCRIPT_SHA256, NOTIFICATION_SCRIPT_SHA256, ANNOUNCEMENT_MODAL_SCRIPT_SHA256, _MONITOR_SCRIPT_SHA256)

_LOGS_SECURITY_HEADERS = _csp_headers(_THEME_SCRIPT_SHA256, _SOFT_NAV_SCRIPT_SHA256, NOTICE_TOAST_SCRIPT_SHA256, NOTIFICATION_SCRIPT_SHA256, _LOGS_SCRIPT_SHA256)

_STAFF_FEEDBACK_SECURITY_HEADERS = _csp_headers(
    _THEME_SCRIPT_SHA256,
    _SOFT_NAV_SCRIPT_SHA256,
    NOTICE_TOAST_SCRIPT_SHA256,
    NOTIFICATION_SCRIPT_SHA256,
    ANNOUNCEMENT_MODAL_SCRIPT_SHA256,
    _STAFF_FEEDBACK_SCRIPT_SHA256,
    img_src="img-src 'self' data: blob:",
    media_src="media-src 'self' blob:",
)


def _response(body: str, *, status_code: int = 200, headers: dict[str, str] | None = None) -> HTMLResponse:
    return HTMLResponse(body, status_code=status_code, headers=headers or _SECURITY_HEADERS)
