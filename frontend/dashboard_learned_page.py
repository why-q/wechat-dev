from __future__ import annotations

from collections.abc import (
    Mapping,
    Sequence,
)
import html
from support_backend.learned_rules import (
    LearnedRule,
    TargetTemplate,
)
from .dashboard_controls import render_notice_html
from .dashboard_learned_rows import (
    _render_rule_row,
    _render_status_options,
    _render_target_options,
    _render_template_row,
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
        if visible_templates:
            template_rows = "".join(
                _render_template_row(
                    tpl,
                    index=index,
                    rules=rules_by_key.get(tpl.target_key, ()),
                    all_templates=templates,
                    template_map=template_map,
                    return_query=return_query,
                    show_markdown_edit_links=show_markdown_edit_links,
                )
                for index, tpl in enumerate(visible_templates)
            )
            cards.append(f'<section class="panel panel--span-12">{template_rows}</section>')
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

    return f"{notice_html}{metric_html}{toolbar_html}{body_html}"
