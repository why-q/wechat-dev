from __future__ import annotations

from collections.abc import (
    Mapping,
    Sequence,
)
from typing import Any
from .filters import is_wechat_unsupported_placeholder
from frontend.dashboard_inbox_common import (
    WECHAT_UNSUPPORTED_FRIENDLY_TEXT,
    _AUTO_REPLY_KIND_LABELS,
    _CASE_KIND_LABELS,
    _CASE_STATUS_LABELS,
    _HANDOFF_TRIGGER_KINDS,
    _NON_TEXT_TYPES,
    _UNSENT_LABELS,
    _case_badge,
    _format_operator_identity_label,
    _format_remaining_short,
    _format_utc8_pair,
    _normalize_attachment,
    _normalize_link_meta,
    _safe_int,
)
from frontend.dashboard_inbox_operations import (
    _is_inbox_text_eligible,
)

def format_inbox_history_payload(
    raw: Mapping[str, Any],
    *,
    can_reply: bool = False,
    can_draft_preset: bool = False,
    can_ignore: bool = False,
) -> dict[str, Any]:
    """Enrich ``SupportStore.get_inbox_message_history`` output with UI labels, reply state, and local timestamps."""
    seq = _safe_int(raw.get("seq"), 0)
    topic_kind = str(raw.get("topic_kind") or "single").strip().lower()
    is_new_topic = bool(raw.get("is_new_topic", True))
    reader_count = max(0, _safe_int(raw.get("reader_message_count"), 0))

    raw_case = raw.get("case")
    case_out: dict[str, Any] | None = None
    if isinstance(raw_case, Mapping):
        cid = _safe_int(raw_case.get("case_id"), 0)
        ckind = str(raw_case.get("case_kind") or "staff_todo").strip().lower()
        cstatus = str(raw_case.get("status") or "open").strip().lower()
        status_label, status_tone = _CASE_STATUS_LABELS.get(cstatus, (cstatus or "待处理", "muted"))
        case_out = {
            "case_id": cid,
            "case_kind": ckind,
            "case_kind_label": _CASE_KIND_LABELS.get(ckind, "工单"),
            "status": cstatus,
            "status_label": status_label,
            "status_tone": status_tone,
        }
        if topic_kind != "session":
            case_out.update(
                closed_by=str(raw_case.get("closed_by") or "").strip(),
                resolution_note=str(raw_case.get("resolution_note") or "").strip(),
            )

    raw_items = raw.get("items")
    src_items = (
        raw_items
        if isinstance(raw_items, Sequence) and not isinstance(raw_items, (str, bytes))
        else ()
    )
    items_out: list[dict[str, Any]] = []
    for entry in src_items:
        if not isinstance(entry, Mapping):
            continue
        role = str(entry.get("role") or "reader").strip().lower()
        content = str(entry.get("content") or "").strip()
        time_short, time_full = _format_utc8_pair(entry.get("created_at_utc"))
        status = str(entry.get("status") or "").strip().lower()
        if status == "shadow":
            continue
        op = str(entry.get("operator_username") or "").strip()
        is_current = bool(entry.get("is_current", False))
        entry_seq = _safe_int(entry.get("seq"), 0) if entry.get("seq") is not None else None

        role_label = "读者"
        sub_label = ""
        badge_tone = ""
        filter_reason = str(entry.get("filter_reason") or "").strip().lower()
        link_meta = _normalize_link_meta(entry.get("link_meta"))
        attachment = _normalize_attachment(entry.get("attachment"))

        if role == "reader":
            cat = str(entry.get("filter_category") or "").strip().lower()
            mtype = str(entry.get("msg_type") or "").strip().lower()
            if cat == "gray_enroll":
                sub_label = "测试名单口令消息"
                badge_tone = "special"
                content = "测试名单信息内容不展示"
                link_meta = None
                attachment = None
            elif filter_reason == "wechat_unsupported_placeholder" or is_wechat_unsupported_placeholder(content):
                sub_label = "表情包或暂不支持"
                badge_tone = "special"
                content = WECHAT_UNSUPPORTED_FRIENDLY_TEXT
            elif cat == "emergency":
                sub_label = "紧急消息"
                badge_tone = "urgent"
                if not content:
                    content = "[紧急消息]"
            elif mtype == "image" and attachment:
                sub_label = "图片消息"
                badge_tone = "special"
                content = content or "[图片消息]"
            elif link_meta:
                sub_label = "链接消息"
                badge_tone = "special"
                content = content or link_meta.get("title") or link_meta.get("url") or "[链接消息]"
            elif mtype and mtype != "text":
                type_label = _NON_TEXT_TYPES.get(mtype, "其他消息")
                sub_label = type_label
                badge_tone = "special"
                if not content:
                    content = f"[{type_label}]"
            elif not content:
                content = "[空消息]"
        elif role == "auto":
            tkind = str(entry.get("trigger_kind") or "").strip().lower()
            sub_label = _AUTO_REPLY_KIND_LABELS.get(tkind, "智能回复")
            if status in _UNSENT_LABELS:
                role_label = f"智能客服（{_UNSENT_LABELS[status]}）"
                badge_tone = "urgent" if status in ("failed", "unknown") else "muted"
            else:
                role_label = (
                    f"智能客服（{_format_operator_identity_label(entry)} 确认发送）"
                    if op
                    else "智能客服"
                )
                badge_tone = "ochre" if tkind in _HANDOFF_TRIGGER_KINDS else "good"
            if attachment and not content:
                content = "[图片回复]"
        else:
            role_label = f"馆员（{_format_operator_identity_label(entry)}）"
            if status in _UNSENT_LABELS:
                sub_label = _UNSENT_LABELS[status]
                badge_tone = "urgent" if status in ("failed", "unknown") else "muted"
            elif status == "note":
                sub_label = "结案备注"
                badge_tone = "muted"
            else:
                sub_label = "人工回复"
                badge_tone = "good"
            if attachment and not content:
                content = "[图片回复]"

        if not content:
            continue
        items_out.append(
            {
                "role": role,
                "role_label": role_label,
                "operator_username": op,
                "sub_label": sub_label,
                "badge_tone": badge_tone,
                "content": content,
                "time_short": time_short,
                "time_full": time_full,
                "seq": entry_seq,
                "is_current": is_current,
                "status": status,
                "link_meta": link_meta,
                "attachment": attachment,
            }
        )
        inbox_action = entry.get("inbox_action")
        if (
            can_ignore and role == "reader" and isinstance(inbox_action, Mapping)
            and not inbox_action.get("staff_case_id") and not inbox_action.get("ignore_version")
        ):
            may_ignore = bool(inbox_action.get("can_manage"))
            may_feedback = (
                bool(inbox_action.get("can_feedback")) and not inbox_action.get("feedback_id")
                and _is_inbox_text_eligible(entry)
            )
            if may_ignore or may_feedback:
                items_out[-1]["inbox_action"] = {
                    "can_ignore": may_ignore,
                    "ignored": bool(inbox_action.get("ignored")),
                    "can_feedback": may_feedback,
                }

    total_items = len(items_out)
    if topic_kind == "session":
        topic_label = "私信会话"
        summary_text = f"共 {reader_count} 条读者消息 · {total_items} 条记录"
    elif is_new_topic:
        topic_label = f"新话题 · 工单 #{case_out['case_id']}" if case_out else "新话题"
        summary_text = (
            "新话题 · 仅此 1 条历史记录"
            if total_items <= 1
            else f"新话题 · 1 条读者消息（含回复共 {total_items} 条）"
        )
    elif topic_kind == "staff_case" and case_out:
        topic_label = f"工单 #{case_out['case_id']} 对话"
        summary_text = f"共 {reader_count} 条读者消息 · {total_items} 条记录"
    elif topic_kind == "clarification":
        topic_label = "澄清续聊对话"
        summary_text = f"共 {reader_count} 条读者消息 · {total_items} 条记录"
    elif topic_kind == "merged_batch":
        topic_label = "连续消息合批"
        summary_text = f"共 {reader_count} 条读者消息 · {total_items} 条记录"
    else:
        topic_label = "历史记录"
        summary_text = f"共 {reader_count} 条读者消息 · {total_items} 条记录"

    raw_quota = raw.get("reply_quota")
    quota = raw_quota if isinstance(raw_quota, Mapping) else {}
    quota_can_reply = bool(quota.get("can_reply", False))
    sent = max(0, _safe_int(quota.get("sent_in_window"), 0))
    limit = max(1, _safe_int(quota.get("quota_limit"), 5))
    rem_sec = max(0, _safe_int(quota.get("window_remaining_seconds"), 0))
    window_open = bool(quota.get("window_open", False))
    blocked_reason = str(quota.get("blocked_reason") or "").strip().lower()
    if quota_can_reply:
        if rem_sec > 0:
            quota_badge = f"可回复 · 剩 {_format_remaining_short(rem_sec)} · {sent}/{limit}"
        else:
            quota_badge = f"可回复 · {sent}/{limit}"
        quota_tone = "good"
        blocked_note = ""
    elif blocked_reason == "quota_exhausted" or (window_open and sent >= limit):
        quota_badge = f"已达上限 · {sent}/{limit}"
        quota_tone = "urgent"
        blocked_note = "已超过微信 48 小时回复时限或已达 5 条回复上限，请前往微信公众号后台回复。"
    elif blocked_reason == "no_inbound":
        quota_badge = f"无互动记录 · {sent}/{limit}"
        quota_tone = "muted"
        blocked_note = "已超过微信 48 小时回复时限或已达 5 条回复上限，请前往微信公众号后台回复。"
    else:
        quota_badge = f"已超48小时 · {sent}/{limit}"
        quota_tone = "muted"
        blocked_note = "已超过微信 48 小时回复时限或已达 5 条回复上限，请前往微信公众号后台回复。"

    remaining_quota = (
        max(0, _safe_int(quota.get("remaining_quota"), max(0, limit - sent)))
        if quota_can_reply
        else 0
    )
    reply_meta = {
        "permitted": bool(can_reply),
        "can_reply": bool(can_reply and quota_can_reply and seq > 0),
        "action": f"/dashboard/librarian/inbox/{seq}/reply" if seq > 0 else "",
        "reader_event_snapshot": str(raw.get("reader_event_snapshot", seq)) if can_reply else "",
        "can_draft_preset": bool(can_reply and can_draft_preset),
        "remaining_quota": remaining_quota,
        "quota_badge": quota_badge,
        "quota_tone": quota_tone,
        "blocked_note": blocked_note,
    }

    return {
        "seq": seq,
        "topic_kind": topic_kind,
        "topic_label": topic_label,
        "is_new_topic": is_new_topic,
        "reader_message_count": reader_count,
        "total_items": total_items,
        "summary_text": summary_text,
        "case": case_out,
        "case_badge": _case_badge(raw.get("case_summary")),
        "reply": reply_meta,
        "items": items_out,
    }
