from __future__ import annotations

from urllib.parse import quote
from support_backend.dashboard_rag_constants import (
    _ORIGIN_LABELS,
)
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

def _append_rag_background_section(*, bg_filtered, inventory, sections, tab):
    if tab in {"all", "background"}:
        rows = []
        dynamic_bg_count = sum(1 for doc in bg_filtered if doc.is_dynamic)
        for doc in bg_filtered:
            link_icon = _render_source_link_icon(doc.source_url)
            dyn_pill = '<span class="rag-dynamic-pill">动态入库</span>' if doc.is_dynamic else ""
            err_badge = f'<span class="badge urgent">{_esc(doc.parse_error)}</span>' if doc.parse_error else ""
            writable = doc.is_dynamic or inventory.corpus_seeded
            dyn_check = (
                f'<input class="rag-batch-check" type="checkbox" form="rag-background-batch-form" '
                f'name="filename" value="{_esc(doc.file_name)}" aria-label="选择 {_esc(doc.title)}">'
                if doc.is_dynamic
                else ""
            )
            edit_href = f'/dashboard/admin/rag/corpus/edit?filename={quote(doc.file_name, safe="")}&tab={_esc(tab)}'
            move_btn = (
                '<details class="rag-promote-menu">'
                f'{_menu_trigger("转向量检索")}'
                '<form class="rag-promote-popover" method="post" action="/dashboard/admin/rag/corpus/move">'
                f'<input type="hidden" name="filename" value="{_esc(doc.file_name)}">'
                f'<input type="hidden" name="tab" value="{_esc(tab)}">'
                '<button class="rag-promote-option" type="submit" name="target" value="tier2" '
                'data-pending-immediate="1" data-pending-title="正在转移至向量检索并重建索引" '
                'data-pending-desc="正在将所选 9.* 文档转移至 0. 向量检索语料并重建线上向量索引，请耐心等待…">'
                "<span>→ 0. 向量检索文档</span><small>纳入向量库并自动重建索引</small>"
                "</button>"
                "</form>"
                "</details>"
                if (writable and not doc.parse_error)
                else ""
            )
            edit_btn = f'<a class="button button--quiet" href="{edit_href}" data-rag-edit aria-haspopup="dialog" aria-label="编辑" title="编辑">{_ICONS["编辑"]}</a>' if writable else ""
            dyn_delete = (
                '<details class="rag-delete-confirm">'
                f'{_menu_trigger("移除")}'
                '<form method="post" action="/dashboard/admin/rag/dynamic/delete">'
                f'<input type="hidden" name="filename" value="{_esc(doc.file_name)}">'
                f'<input type="hidden" name="tab" value="{_esc(tab)}">'
                '<button class="button button--danger button--xs" type="submit">确认移除</button>'
                "</form>"
                "</details>"
                if writable
                else ""
            )
            tags = (
                '<span class="rag-tier-tag">9. 背景资料</span>'
                f"{dyn_pill}"
                f"{err_badge}"
            )
            previews = _render_previews(
                f"background-{len(rows)}", doc.title,
                doc.raw_markdown, edit_href if writable else "",
            )
            row_body = (
                '<div class="rag-doc-head">'
                '<div class="rag-doc-title-group">'
                f'<h3 class="rag-doc-title">{_esc(doc.title)}</h3>'
                f'<code class="rag-file-code" title="{_esc(doc.file_name)}">{_esc(doc.file_name)}</code>'
                + f'<span class="rag-tab-count">不入向量库 · {doc.char_count:,} 字</span>'
                "</div>"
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
        bg_batch_bar = (
            '<div class="rag-batch-bar">'
            '<label class="rag-check-label">'
            '<input type="checkbox" class="rag-batch-select-all" id="rag-background-select-all">'
            f"<span>全选可操作 {dynamic_bg_count} 篇</span>"
            "</label>"
            '<div class="rag-batch-actions">'
            '<details id="rag-background-move-batch-details" class="rag-promote-menu rag-batch-details">'
            '<summary>批量转向量检索<span class="rag-batch-selected-count"></span> ▾</summary>'
            '<div class="rag-promote-popover">'
            '<button id="rag-background-move-batch-submit" class="rag-promote-option rag-batch-action-btn" '
            'type="submit" form="rag-background-batch-form" formaction="/dashboard/admin/rag/corpus/move-batch" '
            'name="target" value="tier2" '
            'data-pending-immediate="1" data-pending-title="正在批量转移至向量检索并重建索引" '
            'data-pending-desc="正在将所选 9.* 文档转移至 0. 向量检索语料并合并重建线上向量索引，请耐心等待…">'
            "<span>→ 0. 向量检索文档</span><small>批量纳入向量库并合并重建索引</small>"
            "</button>"
            "</div>"
            "</details>"
            '<details id="rag-background-batch-details" class="rag-delete-confirm rag-batch-details">'
            '<summary>批量移除<span class="rag-batch-selected-count"></span></summary>'
            '<form id="rag-background-batch-form" method="post" action="/dashboard/admin/rag/dynamic/delete-batch">'
            f'<input type="hidden" name="tab" value="{_esc(tab)}">'
            '<button id="rag-background-batch-submit" class="button button--danger button--xs rag-batch-action-btn" type="submit">确认批量移除</button>'
            "</form>"
            "</details>"
            "</div>"
            "</div>"
            if dynamic_bg_count > 0
            else ""
        )
        body_html = (
            f'{bg_batch_bar}<div class="rag-doc-list">{"".join(rows)}</div>'
            if rows
            else '<p class="rag-empty">没有匹配的 9. 背景资料。</p>'
        )
        sections.append(
            '<section class="panel panel--span-12" aria-labelledby="rag-bg-title" data-rag-batch-scope="background">'
            '<div class="panel-head">'
            "<div>"
            '<h2 id="rag-bg-title">9. 背景参考资料</h2>'
            "</div>"
            '<div class="rag-panel-actions">'
            + _render_create_action("background", "新建 9. 背景", f"/dashboard/admin/rag/corpus/edit?mode=create&prefix=9&tab={tab}")
            + f"</div></div>{body_html}</section>"
        )

def _append_rag_staged_section(*, sections, staged_filtered, tab):
    if tab in {"all", "staged"}:
        rows = []
        for doc in staged_filtered:
            link_icon = _render_source_link_icon(doc.source_url)
            origin_label = _ORIGIN_LABELS.get(doc.origin_source, doc.origin_source or "暂存")
            size_label = f"{doc.byte_size:,} 字节" if doc.char_count is None else f"{doc.char_count:,} 字"
            empty_suffix = " · 纯图/空正文" if doc.empty_content else ""
            promote_menu = (
                '<details class="rag-promote-menu">'
                f'{_menu_trigger("分流")}'
                '<form class="rag-promote-popover" method="post" action="/dashboard/admin/rag/staged/promote">'
                f'<input type="hidden" name="filename" value="{_esc(doc.file_name)}">'
                f'<input type="hidden" name="tab" value="{_esc(tab)}">'
                '<button class="rag-promote-option" type="submit" name="target" value="tier2" '
                'data-pending-immediate="1" data-pending-title="正在晋升至向量库并重建索引" '
                'data-pending-desc="正在将文档入库至 0.* 语料并重建线上向量索引，通常需要数秒至数十秒，请耐心等待…">'
                "<span>→ 0. 向量检索文档</span><small>入动态 0. 语料并自动重建索引</small>"
                "</button>"
                '<button class="rag-promote-option" type="submit" name="target" value="preset" '
                'data-pending-immediate="1" data-pending-title="正在调用 AI 生成标准模板草稿" '
                'data-pending-desc="正在解析文档并调用模型生成 1.* 待审核模板草稿，通常需要数秒，请稍候…">'
                "<span>→ 1. 固定答案卡片</span><small>自动生成标准模板待审核草稿</small>"
                "</button>"
                '<button class="rag-promote-option" type="submit" name="target" value="background" '
                'data-pending-title="正在归档至背景参考资料">'
                "<span>→ 9. 背景参考资料</span><small>归档参考，不入向量库</small>"
                "</button>"
                "</form>"
                "</details>"
                if not doc.empty_content
                else ""
            )
            delete_form = (
                '<details class="rag-delete-confirm">'
                f'{_menu_trigger("移除")}'
                '<form method="post" action="/dashboard/admin/rag/staged/delete">'
                f'<input type="hidden" name="filename" value="{_esc(doc.file_name)}">'
                f'<input type="hidden" name="tab" value="{_esc(tab)}">'
                '<button class="button button--danger button--xs" type="submit">确认移除</button>'
                "</form>"
                "</details>"
            )
            edit_href = f'/dashboard/admin/rag/staged/edit?filename={quote(doc.file_name, safe="")}&tab={_esc(tab)}'
            detail_link = (
                f'<a class="button button--quiet" href="{edit_href}" data-rag-edit aria-haspopup="dialog" '
                f'aria-label="编辑此文档" title="查看或编辑暂存 Markdown">{_ICONS["编辑"]}</a>'
            )
            check = (
                '<input class="rag-staged-check rag-batch-check" type="checkbox" form="rag-staged-batch-form" '
                f'name="filename" value="{_esc(doc.file_name)}" aria-label="选择 {_esc(doc.title)}">'
            )
            tags = '<span class="rag-tier-tag rag-tier-tag--staged">暂存文档</span>'
            row_body = (
                '<div class="rag-doc-head">'
                '<div class="rag-doc-title-group">'
                f'<h3 class="rag-doc-title">{_esc(doc.title)}</h3>'
                f'<code class="rag-file-code" title="{_esc(doc.file_name)}">{_esc(doc.file_name)}</code>'
                + (f'<span class="rag-inline-meta">{_esc(doc.published)}</span>' if doc.published else "")
                + (f'<span class="rag-inline-meta">{_esc(doc.author)}</span>' if doc.author else "")
                + f'<span class="rag-tab-count">{_esc(origin_label)} · {size_label}{_esc(empty_suffix)}</span>'
                + "</div>"
                '<div class="rag-row-actions">'
                f"{link_icon}"
                f"{detail_link}"
                f"{promote_menu}"
                f"{delete_form}"
                "</div>"
                "</div>"
            )
            rows.append(_render_rag_row(doc.title, doc.file_name, row_body, tags, checkbox=check))
        batch_bar = (
            '<div class="rag-batch-bar">'
            '<label class="rag-check-label">'
            '<input type="checkbox" class="rag-batch-select-all" id="rag-staged-select-all">'
            f"<span>全选当前 {len(rows)} 篇</span>"
            "</label>"
            '<div class="rag-batch-actions">'
            '<details class="rag-promote-menu rag-batch-details">'
            '<summary>批量分流<span class="rag-staged-selected-count rag-batch-selected-count"></span> ▾</summary>'
            '<div class="rag-promote-popover">'
            '<button class="rag-promote-option rag-batch-action-btn" type="submit" form="rag-staged-batch-form" formaction="/dashboard/admin/rag/staged/promote-batch" name="target" value="tier2" '
            'data-pending-immediate="1" data-pending-title="正在批量晋升并重建向量索引" '
            'data-pending-desc="正在将选中文档入库至 0.* 语料并合并重建线上向量索引，请耐心等待…">'
            "<span>→ 0. 向量检索文档</span><small>合并一次后台重建索引并热重载</small>"
            "</button>"
            '<button class="rag-promote-option rag-batch-action-btn" type="submit" form="rag-staged-batch-form" formaction="/dashboard/admin/rag/staged/promote-batch" name="target" value="preset" '
            'data-pending-immediate="1" data-pending-title="正在批量调用 AI 生成模板草稿" '
            'data-pending-desc="正在逐篇分析选中文档并生成 1.* 待审核草稿，请耐心等待…">'
            "<span>→ 1. 固定答案卡片</span><small>逐篇生成标准模板待审核草稿</small>"
            "</button>"
            '<button class="rag-promote-option rag-batch-action-btn" type="submit" form="rag-staged-batch-form" formaction="/dashboard/admin/rag/staged/promote-batch" name="target" value="background" '
            'data-pending-title="正在批量归档至背景参考资料">'
            "<span>→ 9. 背景参考资料</span><small>批量归档背景资料，不入向量库</small>"
            "</button>"
            "</div>"
            "</details>"
            '<details id="rag-staged-batch-details" class="rag-delete-confirm rag-batch-details">'
            '<summary>批量移除<span class="rag-staged-selected-count rag-batch-selected-count"></span></summary>'
            '<form id="rag-staged-batch-form" method="post" action="/dashboard/admin/rag/staged/delete-batch">'
            f'<input type="hidden" name="tab" value="{_esc(tab)}">'
            '<button id="rag-staged-batch-submit" class="button button--danger button--xs rag-batch-action-btn" type="submit">确认批量移除</button>'
            "</form>"
            "</details>"
            "</div>"
            "</div>"
            if rows
            else ""
        )
        body_html = (
            f'{batch_bar}<div class="rag-doc-list">{"".join(rows)}</div>'
            if rows
            else '<p class="rag-empty">暂存区暂无文档，可通过「上传或导入资产」添加 .md 文件。</p>'
        )
        sections.append(
            '<section class="panel panel--span-12" aria-labelledby="rag-staged-title" data-rag-batch-scope="staged">'
            '<div class="panel-head">'
            "<div>"
            '<h2 id="rag-staged-title">暂存文档</h2>'
            "</div>"
            "</div>"
            f"{body_html}"
            "</section>"
        )
