"""Browser notification helpers, reason classification, sidebar UI, and CSP-hashed client script."""

from __future__ import annotations

import html
from typing import Final

from .filters import is_wechat_unsupported_placeholder

from ._notification_levels import (
    DEFAULT_NOTIFICATION_LEVEL,
    NOTIFICATION_LEVELS,
)
from ._notification_toast_script import (
    NOTICE_TOAST_SCRIPT as NOTICE_TOAST_SCRIPT,
    NOTICE_TOAST_SCRIPT_SHA256 as NOTICE_TOAST_SCRIPT_SHA256,
)
from ._notification_levels import (
    NOTIFICATION_LEVEL_ALL as NOTIFICATION_LEVEL_ALL,
    NOTIFICATION_LEVEL_EMERGENCY as NOTIFICATION_LEVEL_EMERGENCY,
    NOTIFICATION_LEVEL_MANUAL as NOTIFICATION_LEVEL_MANUAL,
    normalize_notification_level as normalize_notification_level,
    should_notify_for_level as should_notify_for_level,
)
from ._notification_client_script import (
    NOTIFICATION_SCRIPT as NOTIFICATION_SCRIPT,
    NOTIFICATION_SCRIPT_SHA256 as NOTIFICATION_SCRIPT_SHA256,
)

FALLBACK_STAGE_PATHS: Final[frozenset[str]] = frozenset(
    {
        "tier2_fallback",
        "tier2_unavailable_fallback",
        "tier2_error_fallback",
        "decision_unknown_fallback",
        "clarify_limit_fallback",
    }
)

STAFF_ACTION_STAGE_PATHS: Final[frozenset[str]] = frozenset(
    {
        "decision_staff",
        "tier2_staff",
    }
)

FOLLOWUP_STAGE_PATHS: Final[frozenset[str]] = frozenset(
    {
        "decision_case_followup",
        "fallback_case_followup",
        "staff_case_appended",
        "reopened_closed_case_followup",
    }
)

NOTIFICATION_POLL_PATH: Final[str] = "/dashboard/notifications/poll"
NOTIFICATION_ICON_PATH: Final[str] = "/dashboard/static/assets/stu-logo-color.png"


_NON_TEXT_INBOUND_LABELS: Final[dict[str, str]] = {
    "image": "图片消息",
    "voice": "语音消息",
    "video": "视频消息",
    "shortvideo": "短视频消息",
    "location": "位置消息",
    "link": "链接消息",
    "file": "文件消息",
}

_BELL_ICON_SVG: Final[str] = (
    '<svg class="notif-icon" width="14" height="14" viewBox="0 0 16 16" fill="none" '
    'stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
    '<path d="M4.2 6.6a3.8 3.8 0 1 1 7.6 0c0 3 1.2 4.1 1.7 4.6H2.5c.5-.5 1.7-1.6 1.7-4.6Z"/>'
    '<path d="M6.6 13.2a1.5 1.5 0 0 0 2.8 0"/>'
    "</svg>"
)


def classify_notification_reason(
    *,
    case_kind: str,
    stage_path: str = "",
    reader_msg_index: int = 1,
) -> tuple[str, str, str]:
    """Return (reason_code, reason_label, reason_hint) for a manual-reply notification item."""
    kind = (case_kind or "").strip().lower()
    stage = (stage_path or "").strip().lower()
    if kind == "emergency":
        return ("emergency", "紧急事项", "紧急私信需立即人工处理")
    if stage in FOLLOWUP_STAGE_PATHS or reader_msg_index > 1:
        return ("followup", "读者追问", "已有工单收到读者新追问，请人工回复")
    if stage in FALLBACK_STAGE_PATHS:
        return ("fallback", "需人工解答", "智能客服未能自动解答，请尽快人工回复")
    if stage in STAFF_ACTION_STAGE_PATHS:
        return ("staff_action", "需人工跟进", "读者诉求需人工核实处理")
    return ("staff_todo", "待人工回复", "收到需人工回复的读者私信")


def truncate_notification_text(text: str, *, limit: int = 120) -> str:
    """Collapse whitespace and truncate preview text for safe notification display."""
    cleaned = " ".join(str(text or "").split())
    if len(cleaned) <= limit:
        return cleaned
    return f"{cleaned[: max(1, limit - 1)]}…"


def classify_inbound_notification(
    *,
    msg_type: str = "text",
    filter_category: str = "",
    content: str = "",
    filter_reason: str = "",
) -> tuple[str, str, str]:
    """Return (reason_code, reason_label, preview_text) for a Level-1 inbound message alert."""
    mtype = (msg_type or "").strip().lower()
    cat = (filter_category or "").strip().lower()
    reason = (filter_reason or "").strip().lower()
    raw_content = str(content or "").strip()
    if cat == "gray_enroll":
        return ("gray_enroll", "测试名单", "测试名单口令消息，内容不展示")
    if reason == "wechat_unsupported_placeholder" or is_wechat_unsupported_placeholder(raw_content):
        return ("unsupported_placeholder", "表情包/暂不支持", "表情包或微信暂不支持的消息")
    if cat == "emergency":
        return ("emergency", "紧急私信", truncate_notification_text(raw_content or "[紧急消息]", limit=120))
    if cat == "feedback":
        return ("feedback", "意见反馈", truncate_notification_text(raw_content or "[意见反馈]", limit=120))
    if mtype == "link":
        if raw_content:
            prefixed = (
                raw_content
                if raw_content.startswith(("[链接]", "[链接消息]"))
                else f"[链接] {raw_content}"
            )
            return ("media", "链接消息", truncate_notification_text(prefixed, limit=120))
        return ("media", "链接消息", "[链接消息]")
    if mtype and mtype != "text":
        type_label = _NON_TEXT_INBOUND_LABELS.get(mtype, "其他消息")
        return ("media", type_label, truncate_notification_text(raw_content or f"[{type_label}]", limit=120))
    if cat == "greeting":
        return ("greeting", "读者问候", truncate_notification_text(raw_content or "[空消息]", limit=120))
    return ("inbound", "新私信", truncate_notification_text(raw_content or "[空消息]", limit=120))


def build_case_target_url(case_id: int) -> str:
    """Build a librarian workbench URL that auto-pages to the target case anchor."""
    cid = int(case_id)
    return f"/dashboard/librarian?view=cases&focus_case={cid}#case-{cid}"


def build_inbox_target_url(event_seq: int) -> str:
    """Build a librarian inbox URL anchored to a specific inbound message."""
    seq = int(event_seq)
    return f"/dashboard/librarian?view=inbox#inbox-{seq}"


def build_announcement_target_url(announcement_id: int) -> str:
    """Build a bulletin board URL anchored to a specific announcement."""
    aid = int(announcement_id)
    return f"/dashboard/announcements#announcement-{aid}"


def build_staff_feedback_target_url(feedback_id: int) -> str:
    """Open the page containing the notification's feedback item."""
    fid = int(feedback_id)
    return f"/dashboard/staff-feedback?focus={fid}#staff-feedback-{fid}"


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
