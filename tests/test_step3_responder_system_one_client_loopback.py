from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import threading
import time
import unittest
from unittest.mock import patch
from support_backend import DecisionClientError, SystemOneClient, build_systemone_url

class SystemOneClientLoopbackTests(unittest.TestCase):
    def test_url_normalization(self):
        self.assertEqual(build_systemone_url("https://api.example.com"), "https://api.example.com/v1/systemone")
        self.assertEqual(build_systemone_url("https://api.example.com/"), "https://api.example.com/v1/systemone")
        self.assertEqual(build_systemone_url("https://api.example.com/v1"), "https://api.example.com/v1/systemone")
        self.assertEqual(build_systemone_url("https://api.example.com/v1/systemone"), "https://api.example.com/v1/systemone")
        with self.assertRaises(ValueError):
            build_systemone_url("https://user:pass@api.example.com")

    def test_systemone_http_loopback_and_timeout(self):
        received: list[tuple[str, dict]] = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return

            def do_POST(self):
                length = int(self.headers.get("content-length") or 0)
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                received.append((self.path, body))
                if body.get("state") == "slow":
                    time.sleep(0.35)
                resp = {
                    "answers": {
                        "route": {"choice": "public_qa", "confidence": 0.92, "probabilities": {"public_qa": 0.92}},
                        "preset_id": {"choice": "none", "confidence": 0.88, "probabilities": {"none": 0.88}},
                    }
                }
                encoded = json.dumps(resp).encode("utf-8")
                self.send_response(200)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(encoded)))
                self.end_headers()
                try:
                    self.wfile.write(encoded)
                except (BrokenPipeError, ConnectionResetError):
                    pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with patch.dict(os.environ, {"SUPPORT_ALLOW_PRIVATE_MODEL_URLS": "1"}, clear=False):
                client = SystemOneClient(
                    base_url=f"http://127.0.0.1:{port}",
                    api_key="test-key",
                    model="decision-model-preview",
                    timeout_seconds=0.15,
                )
                answers, duration_ms = client.evaluate(
                    state="图书续借失败怎么办",
                    questions={"route": {"type": "choice", "instructions": "r", "criteria": {"public_qa": "qa"}}, "preset_id": {"type": "choice", "instructions": "p", "criteria": {"none": "n"}}},
                )
                self.assertEqual(received[0][0], "/v1/systemone")
                self.assertEqual(received[0][1]["model"], "decision-model-preview")
                self.assertEqual(answers["route"].choice, "public_qa")
                self.assertAlmostEqual(answers["route"].confidence or 0.0, 0.92)
                self.assertGreaterEqual(duration_ms, 0)

                with self.assertRaises(Exception) as ctx:
                    client.evaluate(state="slow", questions={"route": {"type": "choice", "instructions": "r", "criteria": {"public_qa": "qa"}}})
                self.assertEqual(ctx.exception.reason_code, "timeout")
        finally:
            server.shutdown()
            server.server_close()

    def test_systemone_ssrf_dns_pinning_allow_private_and_http_exception(self):
        import http.client
        import socket
        from support_backend.decision_client import DecisionClientError

        q = {"route": {"type": "choice", "instructions": "r", "criteria": {"public_qa": "qa"}}}

        # 1) DNS rebinding to loopback is blocked at connection time when allow_private=False.
        rebind_client = SystemOneClient(
            base_url="https://rebind.example.com",
            api_key="test-key",
            allow_private=False,
        )
        fake_loopback_dns = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443))]
        with (
            patch("support_backend.shared.socket.getaddrinfo", return_value=fake_loopback_dns),
            patch("support_backend.shared.socket.create_connection") as mock_connect,
        ):
            with self.assertRaises(DecisionClientError) as ctx_ssrf:
                rebind_client.evaluate(state="hello", questions=q)
        self.assertTrue(ctx_ssrf.exception.reason_code.startswith("transport_"))
        mock_connect.assert_not_called()

        # 2) Metadata IP is blocked even when allow_private=True.
        priv_rebind_client = SystemOneClient(
            base_url="https://meta.example.com",
            api_key="test-key",
            allow_private=True,
        )
        fake_meta_dns = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", 443))]
        with (
            patch("support_backend.shared.socket.getaddrinfo", return_value=fake_meta_dns),
            patch("support_backend.shared.socket.create_connection") as mock_meta_connect,
        ):
            with self.assertRaises(DecisionClientError) as ctx_meta:
                priv_rebind_client.evaluate(state="hello", questions=q)
        self.assertTrue(ctx_meta.exception.reason_code.startswith("transport_"))
        mock_meta_connect.assert_not_called()

        # 3) Explicit allow_private=True succeeds against loopback even if env disables private URLs.
        class OkHandler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return

            def do_POST(self):
                length = int(self.headers.get("content-length") or 0)
                if length:
                    self.rfile.read(length)
                encoded = json.dumps({"answers": {"route": {"choice": "public_qa", "confidence": 0.9}}}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

        server = ThreadingHTTPServer(("127.0.0.1", 0), OkHandler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with patch.dict(os.environ, {"SUPPORT_ALLOW_PRIVATE_MODEL_URLS": "0"}, clear=False):
                priv_client = SystemOneClient(
                    base_url=f"http://127.0.0.1:{port}",
                    api_key="test-key",
                    allow_private=True,
                )
                answers, _ = priv_client.evaluate(state="hello", questions=q)
                self.assertEqual(answers["route"].choice, "public_qa")
        finally:
            server.shutdown()
            server.server_close()

        # 4) http.client.HTTPException (IncompleteRead / BadStatusLine) maps to DecisionClientError.
        for exc_obj, expected_code in (
            (http.client.IncompleteRead(b"partial"), "transport_IncompleteRead"),
            (http.client.BadStatusLine("garbage"), "transport_BadStatusLine"),
        ):
            with patch("support_backend.decision_client._NO_REDIRECT_OPENER.open", side_effect=exc_obj):
                with self.assertRaises(DecisionClientError) as ctx_http:
                    rebind_client.evaluate(state="hello", questions=q)
            self.assertEqual(ctx_http.exception.reason_code, expected_code)

if __name__ == "__main__":
    unittest.main()
