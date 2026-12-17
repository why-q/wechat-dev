"""End-to-end tests for structured 4-level backend logging instrumentation and privacy redaction."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import json
import os
from pathlib import Path
import tempfile
from threading import Event
import unittest
from unittest.mock import patch

os.environ.setdefault("WECHAT_TOKEN", "test-only-token")

import relay_receiver
from support_backend.db import SupportStore
from support_backend.decision_client import DecisionAnswer, DecisionClientError
from support_backend.filters import classify_message
from support_backend.knowledge import Tier2KnowledgeResponder, Tier2Result
from support_backend.llm_client import ModelRouterError, UnifiedModelRouter
from support_backend.model_config import (
    ModelConfig,
    ModelRegistry,
    ModelsConfig,
    ProviderConfig,
    SLOT_TIER1_DECISION,
    SLOT_TIER2_RAG_CHAT,
    SlotConfig,
)
from support_backend.monitor import HttpProbeResponse, ServiceMonitor
from support_backend.pipeline import SupportPipeline
from support_backend.presets import PresetCatalog, PresetDocument
from support_backend.rag_pipeline import RagPromotionManager
from support_backend.responder import SupportResponder
from support_backend.runtime_logs import (
    attach_log_store,
    detach_log_store,
    mask_reader_id,
)
from support_backend.schema import FlushOutcome


async def _async_asgi_request(
    application,
    method: str,
    path: str,
    *,
    query: str = "",
    body: bytes = b"",
    headers: dict[str, str] | None = None,
    scheme: str = "http",
) -> tuple[int, str, BaseException | None]:
    raw_headers = [
        (key.lower().encode("latin-1"), value.encode("latin-1"))
        for key, value in (headers or {}).items()
    ]
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": scheme,
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": query.encode("latin-1"),
        "headers": raw_headers,
        "client": ("127.0.0.1", 12345),
        "server": ("127.0.0.1", 443 if scheme == "https" else 80),
        "state": {},
    }
    delivered = False
    status_code = 500
    chunks: list[bytes] = []
    raised: BaseException | None = None

    async def receive():
        nonlocal delivered
        if delivered:
            return {"type": "http.disconnect"}
        delivered = True
        return {"type": "http.request", "body": body, "more_body": False}

    async def send(message):
        nonlocal status_code
        if message["type"] == "http.response.start":
            status_code = message["status"]
        elif message["type"] == "http.response.body":
            chunks.append(message.get("body", b""))

    try:
        await application(scope, receive, send)
    except BaseException as exc:
        raised = exc
    return status_code, b"".join(chunks).decode("utf-8"), raised


class _FakeClock:
    def __init__(self, start: float = 1_764_600_000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += seconds
        return self.now


class _StubDecisionClient:
    def __init__(self, handler) -> None:
        self._handler = handler

    def evaluate(self, *, state, questions):
        return self._handler(state, questions)


class _StubKnowledgeResponder:
    def __init__(self, result: Tier2Result) -> None:
        self._result = result

    def query(self, question: str, *, clarification_context: str = "", allow_clarify: bool = True) -> Tier2Result:
        return self._result


@dataclass
class _StubNode:
    text: str
    metadata: dict[str, str]

    def get_content(self) -> str:
        return self.text


@dataclass
class _StubRetrievedItem:
    node: _StubNode
    score: float


class _StubRetriever:
    def __init__(self, items: list[_StubRetrievedItem]) -> None:
        self._items = items

    def retrieve(self, query: str) -> list[_StubRetrievedItem]:
        return list(self._items)


def _dump_all_logs_text(items) -> str:
    parts: list[str] = []
    for item in items:
        parts.append(item.summary)
        parts.append(item.flow_stage)
        parts.append(item.event)
        parts.append(item.trace_id)
        parts.append(json.dumps(item.detail, ensure_ascii=False))
    return "\n".join(parts)


def _sample_catalog() -> PresetCatalog:
    return PresetCatalog(
        [
            PresetDocument(
                preset_id="opening_hours",
                title="图书馆开闭馆时间",
                aliases=("开馆时间", "几点开门"),
                applicability="查询图书馆日常开闭馆时间",
                body="桑浦山与东海岸校区图书馆每日 08:00-22:30 开放。",
                source_path=Path("1. 开闭馆时间.md"),
            )
        ]
    )


def _build_two_candidate_router(
    tmp_path: Path,
    *,
    chat_caller=None,
    systemone_caller=None,
) -> UnifiedModelRouter:
    cfg = ModelsConfig(
        providers=(
            ProviderConfig(
                id="p_chat",
                name="Chat Provider",
                protocol="openai_chat",
                base_url="https://api.example.com/v1",
                api_key="sk-secret-chat-key-9999",
            ),
            ProviderConfig(
                id="p_sys1",
                name="SystemOne Provider",
                protocol="systemone",
                base_url="https://decision.example.com/v1",
                api_key="sk-secret-decision-key-8888",
            ),
        ),
        models=(
            ModelConfig(id="m_chat_1", name="Chat Primary", provider_id="p_chat", model_name="gpt-a", capabilities=("chat",)),
            ModelConfig(id="m_chat_2", name="Chat Backup", provider_id="p_chat", model_name="gpt-b", capabilities=("chat",)),
            ModelConfig(id="m_sys_1", name="Dec Primary", provider_id="p_sys1", model_name="sys1-a", capabilities=("decision",)),
        ),
        slots={
            SLOT_TIER2_RAG_CHAT: SlotConfig(primary="m_chat_1", fallbacks=("m_chat_2",)),
            SLOT_TIER1_DECISION: SlotConfig(primary="m_sys_1", fallbacks=("m_chat_2",)),
        },
    )
    reg = ModelRegistry(tmp_path / "models.json")
    reg.save_config(cfg)
    return UnifiedModelRouter(
        reg,
        chat_caller=chat_caller,
        systemone_caller=systemone_caller,
    )


class LogsInstrumentationFlowTests(unittest.TestCase):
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

            # 4. Relay HTTP unhandled 500 error + lifespan + /relay/wechat + /relay/send-test + /relay/articles/ingest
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

                        # /relay/articles/ingest success + corrupt manifest
                        c_a1, _, _ = await _async_asgi_request(
                            relay_receiver.app,
                            "POST",
                            "/relay/articles/ingest",
                            body=json.dumps(
                                {
                                    "articles": [
                                        {
                                            "title": "开馆通知",
                                            "url": "https://mp.weixin.qq.com/s/test1",
                                            "content_html": "<p>测试正文内容足够长度</p>",
                                        }
                                    ]
                                },
                                ensure_ascii=False,
                            ).encode("utf-8"),
                            headers=auth,
                        )
                        self.assertEqual(c_a1, 200)
                        (articles_dir / "manifest.json").write_text("{corrupt", encoding="utf-8")
                        c_a2, _, _ = await _async_asgi_request(
                            relay_receiver.app,
                            "POST",
                            "/relay/articles/ingest",
                            body=json.dumps({"articles": []}).encode("utf-8"),
                            headers=auth,
                        )
                        self.assertEqual(c_a2, 503)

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
                        self.assertIn("articles.ingested", events)
                        self.assertIn("articles.manifest_corrupt", events)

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

    def test_rag_pipeline_logs_promote_rebuild_and_corrupt_manifest(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            store = SupportStore(root / "support.db")
            attach_log_store(store)
            try:
                corpus_dir = root / "corpus"
                dyn_dir = root / "dyn_corpus"
                idx_dir = root / "runtime_idx"
                staged_dir = root / "staged"
                for d in (corpus_dir, dyn_dir, idx_dir, staged_dir):
                    d.mkdir(parents=True, exist_ok=True)
                (staged_dir / "notice.md").write_text(
                    "---\ntitle: 寒假开馆安排\nsource: https://mp.weixin.qq.com/s/winter\n---\n\n寒假期间桑浦山校区图书馆每日 08:30-17:30 开放阅览室。\n",
                    encoding="utf-8",
                )

                mgr = RagPromotionManager(
                    corpus_dir=corpus_dir,
                    dynamic_corpus_dir=dyn_dir,
                    runtime_index_dir=idx_dir,
                    staged_dir=staged_dir,
                    build_index_fn=lambda **kw: (1, 3),
                    reload_index_fn=lambda path: True,
                )
                outcome = mgr.promote_staged_files(
                    ["notice.md"],
                    target="tier2",
                    actor="admin",
                    store=store,
                    synchronous_rebuild=True,
                )
                self.assertTrue(outcome.ok)

                # Trigger failing rebuild
                fail_mgr = RagPromotionManager(
                    corpus_dir=corpus_dir,
                    dynamic_corpus_dir=dyn_dir,
                    runtime_index_dir=idx_dir,
                    staged_dir=staged_dir,
                    build_index_fn=lambda **kw: (_ for _ in ()).throw(RuntimeError("embed_down")),
                )
                fail_mgr.trigger_index_rebuild(reason="manual_test", synchronous=True)

                # Corrupt manifest
                (staged_dir / "manifest.json").write_text("{bad-json", encoding="utf-8")
                corrupt_out = mgr.promote_staged_files(["notice.md"], target="background", actor="admin", store=store)
                self.assertFalse(corrupt_out.ok)

                rag_logs = store.query_system_logs(component="rag", order="asc")["items"]
                rag_events = {x.event: x for x in rag_logs}
                self.assertIn("rag.rebuild_start", rag_events)
                self.assertIn("rag.rebuild_ok", rag_events)
                self.assertEqual(rag_events["rag.rebuild_ok"].flow_stage, "知识库 → 索引热重载完成")
                self.assertIn("rag.promoted", rag_events)
                self.assertEqual(rag_events["rag.promoted"].flow_stage, "知识库 → 暂存文档分流")
                self.assertIn("rag.rebuild_failed", rag_events)
                self.assertEqual(rag_events["rag.rebuild_failed"].level, "error")
                self.assertIn("rag.manifest_corrupt", rag_events)
                self.assertEqual(rag_events["rag.manifest_corrupt"].level, "error")
            finally:
                detach_log_store(store)
                store.close()

    def test_maintenance_purge_cleans_expired_system_logs(self) -> None:
        clock = _FakeClock()
        with tempfile.TemporaryDirectory() as tmpdir:
            store = SupportStore(Path(tmpdir) / "support.db", clock=clock)
            try:
                now = clock()
                store.record_system_log(
                    level="debug",
                    component="tier2",
                    event="old.debug",
                    summary="expired debug",
                    created_at_epoch=now - 4 * 86400,
                )
                store.record_system_log(
                    level="debug",
                    component="tier2",
                    event="fresh.debug",
                    summary="fresh debug",
                    created_at_epoch=now - 1 * 86400,
                )
                store.record_system_log(
                    level="info",
                    component="relay",
                    event="old.info",
                    summary="expired info",
                    created_at_epoch=now - 8 * 86400,
                )
                store.record_system_log(
                    level="info",
                    component="relay",
                    event="fresh.info",
                    summary="fresh info",
                    created_at_epoch=now - 2 * 86400,
                )

                pipeline = SupportPipeline(
                    store,
                    log_retention_seconds=7 * 86400.0,
                    log_debug_retention_seconds=3 * 86400.0,
                    log_max_rows=50000,
                )
                asyncio.run(pipeline.purge_expired_now())

                remaining = store.query_system_logs(limit=50, now_epoch=now)["items"]
                remaining_events = {x.event for x in remaining}
                self.assertNotIn("old.debug", remaining_events)
                self.assertNotIn("old.info", remaining_events)
                self.assertIn("fresh.debug", remaining_events)
                self.assertIn("fresh.info", remaining_events)
                self.assertIn("maintenance.purged", remaining_events)
                purged_entry = [x for x in remaining if x.event == "maintenance.purged"][0]
                self.assertEqual(purged_entry.detail["purged_logs"], 2)
            finally:
                store.close()

    def test_relay_wechat_inbound_logs_share_sqlite_seq_after_store_divergence(self) -> None:
        """`wechat.inbound` and downstream logs must share SQLite `inbound_events.seq` even when JSONL resets."""
        from support_backend.filters import classify_message

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            log_path = root / "relay-events.jsonl"
            db_path = root / "support.db"
            articles_dir = root / "articles"
            token = "seq-corr-token"
            auth = {"authorization": f"Bearer {token}"}

            # Simulate 3 historical events purged after a 7-day quiet period:
            # SQLite AUTOINCREMENT continues at seq=4 while empty JSONL restarts relay_seq at 1.
            seed_store = SupportStore(db_path, retention_seconds=7 * 86400)
            try:
                old_epoch = 1_700_000_000.0
                for idx in range(1, 4):
                    seed_payload = {
                        "transport": "cloud",
                        "msg_type": "event",
                        "event": "VIEW",
                        "msg_id": f"old_msg_{idx}",
                        "from_user": f"o_old_{idx}",
                        "to_user": "gh_lib",
                        "content": "",
                    }
                    decision = classify_message(msg_type="event", content="", event="VIEW")
                    res = seed_store.ingest_event(seed_payload, decision, received_at_epoch=old_epoch)
                    self.assertEqual(res.seq, idx)
                seed_store.record_system_log(
                    level="info",
                    component="filter",
                    event="historical.marker",
                    summary="历史 seq=1 记录",
                    seq=1,
                )
                self.assertEqual(seed_store.purge_expired_events(now_epoch=old_epoch + 10 * 86400), 3)
            finally:
                seed_store.close()

            async def run_scenario() -> None:
                with (
                    patch.object(relay_receiver, "_AUTH_TOKEN", token),
                    patch.object(relay_receiver, "_INGEST_TOKEN", ""),
                    patch.object(relay_receiver, "_ADMIN_TOKEN", ""),
                    patch.object(relay_receiver, "_LOG_PATH", log_path),
                    patch.object(relay_receiver, "_SUPPORT_DB_PATH_RAW", str(db_path)),
                    patch.object(relay_receiver, "_SUPPORT_ARTICLES_DIR_RAW", str(articles_dir)),
                    patch.object(relay_receiver, "_SUPPORT_INDEX_DIR_RAW", str(root / "no_idx")),
                    patch.object(relay_receiver, "_SUPPORT_MONITOR_ENABLED", False),
                    patch.object(relay_receiver, "_SUPPORT_MERGE_ENABLED", False),
                    patch.object(relay_receiver, "_CLOUD_EXPECTED_SOURCE", ""),
                    patch.object(relay_receiver, "_CLOUD_EXPECTED_ENV", ""),
                    patch.object(relay_receiver, "_CLOUD_EXPECTED_APPID", ""),
                ):
                    async with relay_receiver._lifespan(relay_receiver.app):
                        live_store: SupportStore = relay_receiver.app.state.support_pipeline.store
                        inbound_body = json.dumps(
                            {
                                "transport": "cloud",
                                "msg_type": "text",
                                "msg_id": "post_holiday_1",
                                "from_user": "o_fresh_reader",
                                "to_user": "gh_lib",
                                "content": "请问图书馆几点开门",
                            },
                            ensure_ascii=False,
                        ).encode("utf-8")

                        c1, body1, err1 = await _async_asgi_request(
                            relay_receiver.app, "POST", "/relay/wechat", body=inbound_body, headers=auth
                        )
                        self.assertIsNone(err1)
                        self.assertEqual(c1, 200)
                        self.assertEqual(json.loads(body1), {"ok": True, "accepted": True, "duplicate": False, "seq": 1})
                        await relay_receiver.app.state.support_pipeline.wait_for_idle(timeout=3.0)

                        seq4_logs = live_store.query_system_logs(seq=4, limit=50, order="asc")["items"]
                        seq4_by_event = {item.event: item for item in seq4_logs}
                        self.assertIn("wechat.inbound", seq4_by_event)
                        self.assertIn("wechat.inbound.detail", seq4_by_event)
                        self.assertIn("filter.classified", seq4_by_event)
                        self.assertIn("ingest.detail", seq4_by_event)
                        self.assertEqual(seq4_by_event["wechat.inbound"].seq, seq4_by_event["filter.classified"].seq)
                        self.assertEqual(seq4_by_event["wechat.inbound"].detail.get("relay_seq"), 1)
                        self.assertEqual(seq4_by_event["wechat.inbound.detail"].detail.get("relay_seq"), 1)
                        self.assertIn("seq=4", seq4_by_event["wechat.inbound"].summary)
                        self.assertIn("seq=4", seq4_by_event["wechat.inbound.detail"].summary)

                        # Historical seq=1 trace must not be polluted by the new message's relay_seq=1.
                        seq1_logs = live_store.query_system_logs(seq=1, limit=50, order="asc")["items"]
                        self.assertEqual([item.event for item in seq1_logs], ["historical.marker"])

                        # Duplicate redelivery must also correlate under SQLite seq=4.
                        c2, body2, err2 = await _async_asgi_request(
                            relay_receiver.app, "POST", "/relay/wechat", body=inbound_body, headers=auth
                        )
                        self.assertIsNone(err2)
                        self.assertEqual(c2, 200)
                        self.assertEqual(json.loads(body2), {"ok": True, "accepted": True, "duplicate": True, "seq": 1})
                        await relay_receiver.app.state.support_pipeline.wait_for_idle(timeout=3.0)

                        seq4_after = live_store.query_system_logs(seq=4, limit=50, order="asc")["items"]
                        seq4_events = [item.event for item in seq4_after]
                        self.assertEqual(seq4_events.count("wechat.inbound"), 2)
                        self.assertEqual(seq4_events.count("wechat.inbound.detail"), 2)
                        self.assertEqual(seq4_events.count("filter.duplicate"), 1)
                        seq1_after = live_store.query_system_logs(seq=1, limit=50, order="asc")["items"]
                        self.assertEqual([item.event for item in seq1_after], ["historical.marker"])

            asyncio.run(run_scenario())

    def test_deliver_staff_reply_correlates_seq_and_case_id_across_all_outcomes(self) -> None:
        """`deliver_staff_reply` keeps inbox `event_seq` separate from `case_id` on every send outcome."""
        with tempfile.TemporaryDirectory() as tmpdir:
            store = SupportStore(Path(tmpdir) / "support.db")
            try:
                # 1) Unlinked inbox direct reply (default trigger_kind="staff_dashboard_reply") -> seq only, case_id=None
                outcomes = iter(
                    [
                        {"ok": True, "errcode": 0, "errmsg": "ok", "duration_ms": 19, "mode": "direct_https"},
                        {"ok": False, "errcode": 45015, "errmsg": "out of time", "duration_ms": 22, "mode": "direct_https"},
                        RuntimeError("network_drop rid: synthetic-transport-request"),
                        {"ok": True, "errcode": 0, "errmsg": "ok", "duration_ms": 17, "mode": "direct_https"},
                        {"ok": True, "errcode": 0, "errmsg": "ok", "duration_ms": 15, "mode": "direct_https"},
                    ]
                )
                pre_send_statuses: list[str] = []
                reply_statuses: dict[str, str] = {}

                def fake_send(to_user: str, text: str) -> dict[str, object]:
                    pre_send_statuses.append(store.list_outbound_replies(limit=1)[0]["status"])
                    nxt = next(outcomes)
                    if isinstance(nxt, BaseException):
                        raise nxt
                    return nxt

                pipeline = SupportPipeline(store, send_text_fn=fake_send)
                no_client_pipeline = SupportPipeline(store, send_text_fn=None)

                async def run_all() -> dict[str, int]:
                    r_sent = await pipeline.deliver_staff_reply(
                        account_id="gh_lib",
                        reader_id="o_inbox_reader_1",
                        trigger_ref_id=42,
                        content="unlinked ok",
                        operator_username="lib_a",
                    )
                    r_rej = await pipeline.deliver_staff_reply(
                        account_id="gh_lib",
                        reader_id="o_inbox_reader_1",
                        trigger_ref_id=42,
                        content="unlinked rejected",
                        operator_username="lib_a",
                    )
                    r_exc = await pipeline.deliver_staff_reply(
                        account_id="gh_lib",
                        reader_id="o_inbox_reader_1",
                        trigger_ref_id=42,
                        content="unlinked exception",
                        operator_username="lib_a",
                    )
                    reply_statuses["exc"] = r_exc["status"]
                    r_unavail = await no_client_pipeline.deliver_staff_reply(
                        account_id="gh_lib",
                        reader_id="o_inbox_reader_1",
                        trigger_ref_id=42,
                        content="unlinked unavailable",
                        operator_username="lib_a",
                    )
                    r_linked = await pipeline.deliver_staff_reply(
                        account_id="gh_lib",
                        reader_id="o_inbox_reader_2",
                        trigger_ref_id=42,
                        content="case-linked inbox reply",
                        operator_username="lib_b",
                        seq=42,
                        case_id=7,
                        expected_department="circulation",
                    )
                    r_case = await pipeline.deliver_staff_reply(
                        account_id="gh_lib",
                        reader_id="o_case_reader_3",
                        trigger_ref_id=42,
                        content="case reply",
                        operator_username="lib_c",
                        trigger_kind="staff_case_reply",
                    )
                    return {
                        "sent": int(r_sent["reply_id"]),
                        "rejected": int(r_rej["reply_id"]),
                        "exc": int(r_exc["reply_id"]),
                        "unavail": int(r_unavail["reply_id"]),
                        "linked": int(r_linked["reply_id"]),
                        "case": int(r_case["reply_id"]),
                    }

                reply_ids = asyncio.run(run_all())
                self.assertEqual(pre_send_statuses, ["sending"] * 5)
                self.assertEqual(reply_statuses["exc"], "unknown")

                self.assertEqual(
                    store._conn.execute(
                        "SELECT status FROM outbound_replies WHERE reply_id = ?", (reply_ids["exc"],)
                    ).fetchone()["status"],
                    "unknown",
                )
                linked_outbox = store._conn.execute(
                    "SELECT outbox_event_seq, outbox_case_id, outbox_expected_department, "
                    "operator_username, outbox_clear_ignored_seq FROM outbound_replies WHERE reply_id = ?",
                    (reply_ids["linked"],),
                ).fetchone()
                self.assertEqual(tuple(linked_outbox), (42, 7, "circulation", "lib_b", 42))

                # All unlinked inbox replies correlate under seq=42 with case_id=None and trace_id="seq:42".
                for key, expected_event in (
                    ("sent", "outbound.sent"),
                    ("rejected", "outbound.rejected"),
                    ("exc", "outbound.failed"),
                    ("unavail", "outbound.failed"),
                ):
                    rows = store.query_system_logs(reply_id=reply_ids[key])["items"]
                    self.assertEqual(len(rows), 1)
                    row = rows[0]
                    self.assertEqual(row.event, expected_event)
                    self.assertEqual(row.seq, 42)
                    self.assertIsNone(row.case_id)
                    self.assertEqual(row.trace_id, "seq:42")

                error_row = store.query_system_logs(reply_id=reply_ids["exc"])["items"][0]
                self.assertEqual(error_row.detail["error_type"], "RuntimeError")
                self.assertNotIn("synthetic-transport-request", _dump_all_logs_text([error_row]))

                # Case-linked inbox reply correlates under both seq=42 and case_id=7 (never case_id=42).
                linked_rows = store.query_system_logs(reply_id=reply_ids["linked"])["items"]
                self.assertEqual(len(linked_rows), 1)
                self.assertEqual(linked_rows[0].seq, 42)
                self.assertEqual(linked_rows[0].case_id, 7)
                self.assertEqual(linked_rows[0].trace_id, "seq:42")

                # Explicit staff_case_reply correlates under case_id=42 with seq=None and trace_id="case:42".
                case_rows = store.query_system_logs(reply_id=reply_ids["case"])["items"]
                self.assertEqual(len(case_rows), 1)
                self.assertIsNone(case_rows[0].seq)
                self.assertEqual(case_rows[0].case_id, 42)
                self.assertEqual(case_rows[0].trace_id, "case:42")

                # Querying case_id=42 returns ONLY the true case reply, zero inbox replies.
                case42_logs = store.query_system_logs(case_id=42)["items"]
                self.assertEqual([x.reply_id for x in case42_logs], [reply_ids["case"]])
            finally:
                store.close()

    def test_dashboard_staff_replies_log_accurate_seq_and_case_id_without_cross_reader_collision(self) -> None:
        """Dashboard inbox and case replies keep cross-reader logs isolated when event_seq == another reader's case_id."""
        import base64
        from urllib.parse import urlencode
        from fastapi import FastAPI
        from support_backend.dashboard import create_dashboard_router
        from support_backend.filters import FilterDecision

        with tempfile.TemporaryDirectory() as tmpdir:
            clock = _FakeClock()
            store = SupportStore(Path(tmpdir) / "support.db", clock=clock, merge_enabled=False)
            try:
                send_results = iter(
                    [
                        {"ok": True, "errcode": 0, "errmsg": "ok", "duration_ms": 21, "mode": "direct_https"},
                        {"ok": False, "errcode": 45015, "errmsg": "out of time", "duration_ms": 14, "mode": "direct_https"},
                        {"ok": True, "errcode": 0, "errmsg": "ok", "duration_ms": 23, "mode": "direct_https"},
                        {"ok": True, "errcode": 0, "errmsg": "ok", "duration_ms": 25, "mode": "direct_https"},
                        {"ok": True, "errcode": 0, "errmsg": "ok", "duration_ms": 27, "mode": "direct_https"},
                    ]
                )
                pipeline = SupportPipeline(store, send_text_fn=lambda to_user, text: next(send_results))
                public_origin = "https://dashboard.example.test"
                app = FastAPI()
                app.state.support_pipeline = pipeline
                app.include_router(
                    create_dashboard_router(
                        public_origin=public_origin,
                        admin_password="admin-pass-strong-123",
                        librarian_password="lib-pass-strong-456",
                    )
                )

                store.create_dashboard_user(
                    username="librarian", password="lib-pass-strong-456", department="circulation"
                )
                # Seed colliding IDs:
                # - Reader C owns case #1 (linked to ev_c, seq=3)
                # - Reader A owns case #2 (collides with Reader B's unlinked ev_b, seq=2!)
                # - Reader D owns case #3 (open, not directly on ev_d.staff_case_id; collides with ev_c, seq=3!)
                q_dec = FilterDecision(category="question", reason="question", normalized_text="问题")
                ev_a = store.ingest_event(
                    {"to_user": "gh_lib", "from_user": "o_reader_a_secret", "msg_type": "text", "msg_id": "m_a", "content": "A的问题"},
                    q_dec,
                    received_at_epoch=clock(),
                )
                ev_b_unlinked = store.ingest_event(
                    {"to_user": "gh_lib", "from_user": "o_reader_b_secret", "msg_type": "text", "msg_id": "m_b", "content": "B的未关联消息"},
                    q_dec,
                    received_at_epoch=clock(),
                )
                ev_c_linked = store.ingest_event(
                    {"to_user": "gh_lib", "from_user": "o_reader_c_secret", "msg_type": "text", "msg_id": "m_c", "content": "C的关联工单消息"},
                    q_dec,
                    received_at_epoch=clock(),
                )
                ev_d_open_fallback = store.ingest_event(
                    {"to_user": "gh_lib", "from_user": "o_reader_d_secret", "msg_type": "text", "msg_id": "m_d", "content": "D的后续收件箱消息"},
                    q_dec,
                    received_at_epoch=clock(),
                )
                case_c = store.create_staff_case(
                    account_id="gh_lib",
                    reader_id="o_reader_c_secret",
                    summary="C的工单",
                    source_event_seq=ev_c_linked.seq,
                )
                case_a = store.create_staff_case(
                    account_id="gh_lib",
                    reader_id="o_reader_a_secret",
                    summary="A的工单",
                    source_event_seq=ev_a.seq,
                )
                case_d = store.create_staff_case(
                    account_id="gh_lib",
                    reader_id="o_reader_d_secret",
                    summary="D的待办工单",
                )
                # Confirm exact ID collisions matching R2-01.
                self.assertEqual(ev_b_unlinked.seq, case_a.case_id)
                self.assertEqual(ev_c_linked.seq, case_d.case_id)
                self.assertNotEqual(ev_c_linked.seq, case_c.case_id)

                auth_val = "Basic " + base64.b64encode(b"librarian:lib-pass-strong-456").decode("ascii")
                post_headers = {
                    "host": "dashboard.example.test",
                    "authorization": auth_val,
                    "origin": public_origin,
                    "sec-fetch-site": "same-origin",
                    "content-type": "application/x-www-form-urlencoded",
                }

                async def run_http() -> None:
                    # 1) Unlinked inbox reply to Reader B (seq == case_a.case_id)
                    s1, _, e1 = await _async_asgi_request(
                        app,
                        "POST",
                        f"/dashboard/librarian/inbox/{ev_b_unlinked.seq}/reply",
                        body=urlencode({"reply_text": "回复B的秘密内容"}).encode("utf-8"),
                        headers=post_headers,
                        scheme="https",
                    )
                    self.assertIsNone(e1)
                    self.assertEqual(s1, 303)

                    # 2) Rejected then successful case-linked inbox reply to Reader C (seq == case_d.case_id, linked to case_c)
                    s2_rej, _, e2_rej = await _async_asgi_request(
                        app,
                        "POST",
                        f"/dashboard/librarian/inbox/{ev_c_linked.seq}/reply",
                        body=urlencode({"reply_text": "回复C失败尝试"}).encode("utf-8"),
                        headers=post_headers,
                        scheme="https",
                    )
                    self.assertIsNone(e2_rej)
                    self.assertEqual(s2_rej, 303)
                    c_after_rej = store.get_staff_case_target(case_c.case_id)
                    assert c_after_rej is not None
                    self.assertEqual(c_after_rej["status"], "open")
                    s2_ok, _, e2_ok = await _async_asgi_request(
                        app,
                        "POST",
                        f"/dashboard/librarian/inbox/{ev_c_linked.seq}/reply",
                        body=urlencode({"reply_text": "回复C成功内容"}).encode("utf-8"),
                        headers=post_headers,
                        scheme="https",
                    )
                    self.assertIsNone(e2_ok)
                    self.assertEqual(s2_ok, 303)
                    c_after_ok = store.get_staff_case_target(case_c.case_id)
                    assert c_after_ok is not None
                    self.assertEqual(c_after_ok["status"], "replied")

                    # 3) Inbox reply to Reader D whose event has staff_case_id=None but reader has open case_d
                    s3, _, e3 = await _async_asgi_request(
                        app,
                        "POST",
                        f"/dashboard/librarian/inbox/{ev_d_open_fallback.seq}/reply",
                        body=urlencode({"reply_text": "回复D的开放工单"}).encode("utf-8"),
                        headers=post_headers,
                        scheme="https",
                    )
                    self.assertIsNone(e3)
                    self.assertEqual(s3, 303)

                    # 4) Direct case reply to Reader A (case_a)
                    s4, _, e4 = await _async_asgi_request(
                        app,
                        "POST",
                        f"/dashboard/librarian/cases/{case_a.case_id}/reply",
                        body=urlencode({"reply_text": "回复A的工单内容"}).encode("utf-8"),
                        headers=post_headers,
                        scheme="https",
                    )
                    self.assertIsNone(e4)
                    self.assertEqual(s4, 303)

                asyncio.run(run_http())

                # Unlinked Reader B reply: seq=ev_b.seq, case_id=None, trace_id=f"seq:{ev_b.seq}"
                b_logs = store.query_system_logs(seq=ev_b_unlinked.seq, component="outbound")["items"]
                self.assertEqual(len(b_logs), 1)
                self.assertEqual(b_logs[0].event, "outbound.sent")
                self.assertEqual(b_logs[0].seq, ev_b_unlinked.seq)
                self.assertIsNone(b_logs[0].case_id)
                self.assertEqual(b_logs[0].trace_id, f"seq:{ev_b_unlinked.seq}")
                self.assertEqual(b_logs[0].detail["reader_hash"], mask_reader_id("o_reader_b_secret"))

                # Reader A's case_id logs contain ONLY Reader A's case reply — never Reader B's inbox reply!
                a_case_logs = store.query_system_logs(case_id=case_a.case_id, component="outbound")["items"]
                self.assertEqual(len(a_case_logs), 1)
                self.assertEqual(a_case_logs[0].event, "outbound.sent")
                self.assertIsNone(a_case_logs[0].seq)
                self.assertEqual(a_case_logs[0].case_id, case_a.case_id)
                self.assertEqual(a_case_logs[0].trace_id, f"case:{case_a.case_id}")
                self.assertEqual(a_case_logs[0].detail["reader_hash"], mask_reader_id("o_reader_a_secret"))

                # Reader C's linked inbox replies (both rejected and sent) correlate under seq=ev_c.seq AND case_id=case_c.case_id
                c_case_logs = store.query_system_logs(case_id=case_c.case_id, component="outbound", order="asc")["items"]
                self.assertEqual([x.event for x in c_case_logs], ["outbound.rejected", "outbound.sent"])
                for entry in c_case_logs:
                    self.assertEqual(entry.seq, ev_c_linked.seq)
                    self.assertEqual(entry.case_id, case_c.case_id)
                    self.assertNotEqual(entry.case_id, ev_c_linked.seq)
                    self.assertEqual(entry.trace_id, f"seq:{ev_c_linked.seq}")
                    self.assertEqual(entry.detail["reader_hash"], mask_reader_id("o_reader_c_secret"))
                self.assertEqual(
                    [x.log_id for x in store.query_system_logs(seq=ev_c_linked.seq, component="outbound", order="asc")["items"]],
                    [x.log_id for x in c_case_logs],
                )

                # An open case alone does not link D's message, nor does C's matching sequence number.
                self.assertEqual(store.query_system_logs(case_id=case_d.case_id, component="outbound")["items"], [])
                d_logs = store.query_system_logs(seq=ev_d_open_fallback.seq, component="outbound")["items"]
                self.assertEqual(len(d_logs), 1)
                self.assertEqual(d_logs[0].event, "outbound.sent")
                self.assertEqual(d_logs[0].seq, ev_d_open_fallback.seq)
                self.assertIsNone(d_logs[0].case_id)
                self.assertEqual(d_logs[0].trace_id, f"seq:{ev_d_open_fallback.seq}")
                self.assertEqual(d_logs[0].detail["reader_hash"], mask_reader_id("o_reader_d_secret"))
                self.assertEqual(store.get_staff_case_target(case_d.case_id)["status"], "open")

                # Privacy: no raw OpenIDs or reply content leaked in any log row.
                dumped = _dump_all_logs_text(store.query_system_logs(limit=200)["items"])
                for forbidden in (
                    "o_reader_a_secret",
                    "o_reader_b_secret",
                    "o_reader_c_secret",
                    "o_reader_d_secret",
                    "回复B的秘密内容",
                    "回复C成功内容",
                    "回复A的工单内容",
                ):
                    self.assertNotIn(forbidden, dumped)
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
