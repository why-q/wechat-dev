from __future__ import annotations

import os
import socket
import tempfile
import unittest
from pathlib import Path
import relay_receiver

os.environ.setdefault("WECHAT_TOKEN", "test-only-token")

try:
    from tests.test_app import _ASGIClient
except ModuleNotFoundError:
    from test_app import _ASGIClient

def _free_tcp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]

class _RelayReceiverTestsSupport(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.log_path = Path(self.tmpdir.name) / "relay" / "events.jsonl"
        self.client = _ASGIClient(relay_receiver.app)
        relay_receiver.app.state.relay_store = relay_receiver.RelayEventStore(self.log_path)

    def tearDown(self):
        self.tmpdir.cleanup()
