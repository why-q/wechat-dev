"""Librarian analytics operations for the SQLite support store."""

from __future__ import annotations

from datetime import timedelta
import sqlite3
from typing import Any
from .media import parse_link_metadata_json
from .db_common import _epoch_to_utc8, _parse_closed_epoch
from .db_inbox_sql import _IGNORE_VERSION_SQL


class LibrarianAnalytics:
    def dashboard_librarian_analytics(
        self,
        now_epoch: float | None = None,
        include_closed: bool = False,
        *,
        department: str | None = None,
        page_size: int = 50,
        cases_page: int = 1,
        emergency_page: int = 1,
        closed_page: int = 1,
    ) -> dict[str, Any]:
        """Return one scoped page of queue data and complete, consistently scoped analytics."""
        with self._lock:
            now_val = float(self._clock() if now_epoch is None else now_epoch)
            now_dt = _epoch_to_utc8(now_val)
            today_start_dt = now_dt.replace(hour=0, minute=0, second=0, microsecond=0)
            today_start_epoch = today_start_dt.timestamp()
            tomorrow_start_epoch = (today_start_dt + timedelta(days=1)).timestamp()
            page_size = max(1, min(100, int(page_size)))
            cases_page = max(1, int(cases_page))
            emergency_page = max(1, int(emergency_page))
            closed_page = max(1, int(closed_page))

            counts_row = self._conn.execute(
                """
                SELECT COUNT(*) AS total,
                       COALESCE(SUM(case_kind = 'emergency'), 0) AS emergency,
                       COALESCE(SUM(case_kind <> 'emergency'), 0) AS staff_todo,
                       COALESCE(SUM(case_kind <> 'emergency' AND created_at_epoch <= ?), 0) AS over_60m,
                       COALESCE(SUM(case_kind <> 'emergency' AND created_at_epoch > ?
                                    AND created_at_epoch <= ?), 0) AS m30_60,
                       COALESCE(SUM(case_kind <> 'emergency' AND created_at_epoch > ?), 0) AS under_30m
                FROM staff_cases
                WHERE status = 'open' AND (? IS NULL OR department = ?)
                """,
                (now_val - 3600, now_val - 3600, now_val - 1800, now_val - 1800, department, department),
            ).fetchone()
            open_counts = {
                "total": int(counts_row["total"]),
                "emergency": int(counts_row["emergency"]),
                "staff_todo": int(counts_row["staff_todo"]),
            }
            wait_buckets = {
                "emergency": open_counts["emergency"],
                "over_60m": int(counts_row["over_60m"]),
                "m30_60": int(counts_row["m30_60"]),
                "under_30m": int(counts_row["under_30m"]),
            }

            # Specialist desks keep a single unified queue; circulation and admins keep a separate emergency queue.
            split_emergency = department in (None, "circulation")
            if split_emergency:
                emergency_total = open_counts["emergency"]
                cases_total = open_counts["staff_todo"]
                emergency_page = min(emergency_page, max(1, (emergency_total + page_size - 1) // page_size))
                cases_page = min(cases_page, max(1, (cases_total + page_size - 1) // page_size))
                open_emerg_rows = self._conn.execute(
                    f"""
                    SELECT case_id, account_id, reader_id, case_kind, summary, latest_message, created_at_epoch,
                           department, campus, needs_campus, transfer_version, {_IGNORE_VERSION_SQL}
                    FROM staff_cases AS linked
                    WHERE status = 'open' AND case_kind = 'emergency' AND (? IS NULL OR department = ?)
                    ORDER BY created_at_epoch ASC, case_id ASC
                    LIMIT ? OFFSET ?
                    """,
                    (department, department, page_size, (emergency_page - 1) * page_size),
                ).fetchall()
                open_todo_rows = self._conn.execute(
                    """
                    SELECT case_id, account_id, reader_id, case_kind, summary, latest_message, created_at_epoch,
                           department, campus, needs_campus, transfer_version, NULL AS ignore_version
                    FROM staff_cases
                    WHERE status = 'open' AND case_kind <> 'emergency' AND (? IS NULL OR department = ?)
                    ORDER BY created_at_epoch ASC, case_id ASC
                    LIMIT ? OFFSET ?
                    """,
                    (department, department, page_size, (cases_page - 1) * page_size),
                ).fetchall()
            else:
                emergency_total = 0
                emergency_page = 1
                cases_total = open_counts["total"]
                cases_page = min(cases_page, max(1, (cases_total + page_size - 1) // page_size))
                open_emerg_rows = []
                open_todo_rows = self._conn.execute(
                    f"""
                    SELECT case_id, account_id, reader_id, case_kind, summary, latest_message, created_at_epoch,
                           department, campus, needs_campus, transfer_version, {_IGNORE_VERSION_SQL}
                    FROM staff_cases AS linked
                    WHERE status = 'open' AND (? IS NULL OR department = ?)
                    ORDER BY created_at_epoch ASC, case_id ASC
                    LIMIT ? OFFSET ?
                    """,
                    (department, department, page_size, (cases_page - 1) * page_size),
                ).fetchall()

            closed_total = 0
            closed_detail_rows = []
            if include_closed:
                closed_total = int(self._conn.execute(
                    """
                    SELECT COUNT(*) FROM staff_cases
                    WHERE status IN ('replied', 'closed', 'ignored') AND (? IS NULL OR department = ?)
                    """,
                    (department, department),
                ).fetchone()[0])
                closed_page = min(closed_page, max(1, (closed_total + page_size - 1) // page_size))
                closed_detail_rows = self._conn.execute(
                    f"""
                    SELECT case_id, account_id, reader_id, case_kind, status, summary, latest_message,
                           created_at_epoch, updated_at_epoch, closed_at_utc, resolution_note, closed_by,
                           department, campus, needs_campus, transfer_version, {_IGNORE_VERSION_SQL},
                           EXISTS (SELECT 1 FROM ({self._CONFIRMED_STAFF_TEXT_SQL}) AS reply
                                   WHERE reply.case_id = linked.case_id) AS has_confirmed_reply
                    FROM staff_cases AS linked
                    WHERE status IN ('replied', 'closed', 'ignored') AND (? IS NULL OR department = ?)
                    ORDER BY updated_at_epoch DESC, case_id DESC
                    LIMIT ? OFFSET ?
                    """,
                    (department, department, page_size, (closed_page - 1) * page_size),
                ).fetchall()

            else:
                closed_page = 1

            recent_closed_rows = self._conn.execute(
                """
                SELECT case_id, account_id, reader_id, case_kind, status, summary, latest_message,
                       created_at_epoch, updated_at_epoch, closed_at_utc, resolution_note, closed_by,
                       department, campus, needs_campus, transfer_version
                FROM staff_cases
                WHERE status = 'closed' AND (? IS NULL OR department = ?)
                ORDER BY updated_at_epoch DESC, case_id DESC
                LIMIT 20
                """,
                (department, department),
            ).fetchall()

            msg_case_ids = (
                [int(r["case_id"]) for r in open_emerg_rows]
                + [int(r["case_id"]) for r in open_todo_rows]
                + [int(r["case_id"]) for r in closed_detail_rows]
            )
            history_by_case: dict[int, int] = {}
            messages_by_case: dict[int, list[dict[str, Any]]] = {cid: [] for cid in msg_case_ids}
            transfers_by_case: dict[int, list[dict[str, Any]]] = {cid: [] for cid in msg_case_ids}
            if msg_case_ids:
                placeholders = ",".join("?" for _ in msg_case_ids)
                msg_rows = self._conn.execute(
                    f"""
                    SELECT m.case_id, m.sender_role, m.content, m.operator_username, m.created_at_epoch,
                           m.attachment_id, m.link_meta_json, e.seq AS history_seq
                    FROM staff_case_messages m
                    LEFT JOIN inbound_events e ON m.sender_role = 'reader'
                        AND e.seq = COALESCE(m.event_seq, (SELECT bm.event_seq FROM batch_messages bm
                            WHERE bm.batch_id = m.batch_id
                            ORDER BY bm.received_at_epoch DESC, bm.event_seq DESC LIMIT 1))
                        AND e.reader_id <> '' AND LOWER(e.msg_type) <> 'event' AND e.event = ''
                        AND (e.expires_at_epoch IS NULL OR e.expires_at_epoch > ?)
                        AND (? <= 0 OR e.received_at_epoch >= ?)
                    WHERE m.case_id IN ({placeholders}) AND m.sender_role <> 'transfer'
                    ORDER BY m.item_id ASC
                    """,
                    (now_val, self.retention_seconds, now_val - self.retention_seconds, *msg_case_ids),
                ).fetchall()
                operator_profiles = self._operator_identity_profiles_locked(
                    str(mrow["operator_username"] or "").strip() for mrow in msg_rows
                )
                for transfer in self._conn.execute(
                    f"""SELECT case_id, from_department, to_department, actor, reason, created_at_utc
                        FROM staff_case_transfers WHERE case_id IN ({placeholders}) ORDER BY transfer_id""",
                    msg_case_ids,
                ).fetchall():
                    transfers_by_case[int(transfer["case_id"])].append(dict(transfer))
                att_map = self._load_public_attachments_by_ids_locked(
                    int(mrow["attachment_id"])
                    for mrow in msg_rows
                    if mrow["attachment_id"] is not None
                )
                for mrow in msg_rows:
                    cid = int(mrow["case_id"])
                    if cid in messages_by_case:
                        if mrow["sender_role"] == "reader" and mrow["history_seq"] is not None:
                            history_by_case[cid] = int(mrow["history_seq"])
                        item_msg: dict[str, Any] = {
                            "sender_role": str(mrow["sender_role"]),
                            "content": str(mrow["content"]),
                            "created_hm": _epoch_to_utc8(float(mrow["created_at_epoch"])).strftime(
                                "%H:%M"
                            ),
                        }
                        op_user = str(mrow["operator_username"] or "").strip()
                        if op_user:
                            item_msg["operator_username"] = op_user
                            item_msg.update(operator_profiles.get(op_user, {}))
                        aid = mrow["attachment_id"]
                        if aid is not None and int(aid) in att_map:
                            item_msg["attachment"] = dict(att_map[int(aid)])
                        lmeta = parse_link_metadata_json(mrow["link_meta_json"])
                        if lmeta is not None:
                            item_msg["link_meta"] = lmeta
                        messages_by_case[cid].append(item_msg)

            quota_cache: dict[tuple[str, str], dict[str, Any]] = {}

            def _quota_for(acct: str, reader: str) -> dict[str, Any]:
                key = (acct, reader)
                if key not in quota_cache:
                    quota_cache[key] = self._reader_reply_quota_locked(
                        acct, reader, now_epoch=now_val
                    )
                return dict(quota_cache[key])

            previews = self._ignore_previews_locked({
                r["case_id"] for queue in (open_emerg_rows, open_todo_rows) for r in queue if r["ignore_version"]
            })

            def _build_open_case(row: sqlite3.Row) -> dict[str, Any]:
                cid = int(row["case_id"])
                created_epoch = float(row["created_at_epoch"])
                created_dt = _epoch_to_utc8(created_epoch)
                wait_minutes = max(0, int((now_val - created_epoch) // 60))
                return {
                    "case_id": cid,
                    "case_kind": str(row["case_kind"]),
                    "department": str(row["department"]),
                    "transfer_version": int(row["transfer_version"]),
                    "campus": row["campus"],
                    "needs_campus": bool(row["needs_campus"]),
                    "transfers": transfers_by_case.get(cid, []),
                    "summary": str(row["summary"]),
                    "latest_message": str(row["latest_message"]),
                    "created_at_utc8": created_dt.strftime("%Y-%m-%d %H:%M"),
                    "created_hm": created_dt.strftime("%H:%M"),
                    "wait_minutes": wait_minutes,
                    "ignore_version": row["ignore_version"],
                    "ignore_preview": previews.get(cid),
                    "history_seq": history_by_case.get(cid),
                    "messages": messages_by_case.get(cid, []),
                    "reply_quota": _quota_for(str(row["account_id"]), str(row["reader_id"])),
                }

            open_emergency = [_build_open_case(r) for r in open_emerg_rows]
            open_todo = [_build_open_case(r) for r in open_todo_rows]

            oldest_row = self._conn.execute(
                """
                SELECT case_id, summary, created_at_epoch
                FROM staff_cases
                WHERE status = 'open' AND (? IS NULL OR department = ?)
                ORDER BY created_at_epoch ASC, case_id ASC
                LIMIT 1
                """,
                (department, department),
            ).fetchone()
            if oldest_row is not None:
                oldest_epoch = float(oldest_row["created_at_epoch"])
                longest_wait = {
                    "minutes": max(0, int((now_val - oldest_epoch) // 60)),
                    "created_hm": _epoch_to_utc8(oldest_epoch).strftime("%H:%M"),
                    "summary": str(oldest_row["summary"]),
                }
            else:
                longest_wait = {"minutes": 0, "created_hm": "", "summary": ""}

            created_by_hour = [0] * 24
            closed_by_hour = [0] * 24
            created_today_rows = self._conn.execute(
                """
                SELECT created_at_epoch
                FROM staff_cases
                WHERE created_at_epoch >= ? AND created_at_epoch < ?
                  AND status <> 'ignored'
                  AND (? IS NULL OR department = ?)
                """,
                (today_start_epoch, tomorrow_start_epoch, department, department),
            ).fetchall()
            created_today_count = len(created_today_rows)
            for row in created_today_rows:
                created_by_hour[_epoch_to_utc8(float(row["created_at_epoch"])).hour] += 1

            closed_today_candidates = self._conn.execute(
                """
                SELECT case_id, created_at_epoch, updated_at_epoch, closed_at_utc
                FROM staff_cases
                WHERE status = 'closed' AND updated_at_epoch >= ? AND (? IS NULL OR department = ?)
                """,
                (today_start_epoch, department, department),
            ).fetchall()
            closed_today_samples: list[tuple[float, int, int]] = []
            for row in closed_today_candidates:
                closed_epoch = _parse_closed_epoch(row["closed_at_utc"], float(row["updated_at_epoch"]))
                if today_start_epoch <= closed_epoch < tomorrow_start_epoch:
                    closed_dt = _epoch_to_utc8(closed_epoch)
                    closed_by_hour[closed_dt.hour] += 1
                    duration_min = max(
                        0, int(round((closed_epoch - float(row["created_at_epoch"])) / 60.0))
                    )
                    closed_today_samples.append((closed_epoch, int(row["case_id"]), duration_min))

            closed_today_count = len(closed_today_samples)
            today_stats = {
                "created": created_today_count,
                "closed": closed_today_count,
                "close_rate_pct": (
                    round(closed_today_count / created_today_count * 100.0, 1)
                    if created_today_count > 0
                    else None
                ),
            }

            if closed_today_samples:
                sample_scope = "today"
                closed_today_samples.sort(key=lambda item: (item[0], item[1]))
                sample_durations = [item[2] for item in closed_today_samples]
            else:
                sample_scope = "recent"
                recent_20: list[tuple[float, int, int]] = []
                for row in recent_closed_rows[:20]:
                    closed_epoch = _parse_closed_epoch(
                        row["closed_at_utc"], float(row["updated_at_epoch"])
                    )
                    duration_min = max(
                        0, int(round((closed_epoch - float(row["created_at_epoch"])) / 60.0))
                    )
                    recent_20.append((closed_epoch, int(row["case_id"]), duration_min))
                recent_20.sort(key=lambda item: (item[0], item[1]))
                sample_durations = [item[2] for item in recent_20]

            response_stats = {
                "avg_minutes": (
                    round(sum(sample_durations) / len(sample_durations), 1)
                    if sample_durations
                    else None
                ),
                "recent_durations": sample_durations[-6:],
                "sample_count": len(sample_durations),
                "scope": sample_scope,
            }

            le_10m = sum(1 for d in sample_durations if d <= 10)
            m10_20 = sum(1 for d in sample_durations if 10 < d <= 20)
            m20_30 = sum(1 for d in sample_durations if 20 < d <= 30)
            gt_30m = sum(1 for d in sample_durations if d > 30)
            latency_total = len(sample_durations)
            latency_buckets = {
                "le_10m": le_10m,
                "m10_20": m10_20,
                "m20_30": m20_30,
                "gt_30m": gt_30m,
                "total": latency_total,
                "within_30m_pct": (
                    round((le_10m + m10_20 + m20_30) / latency_total * 100.0, 1)
                    if latency_total > 0
                    else None
                ),
                "scope": sample_scope,
            }

            active_hours = [
                h for h in range(24) if created_by_hour[h] > 0 or closed_by_hour[h] > 0
            ]
            start_h = min(9, min(active_hours)) if active_hours else 9
            end_h = max(16, now_dt.hour, max(active_hours)) if active_hours else max(16, now_dt.hour)
            start_h = max(0, min(23, start_h))
            end_h = max(start_h, min(23, end_h))
            hourly_pace_today = [
                {
                    "hour": h,
                    "label": f"{h:02d}:00",
                    "created": created_by_hour[h],
                    "closed": closed_by_hour[h],
                }
                for h in range(start_h, end_h + 1)
            ]
            hourly_range_label = f"{start_h:02d}–{end_h:02d}h"

            recent_closed = []
            for row in recent_closed_rows[:15]:
                closed_epoch = _parse_closed_epoch(row["closed_at_utc"], float(row["updated_at_epoch"]))
                closed_dt = _epoch_to_utc8(closed_epoch)
                duration_min = max(
                    0, int(round((closed_epoch - float(row["created_at_epoch"])) / 60.0))
                )
                recent_closed.append(
                    {
                        "case_id": int(row["case_id"]),
                        "case_kind": str(row["case_kind"]),
                        "summary": str(row["summary"]),
                        "closed_at_utc8": closed_dt.strftime("%Y-%m-%d %H:%M"),
                        "closed_hm": closed_dt.strftime("%H:%M"),
                        "resolution_note": str(row["resolution_note"]),
                        "duration_minutes": duration_min,
                    }
                )

            closed_cases: list[dict[str, Any]] = []
            for row in closed_detail_rows:
                cid = int(row["case_id"])
                created_epoch = float(row["created_at_epoch"])
                created_dt = _epoch_to_utc8(created_epoch)
                row_status = str(row["status"] or "closed")
                closed_epoch = _parse_closed_epoch(row["closed_at_utc"], float(row["updated_at_epoch"]))
                closed_dt = _epoch_to_utc8(closed_epoch)
                closed_cases.append(
                    {
                        "case_id": cid,
                        "history_seq": history_by_case.get(cid),
                        "case_kind": str(row["case_kind"]),
                        "department": str(row["department"]),
                        "transfer_version": int(row["transfer_version"]),
                        "campus": row["campus"],
                        "needs_campus": bool(row["needs_campus"]),
                        "transfers": transfers_by_case.get(cid, []),
                        "status": row_status,
                        "has_confirmed_reply": bool(row["has_confirmed_reply"]),
                        "ignore_version": row["ignore_version"],
                        "summary": str(row["summary"]),
                        "latest_message": str(row["latest_message"]),
                        "created_at_utc8": created_dt.strftime("%Y-%m-%d %H:%M"),
                        "created_hm": created_dt.strftime("%H:%M"),
                        "closed_at_utc8": closed_dt.strftime("%Y-%m-%d %H:%M"),
                        "closed_hm": closed_dt.strftime("%H:%M"),
                        "closed_by": str(row["closed_by"] or ""),
                        "resolution_note": str(row["resolution_note"]),
                        "messages": messages_by_case.get(cid, []),
                        "reply_quota": _quota_for(str(row["account_id"]), str(row["reader_id"])),
                    }
                )

            feedback_total = int(self._conn.execute("SELECT COUNT(*) FROM feedback_records").fetchone()[0])
            feedback_rows = self._conn.execute(
                """SELECT feedback_id, created_at_epoch, content, status,
                          CASE WHEN ? THEN staff_note ELSE '' END AS staff_note
                   FROM feedback_records ORDER BY feedback_id DESC LIMIT 20""",
                (department in (None, "circulation"),),
            ).fetchall()
            recent_feedbacks = [
                {
                    "feedback_id": int(row["feedback_id"]),
                    "created_at_utc8": _epoch_to_utc8(float(row["created_at_epoch"])).strftime(
                        "%Y-%m-%d %H:%M"
                    ),
                    "content": str(row["content"]),
                    "status": str(row["status"]),
                    "staff_note": str(row["staff_note"]),
                }
                for row in feedback_rows
            ]

            return {
                "snapshot_at_utc8": now_dt.strftime("%Y-%m-%d %H:%M"),
                "open_emergency": open_emergency,
                "open_todo": open_todo,
                "closed_cases": closed_cases,
                "open_counts": open_counts,
                "open_queue_total": cases_total,
                "emergency_queue_total": emergency_total,
                "closed_total": closed_total,
                "cases_page": cases_page,
                "emergency_page": emergency_page,
                "closed_page": closed_page,
                "wait_buckets": wait_buckets,
                "longest_wait": longest_wait,
                "today_stats": today_stats,
                "response_stats": response_stats,
                "latency_buckets": latency_buckets,
                "hourly_pace_today": hourly_pace_today,
                "hourly_range_label": hourly_range_label,
                "recent_closed": recent_closed,
                "recent_feedbacks": recent_feedbacks,
                "feedback_total": feedback_total,
            }
