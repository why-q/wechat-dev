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
from support_backend.eval_schema import (
    EvalCase,
    VALID_ABSTAIN_REASONS,
    VALID_ACTIONS,
    VALID_CATEGORIES,
    VALID_SPLITS,
)
from .dashboard_eval_constants import (
    _ABSTAIN_REASON_LABELS,
    _ACTION_LABELS,
    _ACTION_ORDER,
    _CASE_ID_PREFIX_RE,
    _CATEGORY_LABELS,
    _CATEGORY_ORDER,
    _MSG_TYPE_LABELS,
)
from .dashboard_eval_reports import (
    _esc,
    _render_notice,
    _url_q,
)

def _format_prefill_must_include(raw: Any) -> str:
    if isinstance(raw, str):
        return raw.strip()
    if isinstance(raw, Sequence):
        lines: list[str] = []
        for grp in raw:
            if isinstance(grp, str) and grp.strip():
                lines.append(grp.strip())
            elif isinstance(grp, Sequence):
                parts = [str(x).strip() for x in grp if str(x).strip()]
                if parts:
                    lines.append("|".join(parts))
        return "\n".join(lines)
    return ""
def _format_prefill_csv(raw: Any) -> str:
    if isinstance(raw, str):
        return raw.strip()
    if isinstance(raw, Sequence):
        return ", ".join(str(x).strip() for x in raw if str(x).strip())
    return ""
def _case_icon(path: str) -> str:
    return (
        '<svg width="17" height="17" viewBox="0 0 16 16" fill="none" stroke="currentColor" '
        'stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
        f'<path d="{path}"/></svg>'
    )
def _render_cases_tab(
    *,
    cases: Sequence[EvalCase],
    corpus_gap_warnings: Sequence[str],
    prefill_case: Mapping[str, Any] | None,
    split_filter: str,
    category_filter: str,
    query_filter: str,
    form_error: str = "",
) -> str:
    # 1. Corpus gap upgrade banner
    gap_banner_html = ""
    clean_warnings = [str(w).strip() for w in corpus_gap_warnings if str(w).strip()]
    if clean_warnings:
        gap_items: list[str] = []
        for warn in clean_warnings:
            m = _CASE_ID_PREFIX_RE.match(warn)
            cid_hint = m.group(1) if m else ""
            upgrade_href = (
                f"/dashboard/eval?tab=cases&prefill_case_id={_url_q(cid_hint)}&prefill_action=answer#eval-case-editor"
                if cid_hint
                else "/dashboard/eval?tab=cases&prefill_action=answer#eval-case-editor"
            )
            gap_body = (
                f'<p class="eval-case-question">{_esc(warn)}</p>'
                f'<a class="button button--quiet button--xs" href="{_esc(upgrade_href)}">升级为可答题</a>'
            )
            gap_items.append(f'<li>{compact_item(_esc(warn), gap_body)}</li>')
        gap_banner_html = (
            '<section class="eval-gap-banner" aria-labelledby="eval-gap-title">'
            '<div class="eval-gap-head">'
            f'<h2 id="eval-gap-title">语料缺口升级提醒（{len(clean_warnings)} 项）</h2>'
            '<span class="badge ochre">新语料已覆盖原 corpus_gap 主题</span>'
            "</div>"
            f'<ul class="eval-gap-list">{"".join(gap_items)}</ul>'
            "</section>"
        )

    # 2. Summary counts & filtering
    all_cases = list(cases)
    dev_total = sum(1 for c in all_cases if c.split == "dev")
    holdout_total = sum(1 for c in all_cases if c.split == "holdout")

    clean_split = split_filter if split_filter in VALID_SPLITS else "all"
    clean_cat = category_filter if category_filter in VALID_CATEGORIES else "all"
    clean_q = str(query_filter or "").strip()
    q_lower = clean_q.casefold()

    filtered_cases: list[EvalCase] = []
    for c in all_cases:
        if clean_split != "all" and c.split != clean_split:
            continue
        if clean_cat != "all" and c.category != clean_cat:
            continue
        if q_lower:
            haystack = " ".join(
                [
                    c.case_id,
                    c.question,
                    c.intent_group,
                    c.expected_action,
                    c.gap_topic,
                    c.notes,
                    c.fixture.original_question,
                    c.fixture.clarify_prompt,
                    c.fixture.case_summary,
                    " ".join(c.expected_preset_ids),
                    " ".join(c.gap_keywords),
                ]
            ).casefold()
            if q_lower not in haystack:
                continue
        filtered_cases.append(c)

    # Filter bar panel
    split_opts = [
        f'<option value="all"{" selected" if clean_split == "all" else ""}>全部切分 ({len(all_cases)})</option>',
        f'<option value="dev"{" selected" if clean_split == "dev" else ""}>dev 调参集 ({dev_total})</option>',
        f'<option value="holdout"{" selected" if clean_split == "holdout" else ""}>holdout 验收集 ({holdout_total})</option>',
    ]
    cat_opts = [
        f'<option value="all"{" selected" if clean_cat == "all" else ""}>全部类别</option>'
    ]
    for cat in _CATEGORY_ORDER:
        sel = " selected" if clean_cat == cat else ""
        cat_opts.append(f'<option value="{_esc(cat)}"{sel}>{_esc(_CATEGORY_LABELS.get(cat, cat))} ({cat})</option>')

    filter_panel = (
        '<section class="panel panel--span-12" aria-labelledby="eval-cases-filter-title">'
        '<div class="panel-head">'
        '<h2 id="eval-cases-filter-title">题库检索与统计</h2>'
        '<div class="eval-summary-badges">'
        f'<span class="badge muted">总计 {len(all_cases)} 题</span>'
        f'<span class="badge eval-badge-teal">dev {dev_total}</span>'
        f'<span class="badge ochre">holdout {holdout_total}</span>'
        "</div>"
        "</div>"
        '<form class="eval-filter-bar" method="get" action="/dashboard/eval">'
        '<input type="hidden" name="tab" value="cases">'
        '<label class="eval-field">切分 (split)'
        f'<select class="form-control" name="split">{"".join(split_opts)}</select></label>'
        '<label class="eval-field">类别 (category)'
        f'<select class="form-control" name="category">{"".join(cat_opts)}</select></label>'
        '<label class="eval-field eval-field--grow">关键词搜索'
        f'<input class="form-control" type="search" name="q" value="{_esc(clean_q)}" '
        'placeholder="搜索题号、问题正文、intent_group、gap_topic…"></label>'
        '<div class="eval-run-actions">'
        '<button class="button button--quiet" type="submit">筛选</button>'
        '<a class="button button--quiet" href="/dashboard/eval?tab=cases">重置</a>'
        '<a class="button button--quiet" href="/dashboard/eval/cases/export" download>导出题库 (.jsonl)</a>'
        "</div>"
        "</form>"
        "</section>"
    )

    # 3. Add/override form with optional prefill
    pf = prefill_case if isinstance(prefill_case, Mapping) else {}
    has_prefill = any(
        str(pf.get(k) or "").strip()
        for k in ("case_id", "question", "expected_action", "intent_group", "gap_topic")
    )
    pf_case_id = str(pf.get("case_id") or "").strip()
    pf_split = str(pf.get("split") or "dev").strip()
    if pf_split not in VALID_SPLITS:
        pf_split = "dev"
    pf_cat = str(pf.get("category") or "answer").strip()
    if pf_cat not in VALID_CATEGORIES:
        pf_cat = "answer"
    pf_intent = str(pf.get("intent_group") or "").strip()
    pf_question = str(pf.get("question") or "").strip()
    pf_msg_type = str(pf.get("msg_type") or "text").strip()
    pf_event = str(pf.get("event") or "").strip()
    pf_action = str(pf.get("expected_action") or "answer").strip()
    if pf_action not in VALID_ACTIONS:
        pf_action = "answer"
    pf_presets = _format_prefill_csv(pf.get("expected_preset_ids"))
    pf_ev_file = str(pf.get("evidence_file") or "").strip()
    pf_ev_sec = str(pf.get("evidence_section") or "").strip()
    if not pf_ev_file and isinstance(pf.get("evidence_refs"), Sequence) and pf.get("evidence_refs"):
        first_ref = pf["evidence_refs"][0]
        if isinstance(first_ref, Mapping):
            pf_ev_file = str(first_ref.get("file_name") or "").strip()
            pf_ev_sec = str(first_ref.get("section_title") or "").strip()
    pf_mia = _format_prefill_must_include(pf.get("must_include_any"))
    pf_mni = _format_prefill_csv(pf.get("must_not_include"))
    pf_abstain = str(pf.get("abstain_reason") or "").strip()
    if pf_abstain not in VALID_ABSTAIN_REASONS:
        pf_abstain = ""
    pf_gap_topic = str(pf.get("gap_topic") or "").strip()
    pf_gap_kw = _format_prefill_csv(pf.get("gap_keywords"))
    pf_todo_raw = pf.get("expect_staff_todo")
    if pf_todo_raw is True or str(pf_todo_raw).strip().lower() == "true":
        pf_todo = "true"
    elif pf_todo_raw is False or str(pf_todo_raw).strip().lower() == "false":
        pf_todo = "false"
    else:
        pf_todo = ""

    pf_fixture = pf.get("fixture") if isinstance(pf.get("fixture"), Mapping) else {}
    pf_fkind = str(pf.get("fixture_kind") or pf_fixture.get("kind") or "").strip()
    pf_forig = str(pf.get("original_question") or pf_fixture.get("original_question") or "").strip()
    pf_fclarify = str(pf.get("clarify_prompt") or pf_fixture.get("clarify_prompt") or "").strip()
    pf_fcstatus = str(pf.get("case_status") or pf_fixture.get("case_status") or "replied").strip()
    pf_fcsummary = str(pf.get("case_summary") or pf_fixture.get("case_summary") or "").strip()
    pf_fstaff = str(pf.get("last_staff_reply") or "").strip()
    if not pf_fstaff and isinstance(pf_fixture.get("recent_messages"), Sequence):
        for msg in reversed(pf_fixture["recent_messages"]):
            if isinstance(msg, Mapping) and str(msg.get("role") or "").strip() == "staff":
                pf_fstaff = str(msg.get("content") or "").strip()
                if pf_fstaff:
                    break

    editor_cat_opts = "".join(
        f'<option value="{_esc(c)}"{" selected" if pf_cat == c else ""}>{_esc(_CATEGORY_LABELS.get(c, c))} ({_esc(c)})</option>'
        for c in _CATEGORY_ORDER
    )
    editor_action_opts = "".join(
        f'<option value="{_esc(a)}"{" selected" if pf_action == a else ""}>{_esc(_ACTION_LABELS.get(a, a))}</option>'
        for a in _ACTION_ORDER
    )
    editor_abstain_opts = "".join(
        f'<option value="{_esc(r)}"{" selected" if pf_abstain == r else ""}>{_esc(_ABSTAIN_REASON_LABELS.get(r, r))}</option>'
        for r in ("", "corpus_gap", "permanent_abstain")
    )
    editor_msg_type_opts = "".join(
        f'<option value="{_esc(t)}"{" selected" if pf_msg_type == t else ""}>{_esc(_MSG_TYPE_LABELS.get(t, t))}</option>'
        for t in dict.fromkeys((*_MSG_TYPE_LABELS, pf_msg_type))
    )

    editor_form = (
        _render_notice(form_error, "error")
        + '<form class="eval-editor-body" method="post" action="/dashboard/eval/cases/save">'
        '<div class="eval-form-grid">'
        '<label class="eval-field">题号 (case_id)*'
        f'<input class="form-control" name="case_id" value="{_esc(pf_case_id)}" required placeholder="如 eval_069 或 eval_043">'
        "</label>"
        '<label class="eval-field">切分 (split)*'
        '<select class="form-control" name="split">'
        f'<option value="dev"{" selected" if pf_split == "dev" else ""}>dev（调参集）</option>'
        f'<option value="holdout"{" selected" if pf_split == "holdout" else ""}>holdout（验收集）</option>'
        "</select></label>"
        '<label class="eval-field">类别 (category)*'
        f'<select class="form-control" name="category">{editor_cat_opts}</select></label>'
        '<label class="eval-field">意图组 (intent_group)*'
        f'<input class="form-control" name="intent_group" value="{_esc(pf_intent)}" required placeholder="同组不可跨 dev/holdout">'
        "</label>"
        '<label class="eval-field">预期动作 (expected_action)*'
        f'<select class="form-control" name="expected_action">{editor_action_opts}</select></label>'
        '<label class="eval-field">是否预期建人工待办 (expect_staff_todo)'
        '<select class="form-control" name="expect_staff_todo">'
        f'<option value=""{" selected" if pf_todo == "" else ""}>不限 (null)</option>'
        f'<option value="false"{" selected" if pf_todo == "false" else ""}>否 (false)</option>'
        f'<option value="true"{" selected" if pf_todo == "true" else ""}>是 (true)</option>'
        "</select></label>"
        "</div>"
        '<div class="eval-form-grid">'
        '<label class="eval-field">消息类型 (msg_type)'
        f'<select class="form-control" id="eval-case-msg-type" name="msg_type">{editor_msg_type_opts}</select></label>'
        '<label class="eval-field">事件类型 (event)'
        f'<input class="form-control" name="event" value="{_esc(pf_event)}" placeholder="如 VIEW / CLICK / subscribe">'
        '</label></div>'
        '<label class="eval-field">测试问题正文（文本消息必填）'
        f'<textarea class="form-control" name="question" rows="2"{" required" if pf_msg_type == "text" else ""} '
        f'placeholder="输入脱敏后的读者提问文本">{_esc(pf_question)}</textarea>'
        "</label>"
        '<div class="eval-form-grid">'
        '<label class="eval-field">允许预设模板 ID（逗号分隔 expected_preset_ids）'
        f'<input class="form-control" name="expected_preset_ids" value="{_esc(pf_presets)}" placeholder="如 preset_book_renewal">'
        "</label>"
        '<label class="eval-field">0.* 语料证据文件 (evidence_file)'
        f'<input class="form-control" name="evidence_file" value="{_esc(pf_ev_file)}" placeholder="如 0. 常见问题.md">'
        "</label>"
        '<label class="eval-field">证据小节标题 (evidence_section)'
        f'<input class="form-control" name="evidence_section" value="{_esc(pf_ev_sec)}" placeholder="如 书刊借阅 (15)">'
        "</label>"
        "</div>"
        '<div class="eval-form-grid">'
        '<label class="eval-field">必备关键事实词组（每行一组同义词，用 | 分隔 must_include_any）'
        f'<textarea class="form-control" name="must_include_any" rows="3" placeholder="15天|15 天&#10;续借一次|续借1次">{_esc(pf_mia)}</textarea>'
        "</label>"
        '<label class="eval-field">禁止幻觉词（逗号分隔 must_not_include）'
        f'<textarea class="form-control" name="must_not_include" rows="3" placeholder="已为您办理, 免费免交">{_esc(pf_mni)}</textarea>'
        "</label>"
        "</div>"
        '<div class="eval-form-grid">'
        '<label class="eval-field">拒答子原因 (abstain_reason)'
        f'<select class="form-control" name="abstain_reason">{editor_abstain_opts}</select></label>'
        '<label class="eval-field">语料缺口主题 (gap_topic)'
        f'<input class="form-control" name="gap_topic" value="{_esc(pf_gap_topic)}" placeholder="如 silent_pod / locker">'
        "</label>"
        '<label class="eval-field">缺口检测关键词（逗号分隔 gap_keywords）'
        f'<input class="form-control" name="gap_keywords" value="{_esc(pf_gap_kw)}" placeholder="如 静音舱, 静音仓">'
        "</label>"
        "</div>"
        '<fieldset class="eval-fieldset">'
        "<legend>可选多轮状态夹具 (fixture)</legend>"
        '<div class="eval-form-grid">'
        '<label class="eval-field">夹具类型 (fixture_kind)'
        '<select class="form-control" name="fixture_kind">'
        f'<option value=""{" selected" if not pf_fkind else ""}>无夹具（单轮提问）</option>'
        f'<option value="active_clarification"{" selected" if pf_fkind == "active_clarification" else ""}>active_clarification · 澄清二轮</option>'
        f'<option value="active_staff_case"{" selected" if pf_fkind == "active_staff_case" else ""}>active_staff_case · 活跃工单续接</option>'
        "</select></label>"
        '<label class="eval-field">首轮原问题 (original_question)'
        f'<textarea class="form-control" name="original_question" rows="2" placeholder="澄清夹具首轮问题，如 预约">{_esc(pf_forig)}</textarea>'
        "</label>"
        '<label class="eval-field">系统追问语 (clarify_prompt)'
        f'<textarea class="form-control" name="clarify_prompt" rows="2" placeholder="澄清夹具系统追问文本">{_esc(pf_fclarify)}</textarea>'
        "</label>"
        '<label class="eval-field">工单状态 (case_status)'
        '<select class="form-control" name="case_status">'
        f'<option value="replied"{" selected" if pf_fcstatus != "open" else ""}>replied（已回复）</option>'
        f'<option value="open"{" selected" if pf_fcstatus == "open" else ""}>open（待处理）</option>'
        "</select></label>"
        '<label class="eval-field">工单摘要 (case_summary)'
        f'<textarea class="form-control" name="case_summary" rows="2" placeholder="活跃工单主题摘要">{_esc(pf_fcsummary)}</textarea>'
        "</label>"
        '<label class="eval-field">最近馆员回复 (last_staff_reply)'
        f'<textarea class="form-control" name="last_staff_reply" rows="2" placeholder="用于 active_staff_case 上下文">{_esc(pf_fstaff)}</textarea>'
        "</label>"
        "</div>"
        "</fieldset>"
        '<div class="eval-run-actions">'
        '<button class="button" type="submit">保存评测题</button>'
        "</div>"
        "</form>"
    )
    edit_icon = _case_icon("M2 14l3.5-.8L14 4.7 11.3 2 2.8 10.5zM9.5 3.8l2.7 2.7")
    run_icon = _case_icon("M4 2l9 6-9 6z")
    delete_icon = _case_icon("M2 4h12M6 4V2h4v2M3.5 4l.8 10h7.4l.8-10M6.5 7v4M9.5 7v4")
    editor_dialog = action_dialog(
        "eval-case-editor", "新增评测题", editor_form, icon_svg=_case_icon("M2 8h12M8 2v12"),
        title="新增 / 编辑评测题", opened=has_prefill or bool(form_error),
    )

    # 4. Compact cases list
    if not filtered_cases:
        list_body = '<p class="panel-note">当前筛选条件下没有匹配的评测题。</p>'
    else:
        rows_html: list[str] = []
        for c in filtered_cases:
            split_badge = (
                '<span class="badge eval-badge-teal">dev</span>'
                if c.split == "dev"
                else '<span class="badge ochre">holdout</span>'
            )
            cat_badge = f'<span class="badge muted">{_esc(_CATEGORY_LABELS.get(c.category, c.category))}</span>'
            action_badge = f'<span class="badge good">{_esc(c.expected_action)}</span>'
            gap_badge = ""
            if c.abstain_reason == "corpus_gap":
                gap_badge = f'<span class="badge ochre">corpus_gap:{_esc(c.gap_topic or "gap")}</span>'
            elif c.abstain_reason == "permanent_abstain":
                gap_badge = '<span class="badge muted">permanent_abstain</span>'
            fixture_badge = (
                f'<span class="badge eval-badge-teal">fixture:{_esc(c.fixture.kind)}</span>'
                if c.fixture.kind
                else ""
            )

            edit_href = (
                f"/dashboard/eval?tab=cases&split={_url_q(clean_split)}"
                f"&category={_url_q(clean_cat)}&q={_url_q(clean_q)}"
                f"&prefill_case_id={_url_q(c.case_id)}#eval-case-editor"
            )
            delete_dialog = action_dialog(
                f"eval-delete-{len(rows_html)}", f"删除 {c.case_id}",
                '<form method="post" action="/dashboard/eval/cases/delete">'
                f'<input type="hidden" name="case_id" value="{_esc(c.case_id)}">'
                f'<p>{_esc(c.question or c.case_id)}</p>'
                '<button class="button button--danger-quiet" type="submit">确认删除</button></form>',
                title=f"删除评测题 {c.case_id}？", icon_svg=delete_icon, danger=True,
            )

            sandbox_href = f"/dashboard/eval?tab=sandbox&q={_url_q(c.question)}"
            display_q = (
                c.question
                if c.question
                else f"[非文本事件 msg_type={c.msg_type}, event={c.event or '—'}]"
            )

            detail_bits: list[str] = [
                f'<span>意图组：<code class="eval-code">{_esc(c.intent_group)}</code></span>',
            ]
            if c.expected_preset_ids:
                detail_bits.append(
                    f'<span>预设 ID：<code class="eval-code">{_esc(", ".join(c.expected_preset_ids))}</code></span>'
                )
            if c.evidence_refs:
                refs_txt = "；".join(f"{r.file_name} § {r.section_title}" for r in c.evidence_refs)
                detail_bits.append(f"<span>证据出处：{_esc(refs_txt)}</span>")
            if c.must_include_any:
                mia_txt = " 且 ".join("(" + " | ".join(g) + ")" for g in c.must_include_any)
                detail_bits.append(f"<span>必备事实：{_esc(mia_txt)}</span>")
            if c.must_not_include:
                detail_bits.append(f"<span>禁词：{_esc(', '.join(c.must_not_include))}</span>")
            if c.expect_staff_todo is not None:
                detail_bits.append(f"<span>预期人工待办：{_esc('是' if c.expect_staff_todo else '否')}</span>")
            if c.fixture.kind == "active_clarification":
                detail_bits.append(
                    f"<span>澄清夹具：首轮「{_esc(c.fixture.original_question)}」，追问「{_esc(c.fixture.clarify_prompt)}」</span>"
                )
            elif c.fixture.kind == "active_staff_case":
                detail_bits.append(
                    f"<span>工单夹具：[{_esc(c.fixture.case_status)}] {_esc(c.fixture.case_summary)}</span>"
                )

            case_summary = f'<code class="eval-code">{_esc(c.case_id)}</code> {split_badge} · {_esc(display_q)}'
            case_body = (
                '<div class="eval-case-badges">'
                f'<code class="eval-code">{_esc(c.case_id)}</code>'
                f"{split_badge}{cat_badge}{action_badge}{gap_badge}{fixture_badge}"
                "</div>"
                f'<p class="eval-case-question">{_esc(display_q)}</p>'
                f'<div class="eval-kv-chips">{"".join(detail_bits)}</div>'
            )
            rows_html.append(
                f'<li>{compact_item(case_summary, case_body)}<div class="eval-case-ops">'
                f'<a href="{_esc(edit_href)}" title="编辑" aria-label="编辑 {_esc(c.case_id)}">{edit_icon}</a>'
                f'<a href="{_esc(sandbox_href)}" title="沙盒试跑" aria-label="沙盒试跑 {_esc(c.case_id)}">{run_icon}</a>'
                f'{delete_dialog}</div></li>'
            )
        list_body = f'<ul class="eval-case-list eval-bank">{"".join(rows_html)}</ul>'

    list_panel = (
        '<section class="panel panel--span-12" aria-labelledby="eval-cases-list-title">'
        '<div class="panel-head">'
        '<div class="eval-bank-title"><h2 id="eval-cases-list-title">基准评测题库列表</h2>'
        f'{editor_dialog}</div>'
        f'<span class="period-chip">显示 {len(filtered_cases)} / {len(all_cases)} 题</span>'
        f'</div>{list_body}</section>'
    )

    return f'{gap_banner_html}<div class="dashboard-grid">{filter_panel}{list_panel}</div>'
