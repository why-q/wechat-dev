from __future__ import annotations

from collections.abc import Mapping
from datetime import (
    datetime,
    timezone,
)
from typing import Any
from support_backend.auth import DEPARTMENT_LABELS
from support_backend.filters import is_wechat_unsupported_placeholder
from support_backend.shared import escape_html
from .dashboard_inbox_common import (
    WECHAT_UNSUPPORTED_FRIENDLY_TEXT,
    _CASE_KIND_LABELS,
    _HANDOFF_TRIGGER_KINDS,
    _IMAGE_PICK_ICON_SVG,
    _IMAGE_PLACEHOLDER_TEXTS,
    _NON_TEXT_TYPES,
    _SHANGHAI,
    _case_badge,
    _format_utc8_pair,
    _normalize_attachment,
    _normalize_link_meta,
    _safe_int,
    render_link_card_html,
)
from .dashboard_inbox_rows import (
    _history_reply_trigger,
    _inbox_form_state_inputs,
    _inbox_operation,
    _render_auto_replies,
    _render_inbox_state,
    _render_staff_replies,
    _row_actions,
    _row_auto_reply_info,
)

_EMERGENCY_CONFIRM_CHECKBOX = (
    '<label class="confirm-label"><input type="checkbox" name="confirm" value="yes" required> '
    "确认非紧急求助，无需回复</label>"
)
def _emergency_ignore_preview(preview: Mapping[str, Any] | None, *, session: bool = False) -> str:
    if not preview:
        return ""
    text = preview["content"]
    summary = text if len(text) <= 120 else text[:120] + "…"
    label = "历史工单摘要" if preview.get("historical") else f'{"工单" if session else ""}最新读者留言 · {escape_html(preview["time"])}'
    detail = f'<p class="panel-note">{label}<br>{escape_html(summary)}</p>'
    if len(text) > 120:
        detail += f'<details><summary>查看完整留言</summary><p class="panel-note">{escape_html(text)}</p></details>'
    if preview["fetch_status"] == "ready":
        detail += (
            f'<a href="/dashboard/media/{int(preview["attachment_id"])}" target="_blank" '
            'rel="noopener noreferrer">查看图片（新窗口）</a>'
        )
    elif preview["fetch_status"] == "pending":
        detail += '<p class="panel-note">图片加载中，请关闭弹窗，稍后刷新页面再打开核实。</p>'
    elif preview["fetch_status"] == "expired":
        detail += '<p class="panel-note">图片已过期或未随备份恢复，请通过其他方式核实。</p>'
    elif preview["attachment_id"] is not None:
        detail += '<p class="panel-note">图片加载失败，请通过其他方式核实。</p>'
    return detail
def _emergency_ignore_confirmation(row: Mapping[str, Any]) -> str:
    version = str(row.get("ignore_version") or "")
    return (
        f'{_emergency_ignore_preview(row.get("ignore_preview"))}'
        f'<input type="hidden" name="ignore_version" value="{escape_html(version)}">'
        f'{_EMERGENCY_CONFIRM_CHECKBOX}'
    )
def _render_inbox_ignore_control(
    row: Mapping[str, Any], page_state: Mapping[str, Any],
) -> tuple[str, str]:
    seq = int(row["session_seq"])
    state_inputs = _inbox_form_state_inputs(**page_state)
    ignored = row["session_ignored"]
    action = "restore" if ignored else "ignore"
    label = "撤销忽略" if ignored else "忽略"
    confirmation = ""
    cases = row["session_cases"]
    if ignored:
        note = "撤销后，本会话会恢复为原来的处理状态。"
        if any(case["status"] == "ignored" for case in cases):
            note += "关联的已忽略工单将恢复为待办。"
    else:
        note = "将本会话中的所有私信标为无需回复。此操作不会发送微信消息。"
        if any(case["status"] in ("open", "replied") for case in cases):
            note = "忽略本会话会同时将关联的待办工单移出待办。此操作不会发送微信消息。"
        if row["session_confirm"]:
            note = "忽略本会话会同时将关联的待办工单（含紧急工单）移出待办。此操作不会发送微信消息。"
            emergency_ids = {case["case_id"] for case in cases if case["case_kind"] == "emergency"}
            for batch in (*row["previous_batches"], row):
                for member in batch.get("messages") or (batch,):
                    case_id = member["resolved_case_id"]
                    if case_id in emergency_ids and member.get("ignore_preview"):
                        confirmation += _emergency_ignore_preview(member["ignore_preview"], session=True)
                        emergency_ids.remove(case_id)
            confirmation += _EMERGENCY_CONFIRM_CHECKBOX
    return _inbox_operation(
        seq, action, label,
        f'<form class="inbox-operation-form" method="post" action="/dashboard/librarian/inbox/{seq}/{action}">'
        f'{state_inputs}<input type="hidden" name="session_version" value="{escape_html(row["session_version"])}">'
        f'<p class="panel-note">{note}</p>{confirmation}'
        f'<button class="button button--xs" type="submit">确认{label}</button></form>',
    )
def _render_inbox_staff_control(
    row: Mapping[str, Any], page_state: Mapping[str, Any],
) -> tuple[str, str] | None:
    members = row.get("messages") or (row,)
    if (
        not row["can_manage"]
        or any(
            member["resolved_case_id"] is not None or str(member["filter_category"] or "").strip().lower() == "gray_enroll"
            for member in members
        )
        or not any(_is_inbox_text_eligible(member) for member in members)
    ):
        return None
    seq = int(row["seq"])
    batch_seqs = _batch_seqs(row)
    state_inputs = _inbox_form_state_inputs(**page_state, batch_seqs=batch_seqs)
    note = f"将以下 {len(members)} 条私信转为一条人工工单，供馆员跟进。"
    preview = "".join(
        '<div class="inbox-row-message">'
        f'<p class="inbox-text">{escape_html(str(member["content"] or "").strip() or "[空消息]")}</p>'
        f'{_render_inbox_message_time(member)}</div>'
        for member in members
    )
    return _inbox_operation(
        seq, "to-staff", "转人工工单",
        f'<form class="inbox-operation-form" method="post" action="/dashboard/librarian/inbox/{seq}/to-staff">'
        f'{state_inputs}<p class="panel-note">{note}</p>{preview}'
        '<button class="button button--xs" type="submit">确认转人工工单</button></form>',
    )
def _department_transfer_fields(
    *, owner: str, department: str | None, can_manage: bool, transfer_version: int,
) -> tuple[str, str] | None:
    if not can_manage or owner not in DEPARTMENT_LABELS or (department is not None and department != owner):
        return None
    if owner == "circulation":
        options = "".join(
            f'<option value="{escape_html(key)}">{escape_html(label)}</option>'
            for key, label in DEPARTMENT_LABELS.items() if key != "circulation"
        )
        controls = (
            '<label>目标部门<select class="form-control" name="target_department" required>'
            '<option value="">请选择部门</option>' + options + '</select></label>'
            '<label>内部转派说明（可选）<input class="form-control" name="reason" maxlength="500"></label>'
        )
        label = "转到其他部门"
    else:
        controls = (
            '<input type="hidden" name="target_department" value="circulation">'
            '<label>内部退回理由<input class="form-control" name="reason" maxlength="500" required></label>'
        )
        label = "退回流通部"
    return label, (
        f'<input type="hidden" name="expected_department" value="{escape_html(owner)}">'
        f'<input type="hidden" name="expected_version" value="{int(transfer_version)}">{controls}'
    )
def _is_inbox_text_eligible(row: Mapping[str, Any]) -> bool:
    content = str(row.get("content") or "").strip()
    return (
        str(row.get("msg_type") or "").strip().lower() in ("", "text")
        and str(row.get("filter_category") or "").strip().lower() != "gray_enroll"
        and bool(content)
        and str(row.get("filter_reason") or "").strip().lower() != "wechat_unsupported_placeholder"
        and not is_wechat_unsupported_placeholder(content)
    )
def _render_inbox_message(row: Mapping[str, Any], seq: int, *, show_time: bool = True) -> str:
    raw_content = str(row["content"] or "").strip()
    content = raw_content
    msg_type = str(row["msg_type"] or "").strip().lower()
    category = str(row["filter_category"] or "").strip().lower()
    filter_reason = str(row.get("filter_reason") or "").strip().lower()
    link_meta = _normalize_link_meta(row.get("link_meta"))
    attachment = _normalize_attachment(row.get("attachment"))
    is_sticker_placeholder = (
        category != "gray_enroll"
        and (filter_reason == "wechat_unsupported_placeholder" or is_wechat_unsupported_placeholder(raw_content))
    )
    badge_html = ""
    if category == "gray_enroll":
        badge_html = '<span class="badge special">测试名单口令消息</span>'
        content = "测试名单信息内容不展示"
        link_meta = None
        attachment = None
    elif is_sticker_placeholder:
        badge_html = '<span class="badge special">表情包或暂不支持</span>'
        content = WECHAT_UNSUPPORTED_FRIENDLY_TEXT
        link_meta = None
        attachment = None
    elif category == "emergency":
        badge_html = '<span class="badge urgent">紧急消息</span>'
        if not content:
            content = "[紧急消息]"
    elif msg_type and msg_type != "text":
        type_label = _NON_TEXT_TYPES.get(msg_type, "其他消息")
        badge_html = f'<span class="badge special">{escape_html(type_label)}</span>'
        if not content:
            content = f"[{type_label}]"
    elif not content:
        content = "[空消息]"

    title = content
    inner_html = f"{badge_html}{escape_html(content)}"
    if is_sticker_placeholder or category == "gray_enroll":
        inner_html = f'{badge_html}<span class="inbox-placeholder-note">{escape_html(content)}</span>'
    elif attachment is not None:
        img_badge = badge_html or '<span class="badge special">图片消息</span>'
        extra_text = raw_content if raw_content and raw_content not in _IMAGE_PLACEHOLDER_TEXTS else ""
        f_status = attachment["fetch_status"]
        if f_status == "pending":
            hint_label = "图片加载中，点击查看"
        elif f_status != "ready":
            hint_label = "图片暂不可查看"
        elif attachment["is_gif"]:
            hint_label = "点击查看动图"
        else:
            hint_label = "点击查看图片"
        title = f"{extra_text} · {hint_label}" if extra_text else hint_label
        inner_html = f'{img_badge}<span class="inbox-image-hint">{_IMAGE_PICK_ICON_SVG}{escape_html(title)}</span>'

    if link_meta is not None and attachment is None:
        card_html = render_link_card_html(link_meta)
        link_badge = badge_html if category == "emergency" else ""
        redundant_texts = {"", "[链接消息]", link_meta["url"], link_meta["title"]}
        extra_text = "" if raw_content in redundant_texts else raw_content
        if seq > 0:
            trigger_title = extra_text or link_meta["title"] or link_meta["url"]
            trigger_text = extra_text or "查看会话"
            head_html = (
                f'<button type="button" class="inbox-text--trigger inbox-rich-trigger" '
                f'data-inbox-history-seq="{seq}" aria-haspopup="dialog" '
                f'title="{escape_html(trigger_title)}">{link_badge}{escape_html(trigger_text)}</button>'
            )
        else:
            head_html = f"{link_badge}{escape_html(extra_text)}"
        text_html = f'<div class="inbox-text inbox-text--rich">{head_html}{card_html}</div>'
    elif seq > 0:
        text_html = (
            f'<button type="button" class="inbox-text inbox-text--trigger" '
            f'data-inbox-history-seq="{seq}" aria-haspopup="dialog" '
            f'title="{escape_html(title)}">{inner_html}</button>'
        )
    else:
        text_html = f'<p class="inbox-text" title="{escape_html(title)}">{inner_html}</p>'

    time_html = _render_inbox_message_time(row) if show_time else ""
    return f'<div class="inbox-row-message">{text_html}{time_html}</div>'
def _render_inbox_message_time(row: Mapping[str, Any]) -> str:
    raw_received = str(row.get("received_at_utc") or "").strip()
    try:
        stamp = datetime.fromisoformat(raw_received.replace("Z", "+00:00"))
    except ValueError:
        short_time = raw_received or "--:--"
        full_time = raw_received
        iso_time = ""
    else:
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        local = stamp.astimezone(_SHANGHAI)
        short_time = local.strftime("%m-%d %H:%M")
        full_time = local.strftime("%Y-%m-%d %H:%M")
        iso_time = local.isoformat(timespec="minutes")
    return (
        f'<time class="inbox-time" datetime="{escape_html(iso_time)}" title="{escape_html(full_time)}">'
        f'{escape_html(short_time)}</time>'
    )
def _render_session_cases(row: Mapping[str, Any]) -> str:
    cases = row["session_cases"]
    if not cases:
        return ""
    entries = []
    for case in cases:
        badge = _case_badge(case)
        kind = _CASE_KIND_LABELS.get(case["case_kind"], "工单")
        case_id = case["case_id"]
        if case_id is not None:
            label = f"{kind} #{case_id}"
            if case["summary"]:
                label += f' · {case["summary"]}'
            text = escape_html(label)
            link = (
                '<button type="button" class="case-history-trigger inbox-session-case-label" '
                f'data-inbox-history-seq="{int(case["seq"])}" data-session-case-link aria-haspopup="dialog" '
                f'title="{text}">{text}</button>'
            )
        else:
            link = f'<span class="inbox-session-case-label">{escape_html(kind)}</span>'
        status = (
            f'<span class="badge {badge["status_tone"]}">{escape_html(badge["status_label"])}</span>'
            if badge else ""
        )
        entries.append(f'<div class="inbox-session-case">{link}{status}</div>')
    body = "".join(entries)
    if len(cases) == 1:
        return f'<div class="inbox-session-cases">{body}</div>'
    total = sum(case["status"] != "ignored" for case in cases)
    closed = sum(case["status"] == "closed" for case in cases)
    label = f"工单已完成 {closed}/{total}" if total else "工单均已忽略"
    return (
        f'<details class="queue-details inbox-session-cases" data-inbox-toggle-key="cases-{row["session_seq"]}">'
        f'<summary>{label}</summary>{body}</details>'
    )
def _render_session_state(row: Mapping[str, Any], *, auto_replied: bool, staff_replied: bool) -> str:
    if row["session_ignored"]:
        return '<span class="badge muted case-state">已忽略</span>'
    if not row["session_handled"]:
        if any(
            member.get("ignored") or member.get("auto_replied") or member.get("staff_replied")
            for member in row.get("messages", ())
        ):
            return '<span class="badge ochre case-state">部分已处理 · 未回复</span>'
        return '<span class="badge teal case-state">未回复</span>'
    if auto_replied:
        _, sent_kinds = _row_auto_reply_info(row)
        if sent_kinds and sent_kinds[-1] in _HANDOFF_TRIGGER_KINDS:
            return '<span class="badge ochre case-state">智能客服已回复·转人工</span>'
        return '<span class="badge good case-state">智能客服已回复</span>'
    if staff_replied:
        return '<span class="badge good case-state">馆员已回复</span>'
    return '<span class="badge good case-state">已处理</span>'
def _batch_seqs(row: Mapping[str, Any]) -> str:
    members = row.get("messages")
    return ",".join(str(member["seq"]) for member in members) if members else ""
def _render_inbox_session(
    row: Mapping[str, Any],
    *,
    can_reply: bool,
    can_ignore: bool,
    department: str | None,
    page_state: Mapping[str, Any],
) -> str:
    seq = _safe_int(row.get("seq"), 0)
    members = row.get("messages") or (row,)
    batch_seqs = _batch_seqs(row)
    action_state = dict(page_state, batch_seqs=batch_seqs)
    is_ignored = bool(row.get("ignored"))
    previous_batches = row["previous_batches"]
    auto_replies_html, has_sent_reply = _render_auto_replies(
        row, can_reply=can_reply, department=department, **action_state,
    )
    auto_replied = bool(row["session_auto_handled"] and not row["session_ignored"])
    staff_replied = bool(row["session_handled"] and row["session_staff_replied"])
    if previous_batches:
        state_html = '<span class="inbox-batch-label">最新批次</span>'
        if not has_sent_reply or is_ignored:
            state_html += _render_inbox_state(row)
    elif has_sent_reply and auto_replied and not is_ignored:
        state_html = ""
    else:
        state_html = _render_session_state(row, auto_replied=auto_replied, staff_replied=staff_replied)
    emergency = any(case["case_kind"] == "emergency" and case["status"] == "open" for case in row["session_cases"])
    if not emergency:
        emergency = any(
            member["filter_category"] == "emergency" and member["resolved_case_id"] is None
            and not (member["ignored"] or member["auto_replied"] or member["staff_replied"])
            for batch in (*previous_batches, row)
            for member in batch.get("messages") or (batch,)
        )
    urgent_html = '<span class="badge urgent">紧急事项待处理</span>' if emergency else ""
    activity_short, activity_full = _format_utc8_pair(row["session_activity"])
    session_meta = (
        '<div class="inbox-session-meta">'
        f'<span class="inbox-session-count">会话 {row["session_message_count"]} 条消息</span>'
        f'{urgent_html}'
        f'<time class="inbox-time" datetime="{escape_html(row["session_activity"])}" '
        f'title="最后交流 {escape_html(activity_full)}">最后交流 {escape_html(activity_short)}</time></div>'
    )
    cases_html = _render_session_cases(row)
    state_html += auto_replies_html
    reply_logs_html = _render_staff_replies(row)
    feedback_id = _safe_int(row.get("feedback_id"), 0)
    if feedback_id > 0 and all(member.get("feedback_id") == feedback_id and _is_inbox_text_eligible(member) for member in members):
        state_html += f'<span class="badge good">已入反馈 #{feedback_id}</span>'

    actions: list[tuple[str, str]] = []
    if can_ignore:
        if row["session_version"]:
            actions.append(_render_inbox_ignore_control(row, page_state))
        for batch in (row, *reversed(previous_batches)):
            staff_control = _render_inbox_staff_control(batch, page_state)
            if staff_control is not None:
                actions.append(staff_control)
                break
    reply_trigger = ""
    if can_reply and seq > 0:
        raw_quota = row.get("reply_quota")
        reply_trigger = _history_reply_trigger(seq, raw_quota if isinstance(raw_quota, Mapping) else None)
    row_actions = _row_actions(seq, reply_trigger, actions)
    message_html = "".join(_render_inbox_message(
        member, int(member["seq"]), show_time=bool(batch_seqs),
    ) for member in members)
    batch_count = (
        f'<span class="badge muted inbox-message-count">本批 {len(members)} 条消息</span>'
        if batch_seqs and previous_batches else ""
    )
    message_html = (
        '<div class="inbox-row-message inbox-row-message--group">'
        f'{session_meta}{batch_count}{message_html}</div>'
    )
    body = f'{message_html}<div class="inbox-state-group">{state_html}</div>{reply_logs_html}{row_actions}'

    batch_attr = f' data-session-batch-seq="{seq}"'
    if batch_seqs:
        batch_attr += f' data-batch-seqs="{escape_html(batch_seqs)}"'
    session_seq = int(row["session_seq"])
    ignored = bool(row["session_ignored"])
    row_cls = "case-row case-row--compact" + (" case-row--ignored" if ignored else "")
    return (
        f'<li class="{row_cls}" id="inbox-{session_seq}" data-inbox-seq="{session_seq}"{batch_attr} '
        f'data-auto-replied="{int(auto_replied)}" data-staff-replied="{int(staff_replied)}" data-ignored="{int(ignored)}" '
        f'data-auto-handled="{int(row["session_auto_handled"])}" data-handled="{int(row["session_handled"])}">'
        f'{body}{cases_html}</li>'
    )
