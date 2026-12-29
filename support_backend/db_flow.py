"""Routing projections for the dashboard flow radar."""

from __future__ import annotations

from datetime import timedelta
from typing import Any
from .notifications import truncate_notification_text
from .runtime_logs import mask_reader_id
from .db_common import (
    _AUTO_REPLY_BATCH_TRIGGER_KINDS,
    _AUTO_REPLY_CASE_TRIGGER_KINDS,
    _AUTO_REPLY_BATCH_TRIGGER_KIND_SET,
    _FLOW_STAGE_PREFERRED_TRIGGER_KINDS,
    _FLOW_STAGE_STRICT_CASE_STAGES,
    _GRAY_ENROLL_REDACTED_TEXT,
    _epoch_to_utc8,
)


class FlowEvents:
    def list_flow_events(
        self,
        *,
        after_seq: int | None = None,
        after_run_id: int | None = None,
        through_seq: int | None = None,
        through_run_id: int | None = None,
        page_after_seq: int = 0,
        limit: int = 24,
        now_epoch: float | None = None,
        include_content: bool = True,
        include_counts: bool = True,
        department: str | None = None,
    ) -> dict[str, Any]:
        """Return sanitized recent or incremental inbound routing records for the live flow radar.

        Keep the original after-cursors and both upper bounds until the last page.
        Never returns raw ``reader_id`` (OpenID) or ``account_id``.
        """
        safe_limit = max(1, min(int(limit or 24), 40))
        incremental = after_seq is not None or after_run_id is not None
        reader_message = "LOWER(msg_type) <> 'event' AND event = ''"
        with self._lock:
            now_val = float(self._clock() if now_epoch is None else now_epoch)
            now_dt = _epoch_to_utc8(now_val)
            latest_seq = through_seq if incremental else None
            if latest_seq is None:
                latest_seq = int(self._conn.execute(
                    f"SELECT COALESCE(MAX(seq), 0) FROM inbound_events WHERE {reader_message}"
                ).fetchone()[0])
            latest_run_id = through_run_id if incremental else None
            if latest_run_id is None:
                latest_run_id = int(self._conn.execute(
                    "SELECT COALESCE(MAX(run_id), 0) FROM triage_runs"
                ).fetchone()[0])

            active_batches = {"open": 0, "processing": 0, "queued": 0, "active_total": 0}
            for brow in self._conn.execute(
                """
                SELECT status, COUNT(*) AS cnt
                FROM merge_batches
                WHERE status IN ('open', 'processing', 'queued')
                GROUP BY status
                """
            ).fetchall():
                st = str(brow["status"])
                if st in active_batches:
                    active_batches[st] = int(brow["cnt"])
            active_batches["active_total"] = (
                active_batches["open"] + active_batches["processing"] + active_batches["queued"]
            )

            counts_7d: dict[str, dict[str, int]] = {}
            if include_counts:
                today_start_dt = now_dt.replace(hour=0, minute=0, second=0, microsecond=0)
                day0_epoch = (today_start_dt - timedelta(days=6)).timestamp()
                tomorrow_epoch = (today_start_dt + timedelta(days=1)).timestamp()
                filter_counts_7d = {
                    "question": 0,
                    "feedback": 0,
                    "greeting": 0,
                    "invalid": 0,
                    "unsupported": 0,
                    "emergency": 0,
                    "human_request": 0,
                    "gray_enroll": 0,
                }
                for frow in self._conn.execute(
                    f"""
                    SELECT filter_category, COUNT(*) AS cnt
                    FROM inbound_events
                    WHERE received_at_epoch >= ? AND received_at_epoch < ? AND {reader_message}
                    GROUP BY filter_category
                    """,
                    (day0_epoch, tomorrow_epoch),
                ).fetchall():
                    cat = str(frow["filter_category"] or "")
                    if cat in filter_counts_7d:
                        filter_counts_7d[cat] += int(frow["cnt"])

                stage_counts_7d: dict[str, int] = {}
                for srow in self._conn.execute(
                    """
                    SELECT tr.stage_path, COUNT(*) AS cnt
                    FROM triage_runs AS tr
                    JOIN merge_batches AS mb ON mb.batch_id = tr.batch_id AND mb.generation = tr.generation
                    WHERE tr.created_at_epoch >= ? AND tr.created_at_epoch < ?
                    GROUP BY tr.stage_path
                    """,
                    (day0_epoch, tomorrow_epoch),
                ).fetchall():
                    sp = str(srow["stage_path"] or "").strip()
                    if sp:
                        stage_counts_7d[sp] = int(srow["cnt"])
                counts_7d = {"filter_counts_7d": filter_counts_7d, "stage_counts_7d": stage_counts_7d}

            select_events = """
                SELECT seq, received_at_epoch, account_id, reader_id, msg_type, content,
                       filter_category, filter_reason, batch_id, staff_case_id, feedback_id
                FROM inbound_events
            """
            if not incremental:
                event_rows = self._conn.execute(
                    f"{select_events} WHERE {reader_message} ORDER BY seq DESC LIMIT ?",
                    (safe_limit,),
                ).fetchall()
            else:
                # Page over the union of new messages and old messages whose batch now has a run.
                candidates: list[str] = []
                params: list[int] = []
                if after_seq is not None and max(after_seq, page_after_seq) < latest_seq:
                    candidates.append(
                        f"SELECT seq FROM inbound_events WHERE seq > ? AND seq <= ? AND {reader_message}"
                    )
                    params.extend((max(after_seq, page_after_seq), latest_seq))
                if after_run_id is not None and after_run_id < latest_run_id and page_after_seq < latest_seq:
                    candidates.append(
                        f"""
                        SELECT e.seq FROM (
                            SELECT DISTINCT batch_id FROM triage_runs WHERE run_id > ? AND run_id <= ?
                        ) AS t
                        JOIN inbound_events AS e ON e.batch_id = t.batch_id
                        WHERE e.seq > ? AND e.seq <= ? AND {reader_message}
                        """
                    )
                    params.extend((after_run_id, latest_run_id, page_after_seq, latest_seq))
                event_rows = self._conn.execute(
                    f"{select_events} WHERE seq IN ({' UNION '.join(candidates)} ORDER BY seq LIMIT ?) ORDER BY seq",
                    (*params, safe_limit + 1),
                ).fetchall() if candidates else []

            has_more = len(event_rows) > safe_limit
            if has_more:
                event_rows.pop()
            batch_ids = sorted({int(r["batch_id"]) for r in event_rows if r["batch_id"] is not None})
            batches_by_id: dict[int, dict[str, Any]] = {}
            triage_by_batch: dict[int, dict[str, Any]] = {}
            if batch_ids:
                ph = ",".join("?" for _ in batch_ids)
                for brow in self._conn.execute(
                    f"""
                    SELECT batch_id, status, message_count, generation, preempt_count,
                           merged_text, route_stage, staff_case_id
                    FROM merge_batches
                    WHERE batch_id IN ({ph})
                    """,
                    batch_ids,
                ).fetchall():
                    batches_by_id[int(brow["batch_id"])] = {
                        "status": str(brow["status"] or ""),
                        "message_count": int(brow["message_count"] or 0),
                        "generation": int(brow["generation"] or 1),
                        "preempt_count": int(brow["preempt_count"] or 0),
                        "merged_text": str(brow["merged_text"] or ""),
                        "route_stage": str(brow["route_stage"] or ""),
                        "staff_case_id": int(brow["staff_case_id"])
                        if brow["staff_case_id"] is not None
                        else None,
                    }
                feedback_by_batch = {
                    r["batch_id"]: r["feedback_id"] for r in event_rows if r["feedback_id"] is not None
                }
                for trow in self._conn.execute(
                    f"""
                    SELECT t.run_id, t.batch_id, t.account_id, t.reader_id, t.clarified_already, t.stage_path,
                           t.decision_route, t.decision_preset_id, t.decision_confidence, t.decision_duration_ms,
                           t.preset_id, t.source_url, t.section_title, t.reply_preview,
                           t.staff_case_id, t.learned_rule_id, t.created_at_epoch,
                           o.status AS outbound_status, o.delivery_mode AS outbound_mode, o.content AS outbound_content
                    FROM triage_runs AS t
                    JOIN merge_batches AS mb ON mb.batch_id = t.batch_id AND mb.generation = t.generation
                    LEFT JOIN outbound_replies AS o ON o.outbox_run_id = t.run_id
                        AND o.account_id = t.account_id AND o.reader_id = t.reader_id
                    WHERE t.batch_id IN ({ph}) AND t.run_id <= ?
                    ORDER BY t.run_id ASC
                    """,
                    (*batch_ids, latest_run_id),
                ).fetchall():
                    # Ordered ASC so the latest run_id wins for each batch_id.
                    triage_by_batch[int(trow["batch_id"])] = {
                        "run_id": int(trow["run_id"]),
                        "clarified_already": bool(trow["clarified_already"]),
                        "stage_path": str(trow["stage_path"] or ""),
                        "decision_route": str(trow["decision_route"] or ""),
                        "decision_preset_id": str(trow["decision_preset_id"] or ""),
                        "decision_confidence": round(float(trow["decision_confidence"]), 2)
                        if trow["decision_confidence"] is not None
                        else None,
                        "decision_duration_ms": int(trow["decision_duration_ms"])
                        if trow["decision_duration_ms"] is not None
                        else None,
                        "preset_id": str(trow["preset_id"] or ""),
                        "source_url": str(trow["source_url"] or ""),
                        "section_title": str(trow["section_title"] or ""),
                        "reply_preview": self._audit_reply_text(trow, feedback_by_batch.get(trow["batch_id"]))
                        if include_content else str(trow["reply_preview"] or ""),
                        "outbound": {
                            "status": trow["outbound_status"],
                            "delivery_mode": trow["outbound_mode"],
                            "content": trow["outbound_content"],
                        } if trow["outbound_status"] is not None else None,
                        "staff_case_id": int(trow["staff_case_id"])
                        if trow["staff_case_id"] is not None
                        else None,
                        "learned_rule_id": int(trow["learned_rule_id"])
                        if trow["learned_rule_id"] is not None
                        else None,
                        "created_at_epoch": float(trow["created_at_epoch"]),
                    }

            # Batch-load outbound reply outcomes scoped by (account_id, reader_id, trigger_kind, trigger_ref_id)
            seq_refs = sorted({int(r["seq"]) for r in event_rows})
            fb_refs = sorted({int(r["feedback_id"]) for r in event_rows if r["feedback_id"] is not None})
            account_ids = sorted({str(r["account_id"] or "") for r in event_rows})
            reader_ids = sorted({str(r["reader_id"] or "") for r in event_rows if r["reader_id"]})
            case_refs_set: set[int] = set()
            for r in event_rows:
                if r["staff_case_id"] is not None:
                    case_refs_set.add(int(r["staff_case_id"]))
                bid = int(r["batch_id"]) if r["batch_id"] is not None else None
                if bid is not None:
                    b_info = batches_by_id.get(bid)
                    if b_info and b_info["staff_case_id"] is not None:
                        case_refs_set.add(int(b_info["staff_case_id"]))
                    t_info = triage_by_batch.get(bid)
                    if t_info and t_info["staff_case_id"] is not None:
                        case_refs_set.add(int(t_info["staff_case_id"]))
            all_refs = sorted(set(seq_refs) | set(fb_refs) | set(batch_ids) | case_refs_set)
            outbound_by_key: dict[tuple[str, str, str, int], list[dict[str, Any]]] = {}
            if all_refs and account_ids and reader_ids:
                aph = ",".join("?" for _ in account_ids)
                uph = ",".join("?" for _ in reader_ids)
                rph = ",".join("?" for _ in all_refs)
                for orow in self._conn.execute(
                    f"""
                    SELECT account_id, reader_id, trigger_kind, trigger_ref_id,
                           status, delivery_mode, content, created_at_epoch
                    FROM outbound_replies
                    WHERE account_id IN ({aph})
                      AND reader_id IN ({uph})
                      AND trigger_ref_id IN ({rph})
                      AND outbox_run_id IS NULL
                      AND trigger_kind NOT IN ('staff_dashboard_reply', 'staff_case_reply', 'staff_feedback_receipt')
                    ORDER BY reply_id ASC
                    """,
                    account_ids + reader_ids + all_refs,
                ).fetchall():
                    if orow["trigger_ref_id"] is None:
                        continue
                    tk = str(orow["trigger_kind"] or "")
                    key = (
                        str(orow["account_id"] or ""),
                        str(orow["reader_id"] or ""),
                        tk,
                        int(orow["trigger_ref_id"]),
                    )
                    outbound_by_key.setdefault(key, []).append(
                        {
                            "status": str(orow["status"] or ""),
                            "delivery_mode": str(orow["delivery_mode"] or ""),
                            "trigger_kind": tk,
                            "content": str(orow["content"] or ""),
                            "created_at_epoch": float(orow["created_at_epoch"]),
                        }
                    )

            # Identify seq==batch_id filter greetings so batch greeting lookup never steals entries[0]
            filter_greeting_keys: set[tuple[str, str, int]] = set()
            greeting_batch_refs = sorted(
                {ref_id for _, _, tk, ref_id in outbound_by_key if tk == "greeting" and ref_id in batches_by_id}
            )
            if greeting_batch_refs:
                gph = ",".join("?" for _ in greeting_batch_refs)
                for grow in self._conn.execute(
                    f"""
                    SELECT account_id, reader_id, seq
                    FROM inbound_events
                    WHERE seq IN ({gph})
                      AND filter_category = 'greeting'
                      AND batch_id IS NULL
                    """,
                    greeting_batch_refs,
                ).fetchall():
                    filter_greeting_keys.add(
                        (str(grow["account_id"] or ""), str(grow["reader_id"] or ""), int(grow["seq"]))
                    )

            cases_by_id: dict[int, dict[str, str]] = {}
            if case_refs_set:
                sorted_cases = sorted(case_refs_set)
                cph = ",".join("?" for _ in sorted_cases)
                for crow in self._conn.execute(
                    f"""
                    SELECT case_id, case_kind, status, summary
                    FROM staff_cases
                    WHERE case_id IN ({cph}) AND (? IS NULL OR department = ?)
                    """,
                    (*sorted_cases, department, department),
                ).fetchall():
                    cases_by_id[int(crow["case_id"])] = {
                        "case_kind": str(crow["case_kind"] or ""),
                        "status": str(crow["status"] or ""),
                        "summary": str(crow["summary"] or ""),
                    }

            def _ordered_kinds(base: tuple[str, ...], preferred: tuple[str, ...]) -> tuple[str, ...]:
                if not preferred:
                    return base
                head = tuple(k for k in preferred if k in base)
                if not head:
                    return base
                return head + tuple(k for k in base if k not in head)

            def _lookup_outbound(
                *,
                account_id: str,
                reader_id: str,
                seq_val: int,
                rec_ep: float,
                filter_cat: str,
                filter_reason: str,
                batch_val: int | None,
                case_val: int | None,
                fb_val: int | None,
                stage_path: str,
                triage_reply_empty: bool,
            ) -> dict[str, str]:
                empty = {"status": "", "delivery_mode": "", "trigger_kind": "", "content": ""}
                if not reader_id or filter_cat in ("invalid", "unsupported"):
                    return empty

                def _pick(
                    kinds: tuple[str, ...],
                    ref_id: int | None,
                    *,
                    min_epoch: float | None = None,
                    prefer_latest: bool = True,
                    batch_greeting_guard: bool = False,
                ) -> dict[str, str] | None:
                    if ref_id is None:
                        return None
                    for tk in kinds:
                        entries = outbound_by_key.get((account_id, reader_id, tk, ref_id))
                        if not entries:
                            continue
                        eff_min = min_epoch
                        if batch_greeting_guard and tk == "greeting":
                            if (account_id, reader_id, ref_id) in filter_greeting_keys:
                                entries = entries[1:]
                                if not entries:
                                    continue
                            if eff_min is None:
                                eff_min = rec_ep
                        if eff_min is not None:
                            matched = [e for e in entries if e["created_at_epoch"] >= eff_min]
                            if not matched:
                                continue
                        else:
                            matched = entries
                        chosen = matched[-1] if prefer_latest else matched[0]
                        return {
                            "status": chosen["status"],
                            "delivery_mode": chosen["delivery_mode"],
                            "trigger_kind": chosen["trigger_kind"],
                            "content": chosen["content"],
                        }
                    return None

                if filter_cat == "greeting":
                    return _pick(("greeting",), seq_val, prefer_latest=False) or empty
                if filter_cat == "gray_enroll":
                    return _pick(("gray_enroll",), seq_val) or empty
                if filter_cat == "feedback":
                    return _pick(("feedback",), fb_val) or empty
                if filter_cat == "emergency":
                    return _pick(("emergency",), case_val, min_epoch=rec_ep, prefer_latest=False) or empty
                if filter_cat == "human_request" and filter_reason == "explicit_human_request":
                    return _pick(("fallback_staff",), case_val, min_epoch=rec_ep, prefer_latest=False) or empty
                if filter_cat == "question":
                    if stage_path in ("learned_invalid", "staff_case_appended"):
                        return empty
                    preferred = _FLOW_STAGE_PREFERRED_TRIGGER_KINDS.get(stage_path, ())
                    # Batch-reply stages (even if failed outbound later escalated to a staff_case) own batch_val.
                    if preferred and all(k in _AUTO_REPLY_BATCH_TRIGGER_KIND_SET for k in preferred):
                        batch_kinds = _ordered_kinds(_AUTO_REPLY_BATCH_TRIGGER_KINDS, preferred)
                        return _pick(batch_kinds, batch_val, batch_greeting_guard=True) or empty
                    if case_val is not None:
                        if stage_path in _FLOW_STAGE_STRICT_CASE_STAGES:
                            if triage_reply_empty:
                                return empty
                            case_kinds = preferred
                        else:
                            case_kinds = _ordered_kinds(_AUTO_REPLY_CASE_TRIGGER_KINDS, preferred)
                        hit = _pick(case_kinds, case_val, min_epoch=rec_ep, prefer_latest=False)
                        if hit is not None or stage_path != "":
                            return hit or empty
                    if batch_val is not None:
                        batch_kinds = _ordered_kinds(_AUTO_REPLY_BATCH_TRIGGER_KINDS, preferred)
                        return _pick(batch_kinds, batch_val, batch_greeting_guard=True) or empty
                return empty

            items: list[dict[str, Any]] = []
            for row in event_rows:
                seq_val = int(row["seq"])
                rec_ep = float(row["received_at_epoch"])
                rec_dt = _epoch_to_utc8(rec_ep)
                acct_id = str(row["account_id"] or "")
                rdr_id = str(row["reader_id"] or "")
                fcat = str(row["filter_category"] or "").strip().lower()
                freason = str(row["filter_reason"] or "").strip()
                bid = int(row["batch_id"]) if row["batch_id"] is not None else None
                fb_id = int(row["feedback_id"]) if row["feedback_id"] is not None else None
                b_info = batches_by_id.get(bid) if bid is not None else None
                t_info = triage_by_batch.get(bid) if bid is not None else None

                case_id = (
                    t_info["staff_case_id"]
                    if t_info is not None and t_info["staff_case_id"] is not None
                    else (
                        b_info["staff_case_id"]
                        if b_info is not None and b_info["staff_case_id"] is not None
                        else (int(row["staff_case_id"]) if row["staff_case_id"] is not None else None)
                    )
                )
                out_info = (t_info["outbound"] if t_info is not None else None) or _lookup_outbound(
                    account_id=acct_id,
                    reader_id=rdr_id,
                    seq_val=seq_val,
                    rec_ep=rec_ep,
                    filter_cat=fcat,
                    filter_reason=freason,
                    batch_val=bid,
                    case_val=case_id,
                    fb_val=fb_id,
                    stage_path=(t_info["stage_path"] if t_info is not None else
                                "staff_case_appended" if b_info and b_info["route_stage"] == "staff_case_appended" else ""),
                    triage_reply_empty=bool(t_info is not None and not t_info["reply_preview"]),
                )

                if fcat == "gray_enroll":
                    raw_content = _GRAY_ENROLL_REDACTED_TEXT
                else:
                    raw_content = str(row["content"] or "").strip()
                    if not raw_content and b_info is not None:
                        raw_content = b_info["merged_text"]
                if include_content:
                    message_text = truncate_notification_text(raw_content, limit=400)
                    excerpt = truncate_notification_text(raw_content, limit=64)
                    reply_text = (
                        t_info["reply_preview"]
                        if (t_info is not None and t_info["reply_preview"])
                        else out_info.get("content", "")
                    )
                    reply_excerpt = truncate_notification_text(reply_text, limit=96)
                else:
                    message_text = ""
                    excerpt = ""
                    reply_text = ""
                    reply_excerpt = ""
                case_info = cases_by_id.get(case_id) if case_id is not None else None
                duration_ms: int | None = None
                if t_info is not None:
                    if t_info["decision_duration_ms"] is not None:
                        duration_ms = t_info["decision_duration_ms"]
                    else:
                        elapsed = int(round(max(0.0, (t_info["created_at_epoch"] - rec_ep) * 1000.0)))
                        duration_ms = elapsed if elapsed <= 60_000 else None

                items.append(
                    {
                        "seq": seq_val,
                        "received_at_epoch": rec_ep,
                        "time_hms": rec_dt.strftime("%H:%M:%S"),
                        "time_utc8": rec_dt.strftime("%m-%d %H:%M"),
                        "reader_tag": mask_reader_id(str(row["reader_id"] or "")),
                        "msg_type": str(row["msg_type"] or "text").strip().lower() or "text",
                        "message_text": message_text,
                        "excerpt": excerpt,
                        "reply_text": reply_text,
                        "reply_excerpt": reply_excerpt,
                        "filter_category": fcat,
                        "filter_reason": freason,
                        "batch_id": bid,
                        "batch_status": b_info["status"] if b_info is not None else "",
                        "batch_message_count": b_info["message_count"] if b_info is not None else 0,
                        "batch_generation": b_info["generation"] if b_info is not None else 1,
                        "batch_route_stage": b_info["route_stage"] if b_info is not None else "",
                        "run_id": t_info["run_id"] if t_info is not None else None,
                        "stage_path": t_info["stage_path"] if t_info is not None else "",
                        "decision_route": t_info["decision_route"] if t_info is not None else "",
                        "decision_preset_id": t_info["decision_preset_id"] if t_info is not None else "",
                        "decision_confidence": t_info["decision_confidence"] if t_info is not None else None,
                        "duration_ms": duration_ms,
                        "preset_id": t_info["preset_id"] if t_info is not None else "",
                        "source_url": t_info["source_url"] if t_info is not None else "",
                        "section_title": t_info["section_title"] if t_info is not None else "",
                        "learned_rule_id": t_info["learned_rule_id"] if t_info is not None else None,
                        "clarified_already": t_info["clarified_already"] if t_info is not None else False,
                        "staff_case_id": case_id if case_info is not None else None,
                        "case_kind": case_info["case_kind"] if case_info is not None else "",
                        "case_status": case_info["status"] if case_info is not None else "",
                        "case_summary": truncate_notification_text(case_info["summary"], limit=80)
                        if (include_content and case_info is not None and case_info["summary"])
                        else "",
                        "feedback_id": fb_id,
                        "outbound_status": out_info["status"],
                        "outbound_mode": out_info["delivery_mode"],
                    }
                )

            return {
                "snapshot_at_utc8": now_dt.strftime("%Y-%m-%d %H:%M:%S"),
                "latest_seq": latest_seq,
                "latest_run_id": latest_run_id,
                "has_more": has_more,
                "next_page_after_seq": int(event_rows[-1]["seq"]) if has_more else None,
                "active_batches": active_batches,
                **counts_7d,
                "items": items,
            }
