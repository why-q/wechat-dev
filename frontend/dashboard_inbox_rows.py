from __future__ import annotations

from collections.abc import (
    Mapping,
    Sequence,
)
from datetime import (
    datetime,
    timezone,
)
from support_backend.db import (
    INBOX_FILTER_ALL,
    INBOX_FILTER_HIDE_AUTO,
    INBOX_FILTER_HIDE_REPLIED,
    normalize_inbox_filter,
)
from support_backend.shared import escape_html
from support_backend.dashboard_page_support import PAGE_SIZE
from .dashboard_inbox_common import (
    _AUTO_REPLY_KIND_LABELS,
    _HANDOFF_TRIGGER_KINDS,
    _IMAGE_PLACEHOLDER_TEXTS,
    _SHANGHAI,
    _UNSENT_LABELS,
    _format_operator_identity_label,
    _format_remaining_short,
    _format_reply_hm,
    _normalize_attachment,
    _safe_int,
)

def format_utc8_short(raw_stamp: object) -> str:
    """Render an ISO timestamp (UTC if naive) as UTC+8 ``MM-DD HH:MM``; unparsable input is returned as-is."""
    text = str(raw_stamp or "").strip()
    if not text:
        return ""
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return text
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(_SHANGHAI).strftime("%m-%d %H:%M")
def _inbox_paging_href(
    *,
    before: int | None,
    active_view: str,
    show_closed: bool,
    hide_auto_replied: bool = False,
    inbox_filter: str | None = None,
    inbox_page: int = 1,
    through_seq: int | None = None,
    cases_page: int = 1,
    emergency_page: int = 1,
    closed_page: int = 1,
    page_size: int = PAGE_SIZE,
) -> str:
    resolved_filter = normalize_inbox_filter(inbox_filter, hide_auto_replied=hide_auto_replied)
    params: list[str] = []
    if before is not None:
        params.append(f"before={int(before)}")
    if active_view != "all":
        params.append(f"view={active_view}")
    if show_closed:
        params.append("show=all")
    if resolved_filter != INBOX_FILTER_ALL:
        params.append(f"inbox_filter={resolved_filter}")
    if page_size != PAGE_SIZE:
        params.append(f"page_size={int(page_size)}")
    if cases_page > 1:
        params.append(f"cases_page={int(cases_page)}")
    if emergency_page > 1:
        params.append(f"emergency_page={int(emergency_page)}")
    if closed_page > 1:
        params.append(f"closed_page={int(closed_page)}")
    if before is None and inbox_page > 1:
        params.append(f"inbox_page={inbox_page}:{through_seq}")
    if before is not None:
        return f"?{'&'.join(params)}"
    if params:
        return f"/dashboard/librarian?{'&'.join(params)}"
    return "/dashboard/librarian"
def _render_inbox_filter_toggle(
    *,
    active_view: str,
    show_closed: bool,
    hide_auto_replied: bool = False,
    inbox_filter: str | None = None,
    cases_page: int = 1,
    emergency_page: int = 1,
    closed_page: int = 1,
    page_size: int = PAGE_SIZE,
) -> str:
    resolved_filter = normalize_inbox_filter(inbox_filter, hide_auto_replied=hide_auto_replied)
    all_href = _inbox_paging_href(
        before=None,
        active_view=active_view,
        show_closed=show_closed,
        inbox_filter=INBOX_FILTER_ALL,
        cases_page=cases_page,
        emergency_page=emergency_page,
        closed_page=closed_page,
        page_size=page_size,
    )
    unreplied_href = _inbox_paging_href(
        before=None,
        active_view=active_view,
        show_closed=show_closed,
        inbox_filter=INBOX_FILTER_HIDE_AUTO,
        cases_page=cases_page,
        emergency_page=emergency_page,
        closed_page=closed_page,
        page_size=page_size,
    )
    hide_replied_href = _inbox_paging_href(
        before=None,
        active_view=active_view,
        show_closed=show_closed,
        inbox_filter=INBOX_FILTER_HIDE_REPLIED,
        cases_page=cases_page,
        emergency_page=emergency_page,
        closed_page=closed_page,
        page_size=page_size,
    )
    all_curr = ' aria-current="true"' if resolved_filter == INBOX_FILTER_ALL else ""
    unreplied_curr = ' aria-current="true"' if resolved_filter == INBOX_FILTER_HIDE_AUTO else ""
    hide_replied_curr = ' aria-current="true"' if resolved_filter == INBOX_FILTER_HIDE_REPLIED else ""
    return (
        '<div class="case-filter-toggle" role="group" aria-label="私信回复状态筛选" data-inbox-filter-toggle="1">'
        f'<a href="{all_href}" data-inbox-filter="{INBOX_FILTER_ALL}"{all_curr}>全部私信</a>'
        f'<a href="{unreplied_href}" data-inbox-filter="{INBOX_FILTER_HIDE_AUTO}"{unreplied_curr}>隐藏智能客服已回复</a>'
        f'<a href="{hide_replied_href}" data-inbox-filter="{INBOX_FILTER_HIDE_REPLIED}"{hide_replied_curr}>隐藏已回复</a>'
        "</div>"
    )
def _row_auto_reply_info(row: Mapping[str, object]) -> tuple[bool, list[str]]:
    raw_auto = row.get("auto_replies")
    auto_replies = (
        raw_auto
        if isinstance(raw_auto, Sequence) and not isinstance(raw_auto, (str, bytes))
        else ()
    )
    sent_kinds = [
        str(rep.get("trigger_kind") or "").strip().lower()
        for rep in auto_replies
        if isinstance(rep, Mapping) and str(rep.get("status") or "").strip().lower() == "sent"
    ]
    if row.get("messages"):
        return bool(row.get("auto_replied")), sent_kinds
    return bool(row.get("auto_replied")) or bool(sent_kinds), sent_kinds
def _render_inbox_state(row: Mapping[str, object]) -> str:
    if bool(row.get("ignored")):
        return '<span class="badge muted case-state">已忽略</span>'
    is_auto_replied, sent_kinds = _row_auto_reply_info(row)
    if is_auto_replied:
        latest_kind = sent_kinds[-1] if sent_kinds else ""
        if latest_kind in _HANDOFF_TRIGGER_KINDS:
            return '<span class="badge ochre case-state">智能客服已回复·转人工</span>'
        return '<span class="badge good case-state">智能客服已回复</span>'
    if _row_has_staff_reply(row):
        return '<span class="badge good case-state">馆员已回复</span>'
    members = row.get("messages")
    if members:
        handled = [member.get("ignored") or member.get("auto_replied") or member.get("staff_replied") for member in members]
        if all(handled):
            return '<span class="badge good case-state">已处理</span>'
        if any(handled):
            return '<span class="badge ochre case-state">部分已处理 · 未回复</span>'
    return '<span class="badge teal case-state">未回复</span>'
def _inbox_form_state_inputs(
    *,
    active_view: str,
    show_closed: bool,
    hide_auto_replied: bool = False,
    inbox_filter: str | None = None,
    page_size: int = PAGE_SIZE,
    inbox_page: int = 1,
    cases_page: int = 1,
    emergency_page: int = 1,
    closed_page: int = 1,
    batch_seqs: str = "",
) -> str:
    show_val = "all" if show_closed else "open"
    filter_val = normalize_inbox_filter(inbox_filter, hide_auto_replied=hide_auto_replied)
    extra_hidden = ""
    if page_size != PAGE_SIZE:
        extra_hidden += f'<input type="hidden" name="page_size" value="{int(page_size)}">'
    if inbox_page > 1:
        extra_hidden += f'<input type="hidden" name="inbox_page" value="{int(inbox_page)}">'
    if cases_page > 1:
        extra_hidden += f'<input type="hidden" name="cases_page" value="{int(cases_page)}">'
    if emergency_page > 1:
        extra_hidden += f'<input type="hidden" name="emergency_page" value="{int(emergency_page)}">'
    if closed_page > 1:
        extra_hidden += f'<input type="hidden" name="closed_page" value="{int(closed_page)}">'
    if batch_seqs:
        extra_hidden += f'<input type="hidden" name="batch_seqs" value="{escape_html(batch_seqs)}">'
    return (
        f'<input type="hidden" name="view" value="{escape_html(active_view)}">'
        f'<input type="hidden" name="show" value="{show_val}">'
        f'<input type="hidden" name="inbox_filter" value="{filter_val}">'
        f"{extra_hidden}"
    )
def _row_has_staff_reply(row: Mapping[str, object]) -> bool:
    if bool(row.get("staff_replied")):
        return True
    if row.get("messages"):
        return False
    raw_staff = row.get("staff_replies")
    if isinstance(raw_staff, Sequence) and not isinstance(raw_staff, (str, bytes)):
        return any(
            isinstance(rep, Mapping)
            and str(rep.get("status") or "").strip().lower() == "sent"
            for rep in raw_staff
        )
    return False
def _render_auto_replies(
    row: Mapping[str, object],
    *,
    can_reply: bool = False,
    department: str | None = None,
    active_view: str = "all",
    show_closed: bool = False,
    hide_auto_replied: bool = False,
    inbox_filter: str | None = None,
    page_size: int = PAGE_SIZE,
    inbox_page: int = 1,
    cases_page: int = 1,
    emergency_page: int = 1,
    closed_page: int = 1,
    batch_seqs: str = "",
) -> tuple[str, bool]:
    raw_replies = row.get("auto_replies")
    if not isinstance(raw_replies, Sequence) or isinstance(raw_replies, (str, bytes)):
        return "", False
    seq = _safe_int(row.get("seq"), 0)
    raw_quota = row.get("reply_quota")
    quota = raw_quota if isinstance(raw_quota, Mapping) else {}
    quota_can_reply = bool(quota.get("can_reply", False))
    state_inputs = (
        _inbox_form_state_inputs(
            active_view=active_view,
            show_closed=show_closed,
            hide_auto_replied=hide_auto_replied,
            inbox_filter=inbox_filter,
            page_size=page_size,
            inbox_page=inbox_page,
            cases_page=cases_page,
            emergency_page=emergency_page,
            closed_page=closed_page,
            batch_seqs=batch_seqs,
        )
        if (can_reply and quota_can_reply)
        else ""
    )
    visible_parts: list[str] = []
    visible_statuses: set[str] = set()
    sent_kind = ""
    for rep in raw_replies:
        if not isinstance(rep, Mapping):
            continue
        content = str(rep.get("content") or "").strip()
        if not content:
            continue
        reply_id = _safe_int(rep.get("reply_id"), 0)
        kind = str(rep.get("trigger_kind") or "").strip().lower()
        kind_label = _AUTO_REPLY_KIND_LABELS.get(kind, "智能回复")
        hm = _format_reply_hm(rep.get("created_hm") or rep.get("created_at_utc") or "")
        status = str(rep.get("status") or "").strip().lower()
        visible_statuses.add(status)
        if status == "sent":
            sent_kind = kind
        operator = str(rep.get("operator_username") or "").strip()
        actions_html = ""
        if status == "shadow":
            cls = "inbox-auto-reply inbox-auto-reply--shadow"
            who = "智能客服（参考草稿 · 未发送）"
            if can_reply and quota_can_reply and seq > 0 and reply_id > 0:
                case = row.get("case_summary")
                can_send = kind != "campus_clarify" or (
                    isinstance(case, Mapping)
                    and (department is None or bool(department) and case.get("department") == department)
                )
                if kind == "campus_clarify" and batch_seqs:
                    anchor = next((member for member in row["messages"] if member["seq"] == rep.get("event_seq")), None)
                    can_send = bool(anchor and anchor.get("resolved_case_id") and anchor.get("can_manage"))
                actions_html = '<div class="inbox-auto-reply-actions">'
                if can_send:
                    actions_html += (
                        '<details class="shadow-send-details">'
                        '<summary class="button button--xs">采用并发送</summary>'
                        f'<form class="shadow-send-form" method="post" '
                        f'action="/dashboard/librarian/inbox/{seq}/shadow/{reply_id}/send" '
                        'data-pending-immediate="1" data-pending-title="正在发送微信回复" '
                        'data-pending-desc="正在通过微信客服接口向读者发送所选参考回复，请稍候…">'
                        f"{state_inputs}"
                        '<input type="hidden" name="confirm" value="yes">'
                        '<span class="shadow-send-confirm-note">确认立即通过微信发给读者？</span>'
                        '<button class="button button--xs" type="submit">确认发送</button>'
                        "</form>"
                        "</details>"
                    )
                actions_html += (
                    '<button class="button button--xs button--quiet" type="button" '
                    'data-fill-shadow="1">填入回复框</button>'
                    "</div>"
                )
        elif status in _UNSENT_LABELS:
            cls = "inbox-auto-reply inbox-auto-reply--failed" if status in ("failed", "unknown") else "inbox-auto-reply"
            who = f"智能客服（{_UNSENT_LABELS[status]}）"
        else:
            cls = "inbox-auto-reply inbox-auto-reply--sent"
            who = (
                f"智能客服（{_format_operator_identity_label(rep)} 确认发送）"
                if operator
                else "智能客服"
            )
        meta_parts = [who, kind_label]
        if hm:
            meta_parts.append(hm)
        meta = " · ".join(meta_parts)
        card_html = (
            f'<div class="{cls}">'
            f'<span class="inbox-auto-reply-meta">{escape_html(meta)}</span>'
            f'<p class="inbox-auto-reply-body">{escape_html(content)}</p>'
            f"{actions_html}"
            "</div>"
        )
        visible_parts.append(card_html)
    if not visible_parts:
        return "", False
    toggle_key_attr = f' data-inbox-toggle-key="auto-{seq}"' if seq > 0 else ""
    has_sent_reply = "sent" in visible_statuses and (not row.get("messages") or bool(row.get("auto_replied")))
    if has_sent_reply:
        handoff = sent_kind in _HANDOFF_TRIGGER_KINDS
        label = "智能客服已回复·转人工" if handoff else "智能客服已回复"
        badge_class = "ochre" if handoff else "good"
    elif visible_statuses == {"shadow"}:
        label = "智能客服参考草稿"
        badge_class = "ochre"
    elif len(visible_statuses) == 1 and status in _UNSENT_LABELS:
        label = "智能客服" + _UNSENT_LABELS[status]
        badge_class = "urgent" if status in ("failed", "unknown") else "muted"
    else:
        label = "智能客服回复记录"
        badge_class = "muted"
    return (
        '<div class="inbox-auto-replies">'
        f'<details class="inbox-auto-reply-details"{toggle_key_attr}>'
        f'<summary class="badge {badge_class} case-state inbox-reply-toggle">{label}</summary>'
        f'<div class="inbox-auto-reply-list">{"".join(visible_parts)}</div>'
        "</details></div>",
        has_sent_reply,
    )
def _render_staff_replies(row: Mapping[str, object]) -> str:
    raw_replies = row.get("staff_replies")
    if not isinstance(raw_replies, Sequence) or isinstance(raw_replies, (str, bytes)):
        return ""
    parts: list[str] = []
    for rep in raw_replies:
        if not isinstance(rep, Mapping):
            continue
        content = str(rep.get("content") or "").strip()
        attachment = _normalize_attachment(rep.get("attachment"))
        if not content and attachment is None:
            continue
        operator = _format_operator_identity_label(rep)
        hm = _format_reply_hm(rep.get("created_hm") or rep.get("created_at_utc") or "")
        who = f"{operator} {hm}" if hm else operator
        status = str(rep.get("status") or "").strip().lower()
        prefix = _UNSENT_LABELS.get(status, "已回复")
        if attachment is not None:
            body_text = "" if content in _IMAGE_PLACEHOLDER_TEXTS else content
            img_tag = "[动图]" if attachment.get("is_gif") else "[图片]"
            summary = f"{body_text} {img_tag}" if body_text else img_tag
            parts.append(
                f'<p class="inbox-reply-log">{prefix}（{escape_html(who)}）：{escape_html(summary)}</p>'
            )
        else:
            parts.append(f'<p class="inbox-reply-log">{prefix}（{escape_html(who)}）：{escape_html(content)}</p>')
    if not parts:
        return ""
    return f'<div class="inbox-remediation-actions">{"".join(parts)}</div>'
def _inbox_operation(seq: int | str, action: str, label: str, body: str) -> tuple[str, str]:
    dialog_id = f"inbox-operation-{seq}-{action}"
    label_html = escape_html(label)
    trigger = (
        '<button class="inbox-operation-trigger" type="button" aria-haspopup="dialog" '
        f'aria-controls="{dialog_id}"><span>{label_html}</span></button>'
    )
    dialog = (
        f'<dialog class="inbox-operation-dialog" id="{dialog_id}" '
        f'data-inbox-operation="{action}" aria-labelledby="{dialog_id}-title">'
        '<header class="inbox-history-head">'
        f'<div><h2 class="inbox-history-title" id="{dialog_id}-title">{label_html}</h2></div>'
        '<button type="button" class="button button--quiet button--xs" '
        'data-close-inbox-operation autofocus>取消</button></header>'
        f'<div class="inbox-operation-body">{body}</div></dialog>'
    )
    return trigger, dialog
def _row_actions(key: int | str, reply_trigger: str, actions: list[tuple[str, str]]) -> str:
    if not reply_trigger and not actions:
        return ""
    operations_html = operation_dialogs = ""
    if actions:
        triggers, dialogs = zip(*actions)
        menu_id = f"inbox-operations-{key}"
        operations_html = (
            '<button class="button button--quiet button--xs inbox-operations-toggle" type="button" '
            f'popovertarget="{menu_id}">操作</button>'
            f'<div class="inbox-operations-list" id="{menu_id}" popover>{"".join(triggers)}</div>'
        )
        operation_dialogs = "".join(dialogs)
    return f'<div class="inbox-row-actions">{reply_trigger}{operations_html}</div>{operation_dialogs}'
def _history_reply_trigger(seq: int, quota: Mapping[str, object] | None) -> str:
    quota_html = ""
    if quota is not None:
        sent = max(0, _safe_int(quota.get("sent_in_window"), 0))
        limit = max(1, _safe_int(quota.get("quota_limit"), 5))
        compact_quota = f"{sent}/{limit}"
        summary_text = f"已用 {compact_quota} 条"
        if quota.get("can_reply"):
            rem_sec = _safe_int(quota.get("window_remaining_seconds"), 0)
            if rem_sec > 0:
                remaining_time = _format_remaining_short(rem_sec)
                summary_text = f"剩 {remaining_time} · {summary_text}"
                compact_quota = f"剩{remaining_time} · {compact_quota}"
        else:
            blocked_reason = str(quota.get("blocked_reason") or "").strip().lower()
            exhausted = blocked_reason == "quota_exhausted" or (quota.get("window_open") and sent >= limit)
            blocked_tag = "已达上限" if exhausted else "超48小时"
            summary_text = f"{blocked_tag} · {summary_text}"
            compact_quota = f"{blocked_tag} · {compact_quota}"
        quota_html = f'<span class="inbox-quota" title="{escape_html(summary_text)}">{escape_html(compact_quota)}</span>'
    return (
        '<button class="button button--quiet button--xs" type="button" aria-haspopup="dialog" '
        f'data-inbox-history-seq="{seq}" data-history-reply><span>回复</span>{quota_html}</button>'
    )
