"""Step 7 M2 integration tests: ModelRegistry & UnifiedModelRouter wired across runtime pipeline."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from typing import Any
from unittest.mock import MagicMock, patch

import relay_receiver
from support_backend.db import BatchSnapshot, FlushOutcome, SupportStore
from support_backend.decision_client import DecisionClientError
from support_backend.eval_runner import run_e2e_eval
from support_backend.eval_schema import EvalCase
from support_backend.eval_workspace import EvalWorkspace
from support_backend.knowledge import KnowledgeError, Tier2KnowledgeResponder
from support_backend.llm_client import UnifiedModelRouter
from support_backend.model_config import (
    SLOT_EVAL_JUDGE,
    SLOT_PRESET_WORKFLOW,
    SLOT_RAG_EMBEDDING,
    SLOT_TIER1_DECISION,
    SLOT_TIER2_RAG_CHAT,
    ModelRegistry,
)
from support_backend.monitor import HttpProbeResponse, ServiceMonitor
from support_backend.preset_workflow import (
    audit_preset_for_publish,
    generate_preset_proposal,
    make_preset_llm_fn,
)
from support_backend.presets import PresetCatalog
from support_backend.responder import SupportResponder

REPO_ROOT = Path(__file__).resolve().parents[1]
CORPUS_DIR = REPO_ROOT / "rag-poc" / "corpus"
V1_CASES = REPO_ROOT / "data" / "seed-assets" / "eval" / "cases.jsonl"


@dataclass
class _FakeNode:
    text: str
    metadata: dict[str, Any] = field(default_factory=dict)

    def get_content(self) -> str:
        return self.text


@dataclass
class _FakeRetrievedItem:
    node: _FakeNode
    score: float


class _FakeRetriever:
    def __init__(self, items: list[_FakeRetrievedItem]) -> None:
        self._items = items
        self.queries: list[str] = []

    def retrieve(self, query: str) -> list[_FakeRetrievedItem]:
        self.queries.append(query)
        return list(self._items)


def _build_multi_provider_registry(tmp_dir: Path) -> ModelRegistry:
    reg = ModelRegistry(tmp_dir / "models.json", env={})
    reg.upsert_provider(
        provider_id="sys1_gw",
        name="SystemOne Primary",
        protocol="systemone",
        base_url="https://sys1.example.com",
        api_key="sk-sys1-secret-1111",
        default_timeout_seconds=3.0,
    )
    reg.upsert_provider(
        provider_id="chat_primary_gw",
        name="Primary Chat GW",
        protocol="openai_chat",
        base_url="https://primary-chat.example.com/v1",
        api_key="sk-primary-secret-2222",
        default_timeout_seconds=10.0,
    )
    reg.upsert_provider(
        provider_id="chat_backup_gw",
        name="Backup Chat GW",
        protocol="openai_chat",
        base_url="https://backup-chat.example.com/v1",
        api_key="sk-backup-secret-3333",
        default_timeout_seconds=15.0,
    )
    reg.upsert_provider(
        provider_id="embed_gw",
        name="Embedding GW",
        protocol="openai_chat",
        base_url="https://embed.example.com/v1",
        api_key="sk-embed-secret-4444",
        default_timeout_seconds=15.0,
    )
    reg.upsert_model(
        {
            "id": "m_sys1",
            "name": "SystemOne Decision",
            "provider_id": "sys1_gw",
            "model_name": "decision-model-preview",
            "capabilities": ["decision"],
            "reasoning_style": "none",
        }
    )
    reg.upsert_model(
        {
            "id": "m_chat_1",
            "name": "Chat Primary",
            "provider_id": "chat_primary_gw",
            "model_name": "deepseek-chat",
            "capabilities": ["chat"],
            "reasoning_effort": "low",
            "reasoning_style": "deepseek_thinking",
        }
    )
    reg.upsert_model(
        {
            "id": "m_chat_2",
            "name": "Chat Fallback",
            "provider_id": "chat_backup_gw",
            "model_name": "gpt-4o-mini",
            "capabilities": ["chat"],
            "reasoning_effort": "default",
            "reasoning_style": "openai_reasoning_effort",
        }
    )
    reg.upsert_model(
        {
            "id": "m_embed_1",
            "name": "Embedding Primary",
            "provider_id": "embed_gw",
            "model_name": "text-embedding-v3",
            "capabilities": ["embedding"],
            "reasoning_style": "none",
        }
    )
    reg.update_slots(
        {
            SLOT_TIER1_DECISION: {"primary": "m_sys1", "fallbacks": ["m_chat_2"]},
            SLOT_TIER2_RAG_CHAT: {"primary": "m_chat_1", "fallbacks": ["m_chat_2"]},
            SLOT_PRESET_WORKFLOW: {"primary": "m_chat_1", "fallbacks": ["m_chat_2"]},
            SLOT_EVAL_JUDGE: {"primary": "m_chat_1", "fallbacks": ["m_chat_2"]},
            SLOT_RAG_EMBEDDING: {"primary": "m_embed_1", "fallbacks": []},
        }
    )
    return reg


async def _asgi_req(
    app,
    method: str,
    path: str,
    *,
    headers: dict[str, str] | None = None,
) -> tuple[int, str]:
    status_holder: list[int] = []
    chunks: list[bytes] = []
    raw_headers = [(k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in (headers or {}).items()]

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        if message["type"] == "http.response.start":
            status_holder.append(int(message["status"]))
        elif message["type"] == "http.response.body":
            chunks.append(message.get("body", b""))

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": b"",
        "headers": raw_headers,
        "client": ("127.0.0.1", 12345),
        "server": ("testserver", 80),
    }
    await app(scope, receive, send)
    return status_holder[0], b"".join(chunks).decode("utf-8")


class TestTier2ModelRouterIntegration(unittest.TestCase):
    def _make_stub_tier2(self, router: UnifiedModelRouter, items: list[_FakeRetrievedItem]) -> Tier2KnowledgeResponder:
        t2 = Tier2KnowledgeResponder.__new__(Tier2KnowledgeResponder)
        t2.index_dir = Path("/tmp/fake_index")
        t2.top_k = 4
        t2.min_score = 0.2
        t2.long_threshold = 220
        t2._lock = threading.Lock()
        t2._model_router = router
        t2._embed_model = None
        t2._llm = None
        t2._retriever = _FakeRetriever(items)
        return t2

    def test_tier2_init_uses_registry_embedding_and_skips_llamaindex_llm(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            reg = _build_multi_provider_registry(tmp_path)
            embed_calls: list[tuple[str, str, str, str, list[str]]] = []

            def fake_embed_caller(resolved, texts, *, timeout_seconds):
                embed_calls.append(
                    (
                        resolved.id,
                        resolved.model.model_name,
                        resolved.provider.base_url,
                        resolved.provider.api_key,
                        list(texts),
                    )
                )
                return [[0.25, 0.75] for _ in texts]

            router = UnifiedModelRouter(
                reg,
                chat_caller=lambda *a, **kw: "{}",
                embedding_caller=fake_embed_caller,
            )
            idx_dir = tmp_path / "index_v2"
            idx_dir.mkdir()
            (idx_dir / "docstore.json").write_text("{}", encoding="utf-8")

            from llama_index.core.base.embeddings.base import BaseEmbedding

            fake_index = MagicMock()
            fake_index.as_retriever.return_value = _FakeRetriever([])
            with (
                patch("support_backend.knowledge_config._configure_nltk_if_present"),
                patch(
                    "llama_index.embeddings.openai_like.OpenAILikeEmbedding",
                    side_effect=AssertionError("ModelRouter path must use router BaseEmbedding adapter"),
                ),
                patch("llama_index.core.StorageContext.from_defaults") as mock_sc,
                patch("llama_index.core.load_index_from_storage", return_value=fake_index) as mock_load,
            ):
                t2 = Tier2KnowledgeResponder(index_dir=idx_dir, env={}, model_router=router)
                self.assertIsNone(t2._llm)
                self.assertIsInstance(t2._embed_model, BaseEmbedding)
                self.assertEqual(t2._embed_model.model_name, "text-embedding-v3")
                mock_sc.assert_called_once()
                self.assertIs(mock_load.call_args.kwargs["embed_model"], t2._embed_model)
                vec = t2._embed_model.get_query_embedding("图书馆\n开馆时间")
                self.assertEqual(vec, [0.25, 0.75])
                self.assertEqual(
                    embed_calls,
                    [
                        (
                            "m_embed_1",
                            "text-embedding-v3",
                            "https://embed.example.com/v1",
                            "sk-embed-secret-4444",
                            ["图书馆 开馆时间"],
                        )
                    ],
                )

    def test_tier2_query_and_clarify_failover_and_error_mapping(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            reg = _build_multi_provider_registry(Path(tmp))
            calls: list[str] = []

            def failover_chat(resolved, messages, *, json_mode, temperature, timeout_seconds):
                calls.append(resolved.id)
                if resolved.id == "m_chat_1":
                    raise RuntimeError("502 Bad Gateway")
                if json_mode:
                    return json.dumps(
                        {
                            "outcome": "answered",
                            "source_index": 1,
                            "short_conclusion": "桑浦山校区图书馆开放时间为 8:00 至 22:30。",
                            "answer": "桑浦山校区图书馆开放时间为每天 8:00 至 22:30。",
                        },
                        ensure_ascii=False,
                    )
                return "请问您咨询的是桑浦山校区还是东海岸校区图书馆？"

            router = UnifiedModelRouter(reg, chat_caller=failover_chat)
            node = _FakeNode(
                text="桑浦山校区图书馆开放时间：8:00-22:30",
                metadata={
                    "doc_title": "开馆时间",
                    "file_name": "0.开馆时间.md",
                    "source": "https://lib.stu.edu.cn/hours",
                    "section_title": "开馆时间",
                    "header_path": "/开馆时间/",
                },
            )
            t2 = self._make_stub_tier2(router, [_FakeRetrievedItem(node=node, score=0.88)])

            res = t2.query("桑浦山图书馆几点开门？")
            self.assertEqual(calls, ["m_chat_1", "m_chat_2"])
            self.assertEqual(res.outcome, "answered")
            self.assertIn("8:00", res.reply_text)
            self.assertEqual(res.source_url, "https://lib.stu.edu.cn/hours")

            calls.clear()
            clarify = t2.generate_clarify_question("几点关门", "请生成澄清问题")
            self.assertEqual(calls, ["m_chat_1", "m_chat_2"])
            self.assertIn("桑浦山校区", clarify)

            # All candidates return invalid JSON -> KnowledgeError("llm_invalid_json")
            bad_json_router = UnifiedModelRouter(reg, chat_caller=lambda *a, **kw: "not-json-at-all")
            t2_bad_json = self._make_stub_tier2(bad_json_router, [_FakeRetrievedItem(node=node, score=0.88)])
            with self.assertRaises(KnowledgeError) as ctx_json:
                t2_bad_json.query("几点开门")
            self.assertEqual(ctx_json.exception.code, "llm_invalid_json")

            # All candidates time out -> KnowledgeError("llm_synthesis_failed")
            def always_timeout(*a, **kw):
                raise TimeoutError("timed out")

            timeout_router = UnifiedModelRouter(reg, chat_caller=always_timeout)
            t2_timeout = self._make_stub_tier2(timeout_router, [_FakeRetrievedItem(node=node, score=0.88)])
            with self.assertRaises(KnowledgeError) as ctx_to:
                t2_timeout.query("几点开门")
            self.assertEqual(ctx_to.exception.code, "llm_synthesis_failed")


class TestResponderDecisionFailover(unittest.TestCase):
    def test_responder_systemone_502_fails_over_to_openai_chat_decision(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            reg = _build_multi_provider_registry(tmp_path)
            trace: list[str] = []

            def failing_sys1(resolved, *, state, questions):
                trace.append(f"sys1:{resolved.id}")
                raise DecisionClientError("http_502", status_code=502)

            def fallback_chat(resolved, messages, *, json_mode, temperature, timeout_seconds):
                trace.append(f"chat:{resolved.id}")
                return json.dumps(
                    {
                        "route": {"choice": "public_qa", "confidence": 0.94},
                        "preset_id": {"choice": "preset_opening_hours", "confidence": 0.91},
                        "campus": {"choice": "none", "confidence": 0.91},
                    }
                )

            router = UnifiedModelRouter(reg, chat_caller=fallback_chat, systemone_caller=failing_sys1)
            store = SupportStore(tmp_path / "support.db", merge_enabled=False)
            try:
                catalog = PresetCatalog.from_corpus_dir(CORPUS_DIR)
                responder = SupportResponder(
                    store=store,
                    preset_catalog=catalog,
                    decision_client=None,
                    model_router=router,
                )
                self.assertTrue(responder.has_decision_router)

                now = time.time()
                batch = BatchSnapshot(
                    batch_id=1,
                    account_id="acc1",
                    reader_id="reader1",
                    status="flushed",
                    first_received_at_epoch=now,
                    last_received_at_epoch=now,
                    quiet_deadline_epoch=now,
                    max_deadline_epoch=now,
                    flush_at_epoch=now,
                    message_count=1,
                    merged_text="请问图书馆晚上最晚几点关门呀？",
                    flushed_at_epoch=now,
                    route_stage="ready_for_triage",
                    staff_case_id=None,
                )
                outcome = FlushOutcome(batch=batch, event_seqs=(1,), route_stage="ready_for_triage")
                plan = asyncio.run(responder.triage(outcome))

                self.assertEqual(trace, ["sys1:m_sys1", "chat:m_chat_2"])
                self.assertEqual(plan.stage_path, "decision_preset")
                self.assertEqual(plan.decision_route, "public_qa")
                self.assertEqual(plan.preset_id, "preset_opening_hours")
                self.assertIn("22:00", plan.reply_text)
            finally:
                store.close()

    def test_responder_has_decision_router_false_when_empty_slot(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            reg = ModelRegistry(tmp_path / "models.json", env={})
            router = UnifiedModelRouter(reg)
            store = SupportStore(tmp_path / "support.db", merge_enabled=False)
            try:
                responder = SupportResponder(
                    store=store,
                    preset_catalog=PresetCatalog.from_corpus_dir(CORPUS_DIR),
                    decision_client=None,
                    model_router=router,
                )
                self.assertFalse(responder.has_decision_router)
            finally:
                store.close()


class TestPresetWorkflowModelRouter(unittest.TestCase):
    def test_make_preset_llm_fn_routes_with_failover(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            reg = _build_multi_provider_registry(Path(tmp))
            catalog = PresetCatalog.from_corpus_dir(CORPUS_DIR)
            calls: list[str] = []

            def chat_caller(resolved, messages, *, json_mode, temperature, timeout_seconds):
                calls.append(resolved.id)
                if resolved.id == "m_chat_1":
                    raise TimeoutError("primary timed out")
                user_text = messages[-1]["content"]
                if '"candidate"' in user_text:
                    return json.dumps({"passed": True, "reasons": [], "suggestion": ""})
                return json.dumps(
                    {
                        "mode": "create",
                        "target_preset_id": "",
                        "preset_id": "preset_vpn_access",
                        "title": "校外访问电子资源指引",
                        "aliases": ["校外访问数据库", "图书馆VPN怎么连"],
                        "applicability": "适用于校外通过统一身份认证访问图书馆电子资源的一般性指引，不适用于账号锁定人工排查。",
                        "body": "校外读者可通过学校统一身份认证登录图书馆官网电子资源入口，无需额外安装客户端。",
                        "note": "已脱敏通用规则",
                    },
                    ensure_ascii=False,
                )

            router = UnifiedModelRouter(reg, chat_caller=chat_caller)
            llm_fn = make_preset_llm_fn(router)

            proposal = generate_preset_proposal(
                question="校外怎么连图书馆数据库？",
                staff_reply="通过图书馆官网统一身份认证直接登录电子资源入口即可访问。",
                catalog=catalog,
                llm_fn=llm_fn,
            )
            self.assertEqual(calls, ["m_chat_1", "m_chat_2"])
            self.assertEqual(proposal.mode, "create")
            self.assertEqual(proposal.preset_id, "preset_vpn_access")

            calls.clear()
            audit = audit_preset_for_publish(
                mode=proposal.mode,
                target_preset_id=proposal.target_preset_id,
                preset_id=proposal.preset_id,
                title=proposal.title,
                aliases=proposal.aliases,
                applicability=proposal.applicability,
                body=proposal.body,
                catalog=catalog,
                llm_fn=llm_fn,
            )
            self.assertEqual(calls, ["m_chat_1", "m_chat_2"])
            self.assertTrue(audit.passed)


class TestEvalRunnerAndWorkspaceModelRouter(unittest.TestCase):
    def test_run_e2e_eval_and_sandbox_probe_with_model_router_failover_zero_infra_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            reg = _build_multi_provider_registry(tmp_path)
            sys1_calls: list[str] = []
            chat_calls: list[str] = []

            def failing_sys1(resolved, *, state, questions):
                sys1_calls.append(resolved.id)
                raise DecisionClientError("http_502", status_code=502)

            def fallback_chat(resolved, messages, *, json_mode, temperature, timeout_seconds):
                chat_calls.append(resolved.id)
                sys_content = messages[0]["content"] if messages else ""
                if "语义复核裁判" in sys_content:
                    if resolved.id == "m_chat_1":
                        raise RuntimeError("judge primary 503")
                    return json.dumps({"verdict": "pass", "reason": "准确涵盖开放时间"}, ensure_ascii=False)
                # Decision JSON fallback
                return json.dumps(
                    {
                        "route": {"choice": "public_qa", "confidence": 0.93},
                        "preset_id": {"choice": "preset_opening_hours", "confidence": 0.92},
                        "campus": {"choice": "none", "confidence": 0.92},
                    }
                )

            router = UnifiedModelRouter(reg, chat_caller=fallback_chat, systemone_caller=failing_sys1)
            case = EvalCase(
                case_id="step7_e2e_hours",
                split="dev",
                category="preset_semantic",
                intent_group="opening_hours",
                question="请问图书馆晚上最晚几点关门呀？",
                expected_action="answer",
                expected_preset_ids=("preset_opening_hours",),
                must_include_any=(("22:00", "22点"),),
            )

            report = run_e2e_eval(
                [case],
                corpus_dir=CORPUS_DIR,
                index_dir=tmp_path / "nonexistent_index",
                env={},
                use_judge=True,
                model_router=router,
                require_decision_model=True,
            )

            self.assertEqual(report["infra_errors"], 0)
            self.assertFalse(report["incomplete"])
            self.assertTrue(report["passed"])
            self.assertEqual(report["cases"][0]["stage_path"], "decision_preset")
            self.assertEqual(report["cases"][0]["judge_verdict"], "pass")
            self.assertEqual(report["judge_summary"]["passed"], 1)
            self.assertEqual(sys1_calls, ["m_sys1"])
            self.assertIn("m_chat_2", chat_calls)

            # EvalWorkspace.run_sandbox_probe also uses model_router failover
            ws = EvalWorkspace(
                static_cases_path=V1_CASES,
                runtime_dir=tmp_path / "eval_rt",
                corpus_dir=CORPUS_DIR,
                index_dir=tmp_path / "nonexistent_index",
                env_map={},
                model_router=router,
            )
            probe = ws.run_sandbox_probe(question="请问图书馆晚上最晚几点关门呀？")
            self.assertEqual(probe["error"], "")
            self.assertEqual(probe["stage_path"], "decision_preset")
            self.assertEqual(probe["preset_id"], "preset_opening_hours")


class TestServiceMonitorModelRegistry(unittest.IsolatedAsyncioTestCase):
    async def test_monitor_reads_model_registry_and_probes_openai_chat_decision(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            reg = _build_multi_provider_registry(tmp_path)
            # Switch tier1_decision primary to openai_chat model!
            reg.update_slots(
                {
                    SLOT_TIER1_DECISION: {"primary": "m_chat_2", "fallbacks": ["m_sys1"]},
                }
            )
            store = SupportStore(tmp_path / "support.db")
            seen_urls: list[tuple[str, str, str]] = []

            def fake_http(method: str, url: str, *, headers=None, json_body=None, timeout=6.0):
                auth = (headers or {}).get("Authorization", "")
                seen_urls.append((method, url, auth))
                if url == "https://backup-chat.example.com/v1/models":
                    return HttpProbeResponse(
                        status_code=200,
                        body=json.dumps({"data": [{"id": "gpt-4o-mini"}]}).encode(),
                        latency_ms=80,
                    )
                if url == "https://backup-chat.example.com/v1/chat/completions":
                    return HttpProbeResponse(
                        status_code=200,
                        body=json.dumps({"choices": [{"message": {"content": "ok"}}]}).encode(),
                        latency_ms=150,
                    )
                if url == "https://primary-chat.example.com/v1/chat/completions":
                    return HttpProbeResponse(
                        status_code=200,
                        body=json.dumps({"choices": [{"message": {"content": "pong"}}]}).encode(),
                        latency_ms=210,
                    )
                if url == "https://embed.example.com/v1/embeddings":
                    return HttpProbeResponse(
                        status_code=200,
                        body=json.dumps({"data": [{"embedding": [0.1, 0.2, 0.3]}]}).encode(),
                        latency_ms=120,
                    )
                raise AssertionError(f"Unexpected URL probed: {method} {url}")

            try:
                monitor = ServiceMonitor(
                    store,
                    env={},  # empty env proves everything comes from ModelRegistry!
                    model_registry=reg,
                    http_request_fn=fake_http,
                )

                # Metadata reflects registry slots
                payload = monitor.get_dashboard_payload()
                by_key = {s["key"]: s for s in payload["services"]}
                self.assertTrue(by_key["decision_api"]["configured"])
                self.assertEqual(by_key["decision_api"]["model"], "gpt-4o-mini")
                self.assertEqual(
                    by_key["decision_api"]["endpoint"],
                    "https://backup-chat.example.com/v1/chat/completions",
                )
                self.assertTrue(by_key["rag_llm_api"]["configured"])
                self.assertEqual(by_key["rag_llm_api"]["model"], "deepseek-chat")
                self.assertTrue(by_key["rag_embedding_api"]["configured"])
                self.assertEqual(by_key["rag_embedding_api"]["model"], "text-embedding-v3")

                # Decision light & deep probe via OpenAI Chat (/models and /chat/completions, NOT /v1/systemone)
                dec_light = await monitor.probe_one("decision_api", mode="light")
                self.assertEqual(dec_light["status"], "ok")
                dec_deep = await monitor.probe_one("decision_api", mode="deep")
                self.assertEqual(dec_deep["status"], "ok")
                self.assertEqual(dec_deep["detail"]["protocol"], "openai_chat")
                self.assertEqual(dec_deep["detail"]["model"], "gpt-4o-mini")

                # RAG LLM & Embedding deep probes also read from registry
                llm_deep = await monitor.probe_one("rag_llm_api", mode="deep")
                self.assertEqual(llm_deep["status"], "ok")
                self.assertEqual(llm_deep["detail"]["model"], "deepseek-chat")

                emb_deep = await monitor.probe_one("rag_embedding_api", mode="deep")
                self.assertEqual(emb_deep["status"], "ok")
                self.assertEqual(emb_deep["detail"]["dimensions"], 3)

                # Verify none of the requests hit /v1/systemone and secrets aren't leaked
                probed_urls = [u for _, u, _ in seen_urls]
                self.assertFalse(any("systemone" in u for u in probed_urls))
                self.assertIn("https://backup-chat.example.com/v1/chat/completions", probed_urls)
                serialized = json.dumps([dec_light, dec_deep, llm_deep, emb_deep])
                self.assertNotIn("sk-backup-secret-3333", serialized)
                self.assertNotIn("sk-primary-secret-2222", serialized)
            finally:
                store.close()

    async def test_monitor_probes_openai_responses_decision_and_rag_llm(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            reg = ModelRegistry(tmp_path / "models.json", env={})
            reg.upsert_provider(
                provider_id="p_resp",
                name="OpenAI Responses Gateway",
                protocol="openai_responses",
                base_url="https://resp-gw.example.com/v1/responses",
                api_key="sk-resp-monitor-9999",
                default_timeout_seconds=15.0,
            )
            reg.upsert_model(
                {
                    "id": "m_resp",
                    "name": "GPT-5 Mini",
                    "provider_id": "p_resp",
                    "model_name": "gpt-5-mini",
                    "capabilities": ["chat", "decision"],
                }
            )
            reg.update_slots(
                {
                    SLOT_TIER1_DECISION: {"primary": "m_resp", "fallbacks": []},
                    SLOT_TIER2_RAG_CHAT: {"primary": "m_resp", "fallbacks": []},
                }
            )
            store = SupportStore(tmp_path / "support.db")
            seen_requests: list[tuple[str, str, dict | None]] = []

            def fake_http(method: str, url: str, *, headers=None, json_body=None, timeout=6.0):
                seen_requests.append((method, url, json_body))
                if url == "https://resp-gw.example.com/v1/models":
                    return HttpProbeResponse(
                        status_code=200,
                        body=json.dumps({"data": [{"id": "gpt-5-mini"}]}).encode(),
                        latency_ms=65,
                    )
                if url == "https://resp-gw.example.com/v1/responses":
                    return HttpProbeResponse(
                        status_code=200,
                        body=json.dumps(
                            {
                                "id": "resp_1",
                                "status": "completed",
                                "output": [
                                    {
                                        "type": "message",
                                        "role": "assistant",
                                        "content": [{"type": "output_text", "text": "pong"}],
                                    }
                                ],
                            }
                        ).encode(),
                        latency_ms=180,
                    )
                raise AssertionError(f"Unexpected URL probed: {method} {url}")

            try:
                monitor = ServiceMonitor(
                    store,
                    env={},
                    model_registry=reg,
                    http_request_fn=fake_http,
                )
                payload = monitor.get_dashboard_payload()
                by_key = {s["key"]: s for s in payload["services"]}
                self.assertEqual(
                    by_key["decision_api"]["endpoint"],
                    "https://resp-gw.example.com/v1/responses",
                )

                dec_light = await monitor.probe_one("decision_api", mode="light")
                self.assertEqual(dec_light["status"], "ok")
                dec_deep = await monitor.probe_one("decision_api", mode="deep")
                self.assertEqual(dec_deep["status"], "ok")
                self.assertEqual(dec_deep["detail"]["protocol"], "openai_responses")
                self.assertEqual(dec_deep["detail"]["output_count"], 1)

                llm_deep = await monitor.probe_one("rag_llm_api", mode="deep")
                self.assertEqual(llm_deep["status"], "ok")
                self.assertEqual(llm_deep["detail"]["protocol"], "openai_responses")
                self.assertEqual(llm_deep["detail"]["endpoint"], "https://resp-gw.example.com/v1/responses")

                post_bodies = [body for method, url, body in seen_requests if method == "POST"]
                self.assertEqual(len(post_bodies), 2)
                for body in post_bodies:
                    assert body is not None
                    self.assertEqual(body["model"], "gpt-5-mini")
                    self.assertEqual(body["input"], [{"role": "user", "content": "ping"}])
                    self.assertIs(body["store"], False)
                    self.assertEqual(body["max_output_tokens"], 16)
                    self.assertNotIn("temperature", body)

                # Failed / empty output Responses payload marks service down
                def fake_http_failed(method: str, url: str, *, headers=None, json_body=None, timeout=6.0):
                    return HttpProbeResponse(
                        status_code=200,
                        body=json.dumps({"id": "resp_err", "status": "failed", "output": []}).encode(),
                        latency_ms=90,
                    )

                monitor_fail = ServiceMonitor(
                    store,
                    env={},
                    model_registry=reg,
                    http_request_fn=fake_http_failed,
                )
                bad = await monitor_fail.probe_one("rag_llm_api", mode="deep")
                self.assertEqual(bad["status"], "down")
                self.assertEqual(bad["error_code"], "invalid_llm_response")
            finally:
                store.close()


class TestRelayReceiverLifespanWiring(unittest.TestCase):
    def test_lifespan_attaches_model_registry_and_router_and_reports_decision_ready(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            _build_multi_provider_registry(tmp_path)
            models_path = tmp_path / "models.json"
            token = "step7-lifespan-tok"
            auth = {"authorization": f"Bearer {token}"}

            async def run_lifespan() -> None:
                with (
                    patch.dict(os.environ, {"SUPPORT_MODELS_CONFIG_PATH": str(models_path)}),
                    patch.object(relay_receiver, "_AUTH_TOKEN", token),
                    patch.object(relay_receiver, "_LOG_PATH", tmp_path / "relay.jsonl"),
                    patch.object(relay_receiver, "_SUPPORT_DB_PATH_RAW", str(tmp_path / "support.db")),
                    patch.object(relay_receiver, "_SUPPORT_CORPUS_DIR_RAW", str(CORPUS_DIR)),
                    patch.object(relay_receiver, "_SUPPORT_INDEX_DIR_RAW", str(tmp_path / "no_index")),
                    patch.object(relay_receiver, "_SUPPORT_MONITOR_ENABLED", False),
                ):
                    async with relay_receiver._lifespan(relay_receiver.app):
                        reg = getattr(relay_receiver.app.state, "model_registry", None)
                        router = getattr(relay_receiver.app.state, "model_router", None)
                        responder = getattr(relay_receiver.app.state, "support_responder", None)
                        monitor = getattr(relay_receiver.app.state, "service_monitor", None)

                        self.assertIsInstance(reg, ModelRegistry)
                        self.assertIsInstance(router, UnifiedModelRouter)
                        self.assertEqual(reg.config_path, models_path)
                        self.assertIs(responder.model_router, router)
                        self.assertIsNone(responder.decision_client)
                        self.assertTrue(responder.has_decision_router)
                        self.assertIs(monitor.model_registry, reg)

                        status, body = await _asgi_req(
                            relay_receiver.app, "GET", "/relay/support/overview", headers=auth
                        )
                        self.assertEqual(status, 200)
                        ov = json.loads(body)
                        self.assertTrue(ov["decision_router_ready"])
                        self.assertTrue(router.is_slot_ready(SLOT_TIER1_DECISION))
                        self.assertTrue(router.is_slot_ready(SLOT_TIER2_RAG_CHAT))

            asyncio.run(run_lifespan())


if __name__ == "__main__":
    unittest.main()
