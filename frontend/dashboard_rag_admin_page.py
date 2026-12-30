from __future__ import annotations

from collections.abc import Mapping
from typing import Any
from urllib.parse import quote
from .dashboard_controls import action_dialog
from support_backend.dashboard_rag_constants import (
    VALID_RAG_TABS,
)
from support_backend.dashboard_rag_inventory import (
    _esc,
)
from .dashboard_rag_sections_assets import (
    _append_rag_background_section,
    _append_rag_staged_section,
)
from .dashboard_rag_sections_library import (
    _append_rag_preset_section,
    _append_rag_template_section,
    _append_rag_tier2_section,
)
from .dashboard_rag_sections_policies import (
    _append_rag_filter_section,
    _append_rag_policy_section,
    _append_rag_prompt_section,
)
from support_backend.dashboard_rag_types import (
    RagDocumentInventory,
)
from .dashboard_rag_view_helpers import (
    _ICONS,
    _matches_query,
    _render_notice,
)

def render_admin_rag_page(
    inventory: RagDocumentInventory,
    *,
    active_tab: str = "all",
    query: str = "",
    notice: str = "",
    notice_kind: str = "info",
    rebuild_status: Any = None,
    filter_test_result: Mapping[str, Any] | None = None,
    filter_test_sample: str = "",
) -> str:
    """Render Reading Room HTML fragment for the unified 9-tab Knowledge & Rules Asset Library."""
    tab = active_tab if active_tab in VALID_RAG_TABS else "all"
    clean_query = str(query or "").strip()
    q_lower = clean_query.lower()

    tier2_filtered = [
        doc
        for doc in inventory.tier2_docs
        if _matches_query(q_lower, doc.title, doc.file_name, doc.source_url, doc.raw_markdown)
    ]
    presets_filtered = [
        card
        for card in inventory.preset_cards
        if _matches_query(
            q_lower,
            card.title,
            card.preset_id,
            " ".join(card.aliases),
            card.applicability,
            card.body_text,
        )
    ]
    templates_filtered = [
        doc
        for doc in inventory.template_cards
        if _matches_query(
            q_lower,
            doc.title,
            doc.template_id,
            doc.slot,
            doc.description,
            doc.body,
        )
    ]
    filters_filtered = [
        doc
        for doc in inventory.filter_cards
        if _matches_query(
            q_lower,
            doc.title,
            doc.rule_id,
            doc.category,
            doc.reason,
            doc.notes,
            " ".join(doc.exact_tokens),
            " ".join(doc.patterns),
        )
    ]
    prompts_filtered = [
        doc
        for doc in inventory.prompt_cards
        if _matches_query(
            q_lower,
            doc.title,
            doc.prompt_id,
            doc.slot,
            doc.description,
            doc.body,
            doc.raw_markdown,
        )
    ]
    policies_filtered = [
        doc
        for doc in inventory.policy_cards
        if _matches_query(
            q_lower,
            doc.title,
            doc.policy_id,
            doc.slot,
            doc.description,
            doc.notes,
            doc.raw_markdown,
        )
    ]
    bg_filtered = [
        doc
        for doc in inventory.background_docs
        if _matches_query(q_lower, doc.title, doc.file_name, doc.source_url, doc.raw_markdown)
    ]
    staged_filtered = [
        doc for doc in inventory.staged_docs
        if _matches_query(q_lower, doc.title, doc.file_name, doc.source_url, doc.author)
    ]

    total_docs = (
        len(inventory.tier2_docs)
        + len(inventory.preset_cards)
        + len(inventory.template_cards)
        + len(inventory.filter_cards)
        + len(inventory.prompt_cards)
        + len(inventory.policy_cards)
        + len(inventory.background_docs)
        + len(inventory.staged_docs)
    )
    load_error_items: list[str] = []
    for err in inventory.template_load_errors:
        load_error_items.append(f"<li>固定模板 <code>{_esc(err.filename)}</code>：{_esc(err.error)}</li>")
    for err in inventory.filter_load_errors:
        load_error_items.append(f"<li>过滤规则 <code>{_esc(err.filename)}</code>：{_esc(err.error)}</li>")
    for err in inventory.prompt_load_errors:
        load_error_items.append(f"<li>LLM 提示词 <code>{_esc(err.filename)}</code>：{_esc(err.error)}</li>")
    for err in inventory.policy_load_errors:
        load_error_items.append(f"<li>策略规则 <code>{_esc(err.filename)}</code>：{_esc(err.error)}</li>")
    load_warn_banner = (
        '<div class="rag-load-warn" role="status">'
        "<strong>检测到部分资产文件解析异常（已自动隔离或回退默认配置，不影响线上服务）：</strong>"
        f'<ul class="rag-val-list">{"".join(load_error_items)}</ul>'
        "</div>"
        if load_error_items
        else ""
    )

    rebuild_state = str(getattr(rebuild_status, "state", "idle") or "idle")
    rebuild_bar_class = "rag-pipeline-bar"
    if rebuild_state == "running":
        rebuild_bar_class += " rag-pipeline-bar--running"
        pending_note = "（已排队下一轮）" if getattr(rebuild_status, "pending_rerun", False) else ""
        rebuild_text = f"向量索引后台重建中{pending_note}（触发源：{getattr(rebuild_status, 'trigger_reason', '') or '-'}）· 完成后自动热重载，刷新可查看最新块数。"
    elif rebuild_state == "succeeded":
        rebuild_bar_class += " rag-pipeline-bar--succeeded"
        rebuild_text = (
            f"向量索引已就绪 · 最近重建于 {getattr(rebuild_status, 'finished_at', '') or '-'}："
            f"{getattr(rebuild_status, 'doc_count', 0)} 篇 · {getattr(rebuild_status, 'chunk_count', 0)} 块"
            f"（耗时 {getattr(rebuild_status, 'duration_ms', 0)} ms）"
        )
    elif rebuild_state == "failed":
        rebuild_bar_class += " rag-pipeline-bar--failed"
        rebuild_text = f"最近一次向量索引重建失败：{getattr(rebuild_status, 'error_message', '') or '未知错误'}（线上检索仍保持旧索引可用）"
    else:
        rebuild_text = f"自动化分流管线就绪：分流或编辑 0. 向量库后自动后台重建并热重载；当前已索引 {inventory.index_chunk_count:,} 个向量块。"

    export_scope_by_tab = {
        "all": "all",
        "tier2": "corpus",
        "background": "corpus",
        "presets": "presets",
        "templates": "templates",
        "filters": "filters",
        "prompts": "prompts",
        "policies": "policies",
        "staged": "all",
    }
    export_scope = export_scope_by_tab.get(tab, "all")

    rebuild_action = (
        '<button class="button button--ghost" type="button" disabled>立即重建向量索引</button>'
        if rebuild_state == "running"
        else action_dialog(
            "rag-rebuild-index", "立即重建向量索引",
            '<form method="post" action="/dashboard/admin/rag/index/rebuild" class="rag-inline-form" '
            'data-pending-immediate="1" data-pending-title="正在重建向量索引" '
            'data-pending-desc="正在切分 0.* 语料并调用向量模型构建索引，完成后将自动热重载，请耐心等待…">'
            f'<input type="hidden" name="tab" value="{_esc(tab)}">'
            '<button class="button" type="submit">确认重建</button></form>',
        )
    )
    upload_action = action_dialog(
        "rag-upload", "上传或导入资产",
        '<form class="rag-upload-form" method="post" action="/dashboard/admin/rag/upload" enctype="multipart/form-data" '
        'data-pending-immediate="1" data-pending-title="正在上传并校验 Markdown 资产" '
        'data-pending-desc="正在解析、校验上传的 Markdown 或 ZIP 资产包并写入目标目录，请稍候…">'
        f'<input type="hidden" name="tab" value="{_esc(tab)}">'
        '<div class="rag-upload-row">'
        '<input class="rag-file-input" type="file" name="files" accept=".md,.markdown,.zip,text/markdown,application/zip" multiple required aria-label="选择 Markdown 或 ZIP 文件">'
        '<select class="rag-layer-select" name="target_layer" aria-label="导入目标分类">'
        '<option value="staged" selected>上传至暂存区（默认，支持自动清洗与分流）</option>'
        '<option value="auto">智能识别导入（按 frontmatter / 前缀自动入 0./1./9./模板/过滤/提示词/策略，支持 .md 与 .zip）</option>'
        '<option value="tier2">直接导入 0. 向量检索文档（自动重建索引）</option>'
        '<option value="presets">直接导入 1. 固定答案卡片（确定性校验后热生效）</option>'
        '<option value="templates">直接导入固定回复模板（热生效）</option>'
        '<option value="filters">直接导入过滤规则（校验后热生效）</option>'
        '<option value="prompts">直接导入 LLM 提示词（热生效）</option>'
        '<option value="policies">直接导入策略规则（热生效）</option>'
        '<option value="background">直接导入 9. 背景参考资料</option>'
        "</select>"
        '<button class="button" type="submit">上传并处理</button>'
        "</div>"
        '<div class="rag-upload-options">'
        '<label class="rag-check-label">'
        '<input type="checkbox" name="clean_obsidian" value="1" checked>'
        "<span>暂存区自动清洗 Markdown 格式</span>"
        "</label>"
        "</div>"
        "</form>",
        title="上传或批量导入 Markdown 资产",
    )
    pipeline_bar = (
        f'<div class="{rebuild_bar_class}">'
        f'<span role="status">{_esc(rebuild_text)}</span>'
        '<div class="rag-pipeline-actions">'
        f"{upload_action}"
        f'<a class="button button--quiet" href="/dashboard/admin/rag/export?scope={_esc(export_scope)}" download>导出资产 (.zip)</a>'
        f"{rebuild_action}</div></div>"
    )

    def _tab_href(target_tab: str) -> str:
        qs = f"tab={target_tab}"
        if clean_query:
            qs += f"&q={quote(clean_query)}"
        return f"/dashboard/admin/rag?{qs}"

    tab_defs = (
        ("all", "全部资产", total_docs),
        ("tier2", "0. 向量检索", len(inventory.tier2_docs)),
        ("presets", "1. 标准卡片", len(inventory.preset_cards)),
        ("templates", "固定模板", len(inventory.template_cards)),
        ("filters", "过滤规则", len(inventory.filter_cards)),
        ("prompts", "LLM 提示词", len(inventory.prompt_cards)),
        ("policies", "策略规则", len(inventory.policy_cards)),
        ("background", "9. 背景资料", len(inventory.background_docs)),
        ("staged", "暂存文档", len(inventory.staged_docs)),
    )
    tabs_html = "".join(
        f'<a class="rag-tab" href="{_tab_href(t_key)}"'
        + (' aria-current="page"' if tab == t_key else "")
        + f">{_esc(t_label)} <span class=\"view-tab-count rag-tab-count\">{t_count}</span></a>"
        for t_key, t_label, t_count in tab_defs
    )

    search_hint = "搜索标题、文件名、来源或作者…" if tab == "staged" else "搜索标题、文件名、ID 或正文…"
    toolbar = (
        '<div class="rag-toolbar">'
        f'<nav class="view-tabs rag-tabs" aria-label="知识与规则资产分类筛选">{tabs_html}</nav>'
        '<form class="rag-search-form" method="get" action="/dashboard/admin/rag">'
        f'<input type="hidden" name="tab" value="{_esc(tab)}">'
        f'<input class="rag-search-input" type="search" name="q" value="{_esc(clean_query)}" placeholder="{search_hint}">'
        '<button class="button button--ghost" type="submit">筛选</button>'
        + (f'<a class="button button--ghost" href="/dashboard/admin/rag?tab={_esc(tab)}">清空</a>' if clean_query else "")
        + "</form>"
        "</div>"
    )

    sections: list[str] = []

    _append_rag_tier2_section(
        inventory=inventory,
        sections=sections,
        tab=tab,
        tier2_filtered=tier2_filtered,
    )

    _append_rag_preset_section(
        inventory=inventory,
        presets_filtered=presets_filtered,
        sections=sections,
        tab=tab,
    )

    _append_rag_template_section(
        sections=sections,
        tab=tab,
        templates_filtered=templates_filtered,
    )

    _append_rag_filter_section(
        filter_test_result=filter_test_result,
        filter_test_sample=filter_test_sample,
        filters_filtered=filters_filtered,
        inventory=inventory,
        sections=sections,
        tab=tab,
    )

    _append_rag_prompt_section(
        prompts_filtered=prompts_filtered,
        sections=sections,
        tab=tab,
    )

    _append_rag_policy_section(
        policies_filtered=policies_filtered,
        sections=sections,
        tab=tab,
    )

    _append_rag_background_section(
        bg_filtered=bg_filtered,
        inventory=inventory,
        sections=sections,
        tab=tab,
    )

    _append_rag_staged_section(
        sections=sections,
        staged_filtered=staged_filtered,
        tab=tab,
    )

    notice_html = _render_notice(notice, notice_kind)
    return (
        notice_html
        + load_warn_banner
        + pipeline_bar
        + toolbar
        + '<template id="rag-edit-dialog"><dialog class="action-dialog" data-edit-dialog aria-labelledby="rag-edit-heading">'
        '<div class="action-dialog-head"><h2 id="rag-edit-heading">编辑文档</h2>'
        '<button type="button" class="button button--quiet" data-action-close aria-label="关闭" title="关闭">'
        f'{_ICONS["关闭"]}</button></div>'
        '<div class="panel-note" role="status" data-editor-status></div>'
        '<div data-rag-inline-editor></div></dialog></template>'
        + f'<div class="dashboard-grid">{"".join(sections)}</div>'
    )
