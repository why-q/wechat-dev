from __future__ import annotations

import unittest
from typing import Any
from support_backend.schema import SystemLogSnapshot

def _sample_rich_query_result() -> dict[str, Any]:
    return {
        "items": [
            SystemLogSnapshot(
                log_id=104,
                level="error",
                component="outbound",
                event="outbound.send_crashed",
                flow_stage="自动回复 → 微信出站失败",
                summary="微信客服消息发送异常：上游连接超时",
                detail={"errcode": -1, "attempt": 3, "retryable": False},
                seq=88,
                batch_id=18,
                case_id=7,
                reply_id=31,
                trace_id="batch:18",
                duration_ms=5012,
                created_at_epoch=1796100003.456,
                created_at_utc="2026-12-01T04:40:03+00:00",
            ),
            SystemLogSnapshot(
                log_id=103,
                level="warning",
                component="tier1",
                event="tier1.decision_timeout",
                flow_stage="Tier 1b 决策 → Tier 2 RAG 降级",
                summary="决策模型响应超时，已自动降级至 Tier 2 RAG",
                detail={"timeout_ms": 3000, "fallback": "tier2"},
                seq=88,
                batch_id=18,
                trace_id="batch:18",
                duration_ms=3005,
                created_at_epoch=1796100002.125,
                created_at_utc="2026-12-01T04:40:02+00:00",
            ),
            SystemLogSnapshot(
                log_id=102,
                level="info",
                component="tier2",
                event="tier2.rag_answered",
                flow_stage="Tier 1b 决策 → Tier 2 RAG",
                summary="Tier 2 RAG 检索命中 3 段馆藏规则并合成短答复",
                detail={"hits": 3, "top_score": 0.892, "doc": "0.借阅规则.md"},
                seq=88,
                batch_id=18,
                trace_id="batch:18",
                duration_ms=142,
                created_at_epoch=1796100001.089,
                created_at_utc="2026-12-01T04:40:01+00:00",
            ),
            SystemLogSnapshot(
                log_id=101,
                level="debug",
                component="custom_worker",
                event="debug.chunk_scores",
                flow_stage="Tier 2 检索 → 候选重排",
                summary="召回候选分块打分详情",
                detail={"chunks": [{"doc": "a.md", "score": 0.89}]},
                seq=88,
                batch_id=18,
                trace_id="custom-trace-xyz",
                duration_ms=12,
                created_at_epoch=1796100000.004,
                created_at_utc="2026-12-01T04:40:00+00:00",
            ),
        ],
        "total": 4,
        "counts_by_level": {
            "all": 4,
            "info": 1,
            "debug": 1,
            "warning": 1,
            "error": 1,
        },
        "counts_24h": {
            "all": 120,
            "info": 80,
            "debug": 30,
            "warning": 8,
            "error": 2,
        },
        "component_counts": {
            "outbound": 10,
            "tier1": 25,
            "tier2": 40,
            "custom_worker": 3,
        },
        "latest_log_id": 104,
        "has_more": False,
    }

class _DashboardLogsRenderTestsSupport(unittest.TestCase):
    pass
