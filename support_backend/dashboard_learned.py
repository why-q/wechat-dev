"""Server-rendered HTML & scoped CSS for unified Templates & Learned Lexicon UI."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import html

from .learned_rules import LearnedRule, TargetTemplate

_STATUS_META: dict[str, tuple[str, str]] = {
    "candidate": ("待审核", "ochre"),
    "active": ("已生效", "good"),
    "revoked": ("已停用", "muted"),
    "denylisted": ("已拉黑", "urgent"),
}

_SOURCE_LABELS: dict[str, str] = {
    "captured": "模型捕获",
    "auto_promoted": "自动晋升 (≥2人)",
    "human_approved": "馆员批准",
}

LEARNED_RESULT_NOTICES: dict[str, tuple[str, str]] = {
    "created": ("词条已绑定到目标模板并热加载生效。", "info"),
    "approved": ("规则已批准并热重载生效。", "info"),
    "rejected": ("规则已加入黑名单，后续不再自动提议。", "info"),
    "revoked": ("规则已停用并从内存热卸载。", "info"),
    "tpl-saved": ("模板内容已保存并实时热重载生效。", "info"),
    "tpl-reset": ("内置模板已恢复为系统默认话术并热重载生效。", "info"),
    "tpl-too-long": ("保存失败：模板正文超过微信客服消息 1800 UTF-8 字节上限。", "error"),
    "tpl-no-dir": ("保存失败：未配置动态模板目录（SUPPORT_DYNAMIC_PRESETS_DIR）。", "error"),
    "conflict": ("保存失败：该表达或正则已绑定到其他模板，请先停用冲突规则或修改表达。", "error"),
    "missing-preset": ("操作失败：目标 1.* 固定模板不存在或已下线，请重新选择有效模板。", "error"),
    "not-found": ("未找到对应的学习规则。", "error"),
    "invalid": ("操作失败：请检查词条长度、模板内容或正则格式（正则须以 ^ 开头、$ 结尾且禁止 .*）。", "error"),
}

LEARNED_EXTRA_CSS = """
.learned-toolbar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 10px 14px;
  margin-bottom: 14px;
}
.learned-filter-form {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  margin: 0;
}
.learned-filter-select {
  width: auto;
  min-width: 120px;
  min-height: 30px;
  padding: 3px 10px;
  font-size: 12.5px;
}
.learned-summary-strip {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 10px;
  font-size: 12.5px;
  color: var(--muted);
  font-variant-numeric: tabular-nums;
}
.learned-summary-strip strong {
  color: var(--ink);
  font-weight: 600;
}
.learned-template-head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  padding-bottom: 10px;
  border-bottom: 1px solid var(--rule);
}
.learned-template-title {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
}
.learned-template-title h2 {
  margin: 0;
  font-size: 15.5px;
  font-weight: 600;
}
.learned-template-id {
  font-family: var(--font-mono, monospace);
  font-size: 12px;
  color: var(--muted);
}
.learned-reply-preview {
  margin: 10px 0 6px;
  font-size: 13px;
  color: var(--muted);
  line-height: 1.55;
}
.learned-template-drawers {
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.learned-reply-body {
  margin-top: 8px;
  padding: 10px 12px;
  border-radius: var(--radius-small, 6px);
  border: 1px solid var(--rule);
  background: var(--surface-tint);
  font-size: 13px;
  line-height: 1.6;
  white-space: pre-wrap;
  color: var(--ink);
}
.learned-baseline-chips {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
  margin-top: 10px;
}
.learned-chip {
  display: inline-flex;
  align-items: center;
  padding: 2px 8px;
  border-radius: 999px;
  border: 1px solid var(--rule);
  background: var(--surface);
  font-size: 12px;
  color: var(--muted);
}
.learned-chip-label {
  font-size: 12px;
  color: var(--muted);
}
.learned-template-edit-form {
  display: flex;
  flex-direction: column;
  gap: 10px;
  margin-top: 8px;
  padding: 12px 14px;
  border-radius: var(--radius-small, 6px);
  border: 1px solid var(--rule);
  background: var(--surface-tint);
}
.learned-template-edit-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(220px, 1fr));
  gap: 10px;
}
.learned-template-edit-form label {
  display: flex;
  flex-direction: column;
  gap: 4px;
  font-size: 12px;
  color: var(--muted);
}
.learned-template-edit-form .form-control {
  min-height: 32px;
  padding: 5px 10px;
}
.learned-template-edit-form textarea.form-control {
  min-height: 84px;
}
.learned-template-edit-bar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding-top: 4px;
}
.learned-template-reset-form {
  margin: 0;
}
.learned-rule-list {
  display: flex;
  flex-direction: column;
  margin-top: 10px;
  border-top: 1px solid var(--rule);
}
.learned-rule-row {
  display: flex;
  flex-wrap: wrap;
  align-items: flex-start;
  justify-content: space-between;
  gap: 10px 14px;
  padding: 10px 0;
  border-bottom: 1px solid var(--rule);
}
.learned-rule-row:last-child {
  border-bottom: none;
  padding-bottom: 2px;
}
.learned-rule-main {
  flex: 1 1 320px;
  min-width: 0;
}
.learned-rule-pattern {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 7px;
}
.learned-pattern-code {
  padding: 2px 8px;
  border-radius: 5px;
  border: 1px solid var(--rule);
  background: var(--surface-tint);
  font-family: var(--font-mono, monospace);
  font-size: 13px;
  color: var(--ink);
  word-break: break-all;
}
.learned-rule-meta {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 10px;
  margin-top: 5px;
  font-size: 12px;
  color: var(--muted);
  font-variant-numeric: tabular-nums;
}
.learned-rule-actions {
  display: flex;
  flex-wrap: wrap;
  align-items: flex-start;
  justify-content: flex-end;
  gap: 6px;
  margin-left: auto;
}
.learned-rule-actions form {
  margin: 0;
}
.learned-edit-box {
  display: inline-block;
}
.learned-edit-box > summary {
  list-style: none;
  cursor: pointer;
}
.learned-edit-box > summary::-webkit-details-marker {
  display: none;
}
.learned-inline-form {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  margin-top: 8px;
  padding: 10px 12px;
  border-radius: var(--radius-small, 6px);
  border: 1px solid var(--rule);
  background: var(--surface-tint);
}
.learned-inline-form .form-control {
  width: auto;
  min-height: 30px;
  padding: 3px 10px;
  font-size: 12.5px;
}
.learned-inline-form input[type="text"].form-control {
  flex: 1 1 200px;
  min-width: 190px;
}
.learned-add-bar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  margin-top: 12px;
  padding: 8px 10px;
  border-radius: var(--radius-small, 6px);
  border: 1px solid var(--rule);
  background: var(--surface-tint);
  transition: border-color 150ms var(--ease);
}
.learned-add-bar:focus-within {
  border-color: var(--green);
}
.learned-add-bar-label {
  font-size: 12px;
  font-weight: 550;
  color: var(--muted);
  white-space: nowrap;
}
.learned-add-bar select.form-control {
  width: auto;
  min-height: 30px;
  padding: 3px 8px;
  font-size: 12.5px;
}
.learned-add-bar input[type="text"].form-control {
  flex: 1 1 220px;
  min-width: 180px;
  min-height: 30px;
  padding: 3px 10px;
  font-size: 13px;
}
.learned-empty-inline {
  margin: 10px 0 0;
  padding-top: 10px;
  border-top: 1px solid var(--rule);
  font-size: 12.5px;
  color: var(--muted);
}
.learned-cli-footer {
  margin-top: 14px;
  font-size: 12px;
  color: var(--muted);
}
.learned-cli-footer code {
  padding: 1px 6px;
  border-radius: 4px;
  background: var(--surface-tint);
  border: 1px solid var(--rule);
}
"""


def _truncate_line(text: str, limit: int = 96) -> str:
    flat = " ".join((text or "").split())
    if len(flat) <= limit:
        return flat
    return flat[: limit - 1] + "…"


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
    preset_opts: list[str] = []
    builtin_opts: list[str] = []
    for tpl in templates:
        key = tpl.target_key
        sel = " selected" if key == selected_key else ""
        label = f"{tpl.title} ({tpl.target_id})" if tpl.target_kind == "preset" else tpl.title
        opt = f'<option value="{html.escape(key)}"{sel}>{html.escape(label)}</option>'
        if tpl.is_builtin:
            builtin_opts.append(opt)
        else:
            preset_opts.append(opt)
    if preset_opts:
        parts.append(f'<optgroup label="1. 固定答案模板">{"".join(preset_opts)}</optgroup>')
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
    target_options = _render_target_options(templates, selected_key=tpl_key)

    actions: list[str] = []
    if rule.status in ("candidate", "revoked"):
        actions.append(
            f'<form method="post" action="/dashboard/admin/learned-rules/{rule.rule_id}/approve">'
            f"{hidden_ret}"
            '<button type="submit" class="button button--xs">批准生效</button>'
            "</form>"
        )
        actions.append(
            '<details class="learned-edit-box">'
            '<summary class="button button--quiet button--xs">编辑 / 换模板</summary>'
            f'<form method="post" action="/dashboard/admin/learned-rules/{rule.rule_id}/approve" class="learned-inline-form">'
            f"{hidden_ret}"
            f'<select name="target_key" class="form-control" aria-label="目标模板">{target_options}</select>'
            '<select name="match_type" class="form-control" aria-label="匹配模式">'
            f'<option value="exact"{" selected" if rule.match_type == "exact" else ""}>精确整句</option>'
            f'<option value="regex"{" selected" if rule.match_type == "regex" else ""}>锚定正则 ^...$</option>'
            "</select>"
            f'<input type="text" name="normalized_pattern" class="form-control" value="{html.escape(rule.normalized_pattern)}" required>'
            '<button type="submit" class="button button--xs">保存并生效</button>'
            "</form>"
            "</details>"
        )
        actions.append(
            f'<form method="post" action="/dashboard/admin/learned-rules/{rule.rule_id}/reject">'
            f"{hidden_ret}"
            '<button type="submit" class="button button--danger-quiet button--xs">拉黑</button>'
            "</form>"
        )
    elif rule.status == "active":
        actions.append(
            '<details class="learned-edit-box">'
            '<summary class="button button--quiet button--xs">编辑 / 换模板</summary>'
            f'<form method="post" action="/dashboard/admin/learned-rules/{rule.rule_id}/approve" class="learned-inline-form">'
            f"{hidden_ret}"
            f'<select name="target_key" class="form-control" aria-label="目标模板">{target_options}</select>'
            '<select name="match_type" class="form-control" aria-label="匹配模式">'
            f'<option value="exact"{" selected" if rule.match_type == "exact" else ""}>精确整句</option>'
            f'<option value="regex"{" selected" if rule.match_type == "regex" else ""}>锚定正则 ^...$</option>'
            "</select>"
            f'<input type="text" name="normalized_pattern" class="form-control" value="{html.escape(rule.normalized_pattern)}" required>'
            '<button type="submit" class="button button--xs">更新热重载</button>'
            "</form>"
            "</details>"
        )
        actions.append(
            f'<form method="post" action="/dashboard/admin/learned-rules/{rule.rule_id}/revoke">'
            f"{hidden_ret}"
            '<button type="submit" class="button button--danger-quiet button--xs">停用卸载</button>'
            "</form>"
        )
    elif rule.status == "denylisted":
        actions.append(
            f'<form method="post" action="/dashboard/admin/learned-rules/{rule.rule_id}/approve">'
            f"{hidden_ret}"
            '<button type="submit" class="button button--quiet button--xs">重新启用</button>'
            "</form>"
        )

    return (
        '<div class="learned-rule-row">'
        '<div class="learned-rule-main">'
        '<div class="learned-rule-pattern">'
        f'<code class="learned-pattern-code">{html.escape(rule.normalized_pattern)}</code>'
        f'<span class="badge {st_cls}">{html.escape(st_label)}</span>'
        f'<span class="badge {type_cls}">{html.escape(type_label)}</span>'
        f"{tpl_badge}{orphan_badge}"
        "</div>"
        f'<div class="learned-rule-meta">{meta_html}</div>'
        "</div>"
        f'<div class="learned-rule-actions">{"".join(actions)}</div>'
        "</div>"
    )


def _render_template_card(
    tpl: TargetTemplate,
    *,
    rules: Sequence[LearnedRule],
    all_templates: Sequence[TargetTemplate],
    template_map: Mapping[str, TargetTemplate],
    return_query: str,
) -> str:
    cand_n = sum(1 for r in rules if r.status == "candidate")
    active_n = sum(1 for r in rules if r.status == "active")
    base_n = len(tpl.static_tokens)

    kind_badge = (
        '<span class="badge good">1. 固定模板</span>'
        if not tpl.is_builtin
        else '<span class="badge muted">内置模板</span>'
    )
    count_badges: list[str] = []
    if tpl.is_overridden:
        count_badges.append(
            '<span class="badge ochre">已自定义</span>'
            if tpl.is_builtin
            else '<span class="badge muted">动态覆盖</span>'
        )
    if cand_n > 0:
        count_badges.append(f'<span class="badge ochre">待审 {cand_n}</span>')
    count_badges.append(f'<span class="badge good">热词 {active_n}</span>')
    if base_n > 0:
        count_badges.append(f'<span class="badge muted">基线 {base_n}</span>')

    id_span = (
        f'<span class="learned-template-id">{html.escape(tpl.target_id)}</span>'
        if tpl.target_kind == "preset"
        else ""
    )
    hidden_ret = f'<input type="hidden" name="return_query" value="{html.escape(return_query)}">'

    preview_excerpt = _truncate_line(tpl.reply_preview, 96)
    baseline_html = ""
    if tpl.static_tokens:
        chips = "".join(
            f'<span class="learned-chip">{html.escape(tok)}</span>'
            for tok in tpl.static_tokens[:24]
        )
        more = (
            f'<span class="learned-chip">+{len(tpl.static_tokens) - 24}</span>'
            if len(tpl.static_tokens) > 24
            else ""
        )
        baseline_html = (
            '<div class="learned-baseline-chips">'
            '<span class="learned-chip-label">基线词：</span>'
            f"{chips}{more}"
            "</div>"
        )

    edit_drawer = ""
    if tpl.editable:
        if tpl.target_kind == "preset":
            aliases_text = "\n".join(tpl.static_tokens)
            edit_fields = (
                '<div class="learned-template-edit-grid">'
                f'<label>模板标题<input type="text" name="title" class="form-control" value="{html.escape(tpl.title)}" required></label>'
                f'<label>适用条件<input type="text" name="applicability" class="form-control" value="{html.escape(tpl.applicability)}"></label>'
                "</div>"
                f'<label>基线精确别名（每行一条）<textarea name="aliases" class="form-control">{html.escape(aliases_text)}</textarea></label>'
                f'<label>回复正文（不超过 1800 UTF-8 字节）<textarea name="body" class="form-control" required>{html.escape(tpl.reply_preview)}</textarea></label>'
            )
            reset_html = ""
        else:
            edit_fields = (
                f'<label>内置模板回复正文（不超过 1800 UTF-8 字节）'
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
        edit_drawer = (
            '<details class="queue-details">'
            "<summary>编辑模板正文与配置</summary>"
            '<div class="learned-template-edit-form">'
            '<form method="post" action="/dashboard/admin/learned-rules/templates/edit">'
            f"{hidden_ret}"
            f'<input type="hidden" name="target_key" value="{html.escape(tpl.target_key)}">'
            f"{edit_fields}"
            '<div class="learned-template-edit-bar">'
            '<span class="learned-chip-label">保存后立即热重载生效</span>'
            '<button type="submit" class="button button--xs">保存模板</button>'
            "</div>"
            "</form>"
            f"{reset_html}"
            "</div>"
            "</details>"
        )

    reply_details = (
        f'<p class="learned-reply-preview">回复预览：{html.escape(preview_excerpt)}</p>'
        '<div class="learned-template-drawers">'
        '<details class="queue-details">'
        "<summary>展开完整模板正文与基线词库</summary>"
        f'<div class="learned-reply-body">{html.escape(tpl.reply_preview)}</div>'
        f"{baseline_html}"
        "</details>"
        f"{edit_drawer}"
        "</div>"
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
        list_html = '<p class="learned-empty-inline">该模板当前筛选下暂无自学习词条，可直接在下方添加触发词或正则。</p>'

    add_bar = (
        '<form method="post" action="/dashboard/admin/learned-rules/create" class="learned-add-bar">'
        f"{hidden_ret}"
        f'<input type="hidden" name="target_key" value="{html.escape(tpl.target_key)}">'
        '<span class="learned-add-bar-label">添加触发词</span>'
        '<select name="match_type" class="form-control" aria-label="匹配模式">'
        '<option value="exact" selected>精确整句</option>'
        '<option value="regex">锚定正则 ^...$</option>'
        "</select>"
        f'<input type="text" name="pattern" class="form-control" placeholder="输入绑定到「{html.escape(tpl.title)}」的词条或 ^...$ 正则" required>'
        '<button type="submit" class="button button--xs">+ 添加生效</button>'
        "</form>"
    )

    return (
        '<section class="panel panel--span-12">'
        '<div class="learned-template-head">'
        '<div class="learned-template-title">'
        f"{kind_badge}<h2>{html.escape(tpl.title)}</h2>{id_span}{''.join(count_badges)}"
        "</div>"
        "</div>"
        f"{reply_details}"
        f"{list_html}"
        f"{add_bar}"
        "</section>"
    )


def render_learned_rules_page(
    *,
    rules: Sequence[LearnedRule],
    templates: Sequence[TargetTemplate],
    summary: Mapping[str, int],
    active_status: str = "all",
    active_view: str = "by_template",
    selected_target_key: str = "",
    notice: tuple[str, str] | None = None,
    base_url: str = "/dashboard/presets",
    embedded_tab: str = "",
) -> str:
    """Render the body HTML for templates + learned lexicon management (zero duplicate tab bars)."""
    safe_view = active_view if active_view in {"by_template", "list"} else "by_template"
    safe_status = (
        active_status
        if active_status in {"candidate", "active", "revoked", "denylisted", "all"}
        else ("all" if safe_view == "by_template" else "candidate")
    )
    template_map = {tpl.target_key: tpl for tpl in templates}
    valid_target_key = selected_target_key if selected_target_key in template_map else ""

    def _build_query(*, status: str = safe_status, target: str = valid_target_key) -> str:
        params: list[str] = []
        if embedded_tab:
            params.append(f"tab={embedded_tab}")
        else:
            params.append(f"view={safe_view}")
        params.append(f"status={status}")
        if target:
            params.append(f"target={target}")
        return "&".join(params)

    return_query = _build_query()

    notice_html = ""
    if notice is not None:
        msg, kind = notice
        cls = "form-notice form-notice--error" if kind == "error" else "form-notice"
        notice_html = f'<div class="{cls}" role="status">{html.escape(msg)}</div>'

    cand_cnt = int(summary.get("candidate", 0))
    active_cnt = int(summary.get("active", 0))
    total_hits = int(summary.get("total_hits", 0))
    blocked_cnt = int(summary.get("revoked", 0)) + int(summary.get("denylisted", 0))
    total_all = cand_cnt + active_cnt + blocked_cnt

    hidden_tab_input = (
        f'<input type="hidden" name="tab" value="{html.escape(embedded_tab)}">'
        if embedded_tab
        else f'<input type="hidden" name="view" value="{safe_view}">'
    )

    if safe_view == "by_template":
        # Compact single-line filter toolbar + inline summary (no duplicate tab bar, templates immediately visible).
        toolbar_html = (
            '<div class="learned-toolbar">'
            f'<form method="get" action="{html.escape(base_url)}" class="learned-filter-form">'
            f"{hidden_tab_input}"
            f'<select name="target" class="form-control learned-filter-select" aria-label="按目标模板筛选">'
            f"{_render_target_options(templates, selected_key=valid_target_key, include_all=True)}</select>"
            f'<select name="status" class="form-control learned-filter-select" aria-label="按词条状态筛选">'
            f"{_render_status_options(safe_status, summary)}</select>"
            '<button type="submit" class="button button--quiet button--xs">筛选</button>'
            "</form>"
            '<div class="learned-summary-strip">'
            f"<span>模板 <strong>{len(templates)}</strong></span>"
            f"<span>热词 <strong>{active_cnt}</strong></span>"
            f"<span>待审 <strong>{cand_cnt}</strong></span>"
            f"<span>累计命中 <strong>{total_hits}</strong> 次</span>"
            "</div>"
            "</div>"
        )
        metric_html = ""
    else:
        metric_html = (
            '<section class="metric-strip" aria-label="自学习词库核心指标">'
            '<div class="metric">'
            '<div class="metric-top"><span class="metric-label">待审核候选</span></div>'
            f'<div class="metric-mid"><span class="metric-value">{cand_cnt}</span><span class="metric-unit">条</span></div>'
            '<div class="metric-note">低置信度或单次命中待馆员确认</div>'
            "</div>"
            '<div class="metric">'
            '<div class="metric-top"><span class="metric-label">已生效热加载</span></div>'
            f'<div class="metric-mid"><span class="metric-value">{active_cnt}</span><span class="metric-unit">条</span></div>'
            f'<div class="metric-note">对应 {len(templates)} 个可用回复模板</div>'
            "</div>"
            '<div class="metric">'
            '<div class="metric-top"><span class="metric-label">累计前置命中</span></div>'
            f'<div class="metric-mid"><span class="metric-value">{total_hits}</span><span class="metric-unit">次</span></div>'
            '<div class="metric-note">零延迟直返，免调用决策模型</div>'
            "</div>"
            '<div class="metric">'
            '<div class="metric-top"><span class="metric-label">已停用 / 拉黑</span></div>'
            f'<div class="metric-mid"><span class="metric-value">{blocked_cnt}</span><span class="metric-unit">条</span></div>'
            '<div class="metric-note">审计标误判自动熔断卸载</div>'
            "</div>"
            "</section>"
        )
        # Native Reading Room segmented pill filter (`.case-filter-toggle`), visually distinct from top `.view-tabs`.
        status_pills = [
            ("candidate", f"待审核 {cand_cnt}"),
            ("active", f"已生效 {active_cnt}"),
            ("revoked", f"已停用 {int(summary.get('revoked', 0))}"),
            ("denylisted", f"已拉黑 {int(summary.get('denylisted', 0))}"),
            ("all", f"全部 {total_all}"),
        ]
        pill_links = []
        for key, label in status_pills:
            cur = ' aria-current="true"' if key == safe_status else ""
            href = f"{base_url}?{_build_query(status=key)}"
            pill_links.append(f'<a href="{href}"{cur}>{html.escape(label)}</a>')

        toolbar_html = (
            '<div class="learned-toolbar">'
            f'<div class="case-filter-toggle" role="group" aria-label="规则状态筛选">{"".join(pill_links)}</div>'
            f'<form method="get" action="{html.escape(base_url)}" class="learned-filter-form">'
            f"{hidden_tab_input}"
            f'<input type="hidden" name="status" value="{safe_status}">'
            f'<select name="target" class="form-control learned-filter-select" aria-label="按目标模板筛选">'
            f"{_render_target_options(templates, selected_key=valid_target_key, include_all=True)}</select>"
            '<button type="submit" class="button button--quiet button--xs">筛选</button>'
            "</form>"
            "</div>"
        )

    if safe_view == "by_template":
        rules_by_key: dict[str, list[LearnedRule]] = {}
        orphan_rules: list[LearnedRule] = []
        for rule in rules:
            rkey = f"{rule.target_kind}:{rule.target_id}"
            if rkey in template_map:
                rules_by_key.setdefault(rkey, []).append(rule)
            else:
                orphan_rules.append(rule)

        visible_templates = (
            [template_map[valid_target_key]]
            if valid_target_key
            else list(templates)
        )
        if not valid_target_key:
            visible_templates.sort(
                key=lambda t: (
                    0 if any(r.status == "candidate" for r in rules_by_key.get(t.target_key, ())) else 1,
                    0 if rules_by_key.get(t.target_key) else 1,
                    1 if t.is_builtin else 0,
                    t.title,
                )
            )
        cards: list[str] = []
        if orphan_rules and not valid_target_key:
            orphan_rows = "".join(
                _render_rule_row(
                    r,
                    templates=templates,
                    template_map=template_map,
                    show_template_badge=True,
                    return_query=return_query,
                )
                for r in orphan_rules
            )
            cards.append(
                '<section class="panel panel--span-12">'
                '<div class="panel-head"><div class="panel-head-title">'
                '<span class="badge urgent">关联模板已下线</span>'
                "<h2>待重绑定 / 清理词条</h2>"
                "</div></div>"
                '<p class="panel-note">以下词条指向的 1.* 固定模板已不存在，运行时已自动跳过，建议重新绑定到有效模板或停用。</p>'
                f'<div class="learned-rule-list">{orphan_rows}</div>'
                "</section>"
            )
        for tpl in visible_templates:
            cards.append(
                _render_template_card(
                    tpl,
                    rules=rules_by_key.get(tpl.target_key, ()),
                    all_templates=templates,
                    template_map=template_map,
                    return_query=return_query,
                )
            )
        body_html = f'<div class="dashboard-grid">{"".join(cards)}</div>'
    else:
        if not rules:
            body_html = (
                '<div class="dashboard-grid">'
                '<section class="panel panel--span-12">'
                '<p class="panel-note">当前筛选条件下暂无自学习词条记录。</p>'
                "</section></div>"
            )
        else:
            rows_html = "".join(
                _render_rule_row(
                    r,
                    templates=templates,
                    template_map=template_map,
                    show_template_badge=True,
                    return_query=return_query,
                )
                for r in rules
            )
            body_html = (
                '<div class="dashboard-grid">'
                '<section class="panel panel--span-12">'
                f'<div class="learned-rule-list">{rows_html}</div>'
                "</section></div>"
            )

    cli_tip = (
        '<p class="learned-cli-footer">'
        "回写命令：<code>python -m support_backend export-learned-rules --dry-run</code>"
        "（可将已生效 1.* 词条同步回写至模板 <code>aliases</code> 与词库 JSON）"
        "</p>"
    )

    return f"{notice_html}{metric_html}{toolbar_html}{body_html}{cli_tip}"
