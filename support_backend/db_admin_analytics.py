"""Admin analytics operations for the SQLite support store."""

from __future__ import annotations

from datetime import timedelta
import sqlite3
from typing import Any
from .schema import SCHEMA_VERSION
from .db_common import (
    _WEEKDAY_ZH,
    _ROUTING_TIER1_PRESET,
    _ROUTING_TIER2_RAG,
    _ROUTING_CLARIFY,
    _ROUTING_STAFF_FALLBACK,
    _AUTO_REPLY_CASE_TRIGGER_KINDS,
    _FLOW_STAGE_PREFERRED_TRIGGER_KINDS,
    _epoch_to_utc8,
)


class AdminAnalytics:
    def overview_metrics(self) -> dict[str, Any]:
        """Return aggregate operational counts without exposing raw messages or OpenIDs."""
        with self._lock:
            cat_rows = self._conn.execute(
                "SELECT filter_category, COUNT(*) AS cnt FROM inbound_events GROUP BY filter_category"
            ).fetchall()
            categories = {str(r["filter_category"]): int(r["cnt"]) for r in cat_rows}
            open_batches = int(
                self._conn.execute("SELECT COUNT(*) FROM merge_batches WHERE status = 'open'").fetchone()[0]
            )
            processing_batches = int(
                self._conn.execute("SELECT COUNT(*) FROM merge_batches WHERE status = 'processing'").fetchone()[0]
            )
            queued_batches = int(
                self._conn.execute("SELECT COUNT(*) FROM merge_batches WHERE status = 'queued'").fetchone()[0]
            )
            flushed_batches = int(
                self._conn.execute("SELECT COUNT(*) FROM merge_batches WHERE status = 'flushed'").fetchone()[0]
            )
            preempted_total = int(
                self._conn.execute("SELECT COALESCE(SUM(preempt_count), 0) FROM merge_batches").fetchone()[0]
            )
            multi_message_batches = int(
                self._conn.execute("SELECT COUNT(*) FROM merge_batches WHERE message_count > 1").fetchone()[0]
            )
            open_cases = int(
                self._conn.execute("SELECT COUNT(*) FROM staff_cases WHERE status = 'open'").fetchone()[0]
            )
            feedback_total = int(
                self._conn.execute("SELECT COUNT(*) FROM feedback_records").fetchone()[0]
            )
            reply_rows = self._conn.execute(
                "SELECT status, COUNT(*) AS cnt FROM outbound_replies GROUP BY status"
            ).fetchall()
            reply_statuses = {str(r["status"]): int(r["cnt"]) for r in reply_rows}
            triage_rows = self._conn.execute(
                """SELECT tr.stage_path, COUNT(*) AS cnt FROM triage_runs AS tr
                   JOIN merge_batches AS mb ON mb.batch_id = tr.batch_id AND mb.generation = tr.generation
                   GROUP BY tr.stage_path"""
            ).fetchall()
            triage_stages = {str(r["stage_path"]): int(r["cnt"]) for r in triage_rows}
            dynamic_allowlist_count = int(
                self._conn.execute("SELECT COUNT(*) FROM auto_reply_allowlist").fetchone()[0]
            )
            return {
                "schema_version": SCHEMA_VERSION,
                "merge_enabled": self.merge_enabled,
                "max_preempts": self.max_preempts,
                "quiet_seconds": self.quiet_seconds,
                "max_wait_seconds": self.max_wait_seconds,
                "inbound_categories": categories,
                "open_batches": open_batches,
                "processing_batches": processing_batches,
                "queued_batches": queued_batches,
                "flushed_batches": flushed_batches,
                "preempted_total": preempted_total,
                "multi_message_batches": multi_message_batches,
                "open_staff_cases": open_cases,
                "dynamic_allowlist_count": dynamic_allowlist_count,
                "feedback_count": feedback_total,
                "triage_stages": triage_stages,
                "outbound_replies": reply_statuses,
            }

    def _audit_reply_text(self, row: sqlite3.Row, feedback_id: int | None) -> str:
        text = str(row["reply_preview"] or "")
        # Older runs kept only the first 160 characters. Never guess between different replies.
        if len(text) != 160:
            return text
        kinds = _FLOW_STAGE_PREFERRED_TRIGGER_KINDS.get(row["stage_path"])
        if not kinds:
            return text
        if kinds == ("feedback",):
            ref_id = feedback_id
        elif kinds[0] in _AUTO_REPLY_CASE_TRIGGER_KINDS:
            ref_id = row["staff_case_id"]
        else:
            ref_id = row["batch_id"]
        if ref_id is None:
            return text
        matches = self._conn.execute(
            f"""
            SELECT DISTINCT content FROM outbound_replies
            WHERE trigger_kind IN ({','.join('?' for _ in kinds)}) AND trigger_ref_id = ?
              AND account_id = ? AND reader_id = ? AND created_at_epoch >= ?
              AND msg_type = 'text' AND substr(content, 1, 160) = ?
            LIMIT 2
            """,
            (*kinds, ref_id, row["account_id"], row["reader_id"], row["created_at_epoch"], text),
        ).fetchall()
        return matches[0]["content"] if len(matches) == 1 else text

    def dashboard_admin_analytics(
        self, *, now_epoch: float | None = None, include_triage_content: bool = False
    ) -> dict[str, Any]:
        """Return UTC+8 operational analytics for the admin dashboard without exposing reader content or OpenIDs."""
        with self._lock:
            now_val = float(self._clock() if now_epoch is None else now_epoch)
            now_dt = _epoch_to_utc8(now_val)
            today_start_dt = now_dt.replace(hour=0, minute=0, second=0, microsecond=0)
            today_start_epoch = today_start_dt.timestamp()
            tomorrow_start_epoch = (today_start_dt + timedelta(days=1)).timestamp()

            day_dts = [today_start_dt - timedelta(days=offset) for offset in range(6, -1, -1)]
            day0_dt = day_dts[0]
            day0_epoch = day0_dt.timestamp()
            prior_7d_start_dt = day0_dt - timedelta(days=7)
            day_keys = [dt.strftime("%Y-%m-%d") for dt in day_dts]
            prior_start_day = prior_7d_start_dt.strftime("%Y-%m-%d")
            prior_end_day = (day0_dt - timedelta(days=1)).strftime("%Y-%m-%d")

            day_counts: dict[str, int] = {dk: 0 for dk in day_keys}
            hour_counts: dict[int, int] = {}
            filter_counts: dict[str, int] = {
                "question": 0,
                "feedback": 0,
                "greeting": 0,
                "invalid": 0,
                "unsupported": 0,
                "emergency": 0,
                "human_request": 0,
                "gray_enroll": 0,
            }
            total_non_gray = 0
            menu_events_7d = 0
            menu_events_today = 0
            consultation_batches_7d: set[int] = set()
            consultation_batches_today: set[int] = set()
            single_consultations_7d = 0
            single_consultations_today = 0
            consultation_start_epoch = (
                max(day0_epoch, now_val - self.retention_seconds) if self.retention_seconds > 0 else day0_epoch
            )

            for row in self._conn.execute(
                """
                SELECT ie.received_at_epoch, ie.filter_category, ie.msg_type, ie.event,
                       ie.reader_id <> '' AS has_reader, ie.expires_at_epoch, mb.batch_id
                FROM inbound_events AS ie
                LEFT JOIN merge_batches AS mb ON mb.batch_id = ie.batch_id
                    AND mb.account_id = ie.account_id AND mb.reader_id = ie.reader_id
                WHERE ie.received_at_epoch >= ? AND ie.received_at_epoch < ?
                """,
                (day0_epoch, tomorrow_start_epoch),
            ):
                rec_epoch = float(row["received_at_epoch"])
                msg_type = str(row["msg_type"] or "").strip().lower()
                event_name = str(row["event"] or "").strip()
                is_today = today_start_epoch <= rec_epoch < tomorrow_start_epoch
                if msg_type == "event" or event_name:
                    menu_events_7d += 1
                    if is_today:
                        menu_events_today += 1
                    continue
                # Unlike historical raw totals, group counts use only retained inbox messages.
                if (
                    row["has_reader"] and rec_epoch >= consultation_start_epoch
                    and (row["expires_at_epoch"] is None or row["expires_at_epoch"] > now_val)
                ):
                    batch_id = row["batch_id"]
                    if batch_id is None:
                        single_consultations_7d += 1
                        if is_today:
                            single_consultations_today += 1
                    else:
                        consultation_batches_7d.add(batch_id)
                        if is_today:
                            consultation_batches_today.add(batch_id)
                rec_dt = _epoch_to_utc8(rec_epoch)
                day_key = rec_dt.strftime("%Y-%m-%d")
                if day_key in day_counts:
                    day_counts[day_key] += 1
                if is_today:
                    hour_counts[rec_dt.hour] = hour_counts.get(rec_dt.hour, 0) + 1
                cat = str(row["filter_category"])
                if cat in filter_counts:
                    filter_counts[cat] += 1
                if cat != "gray_enroll":
                    total_non_gray += 1

            stats_by_day: dict[str, int] = {
                str(srow["day_utc8"]): int(srow["total_count"])
                for srow in self._conn.execute(
                    "SELECT day_utc8, total_count FROM daily_inbound_stats"
                ).fetchall()
            }
            for dk in day_counts:
                if dk in stats_by_day:
                    day_counts[dk] = max(day_counts[dk], stats_by_day[dk])

            daily_inbound = [
                {
                    "date": dt.strftime("%Y-%m-%d"),
                    "label": f"{dt.day:02d}{_WEEKDAY_ZH[dt.weekday()]}",
                    "count": day_counts[dt.strftime("%Y-%m-%d")],
                }
                for dt in day_dts
            ]
            inbound_7d_total = sum(item["count"] for item in daily_inbound)
            inbound_7d_avg = round(inbound_7d_total / 7.0, 1)
            inbound_today_total = daily_inbound[-1]["count"]

            # Reconcile the two comparison windows without loading the entire message history.
            for row in self._conn.execute(
                """
                SELECT date(CAST(received_at_epoch AS INTEGER), 'unixepoch', '+8 hours') AS day, COUNT(*) AS cnt
                FROM inbound_events
                WHERE received_at_epoch >= ? AND received_at_epoch < ?
                  AND LOWER(msg_type) <> 'event' AND event = ''
                GROUP BY 1
                """,
                (prior_7d_start_dt.timestamp(), day0_epoch),
            ):
                stats_by_day[row["day"]] = max(stats_by_day.get(row["day"], 0), row["cnt"])
            stats_by_day.update(day_counts)
            inbound_all_total = sum(stats_by_day.values())
            prior_7d_total = sum(
                count for day, count in stats_by_day.items() if prior_start_day <= day <= prior_end_day
            )
            inbound_delta_pct = (
                round((inbound_7d_total - prior_7d_total) / prior_7d_total * 100.0, 1)
                if prior_7d_total > 0
                else None
            )

            active_hours = [h for h, cnt in hour_counts.items() if cnt > 0]
            cur_hour = now_dt.hour
            start_h = min(8, min(active_hours)) if active_hours else 8
            end_h = max(16, cur_hour, max(active_hours)) if active_hours else max(16, cur_hour)
            start_h = max(0, min(23, start_h))
            end_h = max(start_h, min(23, end_h))
            hourly_inbound_today = [
                {"hour": h, "label": f"{h:02d}", "count": hour_counts.get(h, 0)}
                for h in range(start_h, end_h + 1)
            ]
            hourly_range_label = f"{start_h:02d}–{end_h:02d}h"

            reply_statuses = {"sent", "shadow", "failed", "pending", "sending", "unknown", "cancelled"}
            replies_today = {"sent": 0, "shadow": 0, "failed": 0, "total": 0}
            for row in self._conn.execute(
                """
                SELECT status, COUNT(*) AS cnt
                FROM outbound_replies
                WHERE created_at_epoch >= ? AND created_at_epoch < ?
                GROUP BY status
                """,
                (today_start_epoch, tomorrow_start_epoch),
            ).fetchall():
                cnt = int(row["cnt"])
                status = str(row["status"])
                replies_today["total"] += cnt
                if status in reply_statuses:
                    replies_today[status] = cnt

            replies_all = {"sent": 0, "shadow": 0, "failed": 0, "total": 0}
            for row in self._conn.execute(
                "SELECT status, COUNT(*) AS cnt FROM outbound_replies GROUP BY status"
            ).fetchall():
                cnt = int(row["cnt"])
                status = str(row["status"])
                replies_all["total"] += cnt
                if status in reply_statuses:
                    replies_all[status] = cnt

            filter_7d = {**filter_counts, "total_non_gray": total_non_gray}

            routing_7d: dict[str, Any] = {
                "tier1_preset": 0,
                "tier2_rag": 0,
                "clarify": 0,
                "staff_fallback": 0,
                "other": 0,
            }
            # Campus follow-ups can attach to a case without creating a triage run.
            for row in self._conn.execute(
                """
                SELECT stage_path, COUNT(*) AS cnt
                FROM triage_runs AS tr
                JOIN merge_batches AS mb ON mb.batch_id = tr.batch_id AND mb.generation = tr.generation
                WHERE tr.created_at_epoch >= ? AND tr.created_at_epoch < ?
                GROUP BY stage_path
                UNION ALL
                SELECT 'campus_followup',
                       COUNT(DISTINCT scm.batch_id)
                       + COUNT(DISTINCT ie.seq) FILTER (WHERE scm.batch_id IS NULL)
                FROM staff_case_messages AS scm
                JOIN inbound_events AS ie ON ie.seq = scm.event_seq
                WHERE scm.created_at_epoch >= ? AND scm.created_at_epoch < ?
                  AND scm.sender_role = 'reader' AND ie.filter_reason = 'campus_followup'
                  AND NOT EXISTS (
                      SELECT 1 FROM triage_runs AS tr
                      WHERE tr.batch_id = scm.batch_id
                        AND tr.stage_path IN ('campus_followup', 'staff_case_appended')
                  )
                """,
                (day0_epoch, tomorrow_start_epoch, day0_epoch, tomorrow_start_epoch),
            ).fetchall():
                stage_path = str(row["stage_path"])
                cnt = int(row["cnt"])
                if stage_path in _ROUTING_TIER1_PRESET:
                    routing_7d["tier1_preset"] += cnt
                elif stage_path in _ROUTING_TIER2_RAG:
                    routing_7d["tier2_rag"] += cnt
                elif stage_path in _ROUTING_CLARIFY:
                    routing_7d["clarify"] += cnt
                elif stage_path == "decision_unknown_fallback":
                    routing_7d["auto_template"] = cnt
                elif stage_path in _ROUTING_STAFF_FALLBACK:
                    routing_7d["staff_fallback"] += cnt
                else:
                    routing_7d["other"] += cnt
            routing_total = sum(routing_7d.values())
            routing_7d["total"] = routing_total
            routing_7d["auto_rate_pct"] = (
                round((routing_total - routing_7d["staff_fallback"]) / routing_total * 100.0, 1)
                if routing_total > 0
                else None
            )

            batch_counts = {"open": 0, "processing": 0, "queued": 0, "flushed": 0}
            for row in self._conn.execute(
                "SELECT status, COUNT(*) AS cnt FROM merge_batches GROUP BY status"
            ).fetchall():
                status = str(row["status"])
                if status in batch_counts:
                    batch_counts[status] = int(row["cnt"])
            batches = {
                **batch_counts,
                "active_total": (
                    batch_counts["open"] + batch_counts["processing"] + batch_counts["queued"]
                ),
            }

            open_emergency_count = 0
            open_todo_count = 0
            for row in self._conn.execute(
                """
                SELECT case_kind, COUNT(*) AS cnt
                FROM staff_cases
                WHERE status = 'open'
                GROUP BY case_kind
                """
            ).fetchall():
                if str(row["case_kind"]) == "emergency":
                    open_emergency_count += int(row["cnt"])
                else:
                    open_todo_count += int(row["cnt"])
            open_cases = {
                "total": open_emergency_count + open_todo_count,
                "emergency": open_emergency_count,
                "staff_todo": open_todo_count,
            }

            alert_candidates: list[tuple[float, int, dict[str, str]]] = []
            for row in self._conn.execute(
                """
                SELECT reply_id, status, errcode, created_at_epoch, created_at_utc
                FROM outbound_replies
                WHERE status IN ('failed', 'unknown')
                ORDER BY created_at_epoch DESC, reply_id DESC
                LIMIT 5
                """
            ).fetchall():
                ep = float(row["created_at_epoch"])
                errcode = row["errcode"]
                err_suffix = f" ({int(errcode)})" if errcode else ""
                unconfirmed = row["status"] == "unknown"
                alert_candidates.append(
                    (
                        ep,
                        int(row["reply_id"]),
                        {
                            "time_hm": _epoch_to_utc8(ep).strftime("%H:%M"),
                            "time_iso": str(row["created_at_utc"]),
                            "kind": "reply_unknown" if unconfirmed else "reply_failed",
                            "badge": "发送结果未确认" if unconfirmed else "发信失败",
                            "severity": "ochre" if unconfirmed else "urgent",
                            "text": "请先核对微信端是否已发出" if unconfirmed else f"微信客服接口请求失败{err_suffix}",
                        },
                    )
                )
            for row in self._conn.execute(
                """
                SELECT sc.case_id, sc.created_at_epoch, sc.created_at_utc,
                       EXISTS (
                           SELECT 1 FROM outbound_replies AS o
                           WHERE o.trigger_kind = 'emergency' AND o.trigger_ref_id = sc.case_id
                             AND o.account_id = sc.account_id AND o.reader_id = sc.reader_id
                             AND o.status = 'sent'
                       ) AS contact_sent
                FROM staff_cases AS sc
                WHERE sc.case_kind = 'emergency'
                ORDER BY sc.created_at_epoch DESC, sc.case_id DESC
                LIMIT 5
                """
            ).fetchall():
                ep = float(row["created_at_epoch"])
                alert_candidates.append(
                    (
                        ep,
                        int(row["case_id"]),
                        {
                            "time_hm": _epoch_to_utc8(ep).strftime("%H:%M"),
                            "time_iso": str(row["created_at_utc"]),
                            "kind": "emergency",
                            "badge": "紧急事件",
                            "severity": "urgent",
                            "text": "收到紧急情况登记，已回复联系方式" if row["contact_sent"] else "收到紧急情况登记",
                        },
                    )
                )
            for row in self._conn.execute(
                """
                SELECT run_id, created_at_epoch, created_at_utc
                FROM triage_runs
                WHERE staff_case_id IS NOT NULL
                ORDER BY created_at_epoch DESC, run_id DESC
                LIMIT 5
                """
            ).fetchall():
                ep = float(row["created_at_epoch"])
                alert_candidates.append(
                    (
                        ep,
                        int(row["run_id"]),
                        {
                            "time_hm": _epoch_to_utc8(ep).strftime("%H:%M"),
                            "time_iso": str(row["created_at_utc"]),
                            "kind": "staff_fallback",
                            "badge": "馆员兜底",
                            "severity": "muted",
                            "text": "自动问答转人工待办处理",
                        },
                    )
                )
            alert_candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
            recent_alerts = [item[2] for item in alert_candidates[:5]]

            stage_meta: dict[str, tuple[str, str]] = {
                "exact_alias": ("Tier 1 精确别名", "good"),
                "learned_exact": ("自学习精确词", "good"),
                "learned_regex": ("自学习正则", "good"),
                "decision_preset": ("Tier 1 决策预设", "good"),
                "tier2_short": ("Tier 2 短答", "good"),
                "tier2_long": ("Tier 2 长答引文", "good"),
                "decision_clarify": ("Tier 1 澄清", "ochre"),
                "tier2_clarify": ("Tier 2 澄清", "ochre"),
                "decision_emergency": ("决策紧急上报", "urgent"),
                "tier2_emergency": ("检索紧急上报", "urgent"),
                "decision_staff": ("决策转人工", "ochre"),
                "tier2_staff": ("检索转人工", "ochre"),
                "staff_case_appended": ("追加已有待办", "muted"),
                "decision_case_followup": ("决策续接原工单", "ochre"),
                "decision_case_ack_close": ("决策致谢自动结案", "good"),
                "fallback_case_followup": ("降级续接原工单", "ochre"),
                "reopened_closed_case_followup": ("追问重开原工单", "ochre"),
                "clarify_limit_fallback": ("澄清上限兜底", "ochre"),
                "decision_feedback": ("决策意见反馈", "good"),
                "decision_greeting": ("智能问候", "good"),
                "decision_vague_complaint": ("模糊抱怨引导", "ochre"),
                "decision_unknown_fallback": ("超范围兜底", "ochre"),
                "tier2_fallback": ("检索无据兜底", "ochre"),
                "tier2_error_fallback": ("检索异常兜底", "urgent"),
                "tier2_unavailable_fallback": ("检索不可用", "urgent"),
            }
            triage_rows = self._conn.execute(
                """
                SELECT tr.run_id, tr.batch_id, tr.account_id, tr.reader_id, tr.clarified_already,
                       tr.stage_path, tr.decision_route, tr.decision_preset_id, tr.decision_confidence,
                       tr.decision_duration_ms, tr.preset_id, tr.source_url, tr.section_title, tr.reply_preview,
                       tr.staff_case_id, tr.created_at_epoch
                FROM triage_runs AS tr
                JOIN merge_batches AS mb ON mb.batch_id = tr.batch_id AND mb.generation = tr.generation
                ORDER BY tr.run_id DESC
                LIMIT 20
                """
            ).fetchall()

            triage_batch_ids = list({int(r["batch_id"]) for r in triage_rows if r["batch_id"] is not None})
            source_seq_by_batch: dict[int, int] = {}
            feedback_id_by_batch: dict[int, int] = {}
            if triage_batch_ids:
                b_placeholders = ",".join("?" for _ in triage_batch_ids)
                for brow in self._conn.execute(
                    f"""
                    SELECT bm.batch_id,
                           MIN(bm.event_seq) AS min_seq,
                           MAX(ie.feedback_id) AS max_fb_id
                    FROM batch_messages AS bm
                    LEFT JOIN inbound_events AS ie ON ie.seq = bm.event_seq
                    WHERE bm.batch_id IN ({b_placeholders})
                    GROUP BY bm.batch_id
                    """,
                    triage_batch_ids,
                ).fetchall():
                    bid_val = int(brow["batch_id"])
                    if brow["min_seq"] is not None:
                        source_seq_by_batch[bid_val] = int(brow["min_seq"])
                    if brow["max_fb_id"] is not None:
                        feedback_id_by_batch[bid_val] = int(brow["max_fb_id"])
                for ierow in self._conn.execute(
                    f"""
                    SELECT batch_id,
                           MIN(seq) AS min_seq,
                           MAX(feedback_id) AS max_fb_id
                    FROM inbound_events
                    WHERE batch_id IN ({b_placeholders})
                    GROUP BY batch_id
                    """,
                    triage_batch_ids,
                ).fetchall():
                    bid_val = int(ierow["batch_id"])
                    if bid_val not in source_seq_by_batch and ierow["min_seq"] is not None:
                        source_seq_by_batch[bid_val] = int(ierow["min_seq"])
                    if bid_val not in feedback_id_by_batch and ierow["max_fb_id"] is not None:
                        feedback_id_by_batch[bid_val] = int(ierow["max_fb_id"])
            reader_text_by_batch: dict[int, str] = {}
            if include_triage_content and triage_batch_ids:
                placeholders = ",".join("?" for _ in triage_batch_ids)
                msg_groups: dict[int, list[str]] = {bid: [] for bid in triage_batch_ids}
                for mrow in self._conn.execute(
                    f"""
                    SELECT batch_id, text_content
                    FROM batch_messages
                    WHERE batch_id IN ({placeholders})
                    ORDER BY received_at_epoch ASC, event_seq ASC
                    """,
                    triage_batch_ids,
                ).fetchall():
                    bid = int(mrow["batch_id"])
                    txt = str(mrow["text_content"] or "").strip()
                    if txt and bid in msg_groups:
                        msg_groups[bid].append(txt)
                for bid, texts in msg_groups.items():
                    if texts:
                        reader_text_by_batch[bid] = "\n".join(texts)
                missing_bids = [bid for bid in triage_batch_ids if not reader_text_by_batch.get(bid)]
                if missing_bids:
                    m_placeholders = ",".join("?" for _ in missing_bids)
                    for brow in self._conn.execute(
                        f"""
                        SELECT batch_id, merged_text
                        FROM merge_batches
                        WHERE batch_id IN ({m_placeholders})
                        """,
                        missing_bids,
                    ).fetchall():
                        merged = str(brow["merged_text"] or "").strip()
                        if merged:
                            reader_text_by_batch[int(brow["batch_id"])] = merged

            triage_run_ids = [int(r["run_id"]) for r in triage_rows]
            feedback_by_run: dict[int, dict[str, Any]] = {}
            if triage_run_ids:
                placeholders = ",".join("?" for _ in triage_run_ids)
                for frow in self._conn.execute(
                    f"""
                    SELECT run_id, expected_route, note, operator_username, updated_at_utc
                    FROM triage_feedback
                    WHERE run_id IN ({placeholders})
                    """,
                    triage_run_ids,
                ).fetchall():
                    feedback_by_run[int(frow["run_id"])] = {
                        "expected_route": str(frow["expected_route"] or ""),
                        "note": str(frow["note"] or ""),
                        "operator_username": str(frow["operator_username"] or ""),
                        "updated_at_utc": str(frow["updated_at_utc"] or ""),
                    }

            recent_triage_runs: list[dict[str, Any]] = []
            for row in triage_rows:
                rid = int(row["run_id"])
                bid = int(row["batch_id"])
                stage = str(row["stage_path"] or "")
                label, severity = stage_meta.get(stage, (stage or "未知路径", "muted"))
                ep = float(row["created_at_epoch"])
                conf_val = row["decision_confidence"]
                dur_val = row["decision_duration_ms"]
                triage_item: dict[str, Any] = {
                    "run_id": rid,
                    "batch_id": bid,
                    "time_utc8": _epoch_to_utc8(ep).strftime("%m-%d %H:%M"),
                    "stage_path": stage,
                    "stage_label": label,
                    "severity": severity,
                    "decision_route": str(row["decision_route"] or ""),
                    "decision_preset_id": str(row["decision_preset_id"] or ""),
                    "decision_confidence": round(float(conf_val), 2) if conf_val is not None else None,
                    "decision_duration_ms": int(dur_val) if dur_val is not None else None,
                    "preset_id": str(row["preset_id"] or ""),
                    "source_url": str(row["source_url"] or ""),
                    "section_title": str(row["section_title"] or ""),
                    "clarified_already": bool(row["clarified_already"]),
                    "staff_case_id": int(row["staff_case_id"]) if row["staff_case_id"] is not None else None,
                    "source_seq": source_seq_by_batch.get(bid),
                    "feedback_id": feedback_id_by_batch.get(bid),
                    "audit_feedback": feedback_by_run.get(rid),
                }
                if include_triage_content:
                    triage_item["reply_preview"] = self._audit_reply_text(row, feedback_id_by_batch.get(bid))
                    triage_item["reader_text"] = reader_text_by_batch.get(bid, "")
                recent_triage_runs.append(triage_item)

            return {
                "snapshot_at_utc8": now_dt.strftime("%Y-%m-%d %H:%M"),
                "snapshot_hm": now_dt.strftime("%H:%M"),
                "date_range_label": f"{day_dts[0].month:02d}/{day_dts[0].day:02d}–{day_dts[-1].month:02d}/{day_dts[-1].day:02d}",
                "daily_inbound": daily_inbound,
                "inbound_7d_total": inbound_7d_total,
                "inbound_7d_avg": inbound_7d_avg,
                "inbound_today_total": inbound_today_total,
                "inbound_all_total": inbound_all_total,
                "consultations_7d_total": single_consultations_7d + len(consultation_batches_7d),
                "consultations_today_total": single_consultations_today + len(consultation_batches_today),
                "inbound_delta_pct": inbound_delta_pct,
                "menu_events_7d": menu_events_7d,
                "menu_events_today": menu_events_today,
                "hourly_inbound_today": hourly_inbound_today,
                "hourly_range_label": hourly_range_label,
                "replies_today": replies_today,
                "replies_all": replies_all,
                "filter_7d": filter_7d,
                "routing_7d": routing_7d,
                "batches": batches,
                "open_cases": open_cases,
                "recent_alerts": recent_alerts,
                "recent_triage_runs": recent_triage_runs,
            }
