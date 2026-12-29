from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import MagicMock, patch
from support_backend.decision_client import (
    _MAX_RESPONSE_BYTES,
    DecisionClientError,
    SystemOneClient,
    build_systemone_url,
)
from support_backend.llm_client import UnifiedModelRouter, _parse_chat_decision_json
from support_backend.model_config import (
    SLOT_TIER1_DECISION,
    SLOT_TIER2_RAG_CHAT,
    ModelConfig,
    ModelRegistry,
    ModelsConfig,
    ProviderConfig,
    SlotConfig,
    bootstrap_config_from_env,
)

if __package__:
    from tests._model_config_and_router_fixtures import (
        _TestUnifiedModelRouterSupport,
    )
else:
    from _model_config_and_router_fixtures import (
        _TestUnifiedModelRouterSupport,
    )

class TestUnifiedModelRouterClientValidation(_TestUnifiedModelRouterSupport):
    def test_parse_chat_decision_json_confidence_and_slot_ready_protocol_guard(self) -> None:
        questions = {
            "r1": {"criteria": {"yes": "y", "no": "n"}},
            "r2": {"criteria": {"yes": "y", "no": "n"}},
            "r3": {"criteria": {"yes": "y", "no": "n"}},
            "r4": {"criteria": {"yes": "y", "no": "n"}},
        }
        parsed = _parse_chat_decision_json(
            {
                "r1": {"choice": "yes", "confidence": "0.87"},
                "r2": {"choice": "no"},
                "r3": {"choice": "yes", "confidence": 0},
                "r4": {"choice": "no", "confidence": 1},
            },
            questions,
        )
        self.assertAlmostEqual(parsed["r1"].confidence or 0.0, 0.87)
        self.assertIsNone(parsed["r2"].confidence)
        self.assertEqual(parsed["r3"].confidence, 0.0)
        self.assertEqual(parsed["r4"].confidence, 1.0)

        # is_slot_ready enforces protocol compatibility per slot
        with tempfile.TemporaryDirectory() as tmp:
            reg = self._make_registry(tmp)
            router = UnifiedModelRouter(reg)
            self.assertTrue(router.is_slot_ready(SLOT_TIER1_DECISION))
            self.assertTrue(router.is_slot_ready(SLOT_TIER2_RAG_CHAT))

            # Construct a registry whose tier2 chat slot only holds a systemone model (bypassing validate)
            bad_cfg = ModelsConfig(
                providers=(
                    ProviderConfig(
                        id="s1",
                        name="S1",
                        protocol="systemone",
                        base_url="https://sys1.example.com",
                        api_key="sk-sys1-1234",
                    ),
                ),
                models=(
                    ModelConfig(
                        id="m_s1",
                        name="Sys1",
                        provider_id="s1",
                        model_name="decision-model-preview",
                        capabilities=("decision",),
                    ),
                ),
                slots={SLOT_TIER2_RAG_CHAT: SlotConfig(primary="m_s1")},
            )
            fake_reg = MagicMock()
            fake_reg.resolve_slot.side_effect = bad_cfg.resolve_slot
            self.assertFalse(UnifiedModelRouter(fake_reg).is_slot_ready(SLOT_TIER2_RAG_CHAT))

    def test_systemone_client_refuses_http_redirects(self) -> None:
        redirected_hits: list[str] = []

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return

            def do_POST(self):
                if self.path == "/v1/systemone":
                    self.send_response(307)
                    self.send_header("Location", "/exfiltrate")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                redirected_hits.append(self.path)
                self.send_response(200)
                self.end_headers()

            def do_GET(self):
                redirected_hits.append(self.path)
                self.send_response(200)
                self.end_headers()

        server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with patch.dict(os.environ, {"SUPPORT_ALLOW_PRIVATE_MODEL_URLS": "true"}):
                client = SystemOneClient(
                    base_url=f"http://127.0.0.1:{port}",
                    api_key="sk-secret-bearer",
                    timeout_seconds=2.0,
                )
                with self.assertRaises(DecisionClientError) as ctx:
                    client.evaluate(
                        state="test",
                        questions={"route": {"type": "choice", "criteria": {"public_qa": "qa"}}},
                    )
                self.assertEqual(ctx.exception.reason_code, "http_307")
                self.assertEqual(ctx.exception.status_code, 307)
                self.assertEqual(redirected_hits, [])
        finally:
            server.shutdown()
            server.server_close()

    def test_decision_client_non_utf8_oversized_body_allow_private_and_input_validation(self) -> None:
        # 1) allow_private works explicitly without mutating os.environ; CR/LF api_key & invalid timeouts rejected
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("SUPPORT_ALLOW_PRIVATE_MODEL_URLS", None)
            self.assertEqual(
                build_systemone_url("http://127.0.0.1:8088", allow_private=True),
                "http://127.0.0.1:8088/v1/systemone",
            )
            with self.assertRaises(ValueError):
                SystemOneClient(
                    base_url="https://api.example.com",
                    api_key="sk-bad\r\nX-Injected: 1",
                )
            with self.assertRaises(ValueError):
                SystemOneClient(
                    base_url="https://api.example.com",
                    api_key="sk-trailing-lf\n",
                )

        # 2) HTTP 200 non-UTF-8 body -> DecisionClientError("invalid_json"); >1MiB -> DecisionClientError("response_too_large")
        mode = {"kind": "non_utf8"}

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or "0")
                if length:
                    self.rfile.read(length)
                if mode["kind"] == "non_utf8":
                    body = b"\xff\xfe\xfd\x80"
                else:
                    body = b"{" + (b" " * (_MAX_RESPONSE_BYTES + 16)) + b"}"
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            client = SystemOneClient(
                base_url=f"http://127.0.0.1:{port}",
                api_key="sk-local-test",
                timeout_seconds=2.0,
                allow_private=True,
            )
            # Invalid evaluate() timeout_seconds rejected before sending
            for bad_timeout in (0, -1.5, float("nan"), float("inf"), True, False):
                with self.assertRaises(ValueError):
                    client.evaluate(
                        state="test",
                        questions={"route": {"type": "choice", "criteria": {"public_qa": "qa"}}},
                        timeout_seconds=bad_timeout,  # type: ignore[arg-type]
                    )

            mode["kind"] = "non_utf8"
            with self.assertRaises(DecisionClientError) as ctx_utf8:
                client.evaluate(
                    state="test",
                    questions={"route": {"type": "choice", "criteria": {"public_qa": "qa"}}},
                )
            self.assertEqual(ctx_utf8.exception.reason_code, "invalid_json")

            mode["kind"] = "oversized"
            with self.assertRaises(DecisionClientError) as ctx_big:
                client.evaluate(
                    state="test",
                    questions={"route": {"type": "choice", "criteria": {"public_qa": "qa"}}},
                )
            self.assertEqual(ctx_big.exception.reason_code, "response_too_large")
        finally:
            server.shutdown()
            server.server_close()

    def test_model_config_env_allow_private_crlf_api_key_and_bootstrap_warning(self) -> None:
        # 1) env={"SUPPORT_ALLOW_PRIVATE_MODEL_URLS": "true"} works for bootstrap, registry upsert, and disk reload
        env_private = {
            "SUPPORT_ALLOW_PRIVATE_MODEL_URLS": "true",
            "SUPPORT_DECISION_BASE_URL": "http://127.0.0.1:8100",
            "SUPPORT_DECISION_API_KEY": "sk-priv-dec-1234",
            "RAG_LLM_API_BASE": "http://127.0.0.1:11434/v1",
            "RAG_LLM_API_KEY": "sk-priv-chat-1234",
            "RAG_LLM_MODEL": "qwen2.5",
        }
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("SUPPORT_ALLOW_PRIVATE_MODEL_URLS", None)
            cfg = bootstrap_config_from_env(env_private)
            self.assertEqual(len(cfg.providers), 2)
            self.assertEqual(cfg.provider_map()["env_systemone"].base_url, "http://127.0.0.1:8100")
            self.assertEqual(cfg.provider_map()["env_openai_chat"].base_url, "http://127.0.0.1:11434/v1")

            with tempfile.TemporaryDirectory() as tmp:
                cfg_path = Path(tmp) / "models.json"
                reg = ModelRegistry(cfg_path, env=env_private)
                reg.upsert_provider(
                    provider_id="local_vllm",
                    name="Local vLLM",
                    protocol="openai_chat",
                    base_url="https://10.0.0.8:8000/v1",
                    api_key="sk-lan-secret-1234",
                )
                # Fresh ModelRegistry instance reloading from disk respects env allow_private
                reg2 = ModelRegistry(cfg_path, env={"SUPPORT_ALLOW_PRIVATE_MODEL_URLS": "true"})
                self.assertEqual(reg2.get_config().provider_map()["local_vllm"].base_url, "https://10.0.0.8:8000/v1")

                # Reject CR/LF in ProviderConfig & upsert_provider api_key
                with self.assertRaises(ValueError):
                    ProviderConfig(
                        id="p_crlf",
                        name="Bad",
                        protocol="openai_chat",
                        base_url="https://api.example.com/v1",
                        api_key="sk-bad\r\nInject: 1",
                    )
                with self.assertRaises(ValueError):
                    ProviderConfig.from_dict(
                        {
                            "id": "p_crlf",
                            "name": "Bad",
                            "protocol": "openai_chat",
                            "base_url": "https://api.example.com/v1",
                            "api_key": "sk-bad\n",
                        }
                    )
                with self.assertRaises(ValueError):
                    reg.upsert_provider(
                        provider_id="p_crlf",
                        name="Bad",
                        protocol="openai_chat",
                        base_url="https://api.example.com/v1",
                        api_key="sk-bad\r\n",
                    )

        # 2) Invalid env provider logs safe warning without leaking api_key
        with self.assertLogs("uvicorn.error", level="WARNING") as logs:
            bad_cfg = bootstrap_config_from_env(
                {
                    "SUPPORT_DECISION_BASE_URL": "http://169.254.169.254/latest",
                    "SUPPORT_DECISION_API_KEY": "sk-never-log-me-9999",
                    "RAG_LLM_API_BASE": "http://localhost:8000/v1",
                    "RAG_LLM_API_KEY": "sk-never-log-chat-8888",
                    "RAG_LLM_MODEL": "gpt-4o",
                }
            )
        self.assertEqual(bad_cfg.providers, ())
        joined = "\n".join(logs.output)
        self.assertIn("Skipping env provider bootstrap: provider=env_systemone reason=ValueError", joined)
        self.assertIn("Skipping env provider bootstrap: provider=env_openai_chat reason=ValueError", joined)
        self.assertNotIn("sk-never-log-me-9999", joined)
        self.assertNotIn("sk-never-log-chat-8888", joined)

if __name__ == "__main__":
    unittest.main()
