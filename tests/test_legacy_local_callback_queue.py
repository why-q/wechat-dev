"""Crash recovery for replies on the legacy single-host service."""

import asyncio
from collections import deque
from contextlib import closing
import cloud_queue
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
import threading
from types import ModuleType
import unittest
from unittest.mock import Mock, call, patch

try:
    from tests.test_app import _ASGIClient, _message_xml, _signed_query, wechat_app
except ModuleNotFoundError:
    from test_app import _ASGIClient, _message_xml, _signed_query, wechat_app


class LegacyLocalReplyQueueTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.state_dir = Path(self.enterContext(TemporaryDirectory()))
        self.database = self.state_dir / "local-replies.sqlite3"
        self.loop = asyncio.get_running_loop()
        self.sent = asyncio.Queue()
        self.send_error = None
        self.responder = Mock()
        self.responder.answer.return_value = "合成答复"
        rag_module = ModuleType("rag_poc.cli")
        rag_module.RagResponder = lambda: self.responder
        self.enterContext(patch.dict(sys.modules, {"rag_poc.cli": rag_module}))
        for key, value in (
            ("_AUTO_REPLY_ENABLED", True),
            ("_CLOUD_PUSH_ENABLED", False),
            ("_FORWARD_URL", ""),
            ("_LOCAL_REPLY_STATE_DIR", str(self.state_dir)),
            ("_MESSAGES", deque(maxlen=wechat_app.MAX_MESSAGES)),
            ("_MESSAGE_IDS", set()),
            ("_WECHAT_OPEN_API_ENABLED", False),
        ):
            self.enterContext(patch.object(wechat_app, key, value, create=(key == "_LOCAL_REPLY_STATE_DIR")))
        self.enterContext(patch.object(wechat_app, "_get_access_token", return_value="test-access-token"))
        self.send = self.enterContext(patch.object(wechat_app, "_request_json", side_effect=self._send))

    def _rows(self):
        with closing(sqlite3.connect(self.database)) as db:
            return db.execute(
                "SELECT digest, question, recipient, send_started_at FROM local_replies ORDER BY id"
            ).fetchall()

    def _send(self, url, payload):
        error = self.send_error
        self.loop.call_soon_threadsafe(self.sent.put_nowait, (payload, self._rows()))
        if error is not None:
            raise error
        return {"errcode": 0}

    def _pre_send_failure(self):
        failed = asyncio.Event()

        def reject_token_fetch():
            self.loop.call_soon_threadsafe(failed.set)
            raise TimeoutError("synthetic token fetch timeout")

        return failed, patch.object(wechat_app, "_get_access_token", side_effect=reject_token_fetch)

    async def _post(self, body, *, application=None):
        client = _ASGIClient(application or wechat_app.app)
        return await client.async_request("POST", "/wechat", query=_signed_query(), body=body)

    async def _post_ok(self, body, *, application=None):
        response = await self._post(body, application=application)
        self.assertEqual((response.status_code, response.text), (200, "success"))

    async def _sent(self):
        return await asyncio.wait_for(self.sent.get(), timeout=2)

    async def test_ack_deduplicates_and_recovers_only_until_send_starts(self):
        question = "合成原文：本馆有测试书吗？"
        reader = "synthetic-private-reader"
        message_id = "synthetic-private-message-id"
        body = _message_xml("text", reader=reader, text=question, message_id=message_id)

        async def check_ack(scope, receive, send):
            async def inspect(message):
                if message["type"] == "http.response.start" and message["status"] == 200:
                    self.assertTrue(self.database.is_file(), "acknowledged without a durable queue")
                    self.assertEqual([row[1:] for row in self._rows()], [(question, reader, None)])
                await send(message)

            await wechat_app.app(scope, receive, inspect)

        failed, token_failure = self._pre_send_failure()
        with token_failure:
            async with wechat_app._lifespan(wechat_app.app):
                await asyncio.gather(
                    self._post_ok(body, application=check_ack),
                    self._post_ok(body, application=check_ack),
                )
                await asyncio.wait_for(failed.wait(), timeout=2)
        self.send.assert_not_called()
        self.responder.answer.assert_called_once_with(question)

        self.send_error = TimeoutError("synthetic send with unknown outcome")
        async with wechat_app._lifespan(wechat_app.app):
            payload, rows_at_send = await self._sent()
            self.assertEqual(payload, {"touser": reader, "msgtype": "text", "text": {"content": "合成答复"}})
            (digest, stored_question, stored_reader, started_at), = rows_at_send
            self.assertEqual(len(digest), 32)
            self.assertEqual((stored_question, stored_reader), (None, None))
            self.assertGreater(started_at, 0)
            for private_text in (question, reader, message_id, "合成答复"):
                self.assertNotIn(private_text.encode(), self.database.read_bytes())
        self.assertEqual(self.responder.answer.call_args_list, [call(question), call(question)])

        self.send_error = None
        async with wechat_app._lifespan(wechat_app.app):
            await self._post_ok(body)
            await self._post_ok(_message_xml("text", reader="next-reader", message_id="next-id"))
            payload, _ = await self._sent()
            self.assertEqual(payload["touser"], "next-reader")
        self.assertEqual(self.send.call_count, 2)

    async def test_locked_db_refuses_ack_within_callback_budget(self):
        body = _message_xml("text")
        async with wechat_app._lifespan(wechat_app.app):
            with closing(sqlite3.connect(self.database, timeout=0.25)) as lock:
                lock.execute("BEGIN EXCLUSIVE")
                start = self.loop.time()
                response = await self._post(body)
                self.assertEqual(response.status_code, 503)
                self.assertLess(self.loop.time() - start, 5)
                lock.rollback()
            self.assertEqual(self._rows(), [])
            self.send.assert_not_called()
            await self._post_ok(body)
            payload, _ = await self._sent()
            self.assertEqual(payload["touser"], "reader-id-not-for-display")

    async def test_pre_send_failure_retries_in_process_without_blocking_new_readers(self):
        failed = asyncio.Event()
        token_attempts = 0

        def fail_once():
            nonlocal token_attempts
            token_attempts += 1
            if token_attempts == 1:
                self.loop.call_soon_threadsafe(failed.set)
                raise TimeoutError("synthetic token fetch timeout")
            return "test-access-token"

        with (
            patch.object(wechat_app, "_get_access_token", side_effect=fail_once),
            patch.object(cloud_queue, "_LOCAL_REPLY_RETRY_BASE_SECONDS", 0.5, create=True),
            patch.object(cloud_queue, "_LOCAL_REPLY_RETRY_MAX_SECONDS", 0.5, create=True),
        ):
            async with wechat_app._lifespan(wechat_app.app):
                await self._post_ok(_message_xml("text", reader="retry-reader", message_id="retry-id"))
                await asyncio.wait_for(failed.wait(), timeout=2)
                await self._post_ok(_message_xml("text", reader="new-reader", message_id="new-id"))

                payload, _ = await asyncio.wait_for(self._sent(), timeout=0.4)
                self.assertEqual(payload["touser"], "new-reader")
                payload, _ = await self._sent()
                self.assertEqual(payload["touser"], "retry-reader")

        self.assertEqual(token_attempts, 3)
        self.assertEqual(self.send.call_count, 2)

    async def test_repeated_pre_send_failures_back_off_and_remain_pending(self):
        attempts = asyncio.Queue()
        failure_enabled = True

        def get_token():
            nonlocal failure_enabled
            if failure_enabled:
                self.loop.call_soon_threadsafe(attempts.put_nowait, self.loop.time())
                raise TimeoutError("synthetic token fetch timeout")
            return "test-access-token"

        with (
            patch.object(wechat_app, "_get_access_token", side_effect=get_token),
            patch.object(cloud_queue, "_LOCAL_REPLY_RETRY_BASE_SECONDS", 0.01, create=True),
            patch.object(cloud_queue, "_LOCAL_REPLY_RETRY_MAX_SECONDS", 0.02, create=True),
        ):
            async with wechat_app._lifespan(wechat_app.app):
                await self._post_ok(_message_xml("text", reader="pending-reader", message_id="pending-id"))
                times = [await asyncio.wait_for(attempts.get(), timeout=2) for _ in range(5)]
                self.assertGreaterEqual(times[-1] - times[-2], 0.015)
                self.assertLess(times[-1] - times[-2], 0.06)
                self.assertEqual([row[1:] for row in self._rows()], [("你好", "pending-reader", None)])
                self.send.assert_not_called()

                failure_enabled = False
                await self._post_ok(_message_xml("text", reader="new-reader", message_id="new-id"))
                payload, _ = await self._sent()
                self.assertEqual(payload["touser"], "new-reader")
                payload, _ = await self._sent()
                self.assertEqual(payload["touser"], "pending-reader")

    async def test_unknown_send_is_not_retried_in_process(self):
        self.send_error = TimeoutError("synthetic send with unknown outcome")
        with (
            patch.object(cloud_queue, "_LOCAL_REPLY_RETRY_BASE_SECONDS", 0.01, create=True),
            patch.object(cloud_queue, "_LOCAL_REPLY_RETRY_MAX_SECONDS", 0.01, create=True),
        ):
            async with wechat_app._lifespan(wechat_app.app):
                await self._post_ok(_message_xml("text", reader="unknown-reader", message_id="unknown-id"))
                payload, rows = await self._sent()
                self.assertEqual(payload["touser"], "unknown-reader")
                self.assertIsNotNone(rows[0][3])
                self.send_error = None
                await asyncio.sleep(0.05)
                self.assertTrue(self.sent.empty())

                await self._post_ok(_message_xml("text", reader="new-reader", message_id="new-id"))
                payload, _ = await self._sent()
                self.assertEqual(payload["touser"], "new-reader")

        self.assertEqual(self.send.call_count, 2)


    async def test_enqueue_that_finishes_after_deadline_still_drains(self):
        release = threading.Event()
        enqueue = wechat_app._enqueue_local_reply

        def slow_enqueue(*args):
            if not release.wait(timeout=2):
                raise TimeoutError("test never released the database write")
            return enqueue(*args)

        async with wechat_app._lifespan(wechat_app.app):
            try:
                with (
                    patch.object(wechat_app, "_FORWARD_CALLBACK_BUDGET_SECONDS", 0.05),
                    patch.object(wechat_app, "_enqueue_local_reply", side_effect=slow_enqueue),
                ):
                    body = _message_xml("text")
                    self.assertEqual((await self._post(body)).status_code, 503)
            finally:
                release.set()
            payload, _ = await self._sent()
            self.assertEqual(payload["touser"], "reader-id-not-for-display")
            await self._post_ok(body)
        self.send.assert_called_once()

    async def test_missing_message_id_dedup_and_receipt_retention_keep_pending(self):
        async with wechat_app._lifespan(wechat_app.app):
            with patch.object(cloud_queue, "_LOCAL_REPLY_MAX_RECEIPTS", 2):
                failed, token_failure = self._pre_send_failure()
                with token_failure:
                    await self._post_ok(_message_xml("text", reader="pending-reader", message_id="pending-id"))
                    await asyncio.wait_for(failed.wait(), timeout=2)

                first = _message_xml("text", reader="first-reader", message_id="")
                await self._post_ok(first)
                _, rows = await self._sent()
                first_digest = rows[-1][0]
                await self._post_ok(first.replace(b"</xml>", b"\n</xml>"))
                second = _message_xml("text", reader="second-reader", message_id="")
                await self._post_ok(second)
                payload, rows = await self._sent()
                self.assertEqual(payload["touser"], "second-reader")
                second_digest = rows[-1][0]
                await self._post_ok(_message_xml("text", reader="third-reader", message_id=""))
                payload, rows = await self._sent()
                self.assertEqual(payload["touser"], "third-reader")
                self.assertEqual([row[1:] for row in rows if row[3] is None], [("你好", "pending-reader", None)])
                self.assertEqual(sum(row[3] is not None for row in rows), 2)
                self.assertNotIn(first_digest, [row[0] for row in rows])

                with closing(sqlite3.connect(self.database)) as db, db:
                    db.execute("UPDATE local_replies SET send_started_at = 0 WHERE digest = ?", (second_digest,))
                await self._post_ok(second)
                payload, _ = await self._sent()
                self.assertEqual(payload["touser"], "second-reader")

    async def test_db_requires_explicit_directory_and_standalone_local_replies(self):
        for variable, value in (
            ("_LOCAL_REPLY_STATE_DIR", ""),
            ("_FORWARD_URL", "https://synthetic.invalid/relay/wechat"),
            ("_CLOUD_PUSH_ENABLED", True),
            ("_AUTO_REPLY_ENABLED", False),
        ):
            with self.subTest(variable=variable), patch.object(wechat_app, variable, value):
                async with wechat_app._lifespan(wechat_app.app):
                    self.assertFalse(any(self.state_dir.iterdir()))
