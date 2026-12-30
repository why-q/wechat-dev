from __future__ import annotations

from urllib.parse import quote
from .dashboard_controls import action_dialog
from support_backend.templates import template_body_byte_limit
from support_backend.dashboard_rag_inventory import (
    _esc,
)
from .dashboard_rag_view_helpers import (
    _ICONS,
    _menu_trigger,
    _render_create_action,
    _render_previews,
    _render_rag_row,
    _render_source_link_icon,
)

def _append_rag_tier2_section(*, inventory, sections, tab, tier2_filtered):
    if tab in {"all", "tier2"}:
        rows: list[str] = []
        dynamic_tier2_count = sum(1 for doc in tier2_filtered if doc.is_dynamic)
        for doc in tier2_filtered:
            link_icon = _render_source_link_icon(doc.source_url)
            missing_url_note = "" if link_icon else '<span class="rag-inline-meta">未配置原文链接</span>'
            idx_badge = "已建索引" if doc.indexed else "待建索引"
            dyn_pill = '<span class="rag-dynamic-pill">动态入库</span>' if doc.is_dynamic else ""
            err_badge = f'<span class="badge urgent">{_esc(doc.parse_error)}</span>' if doc.parse_error else ""
            writable = doc.is_dynamic or inventory.corpus_seeded
            dyn_check = (
                f'<input class="rag-batch-check" type="checkbox" form="rag-tier2-batch-form" '
                f'name="filename" value="{_esc(doc.file_name)}" aria-label="选择 {_esc(doc.title)}">'
                if doc.is_dynamic
                else ""
            )
            edit_href = f'/dashboard/admin/rag/corpus/edit?filename={quote(doc.file_name, safe="")}&tab={_esc(tab)}'
            move_btn = (
                '<details class="rag-promote-menu">'
                f'{_menu_trigger("转背景资料")}'
                '<form class="rag-promote-popover" method="post" action="/dashboard/admin/rag/corpus/move">'
                f'<input type="hidden" name="filename" value="{_esc(doc.file_name)}">'
                f'<input type="hidden" name="tab" value="{_esc(tab)}">'
                '<button class="rag-promote-option" type="submit" name="target" value="background" '
                'data-pending-immediate="1" data-pending-title="正在转移至背景资料并重建向量索引" '
                'data-pending-desc="正在将所选 0.* 文档转移至 9. 背景参考资料并重建线上向量索引，请耐心等待…">'
                "<span>→ 9. 背景参考资料</span><small>移出向量库并自动重建索引</small>"
                "</button>"
                "</form>"
                "</details>"
                if writable
                else ""
            )
            edit_btn = f'<a class="button button--quiet" href="{edit_href}" data-rag-edit aria-haspopup="dialog" aria-label="编辑" title="编辑">{_ICONS["编辑"]}</a>' if writable else ""
            dyn_delete = (
                '<details class="rag-delete-confirm">'
                f'{_menu_trigger("移除")}'
                '<form method="post" action="/dashboard/admin/rag/dynamic/delete" '
                'data-pending-immediate="1" data-pending-title="正在移除文档并重建向量索引" '
                'data-pending-desc="正在删除所选 0.* 文档并重新构建线上向量索引，请耐心等待…">'
                f'<input type="hidden" name="filename" value="{_esc(doc.file_name)}">'
                f'<input type="hidden" name="tab" value="{_esc(tab)}">'
                '<button class="button button--danger button--xs" type="submit">确认移除并重建索引</button>'
                "</form>"
                "</details>"
                if writable
                else ""
            )
            tags = (
                '<span class="rag-tier-tag rag-tier-tag--tier2">0. 向量库</span>'
                f"{dyn_pill}"
                f"{err_badge}"
            )
            previews = _render_previews(
                f"tier2-{len(rows)}", doc.title,
                doc.raw_markdown, edit_href if writable else "",
                chunks=doc.chunks,
            )
            row_body = (
                '<div class="rag-doc-head">'
                '<div class="rag-doc-title-group">'
                f'<h3 class="rag-doc-title">{_esc(doc.title)}</h3>'
                f'<code class="rag-file-code" title="{_esc(doc.file_name)}">{_esc(doc.file_name)}</code>'
                + (f'<span class="rag-inline-meta">更新 {_esc(doc.updated_at)}</span>' if doc.updated_at else "")
                + f"{missing_url_note}"
                + f'<span class="rag-tab-count">{_esc(idx_badge)} · {len(doc.chunks)} 块 · {doc.char_count:,} 字</span>'
                + "</div>"
                '<div class="rag-row-actions">'
                f"{link_icon}"
                f"{previews}"
                f"{move_btn}"
                f"{edit_btn}"
                f"{dyn_delete}"
                "</div>"
                "</div>"
            )
            rows.append(_render_rag_row(doc.title, doc.file_name, row_body, tags, checkbox=dyn_check))
        tier2_batch_bar = (
            '<div class="rag-batch-bar">'
            '<label class="rag-check-label">'
            '<input type="checkbox" class="rag-batch-select-all" id="rag-tier2-select-all">'
            f"<span>全选可操作 {dynamic_tier2_count} 篇</span>"
            "</label>"
            '<div class="rag-batch-actions">'
            '<details id="rag-tier2-move-batch-details" class="rag-promote-menu rag-batch-details">'
            '<summary>批量转背景资料<span class="rag-batch-selected-count"></span> ▾</summary>'
            '<div class="rag-promote-popover">'
            '<button id="rag-tier2-move-batch-submit" class="rag-promote-option rag-batch-action-btn" '
            'type="submit" form="rag-tier2-batch-form" formaction="/dashboard/admin/rag/corpus/move-batch" '
            'name="target" value="background" '
            'data-pending-immediate="1" data-pending-title="正在批量转移至背景资料并重建索引" '
            'data-pending-desc="正在将所选 0.* 文档转移至 9. 背景参考资料并合并重建线上向量索引，请耐心等待…">'
            "<span>→ 9. 背景参考资料</span><small>批量移出向量库并合并重建索引</small>"
            "</button>"
            "</div>"
            "</details>"
            '<details id="rag-tier2-batch-details" class="rag-delete-confirm rag-batch-details">'
            '<summary>批量移除<span class="rag-batch-selected-count"></span></summary>'
            '<form id="rag-tier2-batch-form" method="post" action="/dashboard/admin/rag/dynamic/delete-batch" '
            'data-pending-immediate="1" data-pending-title="正在批量移除文档并重建索引" '
            'data-pending-desc="正在移除所选 0.* 文档并重建线上向量索引，请耐心等待…">'
            f'<input type="hidden" name="tab" value="{_esc(tab)}">'
            '<button id="rag-tier2-batch-submit" class="button button--danger button--xs rag-batch-action-btn" type="submit">确认批量移除并重建索引</button>'
            "</form>"
            "</details>"
            "</div>"
            "</div>"
            if dynamic_tier2_count > 0
            else ""
        )
        body_html = (
            f'{tier2_batch_bar}<div class="rag-doc-list">{"".join(rows)}</div>'
            if rows
            else '<p class="rag-empty">没有匹配的 0. 向量检索文档。</p>'
        )
        sections.append(
            '<section class="panel panel--span-12" aria-labelledby="rag-tier2-title" data-rag-batch-scope="tier2">'
            '<div class="panel-head">'
            "<div>"
            '<h2 id="rag-tier2-title">0. 向量检索文档</h2>'
            "</div>"
            '<div class="rag-panel-actions">'
            + _render_create_action("tier2", "新建 0. 文档", f"/dashboard/admin/rag/corpus/edit?mode=create&prefix=0&tab={tab}")
            + f"</div></div>{body_html}</section>"
        )

def _append_rag_preset_section(*, inventory, presets_filtered, sections, tab):
    if tab in {"all", "presets"}:
        rows = []
        for card in presets_filtered:
            source_label = "动态热更" if card.source_kind == "dynamic" else "内置静态"
            err_badge = f'<span class="badge urgent">{_esc(card.parse_error)}</span>' if card.parse_error else ""
            edit_href = (
                f'/dashboard/admin/rag/presets/edit?preset_id={quote(card.preset_id, safe="")}&tab={_esc(tab)}'
            )
            edit_btn = "" if card.parse_error else f'<a class="button button--quiet" href="{edit_href}" data-rag-edit aria-haspopup="dialog" aria-label="编辑" title="编辑">{_ICONS["编辑"]}</a>'
            deletable = (card.source_kind == "dynamic" or inventory.presets_seeded) and not card.parse_error
            preset_delete = (
                '<details class="rag-delete-confirm">'
                f'{_menu_trigger("移除")}'
                '<form method="post" action="/dashboard/admin/rag/presets/delete" '
                'data-pending-immediate="1" data-pending-title="正在移除固定答案卡片" '
                'data-pending-desc="正在删除所选 1.* 卡片并热重载预设目录，请稍候…">'
                f'<input type="hidden" name="preset_id" value="{_esc(card.preset_id)}">'
                f'<input type="hidden" name="tab" value="{_esc(tab)}">'
                '<button class="button button--danger button--xs" type="submit">确认移除并热重载</button>'
                "</form>"
                "</details>"
                if deletable
                else ""
            )
            alias_chips = "".join(
                f'<span class="rag-alias-chip">{_esc(alias)}</span>' for alias in card.aliases
            )
            tags = (
                '<span class="rag-tier-tag rag-tier-tag--preset">1. 固定卡片</span>'
                f"{err_badge}"
            )
            previews = _render_previews(
                f"presets-{len(rows)}", card.title,
                card.raw_markdown, "" if card.parse_error else edit_href,
                meta=f"只读预览 · {source_label} · {len(card.raw_markdown.encode('utf-8')):,} 字节",
            )
            row_body = (
                '<div class="rag-doc-head">'
                '<div class="rag-doc-title-group">'
                f'<h3 class="rag-doc-title">{_esc(card.title)}</h3>'
                f'<code class="rag-file-code" title="{_esc(card.preset_id)}">{_esc(card.preset_id)}</code>'
                f'<code class="rag-file-code" title="{_esc(card.file_name)}">{_esc(card.file_name)}</code>'
                + f'<span class="rag-tab-count">{_esc(source_label)} · {len(card.aliases)} 个别名 · {card.char_count:,} 字</span>'
                "</div>"
                '<div class="rag-row-actions">'
                f"{previews}"
                f"{edit_btn}"
                f"{preset_delete}"
                "</div>"
                "</div>"
                + (f'<div class="rag-alias-row" aria-label="触发别名">{alias_chips}</div>' if alias_chips else "")
            )
            rows.append(_render_rag_row(card.title, card.preset_id, row_body, tags))
        body_html = f'<div class="rag-doc-list">{"".join(rows)}</div>' if rows else '<p class="rag-empty">没有匹配的 1. 固定答案卡片。</p>'
        sections.append(
            '<section class="panel panel--span-12" aria-labelledby="rag-presets-title">'
            '<div class="panel-head">'
            "<div>"
            '<h2 id="rag-presets-title">1. 标准答案卡片</h2>'
            "</div>"
            '<div class="rag-panel-actions">'
            + _render_create_action("presets", "新建 1. 卡片", f"/dashboard/admin/rag/presets/edit?mode=create&tab={tab}")
            + f"</div></div>{body_html}</section>"
        )

def _append_rag_template_section(*, sections, tab, templates_filtered):
    if tab in {"all", "templates"}:
        rows = []
        for doc in templates_filtered:
            kind_tag = (
                '<span class="rag-tier-tag rag-tier-tag--preset">自定义模板（仅供参考）</span>'
                if doc.is_custom
                else '<span class="rag-tier-tag rag-tier-tag--template">系统必选槽位</span>'
            )
            mod_badge = (
                '<span class="badge ochre">已修改</span>'
                if (not doc.is_custom and doc.is_modified_from_default)
                else ""
            )
            disabled_badge = '<span class="badge muted">已停用</span>' if not doc.enabled else ""
            body_bytes = len(doc.body.encode("utf-8"))
            edit_href = (
                f'/dashboard/admin/rag/templates/edit?template_id={quote(doc.template_id, safe="")}&tab={_esc(tab)}'
            )
            edit_btn = f'<a class="button button--quiet" href="{edit_href}" data-rag-edit aria-haspopup="dialog" aria-label="编辑" title="编辑">{_ICONS["编辑"]}</a>'
            reset_form = (
                action_dialog(
                    f"rag-template-reset-{len(rows)}", "恢复默认",
                    '<form method="post" action="/dashboard/admin/rag/templates/edit">'
                    f'<input type="hidden" name="template_id" value="{_esc(doc.template_id)}">'
                    f'<input type="hidden" name="tab" value="{_esc(tab)}">'
                    '<button class="button" type="submit" name="action" value="reset">确认恢复默认</button>'
                    "</form>",
                    title=f"恢复默认模板：{doc.title}",
                    icon_svg=_ICONS["恢复默认"],
                )
                if (not doc.is_custom and doc.is_modified_from_default)
                else ""
            )
            delete_form = (
                '<details class="rag-delete-confirm">'
                f'{_menu_trigger("移除")}'
                '<form method="post" action="/dashboard/admin/rag/templates/edit">'
                f'<input type="hidden" name="template_id" value="{_esc(doc.template_id)}">'
                f'<input type="hidden" name="tab" value="{_esc(tab)}">'
                '<input type="hidden" name="action" value="delete">'
                '<button class="button button--danger button--xs" type="submit">确认移除</button>'
                "</form>"
                "</details>"
                if doc.is_custom
                else ""
            )
            preview_flat = " ".join((doc.body or "").split())
            desc_span = (
                f'<span class="rag-inline-meta">{_esc(doc.description)}</span>'
                if doc.description
                else ""
            )
            tags = (
                f"{kind_tag}{mod_badge}{disabled_badge}"
            )
            previews = _render_previews(
                f"templates-{len(rows)}", doc.title,
                doc.raw_markdown, edit_href,
                meta=f"槽位：{doc.slot} · {body_bytes:,} B",
            )
            row_body = (
                '<div class="rag-doc-head">'
                '<div class="rag-doc-title-group">'
                f'<h3 class="rag-doc-title">{_esc(doc.title)}</h3>'
                f'<code class="rag-file-code" title="{_esc(doc.template_id)}">{_esc(doc.template_id)}</code>'
                f"{desc_span}"
                + f'<span class="rag-tab-count">{body_bytes:,} / {template_body_byte_limit(doc.template_id)} B</span>'
                "</div>"
                '<div class="rag-row-actions">'
                f"{previews}"
                f"{edit_btn}{reset_form}{delete_form}"
                "</div>"
                "</div>"
                f'<p class="rag-preview-text">{_esc(preview_flat)}</p>'
            )
            rows.append(_render_rag_row(doc.title, doc.template_id, row_body, tags))
        body_html = (
            f'<div class="rag-doc-list">{"".join(rows)}</div>'
            if rows
            else '<p class="rag-empty">没有匹配的固定回复模板。</p>'
        )
        sections.append(
            '<section class="panel panel--span-12" aria-labelledby="rag-templates-title">'
            '<div class="panel-head">'
            "<div>"
            '<h2 id="rag-templates-title">固定回复模板</h2>'
            "</div>"
            '<div class="rag-panel-actions">'
            + _render_create_action("templates", "新建自定义模板", f"/dashboard/admin/rag/templates/edit?mode=create&tab={tab}")
            + f"</div></div>{body_html}</section>"
        )
