from __future__ import annotations

from collections import Counter
from collections.abc import (
    Mapping,
    Sequence,
)
import html
from urllib.parse import quote
from .dashboard_controls import action_dialog
from support_backend.learned_rules import (
    LearnedRule,
    TargetTemplate,
)
from .dashboard_learned_common import (
    _EDIT_ICON,
    _SOURCE_LABELS,
    _STATUS_META,
    _action_row,
    _icon,
)

def _format_confidence(rule: LearnedRule) -> str:
    if rule.min_confidence is None and rule.max_confidence is None:
        return "手工添加"
    lo = rule.min_confidence if rule.min_confidence is not None else rule.max_confidence
    hi = rule.max_confidence if rule.max_confidence is not None else rule.min_confidence
    assert lo is not None and hi is not None
    if abs(hi - lo) < 0.005:
        return f"置信度 {hi:.2f}"
    return f"置信度 {lo:.2f}–{hi:.2f}"
def _render_target_options(
    templates: Sequence[TargetTemplate],
    *,
    selected_key: str,
    include_all: bool = False,
) -> str:
    parts: list[str] = []
    if include_all:
        sel = " selected" if not selected_key else ""
        parts.append(f'<option value=""{sel}>全部模板</option>')
    title_counts = Counter(tpl.title for tpl in templates)
    preset_opts: list[str] = []
    builtin_opts: list[str] = []
    for tpl in templates:
        key = tpl.target_key
        sel = " selected" if key == selected_key else ""
        label = (
            f"{tpl.title} ({tpl.target_id})"
            if tpl.target_kind == "preset" and title_counts[tpl.title] > 1
            else tpl.title
        )
        opt = f'<option value="{html.escape(key)}"{sel}>{html.escape(label)}</option>'
        if tpl.is_builtin:
            builtin_opts.append(opt)
        else:
            preset_opts.append(opt)
    if preset_opts:
        parts.append(f'<optgroup label="常用固定模板">{"".join(preset_opts)}</optgroup>')
    if builtin_opts:
        parts.append(f'<optgroup label="内置固定模板">{"".join(builtin_opts)}</optgroup>')
    return "".join(parts)
def _render_status_options(selected_status: str, summary: Mapping[str, int]) -> str:
    cand_cnt = int(summary.get("candidate", 0))
    active_cnt = int(summary.get("active", 0))
    revoked_cnt = int(summary.get("revoked", 0))
    deny_cnt = int(summary.get("denylisted", 0))
    total_all = cand_cnt + active_cnt + revoked_cnt + deny_cnt
    items = (
        ("all", f"全部词条 ({total_all})"),
        ("active", f"仅已生效 ({active_cnt})"),
        ("candidate", f"仅待审核 ({cand_cnt})"),
        ("revoked", f"仅已停用 ({revoked_cnt})"),
        ("denylisted", f"仅已拉黑 ({deny_cnt})"),
    )
    return "".join(
        f'<option value="{key}"{" selected" if key == selected_status else ""}>{html.escape(label)}</option>'
        for key, label in items
    )
def _render_rule_row(
    rule: LearnedRule,
    *,
    templates: Sequence[TargetTemplate],
    template_map: Mapping[str, TargetTemplate],
    show_template_badge: bool,
    return_query: str,
) -> str:
    st_label, st_cls = _STATUS_META.get(rule.status, (rule.status, "muted"))
    src_label = _SOURCE_LABELS.get(rule.source, rule.source)
    type_label = "锚定正则" if rule.match_type == "regex" else "精确整句"
    type_cls = "ochre" if rule.match_type == "regex" else "muted"

    tpl_key = f"{rule.target_kind}:{rule.target_id}"
    tpl = template_map.get(tpl_key)
    orphan_badge = (
        '<span class="badge urgent">关联模板已下线</span>'
        if rule.target_kind == "preset" and tpl is None
        else ""
    )
    tpl_badge = ""
    if show_template_badge:
        if tpl is not None:
            tpl_badge = f'<span class="badge muted">{html.escape(tpl.title)}</span>'
        else:
            tpl_badge = f'<span class="badge urgent">{html.escape(rule.target_id)}</span>'

    meta_parts = [
        f"#{rule.rule_id}",
        src_label,
        _format_confidence(rule),
        f"捕获 {rule.distinct_readers_count}人/{rule.capture_count}次",
        f"命中 {rule.hit_count}次",
    ]
    if rule.raw_example and rule.raw_example != rule.normalized_pattern:
        meta_parts.append(f"例：{rule.raw_example}")
    if rule.updated_by:
        meta_parts.append(f"操作：{rule.updated_by}")
    if rule.revoke_reason:
        meta_parts.append(f"原因：{rule.revoke_reason}")
    meta_html = "".join(f"<span>{html.escape(part)}</span>" for part in meta_parts)

    hidden_ret = f'<input type="hidden" name="return_query" value="{html.escape(return_query)}">'
    actions: list[str] = []
    save_label = ""
    if rule.status in ("candidate", "revoked"):
        actions.append(
            f'<form method="post" action="/dashboard/admin/learned-rules/{rule.rule_id}/approve">'
            f"{hidden_ret}"
            '<button type="submit" class="button learned-approve" aria-label="批准生效" title="批准生效">'
            f'{_icon("M4 12l5 5L20 6")}</button>'
            "</form>"
        )
        actions.append(
            f'<form method="post" action="/dashboard/admin/learned-rules/{rule.rule_id}/reject">'
            f"{hidden_ret}"
            '<button type="submit" class="button button--danger-quiet" aria-label="拉黑" title="拉黑">'
            f'{_icon("M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0 M6 6l12 12")}</button>'
            "</form>"
        )
        save_label = "保存并生效"
    elif rule.status == "active":
        actions.append(
            f'<form method="post" action="/dashboard/admin/learned-rules/{rule.rule_id}/revoke">'
            f"{hidden_ret}"
            '<button type="submit" class="button button--danger-quiet" aria-label="停用" title="停用">'
            f'{_icon("M8 5v14 M16 5v14")}</button>'
            "</form>"
        )
        save_label = "保存并更新"
    elif rule.status == "denylisted":
        actions.append(
            f'<form method="post" action="/dashboard/admin/learned-rules/{rule.rule_id}/approve">'
            f"{hidden_ret}"
            '<button type="submit" class="button button--quiet" aria-label="重新启用" title="重新启用">'
            f'{_icon("M6 4l14 8-14 8z")}</button>'
            "</form>"
        )

    pattern_html = html.escape(rule.normalized_pattern)
    if save_label:
        target_options = _render_target_options(templates, selected_key=tpl_key)
        regex_option = "" if rule.target_kind == "onsite" else (
            f'<option value="regex"{" selected" if rule.match_type == "regex" else ""}>锚定正则 ^...$</option>'
        )
        form_html = (
            f'<form method="post" action="/dashboard/admin/learned-rules/{rule.rule_id}/approve" class="learned-inline-form">'
            f"{hidden_ret}"
            f'<select name="target_key" class="form-control" aria-label="目标模板">{target_options}</select>'
            '<select name="match_type" class="form-control" aria-label="匹配模式">'
            f'<option value="exact"{" selected" if rule.match_type == "exact" else ""}>精确整句</option>'
            f"{regex_option}"
            "</select>"
            f'<input type="text" name="normalized_pattern" class="form-control" aria-label="词条表达" value="{pattern_html}" required>'
            f'<button type="submit" class="button button--xs">{save_label}</button>'
            "</form>"
        )
        actions.append(action_dialog(
            f"learned-rule-edit-{rule.rule_id}", "编辑 / 换模板", form_html, title=f"编辑词条 #{rule.rule_id}",
            icon_svg=_EDIT_ICON,
        ))

    badges = (
        f'<span class="badge {st_cls}">{html.escape(st_label)}</span> '
        f'<span class="badge {type_cls}">{type_label}</span> {tpl_badge}{orphan_badge}'
    )
    return _action_row(
        f"<code>{pattern_html}</code> {badges}",
        f'<div class="learned-rule-meta">{meta_html}</div>',
        "".join(actions),
    )
def _render_template_row(
    tpl: TargetTemplate,
    *,
    index: int,
    rules: Sequence[LearnedRule],
    all_templates: Sequence[TargetTemplate],
    template_map: Mapping[str, TargetTemplate],
    return_query: str,
    show_markdown_edit_links: bool = True,
) -> str:
    cand_n = sum(1 for r in rules if r.status == "candidate")
    active_n = sum(1 for r in rules if r.status == "active")
    base_n = len(tpl.static_tokens)

    kind_badge = (
        '<span class="badge good">固定模板</span>'
        if not tpl.is_builtin
        else '<span class="badge muted">内置模板</span>'
    )
    override_badge = ""
    if tpl.is_overridden:
        override_badge = (
            '<span class="badge ochre">已自定义</span>'
            if tpl.is_builtin
            else '<span class="badge muted">已在线修改</span>'
        )
    count_badges: list[str] = []
    if cand_n > 0:
        count_badges.append(f'<span class="badge ochre">待审 {cand_n}</span>')
    hot_cls = "good" if active_n > 0 else "muted"
    count_badges.append(f'<span class="badge {hot_cls}">热词 {active_n}</span>')
    if base_n > 0:
        count_badges.append(f'<span class="badge muted">基线 {base_n}</span>')

    id_span = (
        f'<span class="learned-template-id">{html.escape(tpl.target_id)}</span>'
        if tpl.target_kind == "preset"
        else ""
    )
    hidden_ret = f'<input type="hidden" name="return_query" value="{html.escape(return_query)}">'

    baseline_html = ""
    if tpl.static_tokens:
        chips = "".join(f'<span class="learned-chip">{html.escape(tok)}</span>' for tok in tpl.static_tokens)
        baseline_html = (
            '<div class="learned-baseline-chips">'
            f'<span class="learned-chip-label">基线词：</span>{chips}'
            "</div>"
        )

    edit_html = ""
    if tpl.editable:
        if tpl.target_kind == "preset":
            aliases_text = "\n".join(tpl.static_tokens)
            edit_fields = (
                '<div class="learned-template-edit-grid">'
                f'<label>模板标题<input type="text" name="title" class="form-control" value="{html.escape(tpl.title)}" required></label>'
                f'<label>适用条件<input type="text" name="applicability" class="form-control" value="{html.escape(tpl.applicability)}"></label>'
                "</div>"
                f'<label>基线精确别名（每行一条）<textarea name="aliases" class="form-control">{html.escape(aliases_text)}</textarea></label>'
                f'<label>回复正文（微信单条约 600 字以内）<textarea name="body" class="form-control" required>{html.escape(tpl.reply_preview)}</textarea></label>'
            )
            reset_html = ""
        else:
            edit_fields = (
                f'<label>内置模板回复正文（微信单条约 600 字以内）'
                f'<textarea name="body" class="form-control" required>{html.escape(tpl.reply_preview)}</textarea></label>'
            )
            reset_html = (
                '<form method="post" action="/dashboard/admin/learned-rules/templates/reset" class="learned-template-reset-form">'
                f"{hidden_ret}"
                f'<input type="hidden" name="target_key" value="{html.escape(tpl.target_key)}">'
                '<button type="submit" class="button button--danger-quiet button--xs">恢复系统默认</button>'
                "</form>"
                if tpl.is_overridden
                else ""
            )
        form_html = (
            '<div class="learned-template-edit-form">'
            '<form method="post" action="/dashboard/admin/learned-rules/templates/edit">'
            f"{hidden_ret}"
            f'<input type="hidden" name="target_key" value="{html.escape(tpl.target_key)}">'
            f"{edit_fields}"
            '<div class="learned-template-edit-bar">'
            '<span class="learned-chip-label">保存后立即生效</span>'
            '<button type="submit" class="button button--xs">保存模板</button>'
            "</div>"
            "</form>"
            f"{reset_html}"
            "</div>"
        )
        edit_html = action_dialog(
            f"learned-template-edit-{index}", "编辑模板正文与配置", form_html, title=f"编辑模板 · {tpl.title}",
            icon_svg=_EDIT_ICON,
        )

    if rules:
        rows_html = "".join(
            _render_rule_row(
                rule,
                templates=all_templates,
                template_map=template_map,
                show_template_badge=False,
                return_query=return_query,
            )
            for rule in rules
        )
        list_html = f'<div class="learned-rule-list">{rows_html}</div>'
    else:
        list_html = '<p class="learned-empty-inline">该模板当前筛选下暂无自学习词条。</p>'

    if tpl.target_kind == "onsite":
        regex_option = ""
        placeholder = "只填不含地点的完整短句"
        if not rules:
            list_html = '<p class="learned-empty-inline">暂无词条。现场处置只按整句匹配，候选词须人工批准。</p>'
    else:
        regex_option = '<option value="regex">锚定正则 ^...$</option>'
        placeholder = f"输入绑定到「{html.escape(tpl.title)}」的词条或 ^...$ 正则"
    add_form = (
        '<form method="post" action="/dashboard/admin/learned-rules/create" class="learned-add-bar">'
        f"{hidden_ret}"
        f'<input type="hidden" name="target_key" value="{html.escape(tpl.target_key)}">'
        '<select name="match_type" class="form-control" aria-label="匹配模式">'
        '<option value="exact" selected>精确整句</option>'
        f"{regex_option}"
        "</select>"
        f'<input type="text" name="pattern" class="form-control" aria-label="触发词" placeholder="{placeholder}" required>'
        '<button type="submit" class="button button--xs">添加生效</button>'
        "</form>"
    )
    add_html = action_dialog(
        f"learned-rule-add-{index}", "添加触发词", add_form, title=f"添加触发词 · {tpl.title}",
        icon_svg=_icon("M5 12h14 M12 5v14"),
    )

    md_href = ""
    if show_markdown_edit_links and tpl.editable:
        if tpl.target_kind == "preset":
            md_href = f'/dashboard/admin/rag/presets/edit?preset_id={quote(tpl.target_id, safe="")}&tab=presets'
        elif tpl.is_builtin:
            md_href = f'/dashboard/admin/rag/templates/edit?template_id={quote(tpl.target_id, safe="")}&tab=templates'

    md_edit_link = (
        f'<a class="button button--quiet" href="{md_href}" aria-label="Markdown 原文编辑" title="Markdown 原文编辑">'
        f'{_icon("M7 7l-5 5 5 5 M17 7l5 5-5 5 M14 4l-4 16")}</a>'
        if md_href else ""
    )
    title_html = html.escape(tpl.title)
    badges = f"{kind_badge} {override_badge} {' '.join(count_badges)}"
    applicability_html = (
        f'<p class="preset-applicability"><strong>适用条件：</strong>{html.escape(tpl.applicability)}</p>'
        if tpl.applicability else ""
    )
    return _action_row(
        f"<strong>{title_html}</strong> {id_span} {badges}",
        f"{applicability_html}"
        f'<div class="learned-reply-body">{html.escape(tpl.reply_preview)}</div>'
        f"{baseline_html}"
        f"{list_html}",
        f"{add_html}{edit_html}{md_edit_link}",
    )
