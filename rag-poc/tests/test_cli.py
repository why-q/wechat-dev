import contextlib
import io
import json
import logging
import os
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from llama_index.core.schema import NodeWithScore, TextNode

class _LoopbackProbeHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        raw_body = self.rfile.read(length)
        self.server.requests.append(
            {
                "path": self.path,
                "headers": dict(self.headers),
                "body": json.loads(raw_body),
            }
        )
        if self.server.status_code != 200:
            response = b'{"error":{"message":"sensitive provider body"}}'
            self.send_response(self.server.status_code)
            if self.server.status_code == 307 and self.path.startswith("/v1/"):
                self.send_header("Location", "/redirect-target")
        elif self.path.endswith("/chat/completions"):
            response = json.dumps(
                {
                    "id": "local-chat",
                    "object": "chat.completion",
                    "created": 0,
                    "model": "chat-model",
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": "ok"},
                            "finish_reason": "stop",
                        }
                    ],
                }
            ).encode()
            self.send_response(200)
        elif self.path.endswith("/embeddings"):
            response = json.dumps(
                {
                    "object": "list",
                    "data": [{"object": "embedding", "embedding": [0.1, 0.2], "index": 0}],
                    "model": "embed-model",
                }
            ).encode()
            self.send_response(200)
        else:
            response = b'{"error":{"message":"unexpected path"}}'
            self.send_response(404)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(response)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(response)

    def log_message(self, format, *args):
        return


@contextlib.contextmanager
def _loopback_probe_server(status_code=200):
    server = ThreadingHTTPServer(("127.0.0.1", 0), _LoopbackProbeHandler)
    server.daemon_threads = True
    server.requests = []
    server.status_code = status_code
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

from rag_poc.cli import (
    ABSTENTION_TEXT,
    CHAT_PROBE_TEXT,
    CONFIG_CHECK_TIMEOUT_SECONDS,
    DEFAULT_CORPUS_DIR,
    DEFAULT_INDEX_DIR,
    DEFAULT_MIN_SCORE,
    DEFAULT_NLTK_DATA_DIR,
    EMBEDDING_PROBE_TEXT,
    RAG_REQUEST_TIMEOUT_SECONDS,
    ApiConfig,
    PoCError,
    RagStageError,
    RagResponder,
    _embedding_model,
    _env_path,
    _llm_model,
    _model_http_client,
    _probe_chat_endpoint,
    _probe_embedding_endpoint,
    build_index,
    citation_source_references,
    configure_nltk_data_cache,
    load_api_config,
    main,
    qualifying_sources,
    source_reference,
    strip_model_links,
    supported_corpus_files,
    synthesize_if_supported,
    validate_chunk_settings,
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


class OfflineHelperTests(unittest.TestCase):

    def test_rag_responder_uses_bounded_provider_requests(self):
        config = ApiConfig(
            llm_api_base="https://chat.example/v1",
            llm_api_key="chat-secret",
            llm_model="chat-model",
            embedding_api_base="https://embed.example/v1",
            embedding_api_key="embedding-secret",
            embedding_model="embed-model",
        )
        fake_settings = SimpleNamespace(embed_model=None, llm=None)
        with (
            patch("rag_poc.cli.load_api_config", return_value=config),
            patch("llama_index.core.Settings", new=fake_settings),
            patch("rag_poc.cli.configure_nltk_data_cache"),
            patch("rag_poc.cli._embedding_model") as embedding_factory,
            patch("rag_poc.cli._llm_model") as llm_factory,
            patch("rag_poc.cli.load_index", return_value=object()),
            patch(
                "llama_index.core.query_engine.CitationQueryEngine.from_args",
                return_value=object(),
            ) as from_args,
        ):
            RagResponder(index_dir=Path("unused-index"), corpus_dir=Path("unused-corpus"))

        embedding_factory.assert_called_once_with(
            config, timeout=30.0, max_retries=0
        )
        llm_factory.assert_called_once_with(
            config, timeout=30.0, max_retries=0
        )
        self.assertIs(from_args.call_args.kwargs["llm"], llm_factory.return_value)
        self.assertIs(from_args.call_args.kwargs["embed_model"], embedding_factory.return_value)
        self.assertIsNone(fake_settings.embed_model)
        self.assertIsNone(fake_settings.llm)

    def test_rag_responder_serializes_concurrent_model_queries(self):
        responder = object.__new__(RagResponder)
        responder.query_engine = object()
        responder.min_score = DEFAULT_MIN_SCORE
        responder.corpus_dir = Path("unused-corpus")
        responder._query_lock = threading.Lock()
        first_entered = threading.Event()
        second_entered = threading.Event()
        release_first = threading.Event()
        active = 0
        max_active = 0
        calls = 0
        guard = threading.Lock()
        answers = []
        errors = []

        def synthesize(*_args):
            nonlocal active, max_active, calls
            with guard:
                calls += 1
                call = calls
                active += 1
                max_active = max(max_active, active)
            if call == 1:
                first_entered.set()
                release_first.wait(2)
            else:
                second_entered.set()
            with guard:
                active -= 1
            return None

        def answer():
            try:
                answers.append(responder.answer("合成问题"))
            except Exception as error:
                errors.append(error)

        with patch("rag_poc.cli.synthesize_if_supported", side_effect=synthesize):
            first = threading.Thread(target=answer)
            second = threading.Thread(target=answer)
            first.start()
            self.assertTrue(first_entered.wait(1))
            second.start()
            self.assertFalse(second_entered.wait(0.05))
            release_first.set()
            self.assertTrue(second_entered.wait(1))
            first.join(2)
            second.join(2)

        self.assertFalse(first.is_alive() or second.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(answers, [ABSTENTION_TEXT, ABSTENTION_TEXT])
        self.assertEqual(max_active, 1)

    def test_rag_responder_blank_question_raises_rag_stage_error(self):
        responder = object.__new__(RagResponder)
        responder.query_engine = object()
        responder.min_score = DEFAULT_MIN_SCORE
        responder.corpus_dir = Path("unused-corpus")
        responder._query_lock = threading.Lock()
        with self.assertRaises(RagStageError) as caught:
            responder.answer("   \t\n ")
        self.assertEqual(caught.exception.code, "empty_question")
        self.assertIsInstance(caught.exception, PoCError)
    def test_empty_or_unsupported_corpus_fails_before_any_api_setup(self):
        with tempfile.TemporaryDirectory() as temporary_dir:
            corpus = Path(temporary_dir)
            with self.assertRaisesRegex(PoCError, "语料目录为空"):
                supported_corpus_files(corpus)

            (corpus / "scan.png").write_bytes(b"not a supported corpus file")
            with self.assertRaises(PoCError) as caught:
                supported_corpus_files(corpus)
            self.assertIn("没有受支持的文件", str(caught.exception))

    def test_supported_files_are_pdf_text_or_markdown(self):
        with tempfile.TemporaryDirectory() as temporary_dir:
            corpus = Path(temporary_dir)
            pdf = corpus / "book.PDF"
            markdown = corpus / "guide.md"
            unsupported = corpus / "image.png"
            for path in (pdf, markdown, unsupported):
                path.write_bytes(b"local test fixture")

            self.assertEqual(
                supported_corpus_files(corpus),
                [pdf, markdown],
            )

    def test_index_uses_only_tier2_in_project_corpus_and_keeps_custom_corpus_generic(self):
        with tempfile.TemporaryDirectory() as temporary_dir:
            root = Path(temporary_dir)
            project = root / "corpus"
            custom = root / "custom"
            nested = custom / "nested"
            project.mkdir()
            nested.mkdir(parents=True)
            public = project / "0. public.md"
            guide = nested / "guide.TXT"
            for path in (public, guide, project / "1. preset.md", project / "9. background.md"):
                path.write_text("synthetic corpus fixture", encoding="utf-8")
            outside = root / "outside"
            outside.mkdir()
            private = outside / "0. outside.md"
            private.write_text("private fixture", encoding="utf-8")
            for directory in (project, custom):
                (directory / "0. linked.md").symlink_to(private)
                (directory / "outside").symlink_to(outside, target_is_directory=True)

            with (
                patch("rag_poc.cli.DEFAULT_CORPUS_DIR", project),
                patch("rag_poc.cli.load_dotenv"),
                patch("rag_poc.cli.load_api_config"),
                patch("rag_poc.cli.configure_nltk_data_cache"),
                patch("rag_poc.cli._embedding_model"),
                patch("llama_index.core.SimpleDirectoryReader") as reader,
                patch("llama_index.core.node_parser.SentenceSplitter"),
                patch("llama_index.core.VectorStoreIndex"),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                index_dir = root / "index"
                self.assertEqual(main(["index", "--index-dir", str(index_dir)]), 0)
                self.assertEqual(reader.call_args.kwargs["input_files"], [str(public)])
                self.assertEqual(main(["index", "--corpus", str(custom), "--index-dir", str(index_dir)]), 0)
                self.assertEqual(reader.call_args.kwargs["input_files"], [str(guide)])

            alias = root / "alias"
            alias.symlink_to(root, target_is_directory=True)
            for directory in (custom / "outside", alias / "custom"):
                with self.assertRaisesRegex(PoCError, "符号链接"):
                    supported_corpus_files(directory)

    def test_chunk_overlap_must_be_smaller_than_chunk(self):
        validate_chunk_settings(512, 80)
        with self.assertRaisesRegex(PoCError, "--chunk-overlap"):
            validate_chunk_settings(128, 128)

    def test_private_nltk_cache_allows_sentence_splitter_and_reuses_copy(self):
        from llama_index.core import Document
        from llama_index.core.node_parser import SentenceSplitter
        from llama_index.core.utils import globals_helper
        from nltk import data as nltk_data

        prior_env = os.environ.get("NLTK_DATA")
        prior_nltk_paths = list(nltk_data.path)
        prior_helper_state = (
            globals_helper._nltk_data_dir,
            globals_helper._stopwords,
            globals_helper._punkt_tokenizer,
        )
        try:
            with tempfile.TemporaryDirectory() as temporary_dir:
                cache = Path(temporary_dir) / "nltk_data"
                configure_nltk_data_cache(cache)
                english_dir = cache / "corpora" / "stopwords" / "english"
                tokenizer_dir = cache / "tokenizers" / "punkt_tab" / "english"
                files = [
                    path
                    for root in (english_dir, tokenizer_dir)
                    for path in root.rglob("*")
                    if path.is_file()
                ]
                self.assertTrue(files)
                self.assertEqual({path.stat().st_nlink for path in files}, {1})
                self.assertEqual({path.stat().st_mode & 0o777 for path in files}, {0o600})
                self.assertEqual(cache.stat().st_mode & 0o777, 0o700)
                first_inode = files[0].stat().st_ino

                nodes = SentenceSplitter(
                    chunk_size=128, chunk_overlap=0
                ).get_nodes_from_documents(
                    [Document(text="The library opens at nine. It closes at five.")],
                    show_progress=False,
                )
                self.assertTrue(nodes)
                self.assertEqual(
                    " ".join(node.text for node in nodes),
                    "The library opens at nine. It closes at five.",
                )

                configure_nltk_data_cache(cache)
                self.assertEqual(files[0].stat().st_ino, first_inode)
        finally:
            nltk_data.path[:] = prior_nltk_paths
            (
                globals_helper._nltk_data_dir,
                globals_helper._stopwords,
                globals_helper._punkt_tokenizer,
            ) = prior_helper_state
            if prior_env is None:
                os.environ.pop("NLTK_DATA", None)
            else:
                os.environ["NLTK_DATA"] = prior_env

    def test_similarity_gate_abstains_when_evidence_is_below_threshold(self):
        hits = [SimpleNamespace(score=0.19), SimpleNamespace(score=0.08)]
        self.assertEqual(qualifying_sources(hits, DEFAULT_MIN_SCORE), [])
        self.assertEqual(qualifying_sources(hits, 0.1), hits[:1])

    def test_source_reference_uses_corpus_relative_path_and_available_page(self):
        with tempfile.TemporaryDirectory() as temporary_dir:
            corpus = Path(temporary_dir)
            metadata = {
                "file_path": str(corpus / "rules" / "hours.pdf"),
                "file_name": "hours.pdf",
                "page_label": "4",
            }
            self.assertEqual(
                source_reference(2, metadata, corpus),
                "[2] rules/hours.pdf — 第 4 页",
            )

    def test_source_reference_preserves_page_zero(self):
        with tempfile.TemporaryDirectory() as temporary_dir:
            corpus = Path(temporary_dir)
            self.assertEqual(
                source_reference(
                    1,
                    {"file_path": str(corpus / "guide.pdf"), "page_number": 0},
                    corpus,
                ),
                "[1] guide.pdf — 第 0 页",
            )
            self.assertEqual(
                source_reference(
                    2,
                    {"file_path": str(corpus / "guide.pdf"), "page_label": "", "page": 0},
                    corpus,
                ),
                "[2] guide.pdf — 第 0 页",
            )

    def test_citation_numbers_follow_returned_source_nodes_and_metadata(self):
        with tempfile.TemporaryDirectory() as temporary_dir:
            corpus = Path(temporary_dir)
            source_nodes = [
                NodeWithScore(
                    node=TextNode(
                        text="Source 1:\nThe library opens at nine.",
                        metadata={
                            "file_path": str(corpus / "rules" / "hours.pdf"),
                            "file_name": "hours.pdf",
                            "page_label": "4",
                        },
                    ),
                    score=0.8,
                ),
                NodeWithScore(
                    node=TextNode(
                        text="Source 2:\nHours are listed here.",
                        metadata={
                            "file_path": str(corpus / "guide.md"),
                            "file_name": "guide.md",
                            "heading": "Hours",
                        },
                    ),
                    score=0.7,
                ),
            ]

            self.assertEqual(
                citation_source_references(source_nodes, corpus),
                [
                    '[1] rules/hours.pdf — 第 4 页 — “The library opens at nine.”',
                    '[2] guide.md — Hours — “Hours are listed here.”',
                ],
            )

            mismatched = NodeWithScore(
                node=TextNode(text="Source 2:\nWrong numbering", metadata={}),
                score=0.5,
            )
            with self.assertRaisesRegex(PoCError, "编号"):
                citation_source_references([mismatched], corpus)

    def test_same_file_chunk_citations_include_distinct_truncated_excerpts(self):
        with tempfile.TemporaryDirectory() as temporary_dir:
            corpus = Path(temporary_dir)
            source_path = corpus / "guide.md"
            source_nodes = [
                NodeWithScore(
                    node=TextNode(
                        text="Source 1:\nFirst chunk covers opening hours.",
                        metadata={"file_path": str(source_path), "file_name": "guide.md"},
                    ),
                    score=0.8,
                ),
                NodeWithScore(
                    node=TextNode(
                        text="Source 2:\nSecond chunk covers overdue notices.",
                        metadata={"file_path": str(source_path), "file_name": "guide.md"},
                    ),
                    score=0.7,
                ),
            ]

            references = citation_source_references(source_nodes, corpus)

            self.assertEqual(
                references,
                [
                    '[1] guide.md — “First chunk covers opening hours.”',
                    '[2] guide.md — “Second chunk covers overdue notices.”',
                ],
            )
            self.assertNotEqual(
                references[0].split(" — “", 1)[1],
                references[1].split(" — “", 1)[1],
            )

    def test_empty_or_invalid_citation_content_is_rejected(self):
        with tempfile.TemporaryDirectory() as temporary_dir:
            corpus = Path(temporary_dir)
            metadata = {"file_path": str(corpus / "guide.md"), "file_name": "guide.md"}
            empty = NodeWithScore(
                node=TextNode(text="Source 1:\n  \t\n", metadata=metadata), score=0.8
            )
            with self.assertRaisesRegex(PoCError, "文本摘录"):
                citation_source_references([empty], corpus)

            invalid_prefix = NodeWithScore(
                node=TextNode(text="Source 2:\nSome source text", metadata=metadata), score=0.8
            )
            with self.assertRaisesRegex(PoCError, "编号"):
                citation_source_references([invalid_prefix], corpus)


    def test_citation_excerpt_is_truncated_by_unicode_character_count(self):
        with tempfile.TemporaryDirectory() as temporary_dir:
            corpus = Path(temporary_dir)
            excerpt = "甲" * 45
            node = NodeWithScore(
                node=TextNode(
                    text=f"Source 1:\n{excerpt}",
                    metadata={"file_path": str(corpus / "guide.md")},
                ),
                score=0.8,
            )

            reference = citation_source_references([node], corpus)[0]

            rendered_excerpt = reference.split(" — “", 1)[1][:-1]
            self.assertEqual(len(rendered_excerpt), 40)
            self.assertTrue(rendered_excerpt.endswith("…"))

    def test_low_score_path_retrieves_once_and_skips_synthesis(self):
        class RecordingQueryEngine:
            def __init__(self, scores):
                self.nodes = [SimpleNamespace(score=score) for score in scores]
                self.retrieve_calls = 0
                self.synthesize_calls = 0

            def retrieve(self, query_bundle):
                self.retrieve_calls += 1
                return self.nodes

            def synthesize(self, query_bundle, nodes):
                self.synthesize_calls += 1
                self.synthesized_nodes = nodes
                return object()

        query = object()
        below_threshold = RecordingQueryEngine([0.19, 0.08])
        self.assertIsNone(
            synthesize_if_supported(below_threshold, query, DEFAULT_MIN_SCORE)
        )
        self.assertEqual(below_threshold.retrieve_calls, 1)
        self.assertEqual(below_threshold.synthesize_calls, 0)

        sufficient = RecordingQueryEngine([0.8, 0.1])
        self.assertIsNotNone(
            synthesize_if_supported(sufficient, query, DEFAULT_MIN_SCORE)
        )
        self.assertEqual(sufficient.retrieve_calls, 1)
        self.assertEqual(sufficient.synthesize_calls, 1)
        self.assertEqual(sufficient.synthesized_nodes, sufficient.nodes[:1])

    def test_retrieval_and_synthesis_errors_have_distinct_safe_stages(self):
        secret_detail = "private endpoint and credential detail"

        class RetrieveFailure:
            def retrieve(self, _query):
                raise RuntimeError(secret_detail)

        with self.assertRaises(RagStageError) as retrieval_error:
            synthesize_if_supported(RetrieveFailure(), object(), DEFAULT_MIN_SCORE)
        self.assertEqual(retrieval_error.exception.code, "embedding_retrieval_failed")
        self.assertEqual(retrieval_error.exception.cause_type, "RuntimeError")
        self.assertNotIn(secret_detail, str(retrieval_error.exception))

        class SynthesisFailure:
            def retrieve(self, _query):
                return [SimpleNamespace(score=0.9)]

            def synthesize(self, _query, _nodes):
                raise RuntimeError(secret_detail)

        with self.assertRaises(RagStageError) as synthesis_error:
            synthesize_if_supported(SynthesisFailure(), object(), DEFAULT_MIN_SCORE)
        self.assertEqual(synthesis_error.exception.code, "llm_synthesis_failed")
        self.assertEqual(synthesis_error.exception.cause_type, "RuntimeError")
        self.assertNotIn(secret_detail, str(synthesis_error.exception))

    def test_citation_errors_are_reported_as_citation_validation(self):
        class Response:
            source_nodes = []

            def __str__(self):
                return "synthetic answer"

        responder = object.__new__(RagResponder)
        responder.query_engine = object()
        responder.min_score = DEFAULT_MIN_SCORE
        responder.corpus_dir = Path("unused-corpus")
        responder._query_lock = threading.Lock()
        with patch("rag_poc.cli.synthesize_if_supported", return_value=Response()):
            with patch(
                "rag_poc.cli.citation_source_references",
                side_effect=PoCError("citation source numbering mismatch"),
            ):
                with self.assertRaises(RagStageError) as caught:
                    responder.answer("synthetic question")
        self.assertEqual(caught.exception.code, "citation_validation_failed")
        self.assertIn("numbering mismatch", str(caught.exception))

    def test_answer_rejects_citation_numbers_absent_from_returned_sources(self):
        source = NodeWithScore(
            node=TextNode(text="Source 1:\n周一开门。", metadata={"file_name": "hours.md"}),
            score=0.8,
        )

        class Response:
            source_nodes = [source]
            answer = "周一开门[1]。"

            def __str__(self):
                return self.answer

        responder = object.__new__(RagResponder)
        responder.query_engine = object()
        responder.min_score = DEFAULT_MIN_SCORE
        responder.corpus_dir = Path("unused-corpus")
        responder._query_lock = threading.Lock()
        response = Response()
        with patch("rag_poc.cli.synthesize_if_supported", return_value=response):
            self.assertIn('[1] hours.md — “周一开门。”', responder.answer("何时开门？"))
            for answer in ("周一开门[1]，周二也开门[2]。", "周一开门。", "周一开门[0]。"):
                response.answer = answer
                with self.subTest(answer=answer):
                    with self.assertRaises(RagStageError) as caught:
                        responder.answer("何时开门？")
                    self.assertEqual(caught.exception.code, "citation_validation_failed")
            response.answer = ABSTENTION_TEXT
            self.assertEqual(responder.answer("何时开门？"), ABSTENTION_TEXT)

    def test_model_urls_are_removed_from_answer(self):
        answer = "详情见 [馆藏页面](https://example.org/page) 或 https://example.org/raw"
        sanitized = strip_model_links(answer)
        self.assertNotIn("https://", sanitized)
        self.assertIn("馆藏页面", sanitized)
        self.assertIn("[外部链接已省略]", sanitized)
        self.assertNotIn("www.example", strip_model_links("[页面](www.example.com)"))

    def test_strip_model_links_preserves_adjacent_chinese_text(self):
        answer = "请访问https://lib.stu.edu.cn/hours?campus=main查看开放时间，或www.example.com/guide了解详情。"
        sanitized = strip_model_links(answer)
        self.assertEqual(
            sanitized,
            "请访问[外部链接已省略]查看开放时间，或[外部链接已省略]了解详情。",
        )

    def test_strip_model_links_preserves_citations_and_surrounding_parens_or_punctuation(self):
        self.assertEqual(
            strip_model_links("详情见 https://lib.stu.edu.cn/guide[1] 与 (https://lib.stu.edu.cn/faq)."),
            "详情见 [外部链接已省略][1] 与 ([外部链接已省略]).",
        )
        self.assertEqual(
            strip_model_links("见(https://lib.stu.edu.cn/guide)[2]"),
            "见([外部链接已省略])[2]",
        )
        self.assertEqual(
            strip_model_links("见(https://en.wikipedia.org/wiki/Library_(book)),"),
            "见([外部链接已省略]),",
        )

    def test_empty_env_paths_fall_back_to_defaults_instead_of_cwd(self):
        with patch.dict(
            os.environ,
            {
                "RAG_NLTK_DATA_DIR": "",
                "RAG_INDEX_DIR": "   ",
                "RAG_CORPUS_DIR": "",
            },
            clear=False,
        ):
            self.assertEqual(_env_path("RAG_NLTK_DATA_DIR", DEFAULT_NLTK_DATA_DIR), DEFAULT_NLTK_DATA_DIR)
            self.assertEqual(_env_path("RAG_INDEX_DIR", DEFAULT_INDEX_DIR), DEFAULT_INDEX_DIR)
            self.assertEqual(_env_path("RAG_CORPUS_DIR", DEFAULT_CORPUS_DIR), DEFAULT_CORPUS_DIR)

    def test_configure_nltk_data_cache_populates_preexisting_empty_directory(self):
        from llama_index.core.utils import globals_helper
        from nltk import data as nltk_data

        prior_env = os.environ.get("NLTK_DATA")
        prior_nltk_paths = list(nltk_data.path)
        prior_helper_state = (
            globals_helper._nltk_data_dir,
            globals_helper._stopwords,
            globals_helper._punkt_tokenizer,
        )
        try:
            with tempfile.TemporaryDirectory() as temporary_dir:
                empty_cache = Path(temporary_dir) / "nltk_data"
                empty_cache.mkdir(mode=0o700)
                configure_nltk_data_cache(empty_cache)
                self.assertTrue((empty_cache / "corpora" / "stopwords").is_dir())
                self.assertTrue((empty_cache / "tokenizers" / "punkt_tab").is_dir())
        finally:
            nltk_data.path[:] = prior_nltk_paths
            (
                globals_helper._nltk_data_dir,
                globals_helper._stopwords,
                globals_helper._punkt_tokenizer,
            ) = prior_helper_state
            if prior_env is None:
                os.environ.pop("NLTK_DATA", None)
            else:
                os.environ["NLTK_DATA"] = prior_env

    def test_configure_nltk_data_cache_repairs_missing_resource_in_partial_directory(self):
        import shutil

        from llama_index.core import Document
        from llama_index.core.node_parser import SentenceSplitter
        from llama_index.core.utils import globals_helper
        from nltk import data as nltk_data

        prior_env = os.environ.get("NLTK_DATA")
        prior_nltk_paths = list(nltk_data.path)
        prior_helper_state = (
            globals_helper._nltk_data_dir,
            globals_helper._stopwords,
            globals_helper._punkt_tokenizer,
        )
        try:
            with tempfile.TemporaryDirectory() as temporary_dir:
                cache = Path(temporary_dir) / "nltk_data"
                configure_nltk_data_cache(cache)
                shutil.rmtree(cache / "tokenizers" / "punkt_tab")

                configure_nltk_data_cache(cache)

                self.assertTrue((cache / "corpora" / "stopwords").is_dir())
                self.assertTrue((cache / "tokenizers" / "punkt_tab" / "english").is_dir())
                nodes = SentenceSplitter(
                    chunk_size=128, chunk_overlap=0
                ).get_nodes_from_documents(
                    [Document(text="The library opens at nine. It closes at five.")],
                    show_progress=False,
                )
                self.assertTrue(nodes)
        finally:
            nltk_data.path[:] = prior_nltk_paths
            (
                globals_helper._nltk_data_dir,
                globals_helper._stopwords,
                globals_helper._punkt_tokenizer,
            ) = prior_helper_state
            if prior_env is None:
                os.environ.pop("NLTK_DATA", None)
            else:
                os.environ["NLTK_DATA"] = prior_env
    def test_main_restores_logging_disable_level(self):
        logging.disable(logging.NOTSET)
        with patch("rag_poc.cli.load_dotenv"), patch.dict(os.environ, {}, clear=True):
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                status = main(["check-config", "--only-config"])
        self.assertEqual(status, 1)
        self.assertEqual(logging.root.manager.disable, logging.NOTSET)

    def test_build_index_stages_and_swaps_atomically(self):
        with tempfile.TemporaryDirectory() as temporary_dir:
            root = Path(temporary_dir)
            corpus = root / "corpus"
            corpus.mkdir()
            (corpus / "doc.md").write_text("Library hours", encoding="utf-8")
            index_dir = root / "index"
            index_dir.mkdir()
            os.chmod(index_dir, 0o750)
            (index_dir / "old.json").write_text("old", encoding="utf-8")

            env_values = {
                "RAG_EMBEDDING_API_BASE": "https://embed.example/v1",
                "RAG_EMBEDDING_API_KEY": "embed-key",
                "RAG_EMBEDDING_MODEL": "embed-model",
            }
            seen_persist_dirs: list[Path] = []

            class FakeStorageContext:
                def persist(self, *, persist_dir: str):
                    p = Path(persist_dir)
                    seen_persist_dirs.append(p)
                    sub = p / "nested"
                    sub.mkdir(mode=0o700)
                    docstore = p / "docstore.json"
                    docstore.write_text("new", encoding="utf-8")
                    os.chmod(docstore, 0o600)
                    nested_file = sub / "shard.json"
                    nested_file.write_text("shard", encoding="utf-8")
                    os.chmod(nested_file, 0o600)

            fake_index = SimpleNamespace(storage_context=FakeStorageContext())
            with (
                patch.dict(os.environ, env_values, clear=False),
                patch("rag_poc.cli.configure_nltk_data_cache"),
                patch("rag_poc.cli._embedding_model", return_value=object()),
                patch("llama_index.core.SimpleDirectoryReader") as reader_cls,
                patch("llama_index.core.node_parser.SentenceSplitter") as splitter_cls,
                patch("llama_index.core.VectorStoreIndex", return_value=fake_index),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                reader_cls.return_value.load_data.return_value = [object()]
                splitter_cls.return_value.get_nodes_from_documents.return_value = [object()]
                build_index(corpus, index_dir)

            self.assertEqual(len(seen_persist_dirs), 1)
            self.assertNotEqual(seen_persist_dirs[0], index_dir)
            self.assertEqual(seen_persist_dirs[0].parent, index_dir.parent)
            self.assertTrue((index_dir / "docstore.json").is_file())
            self.assertFalse((index_dir / "old.json").exists())
            # Preserves pre-existing index_dir mode and sets readable file/subdir perms.
            self.assertEqual(stat.S_IMODE(index_dir.stat().st_mode), 0o750)
            self.assertEqual(stat.S_IMODE((index_dir / "docstore.json").stat().st_mode), 0o644)
            self.assertEqual(stat.S_IMODE((index_dir / "nested").stat().st_mode), 0o755)
            self.assertEqual(stat.S_IMODE((index_dir / "nested" / "shard.json").stat().st_mode), 0o644)

            # Fresh target dir defaults to 0o755 and files to 0o644 (not mkdtemp's 0o700).
            fresh_dir = root / "fresh_index"
            with (
                patch.dict(os.environ, env_values, clear=False),
                patch("rag_poc.cli.configure_nltk_data_cache"),
                patch("rag_poc.cli._embedding_model", return_value=object()),
                patch("llama_index.core.SimpleDirectoryReader") as reader_cls,
                patch("llama_index.core.node_parser.SentenceSplitter") as splitter_cls,
                patch("llama_index.core.VectorStoreIndex", return_value=fake_index),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                reader_cls.return_value.load_data.return_value = [object()]
                splitter_cls.return_value.get_nodes_from_documents.return_value = [object()]
                build_index(corpus, fresh_dir)
            self.assertEqual(stat.S_IMODE(fresh_dir.stat().st_mode), 0o755)
            self.assertEqual(stat.S_IMODE((fresh_dir / "docstore.json").stat().st_mode), 0o644)

    def test_build_index_rolls_back_on_base_exception_and_unlinks_symlink_backup(self):
        with tempfile.TemporaryDirectory() as temporary_dir:
            root = Path(temporary_dir)
            corpus = root / "corpus"
            corpus.mkdir()
            (corpus / "doc.md").write_text("Library hours", encoding="utf-8")
            env_values = {
                "RAG_EMBEDDING_API_BASE": "https://embed.example/v1",
                "RAG_EMBEDDING_API_KEY": "embed-key",
                "RAG_EMBEDDING_MODEL": "embed-model",
            }

            class FakeStorageContext:
                def persist(self, *, persist_dir: str):
                    (Path(persist_dir) / "docstore.json").write_text("new", encoding="utf-8")

            fake_index = SimpleNamespace(storage_context=FakeStorageContext())

            # BaseException (KeyboardInterrupt) on swap must restore original target_dir.
            index_dir = root / "index"
            index_dir.mkdir()
            (index_dir / "keep.json").write_text("original", encoding="utf-8")
            real_replace = os.replace
            replace_calls = 0

            def interrupting_replace(src, dst):
                nonlocal replace_calls
                replace_calls += 1
                if replace_calls == 2:
                    raise KeyboardInterrupt("interrupted during swap")
                return real_replace(src, dst)

            with (
                patch.dict(os.environ, env_values, clear=False),
                patch("rag_poc.cli.configure_nltk_data_cache"),
                patch("rag_poc.cli._embedding_model", return_value=object()),
                patch("llama_index.core.SimpleDirectoryReader") as reader_cls,
                patch("llama_index.core.node_parser.SentenceSplitter") as splitter_cls,
                patch("llama_index.core.VectorStoreIndex", return_value=fake_index),
                patch("rag_poc.cli.os.replace", side_effect=interrupting_replace),
            ):
                reader_cls.return_value.load_data.return_value = [object()]
                splitter_cls.return_value.get_nodes_from_documents.return_value = [object()]
                with self.assertRaises(KeyboardInterrupt):
                    build_index(corpus, index_dir)
            self.assertEqual((index_dir / "keep.json").read_text(encoding="utf-8"), "original")

            # Replacing a symlink target_dir unlinks the symlink backup without touching its target.
            link_target = root / "external_dir"
            link_target.mkdir()
            (link_target / "untouched.txt").write_text("safe", encoding="utf-8")
            symlink_index = root / "symlink_index"
            symlink_index.symlink_to(link_target)
            with (
                patch.dict(os.environ, env_values, clear=False),
                patch("rag_poc.cli.configure_nltk_data_cache"),
                patch("rag_poc.cli._embedding_model", return_value=object()),
                patch("llama_index.core.SimpleDirectoryReader") as reader_cls,
                patch("llama_index.core.node_parser.SentenceSplitter") as splitter_cls,
                patch("llama_index.core.VectorStoreIndex", return_value=fake_index),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                reader_cls.return_value.load_data.return_value = [object()]
                splitter_cls.return_value.get_nodes_from_documents.return_value = [object()]
                build_index(corpus, symlink_index)
            self.assertFalse(symlink_index.is_symlink())
            self.assertTrue((symlink_index / "docstore.json").is_file())
            self.assertEqual((link_target / "untouched.txt").read_text(encoding="utf-8"), "safe")


@contextlib.contextmanager
def _offline_index_models():
    from llama_index.core import Settings
    from llama_index.core.embeddings import MockEmbedding
    from llama_index.core.llms import MockLLM

    with (
        patch("rag_poc.cli.load_dotenv"),
        patch("rag_poc.cli.load_api_config", return_value=ApiConfig()),
        patch("rag_poc.cli.configure_nltk_data_cache"),
        patch("rag_poc.cli._embedding_model", return_value=MockEmbedding(embed_dim=3)),
        patch("rag_poc.cli._llm_model", return_value=MockLLM()),
        patch("llama_index.core.global_tokenizer", str.split),
        patch.object(Settings, "_node_parser", None),
        patch.object(Settings, "_transformations", None),
    ):
        yield


class IndexRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.corpus = self.root / "corpus"
        self.corpus.mkdir()
        self.index = self.root / "index"
        self.enterContext(_offline_index_models())

    def _command(self, command, *args, target=None):
        output, errors = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            status = main([
                command, *args, "--corpus", str(self.corpus),
                "--index-dir", str(target if target is not None else self.index),
            ])
        return status, output.getvalue(), errors.getvalue()

    def _build(self, text, target=None):
        (self.corpus / "hours.txt").write_text(f"{text} [1].", encoding="utf-8")
        status, _, errors = self._command("index", target=target)
        self.assertEqual(status, 0, errors)

    def _answer(self):
        status, output, errors = self._command("query", "When is the library open?")
        self.assertEqual(status, 0, errors)
        return output

    def _crash_after_moving_index(self):
        self._build("The library opens on Fridays")
        self.index.chmod(0o750)
        (self.corpus / "hours.txt").write_text(
            "The library opens on Sundays [1].", encoding="utf-8"
        )
        test_file = Path(__file__).resolve()
        child = subprocess.run(
            [sys.executable, "-c", """
import os
import runpy
import sys
from pathlib import Path
from unittest.mock import patch

tests = runpy.run_path(sys.argv[1])
corpus, index_dir = sys.argv[2:]
replace = os.replace

def replace_and_exit(source, destination):
    replace(source, destination)
    if Path(source) == Path(index_dir):
        os._exit(73)

with tests["_offline_index_models"](), patch("rag_poc.cli.os.replace", replace_and_exit):
    raise SystemExit(tests["main"](["index", "--corpus", corpus, "--index-dir", index_dir]))
""", str(test_file), str(self.corpus), str(self.index)],
            cwd=test_file.parents[1], capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(child.returncode, 73, child.stderr)
        self.assertFalse(self.index.exists())
        backups = list(self.root.glob(".index-old-*"))
        self.assertEqual(len(backups), 1)
        self.assertTrue((backups[0] / "docstore.json").is_file())

    def test_query_recovers_index_after_process_exit(self):
        self._crash_after_moving_index()
        self.assertIn("The library opens on Fridays", self._answer())
        self.assertEqual(stat.S_IMODE(self.index.stat().st_mode), 0o750)

    def test_rebuild_recovers_index_after_process_exit(self):
        self._crash_after_moving_index()
        (self.corpus / "hours.txt").unlink()
        status, _, errors = self._command("index")
        self.assertEqual(status, 1)
        self.assertIn("语料目录为空", errors)
        self.assertTrue(self.index.is_dir())
        self.assertIn("The library opens on Fridays", self._answer())

        self._build("The library opens on Sundays")
        self.assertIn("The library opens on Sundays", self._answer())
        self.assertEqual(stat.S_IMODE(self.index.stat().st_mode), 0o750)

    def test_recovery_uses_latest_valid_index_backup(self):
        self._build("Older backup", self.root / ".index-old-a")
        self._build("Latest valid backup", self.root / ".index-old-b")
        corrupt = self.root / ".index-old-c"
        self._build("Broken backup", corrupt)
        (corrupt / "docstore.json").write_text("{}", encoding="utf-8")
        staged = self.root / ".index-stage-d"
        self._build("Unpublished stage", staged)
        (self.root / ".index-old-e").symlink_to(staged, target_is_directory=True)

        self.assertIn("Latest valid backup", self._answer())
        self._build("Newer candidate", self.root / ".index-old-f")
        self.assertIn("Latest valid backup", self._answer())


if __name__ == "__main__":
    unittest.main()
