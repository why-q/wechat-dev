from __future__ import annotations

import asyncio
import base64
import tempfile
import unittest
from pathlib import Path
from fastapi import FastAPI
from support_backend.dashboard import create_dashboard_router
from support_backend.db import SupportStore
from support_backend.pipeline import SupportPipeline

try:
    from tests.test_app import _ASGIClient
except ImportError:
    from test_app import _ASGIClient

_PUBLIC_ORIGIN = "https://dashboard.example.test"

def _basic_header(username: str, password: str) -> str:
    encoded = base64.b64encode(f"{username}:{password}".encode("utf-8")).decode("ascii")
    return f"Basic {encoded}"

class _HttpsASGIClient(_ASGIClient):
    def https_request(
        self,
        method: str,
        path: str,
        *,
        query: str = "",
        body: bytes = b"",
        headers: dict[str, str] | None = None,
        scheme: str = "https",
    ):
        response_start: dict = {}
        response_body = bytearray()
        sent = False
        req_headers = [
            (b"host", b"dashboard.example.test"),
            *[(k.lower().encode("ascii"), v.encode("utf-8")) for k, v in (headers or {}).items()],
        ]
        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "method": method,
            "scheme": scheme,
            "path": path,
            "raw_path": path.encode("ascii"),
            "query_string": query.encode("ascii"),
            "root_path": "",
            "headers": req_headers,
            "client": ("127.0.0.1", 12345),
            "server": ("dashboard.example.test", 443 if scheme == "https" else 80),
            "state": {},
        }

        async def receive():
            nonlocal sent
            if sent:
                return {"type": "http.disconnect"}
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}

        async def send(message):
            if message["type"] == "http.response.start":
                response_start["status"] = message["status"]
                response_start["headers"] = {
                    k.decode("latin1").lower(): v.decode("latin1")
                    for k, v in message["headers"]
                }
            elif message["type"] == "http.response.body":
                response_body.extend(message.get("body", b""))

        asyncio.run(self.application(scope, receive, send))
        return response_start["status"], response_start["headers"], bytes(response_body)

class _DashboardLogsRoutesTestSupport(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmpdir.name)
        self.now_epoch = 1_796_100_000.0
        self.store = SupportStore(self.tmp / "support.db", clock=lambda: self.now_epoch)
        self.pipeline = SupportPipeline(self.store, auto_reply_enabled=False)

        self.app = FastAPI()
        self.app.state.support_pipeline = self.pipeline
        self.app.include_router(
            create_dashboard_router(
                public_origin=_PUBLIC_ORIGIN,
                admin_password="admin-pass-strong-123",
                librarian_password="lib-pass-strong-456",
            )
        )
        self.client = _HttpsASGIClient(self.app)
        self.admin_headers = {"Authorization": _basic_header("admin", "admin-pass-strong-123")}
        self.lib_headers = {"Authorization": _basic_header("librarian", "lib-pass-strong-456")}
        self.admin_post_headers = {
            **self.admin_headers,
            "Origin": _PUBLIC_ORIGIN,
            "Sec-Fetch-Site": "same-origin",
            "Content-Type": "application/x-www-form-urlencoded",
        }

    def tearDown(self) -> None:
        self.store.close()
        self._tmpdir.cleanup()

    def _seed_sample_logs(self) -> dict[str, int]:
        # 1. Old (> 8 days) info log
        old_info = self.store.record_system_log(
            level="info",
            component="relay",
            event="relay.old_msg",
            flow_stage="微信入站 → 历史留存",
            summary="八天前的入站记录",
            created_at_epoch=self.now_epoch - 8 * 24 * 3600.0,
        )
        # 2. Old (> 4 days) debug log (expired under 3d debug retention)
        old_debug = self.store.record_system_log(
            level="debug",
            component="tier2",
            event="tier2.old_chunks",
            flow_stage="Tier 2 检索 → 召回详情",
            summary="四天前的调试详情",
            detail={"chunks": 5},
            created_at_epoch=self.now_epoch - 4 * 24 * 3600.0,
        )
        # 3. Recent (2h ago) debug log for batch 18
        recent_debug = self.store.record_system_log(
            level="debug",
            component="tier1",
            event="tier1.scores",
            flow_stage="Tier 1b 决策 → 置信度细节",
            summary="批次 18 置信度细粒度详情",
            detail={"confidence": 0.41},
            seq=501,
            batch_id=18,
            trace_id="batch:18",
            duration_ms=22,
            created_at_epoch=self.now_epoch - 2 * 3600.0,
        )
        # 4. Recent (30m ago) info log for batch 18
        recent_info = self.store.record_system_log(
            level="info",
            component="tier2",
            event="tier2.rag_ok",
            flow_stage="Tier 1b 决策 → Tier 2 RAG",
            summary="批次 18 命中开馆时间规则",
            detail={"doc": "0.开馆时间.md", "hits": 2},
            seq=501,
            batch_id=18,
            trace_id="batch:18",
            duration_ms=145,
            created_at_epoch=self.now_epoch - 1800.0,
        )
        # 5. Recent (10m ago) warning log
        recent_warn = self.store.record_system_log(
            level="warning",
            component="outbound",
            event="outbound.rejected",
            flow_stage="自动回复 → 微信拒收",
            summary="微信客服接口返回 45015 超出 48h 交互窗口",
            detail={"errcode": 45015},
            seq=502,
            case_id=9,
            reply_id=77,
            trace_id="case:9",
            duration_ms=98,
            created_at_epoch=self.now_epoch - 600.0,
        )
        # 6. Recent (2m ago) error log
        recent_err = self.store.record_system_log(
            level="error",
            component="llm",
            event="llm.all_failed",
            flow_stage="模型路由 → 候选耗尽",
            summary="RAG 合成槽位主备模型全部调用失败",
            detail={"slot": "rag_llm", "attempts": 3},
            seq=503,
            batch_id=19,
            case_id=10,
            trace_id="batch:19",
            duration_ms=4200,
            created_at_epoch=self.now_epoch - 120.0,
        )
        return {
            "old_info": old_info.log_id,
            "old_debug": old_debug.log_id,
            "recent_debug": recent_debug.log_id,
            "recent_info": recent_info.log_id,
            "recent_warn": recent_warn.log_id,
            "recent_err": recent_err.log_id,
        }
