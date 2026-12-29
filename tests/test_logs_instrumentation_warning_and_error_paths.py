from __future__ import annotations

import asyncio
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import relay_receiver
from support_backend.db import SupportStore
from support_backend.decision_client import DecisionClientError
from support_backend.knowledge import Tier2Result
from support_backend.llm_client import ModelRouterError
from support_backend.model_config import SLOT_TIER2_RAG_CHAT
from support_backend.monitor import HttpProbeResponse, ServiceMonitor
from support_backend.pipeline import SupportPipeline
from support_backend.responder import SupportResponder
from support_backend.runtime_logs import attach_log_store, detach_log_store

if __package__:
    from tests._logs_instrumentation_fixtures import (
        _LogsInstrumentationFlowTestsSupport,
        _StubDecisionClient,
        _StubKnowledgeResponder,
        _async_asgi_request,
        _build_two_candidate_router,
        _dump_all_logs_text,
        _sample_catalog,
    )
else:
    from _logs_instrumentation_fixtures import (
        _LogsInstrumentationFlowTestsSupport,
        _StubDecisionClient,
        _StubKnowledgeResponder,
        _async_asgi_request,
        _build_two_candidate_router,
        _dump_all_logs_text,
        _sample_catalog,
    )

class LogsInstrumentationFlowTestsWarningAndErrorPaths(_LogsInstrumentationFlowTestsSupport):
    def test_warning_paths_decision_timeout_wechat_rejection_and_monitor_degraded(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            store = SupportStore(root / "support.db", merge_enabled=False, defer_case_routing_to_triage=True)
            try:
                def timeout_decision(state, questions):
                    raise DecisionClientError("timeout")

                def reject_send(to_user: str, text: str) -> dict[str, object]:
                    return {
                        "ok": False,
                        "errcode": 45015,
                        "errmsg": f"response out of time limit for {to_user} rid: synthetic-request-99",
                        "duration_ms": 62,
                        "mode": "direct_https",
                    }

                responder = SupportResponder(
                    store=store,
                    preset_catalog=_sample_catalog(),
                    decision_client=_StubDecisionClient(timeout_decision),
                    knowledge_responder=_StubKnowledgeResponder(
                        Tier2Result(
                            outcome="answered",
                            reply_text="自助打印机位于二楼大厅。",
                            section_title="自助打印",
                            source_url="https://www.lib.stu.edu.cn/print",
                        )
                    ),
                )
                pipeline = SupportPipeline(
                    store,
                    send_text_fn=reject_send,
                    auto_reply_enabled=True,
                    triage_fn=responder.triage,
                )
                pipeline.commit_handler = lambda outcome, plan: responder.apply_committed_plan(
                    outcome, plan, deliver_reply_fn=pipeline.deliver_reply
                )

                async def run_warnings() -> int:
                    await pipeline.start()
                    try:
                        payload = {
                            "to_user": "gh_lib",
                            "from_user": "o_warn_reader_99",
                            "msg_type": "text",
                            "msg_id": "m_warn_1",
                            "content": "打印机在哪里",
                        }
                        res = pipeline.ingest_sync(payload)
                        await pipeline.process_ingest_side_effects(res, payload)
                        await pipeline.wait_for_idle(timeout=3.0)
                        assert res.batch is not None
                        return res.batch.batch_id
                    finally:
                        await pipeline.stop()

                batch_id = asyncio.run(run_warnings())

                # Verify ServiceMonitor degraded warning too
                def degraded_http(method: str, url: str, **kwargs):
                    return HttpProbeResponse(
                        status_code=404,
                        body=b"not found",
                        latency_ms=85,
                    )

                monitor = ServiceMonitor(
                    store,
                    env={
                        "SUPPORT_DECISION_BASE_URL": "https://decision.example.com/v1",
                        "SUPPORT_DECISION_API_KEY": "sk-monitor-secret-1234",
                        "SUPPORT_DECISION_MODEL": "decision-model-preview",
                    },
                    http_request_fn=degraded_http,
                    enabled=False,
                )
                asyncio.run(monitor.probe_all(mode="light", service_keys=["decision_api"]))

                warnings = store.query_system_logs(level="warning", limit=50)["items"]
                warn_by_event = {x.event: x for x in warnings}
                self.assertIn("tier1b.degraded", warn_by_event)
                self.assertEqual(warn_by_event["tier1b.degraded"].batch_id, batch_id)
                self.assertEqual(warn_by_event["tier1b.degraded"].detail["reason_code"], "timeout")

                self.assertIn("outbound.rejected", warn_by_event)
                self.assertEqual(warn_by_event["outbound.rejected"].batch_id, batch_id)
                self.assertEqual(warn_by_event["outbound.rejected"].detail["errcode"], 45015)
                self.assertEqual(warn_by_event["outbound.rejected"].flow_stage, "微信出站 → 接口拒收")
                self.assertEqual(warn_by_event["outbound.rejected"].detail["reason"], "wechat_api_rejected")
                reply = store.list_outbound_replies(limit=1)[0]
                self.assertEqual(reply["reply_id"], warn_by_event["outbound.rejected"].reply_id)
                self.assertEqual((reply["status"], reply["errcode"], reply["errmsg"]),
                                 ("failed", 45015, "wechat_api_rejected"))

                self.assertIn("monitor.service_degraded", warn_by_event)
                self.assertEqual(warn_by_event["monitor.service_degraded"].detail["service_key"], "decision_api")
                self.assertEqual(warn_by_event["monitor.service_degraded"].flow_stage, "服务监控 → 依赖降级")

                dumped = _dump_all_logs_text(warnings)
                self.assertNotIn("o_warn_reader_99", dumped)
                self.assertNotIn("synthetic-request-99", dumped)
                self.assertNotIn("打印机在哪里", dumped)
                self.assertNotIn("sk-monitor-secret-1234", dumped)
            finally:
                store.close()

    def test_error_paths_llm_exhausted_triage_crash_monitor_down_and_relay_500(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            store = SupportStore(root / "support.db", merge_enabled=False, defer_case_routing_to_triage=True)
            attach_log_store(store)
            try:
                # 1. LLM all-candidates-exhausted
                def failing_chat(resolved, messages, **kwargs):
                    raise RuntimeError("upstream_502")

                router = _build_two_candidate_router(root, chat_caller=failing_chat)
                with self.assertRaises(ModelRouterError):
                    router.chat_text(SLOT_TIER2_RAG_CHAT, [{"role": "user", "content": "hi"}])

                # 2. Triage crash escalation
                def crashing_triage(outcome):
                    raise RuntimeError("triage_exploded token=abc999")

                pipeline = SupportPipeline(store, triage_fn=crashing_triage)

                async def run_crash() -> int:
                    await pipeline.start()
                    try:
                        payload = {
                            "to_user": "gh_lib",
                            "from_user": "o_crash_reader_7",
                            "msg_type": "text",
                            "msg_id": "m_crash_1",
                            "content": "我要投诉机密内容",
                        }
                        res = pipeline.ingest_sync(payload)
                        await pipeline.process_ingest_side_effects(res, payload)
                        await pipeline.wait_for_idle(timeout=3.0)
                        assert res.batch is not None
                        return res.batch.batch_id
                    finally:
                        await pipeline.stop()

                crash_batch_id = asyncio.run(run_crash())

                # 3. ServiceMonitor down
                def down_http(method: str, url: str, **kwargs):
                    return HttpProbeResponse(status_code=503, body=b"unavailable", latency_ms=120)

                monitor = ServiceMonitor(
                    store,
                    env={"WECHAT_CLOUD_HOSTING_URL": "https://cloud.example.com"},
                    http_request_fn=down_http,
                    enabled=False,
                )
                asyncio.run(monitor.probe_all(mode="light", service_keys=["cloud_hosting"]))

                errors = store.query_system_logs(level="error", limit=50)["items"]
                err_by_event = {x.event: x for x in errors}
                self.assertIn("llm.all_failed", err_by_event)
                self.assertEqual(err_by_event["llm.all_failed"].detail["slot"], SLOT_TIER2_RAG_CHAT)
                self.assertEqual(err_by_event["llm.all_failed"].detail["total_candidates"], 2)

                self.assertIn("batch.triage_failed", err_by_event)
                self.assertEqual(err_by_event["batch.triage_failed"].batch_id, crash_batch_id)
                self.assertEqual(err_by_event["batch.triage_failed"].flow_stage, "分诊异常 → 升级人工兜底")
                self.assertNotIn("abc999", json.dumps(err_by_event["batch.triage_failed"].detail))

                self.assertIn("monitor.service_down", err_by_event)
                self.assertEqual(err_by_event["monitor.service_down"].detail["service_key"], "cloud_hosting")
                self.assertEqual(err_by_event["monitor.service_down"].detail["http_status"], 503)

                # Staff escalation case was created despite crash
                self.assertEqual(len(store.list_staff_cases(limit=10)), 1)
            finally:
                detach_log_store(store)
                store.close()

            # 4. Relay HTTP unhandled 500 error + lifespan + /relay/wechat + /relay/send-test
            log_path = root / "relay-events.jsonl"
            db_path = root / "relay-support.db"
            articles_dir = root / "articles"

            async def run_relay_http() -> None:
                auth = {"authorization": "Bearer relay-test-token"}
                with (
                    patch.object(relay_receiver, "_AUTH_TOKEN", "relay-test-token"),
                    patch.object(relay_receiver, "_LOG_PATH", log_path),
                    patch.object(relay_receiver, "_SUPPORT_DB_PATH_RAW", str(db_path)),
                    patch.object(relay_receiver, "_SUPPORT_ARTICLES_DIR_RAW", str(articles_dir)),
                    patch.object(relay_receiver, "_SUPPORT_INDEX_DIR_RAW", str(root / "no_idx")),
                    patch.object(relay_receiver, "_SUPPORT_MONITOR_ENABLED", False),
                    patch.object(relay_receiver, "_SUPPORT_MERGE_ENABLED", False),
                    patch.object(relay_receiver, "_CLOUD_EXPECTED_SOURCE", "cloudbase"),
                    patch.object(
                        relay_receiver._DIRECT_CLIENT,
                        "send_text",
                        side_effect=[
                            {"ok": True, "errcode": 0, "errmsg": "ok", "duration_ms": 15, "mode": "direct_https"},
                            {"ok": False, "errcode": 48001, "errmsg": "api unauthorized", "duration_ms": 18, "mode": "direct_https"},
                        ],
                    ),
                ):
                    async with relay_receiver._lifespan(relay_receiver.app):
                        live_store: SupportStore = relay_receiver.app.state.support_pipeline.store

                        # Cloud header mismatch -> warning
                        c_rej, _, _ = await _async_asgi_request(
                            relay_receiver.app,
                            "POST",
                            "/relay/wechat",
                            body=json.dumps({"msg_type": "text", "from_user": "o_bad", "content": "hi"}).encode("utf-8"),
                            headers=auth,
                        )
                        self.assertEqual(c_rej, 403)

                        # Valid inbound -> wechat.inbound + wechat.inbound.detail (no duplicate!)
                        c_ok, _, _ = await _async_asgi_request(
                            relay_receiver.app,
                            "POST",
                            "/relay/wechat",
                            body=json.dumps(
                                {
                                    "transport": "cloud",
                                    "msg_type": "text",
                                    "msg_id": "relay_m_1",
                                    "from_user": "o_relay_secret_user",
                                    "to_user": "gh_lib",
                                    "content": "秘密测试提问内容",
                                    "wx_headers": {"x-wx-source": "cloudbase"},
                                },
                                ensure_ascii=False,
                            ).encode("utf-8"),
                            headers=auth,
                        )
                        self.assertEqual(c_ok, 200)
                        await relay_receiver.app.state.support_pipeline.wait_for_idle(timeout=3.0)

                        # /relay/send-test ok + rejected
                        c_s1, _, _ = await _async_asgi_request(
                            relay_receiver.app,
                            "POST",
                            "/relay/send-test",
                            body=json.dumps({"seq": 1, "text": "test ok"}).encode("utf-8"),
                            headers=auth,
                        )
                        self.assertEqual(c_s1, 200)
                        c_s2, _, _ = await _async_asgi_request(
                            relay_receiver.app,
                            "POST",
                            "/relay/send-test",
                            body=json.dumps({"seq": 1, "text": "test reject"}).encode("utf-8"),
                            headers=auth,
                        )
                        self.assertEqual(c_s2, 200)

                        # Unhandled 500 inside route -> middleware logs http.unhandled_error without query leak
                        with patch.object(
                            relay_receiver.app.state.relay_store,
                            "recent_events",
                            side_effect=RuntimeError("unexpected_db_boom"),
                        ):
                            c_500, _, raised = await _async_asgi_request(
                                relay_receiver.app,
                                "GET",
                                "/relay/events",
                                query="token=super_secret_query_val",
                                headers=auth,
                            )
                        self.assertEqual(c_500, 500)
                        self.assertIsInstance(raised, RuntimeError)

                        all_logs = live_store.query_system_logs(limit=200)["items"]
                        events = [x.event for x in all_logs]
                        self.assertIn("system.ready", events)
                        self.assertIn("wechat.cloud_header_rejected", events)
                        self.assertEqual(events.count("wechat.inbound"), 1)
                        self.assertEqual(events.count("wechat.inbound.detail"), 1)
                        # Verify legacy stdlib handler did NOT duplicate Relay event accepted
                        self.assertFalse(any(x.event == "stdlib.relay_receiver" and "Relay event accepted" in x.summary for x in all_logs))
                        self.assertIn("send_test.sent", events)
                        self.assertIn("send_test.rejected", events)

                        http_errs = [x for x in all_logs if x.event == "http.unhandled_error"]
                        self.assertEqual(len(http_errs), 1)
                        self.assertEqual(http_errs[0].level, "error")
                        self.assertEqual(http_errs[0].flow_stage, "HTTP 请求 → 未捕获异常")
                        self.assertEqual(http_errs[0].detail["path"], "/relay/events")
                        dumped = _dump_all_logs_text(all_logs)
                        self.assertNotIn("super_secret_query_val", dumped)
                        self.assertNotIn("o_relay_secret_user", dumped)
                        self.assertNotIn("秘密测试提问内容", dumped)

                # Re-open DB after lifespan exit and confirm system.shutdown was persisted
                after_store = SupportStore(db_path)
                try:
                    shutdown_logs = after_store.query_system_logs(component="system", q="system.shutdown")["items"]
                    self.assertEqual(len(shutdown_logs), 1)
                    self.assertEqual(shutdown_logs[0].flow_stage, "系统关闭 → 优雅停机")
                finally:
                    after_store.close()

            asyncio.run(run_relay_http())

if __name__ == "__main__":
    unittest.main()
