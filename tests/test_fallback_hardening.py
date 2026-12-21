"""Tests for fallback chain hardening (#1, #3, #4, #5, #6, #11)."""

from __future__ import annotations

import asyncio
import importlib
import io
import json
import os
import sys
import tempfile
import threading
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError

from fastapi.testclient import TestClient

from support_backend.db import SupportStore
from support_backend.decision_client import DecisionAnswer, DecisionClientError
from support_backend.eval_schema import map_pipeline_outcome_to_action
from support_backend.filters import EMERGENCY_CONTACT_REPLY, classify_message
from support_backend.knowledge import Tier2Result
from support_backend.llm_client import UnifiedModelRouter
from support_backend.model_config import (
    ModelConfig,
    ModelRegistry,
    ModelsConfig,
    ProviderConfig,
    SLOT_RAG_EMBEDDING,
    SLOT_TIER1_DECISION,
    SLOT_TIER2_RAG_CHAT,
    SlotConfig,
)
from support_backend.pipeline import SupportPipeline
from support_backend.presets import PresetCatalog
from support_backend.responder import FALLBACK_TEMPLATE_REPLY, SupportResponder
from support_backend.schema import FlushOutcome


class FallbackHardeningTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "support.db"
        self.catalog = PresetCatalog(())

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_1a_wechat_direct_client_retries_explicit_token_rejection_only(self):
        import relay_receiver

        client = relay_receiver._WeChatDirectClient()
        calls = []
        responses = iter([
            {"errcode": 40001, "errmsg": "invalid credential"},
            {"errcode": 0, "errmsg": "ok"},
        ])

        def fake_request_json(url, payload):
            calls.append(url)
            return next(responses)

        with (
            patch.object(client, "_get_access_token", side_effect=["old-token", "new-token"]),
            patch.object(relay_receiver, "_request_json", side_effect=fake_request_json),
        ):
            result = client.send_text("o_reader_1", "hello")
        self.assertTrue(result["ok"])
        self.assertEqual(len(calls), 2)
        self.assertIn("access_token=old-token", calls[0])
        self.assertIn("access_token=new-token", calls[1])

        for error in (TimeoutError("timed out"), URLError("reset")):
            with self.subTest(error=type(error).__name__):
                calls = []

                def fail_request(url, payload):
                    calls.append(url)
                    raise error

                with (
                    patch.object(client, "_get_access_token", return_value="tok_123"),
                    patch.object(relay_receiver, "_request_json", side_effect=fail_request),
                ):
                    with self.assertRaises(relay_receiver.WeChatTransportError):
                        client.send_text("o_reader_1", "hello")
                self.assertEqual(len(calls), 1)

    def test_1b_pipeline_failed_outbound_escalates_to_staff_todo_once(self):
        store = SupportStore(self.db_path, merge_enabled=False)
        try:
            res = store.ingest_event(
                {
                    "to_user": "gh_lib",
                    "from_user": "o_outfail",
                    "msg_type": "text",
                    "msg_id": "of1",
                    "content": "请问如何借阅外文图书？",
                },
                classify_message("text", "请问如何借阅外文图书？"),
            )
            assert res.batch is not None
            pipeline = SupportPipeline(
                store=store,
                auto_reply_enabled=True,
                send_text_fn=lambda to_user, text: {"ok": False, "errcode": 45015, "errmsg": "out of 48h"},
            )
            asyncio.run(
                pipeline._deliver_reply(
                    account_id="gh_lib",
                    reader_id="o_outfail",
                    trigger_kind="tier2_short",
                    trigger_ref_id=res.batch.batch_id,
                    content="外文图书借阅规则说明。",
                    batch_id=res.batch.batch_id,
                    seq=res.seq,
                )
            )
            cases = store.list_staff_cases(status="open")
            self.assertEqual(len(cases), 1)
            self.assertEqual(cases[0]["case_kind"], "staff_todo")
            self.assertIn("45015", cases[0]["summary"])

            # Greeting failure should NOT create a staff_todo.
            asyncio.run(
                pipeline._deliver_reply(
                    account_id="gh_lib",
                    reader_id="o_outfail_2",
                    trigger_kind="greeting",
                    trigger_ref_id=99,
                    content="您好",
                )
            )
            self.assertEqual(len(store.list_staff_cases(status="open")), 1)
        finally:
            store.close()

    def test_failed_immediate_reply_does_not_create_ticket_after_restore(self):
        async def exercise(store, failure):
            loop = asyncio.get_running_loop()
            entered = asyncio.Event()
            finished = asyncio.Event()
            release = threading.Event()
            create_case = store.create_staff_case

            def paused_create_case(**kwargs):
                loop.call_soon_threadsafe(entered.set)
                if not release.wait(timeout=5):
                    raise TimeoutError("test did not release case creation")
                result = create_case(**kwargs)
                loop.call_soon_threadsafe(finished.set)
                return result

            def triage(outcome):
                if failure == "triage":
                    raise RuntimeError("triage failed")

            def send_text(reader_id, content):
                if failure == "timeout":
                    raise TimeoutError("send timed out")
                return {"ok": False, "errcode": 45015}

            async def commit(outcome, plan):
                if failure != "triage":
                    await pipeline.deliver_reply(
                        account_id=outcome.batch.account_id,
                        reader_id=outcome.batch.reader_id,
                        trigger_kind="tier2_short",
                        trigger_ref_id=outcome.batch.batch_id,
                        content="外文图书借阅规则说明。",
                        batch_id=outcome.batch.batch_id,
                        seq=outcome.event_seqs[-1],
                    )

            pipeline = SupportPipeline(
                store=store,
                auto_reply_enabled=True,
                send_text_fn=send_text,
                triage_fn=triage,
                commit_handler=commit,
            )
            payload = {
                "to_user": "gh_lib",
                "from_user": "o_outfail",
                "msg_type": "text",
                "msg_id": "of_restore",
                "content": "请问如何借阅外文图书？",
            }
            await pipeline.start()
            try:
                result = pipeline.ingest_sync(payload)
                assert result.batch is not None
                batch_id = result.batch.batch_id
                backup = Path(self._tmp.name) / f"backup_{failure}.db"
                store.export_sqlite_backup(backup)
                with patch.object(store, "create_staff_case", side_effect=paused_create_case):
                    await pipeline.process_ingest_side_effects(result, payload)
                    try:
                        await asyncio.wait_for(entered.wait(), timeout=2)
                        await pipeline.restore_from_sqlite(backup)
                        self.assertGreater(store.maintenance_epoch, result.maintenance_epoch)
                    finally:
                        release.set()
                    await asyncio.wait_for(finished.wait(), timeout=2)

                batch = store.get_batch(batch_id)
                assert batch is not None
                self.assertEqual(
                    (store.list_staff_cases(), batch.staff_case_id,
                     [(event["seq"], event["staff_case_id"]) for event in store.list_events()]),
                    ([], None, [(result.seq, None)]),
                )
            finally:
                release.set()
                await pipeline.stop()

        for failure in ("rejected", "timeout", "triage"):
            with self.subTest(failure=failure):
                store = SupportStore(self.db_path.with_name(f"{failure}.db"), merge_enabled=False)
                try:
                    asyncio.run(exercise(store, failure))
                finally:
                    store.close()

    def test_3_tier2_emergency_outcome_routes_to_emergency_case_and_reply(self):
        store = SupportStore(self.db_path, merge_enabled=False)
        try:
            class FakeTier2:
                def query(self, question, *, clarification_context="", allow_clarify=True):
                    return Tier2Result(outcome="emergency", staff_reason="馆内有人持续尾随威胁安全")

            class TimeoutDecision:
                def evaluate(self, *, state, questions):
                    raise DecisionClientError("timeout")

            responder = SupportResponder(
                store=store,
                preset_catalog=self.catalog,
                decision_client=TimeoutDecision(),
                knowledge_responder=FakeTier2(),
            )
            res = store.ingest_event(
                {
                    "to_user": "gh_lib",
                    "from_user": "o_em2",
                    "msg_type": "text",
                    "msg_id": "em2",
                    "content": "三楼有个陌生人一直尾随我让我很害怕",
                },
                classify_message("text", "三楼有个陌生人一直尾随我让我很害怕"),
            )
            assert res.batch is not None
            plan = asyncio.run(
                responder.triage(FlushOutcome(batch=res.batch, event_seqs=(res.seq,), route_stage="ready_for_triage"))
            )
            self.assertEqual(plan.stage_path, "tier2_emergency")
            self.assertEqual(plan.trigger_kind, "emergency")
            self.assertTrue(plan.create_staff_todo)
            self.assertEqual(plan.staff_case_kind, "emergency")
            self.assertEqual(plan.reply_text, EMERGENCY_CONTACT_REPLY)
            action, is_infra = map_pipeline_outcome_to_action(
                filter_category="question",
                stage_path="tier2_emergency",
                decision_route="public_qa",
            )
            self.assertEqual((action, is_infra), ("emergency", False))
        finally:
            store.close()

    def test_4_single_candidate_timeout_retries_once_and_recovers(self):
        cfg = ModelsConfig(
            providers=(
                ProviderConfig(
                    id="p1",
                    name="P1",
                    protocol="openai_chat",
                    base_url="https://example.com/v1",
                    api_key="sk-test",
                    enabled=True,
                ),
            ),
            models=(
                ModelConfig(
                    id="m_chat",
                    name="Chat",
                    provider_id="p1",
                    model_name="gpt-test",
                    capabilities=("chat",),
                    enabled=True,
                ),
                ModelConfig(
                    id="m_emb",
                    name="Emb",
                    provider_id="p1",
                    model_name="emb-test",
                    capabilities=("embedding",),
                    enabled=True,
                ),
            ),
            slots={
                SLOT_TIER2_RAG_CHAT: SlotConfig(primary="m_chat"),
                SLOT_TIER1_DECISION: SlotConfig(primary="m_chat"),
                SLOT_RAG_EMBEDDING: SlotConfig(primary="m_emb"),
            },
        )
        registry = ModelRegistry(config_path=Path(self._tmp.name) / "models.json", env={})
        registry.save_config(cfg)

        chat_calls = {"n": 0}
        emb_calls = {"n": 0}
        dec_calls = {"n": 0}
        sleeps: list[float] = []

        def fake_chat(resolved, messages, **kwargs):
            if kwargs.get("json_mode") and "route" in str(messages):
                dec_calls["n"] += 1
                if dec_calls["n"] == 1:
                    raise TimeoutError("timed out")
                return json.dumps({"route": {"choice": "public_qa", "confidence": 0.9}})
            chat_calls["n"] += 1
            if chat_calls["n"] == 1:
                raise TimeoutError("timed out")
            return "recovered"

        def fake_embed(resolved, texts, **kwargs):
            emb_calls["n"] += 1
            if emb_calls["n"] == 1:
                raise TimeoutError("timed out")
            return [[0.1, 0.2] for _ in texts]

        router = UnifiedModelRouter(
            registry,
            chat_caller=fake_chat,
            embedding_caller=fake_embed,
            sleep_fn=sleeps.append,
            transient_retries=1,
            backoff_base_seconds=1.5,
            backoff_max_seconds=6.0,
        )
        res = router.chat_text(SLOT_TIER2_RAG_CHAT, [{"role": "user", "content": "hi"}])
        self.assertEqual(res.content, "recovered")
        self.assertEqual(chat_calls["n"], 2)

        vecs = router.embed_texts(SLOT_RAG_EMBEDDING, ["a"])
        self.assertEqual(vecs, [[0.1, 0.2]])
        self.assertEqual(emb_calls["n"], 2)

        answers, _ = router.evaluate_decision(
            state={"question": "test"},
            questions={"route": {"type": "choice", "instructions": "r", "criteria": {"public_qa": "qa"}}},
        )
        self.assertEqual(answers["route"].choice, "public_qa")
        self.assertEqual(dec_calls["n"], 2)
        self.assertEqual(sleeps, [1.0, 1.0, 0.5])

    def test_5_app_cloud_forward_sends_maintenance_reply_on_third_failure(self):
        env_patch = {
            "WECHAT_FORWARD_URL": "https://relay.example.com/relay/wechat",
            "WECHAT_FORWARD_TOKEN": "tok",
            "WECHAT_CLOUD_PUSH_ENABLED": "true",
            "WECHAT_FORWARD_FAIL_OPEN": "false",
            "WECHAT_TOKEN": "",
        }
        with patch.dict(os.environ, env_patch, clear=False):
            import app as app_mod

            app_mod = importlib.reload(app_mod)
            sent_replies: list[tuple[str, str]] = []

            def fake_send(to_user, content):
                sent_replies.append((to_user, content))
                return True

            client = TestClient(app_mod.app)
            payload = {
                "ToUserName": "gh_lib",
                "FromUserName": "o_cloud_user",
                "CreateTime": 1700000000,
                "MsgType": "text",
                "Content": "开馆时间",
                "MsgId": 99887766,
            }
            headers = {"x-wx-source": "other"}
            with patch.object(app_mod, "_forward_callback", return_value=(False, None)):
                with patch.object(app_mod, "_send_customer_message", side_effect=fake_send):
                    r1 = client.post("/wechat", json=payload, headers=headers)
                    r2 = client.post("/wechat", json=payload, headers=headers)
                    r3 = client.post("/wechat", json=payload, headers=headers)
            self.assertEqual(r1.status_code, 502)
            self.assertEqual(r2.status_code, 502)
            self.assertEqual(r3.status_code, 200)
            self.assertEqual(r3.text, "success")
            self.assertEqual(len(sent_replies), 1)
            self.assertEqual(sent_replies[0][0], "o_cloud_user")
            self.assertIn("0754-8650 3247", sent_replies[0][1])

    def test_5b_app_cloud_maintenance_reply_uses_open_api(self):
        was_loaded = "app" in sys.modules
        clean_env = {k: v for k, v in os.environ.items() if not k.startswith("WECHAT_")}
        clean_env.update(
            {
                "WECHAT_FORWARD_URL": "https://relay.example.com/relay/wechat",
                "WECHAT_FORWARD_TOKEN": "tok",
                "WECHAT_CLOUD_PUSH_ENABLED": "true",
            }
        )
        requests: list[object] = []

        def fake_urlopen(req, timeout=None):
            requests.append(req)
            return io.BytesIO(b'{"errcode":0,"errmsg":"ok"}')

        app_mod = None
        try:
            with patch.dict(os.environ, clean_env, clear=True):
                import app as app_mod

                app_mod = importlib.reload(app_mod)
                self.assertTrue(app_mod._CLOUD_PUSH_ENABLED)
                self.assertFalse(app_mod._WECHAT_OPEN_API_ENABLED)
                self.assertEqual(app_mod._APP_ID, "")
                self.assertEqual(app_mod._APP_SECRET, "")

                client = TestClient(app_mod.app)
                payload = {
                    "ToUserName": "gh_lib",
                    "FromUserName": "o_cloud_2env",
                    "CreateTime": 1700000000,
                    "MsgType": "text",
                    "Content": "开馆时间",
                    "MsgId": 99887767,
                }
                headers = {"x-wx-source": "other"}
                with (
                    patch.object(app_mod, "_forward_callback", return_value=(False, None)),
                    patch.object(app_mod, "urlopen", side_effect=fake_urlopen),
                ):
                    r1 = client.post("/wechat", json=payload, headers=headers)
                    r2 = client.post("/wechat", json=payload, headers=headers)
                    r3 = client.post("/wechat", json=payload, headers=headers)

                self.assertEqual((r1.status_code, r2.status_code, r3.status_code), (502, 502, 200))
                self.assertEqual(r3.text, "success")
                self.assertEqual(len(requests), 1)
                req = requests[0]
                self.assertEqual(req.get_method(), "POST")
                self.assertEqual(
                    req.full_url, "http://api.weixin.qq.com/cgi-bin/message/custom/send"
                )
                body = json.loads(req.data.decode("utf-8"))
                self.assertEqual(body["touser"], "o_cloud_2env")
                self.assertEqual(body["msgtype"], "text")
                self.assertIn("0754-8650 3247", body["text"]["content"])

                cred_urls: list[str] = []
                with (
                    patch.object(app_mod, "_APP_ID", "wx-test-id"),
                    patch.object(app_mod, "_APP_SECRET", "wx-test-secret"),
                    patch.object(app_mod, "_get_access_token", return_value="tok-explicit"),
                    patch.object(
                        app_mod,
                        "_request_json",
                        side_effect=lambda url, payload=None: (cred_urls.append(url), {"errcode": 0})[1],
                    ),
                ):
                    self.assertTrue(app_mod._send_customer_message("o_cloud_2env", "hi"))
                self.assertEqual(
                    cred_urls,
                    ["https://api.weixin.qq.com/cgi-bin/message/custom/send?access_token=tok-explicit"],
                )
        finally:
            if app_mod is not None:
                if was_loaded and (
                    os.environ.get("WECHAT_TOKEN")
                    or os.environ.get("WECHAT_FORWARD_URL")
                    or os.environ.get("WECHAT_CLOUD_PUSH_ENABLED")
                ):
                    importlib.reload(app_mod)
                elif not was_loaded:
                    sys.modules.pop("app", None)

    def test_forward_receipts_release_capacity_without_evicting_inflight_requests(self):
        with patch.dict(os.environ, {"WECHAT_TOKEN": "test-only-token"}):
            import app as cloud
        with (
            patch.object(cloud, "_FORWARD_FAIL_COUNTS", OrderedDict()),
            patch.object(cloud.time, "monotonic", return_value=1000.0) as clock,
        ):
            self.assertTrue(cloud._begin_forward_attempt("in-flight"))
            for i in range(cloud._FORWARD_FAIL_TRACKER_MAX_SIZE - 1):
                key = f"message-{i}"
                self.assertTrue(cloud._begin_forward_attempt(key))
                cloud._finish_forward_attempt(key, "accepted")
            self.assertIsNone(cloud._begin_forward_attempt("new"))
            self.assertIs(cloud._begin_forward_attempt("message-1"), False)
            clock.return_value += cloud._FORWARD_RECEIPT_TTL_SECONDS
            for expected in (None, None, 3):
                self.assertTrue(cloud._begin_forward_attempt("new"))
                result = cloud._finish_forward_attempt("new", "rejected", can_send_maintenance=True)
                self.assertEqual(result, expected)
            cloud._finish_forward_attempt("in-flight", "accepted")
            self.assertIs(cloud._begin_forward_attempt("in-flight"), False)

    def test_maintenance_receipt_reserves_capacity_until_send_finishes(self):
        with patch.dict(os.environ, {"WECHAT_TOKEN": "test-only-token"}):
            import app as cloud

        for receipt in (True, False, None):
            with (
                self.subTest(receipt=receipt),
                patch.object(cloud, "_FORWARD_FAIL_COUNTS", OrderedDict()),
                patch.object(cloud, "_FORWARD_FAIL_TRACKER_MAX_SIZE", 1),
                patch.object(cloud.time, "monotonic", return_value=1000.0) as clock,
                patch.object(cloud, "_send_customer_message", return_value=receipt),
            ):
                for _ in range(3):
                    self.assertTrue(cloud._begin_forward_attempt("pending"))
                    cloud._finish_forward_attempt("pending", "rejected", can_send_maintenance=True)
                clock.return_value += cloud._FORWARD_RECEIPT_TTL_SECONDS
                self.assertIsNone(cloud._begin_forward_attempt("new"))
                self.assertIs(cloud._send_forward_maintenance_reply("pending", "reader"), receipt is True)
                if receipt is False:
                    self.assertTrue(cloud._begin_forward_attempt("new"))
                else:
                    self.assertIsNone(cloud._begin_forward_attempt("new"))
                    clock.return_value += cloud._FORWARD_RECEIPT_TTL_SECONDS
                    self.assertTrue(cloud._begin_forward_attempt("new"))

    def test_cloud_forward_maintenance_depends_on_all_receipts_for_message(self):
        relay = "https://relay.example.com/relay/wechat"
        rejected = HTTPError(relay, 403, "Forbidden", None, None)
        gateway_error = HTTPError(relay, 502, "Bad Gateway", None, None)
        timeout = TimeoutError("timed out")
        cases = (
            ("rejected", [rejected] * 6, [502, 502, 200, 200, 200, 200], 1, 3),
            ("timeout", [timeout] * 3, [502] * 3, 0, 3),
            ("wrapped timeout", [URLError(timeout)] + [rejected] * 3, [502] * 4, 0, 4),
            ("gateway error", [gateway_error] + [rejected] * 3, [502] * 4, 0, 4),
            ("invalid receipt", [io.BytesIO(b"<html>")] + [rejected] * 3, [502] * 4, 0, 4),
            ("accepted", [io.BytesIO(b'{"ok":true,"accepted":true}')] + [rejected] * 3, [200, 200, 200, 200], 0, 1),
            ("no MsgId", [rejected] * 3, [502] * 3, 0, 3),
        )
        with patch.dict(os.environ, {"WECHAT_TOKEN": "test-only-token"}, clear=False):
            import app as app_mod

        with (
            patch.object(app_mod, "_CLOUD_PUSH_ENABLED", True),
            patch.object(app_mod, "_TOKEN", ""),
            patch.object(app_mod, "_CLOUD_EXPECTED_SOURCE", ""),
            patch.object(app_mod, "_CLOUD_EXPECTED_ENV", ""),
            patch.object(app_mod, "_CLOUD_EXPECTED_APPID", ""),
            patch.object(app_mod, "_FORWARD_URL", relay),
            patch.object(app_mod, "_FORWARD_FAIL_OPEN", False),
            patch.object(app_mod, "_AUTO_REPLY_ENABLED", False),
        ):
            client = TestClient(app_mod.app)
            for name, receipts, expected_statuses, expected_sends, expected_forwards in cases:
                with self.subTest(case=name):
                    payload = {"FromUserName": "test-reader", "MsgType": "text", "Content": "test"}
                    if name != "no MsgId":
                        payload["MsgId"] = f"test-maintenance-{name}"
                    with (
                        patch.object(app_mod, "_forward_urlopen", side_effect=receipts) as forward,
                        patch.object(app_mod, "_send_customer_message", return_value=True) as send,
                    ):
                        statuses = [
                            client.post("/wechat", json=payload, headers={"x-wx-source": "other"}).status_code
                            for _ in expected_statuses
                        ]
                    self.assertEqual(statuses, expected_statuses)
                    self.assertEqual(send.call_count, expected_sends)
                    self.assertEqual(forward.call_count, expected_forwards)

    def test_cloud_maintenance_receipt_controls_callback_retry(self):
        with patch.dict(os.environ, {"WECHAT_TOKEN": "test-only-token"}):
            import app as app_mod

        cases = (
            ("accepted", io.BytesIO(b'{"errcode":0}'), [502, 502, 200, 200, 200], 3),
            ("rejected", io.BytesIO(b'{"errcode":45015}'), [502, 502, 502, 200, 200], 4),
            ("timeout", TimeoutError("timed out"), [502] * 5, 3),
            ("missing code", io.BytesIO(b'{}'), [502] * 5, 3),
            ("invalid code", io.BytesIO(b'{"errcode":false}'), [502] * 5, 3),
        )
        with (
            patch.object(app_mod, "_CLOUD_PUSH_ENABLED", True),
            patch.object(app_mod, "_TOKEN", ""),
            patch.object(app_mod, "_CLOUD_EXPECTED_SOURCE", ""),
            patch.object(app_mod, "_CLOUD_EXPECTED_ENV", ""),
            patch.object(app_mod, "_CLOUD_EXPECTED_APPID", ""),
            patch.object(app_mod, "_WECHAT_OPEN_API_ENABLED", True),
            patch.object(app_mod, "_FORWARD_URL", "https://relay.example.com/relay/wechat"),
            patch.object(app_mod, "_FORWARD_FAIL_OPEN", False),
            patch.object(app_mod, "_FORWARD_FAIL_COUNTS", OrderedDict()),
            patch.object(app_mod, "_AUTO_REPLY_ENABLED", False),
        ):
            client = TestClient(app_mod.app)
            for name, receipt, expected_statuses, expected_forwards in cases:
                with self.subTest(receipt=name):
                    payload = {
                        "FromUserName": "test-reader",
                        "MsgType": "text",
                        "Content": "test",
                        "MsgId": f"maintenance-receipt-{name}",
                    }
                    receipts = [(False, None)] * 3 + [(True, {"ok": True, "accepted": True})]
                    with (
                        patch.object(app_mod, "_forward_callback", side_effect=receipts) as forward,
                        patch.object(app_mod, "urlopen", side_effect=[receipt]) as send,
                    ):
                        statuses = [
                            client.post("/wechat", json=payload, headers={"x-wx-source": "other"}).status_code
                            for _ in expected_statuses
                        ]
                    self.assertEqual(statuses, expected_statuses)
                    self.assertEqual(forward.call_count, expected_forwards)
                    send.assert_called_once()

    def test_cloud_forward_maintenance_is_text_only(self):
        import app as app_mod

        with (
            patch.object(app_mod, "_CLOUD_PUSH_ENABLED", True),
            patch.object(app_mod, "_TOKEN", ""),
            patch.object(app_mod, "_CLOUD_EXPECTED_SOURCE", ""),
            patch.object(app_mod, "_CLOUD_EXPECTED_ENV", ""),
            patch.object(app_mod, "_CLOUD_EXPECTED_APPID", ""),
            patch.object(app_mod, "_FORWARD_URL", "https://relay.example.com/relay/wechat"),
            patch.object(app_mod, "_FORWARD_FAIL_OPEN", False),
            patch.object(app_mod, "_AUTO_REPLY_ENABLED", False),
            patch.object(app_mod, "_forward_callback", return_value=(False, None)),
            patch.object(app_mod, "_send_customer_message", return_value=True) as send,
        ):
            client = TestClient(app_mod.app)
            payload = {
                "FromUserName": "test-reader",
                "MsgType": "event",
                "Event": "subscribe",
                "MsgId": "test-maintenance-event-only",
            }
            statuses = [
                client.post("/wechat", json=payload, headers={"x-wx-source": "other"}).status_code
                for _ in range(4)
            ]
        self.assertEqual(statuses, [502] * 4)
        send.assert_not_called()

    def test_cloud_forward_maintenance_waits_for_in_flight_receipt(self):
        with patch.dict(os.environ, {"WECHAT_TOKEN": "test-only-token"}, clear=False):
            import app as app_mod

        relay = "https://relay.example.com/relay/wechat"
        release = threading.Event()
        calls = 0

        started = threading.Event()
        calls_lock = threading.Lock()

        def forward(*args, **kwargs):
            nonlocal calls
            with calls_lock:
                calls += 1
                attempt = calls
            if attempt == 3:
                started.set()
                release.wait(timeout=2)
                raise TimeoutError("timed out")
            raise HTTPError(relay, 403, "Forbidden", None, None)

        with (
            patch.object(app_mod, "_CLOUD_PUSH_ENABLED", True),
            patch.object(app_mod, "_TOKEN", ""),
            patch.object(app_mod, "_CLOUD_EXPECTED_SOURCE", ""),
            patch.object(app_mod, "_CLOUD_EXPECTED_ENV", ""),
            patch.object(app_mod, "_CLOUD_EXPECTED_APPID", ""),
            patch.object(app_mod, "_FORWARD_URL", relay),
            patch.object(app_mod, "_FORWARD_FAIL_OPEN", False),
            patch.object(app_mod, "_AUTO_REPLY_ENABLED", False),
            patch.object(app_mod, "_forward_urlopen", side_effect=forward),
            patch.object(app_mod, "_send_customer_message", return_value=True) as send,
        ):
            client = TestClient(app_mod.app)

            def callback():
                return client.post(
                    "/wechat",
                    json={
                        "FromUserName": "test-reader",
                        "MsgType": "text",
                        "Content": "test",
                        "MsgId": "test-maintenance-in-flight",
                    },
                    headers={"x-wx-source": "other"},
                )

            self.assertEqual(callback().status_code, 502)
            self.assertEqual(callback().status_code, 502)
            with ThreadPoolExecutor(max_workers=1) as pool:
                pending = pool.submit(callback)
                try:
                    self.assertTrue(started.wait(timeout=2))
                    concurrent = callback()
                finally:
                    release.set()
                    unknown = pending.result(timeout=2)
            self.assertEqual((concurrent.status_code, unknown.status_code), (502, 502))
            self.assertEqual(callback().status_code, 502)
            self.assertEqual(calls, 4)
            send.assert_not_called()

    def test_6_escalate_failed_batch_sends_fallback_reply_after_creating_case(self):
        store = SupportStore(self.db_path, merge_enabled=False)
        try:
            sent: list[tuple[str, str]] = []

            def fake_send(to_user, content):
                sent.append((to_user, content))
                return {"ok": True, "errcode": 0, "errmsg": "ok"}

            pipeline = SupportPipeline(
                store=store,
                auto_reply_enabled=True,
                send_text_fn=fake_send,
            )
            res = store.ingest_event(
                {
                    "to_user": "gh_lib",
                    "from_user": "o_esc6",
                    "msg_type": "text",
                    "msg_id": "esc6",
                    "content": "系统崩溃测试问题",
                },
                classify_message("text", "系统崩溃测试问题"),
            )
            assert res.batch is not None
            outcome = FlushOutcome(batch=res.batch, event_seqs=(res.seq,), route_stage="ready_for_triage")
            asyncio.run(pipeline._escalate_failed_batch(outcome))

            cases = store.list_staff_cases(status="open")
            self.assertEqual(len(cases), 1)
            self.assertEqual(len(sent), 1)
            self.assertEqual(sent[0], ("o_esc6", FALLBACK_TEMPLATE_REPLY))
        finally:
            store.close()

    def test_failed_batch_cannot_create_case_after_concurrent_update(self):
        for update in ("new_message", "processed", "replied", "handoff", "ignored"):
            path = self.db_path.with_name(f"{update}.db")
            with self.subTest(update=update), closing(SupportStore(
                path, merge_enabled=False, max_preempts=None,
            )) as store, closing(SupportStore(path, merge_enabled=False, max_preempts=None)) as writer:
                def ingest(target, msg_id, text):
                    return target.ingest_event({
                        "to_user": "gh_lib", "from_user": "reader", "msg_type": "text",
                        "msg_id": msg_id, "content": text,
                    }, classify_message("text", text))

                def flush(target, result):
                    batch = result.batch
                    assert batch is not None
                    outcome, _ = target.commit_batch_generation(
                        batch.batch_id, batch.generation, route_stage="ready_for_triage",
                    )
                    assert outcome is not None
                    return outcome

                first = ingest(store, "first", "图书馆几点开门？")
                outdated = flush(store, first)
                batch = outdated.batch
                send = Mock(return_value={"ok": True})
                pipeline = SupportPipeline(store=store, auto_reply_enabled=True, send_text_fn=send)
                create_case = store.create_staff_case
                newest = None
                handoff_case_id = None

                def create_after_update(**kwargs):
                    nonlocal newest, handoff_case_id
                    if update == "new_message":
                        newest = flush(writer, ingest(writer, "next", "我是问周末的开放时间"))
                    elif update == "processed":
                        writer.record_triage_run(
                            account_id=batch.account_id, reader_id=batch.reader_id, batch_id=batch.batch_id,
                            generation=batch.generation, clarified_already=False, stage_path="decision_unknown",
                        )
                    elif update == "replied":
                        writer.record_outbound_reply(
                            account_id=batch.account_id, reader_id=batch.reader_id, trigger_kind="staff_dashboard_reply",
                            trigger_ref_id=first.seq, outbox_event_seq=first.seq, outbox_reader_event_seq=first.seq,
                            content="图书馆八点开门。", delivery_mode="direct_https", status="sent",
                        )
                    elif update == "handoff":
                        handoff_case_id = ingest(writer, "next", "转人工").staff_case_id
                        assert handoff_case_id is not None
                    else:
                        writer.ignore_inbox_event(first.seq)
                    return create_case(**kwargs)

                with patch.object(store, "create_staff_case", side_effect=create_after_update):
                    asyncio.run(pipeline._escalate_failed_batch(outdated))

                self.assertEqual(
                    [case["case_id"] for case in store.list_staff_cases()],
                    [handoff_case_id] if update == "handoff" else [],
                )
                send.assert_not_called()
                current_batch = store.get_batch(batch.batch_id)
                assert current_batch is not None
                if update == "processed":
                    self.assertEqual([run["stage_path"] for run in store.list_triage_runs()], ["decision_unknown"])
                elif update == "replied":
                    self.assertEqual([reply["status"] for reply in store.list_outbound_replies()], ["sent"])
                elif update == "ignored":
                    self.assertEqual(current_batch.route_stage, "ignored_only")
                elif update == "handoff":
                    self.assertEqual(current_batch.staff_case_id, handoff_case_id)
                else:
                    assert newest is not None
                    self.assertEqual(newest.batch.batch_id, batch.batch_id)
                    self.assertGreater(newest.batch.generation, batch.generation)
                    self.assertIsNone(current_batch.staff_case_id)
                    asyncio.run(pipeline._escalate_failed_batch(newest))
                    send.assert_called_once_with("reader", FALLBACK_TEMPLATE_REPLY)
                    [case] = store.list_staff_cases()
                    self.assertIn("我是问周末的开放时间", case["summary"])
                    self.assertEqual(case["summary"], newest.batch.merged_text)


if __name__ == "__main__":
    unittest.main()
