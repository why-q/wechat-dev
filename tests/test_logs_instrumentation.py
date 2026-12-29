"""End-to-end tests for structured 4-level backend logging instrumentation and privacy redaction."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import tempfile
from threading import Event
import unittest
from unittest.mock import patch
from support_backend.db import SupportStore
from support_backend.decision_client import DecisionAnswer
from support_backend.filters import classify_message
from support_backend.knowledge import Tier2KnowledgeResponder
from support_backend.pipeline import SupportPipeline
from support_backend.responder import SupportResponder
from support_backend.runtime_logs import attach_log_store, detach_log_store, mask_reader_id
from support_backend.schema import FlushOutcome

if __package__:
    from tests._logs_instrumentation_fixtures import (
        _FakeClock,
        _LogsInstrumentationFlowTestsSupport,
        _StubDecisionClient,
        _StubNode,
        _StubRetrievedItem,
        _StubRetriever,
        _build_two_candidate_router,
        _dump_all_logs_text,
        _sample_catalog,
    )
else:
    from _logs_instrumentation_fixtures import (
        _FakeClock,
        _LogsInstrumentationFlowTestsSupport,
        _StubDecisionClient,
        _StubNode,
        _StubRetrievedItem,
        _StubRetriever,
        _build_two_candidate_router,
        _dump_all_logs_text,
        _sample_catalog,
    )

class LogsInstrumentationFlowTests(_LogsInstrumentationFlowTestsSupport):
    def test_async_triage_log_does_not_block_loop_and_waits_for_write(self) -> None:
        for cancellation_count in (0, 1, 2):
            with self.subTest(cancellation_count=cancellation_count), tempfile.TemporaryDirectory() as tmpdir:
                store = SupportStore(Path(tmpdir) / "support.db", merge_enabled=False, defer_case_routing_to_triage=True)
                try:
                    question = "开馆时间"
                    incoming = store.ingest_event(
                        {"to_user": "gh_lib", "from_user": "test-reader", "msg_type": "text", "content": question},
                        classify_message("text", question),
                    )
                    self.assertIsNotNone(incoming.batch)
                    outcome = FlushOutcome(
                        batch=incoming.batch, event_seqs=(incoming.seq,), route_stage="ready_for_triage",
                    )
                    responder = SupportResponder(store=store, preset_catalog=_sample_catalog())

                    async def run() -> None:
                        loop = asyncio.get_running_loop()
                        writing = asyncio.Event()
                        allow_write = Event()
                        loop_blocked = Event()
                        record_system_log = store.record_system_log

                        def pause_write(**entry):
                            if entry["event"] == "tier1a.exact_alias":
                                loop.call_soon_threadsafe(writing.set)
                                if not allow_write.wait(timeout=1.0):
                                    loop_blocked.set()
                            return record_system_log(**entry)

                        with patch.object(store, "record_system_log", side_effect=pause_write):
                            triage = asyncio.create_task(responder.triage(outcome))
                            try:
                                await asyncio.wait_for(writing.wait(), timeout=2.0)
                                self.assertFalse(loop_blocked.is_set(), "log write blocked the event loop")
                                for _ in range(cancellation_count):
                                    triage.cancel()
                                    await asyncio.sleep(0)
                                self.assertFalse(triage.done(), "triage finished before its log write")
                            finally:
                                allow_write.set()
                            if cancellation_count:
                                with self.assertRaises(asyncio.CancelledError):
                                    await triage
                            else:
                                self.assertEqual((await triage).stage_path, "exact_alias")

                        logs = store.query_system_logs(batch_id=outcome.batch.batch_id, order="asc")["items"]
                        self.assertEqual([log.event for log in logs], ["triage.start", "tier1a.exact_alias"])

                    asyncio.run(run())
                finally:
                    store.close()

    def test_end_to_end_flows_tier1a_tier2_and_staff_fallback_with_privacy_redaction(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            store = SupportStore(root / "support.db", merge_enabled=False, defer_case_routing_to_triage=True)
            attach_log_store(store)
            try:
                sent_messages: list[tuple[str, str]] = []

                def fake_send(to_user: str, text: str) -> dict[str, object]:
                    sent_messages.append((to_user, text))
                    return {"ok": True, "errcode": 0, "errmsg": "ok", "duration_ms": 28, "mode": "direct_https"}

                # Fake Tier 2 responder backed by real Tier2KnowledgeResponder.query() logic + failover chat router.
                chat_calls = {"n": 0}

                def failover_chat_caller(resolved, messages, **kwargs) -> str:
                    chat_calls["n"] += 1
                    if resolved.id == "m_chat_1":
                        raise TimeoutError("primary timed out")
                    return json.dumps(
                        {
                            "outcome": "answered",
                            "source_index": 1,
                            "short_conclusion": "本科生可一次借阅 20 册图书，借期 30 天。",
                            "answer": "本科生可一次借阅 20 册图书，借期 30 天。",
                        },
                        ensure_ascii=False,
                    )

                router = _build_two_candidate_router(root, chat_caller=failover_chat_caller)
                real_tier2 = Tier2KnowledgeResponder.__new__(Tier2KnowledgeResponder)
                real_tier2._lock = __import__("threading").Lock()
                real_tier2._model_router = router
                real_tier2._env = {}
                real_tier2._embed_model = object()
                real_tier2._embed_signature = ()
                real_tier2._router_version = router.registry.version
                real_tier2._timeout_seconds = 10.0
                real_tier2.top_k = 4
                real_tier2.min_score = 0.2
                real_tier2.long_threshold = 220
                real_tier2._llm = None
                real_tier2._retriever = _StubRetriever(
                    [
                        _StubRetrievedItem(
                            node=_StubNode(
                                text="本科生可借阅 20 册普通图书，借期 30 天。",
                                metadata={
                                    "doc_title": "借阅规则",
                                    "section_title": "借阅册数与期限",
                                    "source": "https://www.lib.stu.edu.cn/rules",
                                    "header_path": "/借阅规则/借阅册数与期限/",
                                },
                            ),
                            score=0.88,
                        )
                    ]
                )

                def decision_handler(state, questions):
                    q = state["question"]
                    if "扣费异常" in q:
                        return {
                            "route": DecisionAnswer("staff_action", 0.94),
                            "preset_id": DecisionAnswer("none", 0.95),
                        }, 45
                    return {
                        "route": DecisionAnswer("public_qa", 0.91),
                        "preset_id": DecisionAnswer("none", 0.89),
                    }, 38

                responder = SupportResponder(
                    store=store,
                    preset_catalog=_sample_catalog(),
                    decision_client=_StubDecisionClient(decision_handler),
                    knowledge_responder=real_tier2,
                )
                pipeline = SupportPipeline(
                    store,
                    send_text_fn=fake_send,
                    auto_reply_enabled=True,
                    auto_reply_allowlist={"o_secret_vip_reader_1", "o_secret_vip_reader_2"},
                    gray_enroll_keyword="SECRET_GRAY_KW_7788",
                    triage_fn=responder.triage,
                )
                pipeline.commit_handler = lambda outcome, plan: responder.apply_committed_plan(
                    outcome, plan, deliver_reply_fn=pipeline.deliver_reply
                )

                async def run_flows() -> tuple[tuple[int, int], tuple[int, int], tuple[int, int]]:
                    await pipeline.start()
                    try:
                        # Flow 1: Tier 1a exact alias (live sent)
                        p1 = {
                            "to_user": "gh_lib",
                            "from_user": "o_secret_vip_reader_1",
                            "msg_type": "text",
                            "msg_id": "m_t1a_1",
                            "content": "开馆时间？",
                        }
                        r1 = pipeline.ingest_sync(p1)
                        await pipeline.process_ingest_side_effects(r1, p1)
                        await pipeline.wait_for_idle(timeout=3.0)

                        # Flow 2: Tier 1b decision -> Tier 2 RAG (with LLM candidate failover)
                        p2 = {
                            "to_user": "gh_lib",
                            "from_user": "o_secret_vip_reader_2",
                            "msg_type": "text",
                            "msg_id": "m_t2_1",
                            "content": "本科生最多可以借几本书秘密文本A？",
                        }
                        r2 = pipeline.ingest_sync(p2)
                        await pipeline.process_ingest_side_effects(r2, p2)
                        await pipeline.wait_for_idle(timeout=3.0)

                        # Flow 3: Staff action fallback -> case created + shadow outbound (reader not in allowlist)
                        p3 = {
                            "to_user": "gh_lib",
                            "from_user": "o_secret_shadow_reader_3",
                            "msg_type": "text",
                            "msg_id": "m_staff_1",
                            "content": "我账号扣费异常需要查一下秘密文本B",
                        }
                        r3 = pipeline.ingest_sync(p3)
                        await pipeline.process_ingest_side_effects(r3, p3)
                        await pipeline.wait_for_idle(timeout=3.0)

                        assert r1.batch is not None and r2.batch is not None and r3.batch is not None
                        return (
                            (r1.seq, r1.batch.batch_id),
                            (r2.seq, r2.batch.batch_id),
                            (r3.seq, r3.batch.batch_id),
                        )
                    finally:
                        await pipeline.stop()

                (seq1, batch1), (seq2, batch2), (seq3, batch3) = asyncio.run(run_flows())

                # Verify Flow 1 (Tier 1a exact alias, immediate mode runs triage before generation commit)
                f1_info = store.query_system_logs(batch_id=batch1, level="info", order="asc")["items"]
                f1_info_events = [x.event for x in f1_info]
                self.assertEqual(
                    f1_info_events,
                    ["filter.classified", "tier1a.exact_alias", "batch.flushed", "outbound.sent"],
                )
                self.assertEqual(f1_info[0].flow_stage, "Filter → 进入提问队列")
                self.assertEqual(f1_info[1].flow_stage, "Tier 1a 别名 → 固定答案直返")
                self.assertEqual(f1_info[2].flow_stage, "队列 → 提交分诊")
                self.assertEqual(f1_info[3].flow_stage, "自动回复 → 微信出站成功")
                self.assertEqual(f1_info[3].duration_ms, 28)

                f1_debug = store.query_system_logs(batch_id=batch1, level="debug", order="asc")["items"]
                f1_debug_events = {x.event for x in f1_debug}
                self.assertTrue({"ingest.detail", "triage.start", "triage.committed", "outbound.gate"}.issubset(f1_debug_events))
                self.assertGreaterEqual(store.query_system_logs(seq=seq1)["total"], 7)

                # Verify Flow 2 (Tier 1b -> Tier 2 RAG + LLM failover)
                f2_info = store.query_system_logs(batch_id=batch2, level="info", order="asc")["items"]
                self.assertEqual(
                    [x.event for x in f2_info],
                    ["filter.classified", "tier1b.decided", "tier2.completed", "batch.flushed", "outbound.sent"],
                )
                self.assertIn("Tier 2 RAG", f2_info[1].flow_stage)
                self.assertEqual(f2_info[2].flow_stage, "Tier 2 RAG → 知识库作答")

                f2_debug_events = {x.event for x in store.query_system_logs(batch_id=batch2, level="debug")["items"]}
                self.assertTrue({"ingest.detail", "triage.start", "tier1a.alias_miss", "tier1b.detail", "tier2.start", "outbound.gate"}.issubset(f2_debug_events))

                # Tier2KnowledgeResponder & UnifiedModelRouter logs persisted via attached store
                all_events = {x.event for x in store.query_system_logs(limit=200)["items"]}
                self.assertTrue({"tier2.retrieved", "tier2.synthesized", "llm.candidate_failed", "llm.failover_ok", "llm.call_ok"}.issubset(all_events))
                retrieved_entry = store.query_system_logs(component="tier2", q="tier2.retrieved")["items"][0]
                self.assertEqual(retrieved_entry.detail["passed_count"], 1)
                self.assertEqual(retrieved_entry.detail["candidates"][0]["section_title"], "借阅册数与期限")

                # Verify Flow 3 (Fallback -> staff case + shadow mode)
                f3_info = store.query_system_logs(batch_id=batch3, level="info", order="asc")["items"]
                self.assertEqual(
                    [x.event for x in f3_info],
                    [
                        "filter.classified",
                        "tier1b.decided",
                        "triage.routed",
                        "batch.flushed",
                        "case.transition",
                        "outbound.shadow",
                    ],
                )
                case_entry = [x for x in f3_info if x.event == "case.transition"][0]
                self.assertIsNotNone(case_entry.case_id)
                self.assertEqual(case_entry.flow_stage, "工单流转 → 创建馆员待办")
                shadow_entry = f3_info[-1]
                self.assertEqual(shadow_entry.case_id, case_entry.case_id)
                self.assertEqual(shadow_entry.seq, seq3)
                self.assertEqual(shadow_entry.flow_stage, "自动回复 → 影子模式留存")

                # Queryable by case_id and seq
                case_logs = store.query_system_logs(case_id=case_entry.case_id)["items"]
                self.assertTrue({"case.transition", "outbound.shadow"}.issubset({x.event for x in case_logs}))

                # Strict privacy check across EVERY persisted log row
                every_log = store.query_system_logs(limit=200)["items"]
                dumped = _dump_all_logs_text(every_log)
                for forbidden in (
                    "o_secret_vip_reader_1",
                    "o_secret_vip_reader_2",
                    "o_secret_shadow_reader_3",
                    "开馆时间？",
                    "秘密文本A",
                    "秘密文本B",
                    "SECRET_GRAY_KW_7788",
                    "sk-secret-chat-key-9999",
                    "sk-secret-decision-key-8888",
                ):
                    self.assertNotIn(forbidden, dumped)
                # Hashed reader correlation IS present
                self.assertIn(mask_reader_id("o_secret_vip_reader_1"), dumped)
                self.assertEqual(len(sent_messages), 2)
            finally:
                detach_log_store(store)
                store.close()

            # Also verify debounce mode (`merge_enabled=True`) produces `filter.classified` -> `batch.flushed` -> `tier1a.exact_alias` -> `outbound.shadow`
            clock = _FakeClock()
            deb_store = SupportStore(root / "debounce.db", clock=clock, merge_enabled=True, quiet_seconds=1.0)
            try:
                deb_responder = SupportResponder(store=deb_store, preset_catalog=_sample_catalog())
                deb_pipeline = SupportPipeline(
                    deb_store,
                    auto_reply_enabled=False,
                    triage_fn=deb_responder.triage,
                )
                deb_pipeline.commit_handler = lambda outcome, plan: deb_responder.apply_committed_plan(
                    outcome, plan, deliver_reply_fn=deb_pipeline.deliver_reply
                )

                async def run_debounce() -> int:
                    p = {
                        "to_user": "gh_lib",
                        "from_user": "o_deb_reader_1",
                        "msg_type": "text",
                        "msg_id": "m_deb_1",
                        "content": "几点开门",
                    }
                    r = deb_pipeline.ingest_sync(p)
                    clock.advance(2.0)
                    await deb_pipeline.flush_due_now()
                    assert r.batch is not None
                    return r.batch.batch_id

                deb_batch_id = asyncio.run(run_debounce())
                deb_info = deb_store.query_system_logs(batch_id=deb_batch_id, level="info", order="asc")["items"]
                self.assertEqual(
                    [x.event for x in deb_info],
                    ["filter.classified", "batch.flushed", "tier1a.exact_alias", "outbound.shadow"],
                )
            finally:
                deb_store.close()

if __name__ == "__main__":
    from test_logs_instrumentation_warning_and_error_paths import LogsInstrumentationFlowTestsWarningAndErrorPaths as _LogsInstrumentationFlowTestsWarningAndErrorPaths
    from test_logs_instrumentation_rag_and_maintenance import LogsInstrumentationFlowTestsRagAndMaintenance as _LogsInstrumentationFlowTestsRagAndMaintenance
    from test_logs_instrumentation_cross_component_delivery import LogsInstrumentationFlowTestsCrossComponentDelivery as _LogsInstrumentationFlowTestsCrossComponentDelivery
    unittest.main()
