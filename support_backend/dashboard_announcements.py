"""Server-rendered Bulletin Board (公告板) HTML components and pinned announcement strip."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any
from urllib.parse import quote

from .shared import escape_html, render_notice_html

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

_PIN_ICON_SVG = (
    '<svg class="ann-pin-icon" width="14" height="14" viewBox="0 0 16 16" fill="none" '
    'stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" '
    f'aria-hidden="true">{_PIN_ICON_PATHS}</svg>'
)

_STRIP_PIN_ICON_SVG = (
    '<svg class="pinned-board-icon" width="16" height="16" viewBox="0 0 16 16" fill="none" '
    'stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" '
    f'aria-hidden="true">{_PIN_ICON_PATHS}</svg>'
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


def _preview_text(content: str, limit: int = 120) -> str:
    cleaned = " ".join(str(content or "").split())
    if len(cleaned) <= limit:
        return cleaned
    return f"{cleaned[: max(1, limit - 1)].rstrip()}…"


def render_pinned_announcements_strip(
    pinned_announcements: Sequence[Mapping[str, Any]],
    *,
    is_admin: bool = False,
) -> str:
    """Render the compact pinned-announcements strip for the Librarian Workbench."""
    items = (
        [item for item in pinned_announcements if isinstance(item, Mapping)]
        if isinstance(pinned_announcements, Sequence)
        and not isinstance(pinned_announcements, (str, bytes))
        else []
    )
    if not items:
        return ""

    link_label = "管理公告板 →" if is_admin else "查看全部公告 →"
    rows: list[str] = []
    for item in items:
        aid = escape_html(_safe_announcement_id(item.get("announcement_id", "")))
        title = str(item.get("title") or "").strip() or "（无标题）"
        content = str(item.get("content") or "").strip()
        sender = _sender_name(item)
        published = _published_at(item)
        send_count = _send_count(item)

        resent_badge = '<span class="badge ochre">已修订重发</span>' if send_count > 1 else ""
        meta_text = f"{sender} · {published}" if published else sender

        if not content:
            body_html = ""
        elif len(content) <= 140 and content.count("\n") <= 1:
            body_html = f'<p class="pinned-board-item-body">{escape_html(content)}</p>'
        else:
            preview = _preview_text(content, 120)
            body_html = (
                f'<p class="pinned-board-item-body">{escape_html(preview)}</p>'
                '<details class="ann-strip-more">'
                "<summary>展开全文</summary>"
                f'<p class="pinned-board-item-full">{escape_html(content)}</p>'
                "</details>"
            )

        href = f"/dashboard/announcements#announcement-{aid}" if aid else "/dashboard/announcements"
        rows.append(
            '<li class="pinned-board-item">'
            '<div class="pinned-board-item-head">'
            '<div class="pinned-board-item-title-group">'
            f'<a class="pinned-board-item-title" href="{href}">{escape_html(title)}</a>'
            f"{resent_badge}"
            "</div>"
            f'<span class="pinned-board-item-meta">{escape_html(meta_text)}</span>'
            "</div>"
            f"{body_html}"
            "</li>"
        )

    return (
        '<section class="pinned-board-strip" aria-labelledby="pinned-board-title">'
        '<div class="pinned-board-head">'
        '<div class="pinned-board-head-main">'
        f"{_STRIP_PIN_ICON_SVG}"
        '<h2 id="pinned-board-title">置顶公告</h2>'
        f'<span class="badge ochre">{len(items)} 条</span>'
        "</div>"
        f'<a class="pinned-board-link" href="/dashboard/announcements">{link_label}</a>'
        "</div>"
        f'<ul class="pinned-board-list">{"".join(rows)}</ul>'
        "</section>"
    )


def _render_filter_tabs(*, active_filter: str, total_count: int, pinned_count: int) -> str:
    all_curr = ' aria-current="page"' if active_filter == "all" else ""
    pinned_curr = ' aria-current="page"' if active_filter == "pinned" else ""
    return (
        '<nav class="view-tabs" aria-label="公告筛选">'
        f'<a href="/dashboard/announcements"{all_curr}>全部公告 <span class="view-tab-count">{total_count}</span></a>'
        f'<a href="/dashboard/announcements?filter=pinned"{pinned_curr}>置顶公告 <span class="view-tab-count">{pinned_count}</span></a>'
        "</nav>"
    )


def _render_composer_panel() -> str:
    return (
        '<section class="panel panel--span-12 ann-composer-panel" aria-labelledby="ann-compose-title">'
        '<div class="panel-head">'
        '<h2 id="ann-compose-title">发布新公告</h2>'
        '<span class="period-chip">发布后全体馆员可见</span>'
        "</div>"
        '<form class="ann-form" method="post" action="/dashboard/admin/announcements/create">'
        '<label class="ann-field"><span>公告标题</span>'
        f'<input class="form-control" name="title" maxlength="{ANNOUNCEMENT_TITLE_MAX_LEN}" '
        'required autocomplete="off" placeholder="例如：本周五 14:00 借阅系统维护通知">'
        "</label>"
        '<label class="ann-field"><span>公告正文</span>'
        f'<textarea class="form-control ann-textarea" name="content" rows="4" maxlength="{ANNOUNCEMENT_CONTENT_MAX_LEN}" '
        'required placeholder="输入要向全体馆员发布的工作通知或说明…"></textarea>'
        "</label>"
        '<div class="ann-form-footer">'
        '<label class="ann-pin-check"><input type="checkbox" name="is_pinned" value="1"><span>发布并置顶显示</span></label>'
        '<button class="button" type="submit">发布公告</button>'
        "</div>"
        "</form>"
        "</section>"
    )


def _render_admin_actions(
    *,
    aid: str,
    title: str,
    content: str,
    is_pinned: bool,
    active_filter: str,
) -> str:
    pin_value = "0" if is_pinned else "1"
    pin_label = "取消置顶" if is_pinned else "置顶公告"
    checked_attr = " checked" if is_pinned else ""
    safe_filter = escape_html(active_filter)

    return (
        '<div class="ann-item-actions">'
        f'<form method="post" action="/dashboard/admin/announcements/{aid}/pin">'
        f'<input type="hidden" name="is_pinned" value="{pin_value}">'
        f'<input type="hidden" name="filter" value="{safe_filter}">'
        f'<button class="button button--quiet button--xs" type="submit">{pin_label}</button>'
        "</form>"
        '<details class="queue-details ann-edit-details">'
        "<summary>编辑并重发</summary>"
        f'<form class="ann-edit-form" method="post" action="/dashboard/admin/announcements/{aid}/edit">'
        f'<input type="hidden" name="filter" value="{safe_filter}">'
        '<label class="ann-field"><span>公告标题</span>'
        f'<input class="form-control" name="title" value="{escape_html(title)}" '
        f'maxlength="{ANNOUNCEMENT_TITLE_MAX_LEN}" required autocomplete="off">'
        "</label>"
        '<label class="ann-field"><span>公告正文</span>'
        f'<textarea class="form-control ann-textarea" name="content" rows="4" '
        f'maxlength="{ANNOUNCEMENT_CONTENT_MAX_LEN}" required>{escape_html(content)}</textarea>'
        "</label>"
        '<div class="ann-edit-footer">'
        '<label class="ann-pin-check">'
        f'<input type="checkbox" name="is_pinned" value="1"{checked_attr}>'
        "<span>置顶显示</span>"
        "</label>"
        '<div class="ann-edit-buttons">'
        '<button class="button button--xs" type="submit" name="submit_action" value="resend">保存并重新发送</button>'
        '<button class="button button--quiet button--xs" type="submit" name="submit_action" value="save">仅保存修改</button>'
        "</div>"
        "</div>"
        "</form>"
        "</details>"
        '<details class="trash-confirm ann-delete-details">'
        '<summary class="button button--danger-quiet button--xs">删除</summary>'
        f'<form class="trash-confirm-popover" method="post" action="/dashboard/admin/announcements/{aid}/delete">'
        '<input type="hidden" name="confirm" value="yes">'
        f'<input type="hidden" name="filter" value="{safe_filter}">'
        '<span class="trash-confirm-label">确认删除此公告？</span>'
        '<button class="button button--danger button--xs" type="submit">确认删除</button>'
        "</form>"
        "</details>"
        "</div>"
    )


def _render_announcement_item(
    item: Mapping[str, Any],
    *,
    is_admin: bool,
    active_filter: str,
) -> str:
    aid = escape_html(_safe_announcement_id(item.get("announcement_id", "")))
    title = str(item.get("title") or "").strip() or "（无标题）"
    content = str(item.get("content") or "")
    is_pinned = bool(item.get("is_pinned"))
    send_count = _send_count(item)
    edited_after_send = bool(item.get("edited_after_send"))
    sender = _sender_name(item)
    published = _published_at(item)
    updated_at = str(item.get("updated_at_utc8") or "").strip()

    pin_badge = (
        f'<span class="badge ochre ann-pin-badge">{_PIN_ICON_SVG}<span>置顶</span></span>'
        if is_pinned
        else ""
    )
    resent_badge = (
        f'<span class="badge teal">已修订重发 · 第 {send_count} 次发送</span>'
        if send_count > 1
        else ""
    )
    edited_badge = '<span class="badge muted">已编辑</span>' if edited_after_send else ""

    verb = "重发于" if send_count > 1 else "发布于"
    meta_parts = [sender]
    if published:
        meta_parts.append(f"{verb} {published}")
    if edited_after_send and updated_at:
        meta_parts.append(f"编辑于 {updated_at}")

    actions_html = (
        _render_admin_actions(
            aid=aid,
            title=title,
            content=content,
            is_pinned=is_pinned,
            active_filter=active_filter,
        )
        if is_admin and aid
        else ""
    )
    item_cls = "ann-item ann-item--pinned" if is_pinned else "ann-item"
    id_attr = f' id="announcement-{aid}"' if aid else ""

    return (
        f'<li class="{item_cls}"{id_attr}>'
        '<div class="ann-item-head">'
        '<div class="ann-item-title-group">'
        f"{pin_badge}"
        f'<h3 class="ann-item-title">{escape_html(title)}</h3>'
        f"{resent_badge}"
        f"{edited_badge}"
        "</div>"
        f'<div class="ann-item-meta">{escape_html(" · ".join(meta_parts))}</div>'
        "</div>"
        f'<div class="ann-item-body">{escape_html(content)}</div>'
        f"{actions_html}"
        "</li>"
    )


def render_announcements_page(
    announcements: Sequence[Mapping[str, Any]],
    *,
    counts: Mapping[str, Any] | None = None,
    is_admin: bool = False,
    active_filter: str = "all",
    notice: str = "",
    notice_kind: str = "info",
) -> str:
    """Render the server-rendered Bulletin Board (公告板) main content HTML."""
    filt = active_filter if active_filter in VALID_ANNOUNCEMENT_FILTERS else "all"
    items = (
        [item for item in announcements if isinstance(item, Mapping)]
        if isinstance(announcements, Sequence) and not isinstance(announcements, (str, bytes))
        else []
    )
    counts_map = counts if isinstance(counts, Mapping) else {}
    computed_pinned = sum(1 for item in items if bool(item.get("is_pinned")))
    total_count = max(0, _int(counts_map.get("total"), default=len(items)))
    pinned_count = max(0, _int(counts_map.get("pinned"), default=computed_pinned))

    notice_html = render_notice_html(notice, notice_kind)
    tabs_html = _render_filter_tabs(
        active_filter=filt,
        total_count=total_count,
        pinned_count=pinned_count,
    )
    composer_html = _render_composer_panel() if is_admin else ""

    board_title = "置顶公告" if filt == "pinned" else "公告列表"
    if not items:
        if filt == "pinned":
            empty_msg = "当前暂无置顶公告。"
        elif is_admin:
            empty_msg = "暂未发布公告，可在上方发布首条通知。"
        else:
            empty_msg = "管理员暂未发布公告。"
        board_body = f'<p class="panel-note ann-empty">{empty_msg}</p>'
    else:
        rendered_items = [
            _render_announcement_item(item, is_admin=is_admin, active_filter=filt)
            for item in items
        ]
        board_body = f'<ol class="ann-list">{"".join(rendered_items)}</ol>'

    board_html = (
        '<section class="panel panel--span-12 ann-board-panel" aria-labelledby="ann-board-title">'
        '<div class="panel-head">'
        f'<h2 id="ann-board-title">{board_title}</h2>'
        f'<span class="period-chip">共 {len(items)} 条</span>'
        "</div>"
        f"{board_body}"
        "</section>"
    )

    return f'{notice_html}{tabs_html}<div class="dashboard-grid">{composer_html}{board_html}</div>'
