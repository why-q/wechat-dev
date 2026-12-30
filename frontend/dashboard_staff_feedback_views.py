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
from support_backend.media import (
    STAFF_FEEDBACK_MAX_ATTACHMENTS,
    STAFF_FEEDBACK_MAX_IMAGE_BYTES,
    STAFF_FEEDBACK_MAX_TOTAL_BYTES,
    STAFF_FEEDBACK_MAX_VIDEOS,
    STAFF_FEEDBACK_MAX_VIDEO_BYTES,
)
from support_backend.shared import escape_html
from .dashboard_controls import render_notice_html
from .dashboard_staff_feedback_common import (
    STAFF_FEEDBACK_CATEGORY_META,
    STAFF_FEEDBACK_CONTENT_MAX_LEN,
    STAFF_FEEDBACK_CONTEXT_MAX_LEN,
    STAFF_FEEDBACK_REPLY_MAX_LEN,
    STAFF_FEEDBACK_STATUS_META,
    STAFF_FEEDBACK_TITLE_MAX_LEN,
    VALID_STAFF_FEEDBACK_CATEGORY_FILTERS,
    VALID_STAFF_FEEDBACK_STATUS_FILTERS,
    _ATTACHMENT_PICK_ICON_SVG,
    _DELETE_ICON,
    _FILE_PILL_ICON_SVG,
    _REPLY_ICON,
    _SCREEN_RECORD_ICON_SVG,
    _build_filter_href,
    _format_byte_size,
    _int,
    _render_status_tabs,
    _safe_feedback_id,
)

def _render_category_filters(*, active_status: str, active_category: str) -> str:
    items: tuple[tuple[str, str], ...] = (
        ("all", "全部类型"),
        ("bug", "BUG 反馈"),
        ("permission", "权限申请"),
        ("suggestion", "功能建议"),
        ("other", "其他事项"),
    )
    links: list[str] = []
    for key, label in items:
        curr = ' aria-current="true"' if active_category == key else ""
        href = _build_filter_href(status=active_status, category=key)
        links.append(f'<a class="sfb-cat-chip" href="{href}"{curr} data-soft-nav="1">{escape_html(label)}</a>')
    return f'<div class="sfb-cat-filters" role="navigation" aria-label="反馈类型筛选">{"".join(links)}</div>'
def _render_composer_form() -> str:
    cat_options: list[str] = []
    for idx, (cat_key, (cat_label, _tone, placeholder)) in enumerate(STAFF_FEEDBACK_CATEGORY_META.items()):
        checked = " checked" if idx == 0 else ""
        cat_options.append(
            '<label class="sfb-cat-pill">'
            f'<input type="radio" name="category" value="{escape_html(cat_key)}" '
            f'data-placeholder="{escape_html(placeholder)}"{checked}>'
            f"<span>{escape_html(cat_label)}</span>"
            "</label>"
        )
    default_placeholder = STAFF_FEEDBACK_CATEGORY_META["bug"][2]
    accept_attr = (
        "image/png,image/jpeg,image/gif,image/webp,"
        "video/mp4,video/webm,video/quicktime,video/x-matroska,"
        ".pdf,.txt,.log,.md,.csv,.json"
    )
    return (
        '<form class="sfb-form" id="sfb-submit-form" method="post" '
        'action="/dashboard/staff-feedback/submit" enctype="multipart/form-data" data-no-pending="1">'
        '<div class="sfb-field">'
        '<span class="sfb-field-label">反馈类型</span>'
        f'<div class="sfb-cat-group" role="radiogroup" aria-label="反馈类型">{"".join(cat_options)}</div>'
        "</div>"
        '<div class="sfb-row-grid">'
        '<label class="sfb-field">'
        '<span class="sfb-field-label">标题 <span class="sfb-req" aria-hidden="true">*</span></span>'
        f'<input class="form-control" type="text" name="title" maxlength="{STAFF_FEEDBACK_TITLE_MAX_LEN}" '
        'required autocomplete="off" placeholder="一句话概括问题、建议或需要申请的权限">'
        "</label>"
        '<label class="sfb-field">'
        '<span class="sfb-field-label">关联页面 / 场景（选填）</span>'
        f'<input class="form-control" type="text" name="page_context" maxlength="{STAFF_FEEDBACK_CONTEXT_MAX_LEN}" '
        'autocomplete="off" placeholder="例如：馆员工作台 · 回复读者 / 分流航图">'
        "</label>"
        "</div>"
        '<label class="sfb-field">'
        '<span class="sfb-field-label">详细说明 <span class="sfb-req" aria-hidden="true">*</span></span>'
        f'<textarea class="form-control sfb-textarea" id="sfb-content-textarea" name="content" rows="5" '
        f'maxlength="{STAFF_FEEDBACK_CONTENT_MAX_LEN}" required '
        f'placeholder="{escape_html(default_placeholder)}"></textarea>'
        "</label>"
        '<div class="sfb-media-zone" id="sfb-dropzone">'
        '<div class="sfb-media-toolbar">'
        '<div class="sfb-media-actions">'
        '<label class="button button--quiet button--xs sfb-pick-label" '
        'title="支持选择截图、录屏视频或 PDF/文本日志">'
        f"{_ATTACHMENT_PICK_ICON_SVG}"
        "<span>选择图片 / 视频 / 文件</span>"
        f'<input id="sfb-file-input" type="file" name="attachments" accept="{accept_attr}" multiple hidden>'
        "</label>"
        '<button type="button" class="button button--quiet button--xs sfb-record-btn" id="sfb-record-btn" '
        'title="直接录制当前屏幕操作流程，停止后自动附加为视频">'
        f"{_SCREEN_RECORD_ICON_SVG}"
        "<span>录制屏幕（BUG 流程）</span>"
        "</button>"
        '<label class="sfb-audio-opt" id="sfb-audio-opt">'
        '<input type="checkbox" id="sfb-record-audio">'
        "<span>附带声音</span>"
        "</label>"
        "</div>"
        '<span class="sfb-media-limit">'
        f"支持拖拽文件或 Ctrl+V 粘贴截图 · 最多 {STAFF_FEEDBACK_MAX_ATTACHMENTS} 个附件"
        f"（含最多 {STAFF_FEEDBACK_MAX_VIDEOS} 段视频），"
        f"图/文档 ≤ {STAFF_FEEDBACK_MAX_IMAGE_BYTES // (1024 * 1024)}MB，"
        f"视频 ≤ {STAFF_FEEDBACK_MAX_VIDEO_BYTES // (1024 * 1024)}MB，"
        f"总计 ≤ {STAFF_FEEDBACK_MAX_TOTAL_BYTES // (1024 * 1024)}MB"
        "</span>"
        "</div>"
        '<div class="sfb-rec-bar" id="sfb-rec-bar" role="status" aria-live="polite" hidden>'
        '<div class="sfb-rec-status">'
        '<span class="sfb-rec-dot" aria-hidden="true"></span>'
        '<span class="sfb-rec-label">正在录制屏幕</span>'
        '<span class="sfb-rec-timer" id="sfb-rec-timer">00:00</span>'
        '<span class="sfb-rec-size" id="sfb-rec-size">0 KB</span>'
        '<span class="sfb-rec-hint">可切到其他标签页演示问题，最长 3 分钟</span>'
        "</div>"
        '<div class="sfb-rec-controls">'
        '<button type="button" class="button button--xs" id="sfb-rec-stop">停止并附加视频</button>'
        '<button type="button" class="button button--quiet button--xs" id="sfb-rec-cancel">取消</button>'
        "</div>"
        "</div>"
        '<div class="sfb-preview-wrap" id="sfb-preview-wrap" hidden>'
        '<div class="sfb-preview-head">'
        '<span class="sfb-preview-summary" id="sfb-preview-summary"></span>'
        '<button type="button" class="button button--quiet button--xs" id="sfb-clear-files">清空附件</button>'
        "</div>"
        '<div class="sfb-preview-list" id="sfb-preview-list"></div>'
        "</div>"
        '<div class="sfb-upload-progress" id="sfb-upload-progress" hidden>'
        '<div class="sfb-upload-track"><div class="sfb-upload-bar" id="sfb-upload-bar"></div></div>'
        '<span class="sfb-upload-label" id="sfb-upload-label">正在上传…</span>'
        "</div>"
        "</div>"
        '<div class="sfb-form-footer">'
        '<span class="sfb-form-error" id="sfb-form-error" role="alert" aria-live="polite"></span>'
        '<button class="button" type="submit" id="sfb-submit-btn">发送给管理员</button>'
        "</div>"
        "</form>"
    )
def _render_attachment_gallery(attachments: Sequence[Mapping[str, Any]]) -> str:
    if not attachments:
        return ""
    images: list[str] = []
    videos: list[str] = []
    files: list[str] = []
    for att in attachments:
        kind = str(att.get("kind") or "file").strip().lower()
        url = str(att.get("url") or "").strip()
        if not url:
            continue
        name = str(att.get("original_filename") or "附件").strip() or "附件"
        mime = str(att.get("mime_type") or "").strip()
        size_txt = _format_byte_size(_int(att.get("byte_size")))
        safe_url = escape_html(url)
        safe_name = escape_html(name)
        dl_url = escape_html(f"{url}?download=1")
        if kind == "image":
            images.append(
                '<div class="sfb-img-card">'
                f'<button type="button" class="media-thumb-btn sfb-img-thumb" '
                f'data-full-src="{safe_url}" aria-label="点击查看大图：{safe_name}">'
                f'<img src="{safe_url}" alt="{safe_name}" loading="lazy">'
                "</button>"
                f'<a class="sfb-att-caption" href="{dl_url}" download="{safe_name}" title="{safe_name}">'
                f"{safe_name} · {size_txt}</a>"
                "</div>"
            )
        elif kind == "video":
            videos.append(
                '<div class="sfb-video-card">'
                f'<video class="sfb-video-player" controls preload="metadata" playsinline>'
                f'<source src="{safe_url}" type="{escape_html(mime)}">'
                f'您的浏览器不支持内嵌播放，请<a href="{dl_url}">下载视频</a>。'
                "</video>"
                '<div class="sfb-video-meta">'
                f'<span class="sfb-video-name" title="{safe_name}">{safe_name}</span>'
                f'<span class="sfb-video-size">{size_txt}</span>'
                f'<a class="sfb-video-dl" href="{dl_url}" download="{safe_name}">下载原视频</a>'
                "</div>"
                "</div>"
            )
        else:
            files.append(
                f'<a class="sfb-file-pill" href="{dl_url}" download="{safe_name}" title="{safe_name}">'
                f"{_FILE_PILL_ICON_SVG}"
                f'<span class="sfb-file-name">{safe_name}</span>'
                f'<span class="sfb-file-size">{size_txt}</span>'
                "</a>"
            )
    blocks: list[str] = []
    if images:
        blocks.append(f'<div class="sfb-img-grid">{"".join(images)}</div>')
    if videos:
        blocks.append(f'<div class="sfb-video-grid">{"".join(videos)}</div>')
    if files:
        blocks.append(f'<div class="sfb-file-list">{"".join(files)}</div>')
    return f'<div class="sfb-attachments">{"".join(blocks)}</div>' if blocks else ""
def _render_feedback_card(
    item: Mapping[str, Any],
    *,
    is_admin: bool,
    filter_inputs: str,
    is_unread_reply: bool,
) -> str:
    fid = _safe_feedback_id(item.get("feedback_id"))
    cat = str(item.get("category") or "other").strip().lower()
    cat_label, cat_tone, _ = STAFF_FEEDBACK_CATEGORY_META.get(cat, STAFF_FEEDBACK_CATEGORY_META["other"])
    status = str(item.get("status") or "open").strip().lower()
    status_label, status_tone = STAFF_FEEDBACK_STATUS_META.get(status, STAFF_FEEDBACK_STATUS_META["open"])
    title = str(item.get("title") or "").strip() or "（无标题）"
    content = str(item.get("content") or "")
    page_ctx = str(item.get("page_context") or "").strip()
    submitter_user = str(item.get("submitter_username") or "").strip()
    submitter_display = str(item.get("submitter_display_name") or "").strip() or submitter_user or "馆员"
    created_at = str(item.get("created_at_utc8") or item.get("created_at_utc") or "").strip()
    admin_reply = str(item.get("admin_reply") or "").strip()
    handled_by = str(item.get("handled_by_display_name") or item.get("handled_by") or "").strip()
    handled_at = str(item.get("handled_at_utc8") or item.get("handled_at_utc") or "").strip()
    attachments = item.get("attachments") or []

    unread_badge = '<span class="badge urgent">新回复</span>' if is_unread_reply else ""
    ctx_html = (
        f'<span class="sfb-ctx-chip">页面：{escape_html(page_ctx)}</span>'
        if page_ctx
        else ""
    )
    who_html = (
        f'<span class="sfb-submitter">{escape_html(submitter_display)}'
        + (f" <code>{escape_html(submitter_user)}</code>" if submitter_user and submitter_user != submitter_display else "")
        + "</span>"
        if is_admin
        else ""
    )
    meta_parts = [p for p in (who_html, f'<span class="sfb-time">{escape_html(created_at)}</span>' if created_at else "") if p]

    att_html = _render_attachment_gallery(attachments)
    reply_box = ""
    if admin_reply or handled_by:
        reply_meta_bits = [b for b in (handled_by or "管理员", handled_at) if b]
        reply_body = escape_html(admin_reply) if admin_reply else "（管理员已更新处理状态）"
        reply_box = (
            '<div class="sfb-admin-reply">'
            '<div class="sfb-admin-reply-head">'
            f'<span class="sfb-admin-reply-label">管理员处理回复</span>'
            f'<span class="sfb-admin-reply-meta">{escape_html(" · ".join(reply_meta_bits))}</span>'
            "</div>"
            f'<p class="sfb-admin-reply-body">{reply_body}</p>'
            "</div>"
        )

    safe_title = escape_html(title)
    row_actions = ""
    actions_html = ""
    if is_admin and fid:
        status_opts = "".join(
            f'<option value="{escape_html(sk)}"{" selected" if sk == status else ""}>'
            f"{escape_html(sl)}</option>"
            for sk, (sl, _st) in STAFF_FEEDBACK_STATUS_META.items()
        )
        actions_html = (
            '<div><a class="button button--quiet button--xs" href="/dashboard/admin/users">前往账号权限</a></div>'
            if cat == "permission"
            else ""
        )
        triage_form = (
            f'<form class="sfb-admin-triage-form" method="post" action="/dashboard/admin/staff-feedback/{fid}/update">'
            f"{filter_inputs}"
            '<label class="sfb-inline-field"><span>状态</span>'
            f'<select class="form-control" name="status">{status_opts}</select>'
            "</label>"
            '<label class="sfb-field"><span>回复给馆员（选填）</span>'
            f'<textarea class="form-control sfb-reply-textarea" name="admin_reply" rows="2" '
            f'maxlength="{STAFF_FEEDBACK_REPLY_MAX_LEN}" placeholder="输入处理结果、修复进展或权限开通说明…">'
            f"{escape_html(admin_reply)}</textarea>"
            "</label>"
            '<div class="sfb-triage-buttons">'
            '<button class="button button--xs" type="submit">保存处理与回复</button>'
            "</div>"
            "</form>"
        )
        delete_form = (
            f'<form method="post" action="/dashboard/admin/staff-feedback/{fid}/delete">'
            '<input type="hidden" name="confirm" value="yes">'
            f"{filter_inputs}"
            '<span class="trash-confirm-label">确认删除该反馈及全部附件？</span>'
            '<button class="button button--danger button--xs" type="submit">确认删除</button>'
            "</form>"
        )
        context = f'<p class="sfb-item-body">{safe_title}</p>'
        row_actions = (
            '<div class="sfb-row-actions">'
            + action_dialog(f"sfb-triage-{fid}", "处理与回复", context + triage_form, icon_svg=_REPLY_ICON)
            + action_dialog(f"sfb-delete-{fid}", "删除", context + delete_form, danger=True, icon_svg=_DELETE_ICON)
            + '</div>'
        )
    elif not is_admin and status == "open" and fid:
        actions_html = (
            '<div class="sfb-item-actions">'
            '<details class="trash-confirm sfb-delete-details">'
            '<summary class="button button--danger-quiet button--xs">撤回反馈</summary>'
            f'<form class="trash-confirm-popover" method="post" action="/dashboard/staff-feedback/{fid}/delete">'
            '<input type="hidden" name="confirm" value="yes">'
            f"{filter_inputs}"
            '<span class="trash-confirm-label">仅待处理状态可撤回，确认撤回？</span>'
            '<button class="button button--danger button--xs" type="submit">确认撤回</button>'
            "</form>"
            "</details>"
            "</div>"
        )

    summary = (
        f'<span class="badge {status_tone}">{escape_html(status_label)}</span> '
        f'{unread_badge} <span class="sfb-summary-title">{safe_title}</span>'
    )
    if is_admin:
        summary += (
            '<span class="sfb-summary-meta">'
            f'<span>{escape_html(cat_label)}</span>'
            f'<span class="sfb-summary-author">{escape_html(submitter_display)}</span>'
            f'<span>{escape_html(created_at)}</span>'
            '</span>'
        )
    body = (
        '<div class="sfb-item-meta">'
        f'<span class="badge {cat_tone}">{escape_html(cat_label)}</span>'
        f'{"".join(meta_parts)}'
        f"{ctx_html}"
        "</div>"
        f'<div class="sfb-item-body">{escape_html(content)}</div>'
        f"{att_html}"
        f"{reply_box}"
        f"{actions_html}"
    )
    key = f"staff-feedback-{fid}" if fid else ""
    cls = "sfb-item sfb-item--unread" if is_unread_reply else "sfb-item"
    return f'<li class="{cls}">{compact_item(summary, body, key=key)}{row_actions}</li>'
def render_staff_feedback_page(
    items: Sequence[Mapping[str, Any]],
    *,
    counts: Mapping[str, Any] | None = None,
    is_admin: bool = False,
    current_username: str = "",
    active_status: str = "all",
    active_category: str = "all",
    page: int = 1,
    page_count: int = 1,
    notice: str = "",
    notice_kind: str = "info",
    unread_reply_ids: frozenset[int] = frozenset(),
    read_snapshot: str = "",
) -> str:
    """Render server-rendered HTML fragment for librarian-to-admin feedback."""
    clean_status = active_status if active_status in VALID_STAFF_FEEDBACK_STATUS_FILTERS else "all"
    clean_cat = active_category if active_category in VALID_STAFF_FEEDBACK_CATEGORY_FILTERS else "all"
    rows = (
        [it for it in items if isinstance(it, Mapping)]
        if isinstance(items, Sequence) and not isinstance(items, (str, bytes))
        else []
    )
    counts_map = counts if isinstance(counts, Mapping) else {}
    notice_html = render_notice_html(notice, notice_kind)

    tabs_html = _render_status_tabs(
        counts=counts_map,
        active_status=clean_status,
        active_category=clean_cat,
    )
    cat_filters_html = (
        _render_category_filters(active_status=clean_status, active_category=clean_cat)
        if is_admin
        else ""
    )

    composer_panel = ""
    if not is_admin:
        composer = action_dialog(
            "sfb-compose",
            "提交反馈",
            '<p class="panel-note">仅您与管理员可见</p>' + _render_composer_form(),
            title="提交反馈给管理员",
        )
        composer_panel = f'<div class="panel--span-12 sfb-composer-panel">{composer}</div>'

    mark_read_form = ""
    if not rows:
        empty_msg = (
            "当前筛选条件下暂无馆员反馈记录。"
            if is_admin or clean_status != "all" or clean_cat != "all"
            else "您还没有提交过问题反馈；有 BUG、权限需求或改进建议欢迎随时提交。"
        )
        list_body = f'<p class="panel-note sfb-empty">{escape_html(empty_msg)}</p>'
    else:
        filter_inputs = (
            f'<input type="hidden" name="filter_status" value="{escape_html(clean_status)}">'
            f'<input type="hidden" name="filter_category" value="{escape_html(clean_cat)}">'
            f'<input type="hidden" name="filter_page" value="{page}">'
        )
        if not is_admin and read_snapshot:
            mark_read_form = (
                '<form method="post" action="/dashboard/staff-feedback/mark-read">'
                f'{filter_inputs}<input type="hidden" name="read_snapshot" value="{escape_html(read_snapshot)}">'
                '<button class="button button--quiet button--xs" type="submit">将本页标为已读</button>'
                '</form>'
            )
        cards = [
            _render_feedback_card(
                item,
                is_admin=is_admin,
                filter_inputs=filter_inputs,
                is_unread_reply=(_int(item.get("feedback_id")) in unread_reply_ids),
            )
            for item in rows
        ]
        list_body = f'<ol class="sfb-list">{"".join(cards)}</ol>'

    pager = ""
    if page_count > 1:
        links: list[str] = []
        if page > 1:
            prev_href = _build_filter_href(status=clean_status, category=clean_cat, page=page - 1)
            links.append(f'<a href="{prev_href}">上一页</a>')
        if page < page_count:
            next_href = _build_filter_href(status=clean_status, category=clean_cat, page=page + 1)
            links.append(f'<a href="{next_href}">下一页</a>')
        pager = (
            '<nav class="inbox-paging" aria-label="反馈分页">'
            f'<span class="paging-meta">第 {page} / {page_count} 页</span>{"".join(links)}</nav>'
        )

    list_title = "馆员反馈列表" if is_admin else "我的反馈记录"
    list_head = cat_filters_html or f'<h2>{list_title}</h2>'
    list_badge = f"当前显示 {len(rows)} 条"
    unread_attr = "" if is_admin else f' data-unread-reply-count="{_int(counts_map.get("unread_reply"))}"'
    list_panel = (
        f'<section class="panel panel--span-12 sfb-list-panel" aria-label="{list_title}"{unread_attr}>'
        '<div class="panel-head">'
        f"{list_head}"
        '<div class="panel-head-actions">'
        f'<span class="period-chip">{escape_html(list_badge)}</span>{mark_read_form}'
        "</div></div>"
        f"{list_body}{pager}"
        "</section>"
    )

    return (
        f"{notice_html}"
        f"{tabs_html}"
        '<div class="dashboard-grid">'
        f"{composer_panel}"
        f"{list_panel}"
        "</div>"
    )
