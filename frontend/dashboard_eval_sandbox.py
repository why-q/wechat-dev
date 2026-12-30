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
from support_backend.eval_schema import VALID_ACTIONS
from .dashboard_eval_cases import (
    _case_icon,
)
from .dashboard_eval_reports import (
    _esc,
    _fmt_ms,
    _is_safe_http_url,
    _normalize_str_list,
    _render_notice,
    _safe_float,
    _safe_int,
    _url_q,
)

def _render_sandbox_tab(
    *,
    sandbox_result: Mapping[str, Any] | None,
    sandbox_form_defaults: Mapping[str, str] | None,
    form_error: str = "",
) -> str:
    defaults = sandbox_form_defaults if isinstance(sandbox_form_defaults, Mapping) else {}
    res = sandbox_result if isinstance(sandbox_result, Mapping) else {}

    q_val = str(defaults.get("question") or res.get("question") or "").strip()
    msg_type_val = str(defaults.get("msg_type") or res.get("msg_type") or "text").strip()
    event_val = str(defaults.get("event") or res.get("event") or "").strip()
    fkind_val = str(defaults.get("fixture_kind") or res.get("fixture_kind") or "none").strip() or "none"
    orig_q_val = str(defaults.get("original_question") or "").strip()
    clarify_val = str(defaults.get("clarify_prompt") or "").strip()
    cstatus_val = str(defaults.get("case_status") or "replied").strip()
    csummary_val = str(defaults.get("case_summary") or "").strip()
    staff_reply_val = str(defaults.get("last_staff_reply") or "").strip()

    fixture_open = " open" if fkind_val != "none" else ""

    sandbox_form = (
        _render_notice(form_error, "error")
        + '<form class="eval-editor-body" method="post" action="/dashboard/eval/sandbox" '
        'data-pending-immediate="1" data-pending-title="正在执行沙盒全链路试跑" '
        'data-pending-desc="正在隔离临时库中模拟运行 Filter → Tier 1 → Tier 2 RAG 完整决策链路，通常需要数秒，请稍候…">'
        '<label class="eval-field">读者提问内容 (question)'
        f'<textarea class="form-control" name="question" rows="3" placeholder="输入读者问题，例如：借来的书快到期了能延期几天呀？">{_esc(q_val)}</textarea>'
        "</label>"
        '<div class="eval-form-grid">'
        '<label class="eval-field">消息类型 (msg_type)'
        '<select class="form-control" name="msg_type">'
        f'<option value="text"{" selected" if msg_type_val != "event" else ""}>text · 文本消息</option>'
        f'<option value="event"{" selected" if msg_type_val == "event" else ""}>event · 微信事件</option>'
        "</select></label>"
        '<label class="eval-field">事件类型 (event，msg_type=event 时填写)'
        f'<input class="form-control" name="event" value="{_esc(event_val)}" placeholder="如 VIEW / CLICK / subscribe">'
        "</label>"
        '<label class="eval-field">前置对话夹具 (fixture_kind)'
        '<select class="form-control" name="fixture_kind">'
        f'<option value="none"{" selected" if fkind_val == "none" else ""}>none · 无夹具（单轮）</option>'
        f'<option value="active_clarification"{" selected" if fkind_val == "active_clarification" else ""}>active_clarification · 澄清二轮</option>'
        f'<option value="active_staff_case"{" selected" if fkind_val == "active_staff_case" else ""}>active_staff_case · 活跃工单续接</option>'
        "</select></label>"
        "</div>"
        f'<details class="queue-details"{fixture_open}>'
        "<summary>配置多轮澄清 / 活跃工单夹具参数（可选）</summary>"
        '<div class="eval-fieldset">'
        '<div class="eval-form-grid">'
        '<label class="eval-field">首轮原问题 (original_question)'
        f'<input class="form-control" name="original_question" value="{_esc(orig_q_val)}" placeholder="如 预约">'
        "</label>"
        '<label class="eval-field">系统追问语 (clarify_prompt)'
        f'<input class="form-control" name="clarify_prompt" value="{_esc(clarify_val)}" placeholder="请问您想咨询图书预约还是座位预约？">'
        "</label>"
        '<label class="eval-field">活跃工单状态 (case_status)'
        '<select class="form-control" name="case_status">'
        f'<option value="replied"{" selected" if cstatus_val != "open" else ""}>replied（已回复）</option>'
        f'<option value="open"{" selected" if cstatus_val == "open" else ""}>open（待处理）</option>'
        "</select></label>"
        '<label class="eval-field">工单摘要 (case_summary)'
        f'<input class="form-control" name="case_summary" value="{_esc(csummary_val)}" placeholder="如 静音舱预约操作咨询">'
        "</label>"
        '<label class="eval-field">馆员最近一条回复 (last_staff_reply)'
        f'<input class="form-control" name="last_staff_reply" value="{_esc(staff_reply_val)}" placeholder="如 请切换东海岸馆区后重试">'
        "</label>"
        "</div>"
        "</div>"
        "</details>"
        '<div class="eval-run-actions">'
        '<button class="button" type="submit">沙盒试跑（零写入、不发微信）</button>'
        "</div>"
        "</form>"
    )
    sandbox_dialog = action_dialog(
        "eval-sandbox-config", "配置沙盒试跑", sandbox_form,
        opened=bool(form_error or (q_val and not res)),
    )
    form_panel = (
        '<section class="panel panel--span-12" aria-labelledby="eval-sandbox-title">'
        '<div class="panel-head">'
        '<h2 id="eval-sandbox-title">单题试跑</h2>'
        '<div class="eval-run-actions">'
        '<span class="badge good">零写入 · 隔离执行</span>'
        f'{sandbox_dialog}</div></div></section>'
    )

    # Trace result panel
    if not res:
        trace_panel = (
            '<section class="panel panel--span-12" aria-labelledby="eval-trace-title">'
            '<div class="panel-head"><h2 id="eval-trace-title">管线执行轨迹与回复预览</h2></div>'
            '<p class="panel-note">通过「配置沙盒试跑」提交后，此处将展示 4 阶段决策链路（Filter → Tier 1a → Tier 1b /v1/systemone → Tier 2 RAG）、置信度、耗时拆解、出处核对及完整回复气泡。</p>'
            "</section>"
        )
        return f'<div class="dashboard-grid">{form_panel}{trace_panel}</div>'

    err_text = str(res.get("error") or "").strip()
    err_html = (
        f'<p class="form-notice form-notice--error" role="alert">沙盒执行异常：{_esc(err_text)}</p>'
        if err_text
        else ""
    )

    f_cat = str(res.get("filter_category") or "—").strip()
    f_reason = str(res.get("filter_reason") or "").strip()
    stage = str(res.get("stage_path") or "").strip()
    dec_route = str(res.get("decision_route") or "").strip()
    dec_err_code = str(res.get("decision_error_code") or "").strip()
    t2_err_code = str(res.get("tier2_error_code") or "").strip()
    dec_preset = str(res.get("decision_preset_id") or "").strip()
    dec_conf = res.get("decision_confidence")
    dec_ms = res.get("decision_duration_ms")
    preset_id = str(res.get("preset_id") or "").strip()
    src_url = str(res.get("source_url") or "").strip()
    sec_title = str(res.get("section_title") or "").strip()
    reply_text = str(res.get("reply_text") or "").strip()
    staff_todo = bool(res.get("create_staff_todo", False))
    total_ms = res.get("total_ms")

    # Classify step visual states
    filter_cls = "eval-step eval-step--hit" if f_cat == "question" else "eval-step eval-step--warn"
    t1a_cls = "eval-step eval-step--hit" if stage == "exact_alias" else "eval-step"
    if dec_route in {"timeout", "error"}:
        t1b_cls = "eval-step eval-step--error"
    elif stage.startswith("decision_"):
        t1b_cls = "eval-step eval-step--hit"
    elif dec_route:
        t1b_cls = "eval-step eval-step--active"
    else:
        t1b_cls = "eval-step"

    if stage in {"tier2_error_fallback", "tier2_unavailable_fallback"}:
        t2_cls = "eval-step eval-step--error"
    elif stage in {"tier2_short", "tier2_long"}:
        t2_cls = "eval-step eval-step--hit"
    elif stage.startswith("tier2_"):
        t2_cls = "eval-step eval-step--warn"
    else:
        t2_cls = "eval-step"

    conf_str = f"{_safe_float(dec_conf):.2f}" if dec_conf is not None else "—"
    t1b_meta = (
        f"route={dec_route or '未触发'} · conf={conf_str} · {_fmt_ms(dec_ms)}"
        + (f" · preset={dec_preset}" if dec_preset else "")
        + (f" · error={dec_err_code}" if dec_err_code else "")
    )
    t2_meta = (
        f"stage={stage or '未进入'}"
        + (f" · 小节「{sec_title}」" if sec_title else "")
        + (f" · error={t2_err_code}" if t2_err_code else "")
    )

    pipeline_html = (
        '<div class="eval-pipeline" aria-label="四阶段执行管线">'
        f'<div class="{filter_cls}">'
        '<span class="eval-step-num">Stage 1 · Filter</span>'
        '<h3 class="eval-step-title">前置过滤</h3>'
        f'<p class="eval-step-meta">category={_esc(f_cat)}{f" · {_esc(f_reason)}" if f_reason else ""}</p>'
        "</div>"
        f'<div class="{t1a_cls}">'
        '<span class="eval-step-num">Stage 2 · Tier 1a</span>'
        '<h3 class="eval-step-title">精确别名匹配</h3>'
        f'<p class="eval-step-meta">{"命中 " + _esc(preset_id) if stage == "exact_alias" else "未精确命中，交由后续阶段"}</p>'
        "</div>"
        f'<div class="{t1b_cls}">'
        '<span class="eval-step-num">Stage 3 · Tier 1b</span>'
        '<h3 class="eval-step-title">/v1/systemone 联合决策</h3>'
        f'<p class="eval-step-meta">{_esc(t1b_meta)}</p>'
        "</div>"
        f'<div class="{t2_cls}">'
        '<span class="eval-step-num">Stage 4 · Tier 2</span>'
        '<h3 class="eval-step-title">RAG 向量检索与出处核对</h3>'
        f'<p class="eval-step-meta">{_esc(t2_meta)}</p>'
        "</div>"
        "</div>"
    )

    todo_badge = (
        '<span class="badge urgent">create_staff_todo = True（将建人工待办）</span>'
        if staff_todo
        else '<span class="badge good">create_staff_todo = False（无需人工待办）</span>'
    )

    cite_html = ""
    if src_url or sec_title or preset_id:
        bits: list[str] = []
        if preset_id:
            bits.append(f'预设：<code class="eval-code">{_esc(preset_id)}</code>')
        if sec_title:
            bits.append(f"小节：<strong>{_esc(sec_title)}</strong>")
        if src_url:
            if _is_safe_http_url(src_url):
                bits.append(
                    f'链接：<a class="eval-link-ext" href="{_esc(src_url)}" '
                    f'target="_blank" rel="noopener noreferrer">{_esc(src_url)}</a>'
                )
            else:
                bits.append(f'链接：<code class="eval-code">{_esc(src_url)}</code>')
        cite_html = f'<p class="panel-note" style="margin:8px 0 12px">出处元数据：{" · ".join(bits)}</p>'

    reader_display = str(res.get("question") or q_val or "[事件消息]").strip()
    bot_bubble = (
        f'<p class="eval-bubble eval-bubble--bot">{_esc(reply_text)}</p>'
        if reply_text
        else '<p class="eval-bubble eval-bubble--bot">（本次分诊未生成回复正文，例如已被 Filter 静默忽略）</p>'
    )

    chat_html = (
        '<div class="eval-chat-preview" aria-label="回复效果预览">'
        '<div class="eval-bubble-row eval-bubble-row--reader">'
        '<span class="eval-bubble-who">读者输入</span>'
        f'<p class="eval-bubble eval-bubble--reader">{_esc(reader_display)}</p>'
        "</div>"
        '<div class="eval-bubble-row eval-bubble-row--bot">'
        '<span class="eval-bubble-who">智能客服拟发送回复</span>'
        f"{bot_bubble}"
        "</div>"
        "</div>"
    )

    trace_panel = (
        '<section class="panel panel--span-12" aria-labelledby="eval-trace-title">'
        '<div class="panel-head">'
        '<div><h2 id="eval-trace-title">管线执行轨迹与回复预览</h2>'
        f'<p class="panel-note">最终阶段：<code class="eval-code">{_esc(stage or f_cat)}</code> · 总耗时 {_esc(_fmt_ms(total_ms))} · 决策耗时 {_esc(_fmt_ms(dec_ms))}</p></div>'
        f"{todo_badge}"
        "</div>"
        f"{err_html}{pipeline_html}{cite_html}{chat_html}"
        "</section>"
    )

    return f'<div class="dashboard-grid">{form_panel}{trace_panel}</div>'
def _render_candidates_tab(*, candidates: Sequence[Mapping[str, Any]], form_error: str = "") -> str:
    scan_form = (
        _render_notice(form_error, "error")
        + '<p class="status-note" role="status">'
        "安全保护：扫描严格以只读 URI（<code>?mode=ro</code>）访问生产 SQLite，自动剥离读者 OpenID 与精确时间戳，"
        "并对手机号、邮箱、学号/证件号等敏感字段执行正则脱敏后再展示。"
        "</p>"
        '<form class="eval-run-form" method="post" action="/dashboard/eval/candidates/scan" '
        'data-pending-immediate="1" data-pending-title="正在扫描并脱敏提取候选样本" '
        'data-pending-desc="正在以只读模式扫描近期会话并执行敏感信息脱敏，请稍候…">'
        '<label class="eval-field">回溯天数 (days)'
        '<select class="form-control" name="days">'
        '<option value="7">最近 7 天</option>'
        '<option value="14" selected>最近 14 天</option>'
        '<option value="30">最近 30 天</option>'
        "</select></label>"
        '<label class="eval-field">返回上限 (limit)'
        '<select class="form-control" name="limit">'
        '<option value="50" selected>最多 50 条</option>'
        '<option value="100">最多 100 条</option>'
        "</select></label>"
        '<label class="eval-field">低置信度阈值 (min_confidence)'
        '<input class="form-control" type="number" name="min_confidence" value="0.75" min="0" max="1" step="0.05">'
        "</label>"
        '<div class="eval-run-actions">'
        '<button class="button" type="submit">只读扫描并脱敏提取</button>'
        "</div>"
        "</form>"
    )
    scan_dialog = action_dialog(
        "eval-cand-scan", "配置样本扫描", scan_form, opened=bool(form_error),
        icon_svg=_case_icon("M2 6V2h4M10 2h4v4M14 10v4h-4M6 14H2v-4M2 8h12"),
    )
    scan_panel = (
        '<section class="panel panel--span-12" aria-labelledby="eval-cand-scan-title">'
        '<div class="panel-head">'
        '<div class="eval-bank-title"><h2 id="eval-cand-scan-title">异常样本扫描</h2>'
        f'{scan_dialog}</div>'
        '<span class="badge good">SQLite ?mode=ro 只读</span></div></section>'
    )

    cand_items = [c for c in candidates if isinstance(c, Mapping)]
    if not cand_items:
        list_body = '<p class="panel-note">暂无待审核的脱敏失败样本。点击「配置样本扫描」开始扫描。</p>'
    else:
        rows: list[str] = []
        convert_icon = _case_icon("M8 14H2V2h8l3 3v3M5 6h4M5 9h2M12 9v6M9 12h6")
        for idx, cand in enumerate(cand_items, start=1):
            question = str(
                cand.get("question")
                or cand.get("scrubbed_question")
                or cand.get("scrubbed_text")
                or cand.get("text")
                or ""
            ).strip()
            date_bucket = str(cand.get("date_bucket") or "近期").strip()
            reasons = _normalize_str_list(cand.get("candidate_reasons"))
            redactions = _normalize_str_list(cand.get("redaction_tags"))
            suggested = str(cand.get("suggested_action") or "abstain").strip()
            if suggested not in VALID_ACTIONS:
                suggested = "abstain"
            occurrences = _safe_int(
                cand.get("occurrence_count", cand.get("count", cand.get("occurrences"))),
                0,
            )

            reason_badges = "".join(
                f'<span class="badge urgent">{_esc(r)}</span>' for r in reasons
            )
            redact_badges = "".join(
                f'<span class="badge eval-badge-teal">已脱敏:{_esc(tag)}</span>'
                for tag in redactions
            )
            occ_html = f'<span class="badge muted">出现 {occurrences} 次</span>' if occurrences > 1 else ""
            convert_href = (
                f"/dashboard/eval?tab=cases&prefill_q={_url_q(question)}"
                f"&prefill_action={_url_q(suggested)}#eval-case-editor"
            )

            cand_summary = f'<span class="draft-id">#{idx}</span> {_esc(date_bucket)} · {_esc(question or "（空文本）")}'
            cand_body = (
                '<div class="eval-case-head">'
                '<div class="eval-case-badges">'
                f'<span class="draft-id">#{idx}</span>'
                f'<span class="badge muted">{_esc(date_bucket)}</span>'
                f"{occ_html}"
                "</div>"
                f'<span class="badge ochre">建议动作：{_esc(suggested)}</span>'
                "</div>"
                f'<p class="eval-case-question">{_esc(question or "（空文本）")}</p>'
                '<div class="eval-candidate-tags">'
                f"{reason_badges}{redact_badges}"
                "</div>"
                '<div class="eval-candidate-foot">'
                '<span class="panel-note">已剥离 OpenID · 人工复核后入库</span>'
                "</div>"
            )
            rows.append(
                f'<li>{compact_item(cand_summary, cand_body)}<div class="eval-case-ops">'
                f'<a href="{_esc(convert_href)}" title="转为评测题" aria-label="转为评测题 #{idx}">'
                f'{convert_icon}</a></div></li>'
            )
        list_body = f'<ul class="eval-case-list">{"".join(rows)}</ul>'

    list_panel = (
        '<section class="panel panel--span-12" aria-labelledby="eval-cand-list-title">'
        '<div class="panel-head">'
        '<h2 id="eval-cand-list-title">脱敏候选样本池</h2>'
        f'<span class="period-chip">共 {len(cand_items)} 条</span>'
        "</div>"
        f"{list_body}"
        "</section>"
    )

    return f'<div class="dashboard-grid">{scan_panel}{list_panel}</div>'
