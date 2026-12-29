import contextlib
import io
import logging
import os
import unittest
from unittest.mock import patch
from rag_poc.cli import (
    CHAT_PROBE_TEXT,
    CONFIG_CHECK_TIMEOUT_SECONDS,
    EMBEDDING_PROBE_TEXT,
    ApiConfig,
    PoCError,
    _embedding_model,
    _llm_model,
    _model_http_client,
    _probe_chat_endpoint,
    _probe_embedding_endpoint,
    load_api_config,
    main,
)

if __package__:
    from tests._rag_cli_fixtures import (
        _loopback_probe_server,
    )
else:
    from _rag_cli_fixtures import (
        _loopback_probe_server,
    )

class ConfigurationTests(unittest.TestCase):
    def tearDown(self):
        logging.disable(logging.NOTSET)
    def test_missing_embedding_settings_are_named_without_values(self):
        with self.assertRaises(PoCError) as caught:
            load_api_config({"RAG_EMBEDDING_API_KEY": "private-value"}, require_llm=False)

        message = str(caught.exception)
        self.assertIn("RAG_EMBEDDING_API_BASE", message)
        self.assertIn("RAG_EMBEDDING_MODEL", message)
        self.assertNotIn("private-value", message)

    def test_chat_and_embedding_settings_are_independent(self):
        values = {
            "RAG_LLM_API_BASE": "https://chat.example/v1",
            "RAG_LLM_API_KEY": "chat-key",
            "RAG_LLM_MODEL": "chat-model",
            "RAG_EMBEDDING_API_BASE": "https://embed.example/v1",
            "RAG_EMBEDDING_API_KEY": "embed-key",
            "RAG_EMBEDDING_MODEL": "embed-model",
        }
        config = load_api_config(values, require_llm=True)

        self.assertEqual(config.llm_api_base, "https://chat.example/v1")
        self.assertEqual(config.embedding_api_base, "https://embed.example/v1")
        self.assertEqual(config.embedding_model, "embed-model")

    def test_api_base_rejects_credentials_in_url_without_echoing_value(self):
        values = {
            "RAG_EMBEDDING_API_BASE": "https://user:private-value@embed.example/v1",
            "RAG_EMBEDDING_API_KEY": "key",
            "RAG_EMBEDDING_MODEL": "model",
        }
        with self.assertRaises(PoCError) as caught:
            load_api_config(values, require_llm=False)
        self.assertNotIn("private-value", str(caught.exception))

    def test_malformed_api_base_is_reported_without_echoing_value(self):
        values = {
            "RAG_EMBEDDING_API_BASE": "https://[private-value/v1",
            "RAG_EMBEDDING_API_KEY": "key",
            "RAG_EMBEDDING_MODEL": "model",
        }
        with self.assertRaises(PoCError) as caught:
            load_api_config(values, require_llm=False)
        self.assertNotIn("private-value", str(caught.exception))

    def test_config_requires_https_for_non_loopback_model_hosts(self):
        env = {
            "RAG_LLM_API_BASE": "https://chat.example/v1",
            "RAG_LLM_API_KEY": "chat-secret",
            "RAG_LLM_MODEL": "chat-model",
            "RAG_EMBEDDING_API_BASE": "https://embed.example/v1",
            "RAG_EMBEDDING_API_KEY": "embed-secret",
            "RAG_EMBEDDING_MODEL": "embed-model",
        }
        for name in ("RAG_LLM_API_BASE", "RAG_EMBEDDING_API_BASE"):
            for host in ("api.example.com", "192.168.1.10", "localhost.example.com"):
                with self.subTest(name=name, host=host):
                    with self.assertRaisesRegex(PoCError, "HTTPS"):
                        load_api_config({**env, name: f"http://{host}/v1"}, require_llm=True)

    def test_model_client_refuses_cleartext_before_connecting(self):
        with (
            _model_http_client() as client,
            patch("socket.create_connection", side_effect=AssertionError("unexpected TCP connection")),
        ):
            for url in ("http://192.168.1.10/v1", "ws://api.example.com/v1"):
                with self.subTest(url=url):
                    with self.assertRaisesRegex(PoCError, "HTTPS"):
                        client.get(url)

    def test_check_config_default_is_local_and_redacted(self):
        values = {
            "RAG_LLM_API_BASE": "https://chat.example/v1",
            "RAG_LLM_API_KEY": "chat-secret",
            "RAG_LLM_MODEL": "chat-model",
            "RAG_EMBEDDING_API_BASE": "https://embed.example/v1",
            "RAG_EMBEDDING_API_KEY": "embedding-secret",
            "RAG_EMBEDDING_MODEL": "embed-model",
        }
        stdout = io.StringIO()
        stderr = io.StringIO()
        with patch("rag_poc.cli.load_dotenv"), patch.dict(os.environ, values, clear=True):
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                status = main(["check-config"])

        self.assertEqual(status, 0)
        output = stdout.getvalue() + stderr.getvalue()
        self.assertIn("仅完成本地配置格式检查，未发送网络请求", output)
        self.assertIn("chat.example", output)
        self.assertIn("chat-model", output)
        self.assertNotIn("chat-secret", output)
        self.assertNotIn("embedding-secret", output)
        self.assertNotIn("https://chat.example/v1", output)
        self.assertNotIn("https://embed.example/v1", output)

    def test_check_config_only_config_reports_missing_settings(self):
        stdout = io.StringIO()
        stderr = io.StringIO()
        with patch("rag_poc.cli.load_dotenv"), patch.dict(os.environ, {}, clear=True):
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                status = main(["check-config", "--only-config"])

        self.assertEqual(status, 1)
        self.assertIn("RAG_EMBEDDING_API_BASE", stderr.getvalue())
        self.assertIn("RAG_LLM_API_BASE", stderr.getvalue())
        self.assertNotIn("private", stdout.getvalue() + stderr.getvalue())

    def _sample_api_config(self) -> ApiConfig:
        return ApiConfig(
            llm_api_base="https://chat.example/v1",
            llm_api_key="chat-secret",
            llm_model="chat-model",
            embedding_api_base="https://embed.example/v1",
            embedding_api_key="embedding-secret",
            embedding_model="embed-model",
        )

    def test_default_factories_omit_retry_and_timeout_overrides(self):
        config = self._sample_api_config()
        with (
            patch("llama_index.llms.openai_like.OpenAILike") as llm,
            patch("llama_index.embeddings.openai_like.OpenAILikeEmbedding") as embedding,
        ):
            _llm_model(config)
            _embedding_model(config)

        self.assertNotIn("max_retries", llm.call_args.kwargs)
        self.assertNotIn("timeout", llm.call_args.kwargs)
        self.assertNotIn("max_retries", embedding.call_args.kwargs)
        self.assertNotIn("timeout", embedding.call_args.kwargs)

    def test_probes_disable_retries_without_calling_network(self):
        config = self._sample_api_config()
        with (
            patch("rag_poc.cli._llm_model") as llm_factory,
            patch("rag_poc.cli._embedding_model") as embedding_factory,
        ):
            llm_factory.return_value.chat.return_value = object()
            embedding_factory.return_value.get_text_embedding.return_value = [0.0]
            _probe_chat_endpoint(config)
            _probe_embedding_endpoint(config)

        llm_factory.assert_called_once_with(
            config,
            timeout=CONFIG_CHECK_TIMEOUT_SECONDS,
            max_retries=0,
        )
        embedding_factory.assert_called_once_with(
            config,
            timeout=CONFIG_CHECK_TIMEOUT_SECONDS,
            max_retries=0,
        )
        chat_messages = llm_factory.return_value.chat.call_args.args[0]
        self.assertEqual(chat_messages[0].content, "Synthetic chat connectivity probe. Reply with one short word.")
        embedding_factory.return_value.get_text_embedding.assert_called_once_with(
            "Synthetic embedding connectivity probe."
        )

    def _live_environment(self, server):
        base = f"http://127.0.0.1:{server.server_port}/v1"
        return {
            "RAG_LLM_API_BASE": base,
            "RAG_LLM_API_KEY": "loopback-chat-secret",
            "RAG_LLM_MODEL": "chat-model",
            "RAG_EMBEDDING_API_BASE": base,
            "RAG_EMBEDDING_API_KEY": "loopback-embedding-secret",
            "RAG_EMBEDDING_MODEL": "embed-model",
        }, base

    def _run_live_with_environment(self, values):
        stdout = io.StringIO()
        stderr = io.StringIO()
        with patch("rag_poc.cli.load_dotenv"), patch.dict(os.environ, values, clear=True):
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                status = main(["check-config", "--live"])
        return status, stdout.getvalue() + stderr.getvalue()

    def test_live_check_uses_real_adapters_against_loopback_server(self):
        with _loopback_probe_server() as server:
            values, full_base = self._live_environment(server)
            status, output = self._run_live_with_environment(values)

            self.assertEqual(status, 0)
            self.assertIn("通过：LLM chat endpoint 最小请求。", output)
            self.assertIn("通过：embedding endpoint 最小请求。", output)
            self.assertNotIn(values["RAG_LLM_API_KEY"], output)
            self.assertNotIn(values["RAG_EMBEDDING_API_KEY"], output)
            self.assertNotIn(full_base, output)

            requests_by_path = {request["path"]: request for request in server.requests}
            self.assertEqual(
                set(requests_by_path),
                {"/v1/chat/completions", "/v1/embeddings"},
            )
            chat_request = requests_by_path["/v1/chat/completions"]
            chat_headers = {key.lower(): value for key, value in chat_request["headers"].items()}
            self.assertEqual(
                chat_headers["authorization"],
                f"Bearer {values['RAG_LLM_API_KEY']}",
            )
            self.assertEqual(chat_request["body"]["model"], "chat-model")
            self.assertEqual(chat_request["body"]["messages"][0]["content"], CHAT_PROBE_TEXT)

            embedding_request = requests_by_path["/v1/embeddings"]
            embedding_headers = {
                key.lower(): value for key, value in embedding_request["headers"].items()
            }
            self.assertEqual(
                embedding_headers["authorization"],
                f"Bearer {values['RAG_EMBEDDING_API_KEY']}",
            )
            embedding_input = embedding_request["body"]["input"]
            if isinstance(embedding_input, list):
                self.assertEqual(embedding_input, [EMBEDDING_PROBE_TEXT])
            else:
                self.assertEqual(embedding_input, EMBEDDING_PROBE_TEXT)

    def test_live_check_refuses_model_redirects(self):
        with _loopback_probe_server(status_code=307) as server:
            values, base = self._live_environment(server)
            values["RAG_LLM_API_BASE"] = base.replace("127.0.0.1", "localhost")
            status, output = self._run_live_with_environment(values)

            self.assertEqual(status, 1)
            self.assertIn("chat endpoint 未通过", output)
            self.assertIn("embedding endpoint 未通过", output)
            self.assertEqual(
                [request["path"] for request in server.requests],
                ["/v1/chat/completions", "/v1/embeddings"],
            )

    def test_live_check_401_is_nonzero_and_redacted(self):
        with _loopback_probe_server(status_code=401) as server:
            values, full_base = self._live_environment(server)
            status, output = self._run_live_with_environment(values)

            self.assertEqual(status, 1)
            self.assertIn("chat endpoint 未通过", output)
            self.assertIn("embedding endpoint 未通过", output)
            self.assertNotIn(values["RAG_LLM_API_KEY"], output)
            self.assertNotIn(values["RAG_EMBEDDING_API_KEY"], output)
            self.assertNotIn(full_base, output)
            self.assertNotIn("sensitive provider body", output)
            self.assertEqual(
                {request["path"] for request in server.requests},
                {"/v1/chat/completions", "/v1/embeddings"},
            )

if __name__ == "__main__":
    from test_cli_provider_and_corpus import OfflineHelperTests as _OfflineHelperTests
    from test_cli_citations_and_index import OfflineHelperTestsCitationsAndIndex as _OfflineHelperTestsCitationsAndIndex
    from test_cli_index_recovery import IndexRecoveryTests as _IndexRecoveryTests
    unittest.main()
