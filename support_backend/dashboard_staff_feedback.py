"""Server-rendered Staff Feedback (馆员问题反馈 / 馆员反馈) HTML components and client script."""

from __future__ import annotations

import base64
from collections.abc import Mapping, Sequence
import hashlib
from typing import Any, Final
from urllib.parse import quote

from .dashboard_controls import action_dialog, compact_item
from .media import (
    STAFF_FEEDBACK_MAX_ATTACHMENTS,
    STAFF_FEEDBACK_MAX_FILE_BYTES,
    STAFF_FEEDBACK_MAX_IMAGE_BYTES,
    STAFF_FEEDBACK_MAX_TOTAL_BYTES,
    STAFF_FEEDBACK_MAX_VIDEO_BYTES,
    STAFF_FEEDBACK_MAX_VIDEOS,
)
from .shared import escape_html, render_notice_html

STAFF_FEEDBACK_TITLE_MAX_LEN = 120
STAFF_FEEDBACK_CONTENT_MAX_LEN = 4000
STAFF_FEEDBACK_CONTEXT_MAX_LEN = 200
STAFF_FEEDBACK_REPLY_MAX_LEN = 2000

VALID_STAFF_FEEDBACK_CATEGORIES: frozenset[str] = frozenset(
    {"bug", "permission", "suggestion", "other"}
)
VALID_STAFF_FEEDBACK_STATUSES: frozenset[str] = frozenset(
    {"open", "in_progress", "resolved", "closed"}
)
VALID_STAFF_FEEDBACK_STATUS_FILTERS: frozenset[str] = frozenset(
    {"all", "open", "in_progress", "resolved", "closed"}
)
VALID_STAFF_FEEDBACK_CATEGORY_FILTERS: frozenset[str] = frozenset(
    {"all", "bug", "permission", "suggestion", "other"}
)

STAFF_FEEDBACK_CATEGORY_META: dict[str, tuple[str, str, str]] = {
    "bug": (
        "BUG 反馈",
        "urgent",
        "请描述异常现象、复现步骤、预期结果；可点击下方「录制屏幕」直接录下操作流程，或按 Ctrl+V 粘贴报错截图…",
    ),
    "permission": (
        "权限申请",
        "ochre",
        "请说明需开通的权限（如回复读者、工单结案、模板草稿/审核等）及工作原因…",
    ),
    "suggestion": (
        "功能建议",
        "teal",
        "请描述您希望新增或改进的功能、当前痛点及理想使用方式…",
    ),
    "other": (
        "其他事项",
        "muted",
        "请详细填写需要管理员协助或知悉的事项，可附截图、录屏或文档…",
    ),
}

STAFF_FEEDBACK_STATUS_META: dict[str, tuple[str, str]] = {
    "open": ("待处理", "ochre"),
    "in_progress": ("处理中", "teal"),
    "resolved": ("已解决", "good"),
    "closed": ("已关闭", "muted"),
}

STAFF_FEEDBACK_RESULT_NOTICES: dict[str, tuple[str, str]] = {
    "created": ("反馈已发送给管理员，感谢您的配合与支持。", "info"),
    "updated": ("反馈状态与处理回复已保存。", "info"),
    "deleted": ("该条反馈及附件已删除。", "info"),
    "withdrawn": ("已撤回该条反馈。", "info"),
    "mark-read-stale": ("页面已更新，请查看后再将本页标为已读。", "info"),
    "invalid": ("请检查表单填写内容：需选择反馈类型，填写标题（120 字内）与详细说明（4000 字内）。", "error"),
    "too-large": ("上传附件超出大小上限（单张图片/文档 10MB、视频 50MB、单次总计 80MB）。", "error"),
    "unsupported-file": ("存在不支持的附件格式，仅支持常见图片、MP4/WebM/MOV/MKV 视频及 PDF/TXT/LOG/MD/CSV/JSON 文件。", "error"),
    "too-many-files": ("单次最多上传 6 个附件（且最多包含 2 段视频）。", "error"),
    "rate-limited": ("提交过于频繁，请稍候几分钟后再试。", "error"),
    "not-found": ("未找到对应的反馈记录，或您无权执行该操作。", "error"),
    "storage-unavailable": ("附件存储目录暂不可用，请联系管理员检查服务器配置。", "error"),
}

_ICON_START = (
    '<svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" '
    'stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
)
_REPLY_ICON = _ICON_START + '<path d="M2 2.5h12v9H7L3 14v-2.5H2zM5 6h6M5 8.5h3"/></svg>'
_DELETE_ICON = _ICON_START + '<path d="M2 4h12M6 4V2h4v2M3.5 4l.8 10h7.4l.8-10M6.5 7v4M9.5 7v4"/></svg>'

_ATTACHMENT_PICK_ICON_SVG = (
    '<svg class="sfb-tool-icon" width="15" height="15" viewBox="0 0 16 16" fill="none" '
    'stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
    '<rect x="2" y="2.5" width="12" height="11" rx="1.8"/>'
    '<circle cx="5.8" cy="6.2" r="1.1"/>'
    '<path d="M2.5 11.5l3.2-3.2a.8.8 0 0 1 1.1 0l1.9 1.9 1.6-1.6a.8.8 0 0 1 1.1 0l2.1 2.1"/>'
    "</svg>"
)

_SCREEN_RECORD_ICON_SVG = (
    '<svg class="sfb-tool-icon" width="15" height="15" viewBox="0 0 16 16" fill="none" '
    'stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
    '<rect x="1.8" y="3.2" width="9.2" height="9.6" rx="1.6"/>'
    '<path d="M11 6.4l3.2-1.8v6.8L11 9.6"/>'
    '<circle cx="6.4" cy="8" r="1.6" fill="currentColor" stroke="none"/>'
    "</svg>"
)

_FILE_PILL_ICON_SVG = (
    '<svg class="sfb-file-icon" width="14" height="14" viewBox="0 0 16 16" fill="none" '
    'stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
    '<path d="M3.5 2h6l3 3v9a1 1 0 0 1-1 1h-8a1 1 0 0 1-1-1V3a1 1 0 0 1 1-1Z"/>'
    '<path d="M9.5 2v3h3"/>'
    "</svg>"
)


def _int(value: object, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        return default


def _format_byte_size(num_bytes: int) -> str:
    size = max(0, _int(num_bytes))
    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        return f"{max(1, round(size / 1024))} KB"
    return f"{size / (1024 * 1024):.1f} MB"


def _safe_feedback_id(raw: object) -> str:
    if isinstance(raw, bool):
        return ""
    try:
        val = int(raw)  # type: ignore[arg-type]
        return str(val) if val > 0 else ""
    except (TypeError, ValueError, OverflowError):
        return ""


def _build_filter_href(*, status: str, category: str, page: int = 1) -> str:
    params: list[str] = []
    if status != "all":
        params.append(f"status={quote(status, safe='')}")
    if category != "all":
        params.append(f"category={quote(category, safe='')}")
    if page > 1:
        params.append(f"page={page}")
    return "/dashboard/staff-feedback" + (f"?{'&amp;'.join(params)}" if params else "")


def _render_status_tabs(
    *,
    counts: Mapping[str, Any],
    active_status: str,
    active_category: str,
) -> str:
    tabs: tuple[tuple[str, str, int], ...] = (
        ("all", "全部", max(0, _int(counts.get("total")))),
        ("open", "待处理", max(0, _int(counts.get("open")))),
        ("in_progress", "处理中", max(0, _int(counts.get("in_progress")))),
        ("resolved", "已解决", max(0, _int(counts.get("resolved")))),
        ("closed", "已关闭", max(0, _int(counts.get("closed")))),
    )
    links: list[str] = []
    for key, label, cnt in tabs:
        curr = ' aria-current="page"' if active_status == key else ""
        href = _build_filter_href(status=key, category=active_category)
        links.append(
            f'<a href="{href}"{curr} data-soft-nav="1">'
            f"{escape_html(label)} "
            f'<span class="view-tab-count">{cnt}</span></a>'
        )
    return f'<nav class="view-tabs" aria-label="反馈状态筛选">{"".join(links)}</nav>'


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


STAFF_FEEDBACK_SCRIPT: Final[str] = (
    "(function(){"
    "var MAX_FILES=6,MAX_VIDEOS=2;"
    "var MAX_IMG_BYTES=10*1024*1024,MAX_VID_BYTES=50*1024*1024,MAX_DOC_BYTES=10*1024*1024,MAX_TOTAL_BYTES=80*1024*1024;"
    "var MAX_REC_SECONDS=180,MAX_REC_BYTES=48*1024*1024;"
    "var IMG_MIMES={'image/png':1,'image/jpeg':1,'image/gif':1,'image/webp':1};"
    "var VID_MIMES={'video/mp4':1,'video/webm':1,'video/quicktime':1,'video/x-matroska':1};"
    "var DOC_EXTS=/\\.(pdf|txt|log|md|csv|json)$/i;"
    "var IMG_EXTS=/\\.(png|jpe?g|gif|webp)$/i;"
    "var VID_EXTS=/\\.(mp4|webm|mov|mkv)$/i;"
    "var ROUTE_LABELS={"
    "'/dashboard/librarian':'馆员工作台',"
    "'/dashboard/announcements':'公告板',"
    "'/dashboard/admin':'服务总览',"
    "'/dashboard/flow':'分流航图',"
    "'/dashboard/admin/monitor':'服务监控',"
    "'/dashboard/admin/logs':'运行日志',"
    "'/dashboard/presets':'模板与词库',"
    "'/dashboard/admin/rag':'知识与规则',"
    "'/dashboard/eval':'评测工作台',"
    "'/dashboard/admin/models':'模型配置',"
    "'/dashboard/admin/users':'账号权限',"
    "'/dashboard/account/password':'修改密码'"
    "};"
    "var pendingEntries=[];"
    "var recState={active:false,recorder:null,stream:null,chunks:[],bytes:0,startedAt:0,timer:0,cancelled:false,mime:''};"
    "var lbDlg=null,lbImg=null,lbTrigger=null;"
    "var globalBound=false;"
    "function mk(tag,cls,txt){"
    "var el=document.createElement(tag);"
    "if(cls)el.className=cls;"
    "if(txt!==undefined&&txt!==null)el.textContent=String(txt);"
    "return el;"
    "}"
    "function clearNode(node){if(!node)return;while(node.firstChild)node.removeChild(node.firstChild);}"
    "function fmtSize(n){"
    "var b=Math.max(0,Number(n)||0);"
    "if(b<1024)return b+' B';"
    "if(b<1024*1024)return Math.max(1,Math.round(b/1024))+' KB';"
    "return (b/(1024*1024)).toFixed(1)+' MB';"
    "}"
    "function fmtClock(sec){"
    "var s=Math.max(0,Math.floor(sec));"
    "var m=Math.floor(s/60),r=s%60;"
    "return (m<10?'0':'')+m+':'+(r<10?'0':'')+r;"
    "}"
    "function revokeEntry(en){"
    "if(en&&en.url&&typeof URL!=='undefined'&&typeof URL.revokeObjectURL==='function'){"
    "try{URL.revokeObjectURL(en.url);}catch(e){}"
    "}"
    "}"
    "function clearAllEntries(){"
    "pendingEntries.forEach(revokeEntry);"
    "pendingEntries=[];"
    "}"
    "function classifyFile(file){"
    "if(!file)return {ok:false,msg:'附件无效。'};"
    "var mime=String(file.type||'').split(';')[0].trim().toLowerCase();"
    "var name=String(file.name||'');"
    "var size=typeof file.size==='number'?file.size:0;"
    "if(size<=0)return {ok:false,msg:'不能上传空文件：'+(name||'未命名')};"
    "var kind='';"
    "if(IMG_MIMES[mime]||(!mime&&IMG_EXTS.test(name))){kind='image';}"
    "else if(VID_MIMES[mime]||(!mime&&VID_EXTS.test(name))){kind='video';}"
    "else if(mime==='application/pdf'||DOC_EXTS.test(name)){kind='file';}"
    "else{return {ok:false,msg:'不支持的格式：'+(name||mime||'未知文件')};}"
    "var lim=kind==='video'?MAX_VID_BYTES:(kind==='image'?MAX_IMG_BYTES:MAX_DOC_BYTES);"
    "if(size>lim){"
    "var mb=Math.round(lim/(1024*1024));"
    "return {ok:false,msg:(name||'文件')+' 超过 '+mb+'MB 上限。'};"
    "}"
    "return {ok:true,kind:kind};"
    "}"
    "function addIncomingFiles(filesLike){"
    "var incoming=Array.prototype.slice.call(filesLike||[]);"
    "if(!incoming.length)return '';"
    "var errMsg='';"
    "var curTotal=pendingEntries.reduce(function(acc,e){return acc+(e.file.size||0);},0);"
    "var curVideos=pendingEntries.filter(function(e){return e.kind==='video';}).length;"
    "for(var i=0;i<incoming.length;i++){"
    "var f=incoming[i];"
    "var chk=classifyFile(f);"
    "if(!chk.ok){errMsg=chk.msg;continue;}"
    "if(pendingEntries.length>=MAX_FILES){errMsg='最多只能添加 '+MAX_FILES+' 个附件。';break;}"
    "if(chk.kind==='video'&&curVideos>=MAX_VIDEOS){errMsg='最多只能添加 '+MAX_VIDEOS+' 段视频。';continue;}"
    "if(curTotal+(f.size||0)>MAX_TOTAL_BYTES){errMsg='附件总大小不能超过 80MB。';continue;}"
    "var objUrl=(typeof URL!=='undefined'&&typeof URL.createObjectURL==='function')?URL.createObjectURL(f):'';"
    "pendingEntries.push({file:f,kind:chk.kind,url:objUrl});"
    "curTotal+=(f.size||0);"
    "if(chk.kind==='video')curVideos+=1;"
    "}"
    "return errMsg;"
    "}"
    "function isSafeLightboxSrc(src){"
    "var s=String(src||'').trim();"
    "if(!s||s.indexOf('..')!==-1)return false;"
    "return s.indexOf('/dashboard/staff-feedback/attachments/')===0||s.indexOf('blob:')===0;"
    "}"
    "function closeLightbox(){"
    "if(!lbDlg)return;"
    "if(typeof lbDlg.close==='function'&&lbDlg.open){lbDlg.close();}"
    "else{lbDlg.removeAttribute('open');}"
    "}"
    "function ensureLightbox(){"
    "if(lbDlg)return lbDlg;"
    "if(!document.createElement||!document.body)return null;"
    "var existing=document.getElementById('sfb-lightbox-dialog');"
    "if(existing){"
    "lbDlg=existing;"
    "lbImg=existing.querySelector('.media-lightbox-img')||existing.querySelector('img');"
    "return lbDlg;"
    "}"
    "var d=mk('dialog','media-lightbox-dialog');"
    "d.id='sfb-lightbox-dialog';"
    "d.setAttribute('aria-label','附件图片预览');"
    "var shell=mk('div','media-lightbox-shell');"
    "var closeB=mk('button','media-lightbox-close','×');"
    "closeB.type='button';closeB.setAttribute('type','button');closeB.setAttribute('aria-label','关闭预览');"
    "closeB.addEventListener('click',closeLightbox);"
    "var img=mk('img','media-lightbox-img');"
    "img.alt='反馈截图预览';img.setAttribute('alt','反馈截图预览');"
    "shell.appendChild(closeB);shell.appendChild(img);"
    "d.appendChild(shell);"
    "d.addEventListener('click',function(ev){if(ev&&ev.target===d)closeLightbox();});"
    "d.addEventListener('close',function(){"
    "if(lbImg){lbImg.removeAttribute('src');lbImg.src='';}"
    "if(lbTrigger&&typeof lbTrigger.focus==='function'&&(!document.contains||document.contains(lbTrigger))){"
    "try{lbTrigger.focus();}catch(err){}"
    "}"
    "lbTrigger=null;"
    "});"
    "document.body.appendChild(d);"
    "lbDlg=d;lbImg=img;"
    "return lbDlg;"
    "}"
    "function openLightbox(src,trigger){"
    "if(!isSafeLightboxSrc(src))return;"
    "var d=ensureLightbox();"
    "if(!d||!lbImg)return;"
    "lbTrigger=trigger||null;"
    "lbImg.src=src;lbImg.setAttribute('src',src);"
    "if(typeof d.showModal==='function'){if(!d.open)d.showModal();}else{d.setAttribute('open','');}"
    "}"
    "function stopStreamTracks(stream){"
    "if(!stream||typeof stream.getTracks!=='function')return;"
    "stream.getTracks().forEach(function(t){try{t.stop();}catch(e){}});"
    "}"
    "function pickRecorderMime(){"
    "if(typeof window.MediaRecorder==='undefined')return '';"
    "if(typeof window.MediaRecorder.isTypeSupported!=='function')return 'video/webm';"
    "var candidates=['video/webm;codecs=vp9','video/webm;codecs=vp8','video/mp4','video/webm'];"
    "for(var i=0;i<candidates.length;i++){"
    "try{if(window.MediaRecorder.isTypeSupported(candidates[i]))return candidates[i];}catch(e){}"
    "}"
    "return '';"
    "}"
    "function updateRecUi(timerEl,sizeEl){"
    "var elapsed=(Date.now()-recState.startedAt)/1000;"
    "if(timerEl)timerEl.textContent=fmtClock(elapsed);"
    "if(sizeEl)sizeEl.textContent=fmtSize(recState.bytes);"
    "}"
    "function finishRecording(cancel){"
    "if(!recState.active)return;"
    "recState.cancelled=Boolean(cancel);"
    "if(recState.timer){clearInterval(recState.timer);recState.timer=0;}"
    "var rec=recState.recorder;"
    "if(rec&&rec.state&&rec.state!=='inactive'){"
    "try{rec.stop();}catch(e){stopStreamTracks(recState.stream);recState.active=false;}"
    "}else{"
    "stopStreamTracks(recState.stream);"
    "recState.active=false;"
    "}"
    "}"
    "function bindPage(){"
    "var form=document.getElementById('sfb-submit-form');"
    "if(!form||form.getAttribute('data-sfb-bound')==='1')return;"
    "form.setAttribute('data-sfb-bound','1');"
    "var ta=document.getElementById('sfb-content-textarea');"
    "var ctxInp=form.querySelector('input[name=\"page_context\"]');"
    "var fileInp=document.getElementById('sfb-file-input');"
    "var dropzone=document.getElementById('sfb-dropzone');"
    "var recBtn=document.getElementById('sfb-record-btn');"
    "var recAudioChk=document.getElementById('sfb-record-audio');"
    "var recAudioOpt=document.getElementById('sfb-audio-opt');"
    "var recBar=document.getElementById('sfb-rec-bar');"
    "var recTimer=document.getElementById('sfb-rec-timer');"
    "var recSize=document.getElementById('sfb-rec-size');"
    "var recStop=document.getElementById('sfb-rec-stop');"
    "var recCancel=document.getElementById('sfb-rec-cancel');"
    "var prevWrap=document.getElementById('sfb-preview-wrap');"
    "var prevSummary=document.getElementById('sfb-preview-summary');"
    "var prevList=document.getElementById('sfb-preview-list');"
    "var clearBtn=document.getElementById('sfb-clear-files');"
    "var progWrap=document.getElementById('sfb-upload-progress');"
    "var progBar=document.getElementById('sfb-upload-bar');"
    "var progLbl=document.getElementById('sfb-upload-label');"
    "var errEl=document.getElementById('sfb-form-error');"
    "var submitBtn=document.getElementById('sfb-submit-btn');"
    "var origBtnText=submitBtn?submitBtn.textContent:'发送给管理员';"
    "var submitting=false;"
    "function setError(msg){if(errEl)errEl.textContent=msg||'';}"
    "function renderPreviews(){"
    "if(!prevWrap||!prevList)return;"
    "clearNode(prevList);"
    "if(!pendingEntries.length){"
    "prevWrap.hidden=true;"
    "if(prevSummary)prevSummary.textContent='';"
    "return;"
    "}"
    "prevWrap.hidden=false;"
    "var tot=pendingEntries.reduce(function(acc,e){return acc+(e.file.size||0);},0);"
    "if(prevSummary)prevSummary.textContent='待提交附件 '+pendingEntries.length+'/'+MAX_FILES+'（共 '+fmtSize(tot)+'）';"
    "pendingEntries.forEach(function(en,idx){"
    "var card=mk('div','sfb-preview-card sfb-preview-card--'+en.kind);"
    "if(en.kind==='image'&&en.url){"
    "var thumbBtn=mk('button','sfb-preview-thumb-btn');"
    "thumbBtn.type='button';thumbBtn.setAttribute('type','button');"
    "thumbBtn.setAttribute('data-full-src',en.url);"
    "var img=mk('img','sfb-preview-img');"
    "img.src=en.url;img.alt=en.file.name||'待上传截图';"
    "thumbBtn.appendChild(img);"
    "card.appendChild(thumbBtn);"
    "}else if(en.kind==='video'&&en.url){"
    "var vid=mk('video','sfb-preview-video');"
    "vid.controls=true;vid.preload='metadata';vid.playsInline=true;"
    "vid.src=en.url;"
    "card.appendChild(vid);"
    "}else{"
    "card.appendChild(mk('div','sfb-preview-doc-badge','DOC'));"
    "}"
    "var meta=mk('div','sfb-preview-meta');"
    "var nm=mk('span','sfb-preview-name',en.file.name||'附件');"
    "nm.title=en.file.name||'附件';"
    "meta.appendChild(nm);"
    "meta.appendChild(mk('span','sfb-preview-size',fmtSize(en.file.size)));"
    "var rm=mk('button','sfb-preview-remove','×');"
    "rm.type='button';rm.setAttribute('type','button');"
    "rm.setAttribute('data-remove-idx',String(idx));"
    "rm.setAttribute('aria-label','移除附件');"
    "card.appendChild(meta);card.appendChild(rm);"
    "prevList.appendChild(card);"
    "});"
    "}"
    "function handleNewFiles(filesLike){"
    "var err=addIncomingFiles(filesLike);"
    "if(fileInp){try{fileInp.value='';}catch(e){}}"
    "setError(err);"
    "if(err&&window.__dashboardFeedback)window.__dashboardFeedback.showError('附件未能全部添加',err);"
    "renderPreviews();"
    "}"
    "if(ctxInp&&!ctxInp.value.trim()&&document.referrer){"
    "try{"
    "var refU=new URL(document.referrer,window.location.href);"
    "if(refU.origin===window.location.origin&&refU.pathname!==window.location.pathname){"
    "var mapped=ROUTE_LABELS[refU.pathname];"
    "if(mapped)ctxInp.value=mapped;"
    "}"
    "}catch(e){}"
    "}"
    "var radios=form.querySelectorAll('input[name=\"category\"]');"
    "for(var ri=0;ri<radios.length;ri++){"
    "radios[ri].addEventListener('change',function(ev){"
    "var r=ev&&ev.target;"
    "var ph=r&&r.getAttribute?r.getAttribute('data-placeholder'):'';"
    "if(ta&&ph)ta.setAttribute('placeholder',ph);"
    "});"
    "}"
    "if(fileInp){"
    "fileInp.addEventListener('change',function(){"
    "if(fileInp.files&&fileInp.files.length)handleNewFiles(fileInp.files);"
    "});"
    "}"
    "if(prevList){"
    "prevList.addEventListener('click',function(ev){"
    "var rm=ev&&ev.target&&ev.target.closest?ev.target.closest('.sfb-preview-remove'):null;"
    "if(rm){"
    "var idx=parseInt(rm.getAttribute('data-remove-idx')||'-1',10);"
    "if(isFinite(idx)&&idx>=0&&idx<pendingEntries.length){"
    "revokeEntry(pendingEntries[idx]);"
    "pendingEntries.splice(idx,1);"
    "setError('');"
    "renderPreviews();"
    "}"
    "return;"
    "}"
    "var tb=ev&&ev.target&&ev.target.closest?ev.target.closest('.sfb-preview-thumb-btn'):null;"
    "if(tb)openLightbox(tb.getAttribute('data-full-src')||'',tb);"
    "});"
    "}"
    "if(clearBtn){"
    "clearBtn.addEventListener('click',function(){"
    "clearAllEntries();"
    "setError('');"
    "renderPreviews();"
    "});"
    "}"
    "if(dropzone){"
    "dropzone.addEventListener('dragover',function(ev){ev.preventDefault();dropzone.classList.add('is-dragover');});"
    "dropzone.addEventListener('dragleave',function(){dropzone.classList.remove('is-dragover');});"
    "dropzone.addEventListener('drop',function(ev){"
    "ev.preventDefault();"
    "dropzone.classList.remove('is-dragover');"
    "var dt=ev&&ev.dataTransfer;"
    "if(dt&&dt.files&&dt.files.length)handleNewFiles(dt.files);"
    "});"
    "}"
    "if(ta){"
    "ta.addEventListener('paste',function(ev){"
    "var cd=ev&&(ev.clipboardData||(ev.originalEvent&&ev.originalEvent.clipboardData));"
    "if(!cd)return;"
    "var imgs=[];"
    "var items=cd.items;"
    "if(items&&items.length){"
    "for(var i=0;i<items.length;i++){"
    "var it=items[i];"
    "if(it&&it.kind==='file'&&IMG_MIMES[String(it.type||'').toLowerCase()]&&typeof it.getAsFile==='function'){var pf=it.getAsFile();if(pf)imgs.push(pf);}"
    "}"
    "}"
    "if(!imgs.length&&cd.files&&cd.files.length){"
    "for(var j=0;j<cd.files.length;j++){if(cd.files[j]&&IMG_MIMES[String(cd.files[j].type||'').toLowerCase()])imgs.push(cd.files[j]);}"
    "}"
    "if(imgs.length){ev.preventDefault();handleNewFiles(imgs);}"
    "});"
    "}"
    "var canRecord=Boolean(navigator&&navigator.mediaDevices&&typeof navigator.mediaDevices.getDisplayMedia==='function'&&typeof window.MediaRecorder!=='undefined'&&window.isSecureContext!==false);"
    "if(!canRecord){"
    "if(recBtn){recBtn.disabled=true;recBtn.title='当前浏览器或非 HTTPS 环境不支持网页录屏，请使用系统录屏后选择视频文件上传';}"
    "if(recAudioOpt)recAudioOpt.hidden=true;"
    "}else if(recBtn){"
    "var composer=form.closest('dialog');"
    "if(composer)composer.addEventListener('close',function(){finishRecording(false);});"
    "recBtn.addEventListener('click',function(){"
    "if(recState.active)return;"
    "var vidCnt=pendingEntries.filter(function(e){return e.kind==='video';}).length;"
    "if(pendingEntries.length>=MAX_FILES){setError('附件数量已达上限（6 个），请先移除部分附件再录屏。');return;}"
    "if(vidCnt>=MAX_VIDEOS){setError('最多添加 2 段视频，请先移除已有视频再录屏。');return;}"
    "setError('');"
    "var withAudio=Boolean(recAudioChk&&recAudioChk.checked);"
    "navigator.mediaDevices.getDisplayMedia({video:{frameRate:{ideal:15,max:30}},audio:withAudio})"
    ".then(function(stream){"
    "if(composer&&(!composer.open||!composer.isConnected)){stopStreamTracks(stream);return;}"
    "var mime=pickRecorderMime();"
    "var opts=mime?{mimeType:mime,videoBitsPerSecond:1500000}:{videoBitsPerSecond:1500000};"
    "var rec;"
    "try{rec=new window.MediaRecorder(stream,opts);}catch(err){rec=new window.MediaRecorder(stream);}"
    "recState.active=true;recState.recorder=rec;recState.stream=stream;recState.chunks=[];recState.bytes=0;"
    "recState.startedAt=Date.now();recState.cancelled=false;recState.mime=rec.mimeType||mime||'video/webm';"
    "if(recBar)recBar.hidden=false;"
    "recBtn.disabled=true;"
    "updateRecUi(recTimer,recSize);"
    "recState.timer=setInterval(function(){"
    "updateRecUi(recTimer,recSize);"
    "if(((Date.now()-recState.startedAt)/1000)>=MAX_REC_SECONDS){finishRecording(false);}"
    "},500);"
    "var vTracks=(typeof stream.getVideoTracks==='function')?stream.getVideoTracks():[];"
    "if(vTracks.length&&typeof vTracks[0].addEventListener==='function'){"
    "vTracks[0].addEventListener('ended',function(){if(recState.active)finishRecording(false);});"
    "}"
    "rec.ondataavailable=function(ev){"
    "if(!ev||!ev.data||!ev.data.size)return;"
    "recState.chunks.push(ev.data);"
    "recState.bytes+=ev.data.size;"
    "updateRecUi(recTimer,recSize);"
    "if(recState.bytes>=MAX_REC_BYTES){finishRecording(false);}"
    "};"
    "rec.onerror=function(){"
    "stopStreamTracks(stream);"
    "if(recState.timer){clearInterval(recState.timer);recState.timer=0;}"
    "recState.active=false;"
    "if(recBar)recBar.hidden=true;"
    "recBtn.disabled=false;"
    "setError('屏幕录制中断，请重试或改用视频文件上传。');"
    "};"
    "rec.onstop=function(){"
    "stopStreamTracks(stream);"
    "if(recState.timer){clearInterval(recState.timer);recState.timer=0;}"
    "var wasCancelled=recState.cancelled;"
    "var chunks=recState.chunks.slice();"
    "var finalMime=String(recState.mime||'video/webm').split(';')[0].trim().toLowerCase();"
    "recState.active=false;recState.recorder=null;recState.stream=null;recState.chunks=[];recState.bytes=0;"
    "if(recBar)recBar.hidden=true;"
    "recBtn.disabled=false;"
    "if(wasCancelled||!chunks.length)return;"
    "var ext=finalMime==='video/mp4'?'mp4':'webm';"
    "var now=new Date();"
    "var pad=function(n){return n<10?'0'+n:String(n);};"
    "var fname='screen-bug-'+now.getFullYear()+pad(now.getMonth()+1)+pad(now.getDate())+'-'+pad(now.getHours())+pad(now.getMinutes())+pad(now.getSeconds())+'.'+ext;"
    "var blob=new window.Blob(chunks,{type:finalMime});"
    "var fileObj=typeof window.File==='function'?new window.File([blob],fname,{type:finalMime}):blob;"
    "if(!fileObj.name)fileObj.name=fname;"
    "handleNewFiles([fileObj]);"
    "};"
    "rec.start(1000);"
    "}).catch(function(err){"
    "if(err&&(err.name==='NotAllowedError'||err.name==='AbortError'))return;"
    "setError('无法启动屏幕录制，请检查浏览器权限或改用视频文件上传。');"
    "});"
    "});"
    "}"
    "if(recStop){recStop.addEventListener('click',function(){finishRecording(false);});}"
    "if(recCancel){recCancel.addEventListener('click',function(){finishRecording(true);});}"
    "form.addEventListener('submit',function(ev){"
    "if(ev&&typeof ev.preventDefault==='function')ev.preventDefault();"
    "if(submitting)return;"
    "if(recState.active){setError('请先停止屏幕录制后再提交反馈。');return;}"
    "var titleInp=form.querySelector('input[name=\"title\"]');"
    "var titleVal=String((titleInp&&titleInp.value)||'').trim();"
    "var contentVal=String((ta&&ta.value)||'').trim();"
    "if(!titleVal||!contentVal){"
    "setError('请填写反馈标题与详细说明。');"
    "return;"
    "}"
    "setError('');"
    "if(typeof window.XMLHttpRequest!=='function'||typeof window.FormData!=='function'){form.submit();return;}"
    "submitting=true;"
    "if(submitBtn){submitBtn.disabled=true;submitBtn.textContent='正在发送…';}"
    "if(progWrap){progWrap.hidden=false;}"
    "if(progBar){progBar.style.width='0%';}"
    "if(progLbl){progLbl.textContent=pendingEntries.length?'正在上传附件 (0%)…':'正在提交反馈…';}"
    "if(window.__dashboardFeedback){window.__dashboardFeedback.showLoading('正在发送反馈','正在提交反馈内容与附件给管理员，请稍候…');}"
    "var fd=new window.FormData();"
    "var catChecked=form.querySelector('input[name=\"category\"]:checked');"
    "fd.append('category',(catChecked&&catChecked.value)||'bug');"
    "fd.append('title',titleVal);"
    "fd.append('page_context',String((ctxInp&&ctxInp.value)||'').trim());"
    "fd.append('content',contentVal);"
    "pendingEntries.forEach(function(en,idx){"
    "fd.append('attachments',en.file,en.file.name||('attachment-'+(idx+1)));"
    "});"
    "var xhr=new window.XMLHttpRequest();"
    "xhr.open('POST',form.getAttribute('action')||'/dashboard/staff-feedback/submit',true);"
    "xhr.setRequestHeader('Accept','application/json');"
    "xhr.setRequestHeader('X-Requested-With','fetch');"
    "if(xhr.upload){"
    "xhr.upload.onprogress=function(pe){"
    "if(!pe||!pe.lengthComputable)return;"
    "var pct=Math.max(0,Math.min(100,Math.round((pe.loaded/pe.total)*100)));"
    "if(progBar)progBar.style.width=pct+'%';"
    "if(progLbl)progLbl.textContent='正在上传附件 '+pct+'% ('+fmtSize(pe.loaded)+' / '+fmtSize(pe.total)+')';"
    "};"
    "}"
    "function resetSubmitUi(){"
    "submitting=false;"
    "if(submitBtn){submitBtn.disabled=false;submitBtn.textContent=origBtnText;}"
    "if(progWrap)progWrap.hidden=true;"
    "}"
    "xhr.onload=function(){"
    "var data=null;"
    "try{data=JSON.parse(xhr.responseText||'{}');}catch(e){data=null;}"
    "if(xhr.status>=200&&xhr.status<300&&data&&data.ok){"
    "clearAllEntries();"
    "var dest=String(data.redirect_url||'/dashboard/staff-feedback?result=created');"
    "window.location.assign(dest);"
    "return;"
    "}"
    "resetSubmitUi();"
    "var msg=(data&&data.message)||(xhr.status===413?'上传内容超过服务器大小限制。':'提交失败，请检查内容后重试。');"
    "setError(msg);"
    "if(window.__dashboardFeedback)window.__dashboardFeedback.showError('提交反馈失败',msg);"
    "};"
    "xhr.onerror=function(){"
    "resetSubmitUi();"
    "var msg='网络异常，提交失败，请稍后重试。';"
    "setError(msg);"
    "if(window.__dashboardFeedback)window.__dashboardFeedback.showError('提交反馈失败',msg);"
    "};"
    "xhr.send(fd);"
    "});"
    "renderPreviews();"
    "}"
    "function bindGlobalHandlers(){"
    "if(globalBound)return;"
    "globalBound=true;"
    "if(document.addEventListener){"
    "document.addEventListener('click',function(ev){"
    "var btn=ev&&ev.target&&ev.target.closest?ev.target.closest('.sfb-img-thumb[data-full-src]'):null;"
    "if(!btn)return;"
    "ev.preventDefault();"
    "openLightbox(btn.getAttribute('data-full-src')||'',btn);"
    "});"
    "}"
    "if(window.addEventListener){"
    "window.addEventListener('dashboard:content-swapped',function(){"
    "finishRecording(true);"
    "clearAllEntries();"
    "bindPage();"
    "});"
    "window.addEventListener('pagehide',function(){"
    "finishRecording(true);"
    "clearAllEntries();"
    "});"
    "}"
    "}"
    "bindGlobalHandlers();"
    "bindPage();"
    "})();"
)

STAFF_FEEDBACK_SCRIPT_SHA256: Final[str] = base64.b64encode(
    hashlib.sha256(STAFF_FEEDBACK_SCRIPT.encode("utf-8")).digest()
).decode("ascii")
