from __future__ import annotations

def _sample_analytics() -> dict:
    return {
        "snapshot_at_utc8": "2026-11-28 16:20",
        "open_emergency": [
            {
                "case_id": 101,
                "case_kind": "emergency",
                "summary": "电梯内有人受困",
                "latest_message": "三楼东侧电梯突然停电困住两位读者",
                "created_at_utc8": "2026-11-28 16:08",
                "created_hm": "16:08",
                "wait_minutes": 12,
                "reader_id": "o_secret_emg_openid_999",
                "messages": [
                    {
                        "sender_role": "reader",
                        "content": "三楼东侧电梯突然停电困住两位读者",
                        "created_hm": "16:08",
                    }
                ],
            }
        ],
        "open_todo": [
            {
                "case_id": 201,
                "case_kind": "staff_todo",
                "summary": "预约书到馆后如何领取",
                "latest_message": "收到到馆通知后，可以请同事代取吗？",
                "created_at_utc8": "2026-11-28 14:19",
                "created_hm": "14:19",
                "wait_minutes": 121,
                "reader_id": "o_secret_todo_openid_201",
                "messages": [
                    {
                        "sender_role": "reader",
                        "content": "收到到馆通知后，可以请同事代取吗？",
                        "created_hm": "14:19",
                    },
                    {
                        "sender_role": "staff",
                        "content": "请携带双方证件到总服务台。",
                        "created_hm": "14:25",
                    },
                ],
            },
            {
                "case_id": 202,
                "case_kind": "staff_todo",
                "summary": "馆际互借到书通知",
                "latest_message": "请问馆际互借的书到了怎么通知？",
                "created_at_utc8": "2026-11-28 15:37",
                "created_hm": "15:37",
                "wait_minutes": 43,
                "messages": [
                    {
                        "sender_role": "reader",
                        "content": "请问馆际互借的书到了怎么通知？",
                        "created_hm": "15:37",
                    }
                ],
            },
            {
                "case_id": 203,
                "case_kind": "staff_todo",
                "summary": "借阅证补办材料",
                "latest_message": "学生证丢了补办要什么？",
                "created_at_utc8": "2026-11-28 16:14",
                "created_hm": "16:14",
                "wait_minutes": 6,
                "messages": [],
            },
        ],
        "open_counts": {"total": 4, "emergency": 1, "staff_todo": 3},
        "wait_buckets": {"emergency": 1, "over_60m": 1, "m30_60": 1, "under_30m": 1},
        "longest_wait": {"minutes": 121, "created_hm": "14:19", "summary": "预约书到馆后如何领取"},
        "today_stats": {"created": 19, "closed": 12, "close_rate_pct": 63.2},
        "response_stats": {
            "avg_minutes": 24,
            "recent_durations": [18, 22, 15, 29, 31, 24],
            "sample_count": 6,
            "scope": "recent",
        },
        "latency_buckets": {
            "le_10m": 3,
            "m10_20": 4,
            "m20_30": 3,
            "gt_30m": 2,
            "total": 12,
            "within_30m_pct": 83,
        },
        "hourly_pace_today": [
            {"hour": 9, "label": "09:00", "created": 1, "closed": 1},
            {"hour": 14, "label": "14:00", "created": 4, "closed": 2},
            {"hour": 16, "label": "16:00", "created": 3, "closed": 1},
        ],
        "recent_closed": [
            {
                "case_id": 300 + i,
                "case_kind": "staff_todo",
                "summary": f"已结咨询 #{i}",
                "closed_at_utc8": f"2026-11-28 15:{10 + i:02d}",
                "resolution_note": f"已在公众号回复 #{i}",
                "duration_minutes": 12 + i,
                "reader_id": f"o_secret_closed_{i}",
            }
            for i in range(8)
        ],
        "recent_feedbacks": [
            {
                "feedback_id": 501,
                "created_at_utc8": "2026-11-28 15:12 UTC+8",
                "content": "建议三楼自习室增加插座",
                "status": "open",
                "staff_note": "已转物业评估",
                "reader_id": "o_secret_fb_openid_501",
            }
        ],
    }
