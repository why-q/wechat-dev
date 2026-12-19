"""Reader feedback corrections, durable receipts, and explicit handoff follow-ups."""

import asyncio
from contextlib import closing
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from fastapi import FastAPI
import httpx

from support_backend import SupportPipeline, SupportStore, classify_message
from support_backend.dashboard import create_dashboard_router
from support_backend.filters import FEEDBACK_RECEIVED_REPLY, HUMAN_HANDOFF_REPLY


_FEEDBACK = "希望图书馆延长周末服务时间。"
_QUESTION = "请问静音舱怎么预约？"
_ANSWER = "请在预约页面选择空闲时段。"
_ORIGIN = "https://dashboard.example"


class FeedbackConversionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.db_path = Path(folder.name) / "support.sqlite"
        self.now = 1_800_000_000.0
        self.sent = []

    def _store(self, **options):
        return SupportStore(self.db_path, clock=lambda: self.now, **options)

    def _send(self, reader, text):
        self.sent.append((reader, text))
        return {"ok": True}

    def _message(self, store, msg_id, text):
        return store.ingest_event({
            "to_user": "library", "from_user": "reader", "msg_type": "text",
            "msg_id": msg_id, "content": text,
        }, classify_message("text", text))

    def _mixed_batch(self, store):
        feedback = self._message(store, "feedback", _FEEDBACK)
        question = self._message(store, "question", _QUESTION)
        self.assertEqual(feedback.batch.batch_id, question.batch.batch_id)
        return feedback, question

    def _client(self, store, pipeline):
        app = FastAPI()
        app.state.support_store = store
        app.state.support_pipeline = pipeline
        app.include_router(create_dashboard_router(
            admin_password="admin-test-password", librarian_password="librarian-test-password", public_origin=_ORIGIN,
        ))
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=_ORIGIN,
            auth=("admin", "admin-test-password"), headers={"origin": _ORIGIN},
        )

    async def _convert(self, client, event_seq, *, receipt=False):
        return await client.post(
            f"/dashboard/librarian/inbox/{event_seq}/to-feedback",
            data={"view": "inbox", "send_receipt": "yes" if receipt else "no"},
        )

    async def _ignore(self, client, event_seq):
        response = await client.post(f"/dashboard/librarian/inbox/{event_seq}/ignore", data={"view": "inbox"})
        self.assertEqual(response.status_code, 303)
        self.assertIn("result=inbox-ignored", response.headers["location"])

    async def test_inbox_group_actions_keep_scope_and_send_one_receipt(self):
        with closing(self._store(merge_enabled=True)) as store:
            first, last = self._mixed_batch(store)
            pipeline = SupportPipeline(store, send_text_fn=self._send)
            path = f"/dashboard/librarian/inbox/{last.seq}/"
            group = {"batch_seqs": f"{first.seq},{last.seq}", "view": "inbox"}
            async with self._client(store, pipeline) as client:
                for invalid in ("", "1", "2,1", "1,1", "1,999", "1,9223372036854775808"):
                    await client.post(path + "ignore", data={"batch_seqs": invalid})
                    self.assertFalse(any(row["ignored"] for row in store.list_librarian_inbox()))
                await client.post(path + "ignore", data=group)
                self.assertEqual([r["ignored"] for r in store.list_librarian_inbox()], [True, True])
                await client.post(path + "restore", data=group)
                self.assertEqual([r["ignored"] for r in store.list_librarian_inbox()], [False, False])
                for _ in range(2):
                    await client.post(path + "to-feedback", data={**group, "send_receipt": "yes"})
                self.assertEqual([f["content"] for f in store.list_feedbacks()], [_FEEDBACK + "\n" + _QUESTION])
                self.assertEqual(self.sent, [("reader", FEEDBACK_RECEIVED_REPLY)])

    async def _recover(self, pipeline):
        try:
            await pipeline.start()
            await pipeline.wait_for_idle()
        finally:
            await pipeline.stop()

    async def test_open_mixed_batch_excludes_only_converted_event(self):
        with closing(self._store(merge_enabled=True)) as store:
            feedback, question = self._mixed_batch(store)
            converted = store.convert_inbound_event_to_feedback(feedback.seq)
            duplicate = store.convert_inbound_event_to_feedback(feedback.seq)
            self.assertEqual(duplicate["feedback_id"], converted["feedback_id"])
            self.assertEqual([(item["event_seq"], item["content"]) for item in store.list_feedbacks()], [
                (feedback.seq, _FEEDBACK),
            ])
            self.now += 20
            [outcome] = store.flush_due_batches()
            self.assertEqual(outcome.event_seqs, (question.seq,))
            self.assertEqual(outcome.batch.merged_text, _QUESTION)

    async def test_flushed_mixed_batch_rejects_pending_plan_and_retriages_remainder(self):
        with closing(self._store(merge_enabled=True)) as store:
            feedback, question = self._mixed_batch(store)
            old = store.flush_batch(question.batch.batch_id).batch
            store.record_triage_run(
                batch_id=old.batch_id, account_id=old.account_id, reader_id=old.reader_id,
                generation=old.generation, clarified_already=False, stage_path="tier1_preset",
                reply_preview="旧批次答案", outbound=("preset_exact", old.batch_id, question.seq),
            )
            self.assertTrue(store.has_triage_reply(old.batch_id))
            self.assertIsNotNone(store.convert_inbound_event_to_feedback(feedback.seq))
            self.assertFalse(store.has_triage_reply(old.batch_id))

        with closing(self._store(merge_enabled=True)) as restarted:
            inspected = []

            async def triage(outcome):
                inspected.append((outcome.event_seqs, outcome.batch.merged_text))

            async def commit(outcome, plan):
                await pipeline.deliver_reply(
                    account_id="library", reader_id="reader", trigger_kind="preset_exact",
                    trigger_ref_id=outcome.batch.batch_id, batch_id=outcome.batch.batch_id, content=_ANSWER,
                )

            pipeline = SupportPipeline(
                restarted, triage_fn=triage, commit_handler=commit, send_text_fn=self._send, auto_reply_enabled=True,
            )
            await self._recover(pipeline)
            self.assertEqual(inspected, [((question.seq,), _QUESTION)])
            self.assertEqual(self.sent, [("reader", _ANSWER)])
            self.assertEqual([(item["content"], item["status"]) for item in restarted.list_outbound_replies()], [
                (_ANSWER, "sent"), ("旧批次答案", "cancelled"),
            ])

    async def test_immediate_generation_reprocesses_remaining_batch_messages(self):
        with closing(self._store(merge_enabled=False)) as store:
            feedback, question = self._mixed_batch(store)
            old_generation = question.batch.generation
            converted = store.convert_inbound_event_to_feedback(feedback.seq)
            self.assertEqual(converted["status"], "processing")
            batch = store.get_batch(question.batch.batch_id)
            self.assertEqual(batch.generation, old_generation + 1)
            self.assertEqual(batch.message_count, 1)
            self.assertEqual(batch.merged_text, _QUESTION)
            seen = []

            async def triage(outcome):
                seen.append((outcome.event_seqs, outcome.batch.merged_text))

            async def commit(outcome, _plan):
                await pipeline.deliver_reply(
                    account_id="library", reader_id="reader", trigger_kind="tier1_preset",
                    trigger_ref_id=outcome.batch.batch_id, batch_id=outcome.batch.batch_id, content=_ANSWER,
                )

            pipeline = SupportPipeline(
                store, triage_fn=triage, commit_handler=commit, send_text_fn=self._send, auto_reply_enabled=True,
            )
            await self._recover(pipeline)
            self.assertEqual(seen, [((question.seq,), _QUESTION)])
            self.assertEqual(self.sent, [("reader", _ANSWER)])

    async def test_ignore_during_flushed_triage_retries_before_later_batch(self):
        await self._assert_ignore_retriages(merge_enabled=True)

    async def test_ignore_during_immediate_triage_retries_remaining_question(self):
        await self._assert_ignore_retriages(merge_enabled=False)

    async def _assert_ignore_retriages(self, *, merge_enabled):
        old_started, release_old = asyncio.Event(), asyncio.Event()
        retry_started, release_retry = asyncio.Event(), asyncio.Event()
        seen = []

        async def triage(outcome):
            seen.append(outcome)
            if len(seen) == 1:
                old_started.set()
                try:
                    await release_old.wait()
                except asyncio.CancelledError:
                    # A triage call can return a result despite cancellation.
                    await release_old.wait()
                return "旧批次答案"
            retry_started.set()
            await release_retry.wait()
            return _ANSWER

        async def commit(outcome, answer):
            batch = outcome.batch
            await pipeline.deliver_reply(
                account_id=batch.account_id, reader_id=batch.reader_id, trigger_kind="preset_exact",
                trigger_ref_id=batch.batch_id, batch_id=batch.batch_id, content=answer,
            )

        with closing(self._store(merge_enabled=merge_enabled)) as store:
            pipeline = SupportPipeline(
                store, triage_fn=triage, commit_handler=commit, send_text_fn=self._send,
                auto_reply_enabled=True, stale_recovery_interval_seconds=0,
            )
            await pipeline.start()
            try:
                feedback, question = self._mixed_batch(store)
                await pipeline.process_ingest_side_effects(question, {})
                if merge_enabled:
                    self.now += 20
                    pipeline.notify_scheduler()
                await asyncio.wait_for(old_started.wait(), timeout=2)
                self.assertEqual(seen[0].event_seqs, (feedback.seq, question.seq))
                if merge_enabled:
                    later = self._message(store, "later", "请问今天几点闭馆？")
                    self.assertNotEqual(later.batch.batch_id, question.batch.batch_id)
                    await pipeline.process_ingest_side_effects(later, {})
                async with self._client(store, pipeline) as client:
                    await self._ignore(client, feedback.seq)
                release_old.set()
                await asyncio.wait_for(retry_started.wait(), timeout=2)
                self.assertEqual(self.sent, [])
                release_retry.set()
                await pipeline.wait_for_idle(timeout=2)
                self.assertEqual([outcome.event_seqs for outcome in seen], [(feedback.seq, question.seq), (question.seq,)])
                old, retry = seen
                self.assertEqual(retry.batch.merged_text, _QUESTION)
                self.assertGreater(retry.batch.generation, old.batch.generation)
                self.assertEqual(self.sent, [("reader", _ANSWER)])
                self.assertEqual([(reply["content"], reply["status"]) for reply in store.list_outbound_replies()], [
                    (_ANSWER, "sent"),
                ])
                if merge_enabled:
                    self.assertEqual(store.get_batch(later.batch.batch_id).status, "open")
            finally:
                release_old.set()
                release_retry.set()
                await pipeline.stop()

    async def test_ignoring_all_messages_in_open_batch_leaves_nothing_to_triage(self):
        with closing(self._store(merge_enabled=True)) as store:
            feedback, question = self._mixed_batch(store)
            pipeline = SupportPipeline(store)
            async with self._client(store, pipeline) as client:
                await self._ignore(client, feedback.seq)
                self.assertEqual(store.get_batch(question.batch.batch_id).merged_text, _QUESTION)
                await self._ignore(client, question.seq)
            self.now += 20
            self.assertEqual(store.flush_due_batches(), [])
            self.assertEqual(store.recover_uncommitted_flushed_batches(), [])

    async def test_single_conversion_leaves_nothing_for_auto_triage(self):
        with closing(self._store(merge_enabled=True)) as store:
            feedback = self._message(store, "feedback", _FEEDBACK)
            self.assertIsNotNone(store.convert_inbound_event_to_feedback(feedback.seq))
            self.now += 20
            self.assertEqual(store.flush_due_batches(), [])
            self.assertEqual(store.recover_uncommitted_flushed_batches(), [])

    async def test_case_linked_events_cannot_create_feedback_or_receipts(self):
        for link in ("direct", "source", "message", "batch"):
            with self.subTest(link=link), closing(SupportStore(
                self.db_path.with_name(f"{link}.sqlite"), clock=lambda: self.now,
            )) as store:
                feedback, question = self._mixed_batch(store)
                case = store.create_staff_case(
                    account_id="library", reader_id="reader", summary=_QUESTION,
                    source_batch_id=question.batch.batch_id, source_event_seq=feedback.seq,
                )
                with closing(sqlite3.connect(store.db_path)) as conn, conn:
                    if link != "direct":
                        conn.execute("UPDATE inbound_events SET staff_case_id = NULL")
                    if link != "source":
                        conn.execute("UPDATE staff_cases SET source_event_seq = NULL")
                    if link != "message":
                        conn.execute("UPDATE staff_case_messages SET event_seq = NULL")
                    if link != "batch":
                        conn.execute("UPDATE merge_batches SET staff_case_id = NULL")
                before_case = store.get_staff_case_with_messages(case.case_id)
                before_batch = store.get_batch(question.batch.batch_id)
                converted = store.convert_inbound_event_to_feedback(
                    feedback.seq, receipt_text=FEEDBACK_RECEIVED_REPLY,
                )
                self.assertEqual(
                    (converted, len(store.list_feedbacks()), len(store.list_staff_cases(status="open"))),
                    (None, 0, 1),
                )
                self.assertEqual(store.list_outbound_replies(), [])
                self.assertEqual(store.get_staff_case_with_messages(case.case_id), before_case)
                self.assertEqual(store.get_batch(question.batch.batch_id), before_batch)

    async def test_case_linked_feedback_route_rejects_conversion_and_hides_action(self):
        with closing(self._store()) as store:
            feedback, question = self._mixed_batch(store)
            case = store.create_staff_case(
                account_id="library", reader_id="reader", summary=_QUESTION,
                source_batch_id=question.batch.batch_id, source_event_seq=feedback.seq,
            )
            unlinked = store.ingest_event({
                "to_user": "library", "from_user": "other-reader", "msg_type": "text",
                "msg_id": "unlinked", "content": _FEEDBACK,
            }, classify_message("text", _FEEDBACK))
            before_case = store.get_staff_case_with_messages(case.case_id)
            pipeline = SupportPipeline(store, send_text_fn=self._send)
            async with self._client(store, pipeline) as client:
                for receipt in (False, True):
                    response = await self._convert(client, feedback.seq, receipt=receipt)
                    self.assertEqual(response.status_code, 303)
                    self.assertIn("result=not-found", response.headers["location"])
                page = await client.get("/dashboard/librarian?view=inbox&show=all")
                self.assertEqual(page.status_code, 200)
                for event, eligible in ((unlinked, True), (feedback, False)):
                    self.assertNotIn(f'/inbox/{event.seq}/to-feedback', page.text)
                    history = await client.get(f"/dashboard/librarian/inbox/{event.seq}/history?scope=session")
                    self.assertEqual(history.status_code, 200)
                    item = next(item for item in history.json()["items"] if item["role"] == "reader" and item["seq"] == event.seq)
                    self.assertEqual(item.get("inbox_action", {}).get("can_feedback", False), eligible)
            self.assertEqual(store.list_feedbacks(), [])
            self.assertEqual(store.list_outbound_replies(), [])
            self.assertEqual(self.sent, [])
            self.assertEqual(store.get_staff_case_with_messages(case.case_id), before_case)

    async def test_receipt_and_feedback_commit_together(self):
        with closing(self._store(merge_enabled=True)) as store:
            feedback, question = self._mixed_batch(store)
            pipeline = SupportPipeline(store, send_text_fn=self._send)
            with closing(sqlite3.connect(self.db_path)) as conn, conn:
                conn.execute("""
                    CREATE TRIGGER abort_pending_reply BEFORE INSERT ON outbound_replies
                    WHEN NEW.status = 'pending' BEGIN SELECT RAISE(ABORT, 'pending reply interrupted'); END
                """)
            async with self._client(store, pipeline) as client:
                with self.assertRaisesRegex(sqlite3.IntegrityError, "pending reply interrupted"):
                    await self._convert(client, feedback.seq, receipt=True)
            self.assertEqual(store.list_feedbacks(), [])
            self.assertEqual(self.sent, [])
            outcome = store.flush_batch(question.batch.batch_id)
            self.assertEqual(outcome.event_seqs, (feedback.seq, question.seq))

    async def test_unstarted_receipt_survives_restart_and_is_sent_once(self):
        with closing(self._store()) as store:
            feedback = self._message(store, "feedback", _FEEDBACK)
            pipeline = SupportPipeline(store, send_text_fn=self._send, auto_reply_enabled=False)
            convert = store.convert_inbound_event_to_feedback

            def interrupt_after_commit(*args, **kwargs):
                convert(*args, **kwargs)
                raise RuntimeError("interrupted after registration")

            async with self._client(store, pipeline) as client:
                with patch.object(store, "convert_inbound_event_to_feedback", side_effect=interrupt_after_commit):
                    with self.assertRaisesRegex(RuntimeError, "interrupted after registration"):
                        await self._convert(client, feedback.seq, receipt=True)
            self.assertEqual(self.sent, [])
            self.assertEqual([item["content"] for item in store.list_feedbacks()], [_FEEDBACK])
            self.assertEqual([item["status"] for item in store.list_outbound_replies()], ["pending"])

        for _ in range(2):
            with closing(self._store()) as restarted:
                pipeline = SupportPipeline(restarted, send_text_fn=self._send, auto_reply_enabled=False)
                await self._recover(pipeline)
                async with self._client(restarted, pipeline) as client:
                    response = await self._convert(client, feedback.seq, receipt=True)
                self.assertIn("result=inbox-already-feedback", response.headers["location"])
                self.assertEqual(self.sent, [("reader", FEEDBACK_RECEIVED_REPLY)])
                self.assertEqual([item["status"] for item in restarted.list_outbound_replies()], ["sent"])
                history = restarted.get_inbox_message_history(feedback.seq)
                self.assertEqual(
                    [item["content"] for item in history["items"]],
                    [_FEEDBACK, FEEDBACK_RECEIVED_REPLY],
                )

    async def test_rejected_and_unknown_receipts_have_distinct_notices_and_do_not_retry(self):
        def send(reader, text):
            self.sent.append((reader, text))
            if len(self.sent) == 1:
                return {"ok": False, "errcode": 45015}
            raise TimeoutError

        with closing(self._store()) as store:
            pipeline = SupportPipeline(store, send_text_fn=send, auto_reply_enabled=False)
            rejected = self._message(store, "rejected", _FEEDBACK)
            uncertain = self._message(store, "uncertain", _FEEDBACK)
            async with self._client(store, pipeline) as client:
                failed = await self._convert(client, rejected.seq, receipt=True)
                unknown = await self._convert(client, uncertain.seq, receipt=True)
                self.assertIn("result=inbox-feedback-receipt-failed", failed.headers["location"])
                self.assertIn("result=send-unknown", unknown.headers["location"])
                page = await client.get(unknown.headers["location"])
                self.assertIn("发送结果未确认", page.text)
            self.assertEqual([item["status"] for item in store.list_outbound_replies()], ["unknown", "failed"])

        with closing(self._store()) as restarted:
            await self._recover(SupportPipeline(restarted, send_text_fn=send, auto_reply_enabled=False))
            self.assertEqual(self.sent, [("reader", FEEDBACK_RECEIVED_REPLY)] * 2)

    async def test_non_receipt_conversion_rejects_stale_history_epoch(self):
        with closing(self._store()) as store:
            feedback = self._message(store, "feedback", _FEEDBACK)
            pipeline = SupportPipeline(store, send_text_fn=self._send)
            client = self._client(store, pipeline)
            original_epoch = pipeline.staff_reply_epoch

            def maintenance_starts_after_snapshot():
                epoch = original_epoch()
                store._maintenance_epoch += 1
                return epoch

            with patch.object(pipeline, "staff_reply_epoch", side_effect=maintenance_starts_after_snapshot):
                async with client:
                    response = await self._convert(client, feedback.seq)
            self.assertIn("result=not-found", response.headers["location"])
            self.assertEqual(store.list_feedbacks(), [])
            self.assertIsNotNone(store.get_inbox_event_target(feedback.seq))

    async def test_handoff_link_follows_open_case_instead_of_active_clarification(self):
        url = "https://library.example/booking"
        with closing(self._store(merge_enabled=True)) as store:
            question = self._message(store, "question", _QUESTION)
            batch = store.flush_batch(question.batch.batch_id).batch
            store.set_active_clarification(
                account_id="library", reader_id="reader", original_batch_id=batch.batch_id,
                original_question=_QUESTION, clarify_prompt="请发一下预约页面的链接。", ttl_seconds=600,
            )
            pipeline = SupportPipeline(store, send_text_fn=self._send, auto_reply_enabled=True)
            handoff_payload = {
                "to_user": "library", "from_user": "reader", "msg_type": "text",
                "msg_id": "handoff", "content": "人工",
            }
            handoff = pipeline.ingest_sync(handoff_payload)
            await pipeline.process_ingest_side_effects(handoff, handoff_payload)
            link_payload = {
                "transport": "cloud", "to_user": "library", "from_user": "reader", "msg_type": "link",
                "event": "", "msg_id": "link", "content": "",
                "raw_body": (
                    "<xml><ToUserName><![CDATA[library]]></ToUserName>"
                    "<FromUserName><![CDATA[reader]]></FromUserName><MsgType><![CDATA[link]]></MsgType>"
                    "<Title><![CDATA[预约页面]]></Title><Description><![CDATA[静音舱预约入口]]></Description>"
                    f"<Url><![CDATA[{url}]]></Url><MsgId>link</MsgId></xml>"
                ),
            }
            link = pipeline.ingest_sync(link_payload)
            await pipeline.process_ingest_side_effects(link, link_payload)
            self.assertIsNotNone(store.get_active_clarification("library", "reader"))
            case = store.get_staff_case_with_messages(handoff.staff_case_id)
            self.assertIsNotNone(case)
            self.assertEqual(link.staff_case_id, handoff.staff_case_id)
            self.assertIsNone(link.batch)
            timeline = [message for message in case["messages"] if message["sender_role"] == "reader"]
            self.assertEqual([message["content"] for message in timeline[:2]], [_QUESTION, "人工"])
            self.assertEqual([message["link_meta"]["url"] for message in timeline[2:]], [url])
            self.now += 20
            self.assertEqual(await pipeline.flush_due_now(), [])
            self.assertEqual(self.sent, [("reader", HUMAN_HANDOFF_REPLY)])
