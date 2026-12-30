from __future__ import annotations

from collections.abc import (
    Mapping,
    Sequence,
)
from typing import Any
from .dashboard_controls import action_dialog
from support_backend.filter_rules import (
    FilterRuleDocument,
    FilterRuleValidation,
)
from support_backend.policies import (
    MAX_POLICY_FILE_BYTES,
    PolicyDocument,
    PolicyMarkdownValidation,
)
from support_backend.prompts import (
    BASE_CONTEXT_FILENAME,
    MAX_PROMPT_BODY_CHARS,
    PromptDocument,
    PromptMarkdownValidation,
    SYSTEM_PROMPT_MAP,
)
from .dashboard_controls import render_notice_html
from support_backend.dashboard_rag_constants import (
    VALID_RAG_TABS,
)
from .dashboard_rag_editor_support import (
    _render_asset_save_error,
    _render_markdown_edit_conflict,
)
from support_backend.dashboard_rag_inventory import (
    _esc,
)
from .dashboard_rag_view_helpers import (
    _render_filter_tester_panel,
    _render_rag_editor_page,
)

def render_filter_rule_editor_page(
    *,
    rule: FilterRuleDocument | None = None,
    markdown_content: str,
    return_tab: str = "filters",
    validation: FilterRuleValidation | None = None,
    regression_error: str = "",
    attempted_save: bool = False,
    create_mode: bool = False,
    is_seed_rule: bool = False,
    test_sample: str = "",
    test_result: Mapping[str, Any] | None = None,
    asset_id: str = "",
    revision: str = "",
    edit_conflict: bool = False,
    save_error: bool = False,
) -> str:
    """Render admin editor for a filter rule (`filters/*.md`) with draft live tester and regression gate."""
    is_create = create_mode or (rule is None and not asset_id)
    safe_tab = return_tab if return_tab in VALID_RAG_TABS else "filters"
    back_href = f"/dashboard/admin/rag?tab={_esc(safe_tab)}"
    rule_id_val = "" if is_create else (rule.rule_id if rule is not None else asset_id)

    has_regression_failures = bool(validation is not None and validation.regression_failures)
    validation_html = ""
    if validation is not None:
        warnings_html = ""
        if validation.warnings:
            warn_items = "".join(f"<li>{_esc(w)}</li>" for w in validation.warnings)
            warnings_html = (
                '<div class="rag-val-warn-block">'
                "<strong>提示（不阻塞保存）：</strong>"
                f'<ul class="rag-val-list">{warn_items}</ul>'
                "</div>"
            )
        if validation.ok and not regression_error:
            meta_bits = [
                f"ID：{validation.rule_id}",
                f"分类：{validation.category}",
                f"原因码：{validation.reason}",
                f"优先级：P{validation.priority}",
                f"状态：{'启用' if validation.enabled else '停用'}",
            ]
            validation_html = (
                '<div class="rag-val-box rag-val-box--ok" role="status">'
                '<p class="rag-val-title">过滤规则语法、ReDoS 安全与回归校验通过</p>'
                f'<p class="panel-note">{_esc(" · ".join(meta_bits))}</p>'
                f"{warnings_html}"
                "</div>"
            )
        else:
            err_items_list: list[str] = []
            if regression_error:
                err_items_list.append(f"<li>{_esc(regression_error)}</li>")
            elif validation.regression_failures:
                for item in validation.regression_failures:
                    cid = str(item.get("case_id") or "-")
                    q = str(item.get("question") or "")
                    reason = str(item.get("reason") or "与基线评测用例冲突")
                    err_items_list.append(
                        f"<li><code>{_esc(cid)}</code>「{_esc(q)}」：{_esc(reason)}</li>"
                    )
            else:
                for err in validation.errors:
                    err_items_list.append(f"<li>{_esc(err)}</li>")
            heading = (
                "评测集回归校验拦截：修改影响了现有评测基线用例，未保存更改"
                if validation.regression_failures
                else ("过滤规则校验未通过，未保存更改" if attempted_save else "过滤规则校验未通过")
            )
            validation_html = (
                '<div class="rag-val-box rag-val-box--error" role="alert">'
                f'<p class="rag-val-title">{_esc(heading)}</p>'
                f'<ul class="rag-val-list">{"".join(err_items_list)}</ul>'
                f"{warnings_html}"
                "</div>"
            )

    submit_action = "create" if is_create else "save"
    save_label = "确认新建并热重载" if is_create else "确认保存并热重载"
    if validation is not None and validation.ok and not regression_error:
        action_buttons = (
            f'<button class="button button--primary" type="submit" name="action" value="{submit_action}">{save_label}</button>'
            '<button class="button button--secondary" type="submit" name="action" value="validate">重新校验</button>'
            f'<a class="button button--ghost" href="{back_href}">取消返回</a>'
        )
    else:
        action_buttons = (
            '<button class="button button--primary" type="submit" name="action" value="validate">校验规则与 ReDoS</button>'
            f'<button class="button button--secondary" type="submit" name="action" value="{submit_action}">校验并保存</button>'
            f'<a class="button button--ghost" href="{back_href}">取消返回</a>'
        )

    if edit_conflict:
        validation_html, action_buttons = _render_markdown_edit_conflict(
            rule_id_val, safe_tab, "filters", id_field="rule_id"
        )
    elif save_error:
        validation_html = _render_asset_save_error()

    skip_reg_html = ""
    if has_regression_failures or regression_error:
        skip_label = (
            "我确认评测题库不可用，仍要跳过回归校验并强制保存"
            if regression_error
            else "我已核实上述评测集变化确属预期调整，忽略回归拦截并强制保存"
        )
        skip_reg_html = (
            '<label class="rag-regression-check">'
            '<input type="checkbox" name="skip_regression" value="1">'
            f"<span>{skip_label}</span></label>"
        )

    reset_block = (
        action_dialog(
            "rag-editor-filter-reset", "恢复默认规则",
            '<form method="post" action="/dashboard/admin/rag/filters/edit">'
            f'<input type="hidden" name="rule_id" value="{_esc(rule_id_val)}">'
            f'<input type="hidden" name="tab" value="{_esc(safe_tab)}">'
            '<button class="button" type="submit" name="action" value="reset">确认恢复默认</button>'
            "</form>",
        )
        if not is_create and not edit_conflict and is_seed_rule
        else ""
    )

    title = rule.title if rule is not None else rule_id_val
    heading = "新建消息过滤规则" if is_create else f"编辑过滤规则：{title}"
    draft_tester = _render_filter_tester_panel(
        title="使用当前编辑草稿实时试测（不保存、不写入数据库）",
        sample_text=test_sample,
        test_result=test_result,
        draft_source_id="rag-filter-md-editor",
        return_tab=safe_tab,
    )

    editor_panel = (
        '<div class="panel panel--span-12">'
        '<div class="rag-editor-head">'
        f'<a class="rag-editor-back" href="{back_href}">← 返回消息过滤规则</a>'
        + (f'<code class="rag-file-code" title="{_esc(rule_id_val)}">{_esc(rule_id_val)}</code>' if rule_id_val else "")
        + f"{reset_block}"
        + "</div>"
        '<div class="panel-head">'
        "<div>"
        '<p class="panel-note">支持分类：<code>emergency</code> / <code>feedback</code> / <code>greeting</code> / <code>invalid</code> / <code>closing_ack</code> / <code>wechat_placeholder</code> / <code>same_case_fallback</code>。严格禁用未限定通配符（<code>.*</code> / <code>.+</code>）与嵌套量词以防 ReDoS；高风险规则保存前自动执行 <code>评测题库</code> 回归校验。</p>'
        "</div>"
        "</div>"
        f"{validation_html}"
        f"{draft_tester}"
        '<form method="post" action="/dashboard/admin/rag/filters/edit">'
        f'<input type="hidden" name="mode" value="{"create" if is_create else "edit"}">'
        f'<input type="hidden" name="rule_id" value="{_esc(rule_id_val)}">'
        f'<input type="hidden" name="tab" value="{_esc(safe_tab)}">'
        f'<input type="hidden" name="revision" value="{_esc(revision)}">'
        f'<textarea id="rag-filter-md-editor" class="rag-editor-textarea" name="markdown_content" rows="24" spellcheck="false" required aria-label="过滤规则 Markdown 内容">{_esc(markdown_content)}</textarea>'
        f"{skip_reg_html}"
        f'<div class="rag-editor-actions">{action_buttons}</div>'
        "</form>"
        "</div>"
    )
    return _render_rag_editor_page(editor_panel, title=heading, back_href=back_href)
def _render_asset_validation_box(
    *,
    ok: bool,
    ok_title: str,
    meta_bits: Sequence[str],
    errors: Sequence[str],
    warnings: Sequence[str],
    fail_saved_title: str,
    fail_title: str,
    attempted_save: bool,
) -> str:
    warnings_html = ""
    if warnings:
        warn_items = "".join(f"<li>{_esc(w)}</li>" for w in warnings)
        warnings_html = (
            '<div class="rag-val-warn-block">'
            "<strong>提示（不阻塞保存）：</strong>"
            f'<ul class="rag-val-list">{warn_items}</ul>'
            "</div>"
        )
    if ok:
        return (
            '<div class="rag-val-box rag-val-box--ok" role="status">'
            f'<p class="rag-val-title">{_esc(ok_title)}</p>'
            f'<p class="panel-note">{_esc(" · ".join(meta_bits))}</p>'
            f"{warnings_html}"
            "</div>"
        )
    err_items = "".join(f"<li>{_esc(err)}</li>" for err in errors)
    heading = fail_saved_title if attempted_save else fail_title
    return (
        '<div class="rag-val-box rag-val-box--error" role="alert">'
        f'<p class="rag-val-title">{_esc(heading)}</p>'
        f'<ul class="rag-val-list">{err_items}</ul>'
        f"{warnings_html}"
        "</div>"
    )
def render_prompt_markdown_editor_page(
    *,
    prompt: PromptDocument | None = None,
    markdown_content: str,
    return_tab: str = "prompts",
    validation: PromptMarkdownValidation | None = None,
    attempted_save: bool = False,
    create_mode: bool = False,
    asset_id: str = "",
    revision: str = "",
    edit_conflict: bool = False,
    save_error: bool = False,
    base_error: str = "",
) -> str:
    """Render the admin editor for prompt Markdown or BASE.md."""
    is_create = create_mode or (prompt is None and not asset_id)
    safe_tab = return_tab if return_tab in VALID_RAG_TABS else "prompts"
    back_href = f"/dashboard/admin/rag?tab={_esc(safe_tab)}"
    prompt_id_val = "" if is_create else (prompt.prompt_id if prompt is not None else asset_id)
    is_system = not is_create and prompt is not None and not prompt.is_custom
    is_base = prompt_id_val == BASE_CONTEXT_FILENAME

    validation_html = render_notice_html(base_error, "error")
    if validation is not None:
        meta_bits = [
            f"ID：{validation.prompt_id}",
            f"标题：{validation.title}",
            f"槽位：{validation.slot}",
            f"正文：{validation.body_chars:,} 字",
        ]
        validation_html = _render_asset_validation_box(
            ok=validation.ok,
            ok_title="提示词校验通过，确认无误后可点击保存",
            meta_bits=meta_bits,
            errors=validation.errors,
            warnings=validation.warnings,
            fail_saved_title="提示词校验未通过，未保存更改",
            fail_title="提示词校验未通过",
            attempted_save=attempted_save,
        )

    submit_action = "create" if is_create else "save"
    save_label = "确认新建并热重载" if is_create else "确认保存并热重载"
    if validation is not None and validation.ok:
        action_buttons = (
            f'<button class="button button--primary" type="submit" name="action" value="{submit_action}">{save_label}</button>'
            '<button class="button button--secondary" type="submit" name="action" value="validate">重新校验</button>'
            f'<a class="button button--ghost" href="{back_href}">取消返回</a>'
        )
    else:
        action_buttons = (
            '<button class="button button--primary" type="submit" name="action" value="validate">校验提示词</button>'
            f'<button class="button button--secondary" type="submit" name="action" value="{submit_action}">校验并保存</button>'
            f'<a class="button button--ghost" href="{back_href}">取消返回</a>'
        )

    if is_base:
        action_buttons = (
            '<button class="button button--primary" type="submit" name="action" value="save">保存并重新加载</button>'
            f'<a class="button button--ghost" href="{back_href}">取消返回</a>'
        )

    if edit_conflict:
        validation_html, action_buttons = _render_markdown_edit_conflict(
            prompt_id_val, safe_tab, "prompts", id_field="prompt_id"
        )
    elif save_error:
        validation_html = _render_asset_save_error()

    reset_block = ""
    if not edit_conflict and is_system and prompt is not None and prompt.is_modified_from_default:
        reset_block = action_dialog(
            "rag-editor-prompt-reset", "恢复系统默认提示词",
            '<form method="post" action="/dashboard/admin/rag/prompts/edit">'
            f'<input type="hidden" name="prompt_id" value="{_esc(prompt_id_val)}">'
            f'<input type="hidden" name="tab" value="{_esc(safe_tab)}">'
            '<button class="button" type="submit" name="action" value="reset">确认恢复默认</button>'
            "</form>",
        )

    role_badge = (
        '<span class="rag-tier-tag rag-tier-tag--prompt">系统必需提示词（受保护，不可删除）</span>'
        if is_system
        else '<span class="rag-tier-tag rag-tier-tag--preset">自定义 LLM 提示词（不参与模型调用）</span>'
    )
    title = prompt.title if prompt is not None else prompt_id_val
    heading = "新建自定义 LLM 提示词" if is_create else f"编辑 LLM 提示词：{title}"
    spec = SYSTEM_PROMPT_MAP.get(prompt_id_val)
    placeholder_hint = ""
    if spec is not None and spec.required_placeholders:
        ph = "、".join(f"<code>{{{_esc(p)}}}</code>" for p in spec.required_placeholders)
        placeholder_hint = f" 当前系统槽位必需保留占位符：{ph}。"

    field_label = "LLM 提示词 Markdown 内容"
    note = f'首行须为 YAML Frontmatter（含 <code>id</code>、<code>title</code>、<code>slot</code>、<code>enabled</code>）；正文非空（≤ {MAX_PROMPT_BODY_CHARS:,} 字）、禁止危险 HTML 标签；系统必需槽位会校验必需占位符与 <code>tier1_decision</code> 路由/工单键完整性。{placeholder_hint}'
    if is_base:
        heading = "编辑馆内常识：BASE.md"
        field_label = "馆内常识 Markdown 内容"
        role_badge = ""
        note = f"只写可公开的稳定事实，不写读者信息。内容用于理解读者表述，不作为答复的引用来源。使用 Markdown，无需 YAML，最多 {MAX_PROMPT_BODY_CHARS:,} 字。"

    editor_panel = (
        '<div class="panel panel--span-12">'
        '<div class="rag-editor-head">'
        f'<a class="rag-editor-back" href="{back_href}">← 返回 LLM 提示词</a>'
        f"{role_badge}"
        + (f'<code class="rag-file-code" title="{_esc(prompt_id_val)}">{_esc(prompt_id_val)}</code>' if prompt_id_val else "")
        + f"{reset_block}"
        + "</div>"
        '<div class="panel-head">'
        "<div>"
        f'<p class="panel-note">{note}</p>'
        "</div>"
        "</div>"
        f"{validation_html}"
        '<form method="post" action="/dashboard/admin/rag/prompts/edit">'
        f'<input type="hidden" name="mode" value="{"create" if is_create else "edit"}">'
        f'<input type="hidden" name="prompt_id" value="{_esc(prompt_id_val)}">'
        f'<input type="hidden" name="tab" value="{_esc(safe_tab)}">'
        f'<input type="hidden" name="revision" value="{_esc(revision)}">'
        f'<textarea id="rag-prompt-md-editor" class="rag-editor-textarea" name="markdown_content" rows="24" spellcheck="false" required aria-label="{field_label}">{_esc(markdown_content)}</textarea>'
        f'<div class="rag-editor-actions">{action_buttons}</div>'
        "</form>"
        "</div>"
    )
    return _render_rag_editor_page(editor_panel, title=heading, back_href=back_href)
def render_policy_markdown_editor_page(
    *,
    policy: PolicyDocument | None = None,
    markdown_content: str,
    return_tab: str = "policies",
    validation: PolicyMarkdownValidation | None = None,
    attempted_save: bool = False,
    create_mode: bool = False,
    asset_id: str = "",
    revision: str = "",
    edit_conflict: bool = False,
    save_error: bool = False,
) -> str:
    """Render admin editor for a system or custom policy rule (`policies/*.md`)."""
    is_create = create_mode or (policy is None and not asset_id)
    safe_tab = return_tab if return_tab in VALID_RAG_TABS else "policies"
    back_href = f"/dashboard/admin/rag?tab={_esc(safe_tab)}"
    policy_id_val = "" if is_create else (policy.policy_id if policy is not None else asset_id)
    is_system = not is_create and policy is not None and not policy.is_custom

    validation_html = ""
    if validation is not None:
        meta_bits = [
            f"ID：{validation.policy_id}",
            f"标题：{validation.title}",
            f"槽位：{validation.slot}",
            f"配置项：{len(validation.config)} 项",
        ]
        validation_html = _render_asset_validation_box(
            ok=validation.ok,
            ok_title="策略规则校验通过，确认无误后可点击保存",
            meta_bits=meta_bits,
            errors=validation.errors,
            warnings=validation.warnings,
            fail_saved_title="策略规则校验未通过，未保存更改",
            fail_title="策略规则校验未通过",
            attempted_save=attempted_save,
        )

    submit_action = "create" if is_create else "save"
    save_label = "确认新建并热重载" if is_create else "确认保存并热重载"
    if validation is not None and validation.ok:
        action_buttons = (
            f'<button class="button button--primary" type="submit" name="action" value="{submit_action}">{save_label}</button>'
            '<button class="button button--secondary" type="submit" name="action" value="validate">重新校验</button>'
            f'<a class="button button--ghost" href="{back_href}">取消返回</a>'
        )
    else:
        action_buttons = (
            '<button class="button button--primary" type="submit" name="action" value="validate">校验策略与安全</button>'
            f'<button class="button button--secondary" type="submit" name="action" value="{submit_action}">校验并保存</button>'
            f'<a class="button button--ghost" href="{back_href}">取消返回</a>'
        )

    if edit_conflict:
        validation_html, action_buttons = _render_markdown_edit_conflict(
            policy_id_val, safe_tab, "policies", id_field="policy_id"
        )
    elif save_error:
        validation_html = _render_asset_save_error()

    reset_block = ""
    if not edit_conflict and is_system and policy is not None and policy.is_modified_from_default:
        reset_block = action_dialog(
            "rag-editor-policy-reset", "恢复系统默认策略",
            '<form method="post" action="/dashboard/admin/rag/policies/edit">'
            f'<input type="hidden" name="policy_id" value="{_esc(policy_id_val)}">'
            f'<input type="hidden" name="tab" value="{_esc(safe_tab)}">'
            '<button class="button" type="submit" name="action" value="reset">确认恢复默认</button>'
            "</form>",
        )

    role_badge = (
        '<span class="rag-tier-tag rag-tier-tag--policy">系统必需策略（受保护，不可删除）</span>'
        if is_system
        else '<span class="rag-tier-tag rag-tier-tag--preset">自定义策略规则（不会自动执行）</span>'
    )
    title = policy.title if policy is not None else policy_id_val
    heading = "新建自定义策略规则" if is_create else f"编辑策略规则：{title}"
    editor_panel = (
        '<div class="panel panel--span-12">'
        '<div class="rag-editor-head">'
        f'<a class="rag-editor-back" href="{back_href}">← 返回策略规则</a>'
        f"{role_badge}"
        + (f'<code class="rag-file-code" title="{_esc(policy_id_val)}">{_esc(policy_id_val)}</code>' if policy_id_val else "")
        + f"{reset_block}"
        + "</div>"
        '<div class="panel-head">'
        "<div>"
        f'<p class="panel-note">首行须为 YAML Frontmatter（≤ {MAX_POLICY_FILE_BYTES // 1024} KiB）；系统策略自动校验数值边界、ReDoS 正则安全、合法邮箱/URL 及引用占位符（<code>{{source_url}}</code> / <code>{{section_title}}</code>）。</p>'
        "</div>"
        "</div>"
        f"{validation_html}"
        '<form method="post" action="/dashboard/admin/rag/policies/edit">'
        f'<input type="hidden" name="mode" value="{"create" if is_create else "edit"}">'
        f'<input type="hidden" name="policy_id" value="{_esc(policy_id_val)}">'
        f'<input type="hidden" name="tab" value="{_esc(safe_tab)}">'
        f'<input type="hidden" name="revision" value="{_esc(revision)}">'
        f'<textarea id="rag-policy-md-editor" class="rag-editor-textarea" name="markdown_content" rows="24" spellcheck="false" required aria-label="策略规则 Markdown 内容">{_esc(markdown_content)}</textarea>'
        f'<div class="rag-editor-actions">{action_buttons}</div>'
        "</form>"
        "</div>"
    )
    return _render_rag_editor_page(editor_panel, title=heading, back_href=back_href)
