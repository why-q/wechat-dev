from __future__ import annotations

import math
import re
from typing import (
    Any,
    Mapping,
    Sequence,
)
from urllib.parse import quote
from .dashboard_charts import (
    render_donut,
    render_grouped_pace_chart,
    render_micro_bar,
    render_sparkline,
    render_stack_hbar_list,
)
from support_backend.dashboard_page_support import PAGE_SIZE
from support_backend.db import (
    INBOX_FILTER_ALL,
    normalize_inbox_filter,
)

_IMAGE_PLACEHOLDER_TEXTS = frozenset({"[图片消息]", "[图片回复]", "[图片]"})
_VALID_VIEWS = frozenset({"all", "cases", "inbox", "feedback"})
_CASE_KIND_LABELS = {
    "staff_todo": "待办",
    "emergency": "紧急",
    "feedback": "反馈",
    "staff_action": "人工跟进",
}
_SENDER_ROLE_LABELS = {
    "reader": "读者",
    "user": "读者",
    "staff": "馆员",
    "librarian": "馆员",
    "admin": "馆员",
    "system": "系统",
    "assistant": "系统",
}
_FEEDBACK_STATUS_LABELS = {
    "recorded": ("已记录", "muted"),
    "open": ("待阅", "ochre"),
    "new": ("待阅", "ochre"),
    "pending": ("待阅", "ochre"),
    "reviewed": ("已阅", "good"),
    "closed": ("已处理", "good"),
    "resolved": ("已处理", "good"),
}
_STROKE_BY_CLASS = {
    "c-rust": "var(--rust)",
    "c-ochre": "var(--ochre)",
    "c-teal": "var(--teal)",
    "c-green": "var(--green)",
    "c-ink": "var(--ink)",
    "c-slate": "var(--slate)",
    "c-muted": "var(--c-muted-bg)",
}
_HM_PATTERN = re.compile(r"\b(\d{2}:\d{2})\b")
def _int(value: object, default: int = 0) -> int:
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        return default
def _float_or_none(value: object) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        return None
    return num if math.isfinite(num) else None
def _truncate(text: str, limit: int = 48) -> str:
    cleaned = " ".join(str(text or "").split())
    if len(cleaned) <= limit:
        return cleaned
    return f"{cleaned[: max(1, limit - 1)]}…"
def _extract_hm(raw: object) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    match = _HM_PATTERN.search(text)
    return match.group(1) if match else text
def _format_avg_minutes(value: float) -> str:
    rounded = round(value, 1)
    if abs(rounded - round(rounded)) < 1e-9:
        return str(int(round(rounded)))
    return f"{rounded:.1f}"
def _safe_case_id(raw: object) -> str:
    try:
        return str(int(raw))  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        return quote(str(raw or "").strip(), safe="")
def _default_micro_bar(segments: Sequence[tuple[str, float]]) -> str:
    return render_micro_bar(list(segments), normalize=False)
def _default_sparkline(values: Sequence[int | float]) -> str:
    return render_sparkline(list(values))
def _default_donut(
    segments: Sequence[tuple[str, int, str]],
    *,
    center_value: str,
    center_label: str,
    aria_label: str = "",
) -> str:
    chart_segments = [
        (str(label), str(color), _STROKE_BY_CLASS.get(str(color), "var(--green)"), max(0, _int(count)))
        for label, count, color in segments
    ]
    return render_donut(
        chart_segments,
        center_num=center_value,
        center_sub=center_label,
        aria_label=aria_label,
        small=True,
        stack=False,
    )
def _default_pace_chart(
    hourly_pace: Sequence[Mapping[str, Any]],
    *,
    total_created: int | None = None,
    total_closed: int | None = None,
) -> str:
    rows = [dict(item) for item in hourly_pace if isinstance(item, Mapping)]
    tot_created = (
        max(0, _int(total_created))
        if total_created is not None
        else sum(max(0, _int(item.get("created"))) for item in rows)
    )
    tot_closed = (
        max(0, _int(total_closed))
        if total_closed is not None
        else sum(max(0, _int(item.get("closed"))) for item in rows)
    )
    if not rows or (tot_created == 0 and tot_closed == 0):
        return '<p class="panel-note">今日暂无工单入队或结案记录。</p>'
    return render_grouped_pace_chart(
        rows,
        total_created=tot_created,
        total_closed=tot_closed,
    )
def _default_hbar(
    items: Sequence[tuple[str, int, str]],
    *,
    aria_label: str = "",
    show_stack_bar: bool = True,
) -> str:
    chart_items = [(str(label), str(color), max(0, _int(count))) for label, count, color in items]
    if sum(count for _, _, count in chart_items) == 0:
        return '<p class="panel-note">暂无已结耗时分布数据。</p>'
    return render_stack_hbar_list(
        chart_items,
        show_stack_bar=show_stack_bar,
        aria_label=aria_label,
    )
def _librarian_url(
    *,
    view: str = "all",
    show_closed: bool = False,
    hide_auto_replied: bool = False,
    inbox_filter: str | None = None,
    page_size: int = PAGE_SIZE,
    explicit_page_size: bool = False,
    cases_page: int = 1,
    emergency_page: int = 1,
    closed_page: int = 1,
    inbox_page: int = 1,
) -> str:
    resolved_filter = normalize_inbox_filter(inbox_filter, hide_auto_replied=hide_auto_replied)
    params: list[str] = []
    if view in _VALID_VIEWS and view != "all":
        params.append(f"view={view}")
    if show_closed:
        params.append("show=all")
    if resolved_filter != INBOX_FILTER_ALL:
        params.append(f"inbox_filter={resolved_filter}")
    if explicit_page_size or page_size != PAGE_SIZE:
        params.append(f"page_size={int(page_size)}")
    if cases_page > 1:
        params.append(f"cases_page={int(cases_page)}")
    if emergency_page > 1:
        params.append(f"emergency_page={int(emergency_page)}")
    if closed_page > 1:
        params.append(f"closed_page={int(closed_page)}")
    if inbox_page > 1:
        params.append(f"inbox_page={int(inbox_page)}")
    return f"/dashboard/librarian?{'&'.join(params)}" if params else "/dashboard/librarian"
