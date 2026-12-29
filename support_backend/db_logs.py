"""Logs operations for the SQLite support store."""

from __future__ import annotations

import json
import math
import sqlite3
from typing import Any
from .schema import SystemLogSnapshot, utc_iso as _utc_iso
from .db_common import (
    DEFAULT_LOG_RETENTION_SECONDS,
    DEFAULT_LOG_DEBUG_RETENTION_SECONDS,
    DEFAULT_LOG_MAX_ROWS,
    DEFAULT_LOG_EXPORT_LIMIT,
    VALID_LOG_LEVELS,
    _sanitize_json_floats,
)


class SystemLogs:
    # --- Structured 4-level runtime system logs ---

    @staticmethod
    def _row_to_system_log(row: sqlite3.Row) -> SystemLogSnapshot:
        raw_detail = row["detail_json"] if "detail_json" in row.keys() else "{}"
        detail: dict[str, Any] = {}
        if isinstance(raw_detail, str) and raw_detail.strip():
            try:
                parsed = json.loads(raw_detail, parse_constant=lambda _: None)
                if isinstance(parsed, dict):
                    detail = parsed
            except ValueError:
                detail = {}
        return SystemLogSnapshot(
            log_id=int(row["log_id"]),
            level=str(row["level"]),
            component=str(row["component"]),
            event=str(row["event"]),
            flow_stage=str(row["flow_stage"] or ""),
            summary=str(row["summary"] or ""),
            detail=detail,
            seq=int(row["seq"]) if row["seq"] is not None else None,
            batch_id=int(row["batch_id"]) if row["batch_id"] is not None else None,
            case_id=int(row["case_id"]) if row["case_id"] is not None else None,
            reply_id=int(row["reply_id"]) if row["reply_id"] is not None else None,
            trace_id=str(row["trace_id"] or ""),
            duration_ms=int(row["duration_ms"]) if row["duration_ms"] is not None else None,
            created_at_epoch=float(row["created_at_epoch"]),
            created_at_utc=str(row["created_at_utc"]),
        )

    def record_system_log(
        self,
        *,
        level: str,
        component: str,
        event: str,
        summary: str,
        flow_stage: str = "",
        detail: dict[str, Any] | None = None,
        seq: int | None = None,
        batch_id: int | None = None,
        case_id: int | None = None,
        reply_id: int | None = None,
        trace_id: str = "",
        duration_ms: int | None = None,
        created_at_epoch: float | None = None,
    ) -> SystemLogSnapshot:
        """Persist one structured operational log record into SQLite WAL."""
        clean_level = str(level or "").strip().lower()
        if clean_level not in VALID_LOG_LEVELS:
            raise ValueError(f"unsupported log level: {clean_level!r}")
        clean_component = str(component or "system").strip().lower()[:32] or "system"
        clean_event = str(event or "runtime.event").strip()[:80] or "runtime.event"
        clean_flow = str(flow_stage or "").strip()[:120]
        clean_summary = str(summary or clean_event).strip()[:500]
        clean_trace = str(trace_id or "").strip()[:64]
        detail_dict = _sanitize_json_floats(detail) if isinstance(detail, dict) else {}
        detail_json = json.dumps(detail_dict, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        if len(detail_json.encode("utf-8")) > 4096:
            trimmed = {"_truncated": True, "preview": detail_json[:1800]}
            detail_dict = trimmed
            detail_json = json.dumps(trimmed, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        safe_seq = int(seq) if seq is not None else None
        safe_batch = int(batch_id) if batch_id is not None else None
        safe_case = int(case_id) if case_id is not None else None
        safe_reply = int(reply_id) if reply_id is not None else None
        safe_duration = (
            max(0, int(duration_ms))
            if duration_ms is not None
            and not isinstance(duration_ms, bool)
            and (not isinstance(duration_ms, float) or math.isfinite(duration_ms))
            else None
        )
        now_val = float(self._clock() if created_at_epoch is None else created_at_epoch)
        now_utc = _utc_iso(now_val)
        with self._lock:
            with self._conn:
                cur = self._conn.execute(
                    """
                    INSERT INTO system_logs (
                        level, component, event, flow_stage, summary, detail_json,
                        seq, batch_id, case_id, reply_id, trace_id, duration_ms,
                        created_at_epoch, created_at_utc
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        clean_level,
                        clean_component,
                        clean_event,
                        clean_flow,
                        clean_summary,
                        detail_json,
                        safe_seq,
                        safe_batch,
                        safe_case,
                        safe_reply,
                        clean_trace,
                        safe_duration,
                        now_val,
                        now_utc,
                    ),
                )
                log_id = int(cur.lastrowid)
        return SystemLogSnapshot(
            log_id=log_id,
            level=clean_level,
            component=clean_component,
            event=clean_event,
            flow_stage=clean_flow,
            summary=clean_summary,
            detail=dict(detail_dict),
            seq=safe_seq,
            batch_id=safe_batch,
            case_id=safe_case,
            reply_id=safe_reply,
            trace_id=clean_trace,
            duration_ms=safe_duration,
            created_at_epoch=now_val,
            created_at_utc=now_utc,
        )

    @staticmethod
    def _escape_like(term: str) -> str:
        return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")

    def _build_system_logs_filters(
        self,
        *,
        level: str = "",
        component: str = "",
        q: str = "",
        seq: int | None = None,
        batch_id: int | None = None,
        case_id: int | None = None,
        reply_id: int | None = None,
        trace_id: str = "",
        since_epoch: float | None = None,
        after_id: int | None = None,
        before_id: int | None = None,
    ) -> tuple[list[str], list[Any], list[str], list[Any]]:
        clean_level = str(level or "").strip().lower()
        if clean_level not in VALID_LOG_LEVELS:
            clean_level = ""
        clean_component = str(component or "").strip().lower()
        if clean_component == "all":
            clean_component = ""
        clean_q = str(q or "").strip()[:120]
        clean_trace = str(trace_id or "").strip()[:64]

        base_clauses: list[str] = []
        base_params: list[Any] = []
        if clean_component:
            base_clauses.append("component = ?")
            base_params.append(clean_component)
        if seq is not None:
            base_clauses.append("seq = ?")
            base_params.append(int(seq))
        if batch_id is not None:
            base_clauses.append("batch_id = ?")
            base_params.append(int(batch_id))
        if case_id is not None:
            base_clauses.append("case_id = ?")
            base_params.append(int(case_id))
        if reply_id is not None:
            base_clauses.append("reply_id = ?")
            base_params.append(int(reply_id))
        if clean_trace:
            base_clauses.append("trace_id = ?")
            base_params.append(clean_trace)
        if since_epoch is not None:
            base_clauses.append("created_at_epoch >= ?")
            base_params.append(float(since_epoch))
        if clean_q:
            like_pat = f"%{self._escape_like(clean_q)}%"
            base_clauses.append(
                "(summary LIKE ? ESCAPE '\\' OR event LIKE ? ESCAPE '\\' "
                "OR flow_stage LIKE ? ESCAPE '\\' OR component LIKE ? ESCAPE '\\' "
                "OR trace_id LIKE ? ESCAPE '\\' OR detail_json LIKE ? ESCAPE '\\')"
            )
            base_params.extend([like_pat] * 6)

        item_clauses = list(base_clauses)
        item_params = list(base_params)
        if clean_level:
            item_clauses.append("level = ?")
            item_params.append(clean_level)
        if after_id is not None:
            item_clauses.append("log_id > ?")
            item_params.append(int(after_id))
        if before_id is not None:
            item_clauses.append("log_id < ?")
            item_params.append(int(before_id))
        return base_clauses, base_params, item_clauses, item_params

    def query_system_logs(
        self,
        *,
        level: str = "",
        component: str = "",
        q: str = "",
        seq: int | None = None,
        batch_id: int | None = None,
        case_id: int | None = None,
        reply_id: int | None = None,
        trace_id: str = "",
        since_epoch: float | None = None,
        after_id: int | None = None,
        before_id: int | None = None,
        limit: int = 50,
        offset: int = 0,
        order: str = "desc",
        now_epoch: float | None = None,
    ) -> dict[str, Any]:
        """Query persisted system logs with level/component/search/trace filters and level counts."""
        clamped_limit = max(1, min(int(limit), 200))
        clamped_offset = max(0, int(offset))
        sort_dir = "ASC" if str(order or "").strip().lower() == "asc" else "DESC"
        now_val = float(self._clock() if now_epoch is None else now_epoch)
        cutoff_24h = now_val - 24 * 3600.0

        base_clauses, base_params, item_clauses, item_params = self._build_system_logs_filters(
            level=level,
            component=component,
            q=q,
            seq=seq,
            batch_id=batch_id,
            case_id=case_id,
            reply_id=reply_id,
            trace_id=trace_id,
            since_epoch=since_epoch,
            after_id=after_id,
            before_id=before_id,
        )

        base_where = f"WHERE {' AND '.join(base_clauses)}" if base_clauses else ""
        item_where = f"WHERE {' AND '.join(item_clauses)}" if item_clauses else ""

        with self._lock:
            latest_row = self._conn.execute(
                "SELECT COALESCE(MAX(log_id), 0) AS max_id FROM system_logs"
            ).fetchone()
            latest_log_id = int(latest_row["max_id"]) if latest_row is not None else 0

            counts_by_level = {"debug": 0, "info": 0, "warning": 0, "error": 0}
            for row in self._conn.execute(
                f"SELECT level, COUNT(*) AS cnt FROM system_logs {base_where} GROUP BY level",
                base_params,
            ).fetchall():
                lv = str(row["level"])
                if lv in counts_by_level:
                    counts_by_level[lv] = int(row["cnt"] or 0)
            counts_by_level["all"] = sum(
                counts_by_level[k] for k in ("debug", "info", "warning", "error")
            )

            counts_24h = {"debug": 0, "info": 0, "warning": 0, "error": 0}
            for row in self._conn.execute(
                """
                SELECT level, COUNT(*) AS cnt
                FROM system_logs
                WHERE created_at_epoch >= ?
                GROUP BY level
                """,
                (cutoff_24h,),
            ).fetchall():
                lv = str(row["level"])
                if lv in counts_24h:
                    counts_24h[lv] = int(row["cnt"] or 0)
            counts_24h["all"] = sum(
                counts_24h[k] for k in ("debug", "info", "warning", "error")
            )

            comp_rows = self._conn.execute(
                """
                SELECT component, COUNT(*) AS cnt
                FROM system_logs
                GROUP BY component
                ORDER BY cnt DESC, component ASC
                """
            ).fetchall()
            component_counts = {str(r["component"]): int(r["cnt"] or 0) for r in comp_rows}

            total_row = self._conn.execute(
                f"SELECT COUNT(*) AS cnt FROM system_logs {item_where}",
                item_params,
            ).fetchone()
            total = int(total_row["cnt"] or 0) if total_row is not None else 0

            rows = self._conn.execute(
                f"""
                SELECT
                    log_id, level, component, event, flow_stage, summary, detail_json,
                    seq, batch_id, case_id, reply_id, trace_id, duration_ms,
                    created_at_epoch, created_at_utc
                FROM system_logs
                {item_where}
                ORDER BY log_id {sort_dir}
                LIMIT ? OFFSET ?
                """,
                [*item_params, clamped_limit, clamped_offset],
            ).fetchall()

        items = [self._row_to_system_log(row) for row in rows]
        return {
            "items": items,
            "total": total,
            "counts_by_level": counts_by_level,
            "counts_24h": counts_24h,
            "component_counts": component_counts,
            "latest_log_id": latest_log_id,
            "has_more": (clamped_offset + len(items)) < total,
        }

    def export_system_logs(
        self,
        *,
        level: str = "",
        component: str = "",
        q: str = "",
        seq: int | None = None,
        batch_id: int | None = None,
        case_id: int | None = None,
        reply_id: int | None = None,
        trace_id: str = "",
        since_epoch: float | None = None,
        order: str = "desc",
        limit: int = DEFAULT_LOG_EXPORT_LIMIT,
    ) -> tuple[list[SystemLogSnapshot], bool]:
        """Fetch bounded matching system logs for download export; returns `(items, truncated)`."""
        clamped_limit = max(1, min(int(limit), DEFAULT_LOG_EXPORT_LIMIT))
        sort_dir = "ASC" if str(order or "").strip().lower() == "asc" else "DESC"
        _, _, item_clauses, item_params = self._build_system_logs_filters(
            level=level,
            component=component,
            q=q,
            seq=seq,
            batch_id=batch_id,
            case_id=case_id,
            reply_id=reply_id,
            trace_id=trace_id,
            since_epoch=since_epoch,
        )
        item_where = f"WHERE {' AND '.join(item_clauses)}" if item_clauses else ""

        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT
                    log_id, level, component, event, flow_stage, summary, detail_json,
                    seq, batch_id, case_id, reply_id, trace_id, duration_ms,
                    created_at_epoch, created_at_utc
                FROM system_logs
                {item_where}
                ORDER BY log_id {sort_dir}
                LIMIT ?
                """,
                [*item_params, clamped_limit + 1],
            ).fetchall()

        truncated = len(rows) > clamped_limit
        items = [self._row_to_system_log(row) for row in rows[:clamped_limit]]
        return items, truncated

    def purge_expired_system_logs(
        self,
        *,
        retention_seconds: float = DEFAULT_LOG_RETENTION_SECONDS,
        debug_retention_seconds: float = DEFAULT_LOG_DEBUG_RETENTION_SECONDS,
        max_rows: int = DEFAULT_LOG_MAX_ROWS,
        now_epoch: float | None = None,
    ) -> int:
        """Delete expired system logs (shorter TTL for debug) and enforce bounded total row cap."""
        now_val = float(self._clock() if now_epoch is None else now_epoch)
        cutoff_all = now_val - max(60.0, float(retention_seconds))
        cutoff_debug = now_val - max(60.0, float(debug_retention_seconds))
        row_cap = max(100, int(max_rows))
        deleted = 0
        with self._lock:
            with self._conn:
                cur1 = self._conn.execute(
                    "DELETE FROM system_logs WHERE created_at_epoch < ?",
                    (cutoff_all,),
                )
                deleted += int(cur1.rowcount or 0)
                cur2 = self._conn.execute(
                    "DELETE FROM system_logs WHERE level = 'debug' AND created_at_epoch < ?",
                    (cutoff_debug,),
                )
                deleted += int(cur2.rowcount or 0)
                cnt_row = self._conn.execute("SELECT COUNT(*) AS cnt FROM system_logs").fetchone()
                current_cnt = int(cnt_row["cnt"] or 0) if cnt_row is not None else 0
                if current_cnt > row_cap:
                    overflow = current_cnt - row_cap
                    cur3 = self._conn.execute(
                        """
                        DELETE FROM system_logs
                        WHERE log_id IN (
                            SELECT log_id FROM system_logs
                            ORDER BY log_id ASC
                            LIMIT ?
                        )
                        """,
                        (overflow,),
                    )
                    deleted += int(cur3.rowcount or 0)
        return deleted

    def clear_system_logs(self, *, level: str | None = None) -> int:
        """Clear all system logs or logs matching a specific level (e.g. `debug`)."""
        clean_level = str(level or "").strip().lower()
        with self._lock:
            with self._conn:
                if clean_level:
                    if clean_level not in VALID_LOG_LEVELS:
                        raise ValueError(f"unsupported log level: {clean_level!r}")
                    cur = self._conn.execute(
                        "DELETE FROM system_logs WHERE level = ?",
                        (clean_level,),
                    )
                else:
                    cur = self._conn.execute("DELETE FROM system_logs")
                return int(cur.rowcount or 0)
