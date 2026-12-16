import asyncio
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import Mock, patch

from support_backend import PresetCatalog, SupportPipeline, SupportResponder, SupportStore
from support_backend.filters import FEEDBACK_RECEIVED_REPLY, GRAY_ENROLL_REMOVED_REPLY
from support_backend.responder import TriagePlan


ACCOUNT = "library"
READER = "reader"
QUESTION = "请问图书馆几点开门？"
ANSWER = "图书馆早上八点开门。"
STAFF_ANSWER = "馆员确认今天早上八点开门。"
GRAY_KEYWORD = "test-gray-switch"


def message(msg_id, text=QUESTION, *, reader=READER):
    return {"to_user": ACCOUNT, "from_user": reader, "msg_type": "text", "msg_id": msg_id, "content": text}


def pending_answer(store, event, content=ANSWER):
    batch = store.flush_batch(event.batch.batch_id).batch
    return store.record_triage_run(
        batch_id=batch.batch_id, account_id=batch.account_id, reader_id=batch.reader_id,
        generation=batch.generation, clarified_already=False, stage_path="preset_exact",
        reply_preview=content, outbound=("preset_exact", batch.batch_id, event.seq),
    )


class OutboxGateTests(unittest.IsolatedAsyncioTestCase):
    async def test_restart_cancels_pending_answer_after_staff_reply_to_inbox_message(self):
        plan = TriagePlan(
            stage_path="preset_exact", clarified_already=False, combined_question=QUESTION,
            reply_text=ANSWER, trigger_kind="preset_exact",
        )
        send = Mock(return_value={"ok": True})
        with TemporaryDirectory() as folder:
            path = Path(folder) / "support.sqlite"
            with closing(SupportStore(path, merge_enabled=False)) as before:
                responder = SupportResponder(store=before, preset_catalog=PresetCatalog([]))
                pipeline = SupportPipeline(
                    before, auto_reply_enabled=True, send_text_fn=send,
                    triage_fn=lambda outcome: plan,
                )
                pipeline.commit_handler = lambda outcome, route: responder.apply_committed_plan(
                    outcome, route, deliver_reply_fn=pipeline.deliver_reply,
                )
                pre_claim = asyncio.Event()

                async def wait_before_claim(**kwargs):
                    pre_claim.set()
                    await asyncio.Future()

                await pipeline.start()
                try:
                    with patch.object(pipeline, "_deliver_reply", side_effect=wait_before_claim):
                        payload = message("original")
                        event = pipeline.ingest_sync(payload)
                        await pipeline.process_ingest_side_effects(event, payload)
                        await asyncio.wait_for(pre_claim.wait(), 2)
                        epoch = before.maintenance_epoch
                        with patch.object(before, "clear_operational_history", side_effect=OSError("no space")):
                            with self.assertRaisesRegex(OSError, "no space"):
                                await pipeline.clear_operational_history()
                        self.assertEqual(before.maintenance_epoch, epoch)
                    self.assertEqual([row["status"] for row in before.list_outbound_replies()], ["pending"])
                    self.assertIsNone(before.get_inbox_event_target(event.seq)["staff_case_id"])
                    delivery = await pipeline.deliver_staff_multimodal_reply(
                        account_id=ACCOUNT, reader_id=READER, trigger_ref_id=event.seq,
                        text=STAFF_ANSWER, operator_username="librarian", seq=event.seq,
                    )
                    self.assertTrue(delivery["ok"])
                finally:
                    await pipeline.stop()

            with closing(SupportStore(path, merge_enabled=False)) as after:
                recovered = SupportPipeline(after, auto_reply_enabled=True, send_text_fn=send)
                try:
                    await recovered.start(wait_for_recovery=False)
                    await recovered.wait_for_idle()
                finally:
                    await recovered.stop()
                self.assertEqual(
                    [(row["content"], row["status"]) for row in after.list_outbound_replies()],
                    [(STAFF_ANSWER, "sent"), (ANSWER, "cancelled")],
                )
                send.assert_called_once_with(READER, STAFF_ANSWER)

    async def test_recovery_cancels_exact_source_staff_answered_before_plan_commit(self):
        for newer_question in (False, True):
            with self.subTest(newer_question=newer_question), TemporaryDirectory() as folder:
                path = Path(folder) / "support.sqlite"
                now = 1_800_000_000.0
                send = Mock(return_value={"ok": True})
                with closing(SupportStore(path, merge_enabled=True, clock=lambda: now)) as store:
                    pipeline = SupportPipeline(store, auto_reply_enabled=True, send_text_fn=send)
                    original = pipeline.ingest_sync(message("original"))
                    delivery = await pipeline.deliver_staff_multimodal_reply(
                        account_id=ACCOUNT, reader_id=READER, trigger_ref_id=original.seq,
                        text=STAFF_ANSWER, operator_username="librarian", seq=original.seq,
                    )
                    self.assertTrue(delivery["ok"])
                    source = original
                    if newer_question:
                        now += 1
                        source = pipeline.ingest_sync(message("new", "节假日也一样吗？"))
                        self.assertEqual(source.batch.batch_id, original.batch.batch_id)
                    pending_answer(store, source)

                with closing(SupportStore(path, merge_enabled=True, clock=lambda: now)) as store:
                    pipeline = SupportPipeline(store, auto_reply_enabled=True, send_text_fn=send)
                    try:
                        await pipeline.start(wait_for_recovery=False)
                        await pipeline.wait_for_idle()
                    finally:
                        await pipeline.stop()
                    self.assertEqual(store.list_outbound_replies()[0]["status"], "sent" if newer_question else "cancelled")
                    self.assertEqual([call.args for call in send.call_args_list], [
                        (READER, STAFF_ANSWER), *([(READER, ANSWER)] if newer_question else []),
                    ])

    async def test_recovery_limits_staff_reply_to_its_source_batch(self):
        send = Mock(return_value={"ok": True})
        with TemporaryDirectory() as folder:
            path = Path(folder) / "support.sqlite"
            with closing(SupportStore(path, merge_enabled=True)) as store:
                pipeline = SupportPipeline(store, auto_reply_enabled=True, send_text_fn=send)
                first = pipeline.ingest_sync(message("first"))
                latest = pipeline.ingest_sync(message("latest"))
                self.assertEqual(first.batch.batch_id, latest.batch.batch_id)
                pending_answer(store, latest)
                new = pipeline.ingest_sync(message("new"))
                pending_answer(store, new, "新消息的答案。")
                other = pipeline.ingest_sync(message("other", reader="other-reader"))
                pending_answer(store, other, "另一位读者的答案。")
                delivery = await pipeline.deliver_staff_multimodal_reply(
                    account_id=ACCOUNT, reader_id=READER, trigger_ref_id=first.seq,
                    text=STAFF_ANSWER, operator_username="librarian", seq=first.seq,
                )
                self.assertTrue(delivery["ok"])

            with closing(SupportStore(path, merge_enabled=True)) as store:
                pipeline = SupportPipeline(store, auto_reply_enabled=True, send_text_fn=send)
                try:
                    await pipeline.start(wait_for_recovery=False)
                    await pipeline.wait_for_idle()
                finally:
                    await pipeline.stop()
                self.assertCountEqual([call.args for call in send.call_args_list], [
                    (READER, STAFF_ANSWER), (READER, "新消息的答案。"), ("other-reader", "另一位读者的答案。"),
                ])
                self.assertEqual(
                    {row["content"]: row["status"] for row in store.list_outbound_replies()},
                    {ANSWER: "cancelled", STAFF_ANSWER: "sent", "新消息的答案。": "sent", "另一位读者的答案。": "sent"},
                )

    async def test_receipt_for_attached_link_keeps_followup_answer(self):
        send = Mock(return_value={"ok": True})
        url = "https://catalog.example.test/item"
        with TemporaryDirectory() as folder:
            path = Path(folder) / "support.sqlite"
            with closing(SupportStore(path, merge_enabled=True)) as store:
                pipeline = SupportPipeline(store, auto_reply_enabled=True, send_text_fn=send)
                link = pipeline.ingest_sync(message("link", url))
                question = pipeline.ingest_sync(message("question"))
                pending_answer(store, question)
                self.assertIn(url, store.get_batch(question.batch.batch_id).merged_text)
                receipt = store.convert_inbound_event_to_feedback(
                    link.seq, operator_username="librarian", receipt_text=FEEDBACK_RECEIVED_REPLY,
                )
                delivery = await pipeline.deliver_pending_feedback_receipt(
                    receipt["receipt_reply_id"], expected_maintenance_epoch=store.maintenance_epoch,
                )
                self.assertTrue(delivery["ok"])

            with closing(SupportStore(path, merge_enabled=True)) as store:
                pipeline = SupportPipeline(store, auto_reply_enabled=True, send_text_fn=send)
                try:
                    await pipeline.start(wait_for_recovery=False)
                    await pipeline.wait_for_idle()
                finally:
                    await pipeline.stop()
                self.assertEqual([call.args for call in send.call_args_list], [
                    (READER, FEEDBACK_RECEIVED_REPLY), (READER, ANSWER),
                ])

    async def test_opt_out_before_claim_keeps_shadow_and_sends_exit_receipt(self):
        for static_member in (False, True):
            for use_outbox in (False, True):
                with self.subTest(static_member=static_member, use_outbox=use_outbox):
                    await self.check_opt_out_before_claim(static_member, use_outbox)

    async def check_opt_out_before_claim(self, static_member, use_outbox):
        send = Mock(return_value={"ok": True})
        with TemporaryDirectory() as folder, closing(SupportStore(Path(folder) / "support.sqlite")) as store:
            pipeline = SupportPipeline(
                store, auto_reply_enabled=True, send_text_fn=send,
                auto_reply_allowlist=(READER,) if static_member else (), gray_enroll_keyword=GRAY_KEYWORD,
            )
            if not static_member:
                store.enroll_allowlist(account_id=ACCOUNT, reader_id=READER)
            inbound = pipeline.ingest_sync(message("question"))
            run_id = pending_answer(store, inbound) if use_outbox else None
            kwargs = {
                "account_id": ACCOUNT, "reader_id": READER, "trigger_kind": "preset_exact",
                "trigger_ref_id": inbound.batch.batch_id, "seq": inbound.seq,
            }
            await pipeline.deliver_reply(**kwargs, content="名单正常时的自动回复。")
            send.assert_called_once_with(READER, "名单正常时的自动回复。")
            send.reset_mock()

            gate_passed = asyncio.Event()
            opt_out_done = Event()
            loop = asyncio.get_running_loop()
            get_quota = store.get_reader_reply_quota

            def pause_after_gate(*args, **options):
                quota = get_quota(*args, **options)
                loop.call_soon_threadsafe(gate_passed.set)
                if not opt_out_done.wait(2):
                    raise TimeoutError("opt out did not commit before claim")
                return quota

            leave = message("leave", GRAY_KEYWORD)
            with patch.object(store, "get_reader_reply_quota", side_effect=pause_after_gate):
                task = asyncio.create_task(pipeline.deliver_reply(**kwargs, content=ANSWER, outbox_run_id=run_id))
                try:
                    await asyncio.wait_for(gate_passed.wait(), 2)
                    result = pipeline.ingest_sync(leave)
                    self.assertIs(result.allowlist_enrolled, False)
                finally:
                    opt_out_done.set()
                    reply_id = await asyncio.wait_for(task, 2)

            await pipeline.process_ingest_side_effects(result, leave)
            rows = store.list_outbound_replies()
            draft = next(row for row in rows if row["content"] == ANSWER)
            self.assertEqual((draft["reply_id"], draft["status"], draft["delivery_mode"]), (reply_id, "shadow", "shadow"))
            self.assertEqual((rows[0]["trigger_kind"], rows[0]["status"]), ("gray_enroll", "sent"))
            send.assert_called_once_with(READER, GRAY_ENROLL_REMOVED_REPLY)
