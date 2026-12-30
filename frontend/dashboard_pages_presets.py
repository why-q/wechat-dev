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
from support_backend.preset_workflow import (
    MAX_REVISION_NOTE_CHARS,
    compute_preset_diff,
)
from support_backend.shared import escape_html
from .dashboard_controls import render_notice_html
from .dashboard_pages_login import (
    _PRESET_EMPTY_NOTES,
    _VALID_PRESET_TABS,
    _normalize_str_list,
    _safe_draft_id,
)

def _normalize_active_preset(item: Any) -> dict[str, Any]:
    if isinstance(item, Mapping):
        preset_id = str(item.get("preset_id") or item.get("id") or "").strip()
        title = str(item.get("title") or "").strip()
        aliases = _normalize_str_list(item.get("aliases"))
        applicability = str(item.get("applicability") or "").strip()
        body = str(item.get("body") or "").strip()
        is_dynamic = bool(item.get("is_dynamic", False))
    else:
        preset_id = str(getattr(item, "preset_id", "") or "").strip()
        title = str(getattr(item, "title", "") or "").strip()
        aliases = _normalize_str_list(getattr(item, "aliases", ()))
        applicability = str(getattr(item, "applicability", "") or "").strip()
        body = str(getattr(item, "body", "") or "").strip()
        is_dynamic = bool(getattr(item, "is_dynamic", False))
    return {
        "preset_id": preset_id,
        "title": title,
        "aliases": aliases,
        "applicability": applicability,
        "body": body,
        "is_dynamic": is_dynamic,
    }
def _render_alias_tags(aliases: Sequence[str]) -> str:
    if not aliases:
        return '<span class="panel-note">无触发别名</span>'
    tags = "".join(f'<span class="badge muted">{escape_html(alias)}</span>' for alias in aliases)
    return f'<div class="preset-aliases">{tags}</div>'
def _render_ai_review_badge(status: str) -> str:
    clean = str(status or "").strip().lower()
    if clean == "passed":
        return '<span class="badge good">AI 通过</span>'
    if clean in ("rejected", "failed"):
        return '<span class="badge urgent">AI 驳回</span>'
    return '<span class="badge muted">待 AI 终审</span>'
def _render_audit_box(ai_status: str, reasons: Sequence[str], suggestion: str) -> str:
    clean_reasons = [str(r).strip() for r in reasons if str(r).strip()]
    clean_suggestion = str(suggestion or "").strip()
    if not clean_reasons and not clean_suggestion:
        return ""
    is_passed = str(ai_status or "").strip().lower() == "passed"
    box_class = "audit-box audit-box--passed" if is_passed else "audit-box audit-box--rejected"
    heading = "AI 终审结果：通过" if is_passed else "AI 终审驳回详情"
    reasons_html = ""
    if clean_reasons:
        items = "".join(f"<li>{escape_html(reason)}</li>" for reason in clean_reasons)
        reasons_html = f'<ul class="audit-reasons">{items}</ul>'
    suggestion_html = (
        f'<p class="audit-suggestion"><strong>修改建议：</strong>{escape_html(clean_suggestion)}</p>'
        if clean_suggestion
        else ""
    )
    return (
        f'<div class="{box_class}" role="status">'
        f'<p class="audit-box-title">{escape_html(heading)}</p>'
        f"{reasons_html}"
        f"{suggestion_html}"
        "</div>"
    )
def _render_merge_diff_box(old_preset: Mapping[str, Any], new_body: str) -> str:
    old_body = str(old_preset.get("body") or "")
    entries = compute_preset_diff(old_body, new_body)
    lines: list[str] = []
    for entry in entries:
        kind = entry.get("kind", "same")
        text = entry.get("text", "")
        if kind == "add":
            lines.append(f'<div class="diff-line diff-line--add">+ {escape_html(text)}</div>')
        elif kind == "del":
            lines.append(f'<div class="diff-line diff-line--del">- {escape_html(text)}</div>')
        else:
            lines.append(f'<div class="diff-line diff-line--same">  {escape_html(text)}</div>')
    target_title = str(old_preset.get("title") or "")
    target_id = str(old_preset.get("preset_id") or "")
    header = (
        f'<div class="diff-box-head">合并对比（基准：{escape_html(target_title)} '
        f"<code>{escape_html(target_id)}</code>）</div>"
    )
    return (
        '<div class="diff-box" aria-label="合并前后正文对比">'
        f"{header}"
        f'<div class="diff-lines">{"".join(lines)}</div>'
        "</div>"
    )
def _render_active_presets_panel(active_presets: Sequence[Mapping[str, Any]]) -> str:
    header = (
        '<div class="panel-head">'
        '<h2 id="active-presets-title">当前生效常用模板</h2>'
        f'<span class="period-chip">{len(active_presets)} 条</span>'
        "</div>"
    )
    if not active_presets:
        return (
            '<section class="panel panel--span-12" aria-labelledby="active-presets-title">'
            f"{header}"
            '<p class="panel-note">当前暂无生效的常用模板。</p>'
            "</section>"
        )

    rows: list[str] = []
    for preset in active_presets:
        preset_id = str(preset["preset_id"])
        title = str(preset["title"] or preset_id or "未命名模板")
        source_badge = (
            '<span class="badge good">在线新增</span>'
            if preset["is_dynamic"]
            else '<span class="badge muted">系统预置</span>'
        )
        aliases_html = _render_alias_tags(preset["aliases"])
        applicability = str(preset["applicability"] or "")
        app_html = (
            f'<p class="preset-applicability"><strong>适用条件：</strong>{escape_html(applicability)}</p>'
            if applicability
            else ""
        )
        body = str(preset["body"] or "")
        title_html = escape_html(title)
        id_html = f"<code>{escape_html(preset_id)}</code>" if preset_id else ""
        rows.append(compact_item(
            f"<strong>{title_html}</strong> {id_html} {source_badge}",
            '<div class="draft-card">'
            f'<div class="draft-card-title-group"><h3>{title_html}</h3>{id_html}{source_badge}</div>'
            f"{aliases_html}{app_html}"
            f'<pre class="preset-body-pre">{escape_html(body)}</pre>'
            "</div>",
        ))
    return (
        '<section class="panel panel--span-12" aria-labelledby="active-presets-title">'
        f'{header}{"".join(rows)}'
        "</section>"
    )
def render_presets_review_page(
    drafts: Sequence[Mapping[str, Any]],
    active_presets: Sequence[Any],
    *,
    active_tab: str = "draft",
    can_review: bool = False,
    notice: str = "",
    notice_kind: str = "info",
    notice_title: str = "",
    notice_details: Sequence[str] = (),
    status_counts: Mapping[str, int] | None = None,
    learned_candidate_count: int | None = None,
    templates_total_count: int | None = None,
    active_override_html: str = "",
    learned_html: str = "",
) -> str:
    """Render pure HTML fragment for `1.` preset drafts, AI dual-review, merge diffs, live templates, and learned lexicon."""
    tab = active_tab if active_tab in _VALID_PRESET_TABS else "draft"
    normalized_active = [_normalize_active_preset(item) for item in active_presets]
    active_by_id = {p["preset_id"]: p for p in normalized_active if p["preset_id"]}

    draft_items = [d for d in drafts if isinstance(d, Mapping)]
    if status_counts is not None:
        counts = {
            "draft": max(0, int(status_counts.get("draft", 0))),
            "published": max(0, int(status_counts.get("published", 0))),
            "rejected": max(0, int(status_counts.get("rejected", 0))),
            "active": len(normalized_active),
        }
    else:
        counts = {
            "draft": sum(1 for d in draft_items if str(d.get("status") or "").strip() == "draft"),
            "published": sum(1 for d in draft_items if str(d.get("status") or "").strip() == "published"),
            "rejected": sum(1 for d in draft_items if str(d.get("status") or "").strip() == "rejected"),
            "active": len(normalized_active),
        }

    if learned_candidate_count is not None:
        tabs: tuple[tuple[str, str, str, int], ...] = (
            (
                "active",
                "/dashboard/presets?tab=active",
                "生效模板与词库",
                max(0, int(templates_total_count)) if templates_total_count is not None else counts["active"],
            ),
            ("learned", "/dashboard/presets?tab=learned", "待审词条", max(0, int(learned_candidate_count))),
            ("draft", "/dashboard/presets?tab=draft", "待审核草稿", counts["draft"]),
            ("published", "/dashboard/presets?tab=published", "已发布", counts["published"]),
            ("rejected", "/dashboard/presets?tab=rejected", "已驳回", counts["rejected"]),
        )
    else:
        tabs = (
            ("draft", "/dashboard/presets?tab=draft", "待审核草稿", counts["draft"]),
            ("published", "/dashboard/presets?tab=published", "已发布", counts["published"]),
            ("rejected", "/dashboard/presets?tab=rejected", "已驳回", counts["rejected"]),
            ("active", "/dashboard/presets?tab=active", "当前生效常用模板", counts["active"]),
        )
    tab_links: list[str] = []
    for key, href, label, count in tabs:
        current = ' aria-current="page"' if tab == key else ""
        tab_links.append(
            f'<a href="{href}"{current}>{escape_html(label)} <span class="view-tab-count">{count}</span></a>'
        )
    tabs_html = f'<nav class="view-tabs" aria-label="模板与词库视图">{"".join(tab_links)}</nav>'
    notice_html = render_notice_html(
        notice,
        notice_kind,
        title=notice_title,
        details=notice_details,
    )

    if tab == "active":
        if active_override_html:
            return f"{tabs_html}{active_override_html}"
        content_html = _render_active_presets_panel(normalized_active)
        return f'{tabs_html}{notice_html}<div class="dashboard-grid">{content_html}</div>'

    if tab == "learned":
        return f"{tabs_html}{learned_html}"

    filtered = [d for d in draft_items if str(d.get("status") or "").strip() == tab]
    if not filtered:
        empty_note = _PRESET_EMPTY_NOTES.get(tab, "暂无记录。")
        empty_panel = (
            '<section class="panel panel--span-12">'
            f'<p class="panel-note">{escape_html(empty_note)}</p>'
            "</section>"
        )
        return f'{tabs_html}{notice_html}<div class="dashboard-grid">{empty_panel}</div>'

    rows: list[str] = []
    for index, draft in enumerate(filtered):
        draft_id_raw = draft.get("draft_id", "")
        safe_did = escape_html(_safe_draft_id(draft_id_raw))
        title = str(draft.get("title") or "").strip()
        mode = str(draft.get("mode") or "create").strip().lower()
        target_preset_id = str(draft.get("target_preset_id") or "").strip()
        preset_id = str(draft.get("preset_id") or "").strip()
        aliases = _normalize_str_list(draft.get("aliases"))
        applicability = str(draft.get("applicability") or "").strip()
        body = str(draft.get("body") or "")
        revision_note = str(draft.get("revision_note") or "").strip()
        created_by = str(draft.get("created_by") or "").strip() or "未知"
        created_at = str(draft.get("created_at_utc") or "").strip()
        reviewed_by = str(draft.get("reviewed_by") or "").strip()
        published_at = str(draft.get("published_at_utc") or "").strip()
        source_question = str(draft.get("source_question") or "").strip()
        staff_reply = str(draft.get("staff_reply") or "").strip()
        ai_note = str(draft.get("ai_generation_note") or "").strip()
        ai_status = str(draft.get("ai_review_status") or "pending").strip().lower()
        ai_reasons = _normalize_str_list(draft.get("ai_review_reasons"))
        ai_suggestion = str(draft.get("ai_review_suggestion") or "").strip()

        mode_badge = (
            '<span class="badge ochre">并入已有模板</span>'
            if mode == "merge"
            else '<span class="badge good">新建模板</span>'
        )
        ai_badge = _render_ai_review_badge(ai_status)

        source_parts: list[str] = []
        if source_question:
            source_parts.append(
                f'<div class="queue-thread"><strong>原读者提问：</strong>{escape_html(source_question)}</div>'
            )
        if staff_reply:
            source_parts.append(
                f'<div class="queue-thread"><strong>馆员原答复：</strong>{escape_html(staff_reply)}</div>'
            )
        if ai_note:
            source_parts.append(
                f'<div class="queue-thread"><strong>AI 生成说明：</strong>{escape_html(ai_note)}</div>'
            )
        source_body = "".join(source_parts) or '<p class="panel-note">无来源对话记录。</p>'

        audit_html = _render_audit_box(ai_status, ai_reasons, ai_suggestion)

        diff_html = ""
        if mode == "merge" and target_preset_id and target_preset_id in active_by_id:
            diff_html = _render_merge_diff_box(active_by_id[target_preset_id], body)

        edit_html = ""
        if tab == "draft":
            sel_create = " selected" if mode != "merge" else ""
            sel_merge = " selected" if mode == "merge" else ""
            target_options = ['<option value="">（新建模式无需选择）</option>']
            seen_targets: set[str] = set()
            for ap in normalized_active:
                ap_id = str(ap["preset_id"])
                ap_title = str(ap["title"] or ap_id)
                if not ap_id:
                    continue
                seen_targets.add(ap_id)
                selected_attr = " selected" if ap_id == target_preset_id else ""
                target_options.append(
                    f'<option value="{escape_html(ap_id)}"{selected_attr}>{escape_html(ap_title)} ({escape_html(ap_id)})</option>'
                )
            if target_preset_id and target_preset_id not in seen_targets:
                target_options.append(
                    f'<option value="{escape_html(target_preset_id)}" selected>{escape_html(target_preset_id)}（未在当前生效列表）</option>'
                )

            review_buttons = ""
            if can_review:
                review_buttons = (
                    '<button class="button" type="submit" '
                    'data-pending-immediate="1" '
                    'data-pending-title="正在进行 AI 终审并发布" '
                    'data-pending-desc="正在调用 AI 审核模型校验隐私安全、通用性与分类重合，通常需要数秒至数十秒，请耐心等待，期间请勿重复提交或关闭页面。" '
                    'name="intent" value="publish">AI 终审并发布生效</button>'
                    '<button class="button button--danger-quiet" type="submit" '
                    'data-pending-title="正在驳回模板草稿" '
                    'formnovalidate name="intent" value="reject">驳回草稿</button>'
                )

            aliases_text = "\n".join(aliases)
            draft_version = escape_html(str(draft.get("updated_at_epoch", "")))
            form_html = (
                f'<form class="draft-edit-form" method="post" action="/dashboard/presets/drafts/{safe_did}/save">'
                f'<input type="hidden" name="expected_updated_at_epoch" value="{draft_version}">'
                '<div class="draft-form-grid">'
                "<label>发布模式"
                '<select class="form-control" name="mode">'
                f'<option value="create"{sel_create}>新建模板</option>'
                f'<option value="merge"{sel_merge}>并入已有模板</option>'
                "</select>"
                "</label>"
                "<label>并入目标模板"
                '<select class="form-control" name="target_preset_id">'
                f'{"".join(target_options)}'
                "</select>"
                "</label>"
                "<label>模板编号"
                f'<input class="form-control" name="preset_id" value="{escape_html(preset_id)}" maxlength="64" required>'
                "</label>"
                "<label>模板标题"
                f'<input class="form-control" name="title" value="{escape_html(title)}" maxlength="120" required>'
                "</label>"
                "</div>"
                "<label>触发别名（每行一条）"
                f'<textarea class="form-control" name="aliases" rows="3">{escape_html(aliases_text)}</textarea>'
                "</label>"
                "<label>适用条件"
                f'<textarea class="form-control" name="applicability" rows="2">{escape_html(applicability)}</textarea>'
                "</label>"
                "<label>回复正文"
                f'<textarea class="form-control" name="body" rows="6">{escape_html(body)}</textarea>'
                "</label>"
                "<label>修改补充说明（选填，随 AI 终审一并提交，不对外发布）"
                f'<textarea class="form-control" name="revision_note" rows="2" maxlength="{MAX_REVISION_NOTE_CHARS}" '
                'placeholder="如：新学期开馆时间调整、旧规则已废止或勘误原因，便于 AI 核对前后模板事实变更">'
                f"{escape_html(revision_note)}</textarea>"
                "</label>"
                '<div class="draft-form-actions">'
                '<button class="button button--quiet" type="submit" '
                'data-pending-title="正在保存模板草稿" name="intent" value="save">保存修改</button>'
                f"{review_buttons}"
                "</div>"
                "</form>"
            )
            edit_html = action_dialog(
                f"preset-draft-edit-{index}",
                "编辑草稿",
                form_html,
                title=f"编辑草稿 · {title or '未命名草稿'}",
            )

        meta_bits = [f"模板编号：<code>{escape_html(preset_id)}</code>"]
        if mode == "merge" and target_preset_id:
            meta_bits.append(f"并入目标：<code>{escape_html(target_preset_id)}</code>")
        if reviewed_by:
            meta_bits.append(f"审核人：{escape_html(reviewed_by)}")
        if published_at:
            meta_bits.append(f"发布时间：{escape_html(published_at)}")
        revision_note_html = (
            f'<p class="preset-revision-note"><strong>修改补充说明：</strong>{escape_html(revision_note)}</p>'
            if revision_note
            else ""
        )
        display_title = escape_html(title or "未命名草稿")
        id_html = f'<span class="draft-id">#{escape_html(draft_id_raw)}</span>'
        badges = f"{mode_badge} {ai_badge}"
        rows.append(compact_item(
            f"<strong>{display_title}</strong> {id_html} {badges}",
            '<div class="draft-card">'
            '<div class="draft-card-head"><div class="draft-card-title-group">'
            f"{id_html}<h3>{display_title}</h3>{badges}"
            "</div>"
            f'<span class="queue-time">提交人：{escape_html(created_by)}'
            f'{f" · {escape_html(created_at)}" if created_at else ""}</span>'
            "</div>"
            f"{f'<div>{edit_html}</div>' if edit_html else ''}"
            f"{source_body}{audit_html}{diff_html}"
            '<div class="draft-readonly">'
            f'<p class="panel-note">{" · ".join(meta_bits)}</p>'
            f"{_render_alias_tags(aliases)}"
            f'<p class="preset-applicability"><strong>适用条件：</strong>{escape_html(applicability)}</p>'
            f"{revision_note_html}"
            f'<pre class="preset-body-pre">{escape_html(body)}</pre>'
            "</div></div>",
            key=f"preset-draft-{safe_did}" if safe_did else "",
        ))

    return (
        f'{tabs_html}{notice_html}<div class="dashboard-grid">'
        f'<section class="panel panel--span-12">{"".join(rows)}</section>'
        "</div>"
    )
