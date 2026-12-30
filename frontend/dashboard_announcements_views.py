from __future__ import annotations

from collections.abc import (
    Mapping,
    Sequence,
)
from typing import Any
from .dashboard_controls import (
    action_dialog,
    compact_item,
)
from support_backend.shared import escape_html
from .dashboard_controls import render_notice_html
from .dashboard_announcements_common import (
    ANNOUNCEMENT_CONTENT_MAX_LEN,
    ANNOUNCEMENT_TITLE_MAX_LEN,
    VALID_ANNOUNCEMENT_FILTERS,
    _DELETE_ICON,
    _EDIT_ICON,
    _PIN_ICON_SVG,
    _UNPIN_ICON,
    _icon,
    _int,
    _published_at,
    _safe_announcement_id,
    _send_count,
    _sender_name,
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
def _render_composer_panel(*, opened: bool = False, notice: str = "", notice_kind: str = "info") -> str:
    body = (
        render_notice_html(notice, notice_kind)
        + '<form class="ann-form" method="post" action="/dashboard/admin/announcements/create">'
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
    )
    return action_dialog(
        "announcement-create", "发布新公告", body, opened=opened,
        icon_svg=_icon('<path d="M8 1v14M1 8h14"/>'),
    )
def _render_admin_actions(
    *,
    aid: str,
    title: str,
    content: str,
    is_pinned: bool,
    active_filter: str,
    page: int,
    edit_open: bool = False,
    notice: str = "",
    notice_kind: str = "info",
) -> str:
    pin_value = "0" if is_pinned else "1"
    pin_label = "取消置顶" if is_pinned else "置顶公告"
    checked_attr = " checked" if is_pinned else ""
    context_inputs = (
        f'<input type="hidden" name="filter" value="{escape_html(active_filter)}">'
        f'<input type="hidden" name="page" value="{page}">'
    )

    return (
        '<div class="ann-item-actions">'
        f'<form method="post" action="/dashboard/admin/announcements/{aid}/pin">'
        f'<input type="hidden" name="is_pinned" value="{pin_value}">'
        f'{context_inputs}'
        f'<button class="button button--quiet" type="submit" aria-label="{pin_label}" title="{pin_label}">'
        f'{_UNPIN_ICON if is_pinned else _PIN_ICON_SVG}</button>'
        "</form>"
        + action_dialog(
            f"announcement-edit-{aid}",
            "编辑并重发",
            render_notice_html(notice, notice_kind)
            + f'<form class="ann-edit-form" method="post" action="/dashboard/admin/announcements/{aid}/edit">'
        f'{context_inputs}'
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
        "</form>",
            title=f"编辑公告：{title}",
            icon_svg=_EDIT_ICON,
            opened=edit_open,
        )
        + action_dialog(
            f"announcement-delete-{aid}",
            "删除",
            f'<form method="post" action="/dashboard/admin/announcements/{aid}/delete">'
        '<input type="hidden" name="confirm" value="yes">'
        f'{context_inputs}'
        '<span class="trash-confirm-label">确认删除此公告？</span>'
        '<button class="button button--danger button--xs" type="submit">确认删除</button>'
        "</form>",
            title=f"删除公告：{title}",
            icon_svg=_DELETE_ICON,
            danger=True,
        )
        + "</div>"
    )
def _render_announcement_item(
    item: Mapping[str, Any],
    *,
    is_admin: bool,
    active_filter: str,
    page: int,
    edit_open: bool = False,
    notice: str = "",
    notice_kind: str = "info",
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
            page=page,
            edit_open=edit_open,
            notice=notice,
            notice_kind=notice_kind,
        )
        if is_admin and aid
        else ""
    )
    summary = (
        f'<span class="ann-summary-title">{escape_html(title)}</span>'
        f"{pin_badge}{resent_badge}{edited_badge}"
    )
    body = (
        '<div class="ann-item-head">'
        f'<h3 class="ann-item-title">{escape_html(title)}</h3>'
        f'<div class="ann-item-meta">{escape_html(" · ".join(meta_parts))}</div>'
        "</div>"
        f'<div class="ann-item-body">{escape_html(content)}</div>'
    )
    key = f"announcement-{aid}" if aid else ""
    return f"<li>{compact_item(summary, body, key=key)}{actions_html}</li>"
def render_announcements_page(
    announcements: Sequence[Mapping[str, Any]],
    *,
    counts: Mapping[str, Any] | None = None,
    is_admin: bool = False,
    active_filter: str = "all",
    page: int = 1,
    page_count: int = 1,
    notice: str = "",
    notice_kind: str = "info",
    edit_id: int = 0,
    open_composer: bool = False,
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

    matching_edit = (
        is_admin
        and edit_id > 0
        and any(_safe_announcement_id(item.get("announcement_id", "")) == str(edit_id) for item in items)
    )
    notice_html = (
        ""
        if notice and is_admin and (open_composer or matching_edit)
        else render_notice_html(notice, notice_kind)
    )
    tabs_html = _render_filter_tabs(
        active_filter=filt,
        total_count=total_count,
        pinned_count=pinned_count,
    )
    composer_html = (
        _render_composer_panel(
            opened=open_composer,
            notice=notice if open_composer else "",
            notice_kind=notice_kind,
        )
        if is_admin
        else ""
    )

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
            _render_announcement_item(
                item,
                is_admin=is_admin,
                active_filter=filt,
                page=page,
                edit_open=is_admin and _safe_announcement_id(item.get("announcement_id", "")) == str(edit_id),
                notice=notice if is_admin and _safe_announcement_id(item.get("announcement_id", "")) == str(edit_id) else "",
                notice_kind=notice_kind,
            )
            for item in items
        ]
        board_body = f'<ol class="ann-list">{"".join(rendered_items)}</ol>'

    pager = ""
    if page_count > 1:
        href_prefix = "/dashboard/announcements?"
        if filt == "pinned":
            href_prefix += "filter=pinned&amp;"
        links = []
        if page > 1:
            links.append(f'<a href="{href_prefix}page={page - 1}">上一页</a>')
        if page < page_count:
            links.append(f'<a href="{href_prefix}page={page + 1}">下一页</a>')
        pager = (
            '<nav class="inbox-paging" aria-label="公告分页">'
            f'<span class="paging-meta">第 {page} / {page_count} 页</span>{"".join(links)}</nav>'
        )

    board_html = (
        '<section class="panel panel--span-12 ann-board-panel" aria-labelledby="ann-board-title">'
        '<div class="panel-head">'
        f'<h2 id="ann-board-title">{board_title}</h2>'
        '<div class="panel-head-actions">'
        f'<span class="period-chip">共 {len(items)} 条</span>'
        f"{composer_html}"
        "</div>"
        "</div>"
        f"{pager}{board_body}"
        "</section>"
    )

    return f'{notice_html}{tabs_html}<div class="dashboard-grid">{board_html}</div>'
