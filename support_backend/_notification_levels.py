"""Notification level rules and rendered script metadata."""

from __future__ import annotations

import json
from typing import Final

NOTIFICATION_LEVEL_ALL: Final[int] = 1

NOTIFICATION_LEVEL_MANUAL: Final[int] = 2

NOTIFICATION_LEVEL_EMERGENCY: Final[int] = 3

DEFAULT_NOTIFICATION_LEVEL: Final[int] = NOTIFICATION_LEVEL_MANUAL

NOTIFICATION_LEVELS: Final[tuple[tuple[int, str, str, str], ...]] = (
    (
        NOTIFICATION_LEVEL_ALL,
        "L1 全部",
        "全部消息",
        "全部消息：有读者发来新消息时立即提醒（含自动回复、人工工单、紧急求助与服务异常）",
    ),
    (
        NOTIFICATION_LEVEL_MANUAL,
        "L2 人工",
        "需人工",
        "需人工（默认）会提醒待人工处理的消息、读者追问、紧急求助和服务异常。公告和馆员反馈动态也会提醒。",
    ),
    (
        NOTIFICATION_LEVEL_EMERGENCY,
        "L3 紧急",
        "仅紧急",
        "仅紧急：仅在紧急求助私信或系统服务异常时提醒",
    ),
)

def normalize_notification_level(value: object) -> int:
    """Normalize notification level to 1 (all), 2 (manual, default), or 3 (emergency only)."""
    try:
        parsed = int(str(value).strip())
    except (TypeError, ValueError):
        return DEFAULT_NOTIFICATION_LEVEL
    if parsed in (NOTIFICATION_LEVEL_ALL, NOTIFICATION_LEVEL_MANUAL, NOTIFICATION_LEVEL_EMERGENCY):
        return parsed
    return DEFAULT_NOTIFICATION_LEVEL

def should_notify_for_level(*, level: object, item_kind: str, reason_code: str = "") -> bool:
    """Return whether an alert item should fire at the selected notification level."""
    lv = normalize_notification_level(level)
    kind = (item_kind or "").strip().lower()
    reason = (reason_code or "").strip().lower()
    if kind == "monitor_alert":
        return True
    if kind in ("announcement", "staff_feedback"):
        return lv != NOTIFICATION_LEVEL_EMERGENCY
    if kind == "manual_reply":
        if lv == NOTIFICATION_LEVEL_EMERGENCY:
            return reason == "emergency"
        return True
    if kind == "inbound_message":
        return lv == NOTIFICATION_LEVEL_ALL
    return False

_NOTIFICATION_LEVEL_META: Final[str] = json.dumps(
    {str(level): {"short": short, "name": name, "desc": desc} for level, short, name, desc in NOTIFICATION_LEVELS},
    ensure_ascii=False,
)

_NOTIFICATION_LEVELS_BY_KIND: Final[str] = json.dumps({
    kind: [str(level) for level, *_ in NOTIFICATION_LEVELS if should_notify_for_level(level=level, item_kind=kind)]
    for kind in ("announcement", "staff_feedback")
})
