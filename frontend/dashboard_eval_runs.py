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
from support_backend.eval_schema import EvalCase
from .dashboard_eval_constants import (
    _CATEGORY_LABELS,
    _LAYER_LABELS,
    _SPLIT_LABELS,
    _VALID_STATUS_FILTERS,
)
from .dashboard_eval_kpis import (
    _gate_badge_html,
    _render_kpi_strip,
    _status_badge_html,
)
from .dashboard_eval_reports import (
    _esc,
    _fmt_ms,
    _is_safe_http_url,
    _render_notice,
    _safe_float,
    _safe_int,
    _summarize_report,
    _url_q,
)

def _render_runs_tab(
    *,
    active_report: Mapping[str, Any] | None,
    history_reports: Sequence[Mapping[str, Any]],
    running_job: Mapping[str, Any] | None,
    status_filter: str,
    cases: Sequence[EvalCase] = (),
    form_error: str = "",
) -> str:
    summary = _summarize_report(active_report, cases=cases)
    clean_status = status_filter if status_filter in _VALID_STATUS_FILTERS else "all"
    is_running = (
        isinstance(running_job, Mapping)
        and bool(running_job)
        and str(running_job.get("status") or "running").strip().lower() == "running"
    )
    has_job_banner = isinstance(running_job, Mapping) and bool(running_job)
    disabled_attr = " disabled" if is_running else ""

    running_banner = ""
    if has_job_banner:
        job_id = str(running_job.get("job_id") or "").strip()
        job_layer = str(running_job.get("layer") or "").strip()
        job_split = str(running_job.get("split") or "").strip()
        job_started = str(running_job.get("started_at_utc8") or "").strip()
        job_status = str(running_job.get("status") or "running").strip().lower()
        interrupted = bool(running_job.get("interrupted"))
        job_error = str(running_job.get("error") or "").strip()
        job_total = max(0, _safe_int(running_job.get("total_cases"), 0))
        job_done = max(0, _safe_int(running_job.get("completed"), 0))
        job_pct = max(0.0, min(100.0, _safe_float(running_job.get("pct"), 0.0)))
        if job_pct == 0.0 and job_total > 0 and job_done > 0:
            job_pct = min(100.0, (job_done / job_total) * 100.0)
        job_pass = max(0, _safe_int(running_job.get("passed"), 0))
        job_fail = max(0, _safe_int(running_job.get("failed"), 0))
        job_infra = max(0, _safe_int(running_job.get("infra_errors"), 0))
        job_elapsed = max(0.0, _safe_float(running_job.get("elapsed_seconds"), 0.0))
        job_eta_raw = running_job.get("eta_seconds")
        eta_text = (
            f"预计剩余约 {max(0.0, _safe_float(job_eta_raw)):.0f}s"
            if is_running and job_eta_raw is not None
            else ("计算预计耗时中…" if is_running else "")
        )
        cur_cid = str(running_job.get("current_case_id") or "").strip()
        cur_q = str(running_job.get("current_question") or "").strip()
        last_stage = str(running_job.get("last_stage_path") or "").strip()
        last_text = (
            f"{cur_cid} · {cur_q}（{last_stage or '处理中'}）"
            if cur_cid
            else ("正在初始化模型客户端与隔离临时 SQLite…" if is_running else "—")
        )

        recent_raw = running_job.get("recent_events")
        feed_lis: list[str] = []
        if isinstance(recent_raw, Sequence) and not isinstance(recent_raw, (str, bytes)):
            for ev in recent_raw[:8]:
                if not isinstance(ev, Mapping):
                    continue
                ev_st = str(ev.get("status") or "").strip().lower()
                ev_cid = str(ev.get("case_id") or "").strip()
                ev_q = str(ev.get("question") or "（无文本）").strip()
                ev_stage = str(ev.get("stage_path") or "—").strip()
                ev_ms = _fmt_ms(ev.get("duration_ms"))
                feed_summary = f'{_status_badge_html(ev_st)} <code class="eval-code">{_esc(ev_cid)}</code> · {_esc(ev_q)}'
                feed_detail = (
                    f'<p class="eval-case-question">{_esc(ev_q)}</p>'
                    f'<p class="panel-note"><code class="eval-code">{_esc(ev_stage)}</code> · {_esc(ev_ms)}</p>'
                )
                feed_lis.append(
                    f'<li class="eval-progress-feed-item">'
                    f'{compact_item(feed_summary, feed_detail, key=f"eval-recent-{ev_cid}")}</li>'
                )
        if is_running and not feed_lis:
            feed_lis.append('<li class="panel-note">等待首道题目完成…</li>')
        feed_html = f'<ul class="eval-progress-feed" id="eval-prog-feed">{"".join(feed_lis)}</ul>' if feed_lis else ""
        card_cls = "eval-progress-card eval-progress-card--failed" if job_status == "failed" else "eval-progress-card"
        head_title = "后台评测任务运行中" if is_running else "后台评测任务异常中断"
        spinner_html = '<span class="eval-spinner" aria-hidden="true"></span>' if is_running else ""
        err_html = ""
        if interrupted:
            head_title = "后台评测任务因服务退出中断"
            err_html = '<p class="panel-note">已保留最后进度。任务未自动重跑，如有需要可手动发起评测。</p>'
        elif job_error:
            err_html = f'<p class="form-notice form-notice--error" role="alert">执行异常：{_esc(job_error)}</p>'
        running_banner = (
            f'<div class="{card_cls}" id="eval-live-progress" data-running="{"1" if is_running else "0"}" role="status">'
            '<div class="eval-progress-head">'
            '<div class="eval-running-info">'
            f"{spinner_html}"
            f"<strong>{_esc(head_title)}</strong>"
            f'<code class="eval-code">{_esc(job_id or "job")}</code>'
            f'<span>{_esc(_LAYER_LABELS.get(job_layer, job_layer))} · {_esc(_SPLIT_LABELS.get(job_split, job_split))}</span>'
            f'<span class="badge {"urgent" if job_status == "failed" else "ochre"}" id="eval-prog-status">{_esc("中断" if interrupted else job_status)}</span>'
            f'{f"<span>开始于 {_esc(job_started)}</span>" if job_started else ""}'
            "</div>"
            '<a class="button button--quiet button--xs" href="/dashboard/eval?tab=runs">刷新进度</a>'
            "</div>"
            f"{err_html}"
            '<div class="eval-progress-bar-wrap">'
            '<div class="eval-progress-bar-meta">'
            f'<strong id="eval-prog-label">已完成 {job_done} / {job_total} 题（{job_pct:.1f}%）</strong>'
            f'<span class="panel-note" id="eval-prog-time">已耗时 {job_elapsed:.1f}s{f" · {eta_text}" if eta_text else ""}</span>'
            "</div>"
            '<div class="eval-progress-track" aria-hidden="true">'
            f'<span class="eval-progress-fill" id="eval-prog-bar" style="--w: {job_pct:.1f}%"></span>'
            "</div>"
            "</div>"
            '<div class="eval-progress-stats">'
            f'<span class="badge good" id="eval-prog-pass">通过 {job_pass}</span>'
            f'<span class="badge urgent" id="eval-prog-fail">失败 {job_fail}</span>'
            f'<span class="badge {"urgent" if job_infra > 0 else "muted"}" id="eval-prog-infra">infra_error {job_infra}</span>'
            f'<span class="panel-note" id="eval-prog-last">最近完成：{_esc(last_text)}</span>'
            "</div>"
            f"{feed_html}"
            "</div>"
        )

    dev_count = sum(1 for c in cases if c.split == "dev")
    holdout_count = sum(1 for c in cases if c.split == "holdout")
    total_case_count = len(cases)

    run_form = (
        _render_notice(form_error, "error")
        + '<form class="eval-run-form" method="post" action="/dashboard/eval/run" '
        'data-pending-immediate="1" data-pending-title="正在启动评测任务" '
        'data-pending-desc="正在加载评测集并准备隔离临时运行环境，请稍候…">'
        '<label class="eval-field">评测层级 (layer)'
        '<select class="form-control" name="layer">'
        '<option value="deterministic">deterministic · 离线规则（0 费用 / &lt;0.5s）</option>'
        '<option value="retrieval">retrieval · 向量召回（Embedding / ~2s）</option>'
        '<option value="e2e" selected>e2e · 全链路端到端（完整编排）</option>'
        "</select></label>"
        '<label class="eval-field">评测集切分 (split)'
        '<select class="form-control" name="split">'
        f'<option value="dev" selected>dev · 调参集 ({dev_count} 题)</option>'
        f'<option value="holdout">holdout · 冻结验收集 ({holdout_count} 题)</option>'
        f'<option value="all">all · 全量 {total_case_count} 题</option>'
        "</select></label>"
        '<label class="eval-field">评测并发数 (concurrency)'
        '<select class="form-control" name="concurrency">'
        '<option value="1" selected>1 · 串行防限流（默认）</option>'
        '<option value="2">2 · 低并发</option>'
        '<option value="4">4 · 较快（高配额专用）</option>'
        "</select></label>"
        '<label class="eval-field">异常自动重试 (retry_errors)'
        '<select class="form-control" name="retry_errors">'
        '<option value="0">0 · 不重试</option>'
        '<option value="1" selected>1 · 退避重试 1 次</option>'
        '<option value="2">2 · 退避重试 2 次</option>'
        "</select></label>"
        '<label class="eval-checkbox-label">'
        '<input type="checkbox" name="use_judge" value="1">'
        "<span>启用 LLM 语义复核</span>"
        "</label>"
        '<div class="eval-run-actions">'
        f'<button class="button" type="submit"{disabled_attr}>'
        f'{"评测运行中…" if is_running else "开始运行评测"}'
        "</button>"
        "</div>"
        "</form>"
    )
    run_dialog = action_dialog("eval-run-config", "配置评测", run_form, opened=bool(form_error))
    action_panel = (
        '<section class="panel panel--span-12" aria-labelledby="eval-run-bar-title">'
        '<div class="panel-head">'
        '<h2 id="eval-run-bar-title">发起评测</h2>'
        '<div class="eval-run-actions">'
        f'<span class="period-chip">{_esc(summary["created_at"] or "按需触发")}</span>'
        f'{run_dialog}</div></div>{running_banner}</section>'
    )

    kpi_html = _render_kpi_strip(summary)

    # Left panel: Category breakdown + validation errors / gap warnings if present
    by_cat = summary["by_category"]
    if by_cat:
        cat_rows: list[str] = []
        for item in by_cat:
            pct = float(item["pct"])
            if pct >= 90.0:
                color_cls = "c-green"
            elif pct >= 80.0:
                color_cls = "c-teal"
            elif pct >= 60.0:
                color_cls = "c-ochre"
            else:
                color_cls = "c-rust"
            bar_w = max(2.0, min(100.0, pct)) if item["passed"] > 0 else 0.0
            fill_cls = "bar-fill" if color_cls == "c-green" else f"bar-fill {color_cls}"
            infra_note = f" · {item['infra_error']} 异常" if item["infra_error"] > 0 else ""
            cat_rows.append(
                '<li class="hbar-row">'
                f'<span class="hbar-label"><span class="swatch {color_cls}"></span>{_esc(item["label"])}</span>'
                f'<span class="bar-track" aria-hidden="true"><span class="{fill_cls}" style="--bar-size: {bar_w:.1f}%"></span></span>'
                f'<span class="hbar-val">{item["passed"]}/{item["total"]}{_esc(infra_note)}<span>{pct:.1f}%</span></span>'
                "</li>"
            )
        cat_body = f'<ol class="hbar-list eval-hbar-list" aria-label="按类别通过率分布">{"".join(cat_rows)}</ol>'
    else:
        cat_body = '<p class="panel-note">当前报告暂无分类通过率数据。</p>'

    extra_notes: list[str] = []
    val_errors = summary["validation_errors"]
    if val_errors:
        items_li = "".join(f'<li>{compact_item(_esc(err), f"<p>{_esc(err)}</p>")}</li>' for err in val_errors)
        extra_notes.append(
            '<div class="eval-reasons-box" style="margin-top:12px">'
            f"<strong>Schema / 语料锚点校验错误（{len(val_errors)}）</strong>"
            f'<ul class="eval-reasons-list">{items_li}</ul>'
            "</div>"
        )
    report_gap_warnings = summary["corpus_gap_warnings"]
    if report_gap_warnings:
        items_li = "".join(f'<li>{compact_item(_esc(w), f"<p>{_esc(w)}</p>")}</li>' for w in report_gap_warnings)
        extra_notes.append(
            '<div class="form-notice form-notice--warn" style="margin-top:12px;margin-bottom:0">'
            f"<strong>语料缺口升级提示（{len(report_gap_warnings)}）</strong>"
            f'<ul class="eval-reasons-list">{items_li}</ul>'
            "</div>"
        )

    cat_panel = (
        '<section class="panel panel--span-7" aria-labelledby="eval-cat-title">'
        '<div class="panel-head">'
        '<div><h2 id="eval-cat-title">分类通过率</h2></div>'
        f'<span class="period-chip">{_esc(_SPLIT_LABELS.get(summary["split"], summary["split"] or "—"))}</span>'
        "</div>"
        f'{cat_body}{"".join(extra_notes)}'
        "</section>"
    )

    # Right panel: History reports switcher
    active_report_id = summary["report_id"]
    history_items = [h for h in history_reports if isinstance(h, Mapping)]
    if history_items:
        h_lis: list[str] = []
        for h in history_items:
            rid = str(h.get("report_id") or "").strip()
            created = str(h.get("created_at") or "").strip()
            h_layer = str(h.get("layer") or "").strip()
            h_split = str(h.get("split") or "").strip()
            h_incomplete = bool(h.get("incomplete", False))
            h_passed = bool(h.get("passed", False))
            h_summary = str(h.get("summary_text") or "").strip()
            h_state = "INCOMPLETE" if h_incomplete else ("PASS" if h_passed else "FAIL")
            is_current = bool(rid and rid == active_report_id)
            current_attr = ' aria-current="true"' if is_current else ""
            current_badge = '<span class="badge good">当前报告</span> ' if is_current else ""
            href = f"/dashboard/eval?tab=runs&report_id={_url_q(rid)}"
            if clean_status != "all":
                href += f"&status={_url_q(clean_status)}"
            h_title = (
                f'{current_badge}{_gate_badge_html(h_state)} {_esc(rid or "report")} · '
                f'{_esc(h_layer or "eval")} · {_esc(h_split or "all")}'
            )
            h_body = (
                f'<p class="eval-history-sub">{_esc(rid or "report")} · {_esc(h_layer or "eval")} · {_esc(h_split or "all")}</p>'
                f'<p class="eval-history-sub">{_esc(h_summary or created or "点击查看该次评测明细")}</p>'
                f'{f"<span class=\"queue-time\">{_esc(created)}</span>" if (created and h_summary) else ""}'
            )
            h_lis.append(
                f'<li>{compact_item(h_title, h_body)}'
                f'<a class="icon-btn" href="{_esc(href)}"{current_attr} '
                f'aria-label="查看报告 {_esc(rid)}" title="查看报告">'
                '<svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" '
                'stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
                '<path d="M3 1.5h6l4 4v9H3zM9 1.5v4h4M5.5 8.5h5M5.5 11.5h3"/>'
                '</svg></a></li>'
            )
        history_body = f'<ul class="eval-history-list">{"".join(h_lis)}</ul>'
    else:
        history_body = '<p class="panel-note">暂无历史评测报告记录。</p>'

    history_panel = (
        '<section class="panel panel--span-5" aria-labelledby="eval-history-title">'
        '<div class="panel-head">'
        '<h2 id="eval-history-title">历史报告切换</h2>'
        f'<span class="period-chip">{len(history_items)} 份</span>'
        "</div>"
        f"{history_body}"
        "</section>"
    )

    # Bottom panel: Per-case diagnostic table
    all_rows = summary["rows"]
    cnt_all = len(all_rows)
    cnt_fail = sum(1 for r in all_rows if r["status"] == "fail")
    cnt_infra = sum(1 for r in all_rows if r["status"] == "infra_error")
    cnt_gap = sum(
        1 for r in all_rows if r["abstain_reason"] == "corpus_gap" or bool(r["gap_topic"])
    )

    def _matches_filter(row: Mapping[str, Any]) -> bool:
        if clean_status == "fail":
            return row["status"] == "fail"
        if clean_status == "infra_error":
            return row["status"] == "infra_error"
        if clean_status == "corpus_gap":
            return row["abstain_reason"] == "corpus_gap" or bool(row["gap_topic"])
        return True

    filtered_rows = [r for r in all_rows if _matches_filter(r)]

    rid_param = f"&report_id={_url_q(active_report_id)}" if active_report_id else ""
    pill_specs = (
        ("all", f"全部 ({cnt_all})"),
        ("fail", f"仅失败 ({cnt_fail})"),
        ("infra_error", f"infra_error ({cnt_infra})"),
        ("corpus_gap", f"corpus_gap ({cnt_gap})"),
    )
    pill_links: list[str] = []
    for key, label in pill_specs:
        href = f"/dashboard/eval?tab=runs{rid_param}&status={_url_q(key)}"
        cur = ' aria-current="true"' if clean_status == key else ""
        pill_links.append(f'<a href="{_esc(href)}"{cur}>{_esc(label)}</a>')
    filter_pills_html = (
        f'<div class="case-filter-toggle" role="navigation" aria-label="题目诊断筛选">{"".join(pill_links)}</div>'
    )

    if not summary["has_report"]:
        diag_body = '<p class="panel-note">尚未加载评测报告。点击「配置评测」发起评测，或从历史报告中选择一份。</p>'
    elif not filtered_rows:
        diag_body = '<p class="panel-note">当前筛选条件下没有需要展示的题目记录。</p>'
    else:
        diag_items: list[str] = []
        for row in filtered_rows:
            cid = row["case_id"] or "—"
            q_text = row["question"] or "（无文本输入 / 事件消息）"
            exp_act = row["expected_action"] or "—"
            act_act = row["actual_action"] or "—"
            stage = row["stage_path"] or "—"
            ms_str = _fmt_ms(row["total_ms"])
            status_badge = _status_badge_html(row["status"])
            gap_badge = (
                f'<span class="badge ochre">gap:{_esc(row["gap_topic"] or "corpus_gap")}</span>'
                if (row["abstain_reason"] == "corpus_gap" or row["gap_topic"])
                else ""
            )

            # Decision confidence & route
            dec_route = row["decision_route"] or "—"
            conf_raw = row["decision_confidence"]
            conf_str = f"{_safe_float(conf_raw):.2f}" if conf_raw is not None else "—"
            dec_ms_str = _fmt_ms(row["decision_duration_ms"])

            # Citation rendering
            src_url = row["source_url"]
            sec_title = row["section_title"]
            preset_id = row["preset_id"] or row["decision_preset_id"]
            citation_parts: list[str] = []
            if preset_id:
                citation_parts.append(f'预设模板：<code class="eval-code">{_esc(preset_id)}</code>')
            if sec_title:
                citation_parts.append(f"小节：<strong>{_esc(sec_title)}</strong>")
            if src_url:
                if _is_safe_http_url(src_url):
                    citation_parts.append(
                        f'来源：<a class="eval-link-ext" href="{_esc(src_url)}" '
                        f'target="_blank" rel="noopener noreferrer">{_esc(src_url)}</a>'
                    )
                else:
                    citation_parts.append(f'来源：<code class="eval-code">{_esc(src_url)}</code>')
            citation_html = " · ".join(citation_parts) if citation_parts else '<span class="panel-note">无出处元数据</span>'

            # Citation & facts match badges
            match_badges: list[str] = []
            if row["matched_citation"] is True:
                match_badges.append('<span class="badge good">出处匹配</span>')
            elif row["matched_citation"] is False:
                match_badges.append('<span class="badge urgent">出处不匹配</span>')
            if row["matched_facts"] is True:
                match_badges.append('<span class="badge good">事实锚点全命中</span>')
            elif row["matched_facts"] is False:
                match_badges.append('<span class="badge urgent">事实锚点缺失/命中禁词</span>')
            if row["create_staff_todo"] is True:
                match_badges.append('<span class="badge ochre">建人工待办</span>')
            elif row["create_staff_todo"] is False:
                match_badges.append('<span class="badge muted">未建待办</span>')
            if row["top_score"] is not None:
                match_badges.append(
                    f'<span class="badge eval-badge-teal">TopScore {_safe_float(row["top_score"]):.3f}</span>'
                )
            dec_err_code = str(row.get("decision_error_code") or "").strip()
            t2_err_code = str(row.get("tier2_error_code") or "").strip()
            if dec_err_code:
                match_badges.append(
                    f'<span class="badge urgent">Decision错误: {_esc(dec_err_code)}</span>'
                )
            if t2_err_code:
                match_badges.append(
                    f'<span class="badge urgent">Tier2错误: {_esc(t2_err_code)}</span>'
                )

            reasons_html = ""
            if row["reasons"]:
                r_lis = "".join(f"<li>{_esc(reason)}</li>" for reason in row["reasons"])
                reasons_html = (
                    '<div class="eval-reasons-box">'
                    "<strong>失败 / 异常诊断原因</strong>"
                    f'<ul class="eval-reasons-list">{r_lis}</ul>'
                    "</div>"
                )

            judge_html = ""
            if row["judge"]:
                j_verdict_raw = row["judge"].get("verdict")
                if j_verdict_raw is None:
                    j_verdict_raw = row["judge"].get("passed")
                j_verdict = "" if j_verdict_raw is None else str(j_verdict_raw)
                j_reason = str(row["judge"].get("reason") or row["judge"].get("explanation") or "")
                judge_html = (
                    '<div class="eval-detail-card">'
                    '<span class="eval-detail-label">LLM 语义复核 (--judge)</span>'
                    f'<p class="panel-note"><strong>{_esc(j_verdict)}</strong>'
                    f'{f" · {_esc(j_reason)}" if j_reason else ""}</p>'
                    "</div>"
                )

            retrieved_chunks = row.get("retrieved") or []
            if row["reply_text"]:
                right_card_label = "系统回复预览"
                reply_block = f'<pre class="eval-pre">{_esc(row["reply_text"])}</pre>'
            elif retrieved_chunks:
                right_card_label = "向量召回 Top-K 命中明细"
                chunk_lines: list[str] = []
                for entry in retrieved_chunks:
                    r_rank = entry.get("rank", "?")
                    r_file = str(entry.get("file_name") or "—")
                    r_sec = str(entry.get("section_title") or "—")
                    r_score = entry.get("score")
                    score_txt = f"{_safe_float(r_score):.4f}" if r_score is not None else "—"
                    hit_mark = " ✓" if (row["matched_rank"] is not None and r_rank == row["matched_rank"]) else ""
                    chunk_lines.append(f"#{r_rank} [{score_txt}] {r_file} / {r_sec}{hit_mark}")
                reply_block = f'<pre class="eval-pre">{_esc(chr(10).join(chunk_lines))}</pre>'
            else:
                right_card_label = "系统回复预览"
                reply_block = '<p class="panel-note">（无回复正文 / 已静默忽略）</p>'

            diag_summary = f'{status_badge} <code class="eval-code">{_esc(cid)}</code> · {_esc(q_text)}'
            diag_detail = (
                '<div class="eval-diag-body">'
                f"{reasons_html}"
                '<div class="eval-kv-chips">'
                f'<span>题号：<code class="eval-code">{_esc(cid)}</code></span>{status_badge}'
                f'<span>预期：<code class="eval-code">{_esc(exp_act)}</code></span>'
                f'<span>实际：<code class="eval-code">{_esc(act_act)}</code></span>'
                f'{gap_badge}<span>耗时：{_esc(ms_str)}</span>'
                f'<span>切分：<code class="eval-code">{_esc(row["split"] or "—")}</code></span>'
                f'<span>类别：<code class="eval-code">{_esc(_CATEGORY_LABELS.get(row["category"], row["category"] or "—"))}</code></span>'
                f'<span>阶段路径：<code class="eval-code">{_esc(stage)}</code></span>'
                f'<span>决策路由：<code class="eval-code">{_esc(dec_route)}</code>（置信度 {_esc(conf_str)} · {_esc(dec_ms_str)}）</span>'
                f'{"".join(match_badges)}'
                "</div>"
                '<div class="eval-detail-grid">'
                '<div class="eval-detail-card">'
                '<span class="eval-detail-label">测试提问与出处核对</span>'
                f'<p class="eval-case-question" style="margin-bottom:8px">{_esc(q_text)}</p>'
                f'<div class="panel-note">{citation_html}</div>'
                "</div>"
                '<div class="eval-detail-card">'
                f'<span class="eval-detail-label">{_esc(right_card_label)}</span>'
                f"{reply_block}"
                "</div>"
                "</div>"
                f"{judge_html}"
                "</div>"
            )
            diag_items.append(f'<li class="eval-diag-item">{compact_item(diag_summary, diag_detail)}</li>')

        diag_body = f'<ul class="eval-diag-list">{"".join(diag_items)}</ul>'

    diag_panel = (
        '<section class="panel panel--span-12" aria-labelledby="eval-diag-title">'
        '<div class="panel-head">'
        '<div><h2 id="eval-diag-title">题目明细</h2>'
        f'<span class="period-chip">{len(filtered_rows)} / {cnt_all} 题</span></div>'
        f"{filter_pills_html}"
        "</div>"
        f"{diag_body}"
        "</section>"
    )

    return f'{kpi_html}<div class="dashboard-grid">{action_panel}{cat_panel}{history_panel}{diag_panel}</div>'
