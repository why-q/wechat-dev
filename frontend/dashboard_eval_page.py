from __future__ import annotations

from collections.abc import (
    Mapping,
    Sequence,
)
from typing import Any
from support_backend.eval_schema import EvalCase
from .dashboard_eval_cases import (
    _render_cases_tab,
)
from .dashboard_eval_constants import (
    _VALID_TABS,
)
from .dashboard_eval_reports import (
    _esc,
    _render_notice,
)
from .dashboard_eval_runs import (
    _render_runs_tab,
)
from .dashboard_eval_sandbox import (
    _render_candidates_tab,
    _render_sandbox_tab,
)

def render_eval_workbench(
    *,
    active_tab: str = "runs",
    active_report: Mapping[str, Any] | None = None,
    history_reports: Sequence[Mapping[str, Any]] = (),
    history_count: int | None = None,
    running_job: Mapping[str, Any] | None = None,
    cases: Sequence[EvalCase] = (),
    custom_case_ids: set[str] | frozenset[str] = frozenset(),
    corpus_gap_warnings: Sequence[str] = (),
    sandbox_result: Mapping[str, Any] | None = None,
    sandbox_form_defaults: Mapping[str, str] | None = None,
    candidates: Sequence[Mapping[str, Any]] = (),
    candidates_count: int | None = None,
    prefill_case: Mapping[str, Any] | None = None,
    split_filter: str = "all",
    category_filter: str = "all",
    status_filter: str = "all",
    query_filter: str = "",
    notice: str = "",
    notice_kind: str = "info",
    current_username: str = "admin",
) -> str:
    """Render pure HTML fragment (inner ``<main>``) for the 4-tab Evaluation Workbench."""
    tab = active_tab if active_tab in _VALID_TABS else "runs"
    clean_user = str(current_username or "admin").strip()

    page_head = (
        '<section class="page-head page-head--compact" aria-labelledby="eval-page-title">'
        '<div class="page-title-group">'
        '<h1 id="eval-page-title">评测工作台</h1>'
        "</div>"
        '<div class="page-meta">'
        f'<span class="updated-at">操作员：{_esc(clean_user)}</span>'
        "</div>"
        "</section>"
    )

    resolved_history_count = (
        max(0, int(history_count))
        if history_count is not None
        else sum(1 for h in history_reports if isinstance(h, Mapping))
    )
    resolved_cand_count = (
        max(0, int(candidates_count))
        if candidates_count is not None
        else sum(1 for c in candidates if isinstance(c, Mapping))
    )
    tabs_spec: tuple[tuple[str, str, str, int | None], ...] = (
        ("runs", "/dashboard/eval?tab=runs", "评测报告", resolved_history_count),
        ("cases", "/dashboard/eval?tab=cases", "基准题库", len(cases)),
        ("sandbox", "/dashboard/eval?tab=sandbox", "单题试跑", None),
        ("candidates", "/dashboard/eval?tab=candidates", "异常样本", resolved_cand_count),
    )
    tab_links: list[str] = []
    for key, href, label, cnt in tabs_spec:
        current_attr = ' aria-current="page"' if tab == key else ""
        cnt_html = f' <span class="view-tab-count">{cnt}</span>' if cnt is not None else ""
        tab_links.append(f'<a href="{href}"{current_attr}>{_esc(label)}{cnt_html}</a>')
    tabs_html = f'<nav class="view-tabs" aria-label="评测工作台视图">{"".join(tab_links)}</nav>'
    form_error = notice if notice_kind == "error" else ""
    notice_html = "" if form_error else _render_notice(notice, notice_kind)

    if tab == "cases":
        body_html = _render_cases_tab(
            cases=cases,
            corpus_gap_warnings=corpus_gap_warnings,
            prefill_case=prefill_case,
            split_filter=split_filter,
            category_filter=category_filter,
            query_filter=query_filter,
            form_error=form_error,
        )
    elif tab == "sandbox":
        effective_sandbox_defaults = sandbox_form_defaults
        if effective_sandbox_defaults is None and str(query_filter or "").strip():
            effective_sandbox_defaults = {"question": str(query_filter).strip()}
        body_html = _render_sandbox_tab(
            sandbox_result=sandbox_result,
            sandbox_form_defaults=effective_sandbox_defaults,
            form_error=form_error,
        )
    elif tab == "candidates":
        body_html = _render_candidates_tab(candidates=candidates, form_error=form_error)
    else:
        body_html = _render_runs_tab(
            active_report=active_report,
            history_reports=history_reports,
            running_job=running_job,
            status_filter=status_filter,
            cases=cases,
            form_error=form_error,
        )

    return f"{page_head}{tabs_html}{notice_html}{body_html}"
