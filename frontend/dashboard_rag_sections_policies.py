from __future__ import annotations

from urllib.parse import quote
from .dashboard_controls import action_dialog
from support_backend.filter_rules import (
    REQUIRED_SYSTEM_FILTER_RULE_IDS,
    render_filter_rule_markdown,
)
from support_backend.prompts import BASE_CONTEXT_FILENAME
from support_backend.dashboard_rag_constants import (
    _FILTER_CATEGORY_META,
)
from support_backend.dashboard_rag_inventory import (
    _esc,
)
from .dashboard_rag_view_helpers import (
    _ICONS,
    _menu_trigger,
    _render_create_action,
    _render_filter_tester_panel,
    _render_previews,
    _render_rag_row,
    _summarize_policy_doc,
)

def _append_rag_filter_section(*, filter_test_result, filter_test_sample, filters_filtered, inventory, sections, tab):
    if tab in {"all", "filters"}:
        rows = []
        for doc in filters_filtered:
            cat_label, cat_cls = _FILTER_CATEGORY_META.get(doc.category, (doc.category, "muted"))
            state_badge = (
                '<span class="badge good">已启用</span>'
                if doc.enabled
                else '<span class="badge muted">已停用</span>'
            )
            edit_href = (
                f'/dashboard/admin/rag/filters/edit?rule_id={quote(doc.rule_id, safe="")}&tab={_esc(tab)}'
            )
            edit_btn = f'<a class="button button--quiet" href="{edit_href}" data-rag-edit aria-haspopup="dialog" aria-label="编辑" title="编辑">{_ICONS["编辑"]}</a>'
            toggle_label = "停用" if doc.enabled else "启用"
            is_builtin = doc.rule_id in REQUIRED_SYSTEM_FILTER_RULE_IDS
            reset_button = (
                '<button class="button button--quiet" type="submit" name="action" value="reset">恢复默认</button>'
                if is_builtin or doc.rule_id in inventory.seed_filter_ids
                else ""
            )
            config_action = action_dialog(
                f"rag-filter-config-{len(rows)}", "配置",
                '<form method="post" action="/dashboard/admin/rag/filters/edit" class="rag-panel-actions">'
                f'<input type="hidden" name="rule_id" value="{_esc(doc.rule_id)}">'
                f'<input type="hidden" name="tab" value="{_esc(tab)}">'
                f'<button class="button" type="submit" name="action" value="toggle">{toggle_label}</button>'
                f"{reset_button}</form>",
                title=f"配置过滤规则：{doc.title}",
                icon_svg=_ICONS["配置"],
            )
            delete_form = (
                '<details class="rag-delete-confirm">'
                f'{_menu_trigger("移除")}'
                '<form method="post" action="/dashboard/admin/rag/filters/edit">'
                f'<input type="hidden" name="rule_id" value="{_esc(doc.rule_id)}">'
                f'<input type="hidden" name="tab" value="{_esc(tab)}">'
                '<input type="hidden" name="action" value="delete">'
                '<button class="button button--danger button--xs" type="submit">确认移除</button>'
                "</form>"
                "</details>"
                if not is_builtin
                else ""
            )
            if doc.category == "same_case_fallback":
                clause_summary = (
                    f"强续接 {len(doc.strong_markers)} · 通用开头 {len(doc.generic_openers)} · "
                    f"新话题 {len(doc.new_topic_patterns)} · 停用词 {len(doc.bigram_stopwords)}"
                )
            else:
                clause_bits = []
                if doc.exact_tokens:
                    clause_bits.append(f"精确词 {len(doc.exact_tokens)}")
                if doc.patterns:
                    clause_bits.append(f"正则 {len(doc.patterns)}")
                if doc.exclude_patterns:
                    clause_bits.append(f"排除 {len(doc.exclude_patterns)}")
                if doc.override_patterns:
                    clause_bits.append(f"强覆盖 {len(doc.override_patterns)}")
                clause_summary = " · ".join(clause_bits) or "无匹配项"
            notes_html = f'<p class="rag-preview-text">{_esc(doc.notes)}</p>' if doc.notes else ""
            tags = (
                f'<span class="rag-tier-tag rag-tier-tag--filter">P{doc.priority}</span>'
                f'<span class="badge {cat_cls}">{_esc(cat_label)}</span>'
                f"{state_badge}"
            )
            previews = _render_previews(
                f"filters-{len(rows)}", doc.title,
                doc.raw_markdown or render_filter_rule_markdown(doc), edit_href,
                meta=f"分类：{doc.category} · 优先级 P{doc.priority}",
            )
            row_body = (
                '<div class="rag-doc-head">'
                '<div class="rag-doc-title-group">'
                f'<h3 class="rag-doc-title">{_esc(doc.title)}</h3>'
                f'<code class="rag-file-code" title="{_esc(doc.rule_id)}">{_esc(doc.rule_id)}</code>'
                f'<code class="rag-file-code" title="reason: {_esc(doc.reason)}">{_esc(doc.reason)}</code>'
                + f'<span class="rag-tab-count">{_esc(clause_summary)}</span>'
                "</div>"
                '<div class="rag-row-actions">'
                f"{previews}"
                f"{edit_btn}{config_action}{delete_form}"
                "</div>"
                "</div>"
                f"{notes_html}"
            )
            rows.append(_render_rag_row(doc.title, doc.rule_id, row_body, tags))
        tester_action = action_dialog(
            "rag-filter-test", "试测分流",
            _render_filter_tester_panel(
                sample_text=filter_test_sample,
                test_result=filter_test_result,
                return_tab=tab,
            ),
            opened=filter_test_result is not None,
        )
        list_html = (
            f'<div class="rag-doc-list">{"".join(rows)}</div>'
            if rows
            else '<p class="rag-empty">没有匹配的过滤规则。</p>'
        )
        sections.append(
            '<section class="panel panel--span-12" aria-labelledby="rag-filters-title">'
            '<div class="panel-head">'
            "<div>"
            '<h2 id="rag-filters-title">消息过滤与安全分流规则</h2>'
            "</div>"
            '<div class="rag-panel-actions">'
            f"{tester_action}"
            + _render_create_action("filters", "新建过滤规则", f"/dashboard/admin/rag/filters/edit?mode=create&tab={tab}")
            + f"</div></div>{list_html}</section>"
        )

def _append_rag_prompt_section(*, prompts_filtered, sections, tab):
    if tab in {"all", "prompts"}:
        rows = []
        for doc in prompts_filtered:
            kind_tag = (
                '<span class="rag-tier-tag rag-tier-tag--preset">自定义提示词（仅供参考）</span>'
                if doc.is_custom
                else '<span class="rag-tier-tag rag-tier-tag--prompt">系统必需提示词</span>'
            )
            mod_badge = (
                '<span class="badge ochre">已修改</span>'
                if (not doc.is_custom and doc.is_modified_from_default)
                else ""
            )
            disabled_badge = '<span class="badge muted">已停用</span>' if not doc.enabled else ""
            body_chars = len(doc.body)
            edit_href = (
                f'/dashboard/admin/rag/prompts/edit?prompt_id={quote(doc.prompt_id, safe="")}&tab={_esc(tab)}'
            )
            edit_btn = f'<a class="button button--quiet" href="{edit_href}" data-rag-edit aria-haspopup="dialog" aria-label="编辑" title="编辑">{_ICONS["编辑"]}</a>'
            reset_form = (
                action_dialog(
                    f"rag-prompt-reset-{len(rows)}", "恢复默认",
                    '<form method="post" action="/dashboard/admin/rag/prompts/edit">'
                    f'<input type="hidden" name="prompt_id" value="{_esc(doc.prompt_id)}">'
                    f'<input type="hidden" name="tab" value="{_esc(tab)}">'
                    '<button class="button" type="submit" name="action" value="reset">确认恢复默认</button>'
                    "</form>",
                    title=f"恢复默认提示词：{doc.title}",
                    icon_svg=_ICONS["恢复默认"],
                )
                if (not doc.is_custom and doc.is_modified_from_default)
                else ""
            )
            delete_form = (
                '<details class="rag-delete-confirm">'
                f'{_menu_trigger("移除")}'
                '<form method="post" action="/dashboard/admin/rag/prompts/edit">'
                f'<input type="hidden" name="prompt_id" value="{_esc(doc.prompt_id)}">'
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
                f"prompts-{len(rows)}", doc.title,
                doc.raw_markdown, edit_href,
                meta=f"槽位：{doc.slot} · {body_chars:,} 字",
            )
            row_body = (
                '<div class="rag-doc-head">'
                '<div class="rag-doc-title-group">'
                f'<h3 class="rag-doc-title">{_esc(doc.title)}</h3>'
                f'<code class="rag-file-code" title="{_esc(doc.prompt_id)}">{_esc(doc.prompt_id)}</code>'
                f"{desc_span}"
                + f'<span class="rag-tab-count">槽位 { _esc(doc.slot) } · {body_chars:,} 字</span>'
                "</div>"
                '<div class="rag-row-actions">'
                f"{previews}"
                f"{edit_btn}{reset_form}{delete_form}"
                "</div>"
                "</div>"
                f'<p class="rag-preview-text">{_esc(preview_flat)}</p>'
            )
            rows.append(_render_rag_row(doc.title, doc.prompt_id, row_body, tags))
        body_html = (
            f'<div class="rag-doc-list">{"".join(rows)}</div>'
            if rows
            else '<p class="rag-empty">没有匹配的 LLM 提示词。</p>'
        )
        sections.append(
            '<section class="panel panel--span-12" aria-labelledby="rag-prompts-title">'
            '<div class="panel-head">'
            "<div>"
            '<h2 id="rag-prompts-title">LLM 提示词</h2>'
            "</div>"
            '<div class="rag-panel-actions">'
            f'<a class="button button--secondary" href="/dashboard/admin/rag/prompts/edit?prompt_id={BASE_CONTEXT_FILENAME}&amp;tab={_esc(tab)}" data-rag-edit aria-haspopup="dialog">馆内常识（BASE.md）</a>'
            + _render_create_action("prompts", "新建提示词", f"/dashboard/admin/rag/prompts/edit?mode=create&tab={tab}")
            + f"</div></div>{body_html}</section>"
        )

def _append_rag_policy_section(*, policies_filtered, sections, tab):
    if tab in {"all", "policies"}:
        rows = []
        for doc in policies_filtered:
            kind_tag = (
                '<span class="rag-tier-tag rag-tier-tag--preset">自定义策略（仅供参考）</span>'
                if doc.is_custom
                else '<span class="rag-tier-tag rag-tier-tag--policy">系统必需策略</span>'
            )
            mod_badge = (
                '<span class="badge ochre">已修改</span>'
                if (not doc.is_custom and doc.is_modified_from_default)
                else ""
            )
            disabled_badge = '<span class="badge muted">已停用</span>' if not doc.enabled else ""
            summary_text = _summarize_policy_doc(doc)
            edit_href = (
                f'/dashboard/admin/rag/policies/edit?policy_id={quote(doc.policy_id, safe="")}&tab={_esc(tab)}'
            )
            edit_btn = f'<a class="button button--quiet" href="{edit_href}" data-rag-edit aria-haspopup="dialog" aria-label="编辑" title="编辑">{_ICONS["编辑"]}</a>'
            reset_form = (
                action_dialog(
                    f"rag-policy-reset-{len(rows)}", "恢复默认",
                    '<form method="post" action="/dashboard/admin/rag/policies/edit">'
                    f'<input type="hidden" name="policy_id" value="{_esc(doc.policy_id)}">'
                    f'<input type="hidden" name="tab" value="{_esc(tab)}">'
                    '<button class="button" type="submit" name="action" value="reset">确认恢复默认</button>'
                    "</form>",
                    title=f"恢复默认策略：{doc.title}",
                    icon_svg=_ICONS["恢复默认"],
                )
                if (not doc.is_custom and doc.is_modified_from_default)
                else ""
            )
            delete_form = (
                '<details class="rag-delete-confirm">'
                f'{_menu_trigger("移除")}'
                '<form method="post" action="/dashboard/admin/rag/policies/edit">'
                f'<input type="hidden" name="policy_id" value="{_esc(doc.policy_id)}">'
                f'<input type="hidden" name="tab" value="{_esc(tab)}">'
                '<input type="hidden" name="action" value="delete">'
                '<button class="button button--danger button--xs" type="submit">确认移除</button>'
                "</form>"
                "</details>"
                if doc.is_custom
                else ""
            )
            desc_span = (
                f'<span class="rag-inline-meta">{_esc(doc.description)}</span>'
                if doc.description
                else ""
            )
            preview_text = " ".join((doc.notes or summary_text).split())
            tags = (
                f"{kind_tag}{mod_badge}{disabled_badge}"
            )
            previews = _render_previews(
                f"policies-{len(rows)}", doc.title,
                doc.raw_markdown, edit_href,
                meta=f"槽位：{doc.slot} · {summary_text}",
            )
            row_body = (
                '<div class="rag-doc-head">'
                '<div class="rag-doc-title-group">'
                f'<h3 class="rag-doc-title">{_esc(doc.title)}</h3>'
                f'<code class="rag-file-code" title="{_esc(doc.policy_id)}">{_esc(doc.policy_id)}</code>'
                f"{desc_span}"
                + f'<span class="rag-tab-count">{_esc(summary_text)}</span>'
                "</div>"
                '<div class="rag-row-actions">'
                f"{previews}"
                f"{edit_btn}{reset_form}{delete_form}"
                "</div>"
                "</div>"
                f'<p class="rag-preview-text">{_esc(preview_text)}</p>'
            )
            rows.append(_render_rag_row(doc.title, doc.policy_id, row_body, tags))
        body_html = (
            f'<div class="rag-doc-list">{"".join(rows)}</div>'
            if rows
            else '<p class="rag-empty">没有匹配的策略规则。</p>'
        )
        sections.append(
            '<section class="panel panel--span-12" aria-labelledby="rag-policies-title">'
            '<div class="panel-head">'
            "<div>"
            '<h2 id="rag-policies-title">策略规则与站点品牌</h2>'
            "</div>"
            '<div class="rag-panel-actions">'
            + _render_create_action("policies", "新建策略", f"/dashboard/admin/rag/policies/edit?mode=create&tab={tab}")
            + f"</div></div>{body_html}</section>"
        )
