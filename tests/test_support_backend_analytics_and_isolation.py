from __future__ import annotations

import json
import unittest
from pathlib import Path
from support_backend import SupportStore, classify_message

if __package__:
    from tests._support_backend_fixtures import (
        FakeClock,
        _ExpiryPurgeAndDashboardAnalyticsTestsSupport,
    )
else:
    from _support_backend_fixtures import (
        FakeClock,
        _ExpiryPurgeAndDashboardAnalyticsTestsSupport,
    )

class ExpiryPurgeAndDashboardAnalyticsTestsAnalyticsAndIsolation(_ExpiryPurgeAndDashboardAnalyticsTestsSupport):
    def test_dashboard_admin_analytics_empty_and_populated(self):
        # Saturday 2026-11-28 14:35 UTC+8
        now_ep = self._epoch_utc8(2026, 11, 28, 14, 35)
        clock = FakeClock(now_ep)
        store = SupportStore(self.db_path, merge_enabled=True, clock=clock)
        try:
            empty = store.dashboard_admin_analytics(now_epoch=now_ep)
            self.assertEqual(empty["snapshot_at_utc8"], "2026-11-28 14:35")
            self.assertEqual(empty["snapshot_hm"], "14:35")
            self.assertEqual(empty["date_range_label"], "11/22–11/28")
            self.assertEqual(len(empty["daily_inbound"]), 7)
            self.assertEqual(empty["daily_inbound"][0], {"date": "2026-11-22", "label": "22日", "count": 0})
            self.assertEqual(empty["daily_inbound"][-1], {"date": "2026-11-28", "label": "28六", "count": 0})
            self.assertEqual(empty["inbound_7d_total"], 0)
            self.assertEqual(empty["inbound_7d_avg"], 0.0)
            self.assertEqual(empty["inbound_today_total"], 0)
            self.assertEqual(empty["inbound_all_total"], 0)
            self.assertIsNone(empty["inbound_delta_pct"])
            self.assertEqual(empty["hourly_range_label"], "08–16h")
            self.assertEqual([h["hour"] for h in empty["hourly_inbound_today"]], list(range(8, 17)))
            self.assertEqual(empty["replies_today"], {"sent": 0, "shadow": 0, "failed": 0, "total": 0})
            self.assertEqual(empty["replies_all"], {"sent": 0, "shadow": 0, "failed": 0, "total": 0})
            self.assertEqual(
                empty["filter_7d"],
                {
                    "question": 0,
                    "feedback": 0,
                    "greeting": 0,
                    "invalid": 0,
                    "unsupported": 0,
                    "emergency": 0,
                    "gray_enroll": 0,
                    "human_request": 0,
                    "total_non_gray": 0,
                },
            )
            self.assertEqual(
                empty["routing_7d"],
                {
                    "tier1_preset": 0,
                    "tier2_rag": 0,
                    "clarify": 0,
                    "staff_fallback": 0,
                    "other": 0,
                    "total": 0,
                    "auto_rate_pct": None,
                },
            )
            self.assertEqual(
                empty["batches"],
                {"open": 0, "processing": 0, "queued": 0, "flushed": 0, "active_total": 0},
            )
            self.assertEqual(empty["open_cases"], {"total": 0, "emergency": 0, "staff_todo": 0})
            self.assertEqual(empty["recent_alerts"], [])

            # Populate prior 7-day window (2 events on 11/18 and 11/21).
            for idx, ep in enumerate(
                [self._epoch_utc8(2026, 11, 18, 10, 0), self._epoch_utc8(2026, 11, 21, 23, 30)],
                start=1,
            ):
                store.ingest_event(
                    {"to_user": "gh_lib", "from_user": f"o_prior_{idx}", "msg_type": "text", "msg_id": f"pr{idx}", "content": "你好"},
                    classify_message("text", "你好"),
                    received_at_epoch=ep,
                )

            # Populate last 7 days:
            # 11/22: question (flushed)
            r_q1 = store.ingest_event(
                {"to_user": "gh_lib", "from_user": "o_secret_u1", "msg_type": "text", "msg_id": "d1", "content": "保密问题一"},
                classify_message("text", "保密问题一"),
                received_at_epoch=self._epoch_utc8(2026, 11, 22, 11, 0),
            )
            store.flush_batch(r_q1.batch.batch_id, now_epoch=self._epoch_utc8(2026, 11, 22, 11, 1))

            # 11/25: feedback + unsupported
            store.ingest_event(
                {"to_user": "gh_lib", "from_user": "o_secret_u2", "msg_type": "text", "msg_id": "d2", "content": "建议增加座位"},
                classify_message("text", "建议增加座位"),
                received_at_epoch=self._epoch_utc8(2026, 11, 25, 15, 0),
            )
            store.ingest_event(
                {"to_user": "gh_lib", "from_user": "o_secret_u2", "msg_type": "image", "msg_id": "d3", "content": ""},
                classify_message("image", ""),
                received_at_epoch=self._epoch_utc8(2026, 11, 25, 16, 0),
            )

            # 11/28 (today):
            # - 06:15 invalid (extends hourly start to 06)
            store.ingest_event(
                {"to_user": "gh_lib", "from_user": "o_secret_u3", "msg_type": "text", "msg_id": "t1", "content": "你好"},
                classify_message("text", "你好"),
                received_at_epoch=self._epoch_utc8(2026, 11, 28, 6, 15),
            )
            # - 10:20 emergency (creates open emergency case + alert)
            r_em = store.ingest_event(
                {"to_user": "gh_lib", "from_user": "o_secret_emerg", "msg_type": "text", "msg_id": "t2", "content": "绝密紧急求助内容我被锁在图书馆了"},
                classify_message("text", "绝密紧急求助内容我被锁在图书馆了"),
                received_at_epoch=self._epoch_utc8(2026, 11, 28, 10, 20),
            )
            # - 14:10 gray_enroll
            store.ingest_event(
                {"to_user": "gh_lib", "from_user": "o_secret_gray", "msg_type": "text", "msg_id": "t3", "content": "暗号"},
                classify_message("text", "暗号", gray_enroll_keyword="暗号"),
                received_at_epoch=self._epoch_utc8(2026, 11, 28, 14, 10),
            )
            # - 19:05 question (stays open batch, extends hourly end to 19)
            store.ingest_event(
                {"to_user": "gh_lib", "from_user": "o_secret_open", "msg_type": "text", "msg_id": "t4", "content": "绝密读者问题"},
                classify_message("text", "绝密读者问题"),
                received_at_epoch=self._epoch_utc8(2026, 11, 28, 19, 5),
            )

            # Staff todo case (open) for open_cases split & triage fallback alert.
            todo_case = store.create_staff_case(
                account_id="gh_lib",
                reader_id="o_secret_todo",
                summary="绝密待办摘要",
                latest_message="绝密待办正文",
                now_epoch=self._epoch_utc8(2026, 11, 28, 11, 0),
            )

            # Outbound replies: 1 yesterday (sent), 3 today (sent, shadow, failed with errcode 45015, failed without errcode).
            store.record_outbound_reply(
                account_id="gh_lib",
                reader_id="o_secret_u1",
                trigger_kind="triage",
                trigger_ref_id=r_q1.batch.batch_id,
                content="yesterday",
                delivery_mode="direct_https",
                status="sent",
                now_epoch=self._epoch_utc8(2026, 11, 27, 12, 0),
            )
            store.record_outbound_reply(
                account_id="gh_lib",
                reader_id="o_secret_u1",
                trigger_kind="triage",
                trigger_ref_id=r_q1.batch.batch_id,
                content="today sent",
                delivery_mode="direct_https",
                status="sent",
                now_epoch=self._epoch_utc8(2026, 11, 28, 9, 0),
            )
            store.record_outbound_reply(
                account_id="gh_lib",
                reader_id="o_secret_u2",
                trigger_kind="triage",
                trigger_ref_id=r_q1.batch.batch_id,
                content="today shadow",
                delivery_mode="shadow",
                status="shadow",
                now_epoch=self._epoch_utc8(2026, 11, 28, 9, 30),
            )
            store.record_outbound_reply(
                account_id="gh_lib",
                reader_id="o_secret_fail1",
                trigger_kind="triage",
                trigger_ref_id=r_q1.batch.batch_id,
                content="绝密失败回复1",
                delivery_mode="direct_https",
                status="failed",
                errcode=45015,
                errmsg="response time out",
                now_epoch=self._epoch_utc8(2026, 11, 28, 12, 5),
            )
            store.record_outbound_reply(
                account_id="gh_lib",
                reader_id="o_secret_fail2",
                trigger_kind="triage",
                trigger_ref_id=r_q1.batch.batch_id,
                content="绝密失败回复2",
                delivery_mode="direct_https",
                status="failed",
                errcode=None,
                errmsg="TimeoutError",
                now_epoch=self._epoch_utc8(2026, 11, 28, 13, 15),
            )

            # Triage runs across all 5 routing buckets + 3 fallback runs to verify alert cap=5.
            triage_specs = [
                ("exact_alias", None, self._epoch_utc8(2026, 11, 23, 10, 0)),
                ("decision_preset", None, self._epoch_utc8(2026, 11, 24, 10, 0)),
                ("tier2_short", None, self._epoch_utc8(2026, 11, 25, 10, 0)),
                ("tier2_long", None, self._epoch_utc8(2026, 11, 26, 10, 0)),
                ("decision_clarify", None, self._epoch_utc8(2026, 11, 27, 10, 0)),
                ("tier2_staff", todo_case.case_id, self._epoch_utc8(2026, 11, 28, 11, 10)),
                ("clarify_limit_fallback", todo_case.case_id, self._epoch_utc8(2026, 11, 28, 12, 30)),
                ("staff_case_appended", todo_case.case_id, self._epoch_utc8(2026, 11, 28, 14, 0)),
                ("custom_experimental", None, self._epoch_utc8(2026, 11, 28, 14, 15)),
                # Outside 7d window -> excluded from routing_7d.
                ("exact_alias", None, self._epoch_utc8(2026, 11, 19, 10, 0)),
            ]
            for stage, cid, ep in triage_specs:
                store.record_triage_run(
                    batch_id=r_q1.batch.batch_id,
                    account_id="gh_lib",
                    reader_id="o_secret_triage",
                    generation=1,
                    clarified_already=False,
                    stage_path=stage,
                    reply_preview="绝密回复预览",
                    staff_case_id=cid,
                    now_epoch=ep,
                )

            # Menu event pushes (Event=VIEW) must be excluded from reader message charts and counted separately.
            for idx in range(3):
                store.ingest_event(
                    {"to_user": "gh_lib", "from_user": f"o_secret_menu_{idx}", "msg_type": "event", "event": "VIEW", "content": ""},
                    classify_message("event", "", event="VIEW"),
                    received_at_epoch=self._epoch_utc8(2026, 11, 28, 12, idx),
                )

            data = store.dashboard_admin_analytics(now_epoch=now_ep)
            self.assertEqual(data["inbound_7d_total"], 7)
            self.assertEqual(data["inbound_7d_avg"], 1.0)
            self.assertEqual(data["inbound_today_total"], 4)
            self.assertEqual(data["inbound_all_total"], 9)
            self.assertEqual(data["menu_events_7d"], 3)
            self.assertEqual(data["menu_events_today"], 3)
            self.assertEqual(len(data["recent_triage_runs"]), 10)
            self.assertEqual(data["recent_triage_runs"][0]["stage_path"], "exact_alias")
            self.assertEqual(data["recent_triage_runs"][0]["stage_label"], "Tier 1 精确别名")
            # (7 - 2) / 2 * 100 = 250.0
            self.assertEqual(data["inbound_delta_pct"], 250.0)
            self.assertEqual(data["hourly_range_label"], "06–19h")
            hourly_map = {item["hour"]: item["count"] for item in data["hourly_inbound_today"]}
            self.assertEqual(hourly_map[6], 1)
            self.assertEqual(hourly_map[10], 1)
            self.assertEqual(hourly_map[14], 1)
            self.assertEqual(hourly_map[19], 1)
            self.assertEqual(hourly_map[8], 0)

            self.assertEqual(data["replies_today"], {"sent": 1, "shadow": 1, "failed": 2, "total": 4})
            self.assertEqual(data["replies_all"], {"sent": 2, "shadow": 1, "failed": 2, "total": 5})

            self.assertEqual(
                data["filter_7d"],
                {
                    "question": 2,
                    "feedback": 1,
                    "greeting": 1,
                    "invalid": 0,
                    "unsupported": 1,
                    "emergency": 1,
                    "gray_enroll": 1,
                    "human_request": 0,
                    "total_non_gray": 6,
                },
            )
            # 9 triage runs in 7d: tier1=2, tier2=2, clarify=1, staff_fallback=3, other=1 -> auto_rate = (9-3)/9 = 66.7
            self.assertEqual(
                data["routing_7d"],
                {
                    "tier1_preset": 2,
                    "tier2_rag": 2,
                    "clarify": 1,
                    "staff_fallback": 3,
                    "other": 1,
                    "total": 9,
                    "auto_rate_pct": 66.7,
                },
            )
            self.assertEqual(
                data["batches"],
                {"open": 1, "processing": 0, "queued": 0, "flushed": 1, "active_total": 1},
            )
            self.assertEqual(data["open_cases"], {"total": 2, "emergency": 1, "staff_todo": 1})

            # Recent alerts capped at 5 newest, ordered newest first:
            # 14:00 staff_fallback, 13:15 reply_failed (no errcode), 12:30 staff_fallback, 12:05 reply_failed (45015), 11:10 staff_fallback
            # (10:20 emergency is 6th oldest so pushed out; verify exact order & text)
            self.assertEqual(len(data["recent_alerts"]), 5)
            self.assertEqual(
                [(a["time_hm"], a["kind"], a["badge"], a["severity"], a["text"]) for a in data["recent_alerts"]],
                [
                    ("14:00", "staff_fallback", "馆员兜底", "muted", "自动问答转人工待办处理"),
                    ("13:15", "reply_failed", "发信失败", "urgent", "微信客服接口请求失败"),
                    ("12:30", "staff_fallback", "馆员兜底", "muted", "自动问答转人工待办处理"),
                    ("12:05", "reply_failed", "发信失败", "urgent", "微信客服接口请求失败 (45015)"),
                    ("11:10", "staff_fallback", "馆员兜底", "muted", "自动问答转人工待办处理"),
                ],
            )
            # An unconfirmed emergency reply still shows only the incident registration.
            unconfirmed_epoch = self._epoch_utc8(2026, 11, 28, 14, 29)
            unconfirmed_emergency = store.ingest_event(
                {"to_user": "gh_lib", "from_user": "o_secret_emerg_unknown", "msg_type": "text", "msg_id": "t_em_unknown", "content": "有人晕倒了"},
                classify_message("text", "有人晕倒了"),
                received_at_epoch=unconfirmed_epoch,
            )
            store.record_outbound_reply(
                account_id="gh_lib", reader_id="o_secret_emerg_unknown", trigger_kind="emergency",
                trigger_ref_id=unconfirmed_emergency.staff_case_id, content="紧急联系方式", delivery_mode="direct_https",
                status="unknown", now_epoch=unconfirmed_epoch,
            )
            unconfirmed = store.dashboard_admin_analytics(now_epoch=now_ep)["recent_alerts"]
            self.assertEqual(next(alert for alert in unconfirmed if alert["kind"] == "emergency")["text"], "收到紧急情况登记")

            # A newer emergency with a confirmed reply retains the existing alert wording.
            emergency = store.ingest_event(
                {"to_user": "gh_lib", "from_user": "o_secret_emerg2", "msg_type": "text", "msg_id": "t_em2", "content": "三楼有人晕倒了"},
                classify_message("text", "三楼有人晕倒了"),
                received_at_epoch=self._epoch_utc8(2026, 11, 28, 14, 30),
            )
            store.record_outbound_reply(
                account_id="gh_lib", reader_id="o_secret_emerg2", trigger_kind="emergency",
                trigger_ref_id=emergency.staff_case_id, content="紧急联系方式", delivery_mode="direct_https",
                status="sent", now_epoch=self._epoch_utc8(2026, 11, 28, 14, 30),
            )
            data2 = store.dashboard_admin_analytics(now_epoch=now_ep)
            self.assertEqual(data2["recent_alerts"][0]["kind"], "emergency")
            self.assertEqual(data2["recent_alerts"][0]["badge"], "紧急事件")
            self.assertEqual(data2["recent_alerts"][0]["severity"], "urgent")
            self.assertEqual(data2["recent_alerts"][0]["text"], "收到紧急情况登记，已回复联系方式")

            # Strict sanitization check: no OpenID or raw reader text anywhere in admin analytics.
            serialized = json.dumps(data2, ensure_ascii=False)
            for forbidden in (
                "o_secret_",
                "保密问题一",
                "绝密紧急求助内容",
                "绝密读者问题",
                "绝密待办",
                "绝密失败回复",
                "绝密回复预览",
                "三楼有人晕倒了",
            ):
                self.assertNotIn(forbidden, serialized)
        finally:
            store.close()

    def test_dashboard_librarian_analytics_empty_populated_and_no_reader_id(self):
        now_ep = self._epoch_utc8(2026, 11, 28, 14, 30)
        clock = FakeClock(now_ep)
        store = SupportStore(self.db_path, merge_enabled=True, clock=clock)
        try:
            empty = store.dashboard_librarian_analytics(now_epoch=now_ep)
            self.assertEqual(empty["snapshot_at_utc8"], "2026-11-28 14:30")
            self.assertEqual(empty["open_emergency"], [])
            self.assertEqual(empty["open_todo"], [])
            self.assertEqual(empty["open_counts"], {"total": 0, "emergency": 0, "staff_todo": 0})
            self.assertEqual(
                empty["wait_buckets"],
                {"emergency": 0, "over_60m": 0, "m30_60": 0, "under_30m": 0},
            )
            self.assertEqual(empty["longest_wait"], {"minutes": 0, "created_hm": "", "summary": ""})
            self.assertEqual(empty["today_stats"], {"created": 0, "closed": 0, "close_rate_pct": None})
            self.assertEqual(
                empty["response_stats"],
                {"avg_minutes": None, "recent_durations": [], "sample_count": 0, "scope": "recent"},
            )
            self.assertEqual(
                empty["latency_buckets"],
                {
                    "le_10m": 0,
                    "m10_20": 0,
                    "m20_30": 0,
                    "gt_30m": 0,
                    "total": 0,
                    "within_30m_pct": None,
                    "scope": "recent",
                },
            )
            self.assertEqual(empty["hourly_range_label"], "09–16h")
            self.assertEqual([h["label"] for h in empty["hourly_pace_today"]], [f"{h:02d}:00" for h in range(9, 17)])
            self.assertEqual(empty["recent_closed"], [])
            self.assertEqual(empty["recent_feedbacks"], [])

            # Yesterday closed case -> test fallback to scope="recent" before any case is closed today.
            c_old = store.create_staff_case(
                account_id="gh_lib",
                reader_id="o_hidden_old",
                summary="昨日工单",
                latest_message="昨日问题",
                now_epoch=self._epoch_utc8(2026, 11, 27, 10, 0),
            )
            store.close_staff_case(
                c_old.case_id,
                resolution_note="昨日处理完成",
                now_epoch=self._epoch_utc8(2026, 11, 27, 10, 25),
            )
            recent_fallback = store.dashboard_librarian_analytics(now_epoch=now_ep)
            self.assertEqual(recent_fallback["response_stats"]["scope"], "recent")
            self.assertEqual(recent_fallback["response_stats"]["avg_minutes"], 25.0)
            self.assertEqual(recent_fallback["response_stats"]["recent_durations"], [25])
            self.assertEqual(recent_fallback["latency_buckets"]["scope"], "recent")
            self.assertEqual(recent_fallback["latency_buckets"]["m20_30"], 1)
            self.assertEqual(recent_fallback["latency_buckets"]["within_30m_pct"], 100.0)

            # Open emergency (waiting 85m, created 13:05).
            store.ingest_event(
                {"to_user": "gh_lib", "from_user": "o_hidden_emerg", "msg_type": "text", "msg_id": "le1", "content": "我被锁在图书馆了"},
                classify_message("text", "我被锁在图书馆了"),
                received_at_epoch=self._epoch_utc8(2026, 11, 28, 13, 5),
            )

            # Open todo cases across wait buckets:
            # - created 12:30 -> 120m (>=60m) - oldest overall!
            store.create_staff_case(
                account_id="gh_lib",
                reader_id="o_hidden_t1",
                summary="最久等待工单",
                latest_message="储物柜异常",
                now_epoch=self._epoch_utc8(2026, 11, 28, 12, 30),
            )
            # - created 13:45 -> 45m (30..60m)
            store.create_staff_case(
                account_id="gh_lib",
                reader_id="o_hidden_t2",
                summary="中等等待工单",
                latest_message="扣费疑问",
                now_epoch=self._epoch_utc8(2026, 11, 28, 13, 45),
            )
            # - created 14:15 -> 15m (<30m)
            store.create_staff_case(
                account_id="gh_lib",
                reader_id="o_hidden_t3",
                summary="新近工单",
                latest_message="借阅证补办",
                now_epoch=self._epoch_utc8(2026, 11, 28, 14, 15),
            )

            # Closed cases today covering all 4 latency buckets: 8m, 15m, 25m, 40m
            # Also one created at 08:10 (extends hourly_pace_today start to 08).
            closed_specs = [
                (8, 10, 8, 18, "快速处理"),   # 8m (<=10)
                (9, 0, 9, 15, "一般处理"),    # 15m (10..20)
                (10, 0, 10, 25, "中速处理"),  # 25m (20..30)
                (11, 0, 11, 40, "复杂处理"),  # 40m (>30)
            ]
            for idx, (ch, cm, clh, clm, note) in enumerate(closed_specs, start=1):
                c = store.create_staff_case(
                    account_id="gh_lib",
                    reader_id=f"o_hidden_c{idx}",
                    summary=f"今日结案{idx}",
                    latest_message=f"内容{idx}",
                    now_epoch=self._epoch_utc8(2026, 11, 28, ch, cm),
                )
                store.close_staff_case(
                    c.case_id,
                    resolution_note=note,
                    now_epoch=self._epoch_utc8(2026, 11, 28, clh, clm),
                )

            # Feedback record.
            store.ingest_event(
                {"to_user": "gh_lib", "from_user": "o_hidden_fb", "msg_type": "text", "msg_id": "lfb1", "content": "建议增加充电口"},
                classify_message("text", "建议增加充电口"),
                received_at_epoch=self._epoch_utc8(2026, 11, 28, 14, 0),
            )

            lib = store.dashboard_librarian_analytics(now_epoch=now_ep)
            self.assertEqual(lib["open_counts"], {"total": 4, "emergency": 1, "staff_todo": 3})
            self.assertEqual(
                lib["wait_buckets"],
                {"emergency": 1, "over_60m": 1, "m30_60": 1, "under_30m": 1},
            )
            # Longest waiting first within open_todo: 120m, 45m, 15m.
            self.assertEqual([c["wait_minutes"] for c in lib["open_todo"]], [120, 45, 15])
            self.assertEqual(lib["open_emergency"][0]["wait_minutes"], 85)
            self.assertEqual(lib["open_emergency"][0]["created_hm"], "13:05")
            self.assertEqual(
                lib["open_emergency"][0]["messages"],
                [{"sender_role": "reader", "content": "我被锁在图书馆了", "created_hm": "13:05"}],
            )
            self.assertEqual(
                lib["longest_wait"],
                {"minutes": 120, "created_hm": "12:30", "summary": "最久等待工单"},
            )

            # Today created = 1 emergency + 3 open todo + 4 closed today = 8; closed today = 4 -> 50.0%
            self.assertEqual(lib["today_stats"], {"created": 8, "closed": 4, "close_rate_pct": 50.0})
            self.assertEqual(
                lib["response_stats"],
                {
                    "avg_minutes": 22.0,
                    "recent_durations": [8, 15, 25, 40],
                    "sample_count": 4,
                    "scope": "today",
                },
            )
            self.assertEqual(
                lib["latency_buckets"],
                {
                    "le_10m": 1,
                    "m10_20": 1,
                    "m20_30": 1,
                    "gt_30m": 1,
                    "total": 4,
                    "within_30m_pct": 75.0,
                    "scope": "today",
                },
            )
            self.assertEqual(lib["hourly_range_label"], "08–16h")
            pace_by_hour = {item["hour"]: item for item in lib["hourly_pace_today"]}
            self.assertEqual((pace_by_hour[8]["created"], pace_by_hour[8]["closed"]), (1, 1))
            self.assertEqual((pace_by_hour[11]["created"], pace_by_hour[11]["closed"]), (1, 1))
            self.assertEqual((pace_by_hour[14]["created"], pace_by_hour[14]["closed"]), (1, 0))

            self.assertEqual(len(lib["recent_closed"]), 5)  # 4 today + 1 yesterday
            self.assertEqual(lib["recent_closed"][0]["summary"], "今日结案4")
            self.assertEqual(lib["recent_closed"][0]["duration_minutes"], 40)
            self.assertEqual(lib["recent_closed"][0]["closed_hm"], "11:40")
            self.assertEqual(len(lib["recent_feedbacks"]), 1)
            self.assertEqual(lib["recent_feedbacks"][0]["content"], "建议增加充电口")
            self.assertEqual(lib["recent_feedbacks"][0]["created_at_utc8"], "2026-11-28 14:00")

            # Strict privacy assertion: NO "reader_id" key and NO reader OpenID anywhere in serialized output.
            serialized = json.dumps(lib, ensure_ascii=False)
            self.assertNotIn("reader_id", serialized)
            self.assertNotIn("o_hidden_", serialized)
        finally:
            store.close()

    def test_cross_reader_reply_isolation_and_batch_case_id_collision_guard(self):
        t0 = self._epoch_utc8(2026, 11, 28, 10, 0)
        clock = FakeClock(t0)
        with SupportStore(self.db_path, merge_enabled=True, clock=clock) as store:
            # Create 4 filler events + 1 target event for Reader A -> Reader A gets seq=5
            for idx in range(4):
                store.ingest_event(
                    {"to_user": "gh_lib", "from_user": "o_filler", "msg_type": "text", "msg_id": f"f{idx}", "content": "你好"},
                    classify_message("text", "你好"),
                )
            ev_a = store.ingest_event(
                {"to_user": "gh_lib", "from_user": "o_reader_a", "msg_type": "text", "msg_id": "a5", "content": "Reader A 消息"},
                classify_message("text", "Reader A 消息"),
            )
            self.assertEqual(ev_a.seq, 5)

            # Create 5 staff cases so Reader B gets case_id=5!
            for idx in range(4):
                store.create_staff_case(
                    account_id="gh_lib", reader_id=f"o_other_{idx}", summary=f"case {idx}", latest_message="m"
                )
            ev_b = store.ingest_event(
                {"to_user": "gh_lib", "from_user": "o_reader_b", "msg_type": "text", "msg_id": "b6", "content": "Reader B 工单问题"},
                classify_message("text", "Reader B 工单问题"),
            )
            case_b = store.create_staff_case(
                account_id="gh_lib",
                reader_id="o_reader_b",
                summary="Reader B 工单",
                latest_message="Reader B 工单问题",
                source_event_seq=ev_b.seq,
            )
            self.assertEqual(case_b.case_id, 5)

            # Staff sends BOTH staff_case_reply and staff_dashboard_reply to Reader B with trigger_ref_id=5
            clock.advance(30)
            store.record_outbound_reply(
                account_id="gh_lib",
                reader_id="o_reader_b",
                trigger_kind="staff_case_reply",
                trigger_ref_id=case_b.case_id,
                content="给 Reader B 的工单回复",
                delivery_mode="live",
                status="sent",
                operator_username="lib_b",
            )
            store.record_outbound_reply(
                account_id="gh_lib",
                reader_id="o_reader_b",
                trigger_kind="staff_dashboard_reply",
                trigger_ref_id=5,
                content="Reader B 误撞 ref=5",
                delivery_mode="live",
                status="sent",
                operator_username="lib_b",
            )

            inbox_all = {item["seq"]: item for item in store.list_librarian_inbox(limit=20)}
            # Reader A's seq=5 MUST NOT receive Reader B's replies!
            self.assertEqual(inbox_all[ev_a.seq]["staff_replies"], [])
            self.assertEqual(inbox_all[ev_a.seq]["auto_replies"], [])
            self.assertFalse(inbox_all[ev_a.seq]["auto_replied"])

            # Reader B's ev_b (linked to staff_case_id=5) receives staff_case_reply in staff_replies, NOT auto_replies!
            self.assertEqual(
                [r["content"] for r in inbox_all[ev_b.seq]["staff_replies"]],
                ["给 Reader B 的工单回复"],
            )
            self.assertEqual(inbox_all[ev_b.seq]["auto_replies"], [])
            self.assertFalse(inbox_all[ev_b.seq]["auto_replied"])
            # hide_auto_replied=True must NOT hide ev_b because staff_case_reply is manual staff reply, not auto-reply!
            unreplied_seqs = {item["seq"] for item in store.list_librarian_inbox(limit=20, hide_auto_replied=True)}
            self.assertIn(ev_b.seq, unreplied_seqs)

            # Same-reader batch_id vs case_id collision guard in _INBOX_AUTO_REPLY_MATCH_SQL:
            # Reader C has case_id == batch_id, a separate non-case message with that batch_id must NOT match case fallback reply!
            ev_c_noncase = store.ingest_event(
                {"to_user": "gh_lib", "from_user": "o_reader_c", "msg_type": "text", "msg_id": "c1", "content": "普通问题未转工单"},
                classify_message("text", "普通问题未转工单"),
            )
            assert ev_c_noncase.batch is not None
            target_bid = ev_c_noncase.batch.batch_id
            # Create cases until Reader C owns a staff_case whose case_id equals target_bid (or test via direct case with same id)
            # First ensure a fresh store where batch_id=1 and case_id=1 for same reader collide cleanly:
        with SupportStore(Path(self.tmpdir.name) / "collision.db", merge_enabled=True, clock=clock) as store2:
            ev_m1 = store2.ingest_event(
                {"to_user": "gh_lib", "from_user": "o_same", "msg_type": "text", "msg_id": "s1", "content": "未建工单批次一"},
                classify_message("text", "未建工单批次一"),
            )
            assert ev_m1.batch is not None and ev_m1.batch.batch_id == 1
            store2.flush_batch(1)
            # Separate emergency/todo case for the same reader gets case_id = 1
            case_1 = store2.create_staff_case(
                account_id="gh_lib",
                reader_id="o_same",
                summary="独立工单",
                latest_message="独立工单消息",
            )
            self.assertEqual(case_1.case_id, 1)
            # Fallback reply referencing case_id=1
            store2.record_outbound_reply(
                account_id="gh_lib",
                reader_id="o_same",
                trigger_kind="fallback_staff",
                trigger_ref_id=1,
                content="工单兜底提示",
                delivery_mode="live",
                status="sent",
            )
            inbox_c = {item["seq"]: item for item in store2.list_librarian_inbox(limit=10)}
            # ev_m1 has staff_case_id IS NULL and batch_id=1, but staff_cases(case_id=1) exists for same reader -> MUST NOT collide!
            self.assertEqual(inbox_c[ev_m1.seq]["auto_replies"], [])
            self.assertFalse(inbox_c[ev_m1.seq]["auto_replied"])

    def test_daily_inbound_stats_survives_7day_purge_and_triage_content_fallback(self):
        now_ep = self._epoch_utc8(2026, 11, 28, 14, 0)
        clock = FakeClock(now_ep)
        with SupportStore(self.db_path, merge_enabled=True, retention_seconds=7 * 24 * 3600, clock=clock) as store:
            # 2 prior-7d messages (11/19, 11/20) -> older than 7d retention so purge deletes them!
            for idx, day in enumerate((19, 20), start=1):
                store.ingest_event(
                    {"to_user": "gh_lib", "from_user": f"o_p{idx}", "msg_type": "text", "msg_id": f"p{idx}", "content": "你好"},
                    classify_message("text", "你好"),
                    received_at_epoch=self._epoch_utc8(2026, 11, day, 10, 0),
                )
            # 1 event on 11/20 with uppercase msg_type="EVENT" -> MUST NOT increment daily_inbound_stats!
            store.ingest_event(
                {"to_user": "gh_lib", "from_user": "o_ev", "msg_type": "EVENT", "event": "VIEW", "content": ""},
                classify_message("event", "", event="VIEW"),
                received_at_epoch=self._epoch_utc8(2026, 11, 20, 12, 0),
            )
            # 4 messages in current 7d window, including a flushed batch whose batch_messages we will purge
            r_old_q = store.ingest_event(
                {"to_user": "gh_lib", "from_user": "o_q1", "msg_type": "TEXT", "msg_id": "q1", "content": "已归档批次原文"},
                classify_message("text", "已归档批次原文"),
                received_at_epoch=self._epoch_utc8(2026, 11, 20, 15, 0),  # expires before 11/28 14:00
            )
            assert r_old_q.batch is not None
            store.flush_batch(r_old_q.batch.batch_id, now_epoch=self._epoch_utc8(2026, 11, 20, 15, 1))
            run_id = store.record_triage_run(
                batch_id=r_old_q.batch.batch_id,
                account_id="gh_lib",
                reader_id="o_q1",
                generation=1,
                clarified_already=False,
                stage_path="decision_case_followup",
                reply_preview="已补充到原工单",
                now_epoch=self._epoch_utc8(2026, 11, 27, 10, 0),
            )
            store.record_triage_run(
                batch_id=r_old_q.batch.batch_id,
                account_id="gh_lib",
                reader_id="o_q1",
                generation=1,
                clarified_already=False,
                stage_path="fallback_case_followup",
                reply_preview="降级追加",
                now_epoch=self._epoch_utc8(2026, 11, 28, 10, 0),
            )
            for idx in range(6):
                store.ingest_event(
                    {"to_user": "gh_lib", "from_user": f"o_cur{idx}", "msg_type": "text", "msg_id": f"c{idx}", "content": "本周消息"},
                    classify_message("text", "本周消息"),
                    received_at_epoch=self._epoch_utc8(2026, 11, 26, 10, idx),
                )

            # Purge expired (>7d) events: wipes prior 3 non-event messages + 1 event + r_old_q's batch_messages!
            purged = store.purge_expired_events(now_epoch=now_ep)
            self.assertEqual(purged, 4)

            # Default include_triage_content=False omits reader_text & reply_preview, yet preserves prior_7d delta!
            # Prior 7d had 3 non-event messages (2 + r_old_q), current 7d has 6 -> delta = (6-3)/3*100 = 100.0%
            anon = store.dashboard_admin_analytics(now_epoch=now_ep)
            self.assertEqual(anon["inbound_7d_total"], 6)
            self.assertEqual(anon["inbound_all_total"], 9)
            self.assertEqual(anon["inbound_delta_pct"], 100.0)
            # Both decision_case_followup and fallback_case_followup map to staff_fallback
            self.assertEqual(anon["routing_7d"]["staff_fallback"], 2)
            self.assertEqual(anon["routing_7d"]["other"], 0)
            self.assertNotIn("reader_text", anon["recent_triage_runs"][0])
            self.assertNotIn("reply_preview", anon["recent_triage_runs"][0])

            # include_triage_content=True AND get_triage_run() fall back to merge_batches.merged_text after batch_messages purge!
            full = store.dashboard_admin_analytics(now_epoch=now_ep, include_triage_content=True)
            self.assertEqual(full["recent_triage_runs"][0]["reader_text"], "已归档批次原文")
            self.assertEqual(full["recent_triage_runs"][0]["reply_preview"], "降级追加")
            single = store.get_triage_run(run_id)
            assert single is not None
            self.assertEqual(single["reader_text"], "已归档批次原文")

    def test_notifications_pagination_cursor_never_skips_overflow_items(self):
        clock = FakeClock(1_800_000_000.0)
        with SupportStore(self.db_path, clock=clock) as store:
            boot = store.poll_manual_reply_notifications(after_id=None)
            self.assertFalse(boot["has_more"])
            cursor = boot["latest_id"]

            created_ids = []
            for idx in range(5):
                clock.advance(1)
                c = store.create_staff_case(
                    account_id="gh_lib",
                    reader_id=f"o_notif_{idx}",
                    summary=f"工单 {idx}",
                    latest_message=f"内容 {idx}",
                )
                created_ids.append(c.case_id)

            seen_case_ids: list[int] = []
            page1 = store.poll_manual_reply_notifications(after_id=cursor, limit=2)
            self.assertTrue(page1["has_more"])
            self.assertEqual(len(page1["items"]), 2)
            self.assertEqual(page1["latest_id"], page1["items"][-1]["notification_id"])
            seen_case_ids.extend(item["case_id"] for item in page1["items"])

            page2 = store.poll_manual_reply_notifications(after_id=page1["latest_id"], limit=2)
            self.assertTrue(page2["has_more"])
            self.assertEqual(len(page2["items"]), 2)
            self.assertEqual(page2["latest_id"], page2["items"][-1]["notification_id"])
            seen_case_ids.extend(item["case_id"] for item in page2["items"])

            page3 = store.poll_manual_reply_notifications(after_id=page2["latest_id"], limit=2)
            self.assertFalse(page3["has_more"])
            self.assertEqual(len(page3["items"]), 1)
            seen_case_ids.extend(item["case_id"] for item in page3["items"])

            self.assertEqual(seen_case_ids, created_ids)
            page4 = store.poll_manual_reply_notifications(after_id=page3["latest_id"], limit=2)
            self.assertFalse(page4["has_more"])
            self.assertEqual(page4["items"], [])

if __name__ == "__main__":
    unittest.main()
