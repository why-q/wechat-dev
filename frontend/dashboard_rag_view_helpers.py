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
from support_backend.policies import PolicyDocument
from .dashboard_controls import render_notice_html
from support_backend.dashboard_rag_inventory import (
    _esc,
    _safe_http_url,
)
from support_backend.dashboard_rag_types import (
    RagChunkCard,
)

_LINK_ICON_SVG = (
    '<svg width="14" height="14" viewBox="0 0 16 16" fill="none" stroke="currentColor" '
    'stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
    '<path d="M6.8 9.2a3.2 3.2 0 0 0 4.5 0l1.9-1.9a3.2 3.2 0 0 0-4.5-4.5L7.6 3.9"/>'
    '<path d="M9.2 6.8a3.2 3.2 0 0 0-4.5 0L2.8 8.7a3.2 3.2 0 0 0 4.5 4.5l1.1-1.1"/>'
    "</svg>"
)
def _render_source_link_icon(url: str) -> str:
    safe_url = _safe_http_url(url)
    if not safe_url:
        return ""
    return (
        f'<a class="rag-source-link" href="{_esc(safe_url)}" target="_blank" '
        f'rel="noopener noreferrer" aria-label="打开原文链接" title="打开原文链接">'
        f"{_LINK_ICON_SVG}</a>"
    )
_render_notice = render_notice_html
def _rag_icon(path: str) -> str:
    return (
        '<svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" '
        'stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
        f'<path d="{path}"/></svg>'
    )
_ICONS = {
    "编辑": _rag_icon("M4 16L17 3l4 4L8 20l-5 1z M14 6l4 4 M13 21h8"),
    "移除": _rag_icon("M3 6h18 M9 6V3h6v3 M5 6l1 15h12l1-15 M10 10v7 M14 10v7"),
    "转背景资料": _rag_icon("M3 4h7l2 3h9v13H3z M12 9v8m-3-3 3 3 3-3"),
    "转向量检索": _rag_icon("M3 4h7l2 3h9v13H3z M12 17V9m-3 3 3-3 3 3"),
    "分流": _rag_icon("M12 21v-7L5 7m0 5V7h5 M12 14l7-7m-5 0h5v5"),
    "恢复默认": _rag_icon("M3 4v6h6 M3 10a9 9 0 1 1 2 8"),
    "配置": _rag_icon("M3 7h4m4 0h10M3 17h10m4 0h4M7 5h4v4H7zM13 15h4v4h-4z"),
    "chunks": _rag_icon("M3 4h18v6H3z M3 14h18v6H3z"),
    "关闭": _rag_icon("M5 5l14 14M19 5 5 19"),
    "md": _rag_icon("M2 5h20v14H2z M6 15V9l3 4 3-4v6 M17 9v6m-2-2 2 2 2-2"),
}
def _menu_trigger(label: str) -> str:
    return f'<summary aria-label="{label}" title="{label}">{_ICONS[label]}</summary>'
def _render_rag_row(title: str, identifier: str, body: str, tags: str, *, checkbox: str = "") -> str:
    summary = f'{tags}<span>{_esc(title)}</span>'
    if identifier and identifier != title:
        summary += f' <span class="rag-inline-meta">· {_esc(identifier)}</span>'
    select = f'<label class="rag-row-checkbox">{checkbox}</label>' if checkbox else ""
    return f'<article class="rag-doc-row">{select}{compact_item(summary, body)}</article>'
def _render_create_action(key: str, label: str, href: str) -> str:
    safe_href = _esc(href)
    return action_dialog(
        f"rag-create-{key}",
        f"+ {label}",
        '<div class="panel-note" role="status" data-editor-status></div>'
        f'<div data-rag-create-url="{safe_href}">'
        f'<a class="button button--quiet" href="{safe_href}">打开独立编辑页</a></div>',
        title=label,
    )
def _render_rag_editor_page(body: str, *, title: str, back_href: str) -> str:
    return (
        '<div class="rag-panel-actions">'
        f'<a class="button button--quiet" href="{_esc(back_href)}">返回知识与规则库</a>'
        + action_dialog(
            "rag-markdown-editor", "打开编辑器",
            f'<div class="dashboard-grid">{body}</div>',
            title=title,
            opened=True,
        )
        + "</div>"
    )
def _render_previews(
    row_id: str, title: str, raw_markdown: str, edit_href: str, *,
    meta: str = "", chunks: Sequence[RagChunkCard] | None = None, chunk_label: str = "查看分块卡片",
) -> str:
    edit = (
        f'<a href="{edit_href}" data-rag-edit aria-haspopup="dialog" aria-label="编辑此文档" title="编辑此文档">{_ICONS["编辑"]}</a>'
        if edit_href else ""
    )
    controls = (
        f'<div class="rag-md-actions">{edit}'
        f'<button type="button" data-action-close aria-label="关闭" title="关闭">{_ICONS["关闭"]}</button></div>'
    )
    info = f'<div class="rag-md-pane-bar"><span class="rag-inline-meta">{_esc(meta)}</span></div>' if meta else ""
    markdown = action_dialog(
        f"rag-{row_id}-md", "查看原始 Markdown",
        f'{info}<pre class="rag-md-pre">\n{_esc(raw_markdown)}</pre>',
        title=f"查看原始 Markdown · {title}", icon_svg=_ICONS["md"], header_controls=controls,
    )
    if chunks is None:
        return markdown
    label = f"{chunk_label}（{len(chunks)} 张）"
    return action_dialog(
        f"rag-{row_id}-chunks", label, _render_chunk_cards(chunks), title=f"{label} · {title}", icon_svg=_ICONS["chunks"],
    ) + markdown
def _render_chunk_cards(chunks: Sequence[RagChunkCard]) -> str:
    if not chunks:
        return '<p class="rag-empty">暂无切块内容。</p>'
    items: list[str] = []
    for card in chunks:
        items.append(
            '<article class="rag-chunk-item">'
            '<div class="rag-chunk-head">'
            f'<span class="rag-chunk-path"><span class="rag-chunk-idx">#{card.index}</span>{_esc(card.header_path)}</span>'
            f'<span class="rag-tab-count">{card.char_count:,} 字</span>'
            "</div>"
            f'<p class="rag-chunk-text">{_esc(card.text)}</p>'
            "</article>"
        )
    return f'<div class="rag-chunk-grid">{"".join(items)}</div>'
def _matches_query(query_lower: str, *fields: str) -> bool:
    if not query_lower:
        return True
    return any(query_lower in (field or "").lower() for field in fields)
def _render_filter_test_result_inner(test_result: Mapping[str, Any] | None) -> str:
    if not test_result:
        return ""
    if not test_result.get("ok"):
        errs = test_result.get("validation_errors") or ["试测失败"]
        err_text = "；".join(str(item) for item in errs)
        return f'<div class="rag-tester-error">草稿校验未通过：{_esc(err_text)}</div>'
    draft_note = (
        '<p class="rag-inline-meta">已实时应用当前编辑区未保存草稿（不写入磁盘或数据库）。</p>'
        if test_result.get("draft_applied")
        else ""
    )
    closing_label = "是 (true)" if test_result.get("is_closing_ack") else "否 (false)"
    pairs = (
        ("分流分类", str(test_result.get("category") or "-")),
        ("命中原因", str(test_result.get("reason") or "-")),
        ("结案致谢 (is_closing_ack)", closing_label),
        ("规范化文本", str(test_result.get("normalized_text") or "(空)")),
    )
    cards = "".join(
        f'<div class="rag-tester-kv"><span class="rag-tester-k">{_esc(k)}</span>'
        f'<code class="rag-tester-v">{_esc(v)}</code></div>'
        for k, v in pairs
    )
    return f'{draft_note}<div class="rag-tester-grid">{cards}</div>'
def _render_filter_tester_panel(
    *,
    title: str = "实时消息分流试测面板",
    sample_text: str = "",
    test_result: Mapping[str, Any] | None = None,
    draft_source_id: str = "",
    return_tab: str = "filters",
) -> str:
    draft_attr = f' data-filter-draft-source="{_esc(draft_source_id)}"' if draft_source_id else ""
    result_inner = _render_filter_test_result_inner(test_result)
    result_hidden = "" if result_inner else " hidden"
    btn_label = "使用当前草稿试测" if draft_source_id else "试测分流"
    return (
        '<div class="rag-tester-box">'
        f'<p class="rag-tester-title">{_esc(title)}</p>'
        f'<form class="rag-tester-form" method="post" action="/dashboard/admin/rag/filters/test" '
        f'data-filter-tester-form="1"{draft_attr}>'
        f'<input type="hidden" name="tab" value="{_esc(return_tab)}">'
        '<input type="hidden" name="msg_type" value="text">'
        f'<input class="rag-tester-input" type="text" name="sample_text" value="{_esc(sample_text)}" '
        'placeholder="输入读者消息试测，如：借一本消防急救的书 / 有人晕倒了 / 好的谢谢" required>'
        f'<button class="button button--secondary button--xs" type="submit">{_esc(btn_label)}</button>'
        "</form>"
        f'<div class="rag-tester-result" data-filter-tester-result="1" aria-live="polite"{result_hidden}>'
        f"{result_inner}"
        "</div>"
        "</div>"
    )
def _summarize_policy_doc(doc: PolicyDocument) -> str:
    cfg = doc.config if isinstance(doc.config, Mapping) else {}
    pid = doc.policy_id
    if pid == "learned_guardrails":
        pattern_total = (
            len(cfg.get("personal_case_patterns") or ())
            + len(cfg.get("hard_safety_block_patterns") or ())
            + len(cfg.get("incident_or_error_block_patterns") or ())
        )
        return (
            f"词长 {cfg.get('min_pattern_len', 2)}–{cfg.get('max_pattern_len', 18)} · "
            f"正则上限 {cfg.get('max_regex_len', 120)} · 拦截词组 {pattern_total} 条"
        )
    if pid == "preset_and_redaction_guardrails":
        return (
            f"馆方电话 {len(cfg.get('official_phone_patterns') or ())} · "
            f"官方邮箱 {len(cfg.get('official_emails') or ())} · "
            f"个案词 {len(cfg.get('one_off_phrases') or ())} 条"
        )
    if pid == "article_cleaning_rules":
        return (
            f"噪音正则 {len(cfg.get('chrome_patterns') or ())} · "
            f"编校署名 {len(cfg.get('unambiguous_credit_roles') or ())} · "
            f"口语后缀 {len(cfg.get('casual_paren_fillers') or ())} 词"
        )
    if pid == "site_branding":
        return (
            f"站点：{cfg.get('site_name', '图书馆智能客服')} · "
            f"机构：{cfg.get('organization_name', '汕头大学图书馆')}"
        )
    pattern_count = sum(
        len(v)
        for k, v in cfg.items()
        if (k == "patterns" or str(k).endswith("_patterns")) and isinstance(v, (list, tuple))
    )
    if pattern_count:
        return f"{len(cfg)} 项配置 · {pattern_count} 条正则"
    return f"{len(cfg)} 项配置"
