"""Sidebar notification controls and CSP-hashed browser scripts."""

import html
from typing import Final

from support_backend._notification_levels import DEFAULT_NOTIFICATION_LEVEL, NOTIFICATION_LEVELS
from ._notification_toast_script import (
    NOTICE_TOAST_SCRIPT as NOTICE_TOAST_SCRIPT,
    NOTICE_TOAST_SCRIPT_SHA256 as NOTICE_TOAST_SCRIPT_SHA256,
)
from ._notification_client_script import (
    NOTIFICATION_SCRIPT as NOTIFICATION_SCRIPT,
    NOTIFICATION_SCRIPT_SHA256 as NOTIFICATION_SCRIPT_SHA256,
)

NOTIFICATION_POLL_PATH: Final[str] = "/dashboard/notifications/poll"
NOTIFICATION_ICON_PATH: Final[str] = "/dashboard/static/assets/stu-logo-color.png"

_BELL_ICON_SVG: Final[str] = (
    '<svg class="notif-icon" width="14" height="14" viewBox="0 0 16 16" fill="none" '
    'stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
    '<path d="M4.2 6.6a3.8 3.8 0 1 1 7.6 0c0 3 1.2 4.1 1.7 4.6H2.5c.5-.5 1.7-1.6 1.7-4.6Z"/>'
    '<path d="M6.6 13.2a1.5 1.5 0 0 0 2.8 0"/>'
    "</svg>"
)


def render_notification_sidebar_control(
    *, notification_scope: str, open_count: int = 0, emergency_count: int = 0,
    feedback_only: bool = False, feedback_scope: str = "",
) -> str:
    """Render the Reading Room sidebar notification toggle, test button, and 3-level filter."""
    safe_open = max(0, int(open_count))
    safe_emg = max(0, int(emergency_count))
    level_buttons = "".join(
        f'<button type="button" class="notif-level-btn" data-notif-level="{lv}" '
        f'aria-pressed="{"true" if lv == DEFAULT_NOTIFICATION_LEVEL else "false"}" '
        f'title="{html.escape(desc, quote=True)}">{html.escape(short_label)}</button>'
        for lv, short_label, _name, desc in NOTIFICATION_LEVELS
    )
    return (
        '<div class="notif-bar" id="dashboard-notif-bar" '
        f'data-poll-url="{"/dashboard/staff-feedback/updates" if feedback_only else NOTIFICATION_POLL_PATH}" '
        f'data-notification-scope="{html.escape(notification_scope, quote=True)}" '
        f'data-feedback-scope="{html.escape(feedback_scope, quote=True)}" '
        f'data-icon-url="{html.escape(NOTIFICATION_ICON_PATH, quote=True)}" '
        f'data-initial-open="{safe_open}" data-initial-emergency="{safe_emg}" '
        f'data-level="{DEFAULT_NOTIFICATION_LEVEL}" '
        'data-state="checking">'
        '<div class="notif-bar-head">'
        '<button type="button" class="notif-toggle-btn" id="dashboard-notif-toggle" '
        'aria-pressed="false" title="开启浏览器桌面通知，可按下方等级控制提醒范围">'
        '<span class="notif-dot" aria-hidden="true"></span>'
        f"{_BELL_ICON_SVG}"
        '<span class="notif-label" id="dashboard-notif-label">浏览器通知</span>'
        "</button>"
        '<button type="button" class="notif-test-btn" id="dashboard-notif-test" '
        'title="发送一条测试浏览器通知" hidden>测试</button>'
        "</div>"
        '<div class="notif-levels" id="dashboard-notif-levels" role="group" aria-label="提醒等级设置">'
        f"{level_buttons}"
        "</div>"
        "</div>"
    )


def render_notification_toast_region() -> str:
    """Render the accessible live region for in-page feedback and manual-reply alert toasts."""
    return (
        '<div class="notif-toast-stack" id="dashboard-notif-toasts" '
        'role="region" aria-label="页面反馈与人工回复提醒" aria-live="polite"></div>'
    )
