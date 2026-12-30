"""Notification classification, levels, and target URLs."""

from __future__ import annotations

from typing import Final

from .filters import is_wechat_unsupported_placeholder

from ._notification_levels import (
    DEFAULT_NOTIFICATION_LEVEL,
    NOTIFICATION_LEVELS,
)
from ._notification_levels import (
    NOTIFICATION_LEVEL_ALL as NOTIFICATION_LEVEL_ALL,
    NOTIFICATION_LEVEL_EMERGENCY as NOTIFICATION_LEVEL_EMERGENCY,
    NOTIFICATION_LEVEL_MANUAL as NOTIFICATION_LEVEL_MANUAL,
    normalize_notification_level as normalize_notification_level,
    should_notify_for_level as should_notify_for_level,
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

_NON_TEXT_INBOUND_LABELS: Final[dict[str, str]] = {
    "image": "图片消息",
    "voice": "语音消息",
    "video": "视频消息",
    "shortvideo": "短视频消息",
    "location": "位置消息",
    "link": "链接消息",
    "file": "文件消息",
}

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
