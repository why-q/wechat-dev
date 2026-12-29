from __future__ import annotations

import asyncio
import json
import os
import time
import unittest
from pathlib import Path
from unittest.mock import patch
import relay_receiver

if __package__:
    from tests._relay_receiver_fixtures import (
        _RelayReceiverTestsSupport,
    )
else:
    from _relay_receiver_fixtures import (
        _RelayReceiverTestsSupport,
    )

class RelayReceiverTestsDirectClientAndCli(_RelayReceiverTestsSupport):
    def test_direct_client_does_not_resend_after_lost_response(self):
        client = relay_receiver._WeChatDirectClient()
        for error in (TimeoutError, ConnectionResetError):
            with (
                self.subTest(error=error.__name__),
                patch.object(client, "_get_access_token", return_value="test-token"),
                patch.object(relay_receiver, "urlopen") as upstream,
            ):
                upstream.return_value.__enter__.return_value.read.side_effect = error
                with self.assertRaisesRegex(relay_receiver.WeChatTransportError, error.__name__):
                    client.send_text("reader", "hi")

                upstream.assert_called_once()
                request = upstream.call_args.args[0]
                self.assertEqual(request.get_method(), "POST")
                self.assertEqual(json.loads(request.data)["text"]["content"], "hi")

    def test_direct_client_retries_40014_and_42001_and_invalidate_if_matches(self):
        for errcode in (40001, 40014, 42001):
            client = relay_receiver._WeChatDirectClient()
            calls = []
            responses = iter([
                {"access_token": f"t-{errcode}-1", "expires_in": 7200},
                {"errcode": errcode, "errmsg": "token expired"},
                {"access_token": f"t-{errcode}-2", "expires_in": 7200},
                {"errcode": 0, "errmsg": "ok"},
            ])

            def fake_req(url, payload=None):
                calls.append(url)
                return next(responses)

            with (
                patch.object(relay_receiver, "_APP_ID", "wx-id"),
                patch.object(relay_receiver, "_APP_SECRET", "wx-sec"),
                patch.object(relay_receiver, "_request_json", side_effect=fake_req),
            ):
                res = client.send_text("reader", "hi")
            self.assertTrue(res["ok"])
            self.assertEqual(len(calls), 4)
            self.assertIn(f"access_token=t-{errcode}-2", calls[3])

        client = relay_receiver._WeChatDirectClient()
        client._access_token = "newer-token"
        client._expires_at = time.monotonic() + 3600
        client.invalidate_if_matches("older-token")
        self.assertEqual(client._access_token, "newer-token")
        client.invalidate_if_matches("newer-token")
        self.assertIsNone(client._access_token)

    def test_support_backend_cli_help_validation_and_models_config(self):
        import contextlib
        import io
        from support_backend import __main__ as sb_main

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = sb_main.main(["--help"])
        self.assertEqual(rc, 0)
        help_text = buf.getvalue()
        for cmd in (
            "inspect-chunks",
            "build-index",
            "eval",
            "export-corpus",
            "export-presets",
            "clean-obsidian",
            "export-eval-candidates",
        ):
            self.assertIn(cmd, help_text)

        for bad_args in (
            ["eval", "--top-k", "0"],
            ["eval", "--top-k", "-1"],
            ["eval", "--min-score", "-0.1"],
            ["eval", "--min-score", "1.5"],
        ):
            with contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as caught:
                    sb_main.main(bad_args)
            self.assertEqual(caught.exception.code, 2)

        models_path = Path(self.tmpdir.name) / "models.json"
        models_path.write_text(
            json.dumps({"schema_version": 1, "providers": [], "models": [], "slots": {}}),
            encoding="utf-8",
        )
        captured_kwargs = {}

        def fake_retrieval(*args, **kwargs):
            captured_kwargs.update(kwargs)
            return {
                "layer": "retrieval",
                "passed": True,
                "incomplete": False,
                "top_k": 4,
                "min_score": 0.2,
                "total_cases": 0,
                "eligible_cases": 0,
                "evaluated": 0,
                "hits": 0,
                "misses": 0,
                "infra_errors": 0,
                "hit_rate": 0.0,
                "mrr": 0.0,
                "p50_ms": None,
                "p95_ms": None,
                "cases": [],
            }

        with (
            contextlib.chdir(self.tmpdir.name),
            patch.object(sb_main, "load_env_map", return_value={}),
            patch.object(sb_main, "load_eval_cases", return_value=[]),
            patch.object(sb_main, "run_retrieval_eval", side_effect=fake_retrieval),
            patch.object(sb_main, "write_eval_report"),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            rc = sb_main.main(
                ["eval", "--layer", "retrieval", "--models-config", str(models_path), "--json"]
            )
        self.assertEqual(rc, 0)
        self.assertIsNotNone(captured_kwargs.get("model_router"))

        # build-index CLI supports --models-config, --env-file, and SUPPORT_MODELS_CONFIG_PATH auto-detect
        from support_backend import knowledge as sb_knowledge

        index_dir = Path(self.tmpdir.name) / "idx_cli"
        index_dir.mkdir()
        env_file = Path(self.tmpdir.name) / "cli.env"
        env_file.write_text(
            "RAG_EMBEDDING_API_BASE=https://emb.example.com/v1\n"
            "RAG_EMBEDDING_API_KEY=sk-emb-cli-1234\n"
            "RAG_EMBEDDING_MODEL=text-embedding-3-small\n",
            encoding="utf-8",
        )
        build_calls: list[dict] = []

        def fake_build_tier2_index(**kwargs):
            build_calls.append(dict(kwargs))
            return (5, 67)

        # 1) --models-config wires UnifiedModelRouter backed by models.json
        with (
            patch.object(sb_knowledge, "build_tier2_index", side_effect=fake_build_tier2_index),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            rc_mc = sb_main.main(
                [
                    "build-index",
                    "--index-dir",
                    str(index_dir),
                    "--models-config",
                    str(models_path),
                ]
            )
        self.assertEqual(rc_mc, 0)
        self.assertIsNotNone(build_calls[-1]["model_router"])
        self.assertEqual(build_calls[-1]["model_router"].registry.config_path, models_path)

        # 2) --env-file loads env vars cleanly without forcing model_router or mutating os.environ
        with (
            patch.dict(os.environ, {"SUPPORT_MODELS_CONFIG_PATH": str(models_path)}, clear=False),
            patch.object(sb_knowledge, "build_tier2_index", side_effect=fake_build_tier2_index),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            rc_env = sb_main.main(
                [
                    "build-index",
                    "--index-dir",
                    str(index_dir),
                    "--env-file",
                    str(env_file),
                ]
            )
        self.assertEqual(rc_env, 0)
        self.assertIsNone(build_calls[-1]["model_router"])
        self.assertEqual(build_calls[-1]["env"]["RAG_EMBEDDING_MODEL"], "text-embedding-3-small")
        self.assertNotIn("RAG_EMBEDDING_API_KEY", os.environ)

        # 3) Neither flag -> auto-uses existing SUPPORT_MODELS_CONFIG_PATH
        with (
            patch.dict(os.environ, {"SUPPORT_MODELS_CONFIG_PATH": str(models_path)}, clear=False),
            patch.object(sb_knowledge, "build_tier2_index", side_effect=fake_build_tier2_index),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            rc_auto = sb_main.main(["build-index", "--index-dir", str(index_dir)])
        self.assertEqual(rc_auto, 0)
        self.assertIsNotNone(build_calls[-1]["model_router"])
        self.assertEqual(build_calls[-1]["model_router"].registry.config_path, models_path)

        # 4) Missing --models-config or --env-file fails fast with exit code 2
        for bad_build_args in (
            ["build-index", "--models-config", str(Path(self.tmpdir.name) / "no-such-models.json")],
            ["build-index", "--env-file", str(Path(self.tmpdir.name) / "no-such.env")],
        ):
            with contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as caught:
                    sb_main.main(bad_build_args)
            self.assertEqual(caught.exception.code, 2)

    def test_send_test_and_support_case_field_length_bounds(self):
        token = "bounds-token"
        auth = {"authorization": f"Bearer {token}"}
        with patch.object(relay_receiver, "_AUTH_TOKEN", token):
            too_long_user = self.client.request(
                "POST",
                "/relay/send-test",
                body=json.dumps({"to_user": "u" * 129, "text": "hello"}).encode("utf-8"),
                headers=auth,
            )
        self.assertEqual(too_long_user.status_code, 422)

        db_path = Path(self.tmpdir.name) / "relay" / "bounds.db"

        async def run_case_bounds():
            with (
                patch.object(relay_receiver, "_AUTH_TOKEN", token),
                patch.object(relay_receiver, "_INGEST_TOKEN", ""),
                patch.object(relay_receiver, "_ADMIN_TOKEN", ""),
                patch.object(relay_receiver, "_LOG_PATH", self.log_path),
                patch.object(relay_receiver, "_SUPPORT_DB_PATH_RAW", str(db_path)),
                patch.object(relay_receiver, "_SUPPORT_TIER2_ENABLED", False),
                patch.object(relay_receiver, "_SUPPORT_MONITOR_ENABLED", False),
            ):
                async with relay_receiver._lifespan(relay_receiver.app):
                    async def post_case(payload: dict) -> int:
                        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                        sent = False
                        status_holder = []

                        async def receive():
                            nonlocal sent
                            if not sent:
                                sent = True
                                return {"type": "http.request", "body": raw, "more_body": False}
                            return {"type": "http.disconnect"}

                        async def send(msg):
                            if msg["type"] == "http.response.start":
                                status_holder.append(msg["status"])

                        scope = {
                            "type": "http",
                            "asgi": {"version": "3.0", "spec_version": "2.3"},
                            "http_version": "1.1",
                            "method": "POST",
                            "scheme": "http",
                            "path": "/relay/support/cases",
                            "raw_path": b"/relay/support/cases",
                            "query_string": b"",
                            "root_path": "",
                            "headers": [
                                (b"host", b"testserver"),
                                (b"authorization", f"Bearer {token}".encode("utf-8")),
                            ],
                            "client": ("127.0.0.1", 12345),
                            "server": ("127.0.0.1", 8090),
                            "state": {},
                        }
                        await relay_receiver.app(scope, receive, send)
                        return status_holder[0]

                    self.assertEqual(
                        await post_case({"reader_id": "r" * 129, "summary": "ok"}), 422
                    )
                    self.assertEqual(
                        await post_case({"reader_id": "r1", "summary": "s" * 513}), 422
                    )
                    self.assertEqual(
                        await post_case(
                            {"reader_id": "r1", "summary": "ok", "latest_message": "m" * 4097}
                        ),
                        422,
                    )
                    self.assertEqual(
                        await post_case(
                            {"reader_id": "r" * 128, "summary": "s" * 512, "latest_message": "m" * 4096}
                        ),
                        200,
                    )

        asyncio.run(run_case_bounds())

    def test_relay_article_ingest_route_is_absent(self):
        with patch.object(relay_receiver, "_ADMIN_TOKEN", "admin-token"):
            response = self.client.request(
                "POST", "/relay/articles/ingest", body=b"{}",
                headers={"authorization": "Bearer admin-token"},
            )
        self.assertEqual(response.status_code, 404)

    def test_upstream_read_cap_and_boolean_errcode_rejection(self):
        class OversizedResponse:
            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def read(self, size: int = -1):
                data = b"x" * 2048
                return data if size < 0 else data[:size]

        with patch.object(relay_receiver, "urlopen", return_value=OversizedResponse()):
            with self.assertRaises(ValueError):
                relay_receiver._request_json("https://api.weixin.qq.com/cgi-bin/token", max_bytes=128)

        client = relay_receiver._WeChatDirectClient()
        with (
            patch.object(relay_receiver, "_APP_ID", "wx-id"),
            patch.object(relay_receiver, "_APP_SECRET", "wx-sec"),
            patch.object(
                relay_receiver,
                "_request_json",
                return_value={"errcode": False, "access_token": "tok", "expires_in": 7200},
            ),
        ):
            with self.assertRaises(relay_receiver.WeChatTransportError):
                client._get_access_token()

if __name__ == "__main__":
    unittest.main()
