import contextlib
import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch
from rag_poc.cli import ApiConfig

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

class _OfflineHelperTestsSupport(unittest.TestCase):
    pass
