"""Server-rendered HTML fragment for `/dashboard/admin/learned-rules` review & management."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import html
from typing import Any

from .learned_rules import LearnedRule

_TARGET_KIND_LABELS: dict[str, str] = {
    "preset": "固定模板",
    "greeting": "问候",
    "vague_complaint": "模糊抱怨",
    "unknown": "超出范围",
    "invalid": "噪音/无效",
}

_STATUS_META: dict[str, tuple[str, str]] = {
    "candidate": ("待审核", "badge--ochre"),
    "active": ("已生效", "badge--good"),
    "revoked": ("已停用", "badge--muted"),
    "denylisted": ("已拉黑", "badge--urgent"),
}

_SOURCE_LABELS: dict[str, str] = {
    "captured": "模型捕获",
    "auto_promoted": "自动晋升 (≥2人)",
    "human_approved": "馆员批准",
}

LEARNED_RESULT_NOTICES: dict[str, tuple[str, str]] = {
    "approved": ("规则已批准并热重载生效。", "info"),
    "rejected": ("规则已加入黑名单，后续不再自动提议。", "info"),
    "revoked": ("规则已停用并从内存热卸载。", "info"),
    "not-found": ("未找到对应的学习规则。", "error"),
    "invalid": ("操作失败：请检查规则格式（正则须以 ^ 开头、$ 结尾且禁止 .*）。", "error"),
}


def render_learned_rules_page(
    *,
    rules: Sequence[LearnedRule],
    summary: Mapping[str, int],
    active_status: str = "candidate",
    notice: tuple[str, str] | None = None,
) -> str:
    """Render the body HTML for `/dashboard/admin/learned-rules`."""
    safe_status = active_status if active_status in {"candidate", "active", "revoked", "denylisted", "all"} else "candidate"

    notice_html = ""
    if notice is not None:
        msg, kind = notice
        cls = "notice notice--error" if kind == "error" else "notice notice--info"
        notice_html = f'<div class="{cls}" role="status">{html.escape(msg)}</div>'

    cand_cnt = int(summary.get("candidate", 0))
    active_cnt = int(summary.get("active", 0))
    total_hits = int(summary.get("total_hits", 0))
    blocked_cnt = int(summary.get("revoked", 0)) + int(summary.get("denylisted", 0))

    kpi_html = (
        '<section class="kpi-grid">'
        f'<div class="kpi-card"><div class="kpi-label">待审核候选</div><div class="kpi-value">{cand_cnt}</div></div>'
        f'<div class="kpi-card"><div class="kpi-label">已生效热加载</div><div class="kpi-value">{active_cnt}</div></div>'
        f'<div class="kpi-card"><div class="kpi-label">累计前置命中</div><div class="kpi-value">{total_hits}</div></div>'
        f'<div class="kpi-card"><div class="kpi-label">已停用 / 拉黑</div><div class="kpi-value">{blocked_cnt}</div></div>'
        "</section>"
    )

    tabs = [
        ("candidate", "待审核候选", cand_cnt),
        ("active", "已生效", active_cnt),
        ("revoked", "已停用", int(summary.get("revoked", 0))),
        ("denylisted", "已拉黑", int(summary.get("denylisted", 0))),
        ("all", "全部", cand_cnt + active_cnt + blocked_cnt),
    ]
    tab_links = []
    for key, label, cnt in tabs:
        cur_cls = "tab-link is-active" if key == safe_status else "tab-link"
        tab_links.append(
            f'<a class="{cur_cls}" href="/dashboard/admin/learned-rules?status={key}">'
            f"{html.escape(label)} ({cnt})</a>"
        )
    tabs_html = f'<nav class="tab-bar" aria-label="规则状态筛选">{"".join(tab_links)}</nav>'

    if not rules:
        table_html = '<div class="empty-state">当前筛选条件下暂无自学习规则记录。</div>'
    else:
        rows_html: list[str] = []
        for rule in rules:
            kind_label = _TARGET_KIND_LABELS.get(rule.target_kind, rule.target_kind)
            st_label, st_cls = _STATUS_META.get(rule.status, (rule.status, "badge--muted"))
            src_label = _SOURCE_LABELS.get(rule.source, rule.source)
            conf_str = "-"
            if rule.min_confidence is not None and rule.max_confidence is not None:
                if abs(rule.max_confidence - rule.min_confidence) < 0.005:
                    conf_str = f"{rule.max_confidence:.2f}"
                else:
                    conf_str = f"{rule.min_confidence:.2f}–{rule.max_confidence:.2f}"
            target_display = (
                f"{kind_label} · <code>{html.escape(rule.target_id)}</code>"
                if rule.target_kind == "preset"
                else kind_label
            )
            pattern_html = f"<code>{html.escape(rule.normalized_pattern)}</code>"
            if rule.raw_example and rule.raw_example != rule.normalized_pattern:
                pattern_html += f'<div class="muted-small">例：{html.escape(rule.raw_example)}</div>'
            if rule.revoke_reason:
                pattern_html += f'<div class="muted-small">原因：{html.escape(rule.revoke_reason)}</div>'

            actions: list[str] = []
            if rule.status in ("candidate", "revoked"):
                actions.append(
                    f'<form method="post" action="/dashboard/admin/learned-rules/{rule.rule_id}/approve" style="display:inline">'
                    f'<input type="hidden" name="return_status" value="{safe_status}">'
                    '<button type="submit" class="button button--primary button--xs">批准生效</button>'
                    "</form>"
                )
                actions.append(
                    f'<details style="display:inline-block;margin-left:4px">'
                    '<summary class="button button--xs">改正则/编辑</summary>'
                    f'<form method="post" action="/dashboard/admin/learned-rules/{rule.rule_id}/approve" class="inline-edit-form" style="margin-top:6px;display:flex;gap:6px;flex-wrap:wrap;align-items:center">'
                    f'<input type="hidden" name="return_status" value="{safe_status}">'
                    '<select name="match_type" aria-label="匹配类型">'
                    f'<option value="exact"{" selected" if rule.match_type == "exact" else ""}>精确整句</option>'
                    f'<option value="regex"{" selected" if rule.match_type == "regex" else ""}>锚定正则 ^...$</option>'
                    "</select>"
                    f'<input type="text" name="normalized_pattern" value="{html.escape(rule.normalized_pattern)}" style="min-width:200px" required>'
                    '<button type="submit" class="button button--primary button--xs">保存并生效</button>'
                    "</form>"
                    "</details>"
                )
                actions.append(
                    f'<form method="post" action="/dashboard/admin/learned-rules/{rule.rule_id}/reject" style="display:inline;margin-left:4px">'
                    f'<input type="hidden" name="return_status" value="{safe_status}">'
                    '<button type="submit" class="button button--xs">拉黑</button>'
                    "</form>"
                )
            elif rule.status == "active":
                actions.append(
                    f'<form method="post" action="/dashboard/admin/learned-rules/{rule.rule_id}/revoke" style="display:inline">'
                    f'<input type="hidden" name="return_status" value="{safe_status}">'
                    '<button type="submit" class="button button--xs">停用卸载</button>'
                    "</form>"
                )
            elif rule.status == "denylisted":
                actions.append(
                    f'<form method="post" action="/dashboard/admin/learned-rules/{rule.rule_id}/approve" style="display:inline">'
                    f'<input type="hidden" name="return_status" value="{safe_status}">'
                    '<button type="submit" class="button button--xs">重新启用</button>'
                    "</form>"
                )

            rows_html.append(
                "<tr>"
                f"<td>#{rule.rule_id}</td>"
                f"<td>{pattern_html}</td>"
                f"<td>{target_display}</td>"
                f"<td><code>{html.escape(rule.match_type)}</code></td>"
                f"<td>{conf_str}</td>"
                f"<td>{rule.distinct_readers_count}人 / {rule.capture_count}次</td>"
                f"<td>{rule.hit_count}</td>"
                f'<td><span class="badge {st_cls}">{html.escape(st_label)}</span>'
                f'<div class="muted-small">{html.escape(src_label)}</div></td>'
                f"<td>{''.join(actions)}</td>"
                "</tr>"
            )

        table_html = (
            '<div class="table-wrap"><table class="data-table">'
            "<thead><tr>"
            "<th>ID</th><th>表达 / 正则</th><th>目标分流</th><th>模式</th>"
            "<th>置信度</th><th>捕获</th><th>命中</th><th>状态</th><th>操作</th>"
            "</tr></thead>"
            f"<tbody>{''.join(rows_html)}</tbody>"
            "</table></div>"
        )

    cli_tip = (
        '<p class="muted-small" style="margin-top:12px">'
        "运行期规则实时热加载生效；如需将已生效词库回写至 <code>1.*.md</code> 模板别名与词库 JSON，可执行："
        "<code>python -m support_backend export-learned-rules --dry-run</code>"
        "</p>"
    )

    return (
        '<header class="page-head">'
        "<div><h1>自学习词库</h1>"
        '<p class="page-subtitle">高置信度且 ≥2 位独立读者命中自动生效；低置信度或单次命中进入候选池待馆员批准。分诊审计标为误判时自动熔断。</p>'
        "</div></header>"
        f"{notice_html}{kpi_html}"
        f'<section class="card">{tabs_html}{table_html}{cli_tip}</section>'
    )
