from __future__ import annotations

from collections.abc import Mapping
from typing import Any
from urllib.parse import quote
from support_backend.shared import escape_html

ANNOUNCEMENT_TITLE_MAX_LEN = 120
ANNOUNCEMENT_CONTENT_MAX_LEN = 4000
VALID_ANNOUNCEMENT_FILTERS = frozenset({"all", "pinned"})
ANNOUNCEMENT_RESULT_NOTICES: dict[str, tuple[str, str]] = {
    "created": ("公告已发布并推送给在线馆员。", "info"),
    "resent": ("公告已更新并重新发送给在线馆员。", "info"),
    "saved": ("公告内容已保存（未重新发送提醒）。", "info"),
    "pinned": ("已将该公告置顶显示。", "info"),
    "unpinned": ("已取消该公告的置顶状态。", "info"),
    "deleted": ("公告已删除。", "info"),
    "invalid": ("请填写公告标题（最多 120 字）与正文内容（最多 4000 字）。", "error"),
    "not-found": ("未找到对应公告，可能已被删除。", "error"),
}
_PIN_ICON_PATHS = (
    '<path d="M9.5 2.5 13.5 6.5"/>'
    '<path d="M10.2 3.2 6.8 6.6 4.5 6.8 3.5 7.8 8.2 12.5 9.2 11.5 9.4 9.2 12.8 5.8"/>'
    '<path d="M5.85 10.15 2.5 13.5"/>'
)
def _icon(paths: str, cls: str = "") -> str:
    return (
        f'<svg class="{cls}" width="16" height="16" viewBox="0 0 16 16" fill="none" '
        'stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" '
        f'aria-hidden="true">{paths}</svg>'
    )
_PIN_ICON_SVG = _icon(_PIN_ICON_PATHS, "ann-pin-icon")
_UNPIN_ICON = _icon(_PIN_ICON_PATHS + '<path d="M2 2l12 12"/>')
_EDIT_ICON = _icon('<path d="M2 14l.8-3.6L11.5 1.7l2.8 2.8-8.7 8.7zM9.5 3.7l2.8 2.8"/>')
_DELETE_ICON = _icon('<path d="M2 4h12M6 4V2h4v2M3.5 4l.8 10h7.4l.8-10M6.5 7v4M9.5 7v4"/>')
_ANNOUNCEMENT_ICON_SVG = (
    '<svg class="ann-bell-icon" width="18" height="18" viewBox="0 0 16 16" fill="none" '
    'stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" '
    'aria-hidden="true">'
    '<path d="M2.5 6.4v3.2a1 1 0 0 0 1 1h1.7l4.8 2.4a.8.8 0 0 0 1.2-.7V3.7a.8.8 0 0 0-1.2-.7L5.2 5.4H3.5a1 1 0 0 0-1 1Z"/>'
    '<path d="M5.2 10.6 6 13.5"/>'
    '<path d="M13 6.2a2.4 2.4 0 0 1 0 3.6"/>'
    "</svg>"
)
def _int(value: object, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        return default
def _safe_announcement_id(raw: object) -> str:
    if isinstance(raw, bool):
        return ""
    try:
        return str(int(raw))  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        return quote(str(raw or "").strip(), safe="")
def _sender_name(item: Mapping[str, Any]) -> str:
    for key in (
        "last_sent_by_display_name",
        "last_sent_by",
        "author_display_name",
        "author_username",
    ):
        value = str(item.get(key) or "").strip()
        if value:
            return value
    return "管理员"
def _send_count(item: Mapping[str, Any]) -> int:
    count = _int(item.get("send_count"), default=0)
    if count > 0:
        return count
    return 2 if bool(item.get("is_resent")) else 1
def _published_at(item: Mapping[str, Any]) -> str:
    for key in ("published_at_utc8", "created_at_utc8", "published_hm"):
        value = str(item.get(key) or "").strip()
        if value:
            return value
    return ""
def render_librarian_announcement_trigger(
    *,
    unread_count: int = 0,
    total_count: int = 0,
    latest_seq: int = 0,
    auto_open: bool = False,
    username: str = "",
) -> str:
    """Render the top-right announcement reminder icon button and new-notice popover for librarians."""
    unread = max(0, _int(unread_count))
    total = max(0, _int(total_count))
    seq = max(0, _int(latest_seq))
    clean_user = str(username or "").strip()
    label = f"查看公告（{unread} 条未读）" if unread > 0 else "查看公告"
    safe_label = escape_html(label)
    cls = "ann-bell-btn is-unread" if unread > 0 else "ann-bell-btn"
    dot_hidden = "" if unread > 0 else " hidden"
    auto_flag = "1" if auto_open else "0"
    user_attr = f' data-user="{escape_html(clean_user)}"' if clean_user else ""
    return (
        '<div class="ann-bell-wrap" id="dashboard-ann-wrap">'
        f'<button type="button" class="{cls}" id="dashboard-ann-btn" '
        'data-feed-url="/dashboard/announcements/feed" '
        'data-read-url="/dashboard/announcements/read" '
        'data-status-url="/dashboard/announcements/status" '
        f'data-unread="{unread}" data-total="{total}" data-latest-seq="{seq}" '
        f'data-auto-open="{auto_flag}"{user_attr} '
        'aria-haspopup="dialog" aria-controls="dashboard-ann-dialog" '
        f'aria-label="{safe_label}" title="{safe_label}">'
        f"{_ANNOUNCEMENT_ICON_SVG}"
        f'<span class="ann-bell-dot" id="dashboard-ann-dot"{dot_hidden} aria-hidden="true"></span>'
        "</button>"
        '<div class="ann-bell-popover" id="dashboard-ann-popover" role="status" aria-live="polite" hidden>'
        '<button type="button" class="ann-bell-popover-main" id="dashboard-ann-popover-open">'
        '<span class="ann-bell-popover-dot" aria-hidden="true"></span>'
        '<span class="ann-bell-popover-copy">'
        '<span class="ann-bell-popover-title" id="dashboard-ann-popover-title">有新的公告</span>'
        '<span class="ann-bell-popover-sub" id="dashboard-ann-popover-sub">点击查看最新公告</span>'
        "</span>"
        "</button>"
        '<button type="button" class="ann-bell-popover-close" id="dashboard-ann-popover-close" aria-label="关闭提醒">×</button>'
        "</div>"
        "</div>"
    )
