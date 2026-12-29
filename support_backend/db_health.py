"""Health operations for the SQLite support store."""

from __future__ import annotations

import json
from pathlib import Path
import sqlite3
import time
from typing import Any, Sequence
from .schema import SCHEMA_VERSION, ServiceHealthCheckSnapshot, utc_iso as _utc_iso
from .db_common import (
    DEFAULT_HEALTH_CHECK_RETENTION_SECONDS,
    VALID_HEALTH_STATUSES,
    VALID_PROBE_MODES,
    _RUNTIME_INFRA_STAGE_PATHS,
)


class ServiceHealth:
    # ------------------------------------------------------------------
    # Service / API health-check persistence & monitor snapshots
    # ------------------------------------------------------------------

    def record_cloud_heartbeat(self) -> None:
        """Persist a heartbeat using the relay's clock."""
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO schema_meta(key, value) VALUES ('cloud_heartbeat_epoch', ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                WHERE CAST(excluded.value AS REAL) > CAST(schema_meta.value AS REAL)
                """,
                (str(self._clock()),),
            )

    def cloud_activity_epochs(self) -> tuple[float, float]:
        """Return the latest heartbeat and retained cloud inbound times, or zero for either missing value."""
        with self._lock:
            heartbeat, inbound = self._conn.execute(
                """
                SELECT COALESCE((SELECT value FROM schema_meta WHERE key = 'cloud_heartbeat_epoch'), 0.0),
                       COALESCE((SELECT received_at_epoch FROM inbound_events
                                 WHERE transport = 'cloud' ORDER BY received_at_epoch DESC LIMIT 1), 0.0)
                """
            ).fetchone()
        return float(heartbeat), float(inbound)

    @staticmethod
    def _row_to_health_check(row: sqlite3.Row) -> ServiceHealthCheckSnapshot:
        raw_detail = row["detail_json"] if "detail_json" in row.keys() else "{}"
        detail: dict[str, Any] = {}
        if isinstance(raw_detail, str) and raw_detail.strip():
            try:
                parsed = json.loads(raw_detail)
                if isinstance(parsed, dict):
                    detail = parsed
            except ValueError:
                detail = {}
        raw_latency = row["latency_ms"]
        raw_http = row["http_status"]
        return ServiceHealthCheckSnapshot(
            check_id=int(row["check_id"]),
            service_key=str(row["service_key"]),
            probe_mode=str(row["probe_mode"]),
            status=str(row["status"]),
            latency_ms=int(raw_latency) if raw_latency is not None else None,
            http_status=int(raw_http) if raw_http is not None else None,
            error_code=str(row["error_code"] or ""),
            summary=str(row["summary"] or ""),
            detail=detail,
            checked_at_epoch=float(row["checked_at_epoch"]),
            checked_at_utc=str(row["checked_at_utc"]),
        )

    def record_service_health_checks(
        self,
        items: Sequence[dict[str, Any]],
    ) -> list[ServiceHealthCheckSnapshot]:
        """Persist a batch of health probe outcomes atomically."""
        if not items:
            return []
        saved: list[ServiceHealthCheckSnapshot] = []
        with self._lock:
            with self._conn:
                for item in items:
                    clean_key = str(item.get("service_key", "")).strip()
                    clean_status = str(item.get("status", "")).strip().lower()
                    clean_mode = str(item.get("probe_mode", "light")).strip().lower()
                    if not clean_key:
                        raise ValueError("service_key must be non-empty")
                    if clean_status not in VALID_HEALTH_STATUSES:
                        raise ValueError(f"unsupported health status: {clean_status!r}")
                    if clean_mode not in VALID_PROBE_MODES:
                        raise ValueError(f"unsupported probe mode: {clean_mode!r}")
                    raw_epoch = item.get("checked_at_epoch")
                    now_val = float(self._clock() if raw_epoch is None else raw_epoch)
                    now_utc = _utc_iso(now_val)
                    raw_lat = item.get("latency_ms")
                    safe_latency = max(0, int(raw_lat)) if raw_lat is not None else None
                    raw_http = item.get("http_status")
                    safe_http = int(raw_http) if raw_http is not None else None
                    clean_err = str(item.get("error_code", "") or "").strip()[:120]
                    clean_summary = str(item.get("summary", "") or "").strip()[:500]
                    detail_val = item.get("detail")
                    detail_dict = detail_val if isinstance(detail_val, dict) else {}
                    detail_json = json.dumps(detail_dict, ensure_ascii=False, separators=(",", ":"))
                    cur = self._conn.execute(
                        """
                        INSERT INTO service_health_checks (
                            service_key, probe_mode, status, latency_ms, http_status,
                            error_code, summary, detail_json, checked_at_epoch, checked_at_utc
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            clean_key,
                            clean_mode,
                            clean_status,
                            safe_latency,
                            safe_http,
                            clean_err,
                            clean_summary,
                            detail_json,
                            now_val,
                            now_utc,
                        ),
                    )
                    saved.append(
                        ServiceHealthCheckSnapshot(
                            check_id=int(cur.lastrowid),
                            service_key=clean_key,
                            probe_mode=clean_mode,
                            status=clean_status,
                            latency_ms=safe_latency,
                            http_status=safe_http,
                            error_code=clean_err,
                            summary=clean_summary,
                            detail=dict(detail_dict),
                            checked_at_epoch=now_val,
                            checked_at_utc=now_utc,
                        )
                    )
        return saved

    def purge_expired_health_checks(
        self,
        *,
        retention_seconds: float = DEFAULT_HEALTH_CHECK_RETENTION_SECONDS,
        now_epoch: float | None = None,
    ) -> int:
        """Delete health check records older than `retention_seconds`."""
        now_val = float(self._clock() if now_epoch is None else now_epoch)
        cutoff = now_val - max(60.0, float(retention_seconds))
        with self._lock:
            with self._conn:
                cur = self._conn.execute(
                    "DELETE FROM service_health_checks WHERE checked_at_epoch < ?",
                    (cutoff,),
                )
                return int(cur.rowcount or 0)

    def quick_health_check(self, *, deep: bool = False) -> dict[str, Any]:
        """Verify SQLite read/write access, file sizes, and optional PRAGMA quick_check."""
        started = time.monotonic()
        with self._lock:
            one = self._conn.execute("SELECT 1").fetchone()
            journal_mode = str(self._conn.execute("PRAGMA journal_mode").fetchone()[0])
            integrity = "skipped"
            if deep:
                check_row = self._conn.execute("PRAGMA quick_check(1)").fetchone()
                integrity = str(check_row[0]) if check_row is not None else "unknown"
            schema_ver_row = self._conn.execute(
                "SELECT value FROM schema_meta WHERE key = 'schema_version'"
            ).fetchone()
            schema_ver = str(schema_ver_row["value"]) if schema_ver_row is not None else str(SCHEMA_VERSION)
            self._conn.execute("SAVEPOINT monitor_write_probe")
            try:
                self._conn.execute("INSERT INTO main.schema_meta VALUES ('_monitor_write_probe', '')")
            finally:
                # SQLite may already roll back the transaction on a write error.
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK TO monitor_write_probe")
                    self._conn.execute("RELEASE monitor_write_probe")
        duration_ms = round((time.monotonic() - started) * 1000)
        db_bytes = self.db_path.stat().st_size if self.db_path.exists() else 0
        wal_path = Path(f"{self.db_path}-wal")
        wal_bytes = wal_path.stat().st_size if wal_path.exists() else 0
        ok = bool(one is not None and one[0] == 1 and (not deep or integrity.lower() == "ok"))
        return {
            "ok": ok,
            "latency_ms": duration_ms,
            "journal_mode": journal_mode,
            "integrity": integrity,
            "schema_version": schema_ver,
            "db_size_bytes": db_bytes,
            "wal_size_bytes": wal_bytes,
        }

    def dashboard_service_monitor_snapshot(
        self,
        service_keys: Sequence[str],
        *,
        history_limit: int = 36,
        window_seconds: float = 86400.0,
        recent_limit: int = 40,
        now_epoch: float | None = None,
    ) -> dict[str, Any]:
        """Aggregate per-service latest status, recent history strip, 24h uptime/latency, and live runtime errors."""
        now_val = float(self._clock() if now_epoch is None else now_epoch)
        cutoff = now_val - max(60.0, float(window_seconds))
        hist_lim = max(1, min(int(history_limit), 120))
        rec_lim = max(1, min(int(recent_limit), 200))

        latest_by_service: dict[str, dict[str, Any] | None] = {}
        history_by_service: dict[str, list[dict[str, Any]]] = {}
        stats_24h_by_service: dict[str, dict[str, Any]] = {}

        with self._lock:
            for key in service_keys:
                clean_key = str(key).strip()
                if not clean_key:
                    continue
                hist_rows = self._conn.execute(
                    """
                    SELECT * FROM service_health_checks
                    WHERE service_key = ?
                    ORDER BY checked_at_epoch DESC, check_id DESC
                    LIMIT ?
                    """,
                    (clean_key, hist_lim),
                ).fetchall()
                hist_items = [self._row_to_health_check(r).to_dict() for r in hist_rows]
                latest_by_service[clean_key] = hist_items[0] if hist_items else None
                hist_items.reverse()
                history_by_service[clean_key] = hist_items

                win_rows = self._conn.execute(
                    """
                    SELECT status, latency_ms FROM service_health_checks
                    WHERE service_key = ? AND checked_at_epoch >= ?
                    """,
                    (clean_key, cutoff),
                ).fetchall()
                counts = {"ok": 0, "degraded": 0, "down": 0, "unconfigured": 0}
                latencies: list[int] = []
                for wr in win_rows:
                    st = str(wr["status"])
                    if st in counts:
                        counts[st] += 1
                    lat = wr["latency_ms"]
                    if lat is not None and st != "unconfigured":
                        latencies.append(int(lat))
                active_total = counts["ok"] + counts["degraded"] + counts["down"]
                uptime_pct = (
                    round((counts["ok"] + counts["degraded"]) * 100.0 / active_total, 2)
                    if active_total > 0
                    else None
                )
                latencies.sort()
                n_lat = len(latencies)
                avg_lat = round(sum(latencies) / n_lat) if n_lat else None
                min_lat = latencies[0] if n_lat else None
                max_lat = latencies[-1] if n_lat else None
                if n_lat == 0:
                    p50_lat = None
                elif n_lat % 2 == 1:
                    p50_lat = latencies[n_lat // 2]
                else:
                    p50_lat = round((latencies[n_lat // 2 - 1] + latencies[n_lat // 2]) / 2)
                stats_24h_by_service[clean_key] = {
                    "total": len(win_rows),
                    "active_total": active_total,
                    "ok": counts["ok"],
                    "degraded": counts["degraded"],
                    "down": counts["down"],
                    "unconfigured": counts["unconfigured"],
                    "uptime_pct": uptime_pct,
                    "avg_latency_ms": avg_lat,
                    "min_latency_ms": min_lat,
                    "max_latency_ms": max_lat,
                    "p50_latency_ms": p50_lat,
                }

            recent_rows = self._conn.execute(
                """
                SELECT * FROM service_health_checks
                ORDER BY checked_at_epoch DESC, check_id DESC
                LIMIT ?
                """,
                (rec_lim,),
            ).fetchall()
            recent_checks = [self._row_to_health_check(r).to_dict() for r in recent_rows]

            incident_rows = self._conn.execute(
                """
                SELECT * FROM service_health_checks
                WHERE status IN ('down', 'degraded')
                ORDER BY checked_at_epoch DESC, check_id DESC
                LIMIT ?
                """,
                (rec_lim,),
            ).fetchall()
            recent_incidents = [self._row_to_health_check(r).to_dict() for r in incident_rows]

            outbound_anomalies = {
                row["status"]: int(row["cnt"])
                for row in self._conn.execute(
                    """
                    SELECT status, COUNT(*) AS cnt FROM outbound_replies
                    WHERE status IN ('failed', 'unknown') AND created_at_epoch BETWEEN ? AND ?
                    GROUP BY status
                    """,
                    (cutoff, now_val),
                )
            }
            outbound_failed_24h = outbound_anomalies.get("failed", 0)
            outbound_unknown_24h = outbound_anomalies.get("unknown", 0)
            placeholders = ",".join("?" for _ in _RUNTIME_INFRA_STAGE_PATHS)
            triage_err_row = self._conn.execute(
                f"""
                SELECT
                    COALESCE(SUM(CASE WHEN stage_path IN ({placeholders}) THEN 1 ELSE 0 END), 0) AS triage_infra,
                    COALESCE(
                        SUM(
                            CASE
                                WHEN decision_route IN ('error', 'timeout') OR decision_route LIKE 'error:%' THEN 1
                                ELSE 0
                            END
                        ),
                        0
                    ) AS decision_err,
                    COUNT(*) AS combined_err
                FROM triage_runs
                WHERE created_at_epoch >= ?
                  AND (
                      stage_path IN ({placeholders})
                      OR decision_route IN ('error', 'timeout')
                      OR decision_route LIKE 'error:%'
                  )
                """,
                (*_RUNTIME_INFRA_STAGE_PATHS, cutoff, *_RUNTIME_INFRA_STAGE_PATHS),
            ).fetchone()
            triage_infra_24h = int(triage_err_row["triage_infra"]) if triage_err_row is not None else 0
            decision_error_24h = int(triage_err_row["decision_err"]) if triage_err_row is not None else 0
            triage_combined_24h = int(triage_err_row["combined_err"]) if triage_err_row is not None else 0

        return {
            "generated_at_epoch": now_val,
            "generated_at_utc": _utc_iso(now_val),
            "window_seconds": float(window_seconds),
            "latest_by_service": latest_by_service,
            "history_by_service": history_by_service,
            "stats_24h_by_service": stats_24h_by_service,
            "recent_checks": recent_checks,
            "recent_incidents": recent_incidents,
            "runtime_errors_24h": {
                "outbound_failed_24h": outbound_failed_24h,
                "outbound_unknown_24h": outbound_unknown_24h,
                "triage_infra_fallback_24h": triage_infra_24h,
                "decision_errors_24h": decision_error_24h,
                "total_runtime_errors_24h": outbound_failed_24h + outbound_unknown_24h + triage_combined_24h,
            },
        }
