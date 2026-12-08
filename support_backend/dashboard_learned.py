"""Server-rendered HTML & scoped CSS for unified Templates & Learned Lexicon UI."""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
import html
from urllib.parse import quote

from .learned_rules import LearnedRule, TargetTemplate
from .shared import render_notice_html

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
    "created": ("词条已绑定到目标模板并立即生效。", "info"),
    "approved": ("规则已批准并立即生效。", "info"),
    "rejected": ("规则已加入黑名单，后续不再自动提议。", "info"),
    "revoked": ("规则已停用并立即生效。", "info"),
    "tpl-saved": ("模板内容已保存并立即生效。", "info"),
    "tpl-reset": ("内置模板已恢复为系统默认话术并立即生效。", "info"),
    "tpl-too-long": ("保存失败：模板正文超过微信单条消息字数上限（约 600 字），请精简后重试。", "error"),
    "tpl-guardrail": ("保存失败：内容包含个人隐私信息（手机号/邮箱/学号证件号）或一次性个案措辞，请脱敏改写后重试。", "error"),
    "tpl-no-dir": ("保存失败：系统尚未启用在线模板编辑功能，请联系管理员检查配置。", "error"),
    "conflict": ("保存失败：该表达或正则已绑定到其他模板，请先停用冲突规则或修改表达。", "error"),
    "missing-preset": ("操作失败：目标固定模板不存在或已下线，请重新选择有效模板。", "error"),
    "not-found": ("未找到对应的学习规则。", "error"),
    "invalid": ("操作失败：请检查词条长度、模板内容或正则格式（正则须以 ^ 开头、$ 结尾且禁止 .*）。", "error"),
}

LEARNED_EXTRA_CSS = """
.learned-toolbar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 10px 16px;
  margin-bottom: 14px;
}
.learned-toolbar--after-metrics {
  margin-top: 14px;
}
.learned-filter-form {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px 12px;
  margin: 0;
  min-width: 0;
}
.learned-filter-field {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  margin: 0;
  min-width: 0;
}
.learned-filter-label {
  font-size: 12px;
  font-weight: 550;
  color: var(--muted);
  white-space: nowrap;
}
.learned-filter-select {
  width: auto;
  min-width: 120px;
  max-width: 196px;
  height: 32px;
  min-height: 32px;
  padding: 0 10px;
  font-size: 12.5px;
  line-height: 1.3;
  flex: 0 1 auto;
}
.learned-filter-submit {
  height: 32px;
  min-height: 32px;
  padding: 0 12px;
}
.learned-filter-reset {
  font-size: 12px;
  font-weight: 550;
  color: var(--muted);
  text-decoration: none;
  padding: 4px 2px;
  white-space: nowrap;
  transition: color 150ms var(--ease);
}
@media (hover: hover) {
  .learned-filter-reset:hover {
    color: var(--ink);
  }
}
.learned-toolbar .case-filter-toggle {
  min-height: 32px;
  flex-wrap: wrap;
}
.learned-summary-strip {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px 12px;
  font-size: 12.5px;
  color: var(--muted);
  font-variant-numeric: tabular-nums;
}
.learned-summary-strip > span {
  display: inline-flex;
  align-items: baseline;
  gap: 4px;
  white-space: nowrap;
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
  gap: 8px 14px;
  padding-bottom: 10px;
  border-bottom: 1px solid var(--rule);
}
.learned-template-title {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  min-width: 0;
}
.learned-template-title h2 {
  margin: 0;
  font-size: 15.5px;
  font-weight: 600;
  color: var(--ink);
}
.learned-template-stats {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
  margin-left: auto;
}
.learned-md-link {
  font-size: 12px;
  font-weight: 550;
  color: var(--green);
  text-decoration: none;
  padding: 2px 8px;
  border-radius: var(--radius-small, 5px);
  border: 1px solid var(--green-border);
  background: var(--green-soft);
  white-space: nowrap;
}
.learned-md-link:hover {
  text-decoration: underline;
}
.learned-template-id {
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  font-size: 12px;
  color: var(--muted);
}
.learned-reply-preview {
  margin: 10px 0 8px;
  font-size: 13px;
  color: var(--body-ink);
  line-height: 1.55;
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
  overflow: hidden;
}
.learned-reply-preview-label {
  color: var(--muted);
  font-weight: 550;
  margin-right: 4px;
}
.learned-template-drawers {
  display: flex;
  flex-direction: column;
  gap: 5px;
}
.learned-reply-body {
  margin-top: 8px;
  padding: 10px 12px;
  border-radius: var(--radius-small, 5px);
  border: 1px solid var(--rule);
  background: var(--surface-tint);
  font-size: 13px;
  line-height: 1.6;
  white-space: pre-wrap;
  word-break: break-word;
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
  border-radius: var(--radius-small, 5px);
  border: 1px solid var(--rule);
  background: var(--surface-tint);
}
.learned-template-edit-form > form {
  display: flex;
  flex-direction: column;
  gap: 10px;
  margin: 0;
}
.learned-template-edit-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(220px, 1fr));
  gap: 10px;
}
.learned-template-edit-form label {
  display: flex;
  flex-direction: column;
  gap: 5px;
  font-size: 12px;
  font-weight: 550;
  color: var(--body-ink);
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
  padding-top: 8px;
  border-top: 1px solid var(--rule);
  display: flex;
  justify-content: flex-end;
}
.learned-rule-list {
  display: flex;
  flex-direction: column;
  margin-top: 12px;
  border-top: 1px solid var(--rule);
}
.panel > .learned-rule-list:first-child {
  margin-top: 0;
  border-top: none;
}
.learned-rule-row {
  display: flex;
  flex-direction: column;
  gap: 6px;
  padding: 11px 0;
  border-bottom: 1px solid var(--rule);
}
.panel > .learned-rule-list:first-child > .learned-rule-row:first-child {
  padding-top: 2px;
}
.learned-rule-row:last-child {
  border-bottom: none;
  padding-bottom: 2px;
}
.learned-rule-top {
  display: flex;
  flex-wrap: wrap;
  align-items: flex-start;
  justify-content: space-between;
  gap: 8px 14px;
}
.learned-rule-main {
  flex: 1 1 320px;
  min-width: 0;
}
.learned-rule-pattern {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px 7px;
}
.learned-pattern-code {
  padding: 2px 8px;
  border-radius: var(--radius-small, 5px);
  border: 1px solid var(--rule);
  background: var(--surface-tint);
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  font-size: 13px;
  color: var(--ink);
  word-break: break-all;
}
.learned-rule-meta {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 4px 12px;
  margin-top: 5px;
  font-size: 12px;
  color: var(--muted);
  font-variant-numeric: tabular-nums;
}
.learned-rule-actions {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: flex-end;
  gap: 6px;
  margin-left: auto;
  flex-shrink: 0;
}
.learned-rule-actions form {
  margin: 0;
}
.learned-edit-box {
  margin-top: 2px;
}
.learned-inline-form {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  margin-top: 8px;
  padding: 10px 12px;
  border-radius: var(--radius-small, 5px);
  border: 1px solid var(--rule);
  background: var(--surface-tint);
}
.learned-inline-form .form-control {
  width: auto;
  height: 32px;
  min-height: 32px;
  padding: 0 10px;
  font-size: 12.5px;
}
.learned-inline-form select.form-control {
  max-width: 196px;
}
.learned-inline-form input[type="text"].form-control {
  flex: 1 1 200px;
  min-width: 160px;
}
.learned-inline-form .button {
  height: 32px;
  min-height: 32px;
  padding: 0 12px;
}
.learned-add-bar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  margin-top: 12px;
  padding: 8px 10px;
  border-radius: var(--radius-small, 5px);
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
  min-width: 112px;
  height: 32px;
  min-height: 32px;
  padding: 0 8px;
  font-size: 12.5px;
}
.learned-add-bar input[type="text"].form-control {
  flex: 1 1 220px;
  min-width: 160px;
  height: 32px;
  min-height: 32px;
  padding: 0 10px;
  font-size: 13px;
}
.learned-add-bar .button {
  height: 32px;
  min-height: 32px;
  padding: 0 12px;
}
.learned-empty-inline {
  margin: 10px 0 0;
  padding-top: 10px;
  border-top: 1px solid var(--rule);
  font-size: 12.5px;
  color: var(--muted);
}
.learned-cli-footer {
  margin: 14px 0 0;
  font-size: 12px;
  line-height: 1.6;
  color: var(--muted);
  overflow-wrap: anywhere;
}
.learned-cli-footer code {
  padding: 1px 6px;
  border-radius: 4px;
  background: var(--surface-tint);
  border: 1px solid var(--rule);
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  font-size: 11.5px;
}
@media (max-width: 640px) {
  .learned-toolbar {
    align-items: stretch;
  }
  .learned-filter-form {
    width: 100%;
    gap: 8px;
  }
  .learned-filter-field {
    flex: 1 1 140px;
  }
  .learned-filter-select {
    flex: 1 1 110px;
    max-width: none;
    min-width: 0;
  }
  .learned-template-stats {
    margin-left: 0;
  }
  .learned-rule-actions {
    margin-left: 0;
    justify-content: flex-start;
  }
  .learned-inline-form select.form-control,
  .learned-inline-form input[type="text"].form-control {
    width: 100%;
    max-width: none;
    flex: 1 1 100%;
  }
  .learned-add-bar input[type="text"].form-control {
    flex: 1 1 100%;
    min-width: 0;
  }
}
"""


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
    target_options = _render_target_options(templates, selected_key=tpl_key)

    actions: list[str] = []
    edit_drawer_html = ""
    if rule.status in ("candidate", "revoked"):
        actions.append(
            f'<form method="post" action="/dashboard/admin/learned-rules/{rule.rule_id}/approve">'
            f"{hidden_ret}"
            '<button type="submit" class="button button--xs">批准生效</button>'
            "</form>"
        )
        actions.append(
            f'<form method="post" action="/dashboard/admin/learned-rules/{rule.rule_id}/reject">'
            f"{hidden_ret}"
            '<button type="submit" class="button button--danger-quiet button--xs">拉黑</button>'
            "</form>"
        )
        edit_drawer_html = (
            '<details class="queue-details learned-edit-box">'
            "<summary>编辑 / 换模板</summary>"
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
    elif rule.status == "active":
        actions.append(
            f'<form method="post" action="/dashboard/admin/learned-rules/{rule.rule_id}/revoke">'
            f"{hidden_ret}"
            '<button type="submit" class="button button--danger-quiet button--xs">停用</button>'
            "</form>"
        )
        edit_drawer_html = (
            '<details class="queue-details learned-edit-box">'
            "<summary>编辑 / 换模板</summary>"
            f'<form method="post" action="/dashboard/admin/learned-rules/{rule.rule_id}/approve" class="learned-inline-form">'
            f"{hidden_ret}"
            f'<select name="target_key" class="form-control" aria-label="目标模板">{target_options}</select>'
            '<select name="match_type" class="form-control" aria-label="匹配模式">'
            f'<option value="exact"{" selected" if rule.match_type == "exact" else ""}>精确整句</option>'
            f'<option value="regex"{" selected" if rule.match_type == "regex" else ""}>锚定正则 ^...$</option>'
            "</select>"
            f'<input type="text" name="normalized_pattern" class="form-control" value="{html.escape(rule.normalized_pattern)}" required>'
            '<button type="submit" class="button button--xs">保存并更新</button>'
            "</form>"
            "</details>"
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
        '<div class="learned-rule-top">'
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
        f"{edit_drawer_html}"
        "</div>"
    )


def _render_template_card(
    tpl: TargetTemplate,
    *,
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

    preview_flat = " ".join((tpl.reply_preview or "").split())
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
        edit_drawer = (
            '<details class="queue-details">'
            "<summary>编辑模板正文与配置</summary>"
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
            "</details>"
        )

    reply_details = (
        '<p class="learned-reply-preview">'
        '<span class="learned-reply-preview-label">回复预览：</span>'
        f"{html.escape(preview_flat)}"
        "</p>"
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

    md_edit_link = ""
    if show_markdown_edit_links and tpl.editable:
        if tpl.target_kind == "preset":
            md_href = f'/dashboard/admin/rag/presets/edit?preset_id={quote(tpl.target_id, safe="")}&tab=presets'
            md_edit_link = f'<a class="learned-md-link" href="{md_href}">Markdown 原文编辑</a>'
        elif tpl.is_builtin:
            md_href = f'/dashboard/admin/rag/templates/edit?template_id={quote(tpl.target_id, safe="")}&tab=templates'
            md_edit_link = f'<a class="learned-md-link" href="{md_href}">Markdown 原文编辑</a>'

    return (
        '<section class="panel panel--span-12">'
        '<div class="learned-template-head">'
        '<div class="learned-template-title">'
        f"{kind_badge}<h2>{html.escape(tpl.title)}</h2>{id_span}{override_badge}"
        "</div>"
        f'<div class="learned-template-stats">{"".join(count_badges)}{md_edit_link}</div>'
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
    show_cli_tip: bool = True,
    show_markdown_edit_links: bool = True,
) -> str:
    """Render the body HTML for templates + learned lexicon management (zero duplicate tab bars)."""
    safe_view = active_view if active_view in {"by_template", "list"} else "by_template"
    default_status = "all" if safe_view == "by_template" else "candidate"
    safe_status = (
        active_status
        if active_status in {"candidate", "active", "revoked", "denylisted", "all"}
        else default_status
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
        notice_html = render_notice_html(msg, kind)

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
        reset_href = f"{base_url}?{_build_query(status='all', target='')}"
        reset_link = (
            f'<a href="{html.escape(reset_href)}" class="learned-filter-reset" data-soft-nav>重置</a>'
            if (valid_target_key or safe_status != "all")
            else ""
        )
        toolbar_html = (
            '<div class="learned-toolbar">'
            f'<form method="get" action="{html.escape(base_url)}" class="learned-filter-form" data-soft-nav>'
            f"{hidden_tab_input}"
            '<label class="learned-filter-field">'
            '<span class="learned-filter-label">模板</span>'
            f'<select name="target" class="form-control learned-filter-select" aria-label="按目标模板筛选">'
            f"{_render_target_options(templates, selected_key=valid_target_key, include_all=True)}</select>"
            "</label>"
            '<label class="learned-filter-field">'
            '<span class="learned-filter-label">词条</span>'
            f'<select name="status" class="form-control learned-filter-select" aria-label="按词条状态筛选">'
            f"{_render_status_options(safe_status, summary)}</select>"
            "</label>"
            '<button type="submit" class="button button--quiet button--xs learned-filter-submit">筛选</button>'
            f"{reset_link}"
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
            f'<div class="metric-mid"><p class="metric-value">{cand_cnt}<span class="metric-unit">条</span></p></div>'
            '<div class="metric-note">低置信或单次待人工确认</div>'
            "</div>"
            '<div class="metric">'
            '<div class="metric-top"><span class="metric-label">已生效词条</span></div>'
            f'<div class="metric-mid"><p class="metric-value">{active_cnt}<span class="metric-unit">条</span></p></div>'
            f'<div class="metric-note">对应 {len(templates)} 个可用回复模板</div>'
            "</div>"
            '<div class="metric">'
            '<div class="metric-top"><span class="metric-label">累计前置命中</span></div>'
            f'<div class="metric-mid"><p class="metric-value">{total_hits}<span class="metric-unit">次</span></p></div>'
            '<div class="metric-note">零延迟直返，免调模型</div>'
            "</div>"
            '<div class="metric">'
            '<div class="metric-top"><span class="metric-label">已停用 / 拉黑</span></div>'
            f'<div class="metric-mid"><p class="metric-value">{blocked_cnt}<span class="metric-unit">条</span></p></div>'
            '<div class="metric-note">标为误判后自动停用</div>'
            "</div>"
            "</section>"
        )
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

        reset_href = f"{base_url}?{_build_query(status=safe_status, target='')}"
        reset_link = (
            f'<a href="{html.escape(reset_href)}" class="learned-filter-reset" data-soft-nav>重置</a>'
            if valid_target_key
            else ""
        )
        toolbar_html = (
            '<div class="learned-toolbar learned-toolbar--after-metrics">'
            f'<div class="case-filter-toggle" role="group" aria-label="规则状态筛选">{"".join(pill_links)}</div>'
            f'<form method="get" action="{html.escape(base_url)}" class="learned-filter-form" data-soft-nav>'
            f"{hidden_tab_input}"
            f'<input type="hidden" name="status" value="{safe_status}">'
            '<label class="learned-filter-field">'
            '<span class="learned-filter-label">模板</span>'
            f'<select name="target" class="form-control learned-filter-select" aria-label="按目标模板筛选">'
            f"{_render_target_options(templates, selected_key=valid_target_key, include_all=True)}</select>"
            "</label>"
            '<button type="submit" class="button button--quiet button--xs learned-filter-submit">筛选</button>'
            f"{reset_link}"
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
                '<p class="panel-note">以下词条指向的固定模板已不存在，系统已自动跳过，建议重新绑定到有效模板或停用。</p>'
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
                    show_markdown_edit_links=show_markdown_edit_links,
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
        if show_cli_tip
        else ""
    )

    return f"{notice_html}{metric_html}{toolbar_html}{body_html}{cli_tip}"
