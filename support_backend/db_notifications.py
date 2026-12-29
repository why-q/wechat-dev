"""Notifications operations for the SQLite support store."""

from __future__ import annotations

import json
import sqlite3
from typing import Any
from .media import parse_link_metadata_json
from .notifications import (
    build_case_target_url,
    build_inbox_target_url,
    classify_inbound_notification,
    classify_notification_reason,
    truncate_notification_text,
)
from .db_common import _epoch_to_utc8


class DashboardNotifications:
    def get_open_case_counts(self, *, department: str | None = None) -> dict[str, int]:
        """Return lightweight counts of currently open manual-reply cases (zero PII)."""
        with self._lock:
            row = self._conn.execute(
                """
                SELECT
                    COUNT(*) AS open_total,
                    COALESCE(SUM(CASE WHEN case_kind = 'emergency' THEN 1 ELSE 0 END), 0) AS open_emergency
                FROM staff_cases
                WHERE status = 'open' AND (? IS NULL OR department = ?)
                """,
                (department, department),
            ).fetchone()
            total = int(row["open_total"]) if row is not None else 0
            emergency = int(row["open_emergency"]) if row is not None else 0
            return {
                "open_count": total,
                "emergency_count": emergency,
                "todo_count": max(0, total - emergency),
            }

    def get_librarian_case_queue_position(
        self, case_id: int, *, department: str | None = None, page_size: int = 50
    ) -> dict[str, int | str] | None:
        """Return an accessible case's queue and one-based page in queue order."""
        case_id = int(case_id)
        page_size = max(1, min(100, int(page_size)))
        with self._lock:
            row = self._conn.execute(
                """SELECT status, case_kind, created_at_epoch, updated_at_epoch FROM staff_cases
                   WHERE case_id = ? AND (? IS NULL OR department = ?)""",
                (case_id, department, department),
            ).fetchone()
            if row is None:
                return None

            if row["status"] in ("replied", "closed", "ignored"):
                updated = row["updated_at_epoch"]
                rank = self._conn.execute(
                    """SELECT COUNT(*) FROM staff_cases
                       WHERE status IN ('replied', 'closed', 'ignored') AND (? IS NULL OR department = ?)
                         AND (updated_at_epoch > ? OR (updated_at_epoch = ? AND case_id >= ?))""",
                    (department, department, updated, updated, case_id),
                ).fetchone()[0]
                return {"queue": "closed", "page": (rank - 1) // page_size + 1}
            if row["status"] != "open":
                return None

            split_emergency = department in (None, "circulation")
            is_emergency = row["case_kind"] == "emergency"
            queue = "emergency" if split_emergency and is_emergency else "cases"
            where_kind = (
                " AND case_kind = 'emergency'" if queue == "emergency"
                else " AND case_kind <> 'emergency'" if split_emergency
                else ""
            )
            rank = int(self._conn.execute(
                f"""SELECT COUNT(*) FROM staff_cases
                    WHERE status = 'open' AND (? IS NULL OR department = ?){where_kind}
                      AND (created_at_epoch < ? OR (created_at_epoch = ? AND case_id <= ?))""",
                (department, department, row["created_at_epoch"], row["created_at_epoch"], case_id),
            ).fetchone()[0])
            return {"queue": queue, "page": (rank - 1) // page_size + 1}

    def poll_department_notifications(
        self, department: str, *, after_id: int | None = None, limit: int = 20,
    ) -> dict[str, Any]:
        """Return only current department cases, including transfers since the cursor."""
        limit = max(1, min(50, int(limit)))
        with self._lock:
            now_dt = _epoch_to_utc8(float(self._clock()))
            counts = self._conn.execute(
                """SELECT COUNT(*) AS total,
                          COALESCE(SUM(case_kind = 'emergency'), 0) AS emergency
                   FROM staff_cases WHERE department = ? AND status = 'open'""",
                (department,),
            ).fetchone()
            latest = int(self._conn.execute(
                "SELECT COALESCE(MAX(item_id), 0) FROM staff_case_messages"
            ).fetchone()[0])
            rows = []
            if after_id is not None:
                rows = self._conn.execute(
                    """SELECT m.item_id, m.case_id, m.event_seq, m.content, m.sender_role,
                              m.created_at_epoch, m.created_at_utc, c.case_kind, c.summary, c.status
                       FROM staff_case_messages m JOIN staff_cases c ON c.case_id = m.case_id
                       WHERE m.item_id > ? AND c.department = ?
                         AND ((m.sender_role = 'reader' AND c.status = 'open')
                              OR (m.sender_role = 'transfer' AND m.content = ?))
                       ORDER BY m.item_id LIMIT ?""",
                    (max(0, int(after_id)), department, department, limit + 1),
                ).fetchall()
            has_more = len(rows) > limit
            items = []
            for row in rows[:limit]:
                transferred = row["sender_role"] == "transfer"
                case_id = int(row["case_id"])
                case_kind = str(row["case_kind"])
                reason_code, reason_label = ("transferred", "工单转入") if transferred else ("followup", "读者留言")
                reason_hint = ""
                if department == "circulation" and case_kind == "emergency" and row["status"] == "open":
                    reason_code, label, reason_hint = classify_notification_reason(case_kind=case_kind)
                    reason_label = f"{label} · {reason_label}"
                items.append({
                    "notification_id": int(row["item_id"]),
                    "case_id": case_id,
                    "event_seq": int(row["event_seq"]) if row["event_seq"] is not None else None,
                    "case_kind": case_kind,
                    "reason_code": reason_code,
                    "reason_label": reason_label,
                    "reason_hint": reason_hint,
                    "stage_path": "",
                    "summary": truncate_notification_text(str(row["summary"]), limit=80),
                    "message_preview": truncate_notification_text(str(row["summary"] if transferred else row["content"] or row["summary"]), limit=120),
                    "created_hm": _epoch_to_utc8(float(row["created_at_epoch"])).strftime("%H:%M"),
                    "created_at_utc": str(row["created_at_utc"]),
                    "target_url": build_case_target_url(case_id),
                })
            if has_more and items:
                latest = items[-1]["notification_id"]
            total = int(counts["total"])
            emergency = int(counts["emergency"])
            return {
                "latest_id": latest, "has_more": has_more, "open_count": total,
                "emergency_count": emergency, "todo_count": total - emergency,
                "server_time_utc8": now_dt.strftime("%H:%M:%S"), "items": items,
            }

    def poll_manual_reply_notifications(
        self,
        *,
        after_id: int | None = None,
        limit: int = 20,
        now_epoch: float | None = None,
    ) -> dict[str, Any]:
        """Return incremental manual-reply alert items (fallback/staff/emergency/followup) with zero PII.

        When `after_id` is None, initializes the client cursor (`latest_id`) and current open counts
        without returning historical items. When `after_id` is an integer, returns reader messages
        with `staff_case_messages.item_id > after_id` whose associated `staff_cases.status` is still
        `'open'`.
        """
        clamped_limit = max(1, min(50, int(limit)))
        with self._lock:
            now_val = float(self._clock() if now_epoch is None else now_epoch)
            now_dt = _epoch_to_utc8(now_val)
            counts_row = self._conn.execute(
                """
                SELECT
                    COUNT(*) AS open_total,
                    COALESCE(SUM(CASE WHEN case_kind = 'emergency' THEN 1 ELSE 0 END), 0) AS open_emergency
                FROM staff_cases
                WHERE status = 'open'
                """
            ).fetchone()
            open_count = int(counts_row["open_total"]) if counts_row is not None else 0
            emergency_count = int(counts_row["open_emergency"]) if counts_row is not None else 0
            todo_count = max(0, open_count - emergency_count)

            latest_row = self._conn.execute(
                """
                SELECT COALESCE(MAX(item_id), 0) AS latest_id
                FROM staff_case_messages
                WHERE sender_role = 'reader'
                """
            ).fetchone()
            latest_id = int(latest_row["latest_id"]) if latest_row is not None else 0

            items: list[dict[str, Any]] = []
            has_more = False
            if after_id is not None:
                cursor_val = max(0, int(after_id))
                rows = self._conn.execute(
                    """
                    SELECT
                        scm.item_id,
                        scm.case_id,
                        scm.batch_id,
                        scm.event_seq,
                        scm.content,
                        scm.created_at_epoch,
                        scm.created_at_utc,
                        sc.case_kind,
                        sc.summary,
                        (
                            SELECT COUNT(*)
                            FROM staff_case_messages prev
                            WHERE prev.case_id = scm.case_id
                              AND prev.sender_role = 'reader'
                              AND prev.item_id <= scm.item_id
                        ) AS reader_msg_index,
                        COALESCE(
                            (
                                SELECT tr.stage_path
                                FROM triage_runs tr
                                WHERE scm.batch_id IS NOT NULL AND tr.batch_id = scm.batch_id
                                ORDER BY tr.run_id DESC
                                LIMIT 1
                            ),
                            (
                                SELECT tr.stage_path
                                FROM triage_runs tr
                                WHERE tr.staff_case_id = scm.case_id
                                ORDER BY tr.run_id DESC
                                LIMIT 1
                            ),
                            ''
                        ) AS stage_path
                    FROM staff_case_messages scm
                    JOIN staff_cases sc ON sc.case_id = scm.case_id
                    WHERE scm.item_id > ?
                      AND scm.sender_role = 'reader'
                      AND sc.status = 'open'
                    ORDER BY scm.item_id ASC
                    LIMIT ?
                    """,
                    (cursor_val, clamped_limit + 1),
                ).fetchall()
                has_more = len(rows) > clamped_limit
                rows = rows[:clamped_limit]
                for row in rows:
                    case_id = int(row["case_id"])
                    case_kind = str(row["case_kind"] or "staff_todo")
                    stage_path = str(row["stage_path"] or "")
                    reader_msg_index = int(row["reader_msg_index"] or 1)
                    reason_code, reason_label, reason_hint = classify_notification_reason(
                        case_kind=case_kind,
                        stage_path=stage_path,
                        reader_msg_index=reader_msg_index,
                    )
                    created_dt = _epoch_to_utc8(float(row["created_at_epoch"]))
                    items.append(
                        {
                            "notification_id": int(row["item_id"]),
                            "case_id": case_id,
                            "event_seq": int(row["event_seq"]) if row["event_seq"] is not None else None,
                            "case_kind": case_kind,
                            "reason_code": reason_code,
                            "reason_label": reason_label,
                            "reason_hint": reason_hint,
                            "stage_path": stage_path,
                            "summary": truncate_notification_text(str(row["summary"] or ""), limit=80),
                            "message_preview": truncate_notification_text(
                                str(row["content"] or row["summary"] or ""),
                                limit=120,
                            ),
                            "created_hm": created_dt.strftime("%H:%M"),
                            "created_at_utc": str(row["created_at_utc"] or ""),
                            "target_url": build_case_target_url(case_id),
                        }
                    )
                if has_more and items:
                    latest_id = items[-1]["notification_id"]

        return {
            "latest_id": latest_id,
            "has_more": has_more,
            "open_count": open_count,
            "emergency_count": emergency_count,
            "todo_count": todo_count,
            "server_time_utc8": now_dt.strftime("%H:%M:%S"),
            "items": items,
        }

    def poll_inbound_message_notifications(
        self,
        *,
        department: str | None = None,
        after_seq: int | None = None,
        limit: int = 20,
        now_epoch: float | None = None,
    ) -> dict[str, Any]:
        """Return incremental reader inbound messages for Level-1 notifications with zero PII.

        Excludes WeChat non-message event pushes (e.g., menu VIEW) and masks `gray_enroll`
        passphrase content identically to the librarian inbox.
        """
        clamped_limit = max(1, min(50, int(limit)))
        with self._lock:
            now_val = float(self._clock() if now_epoch is None else now_epoch)
            base_clauses = [
                "ie.reader_id <> ''",
                "LOWER(ie.msg_type) <> 'event'",
                "ie.event = ''",
                "(ie.expires_at_epoch IS NULL OR ie.expires_at_epoch > ?)",
            ]
            base_params: list[Any] = [now_val]
            if self.retention_seconds > 0:
                base_clauses.append("ie.received_at_epoch >= ?")
                base_params.append(now_val - self.retention_seconds)
            if department is not None:
                base_clauses.append(
                    """COALESCE((SELECT c.department FROM staff_cases c
                       WHERE c.case_id = COALESCE(ie.staff_case_id,
                           (SELECT mb.staff_case_id FROM merge_batches mb WHERE mb.batch_id = ie.batch_id),
                           (SELECT m.case_id FROM staff_case_messages m WHERE m.event_seq = ie.seq ORDER BY m.item_id DESC LIMIT 1),
                           (SELECT sc.case_id FROM staff_cases sc WHERE sc.source_event_seq = ie.seq ORDER BY sc.case_id DESC LIMIT 1)
                       )), 'circulation') = ?"""
                )
                base_params.append(department)
            where_base = " AND ".join(base_clauses)

            latest_row = self._conn.execute(
                f"""
                SELECT ie.seq
                FROM inbound_events AS ie
                WHERE {where_base}
                ORDER BY ie.seq DESC
                LIMIT 1
                """,
                tuple(base_params),
            ).fetchone()
            latest_seq = int(latest_row["seq"]) if latest_row is not None else 0

            items: list[dict[str, Any]] = []
            has_more = False
            if after_seq is not None:
                cursor_val = max(0, int(after_seq))
                rows = self._conn.execute(
                    f"""
                    SELECT
                        ie.seq,
                        ie.msg_type,
                        ie.content,
                        ie.filter_category,
                        ie.filter_reason,
                        ie.link_meta_json,
                        ie.staff_case_id,
                        ie.received_at_epoch,
                        ie.received_at_utc
                    FROM inbound_events AS ie
                    WHERE ie.seq > ?
                      AND {where_base}
                    ORDER BY ie.seq ASC
                    LIMIT ?
                    """,
                    (cursor_val, *base_params, clamped_limit + 1),
                ).fetchall()
                has_more = len(rows) > clamped_limit
                rows = rows[:clamped_limit]
                for row in rows:
                    seq = int(row["seq"])
                    msg_type = str(row["msg_type"] or "text")
                    filter_category = str(row["filter_category"] or "")
                    filter_reason = str(row["filter_reason"] or "").strip()
                    staff_case_id = (
                        int(row["staff_case_id"]) if row["staff_case_id"] is not None else None
                    )
                    reason_code, reason_label, preview = classify_inbound_notification(
                        msg_type=msg_type,
                        filter_category=filter_category,
                        content=str(row["content"] or ""),
                        filter_reason=filter_reason,
                    )
                    mtype_lower = msg_type.strip().lower()
                    if filter_reason == "wechat_unsupported_placeholder":
                        preview = "表情包或微信暂不支持的消息"
                    elif mtype_lower == "link":
                        lmeta = parse_link_metadata_json(row["link_meta_json"])
                        ltitle = (lmeta.get("title") or "").strip() if lmeta else ""
                        preview = (
                            truncate_notification_text(f"[链接] {ltitle}", limit=120)
                            if ltitle
                            else "[链接消息]"
                        )
                    elif mtype_lower == "image":
                        preview = "[图片消息]"
                    received_dt = _epoch_to_utc8(float(row["received_at_epoch"]))
                    items.append(
                        {
                            "seq": seq,
                            "msg_type": msg_type,
                            "filter_category": filter_category,
                            "staff_case_id": staff_case_id,
                            "reason_code": reason_code,
                            "reason_label": reason_label,
                            "message_preview": preview,
                            "received_hm": received_dt.strftime("%H:%M"),
                            "received_at_utc": str(row["received_at_utc"] or ""),
                            "target_url": (
                                build_case_target_url(staff_case_id)
                                if staff_case_id is not None
                                else build_inbox_target_url(seq)
                            ),
                        }
                    )
                if has_more and items:
                    latest_seq = items[-1]["seq"]

        return {
            "latest_seq": latest_seq,
            "has_more": has_more,
            "items": items,
        }

    @staticmethod
    def _is_uncovered_down(status: Any, raw_detail: Any) -> bool:
        if str(status or "").strip().lower() != "down":
            return False
        if isinstance(raw_detail, str) and raw_detail.strip():
            try:
                parsed = json.loads(raw_detail)
                if isinstance(parsed, dict) and parsed.get("has_fallback"):
                    return False
            except ValueError:
                pass
        return True

    def poll_service_down_notifications(
        self,
        *,
        after_check_id: int | None = None,
        limit: int = 10,
    ) -> dict[str, Any]:
        """Return incremental service-down alerts (transitions into `down` without fallback).

        - Only `status = 'down'` emits alerts; `degraded` / `ok` / `unconfigured` never notify.
        - Checks with `detail.has_fallback == True` are skipped (fallback covers the outage).
        - Only an ongoing uncovered outage can notify, once at the start of its streak.
        """
        clamped_limit = max(1, min(20, int(limit)))
        service_names = {
            "wechat_api": "微信公众平台 API",
            "decision_api": "决策路由 API",
            "rag_llm_api": "RAG 问答模型 API",
            "rag_embedding_api": "RAG Embedding API",
            "cloud_hosting": "微信云托管转发服务",
            "sqlite_store": "SQLite 存储",
            "rag_index": "RAG 向量索引",
            "relay_pipeline": "消息合批与调度管道",
        }
        with self._lock:
            latest_row = self._conn.execute(
                "SELECT COALESCE(MAX(check_id), 0) AS latest_check_id FROM service_health_checks"
            ).fetchone()
            latest_check_id = int(latest_row["latest_check_id"]) if latest_row is not None else 0

            items: list[dict[str, Any]] = []
            has_more = False
            if after_check_id is not None:
                scan_cursor = max(0, int(after_check_id))
                batch_size = 500
                prev_uncovered_down: dict[str, bool] = {}
                active_alerts: dict[str, sqlite3.Row] = {}
                while scan_cursor < latest_check_id:
                    rows = self._conn.execute(
                        """
                        SELECT
                            check_id,
                            service_key,
                            status,
                            error_code,
                            summary,
                            detail_json,
                            checked_at_epoch,
                            checked_at_utc
                        FROM service_health_checks
                        WHERE check_id > ?
                          AND check_id <= ?
                        ORDER BY check_id ASC
                        LIMIT ?
                        """,
                        (scan_cursor, latest_check_id, batch_size),
                    ).fetchall()
                    if not rows:
                        break
                    for row in rows:
                        check_id = int(row["check_id"])
                        scan_cursor = check_id
                        service_key = str(row["service_key"] or "").strip()
                        is_uncovered_down = self._is_uncovered_down(row["status"], row["detail_json"])
                        if not is_uncovered_down:
                            prev_uncovered_down[service_key] = False
                            active_alerts.pop(service_key, None)
                            continue
                        if service_key not in prev_uncovered_down:
                            # Seed prior alertable state once per service_key to avoid per-row O(N^2) lookups.
                            prev_row = self._conn.execute(
                                """
                                SELECT status, detail_json
                                FROM service_health_checks
                                WHERE service_key = ? AND check_id < ?
                                ORDER BY check_id DESC
                                LIMIT 1
                                """,
                                (service_key, check_id),
                            ).fetchone()
                            prev_uncovered_down[service_key] = (
                                self._is_uncovered_down(prev_row["status"], prev_row["detail_json"])
                                if prev_row is not None
                                else False
                            )
                        if not prev_uncovered_down[service_key]:
                            active_alerts[service_key] = row
                            prev_uncovered_down[service_key] = True
                    if len(rows) < batch_size:
                        break

                # Paginate only after later checks have had a chance to cancel stale alerts.
                has_more = len(active_alerts) > clamped_limit
                for service_key, row in active_alerts.items():
                    if len(items) == clamped_limit:
                        break
                    checked_dt = _epoch_to_utc8(float(row["checked_at_epoch"]))
                    svc_name = service_names.get(service_key, service_key or "未知服务")
                    summary = truncate_notification_text(
                        str(row["summary"] or row["error_code"] or f"{svc_name} 不可用"),
                        limit=120,
                    )
                    items.append(
                        {
                            "check_id": int(row["check_id"]),
                            "service_key": service_key,
                            "service_name": svc_name,
                            "error_code": str(row["error_code"] or ""),
                            "summary": summary,
                            "checked_hm": checked_dt.strftime("%H:%M"),
                            "checked_at_utc": str(row["checked_at_utc"] or ""),
                            "target_url": "/dashboard/admin/monitor",
                        }
                    )
                if has_more:
                    latest_check_id = items[-1]["check_id"]

        return {
            "latest_check_id": latest_check_id,
            "has_more": has_more,
            "items": items,
        }
