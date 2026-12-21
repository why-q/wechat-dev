import asyncio
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import Mock, patch

from support_backend import PresetCatalog, SupportPipeline, SupportResponder, SupportStore
from support_backend.filters import FEEDBACK_RECEIVED_REPLY, GRAY_ENROLL_ADDED_REPLY, GRAY_ENROLL_REMOVED_REPLY
from support_backend.responder import TriagePlan
from support_backend.templates import SYSTEM_TEMPLATE_MAP


ACCOUNT = "library"
READER = "reader"
OTHER_READER = "other-reader"
QUESTION = "请问图书馆几点开门？"
ANSWER = "图书馆早上八点开门。"
STAFF_ANSWER = "馆员确认今天早上八点开门。"
GRAY_KEYWORD = "test-gray-switch"
AI_FOOTER = "\n\n" + SYSTEM_TEMPLATE_MAP["ai_disclosure"].default_body


def message(msg_id, text=QUESTION, *, reader=READER):
    return {"to_user": ACCOUNT, "from_user": reader, "msg_type": "text", "msg_id": msg_id, "content": text}


def pending_answer(store, event, content=ANSWER, *, trigger_kind="preset_exact"):
    batch = store.flush_batch(event.batch.batch_id).batch
    return store.record_triage_run(
        batch_id=batch.batch_id, account_id=batch.account_id, reader_id=batch.reader_id,
        generation=batch.generation, clarified_already=False, stage_path=trigger_kind,
        reply_preview=content, outbound=(trigger_kind, batch.batch_id, event.seq),
    )


async def apply_answer(pipeline, responder, payload, plan):
    event = pipeline.ingest_sync(payload)
    outcome, _ = pipeline.store.commit_batch_generation(
        event.batch.batch_id, event.batch.generation, route_stage="ready_for_triage",
    )
    await responder.apply_committed_plan(outcome, plan, deliver_reply_fn=pipeline.deliver_reply)
    return event


class OutboxGateTests(unittest.IsolatedAsyncioTestCase):
    async def test_templates_level_respects_reply_type_and_audience(self):
        for stage, trigger in (
            ("exact_alias", "preset_exact"),
            ("learned_exact", "preset_learned"),
            ("decision_preset", "preset_decision"),
        ):
            with self.subTest(trigger=trigger):
                plan = TriagePlan(stage, False, QUESTION, reply_text=ANSWER, trigger_kind=trigger)
                await self.check_committed_delivery(plan, "sent", allowlist=(OTHER_READER,))

        for plan in (
            TriagePlan("tier2_short", False, QUESTION, reply_text=ANSWER, trigger_kind="tier2_short"),
            TriagePlan("tier2_long", False, QUESTION, reply_text=ANSWER * 40, trigger_kind="tier2_long"),
            TriagePlan("tier2_fallback", False, QUESTION, reply_text="已转馆员处理。",
                       trigger_kind="fallback_unsupported", create_staff_todo=True),
        ):
            for allowlist, status in (((OTHER_READER,), "shadow"), ((READER,), "sent")):
                with self.subTest(trigger=plan.trigger_kind, allowlist=allowlist):
                    await self.check_committed_delivery(plan, status, allowlist=allowlist)

    async def test_only_sent_clarification_enters_message_history(self):
        prompt = "您想问哪个校区的图书馆？"
        plan = TriagePlan("decision_clarify", False, QUESTION, reply_text=prompt, trigger_kind="clarify")
        for level, allowlist, status in (
            ("", (READER,), "sent"),
            ("templates", (OTHER_READER,), "shadow"),
            ("templates", (READER,), "sent"),
            ("full", (READER,), "shadow"),
        ):
            with self.subTest(level=level, allowlist=allowlist):
                await self.check_committed_delivery(plan, status, level=level, allowlist=allowlist)

    async def test_shadow_level_and_auto_reply_switch_can_block_eligible_answers(self):
        plan = TriagePlan("exact_alias", False, QUESTION, reply_text=ANSWER, trigger_kind="preset_exact")
        for options in (
            {"level": "", "allowlist": (OTHER_READER,)},
            {"level": "full"},
            {"level": "typo"},
            {"enabled": False, "allowlist": (OTHER_READER,)},
        ):
            with self.subTest(**options):
                await self.check_committed_delivery(plan, "shadow", **options)
        rag_plan = TriagePlan("tier2_short", False, QUESTION, reply_text=ANSWER, trigger_kind="tier2_short")
        await self.check_committed_delivery(rag_plan, "shadow", enabled=False)

    async def check_committed_delivery(self, plan, status, *, level="templates", enabled=True, allowlist=(READER,)):
        send = Mock(return_value={"ok": True})
        with TemporaryDirectory() as folder, closing(
            SupportStore(Path(folder) / "support.sqlite", merge_enabled=False)
        ) as store:
            responder = SupportResponder(store=store, preset_catalog=PresetCatalog([]), rag_preset_scan_enabled=False)
            pipeline = SupportPipeline(
                store, auto_reply_enabled=enabled, auto_reply_shadow_level=level,
                auto_reply_allowlist=allowlist, send_text_fn=send,
            )
            event = await apply_answer(pipeline, responder, message("question"), plan)

            row, = store.list_outbound_replies()
            content = plan.reply_text
            if plan.stage_path in {"tier2_short", "tier2_long"}:
                content += AI_FOOTER
            self.assertEqual((row["trigger_kind"], row["status"], row["content"]), (plan.trigger_kind, status, content))
            if status == "sent":
                send.assert_called_once_with(READER, content)
            else:
                send.assert_not_called()
                self.assertEqual(row["delivery_mode"], "shadow")
            if plan.trigger_kind == "clarify":
                followup = pipeline.ingest_sync(message("followup", "我想查东海岸校区。"))
                history = store.get_effective_message_history(
                    ACCOUNT, READER, batch_id=followup.batch.batch_id,
                    source_seq=followup.seq, received_at_epoch=followup.received_at_epoch,
                )
                self.assertEqual(
                    [(turn["content"], turn.get("kind")) for turn in history if turn["role"] == "assistant"],
                    [(content, "clarify")] if status == "sent" else [],
                )
            if plan.create_staff_todo:
                self.assertIsNotNone(store.get_inbox_event_target(event.seq)["staff_case_id"])

    async def test_templates_level_sends_rag_after_dynamic_enrollment(self):
        send = Mock(return_value={"ok": True})
        plan = TriagePlan("tier2_short", False, QUESTION, reply_text=ANSWER, trigger_kind="tier2_short")
        with TemporaryDirectory() as folder, closing(
            SupportStore(Path(folder) / "support.sqlite", merge_enabled=False)
        ) as store:
            responder = SupportResponder(store=store, preset_catalog=PresetCatalog([]), rag_preset_scan_enabled=False)
            pipeline = SupportPipeline(
                store, auto_reply_enabled=True, auto_reply_shadow_level="templates",
                gray_enroll_keyword=GRAY_KEYWORD, send_text_fn=send,
            )
            await apply_answer(pipeline, responder, message("before"), plan)
            send.assert_not_called()

            enroll = message("enroll", GRAY_KEYWORD)
            result = pipeline.ingest_sync(enroll)
            self.assertIs(result.allowlist_enrolled, True)
            await pipeline.process_ingest_side_effects(result, enroll)
            await apply_answer(pipeline, responder, message("after"), plan)

            self.assertEqual([call.args for call in send.call_args_list], [
                (READER, GRAY_ENROLL_ADDED_REPLY), (READER, ANSWER + AI_FOOTER),
            ])
            self.assertCountEqual(
                [(row["trigger_kind"], row["status"]) for row in store.list_outbound_replies()],
                [("tier2_short", "shadow"), ("gray_enroll", "sent"), ("tier2_short", "sent")],
            )

    async def test_restart_applies_templates_level_to_pending_answers(self):
        send = Mock(return_value={"ok": True})
        rag_answer = "节假日的开放时间以公告为准。" + AI_FOOTER
        with TemporaryDirectory() as folder:
            path = Path(folder) / "support.sqlite"
            with closing(SupportStore(path, merge_enabled=True)) as store:
                pipeline = SupportPipeline(store, auto_reply_enabled=True, send_text_fn=send)
                pending_answer(store, pipeline.ingest_sync(message("template", reader=OTHER_READER)))
                for reader in (READER, OTHER_READER):
                    event = pipeline.ingest_sync(message(f"rag-{reader}", "节假日几点开门？", reader=reader))
                    pending_answer(store, event, rag_answer, trigger_kind="tier2_short")
                self.assertCountEqual(
                    [(row["reader_id"], row["trigger_kind"], row["status"]) for row in store.list_outbound_replies()],
                    [
                        (OTHER_READER, "preset_exact", "pending"),
                        (READER, "tier2_short", "pending"),
                        (OTHER_READER, "tier2_short", "pending"),
                    ],
                )
                send.assert_not_called()

            with closing(SupportStore(path, merge_enabled=False)) as store:
                pipeline = SupportPipeline(
                    store, auto_reply_enabled=True, auto_reply_shadow_level="templates",
                    auto_reply_allowlist=(READER,), send_text_fn=send,
                )
                try:
                    await pipeline.start(wait_for_recovery=False)
                    await pipeline.wait_for_idle()
                finally:
                    await pipeline.stop()
                self.assertCountEqual(
                    [(row["reader_id"], row["content"], row["status"], row["delivery_mode"])
                     for row in store.list_outbound_replies()],
                    [
                        (OTHER_READER, ANSWER, "sent", "direct_https"),
                        (READER, rag_answer, "sent", "direct_https"),
                        (OTHER_READER, rag_answer, "shadow", "shadow"),
                    ],
                )
                self.assertCountEqual([call.args for call in send.call_args_list], [
                    (OTHER_READER, ANSWER), (READER, rag_answer),
                ])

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

    async def test_recovery_skips_only_answers_covered_by_the_staff_session_snapshot(self):
        next_answer = "新消息的答案。"
        other_answer = "另一位读者的答案。"
        for displayed, expected_auto in ((1, [ANSWER, next_answer]), (2, [next_answer]), (3, [])):
            with self.subTest(displayed=displayed), TemporaryDirectory() as folder:
                path = Path(folder) / "support.sqlite"
                send = Mock(return_value={"ok": True})
                with closing(SupportStore(path, merge_enabled=True)) as store:
                    pipeline = SupportPipeline(store, auto_reply_enabled=True, send_text_fn=send)
                    first = pipeline.ingest_sync(message("first"))
                    latest = pipeline.ingest_sync(message("latest", "我问的是今天。"))
                    self.assertEqual(first.batch.batch_id, latest.batch.batch_id)
                    pending_answer(store, latest)
                    new = pipeline.ingest_sync(message("new", "周末也一样吗？"))
                    self.assertNotEqual(latest.batch.batch_id, new.batch.batch_id)
                    pending_answer(store, new, next_answer)
                    other = pipeline.ingest_sync(message("other", reader=OTHER_READER))
                    pending_answer(store, other, other_answer)
                    # The reply target stays fixed while the dialog appends reader messages.
                    snapshot = (first, latest, new)[displayed - 1].seq
                    delivery = await pipeline.deliver_staff_multimodal_reply(
                        account_id=ACCOUNT, reader_id=READER, trigger_ref_id=first.seq,
                        text=STAFF_ANSWER, operator_username="librarian", seq=first.seq,
                        reader_event_snapshot=snapshot,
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
                        (READER, STAFF_ANSWER), (OTHER_READER, other_answer),
                        *((READER, answer) for answer in expected_auto),
                    ])
                    self.assertEqual(
                        {row["content"]: row["status"] for row in store.list_outbound_replies()},
                        {ANSWER: "sent" if displayed == 1 else "cancelled", STAFF_ANSWER: "sent",
                         next_answer: "sent" if displayed < 3 else "cancelled", other_answer: "sent"},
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
            kwargs = {"account_id": ACCOUNT, "reader_id": READER, "trigger_kind": "preset_exact"}
            baseline = pipeline.ingest_sync(message("baseline", "请问图书馆晚上几点闭馆？"))
            store.flush_batch(baseline.batch.batch_id)
            baseline_answer = "图书馆晚上十点闭馆。"
            await pipeline.deliver_reply(
                **kwargs, trigger_ref_id=baseline.batch.batch_id, seq=baseline.seq, content=baseline_answer,
            )
            send.assert_called_once_with(READER, baseline_answer)

            inbound = pipeline.ingest_sync(message("question"))
            self.assertNotEqual(inbound.batch.batch_id, baseline.batch.batch_id)
            run_id = pending_id = None
            if use_outbox:
                run_id = pending_answer(store, inbound)
                pending_id = next(row["reply_id"] for row in store.list_outbound_replies() if row["status"] == "pending")

            gate_passed = asyncio.Event()
            opt_out_done = Event()
            loop = asyncio.get_running_loop()
            get_quota = store.get_reader_reply_quota

            def pause_after_gate(*args, **options):
                quota = get_quota(*args, **options)
                self.assertTrue(quota["can_reply"])
                loop.call_soon_threadsafe(gate_passed.set)
                if not opt_out_done.wait(2):
                    raise TimeoutError("opt out did not commit before claim")
                return quota

            leave = message("leave", GRAY_KEYWORD)
            with patch.object(store, "get_reader_reply_quota", side_effect=pause_after_gate):
                task = asyncio.create_task(pipeline.deliver_reply(
                    **kwargs, trigger_ref_id=inbound.batch.batch_id, seq=inbound.seq,
                    content=ANSWER, outbox_run_id=run_id,
                ))
                try:
                    await asyncio.wait_for(gate_passed.wait(), 2)
                    result = pipeline.ingest_sync(leave)
                    self.assertIs(result.allowlist_enrolled, False)
                finally:
                    opt_out_done.set()
                    reply_id = await asyncio.wait_for(task, 2)

            await pipeline.process_ingest_side_effects(result, leave)
            rows = store.list_outbound_replies()
            self.assertCountEqual(
                [(row["trigger_kind"], row["content"], row["status"]) for row in rows],
                [("preset_exact", baseline_answer, "sent"), ("preset_exact", ANSWER, "shadow"),
                 ("gray_enroll", GRAY_ENROLL_REMOVED_REPLY, "sent")],
            )
            draft = next(row for row in rows if row["reply_id"] == reply_id)
            self.assertEqual((draft["trigger_ref_id"], draft["delivery_mode"]), (inbound.batch.batch_id, "shadow"))
            if use_outbox:
                self.assertEqual(reply_id, pending_id)
            self.assertEqual([call.args for call in send.call_args_list], [
                (READER, baseline_answer), (READER, GRAY_ENROLL_REMOVED_REPLY),
            ])
