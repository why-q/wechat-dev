from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import MagicMock, patch
from support_backend.decision_client import DecisionClientError
from support_backend.llm_client import (
    UnifiedModelRouter,
    _default_openai_chat_caller,
    _default_openai_responses_caller,
    _extract_responses_output_text,
    _open_openai_client,
    build_reasoning_kwargs,
)
from support_backend.shared import SSRFBlockedError
from support_backend.model_config import (
    SLOT_RAG_EMBEDDING,
    SLOT_TIER1_DECISION,
    SLOT_TIER2_RAG_CHAT,
    ModelConfig,
    ModelRegistry,
)

if __package__:
    from tests._model_config_and_router_fixtures import (
        _TestUnifiedModelRouterSupport,
    )
else:
    from _model_config_and_router_fixtures import (
        _TestUnifiedModelRouterSupport,
    )

class TestUnifiedModelRouterOpenaiProtocolAndSsrf(_TestUnifiedModelRouterSupport):
    def test_openai_responses_protocol_caller_reasoning_degradation_and_failover(self) -> None:
        class _StatusErr(Exception):
            def __init__(self, msg: str, status_code: int) -> None:
                super().__init__(msg)
                self.status_code = status_code

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "models.json"
            reg = ModelRegistry(cfg_path, env={})
            reg.upsert_provider(
                provider_id="p_resp",
                name="OpenAI Responses Gateway",
                protocol="openai_responses",
                base_url="https://resp.example.com/v1/responses",
                api_key="sk-resp-secret-1234",
                default_timeout_seconds=15.0,
            )
            reg.upsert_provider(
                provider_id="p_sys1",
                name="SysOne",
                protocol="systemone",
                base_url="https://sys1.example.com",
                api_key="sk-sys1-secret-1234",
                default_timeout_seconds=3.0,
            )
            reg.upsert_model(
                {
                    "id": "m_resp_chat",
                    "name": "GPT-5 Responses",
                    "provider_id": "p_resp",
                    "model_name": "gpt-5-mini",
                    "capabilities": ["chat", "decision"],
                    "reasoning_effort": "medium",
                    "reasoning_style": "openai_reasoning_effort",
                }
            )
            reg.upsert_model(
                {
                    "id": "m_resp_emb",
                    "name": "Responses Provider Embedding",
                    "provider_id": "p_resp",
                    "model_name": "text-embedding-3-small",
                    "capabilities": ["embedding"],
                }
            )
            reg.upsert_model(
                {
                    "id": "m_sys1",
                    "name": "SysOne Primary",
                    "provider_id": "p_sys1",
                    "model_name": "decision-model-preview",
                    "capabilities": ["decision"],
                }
            )
            reg.update_slots(
                {
                    SLOT_TIER1_DECISION: {"primary": "m_sys1", "fallbacks": ["m_resp_chat"]},
                    SLOT_TIER2_RAG_CHAT: {"primary": "m_resp_chat", "fallbacks": []},
                    SLOT_RAG_EMBEDDING: {"primary": "m_resp_emb", "fallbacks": []},
                }
            )

            # Switching protocol openai_responses -> openai_chat with blank api_key must still be blocked
            with self.assertRaisesRegex(ValueError, "changing provider base_url or protocol requires re-entering api_key"):
                reg.upsert_provider(
                    provider_id="p_resp",
                    name="OpenAI Responses Gateway",
                    protocol="openai_chat",
                    base_url="https://resp.example.com/v1/responses",
                    api_key="",
                )

            resolved = reg.resolve_model("m_resp_chat")
            assert resolved is not None
            self.assertEqual(build_reasoning_kwargs(resolved), {"reasoning": {"effort": "medium"}})

            # DeepSeek thinking style on openai_responses also maps effort to reasoning.effort
            ds_resp_model = ModelConfig(
                id="m_ds_resp",
                name="DS Resp",
                provider_id="p_resp",
                model_name="deepseek-reasoner",
                reasoning_effort="high",
                reasoning_style="deepseek_thinking",
            )
            from support_backend.model_config import ResolvedModel

            ds_resolved = ResolvedModel(model=ds_resp_model, provider=resolved.provider)
            self.assertEqual(
                build_reasoning_kwargs(ds_resolved),
                {
                    "reasoning": {"effort": "high"},
                    "extra_body": {"thinking": {"type": "enabled"}, "enable_thinking": True},
                },
            )

            # 1) _default_openai_chat_caller dispatches openai_responses -> client.responses.create
            #    - normalizes trailing /responses base_url to .../v1
            #    - splits system/developer -> instructions and user -> input
            #    - strips temperature on 400 without dropping reasoning or text.format
            seen_kwargs: list[dict] = []
            seen_base_urls: list[str] = []
            captured_http_clients: list[object] = []

            class _FakeResponses:
                def create(self, **kwargs):
                    seen_kwargs.append(dict(kwargs))
                    if "temperature" in kwargs:
                        raise _StatusErr("Unsupported parameter: 'temperature' is not supported", 400)
                    # Return output items with a reasoning item + message output_text (no top-level output_text)
                    return {
                        "status": "completed",
                        "output": [
                            {"type": "reasoning", "summary": [{"type": "summary_text", "text": "hidden"}]},
                            {
                                "type": "message",
                                "role": "assistant",
                                "content": [{"type": "output_text", "text": '{"answer": "ok"}'}],
                            },
                        ],
                    }

            fake_client = MagicMock()
            fake_client.responses = _FakeResponses()

            def _fake_openai(**kwargs):
                seen_base_urls.append(kwargs["base_url"])
                captured_http_clients.append(kwargs["http_client"])
                return fake_client

            with patch("openai.OpenAI", side_effect=_fake_openai):
                out = _default_openai_chat_caller(
                    resolved,
                    [
                        {"role": "system", "content": "Return strict JSON."},
                        {"role": "user", "content": "hello"},
                    ],
                    json_mode=True,
                    temperature=0.1,
                    timeout_seconds=8.0,
                )

            self.assertEqual(out, '{"answer": "ok"}')
            self.assertEqual(seen_base_urls, ["https://resp.example.com/v1"])
            self.assertEqual(len(seen_kwargs), 2)
            for kwargs in seen_kwargs:
                self.assertIs(kwargs["store"], False)
            self.assertNotIn("instructions", seen_kwargs[0])
            self.assertEqual(
                seen_kwargs[0]["input"],
                [
                    {"role": "system", "content": "Return strict JSON."},
                    {"role": "user", "content": "hello"},
                ],
            )
            self.assertEqual(seen_kwargs[0]["reasoning"], {"effort": "medium"})
            self.assertEqual(seen_kwargs[0]["text"], {"format": {"type": "json_object"}})
            self.assertIn("temperature", seen_kwargs[0])
            self.assertNotIn("temperature", seen_kwargs[1])
            self.assertEqual(seen_kwargs[1]["reasoning"], {"effort": "medium"})
            self.assertEqual(seen_kwargs[1]["text"], {"format": {"type": "json_object"}})
            self.assertFalse(captured_http_clients[0].follow_redirects)
            self.assertTrue(captured_http_clients[0].is_closed)
            fake_client.close.assert_called_once()

            # 2) Progressive degradation when upstream rejects reasoning and text.format
            degrade_seen: list[dict] = []

            class _DegradeResponses:
                def create(self, **kwargs):
                    degrade_seen.append(dict(kwargs))
                    if "reasoning" in kwargs:
                        raise _StatusErr("Unknown parameter: 'reasoning'", 400)
                    if "text" in kwargs:
                        raise _StatusErr("Unsupported parameter: 'text.format'", 422)
                    return MagicMock(output_text='{"ok": 1}')

            degrade_client = MagicMock()
            degrade_client.responses = _DegradeResponses()
            with patch("openai.OpenAI", return_value=degrade_client):
                out2 = _default_openai_responses_caller(
                    resolved,
                    [{"role": "user", "content": "test"}],
                    json_mode=True,
                    temperature=None,
                    timeout_seconds=5.0,
                )
            self.assertEqual(out2, '{"ok": 1}')
            self.assertEqual(len(degrade_seen), 4)
            for kwargs in degrade_seen:
                self.assertIs(kwargs["store"], False)
            self.assertIn("reasoning", degrade_seen[0])
            self.assertIn("text", degrade_seen[0])
            self.assertNotIn("reasoning", degrade_seen[1])
            self.assertIn("text", degrade_seen[1])
            self.assertIn("reasoning", degrade_seen[2])
            self.assertNotIn("text", degrade_seen[2])
            self.assertNotIn("reasoning", degrade_seen[3])
            self.assertNotIn("text", degrade_seen[3])

            # 3) Response extraction guards: error / failed / empty raise safely
            with self.assertRaisesRegex(RuntimeError, "responses_api_error"):
                _extract_responses_output_text({"error": {"code": "server_error", "message": "boom"}})
            with self.assertRaisesRegex(RuntimeError, "responses_api_failed"):
                _extract_responses_output_text({"status": "failed", "output": []})
            with self.assertRaisesRegex(RuntimeError, "empty_content"):
                _extract_responses_output_text({"status": "completed", "output": [{"type": "reasoning"}]})

            # 4) Router slot readiness, SystemOne -> openai_responses decision failover, and probe_model
            router = UnifiedModelRouter(
                reg,
                systemone_caller=lambda *_a, **_kw: (_ for _ in ()).throw(
                    DecisionClientError("http_502", status_code=502)
                ),
            )
            self.assertTrue(router.is_slot_ready(SLOT_TIER1_DECISION))
            self.assertTrue(router.is_slot_ready(SLOT_TIER2_RAG_CHAT))
            self.assertTrue(router.is_slot_ready(SLOT_RAG_EMBEDDING))

            decision_client = MagicMock()
            decision_client.responses.create.return_value = MagicMock(
                output_text='{"route": {"choice": "public_qa", "confidence": 0.92}}'
            )
            with patch("openai.OpenAI", return_value=decision_client):
                answers, _dur = router.evaluate_decision(
                    state={"question": "图书馆开放时间"},
                    questions={"route": {"type": "choice", "criteria": {"public_qa": "qa", "staff_action": "staff"}}},
                )
                self.assertEqual(answers["route"].choice, "public_qa")

                probe = router.probe_model("m_resp_chat")
                self.assertTrue(probe["ok"])
                self.assertEqual(probe["protocol"], "openai_responses")
                self.assertEqual(probe["message"], "OpenAI Responses 连通正常")

    def test_openai_responses_wire_roundtrip_and_no_redirect_over_loopback(self) -> None:
        received_requests: list[tuple[str, dict]] = []

        class _ResponsesHandler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length) if length > 0 else b"{}"
                payload = json.loads(raw.decode("utf-8"))
                received_requests.append((self.path, payload))
                if self.path == "/redirect/v1/responses":
                    self.send_response(307)
                    self.send_header("Location", "/v1/responses")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if self.path == "/v1/responses":
                    if payload.get("model") == "missing-output":
                        body = json.dumps({"id": "resp_missing", "object": "response", "status": "completed"}).encode("utf-8")
                    elif payload.get("model") == "null-content-then-valid":
                        body = json.dumps(
                            {
                                "id": "resp_null_content",
                                "object": "response",
                                "status": "completed",
                                "output": [
                                    {"id": "m0", "type": "message", "role": "assistant", "content": None},
                                    {
                                        "id": "m1",
                                        "type": "message",
                                        "role": "assistant",
                                        "content": [{"type": "output_text", "text": "recovered"}],
                                    },
                                ],
                            }
                        ).encode("utf-8")
                    else:
                        body = json.dumps(
                            {
                                "id": "resp_wire_1",
                                "object": "response",
                                "created_at": 1700000000,
                                "status": "completed",
                                "model": payload.get("model", "gpt-5-mini"),
                                "output": [
                                    {
                                        "id": "msg_1",
                                        "type": "message",
                                        "role": "assistant",
                                        "status": "completed",
                                        "content": [
                                            {
                                                "type": "output_text",
                                                "text": '{"route": {"choice": "public_qa", "confidence": 0.96}}',
                                                "annotations": [],
                                            }
                                        ],
                                    }
                                ],
                                "parallel_tool_calls": True,
                                "tool_choice": "auto",
                                "tools": [],
                            }
                        ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if self.path == "/v1/embeddings":
                    body = json.dumps(
                        {
                            "object": "list",
                            "data": [{"object": "embedding", "index": 0, "embedding": [0.25, 0.5, 0.75]}],
                            "model": payload.get("model", "text-embedding-3-small"),
                        }
                    ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_response(404)
                self.end_headers()

        server = ThreadingHTTPServer(("127.0.0.1", 0), _ResponsesHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            from support_backend.knowledge import _resolve_knowledge_config

            host, port = server.server_address
            with tempfile.TemporaryDirectory() as tmp:
                reg = ModelRegistry(Path(tmp) / "models.json", env={}, allow_private=True)
                reg.upsert_provider(
                    provider_id="p_ok",
                    name="Local Responses OK",
                    protocol="openai_responses",
                    base_url=f"http://{host}:{port}/v1/responses",
                    api_key="sk-local-resp-1234",
                    default_timeout_seconds=5.0,
                )
                reg.upsert_provider(
                    provider_id="p_redir",
                    name="Local Responses Redirect",
                    protocol="openai_responses",
                    base_url=f"http://{host}:{port}/redirect/v1",
                    api_key="sk-local-redir-1234",
                    default_timeout_seconds=5.0,
                )
                reg.upsert_model(
                    {
                        "id": "m_ok",
                        "name": "Local GPT-5",
                        "provider_id": "p_ok",
                        "model_name": "gpt-5-mini",
                        "capabilities": ["chat", "decision"],
                        "reasoning_effort": "low",
                        "reasoning_style": "openai_reasoning_effort",
                    }
                )
                reg.upsert_model(
                    {
                        "id": "m_redir",
                        "name": "Local Redirect",
                        "provider_id": "p_redir",
                        "model_name": "gpt-5-mini",
                        "capabilities": ["chat"],
                    }
                )
                reg.upsert_model(
                    {
                        "id": "m_missing_out",
                        "name": "Missing Output",
                        "provider_id": "p_ok",
                        "model_name": "missing-output",
                        "capabilities": ["chat"],
                    }
                )
                reg.upsert_model(
                    {
                        "id": "m_null_content",
                        "name": "Null Content Then Valid",
                        "provider_id": "p_ok",
                        "model_name": "null-content-then-valid",
                        "capabilities": ["chat"],
                    }
                )
                reg.upsert_model(
                    {
                        "id": "m_emb",
                        "name": "Local Emb",
                        "provider_id": "p_ok",
                        "model_name": "text-embedding-3-small",
                        "capabilities": ["embedding"],
                    }
                )
                reg.update_slots(
                    {
                        SLOT_TIER1_DECISION: {"primary": "m_ok", "fallbacks": []},
                        SLOT_TIER2_RAG_CHAT: {"primary": "m_redir", "fallbacks": ["m_ok"]},
                        SLOT_RAG_EMBEDDING: {"primary": "m_emb", "fallbacks": []},
                    }
                )
                router = UnifiedModelRouter(reg, transient_retries=0)
                answers, _dur = router.evaluate_decision(
                    state={"question": "图书馆开放时间"},
                    questions={"route": {"type": "choice", "criteria": {"public_qa": "qa"}}},
                )
                self.assertEqual(answers["route"].choice, "public_qa")

                # Redirecting primary fails (307 refused) and fails over to m_ok
                res = router.chat_text(
                    SLOT_TIER2_RAG_CHAT,
                    [
                        {"role": "system", "content": "Be concise."},
                        {"role": "user", "content": "hello"},
                    ],
                )
                self.assertTrue(res.fallback_used)
                self.assertEqual(res.model_id, "m_ok")

                # Real SDK Response with missing `output` raises RuntimeError("empty_content"), NOT TypeError
                m_missing_resolved = reg.resolve_model("m_missing_out")
                assert m_missing_resolved is not None
                with self.assertRaisesRegex(RuntimeError, "empty_content"):
                    _default_openai_responses_caller(
                        m_missing_resolved,
                        [{"role": "user", "content": "hi"}],
                        json_mode=False,
                        temperature=None,
                        timeout_seconds=5.0,
                        allow_private=True,
                    )

                # Real SDK Response with `content: null` before a valid message recovers text cleanly
                m_null_resolved = reg.resolve_model("m_null_content")
                assert m_null_resolved is not None
                recovered = _default_openai_responses_caller(
                    m_null_resolved,
                    [{"role": "user", "content": "hi"}],
                    json_mode=False,
                    temperature=None,
                    timeout_seconds=5.0,
                    allow_private=True,
                )
                self.assertEqual(recovered, "recovered")

                # Embedding slot on openai_responses provider with trailing /responses resolves & hits /v1/embeddings
                kcfg = _resolve_knowledge_config({}, model_router=router)
                self.assertTrue(kcfg.use_router_embedding)
                self.assertEqual(kcfg.embedding_model, "text-embedding-3-small")
                vecs = router.embed_texts(SLOT_RAG_EMBEDDING, ["开馆时间"])
                self.assertEqual(vecs, [[0.25, 0.5, 0.75]])

            # Verify exact wire paths and payloads sent by official OpenAI SDK
            paths = [p for p, _ in received_requests]
            self.assertEqual(
                paths,
                [
                    "/v1/responses",
                    "/redirect/v1/responses",
                    "/v1/responses",
                    "/v1/responses",
                    "/v1/responses",
                    "/v1/embeddings",
                ],
            )
            for path, payload in received_requests:
                if path.endswith("/responses"):
                    self.assertIs(payload["store"], False)
            dec_payload = received_requests[0][1]
            self.assertEqual(dec_payload["model"], "gpt-5-mini")
            self.assertEqual(dec_payload["reasoning"], {"effort": "low"})
            self.assertEqual(dec_payload["text"], {"format": {"type": "json_object"}})
            self.assertNotIn("instructions", dec_payload)
            self.assertIsInstance(dec_payload["input"], list)
            self.assertEqual(dec_payload["input"][0]["role"], "system")
            self.assertIn("json", dec_payload["input"][0]["content"].lower())
            self.assertEqual(dec_payload["input"][1]["role"], "user")
        finally:
            server.shutdown()
            server.server_close()

    def test_open_openai_client_pins_dns_and_blocks_ssrf_rebinding(self) -> None:
        import socket as _socket

        with tempfile.TemporaryDirectory() as tmp:
            reg = self._make_registry(tmp)
            resolved = reg.resolve_model("m_chat_1")
            assert resolved is not None

            fake_loopback = [(_socket.AF_INET, _socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443))]
            fake_metadata = [(_socket.AF_INET, _socket.SOCK_STREAM, 6, "", ("169.254.169.254", 443))]

            # DNS rebinding to loopback blocked when allow_private=False
            with patch("socket.getaddrinfo", return_value=fake_loopback):
                with _open_openai_client(resolved, 2.0, allow_private=False) as client:
                    with self.assertRaises(Exception) as ctx:
                        client.chat.completions.create(
                            model=resolved.model.model_name,
                            messages=[{"role": "user", "content": "hi"}],
                        )
                    chain: list[BaseException] = []
                    cur: BaseException | None = ctx.exception
                    while cur is not None and cur not in chain:
                        chain.append(cur)
                        cur = cur.__cause__ or cur.__context__
                    self.assertTrue(
                        any(isinstance(e, SSRFBlockedError) for e in chain),
                        msg=f"expected SSRFBlockedError in cause chain, got {chain!r}",
                    )

            # Metadata IP remains blocked even when allow_private=True
            with patch("socket.getaddrinfo", return_value=fake_metadata):
                with _open_openai_client(resolved, 2.0, allow_private=True) as client:
                    with self.assertRaises(Exception) as ctx2:
                        client.chat.completions.create(
                            model=resolved.model.model_name,
                            messages=[{"role": "user", "content": "hi"}],
                        )
                    chain2: list[BaseException] = []
                    cur2: BaseException | None = ctx2.exception
                    while cur2 is not None and cur2 not in chain2:
                        chain2.append(cur2)
                        cur2 = cur2.__cause__ or cur2.__context__
                    self.assertTrue(
                        any(isinstance(e, SSRFBlockedError) for e in chain2),
                        msg=f"expected SSRFBlockedError for metadata IP, got {chain2!r}",
                    )

if __name__ == "__main__":
    unittest.main()
