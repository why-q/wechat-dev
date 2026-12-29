"""Inbox history operations for the SQLite support store."""

from __future__ import annotations

import sqlite3
from typing import Any
from .media import parse_link_metadata_json
from .db_common import _AUTO_REPLY_CASE_TRIGGER_KINDS_SQL, _GRAY_ENROLL_REDACTED_TEXT
from .db_inbox_sql import (
    _EVENT_CASE_LINKS_SQL,
    _INBOX_CASE_JOIN_SQL,
    _IGNORE_VERSION_EXPR_SQL,
    _STAFF_REPLY_VISIBLE_SQL,
    _INBOX_AUTO_REPLY_MATCH_SQL,
    _INBOX_VALID_BATCH_SQL,
)


class InboxHistory:
    def get_inbox_message_history(
        self, event_seq: int, *, department: str | None = None, include_actions: bool = False,
        scope: str = "topic",
    ) -> dict[str, Any] | None:
        """Return sanitized chronological history for one retained inbox message.

        Topic history follows case, clarification and batch links, with retained
        handoff context. Session history instead follows the same sliding window
        as the inbox, without pruned reader events or internal case notes.
        Never exposes ``reader_id`` or ``account_id`` or raw ``gray_enroll`` text.
        """
        session_scope = scope == "session"
        with self._lock:
            now = float(self._clock())
            clauses = [
                "ie.reader_id <> ''",
                "LOWER(ie.msg_type) <> 'event'",
                "ie.event = ''",
                "(ie.expires_at_epoch IS NULL OR ie.expires_at_epoch > ?)",
            ]
            params: list[Any] = [now]
            if self.retention_seconds > 0:
                clauses.append("ie.received_at_epoch >= ?")
                params.append(now - self.retention_seconds)
            target = self._conn.execute(
                f"""
                SELECT seq, account_id, reader_id, received_at_epoch, received_at_utc,
                       msg_type, content, filter_category, batch_id, staff_case_id, feedback_id
                FROM inbound_events AS ie
                WHERE ie.seq = ? AND {' AND '.join(clauses)}
                """,
                (int(event_seq), *params),
            ).fetchone()
            if target is None:
                return None

            target_seq = int(target["seq"])
            account_id = str(target["account_id"])
            reader_id = str(target["reader_id"])

            selected = self._expand_inbox_history_scope_locked(
                target, target_seq, account_id, reader_id, clauses, params,
                session_scope=session_scope, department=department, now=now,
            )
            if selected is None:
                return None
            seqs, case_ids, session_rows, used_clarification = selected

            # 1) Reader inbound messages
            seq_list = sorted(seqs)
            s_ph = ",".join("?" for _ in seq_list)
            inbound_rows = self._conn.execute(
                f"""
                SELECT seq, received_at_epoch, received_at_utc, msg_type, content,
                       filter_category, filter_reason, link_meta_json,
                       batch_id, staff_case_id, feedback_id
                FROM inbound_events
                WHERE account_id = ? AND reader_id = ?
                  AND seq IN ({s_ph})
                  AND LOWER(msg_type) <> 'event' AND event = ''
                ORDER BY received_at_epoch ASC, seq ASC
                """,
                (account_id, reader_id, *seq_list),
            ).fetchall()
            inbox_actions: dict[int, dict[str, Any]] = {}
            if include_actions:
                action_clauses = [
                    f"ie.seq IN ({s_ph})",
                    "ie.reader_id <> ''",
                    "LOWER(ie.msg_type) <> 'event'",
                    "ie.event = ''",
                    "(ie.expires_at_epoch IS NULL OR ie.expires_at_epoch > ?)",
                ]
                action_params: list[Any] = [*seq_list, now]
                if self.retention_seconds > 0:
                    action_clauses.append("ie.received_at_epoch >= ?")
                    action_params.append(now - self.retention_seconds)
                action_rows = self._conn.execute(
                    f"""SELECT ie.seq, ie.ignored_at_epoch, ie.ignored_by, ie.feedback_id,
                               COALESCE(ie.feedback_id, (
                                   SELECT MAX(f.feedback_id) FROM feedback_records AS f
                                   WHERE f.event_seq = ie.seq AND f.account_id = ie.account_id
                                     AND f.reader_id = ie.reader_id
                               )) AS resolved_feedback_id,
                               linked.case_id AS resolved_case_id, linked.department AS resolved_department,
                               CASE WHEN (ie.ignored_at_epoch IS NULL AND linked.status IN ('open', 'replied'))
                                 OR (ie.ignored_at_epoch IS NOT NULL AND linked.status = 'ignored')
                               THEN linked.case_id END AS ignore_case_id,
                               CASE WHEN (ie.ignored_at_epoch IS NULL AND linked.status IN ('open', 'replied'))
                                 OR (ie.ignored_at_epoch IS NOT NULL AND linked.status = 'ignored')
                               THEN ({_IGNORE_VERSION_EXPR_SQL}) END AS ignore_version,
                               ({_INBOX_VALID_BATCH_SQL} AND (
                                   linked.case_id IS NOT NULL OR NOT EXISTS ({_EVENT_CASE_LINKS_SQL})
                               )) AS valid_case_links
                        FROM inbound_events AS ie
                        {_INBOX_CASE_JOIN_SQL}
                        WHERE {' AND '.join(action_clauses)}""",
                    action_params,
                ).fetchall()
                previews = {} if session_scope else self._ignore_previews_locked({
                    int(row["ignore_case_id"]) for row in action_rows
                    if row["ignore_case_id"] is not None and row["ignore_version"]
                    and row["ignored_at_epoch"] is None
                })
                for row in action_rows:
                    seq_val = int(row["seq"])
                    unlinked = bool(row["valid_case_links"]) and row["resolved_case_id"] is None
                    if session_scope and not unlinked:
                        continue
                    inbox_actions[seq_val] = {
                        "can_manage": unlinked and (department is None or department == "circulation"),
                        "can_feedback": unlinked,
                        "ignored": row["ignored_at_epoch"] is not None,
                        "ignore_version": row["ignore_version"],
                        "ignore_preview": previews.get(row["ignore_case_id"]),
                        "staff_case_id": int(row["resolved_case_id"]) if row["resolved_case_id"] is not None else None,
                        "feedback_id": int(row["resolved_feedback_id"]) if row["resolved_feedback_id"] is not None else None,
                    }
            inbound_att_by_seq = self._load_public_attachments_by_event_seqs_locked(seq_list)

            entries: list[dict[str, Any]] = []
            included_seqs: set[int] = set()
            included_batch_ids: set[int] = set()
            event_ts_by_seq: dict[int, float] = {}
            max_seq_by_batch: dict[int, int] = {}

            for irow in inbound_rows:
                seq_val = int(irow["seq"])
                cat = str(irow["filter_category"] or "").strip().lower()
                raw_content = str(irow["content"] or "").strip()
                safe_content = _GRAY_ENROLL_REDACTED_TEXT if cat == "gray_enroll" else raw_content
                ts_epoch = float(irow["received_at_epoch"])
                bid = int(irow["batch_id"]) if irow["batch_id"] is not None else None
                included_seqs.add(seq_val)
                event_ts_by_seq[seq_val] = ts_epoch
                if bid is not None:
                    included_batch_ids.add(bid)
                    max_seq_by_batch[bid] = max(max_seq_by_batch.get(bid, 0), seq_val)
                inb_att = inbound_att_by_seq.get(seq_val)
                reader_entry = {
                        "role": "reader",
                        "seq": seq_val,
                        "msg_type": str(irow["msg_type"] or "").strip().lower(),
                        "filter_category": cat,
                        "filter_reason": str(irow["filter_reason"] or ""),
                        "link_meta": parse_link_metadata_json(irow["link_meta_json"]),
                        "attachment": dict(inb_att) if inb_att is not None else None,
                        "content": safe_content,
                        "created_at_epoch": ts_epoch,
                        "created_at_utc": str(irow["received_at_utc"] or ""),
                        "is_current": seq_val == target_seq,
                        "status": "",
                        "trigger_kind": "",
                        "operator_username": "",
                        "_anchor_seq": seq_val,
                        "_role_order": 0,
                        "_tie_id": seq_val,
                    }
                if seq_val in inbox_actions:
                    reader_entry["inbox_action"] = inbox_actions[seq_val]
                entries.append(reader_entry)

            def _anchor_seq_for_time(ts_epoch: float) -> int:
                prior = [s for s, t in event_ts_by_seq.items() if t <= ts_epoch + 1e-6]
                if prior:
                    return max(prior)
                return max(included_seqs) if included_seqs else target_seq

            # 2) Linked case metadata and case message thread (fallback for pruned reader events + notes)
            case_info: dict[str, Any] | None = None
            case_summary = None
            case_rows_by_id: dict[int, dict[str, Any]] = {}
            case_msg_rows: list[sqlite3.Row] = []
            case_msg_att_by_id: dict[int, dict[str, Any]] = {}
            if case_ids:
                c_list = sorted(case_ids)
                c_ph = ",".join("?" for _ in c_list)
                for scrow in self._conn.execute(
                    f"""
                    SELECT case_id, case_kind, status, closed_by, resolution_note, department
                    FROM staff_cases
                    WHERE account_id = ? AND reader_id = ? AND case_id IN ({c_ph})
                    ORDER BY case_id ASC
                    """,
                    (account_id, reader_id, *c_list),
                ).fetchall():
                    cid = int(scrow["case_id"])
                    case_rows_by_id[cid] = {
                        "case_id": cid,
                        "case_kind": str(scrow["case_kind"] or "staff_todo"),
                        "status": str(scrow["status"] or "open"),
                        "closed_by": str(scrow["closed_by"] or ""),
                        "resolution_note": str(scrow["resolution_note"] or ""),
                        "department": str(scrow["department"]),
                    }
                primary_cid = (
                    int(target["staff_case_id"])
                    if target["staff_case_id"] is not None and int(target["staff_case_id"]) in case_rows_by_id
                    else (max(case_rows_by_id) if case_rows_by_id else None)
                )
                if primary_cid is not None:
                    primary_case = case_rows_by_id[primary_cid]
                    case_summary = {key: primary_case[key] for key in ("case_id", "department", "status")}
                    if department is None or primary_case["department"] == department:
                        case_info = {key: value for key, value in primary_case.items() if key != "department"}
                        if session_scope:
                            case_info.pop("closed_by")
                            case_info.pop("resolution_note")
                    elif session_scope:
                        case_summary.pop("case_id")

                if case_rows_by_id and not session_scope:
                    valid_cids = sorted(case_rows_by_id)
                    vc_ph = ",".join("?" for _ in valid_cids)
                    case_msg_rows = self._conn.execute(
                        f"""
                        SELECT item_id, case_id, batch_id, event_seq, sender_role,
                               content, operator_username, attachment_id, link_meta_json,
                               created_at_epoch, created_at_utc
                        FROM staff_case_messages
                        WHERE case_id IN ({vc_ph})
                        ORDER BY created_at_epoch ASC, item_id ASC
                        """,
                        tuple(valid_cids),
                    ).fetchall()
                    case_msg_att_by_id = self._load_public_attachments_by_ids_locked(
                        int(mrow["attachment_id"])
                        for mrow in case_msg_rows
                        if mrow["attachment_id"] is not None
                    )
                    for mrow in case_msg_rows:
                        role_raw = str(mrow["sender_role"] or "").strip().lower()
                        if role_raw not in ("reader", "user"):
                            continue
                        m_seq = int(mrow["event_seq"]) if mrow["event_seq"] is not None else None
                        m_bid = int(mrow["batch_id"]) if mrow["batch_id"] is not None else None
                        if (m_seq is not None and m_seq in included_seqs) or (
                            m_bid is not None and m_bid in included_batch_ids
                        ):
                            continue
                        m_content = str(mrow["content"] or "").strip()
                        if not m_content:
                            continue
                        m_att_id = int(mrow["attachment_id"]) if mrow["attachment_id"] is not None else None
                        m_att = case_msg_att_by_id.get(m_att_id) if m_att_id is not None else None
                        m_link_meta = parse_link_metadata_json(mrow["link_meta_json"])
                        entries.append(
                            {
                                "role": "reader",
                                "seq": m_seq,
                                "msg_type": "image" if m_att is not None else ("link" if m_link_meta is not None else "text"),
                                "filter_category": "question",
                                "filter_reason": "",
                                "link_meta": m_link_meta,
                                "attachment": dict(m_att) if m_att is not None else None,
                                "content": m_content,
                                "created_at_epoch": float(mrow["created_at_epoch"]),
                                "created_at_utc": str(mrow["created_at_utc"] or ""),
                                "is_current": False,
                                "status": "",
                                "trigger_kind": "",
                                "operator_username": "",
                                "_anchor_seq": m_seq if m_seq is not None else 0,
                                "_role_order": 0,
                                "_tie_id": int(mrow["item_id"]),
                            }
                        )

            # 3) AI / system auto replies bound to events or linked cases
            auto_by_id: dict[int, dict[str, Any]] = {}
            auto_anchor_by_id: dict[int, int] = {}
            staff_out_rows: list[sqlite3.Row] = []
            if session_scope:
                for row in session_rows:
                    if row["reply_id"] is None:
                        continue
                    if row["trigger_kind"] in ("staff_dashboard_reply", "staff_feedback_receipt", "staff_case_reply"):
                        staff_out_rows.append(row)
                    else:
                        rid = int(row["reply_id"])
                        auto_by_id[rid] = dict(row)
                        auto_anchor_by_id[rid] = int(row["event_seq"])
            elif included_seqs:
                inc_list = sorted(included_seqs)
                inc_ph = ",".join("?" for _ in inc_list)
                for arow in self._conn.execute(
                    f"""
                    SELECT ie.seq AS event_seq,
                           o.reply_id,
                           o.trigger_kind,
                           o.trigger_ref_id,
                           o.content,
                           o.delivery_mode,
                           o.status,
                           o.operator_username,
                           o.msg_type,
                           o.attachment_id,
                           o.created_at_epoch,
                           o.created_at_utc
                    FROM inbound_events AS ie
                    JOIN outbound_replies AS o
                      ON {_INBOX_AUTO_REPLY_MATCH_SQL}
                    WHERE ie.seq IN ({inc_ph})
                    ORDER BY o.reply_id ASC
                    """,
                    tuple(inc_list),
                ).fetchall():
                    rid = int(arow["reply_id"])
                    auto_anchor_by_id[rid] = max(auto_anchor_by_id.get(rid, 0), int(arow["event_seq"]))
                    if rid not in auto_by_id:
                        auto_by_id[rid] = dict(arow)

            if not session_scope and case_rows_by_id:
                valid_cids = sorted(case_rows_by_id)
                vc_ph = ",".join("?" for _ in valid_cids)
                for arow in self._conn.execute(
                    f"""
                    SELECT reply_id, trigger_kind, trigger_ref_id, content,
                           delivery_mode, status, operator_username,
                           msg_type, attachment_id,
                           created_at_epoch, created_at_utc
                    FROM outbound_replies
                    WHERE account_id = ? AND reader_id = ?
                      AND trigger_kind IN ({_AUTO_REPLY_CASE_TRIGGER_KINDS_SQL})
                      AND trigger_ref_id IN ({vc_ph})
                    ORDER BY reply_id ASC
                    """,
                    (account_id, reader_id, *valid_cids),
                ).fetchall():
                    rid = int(arow["reply_id"])
                    if rid not in auto_by_id:
                        auto_by_id[rid] = dict(arow)
                        auto_anchor_by_id[rid] = _anchor_seq_for_time(float(arow["created_at_epoch"]))

            auto_att_by_id = self._load_public_attachments_by_ids_locked(
                int(arow["attachment_id"])
                for arow in auto_by_id.values()
                if arow.get("attachment_id") is not None
            )
            for rid, arow in sorted(auto_by_id.items()):
                tkind = str(arow["trigger_kind"] or "").strip().lower()
                st = str(arow["status"] or "").strip().lower()
                if st == "shadow":
                    continue
                content = str(arow["content"] or "").strip()
                if not content and arow.get("attachment_id") is None:
                    continue
                a_att_id = int(arow["attachment_id"]) if arow.get("attachment_id") is not None else None
                a_att = auto_att_by_id.get(a_att_id) if a_att_id is not None else None
                entries.append(
                    {
                        "role": "auto",
                        "seq": None,
                        "msg_type": str(arow.get("msg_type") or "").strip().lower() if a_att is not None else "",
                        "filter_category": "",
                        "filter_reason": "",
                        "link_meta": None,
                        "attachment": dict(a_att) if a_att is not None else None,
                        "content": content,
                        "created_at_epoch": float(arow["created_at_epoch"]),
                        "created_at_utc": str(arow["created_at_utc"] or ""),
                        "is_current": False,
                        "status": st,
                        "trigger_kind": tkind,
                        "operator_username": str(arow["operator_username"] or "").strip(),
                        "_anchor_seq": auto_anchor_by_id[rid],
                        "_role_order": 1,
                        "_tie_id": rid,
                    }
                )

            # 4) Staff replies from outbound_replies + deduplicated staff_case_messages
            staff_clauses: list[str] = []
            staff_params: list[Any] = [account_id, reader_id]
            if not session_scope and included_seqs:
                inc_list = sorted(included_seqs)
                inc_ph = ",".join("?" for _ in inc_list)
                staff_clauses.append(
                    f"(trigger_kind IN ('staff_dashboard_reply', 'staff_feedback_receipt') AND trigger_ref_id IN ({inc_ph}))"
                )
                staff_params.extend(inc_list)
            if not session_scope and case_rows_by_id:
                valid_cids = sorted(case_rows_by_id)
                vc_ph = ",".join("?" for _ in valid_cids)
                staff_params.extend(valid_cids)
                staff_clauses.append(
                    f"(trigger_kind = 'staff_case_reply' AND trigger_ref_id IN ({vc_ph}))"
                )

            sent_staff_dedupe: list[dict[str, Any]] = []
            if staff_clauses:
                staff_out_rows = self._conn.execute(
                    f"""
                    SELECT reply_id, trigger_kind, trigger_ref_id, content,
                           status, operator_username, msg_type, attachment_id,
                           created_at_epoch, created_at_utc
                    FROM outbound_replies AS o
                    WHERE account_id = ? AND reader_id = ?
                      AND ({' OR '.join(staff_clauses)})
                      AND {_STAFF_REPLY_VISIBLE_SQL}
                    ORDER BY reply_id ASC
                    """,
                    (*staff_params, department, department),
                ).fetchall()
            if staff_out_rows:
                staff_att_by_id = self._load_public_attachments_by_ids_locked(
                    int(srow["attachment_id"])
                    for srow in staff_out_rows
                    if srow["attachment_id"] is not None
                )
                for srow in staff_out_rows:
                    content = str(srow["content"] or "").strip()
                    if not content and srow["attachment_id"] is None:
                        continue
                    rid = int(srow["reply_id"])
                    tkind = str(srow["trigger_kind"] or "").strip().lower()
                    tref = int(srow["trigger_ref_id"]) if srow["trigger_ref_id"] is not None else None
                    st = str(srow["status"] or "").strip().lower()
                    if st == "shadow":
                        continue
                    op = str(srow["operator_username"] or "").strip()
                    ts_epoch = float(srow["created_at_epoch"])
                    s_att_id = int(srow["attachment_id"]) if srow["attachment_id"] is not None else None
                    s_att = staff_att_by_id.get(s_att_id) if s_att_id is not None else None
                    s_msg_type = str(srow["msg_type"] or "").strip().lower()
                    if session_scope:
                        anchor = int(srow["event_seq"])
                    else:
                        anchor = (
                            tref
                            if (tkind in {"staff_dashboard_reply", "staff_feedback_receipt"} and tref is not None)
                            else _anchor_seq_for_time(ts_epoch)
                        )
                    if st == "sent" and not session_scope:
                        sent_staff_dedupe.append(
                            {
                                "content": content,
                                "op": op,
                                "ts": ts_epoch,
                                "attachment_id": s_att_id,
                                "used": False,
                            }
                        )
                    entries.append(
                        {
                            "role": "staff",
                            "seq": None,
                            "msg_type": s_msg_type if s_msg_type and s_msg_type != "text" else "",
                            "filter_category": "",
                            "filter_reason": "",
                            "link_meta": None,
                            "attachment": dict(s_att) if s_att is not None else None,
                            "content": content,
                            "created_at_epoch": ts_epoch,
                            "created_at_utc": str(srow["created_at_utc"] or ""),
                            "is_current": False,
                            "status": st,
                            "trigger_kind": tkind,
                            "operator_username": op,
                            "_anchor_seq": anchor,
                            "_role_order": 2,
                            "_tie_id": rid,
                        }
                    )

            for mrow in case_msg_rows:
                role_raw = str(mrow["sender_role"] or "").strip().lower()
                if role_raw not in ("staff", "librarian", "admin"):
                    continue
                content = str(mrow["content"] or "").strip()
                if not content:
                    continue
                op = str(mrow["operator_username"] or "").strip()
                ts_epoch = float(mrow["created_at_epoch"])
                m_att_id = int(mrow["attachment_id"]) if mrow["attachment_id"] is not None else None
                matched_outbound = False
                for cand in sent_staff_dedupe:
                    if cand["used"]:
                        continue
                    if (
                        cand["content"] == content
                        and cand["attachment_id"] == m_att_id
                        and (not cand["op"] or not op or cand["op"] == op)
                        and abs(cand["ts"] - ts_epoch) <= 10.0
                    ):
                        cand["used"] = True
                        matched_outbound = True
                        break
                if matched_outbound:
                    continue
                cid = int(mrow["case_id"])
                c_meta = case_rows_by_id[cid]
                # A case-only staff entry may be an internal note, even on an older ticket.
                if department is not None and c_meta["department"] != department:
                    continue
                is_close_note = (
                    str(c_meta.get("status") or "") == "closed"
                    and str(c_meta.get("resolution_note") or "").strip() == content
                )
                m_att = case_msg_att_by_id.get(m_att_id) if m_att_id is not None else None
                entries.append(
                    {
                        "role": "staff",
                        "seq": None,
                        "msg_type": "image" if m_att is not None else "",
                        "filter_category": "",
                        "filter_reason": "",
                        "link_meta": parse_link_metadata_json(mrow["link_meta_json"]),
                        "attachment": dict(m_att) if m_att is not None else None,
                        "content": content,
                        "created_at_epoch": ts_epoch,
                        "created_at_utc": str(mrow["created_at_utc"] or ""),
                        "is_current": False,
                        "status": "note" if is_close_note else "sent",
                        "trigger_kind": "staff_case_note" if is_close_note else "staff_case_reply",
                        "operator_username": op,
                        "_anchor_seq": _anchor_seq_for_time(ts_epoch),
                        "_role_order": 2,
                        "_tie_id": int(mrow["item_id"]),
                    }
                )

            entries.sort(
                key=lambda item: (
                    float(item["created_at_epoch"]),
                    int(item["_anchor_seq"]),
                    int(item["_role_order"]),
                    int(item["_tie_id"]),
                )
            )
            reader_message_count = sum(1 for item in entries if item["role"] == "reader")
            if session_scope:
                topic_kind = "session"
                is_new_topic = False
            elif case_info is not None:
                topic_kind = "staff_case"
                is_new_topic = reader_message_count <= 1 and not used_clarification
            elif used_clarification:
                topic_kind = "clarification"
                is_new_topic = False
            elif reader_message_count > 1:
                topic_kind = "merged_batch"
                is_new_topic = False
            else:
                topic_kind = "single"
                is_new_topic = True

            operator_profiles = self._operator_identity_profiles_locked(
                item.get("operator_username", "")
                for item in entries
                if item.get("role") in {"auto", "staff"}
            )
            for item in entries:
                profile = operator_profiles.get(
                    str(item.get("operator_username") or "").strip()
                )
                if profile is not None:
                    item.update(profile)

            cleaned_items: list[dict[str, Any]] = []
            for item in entries:
                cleaned = {
                        "role": item["role"],
                        "seq": item["seq"],
                        "msg_type": item["msg_type"],
                        "filter_category": item["filter_category"],
                        "filter_reason": item["filter_reason"],
                        "link_meta": item["link_meta"],
                        "attachment": item["attachment"],
                        "content": item["content"],
                        "created_at_utc": item["created_at_utc"],
                        "is_current": bool(item["is_current"]),
                        "status": item["status"],
                        "trigger_kind": item["trigger_kind"],
                        "operator_username": item["operator_username"],
                        "operator_display_name": str(item.get("operator_display_name") or ""),
                        "operator_department": str(item.get("operator_department") or ""),
                        "operator_profile_found": bool(item.get("operator_profile_found", False)),
                        "operator_deleted": bool(item.get("operator_deleted", False)),
                    }
                if "inbox_action" in item:
                    cleaned["inbox_action"] = item["inbox_action"]
                cleaned_items.append(cleaned)
            reply_quota = self._reader_reply_quota_locked(
                account_id,
                reader_id,
                now_epoch=now,
            )
            return {
                "seq": target_seq,
                "topic_kind": topic_kind,
                "is_new_topic": is_new_topic,
                "reader_message_count": reader_message_count,
                "total_items": len(cleaned_items),
                "case": case_info,
                "case_summary": case_summary,
                "reply_quota": reply_quota,
                "reader_event_snapshot": max(included_seqs, default=target_seq) if session_scope else target_seq,
                "items": cleaned_items,
            }
