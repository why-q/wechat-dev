"""Recovery for triage replies committed before a process exit."""

from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from support_backend import PresetCatalog, SupportPipeline, SupportResponder, SupportStore
from support_backend.filters import classify_message
from support_backend.responder import TriagePlan


class TriageOutboxTests(unittest.IsolatedAsyncioTestCase):
    async def test_auto_reply_respects_last_slot_and_expiry(self):
        now = 1_800_000_000.0
        with TemporaryDirectory() as folder, closing(SupportStore(Path(folder) / "support.sqlite", clock=lambda: now)) as store:
            sent = []
            def send(reader, text):
                sent.append(text)
                return {"ok": True}

            pipeline = SupportPipeline(store, auto_reply_enabled=True, send_text_fn=send)
            for number in range(2):
                event = store.ingest_event({
                    "to_user": "library", "from_user": "reader", "msg_type": "text",
                    "msg_id": str(number), "content": "图书馆几点开门？",
                }, classify_message("text", "图书馆几点开门？"))
                if number:
                    now += 48 * 3600
                for index in range(1 if number else 6):
                    await pipeline.deliver_reply(
                        account_id="library", reader_id="reader", trigger_kind="tier2_short",
                        trigger_ref_id=event.batch.batch_id, content=str(index),
                    )
                self.assertEqual(sent, ["0", "1", "2", "3", "4"])
                self.assertEqual(store.list_outbound_replies()[0]["status"], "shadow")
                now += 1

    async def test_ignore_between_commit_and_claim_cancels_delivery(self):
        for restarting in (False, True):
            with self.subTest(restarting=restarting), TemporaryDirectory() as folder, closing(
                SupportStore(Path(folder) / "support.sqlite", merge_enabled=True)
            ) as store:
                message = "图书馆几点开门？"
                event = store.ingest_event({
                    "to_user": "library", "from_user": "reader", "msg_type": "text",
                    "msg_id": "opening", "content": message,
                }, classify_message("text", message))
                batch = store.flush_batch(event.batch.batch_id).batch
                run_id = store.record_triage_run(
                    batch_id=batch.batch_id, account_id=batch.account_id, reader_id=batch.reader_id,
                    generation=batch.generation, clarified_already=False, stage_path="tier2_short",
                    reply_preview="八点开门。", outbound=("tier2_short", batch.batch_id, event.seq),
                )
                self.assertIsNotNone(store.ignore_inbox_event(event.seq))
                send = Mock(return_value={"ok": True})
                pipeline = SupportPipeline(store, auto_reply_enabled=True, send_text_fn=send)
                if restarting:
                    try:
                        await pipeline.start()
                        await pipeline.wait_for_idle()
                    finally:
                        await pipeline.stop()
                else:
                    await pipeline.deliver_reply(
                        account_id=batch.account_id, reader_id=batch.reader_id, trigger_kind="tier2_short",
                        trigger_ref_id=batch.batch_id, content="八点开门。", outbox_run_id=run_id,
                    )
                send.assert_not_called()
                self.assertEqual(store.list_outbound_replies()[0]["status"], "cancelled")

    async def test_old_pending_reply_reserves_current_window_on_claim_and_recovery(self):
        now = 1_800_000_000.0
        with TemporaryDirectory() as folder, closing(SupportStore(
            Path(folder) / "support.sqlite", merge_enabled=True, clock=lambda: now,
        )) as store:
            message = "图书馆几点开门？"
            event = {
                "to_user": "library", "from_user": "reader", "msg_type": "text",
                "msg_id": "opening", "content": message,
            }
            category = classify_message("text", message)
            inbound = store.ingest_event(event, category)
            batch = store.flush_batch(inbound.batch.batch_id).batch
            run_id = store.record_triage_run(
                batch_id=batch.batch_id, account_id=batch.account_id, reader_id=batch.reader_id,
                generation=batch.generation, clarified_already=False, stage_path="tier2_short",
                reply_preview="八点开门。", outbound=("tier2_short", batch.batch_id, inbound.seq),
            )

            now += 60
            store.ingest_event({**event, "msg_id": "new-window"}, category)
            self.assertEqual(store.get_reader_reply_quota("library", "reader")["remaining_quota"], 5)
            self.assertGreater(store.claim_triage_reply(
                run_id, store.maintenance_epoch, recovering=True, shadow=False,
            ), 0)
            self.assertEqual(store.get_reader_reply_quota("library", "reader")["remaining_quota"], 4)

            store.recover_pending_outbound_replies()
            quota = store.get_reader_reply_quota("library", "reader")
            self.assertEqual(quota["remaining_quota"], 4)
            self.assertEqual(quota["sent_in_window"], 0)

    async def test_immediate_reprocesses_until_send_claim(self):
        for phase in ("flushed", "pending", "sending", "answered", "answered_while_processing"):
            with self.subTest(phase=phase), TemporaryDirectory() as folder, closing(SupportStore(
                Path(folder) / "support.sqlite", merge_enabled=False, max_preempts=None,
            )) as store:
                def ingest(msg_id, text):
                    return store.ingest_event({
                        "to_user": "library", "from_user": "reader", "msg_type": "text",
                        "msg_id": msg_id, "content": text,
                    }, classify_message("text", text))

                def flush(event):
                    batch = event.batch
                    return store.commit_batch_generation(
                        batch.batch_id, batch.generation, route_stage="ready_for_triage",
                    )[0]

                def commit(outcome, plan):
                    return store.commit_triage_plan(
                        outcome=outcome, plan=plan, expected_maintenance_epoch=store.maintenance_epoch,
                        stage_path=plan.stage_path, reply_preview=plan.reply_text,
                        closed_reopen_window_seconds=0, persist_outbound=True, shadow_reasons={},
                    )

                first = ingest("first", "图书馆什么时候开门")
                old = None if phase == "answered_while_processing" else flush(first)
                prompt = "请问您想查哪个校区？"
                old_plan = TriagePlan(
                    stage_path="decision_clarify", clarified_already=False,
                    combined_question=first.batch.merged_text, reply_text=prompt,
                    trigger_kind="clarify",
                )
                old_run = commit(old, old_plan) if phase in ("pending", "sending", "answered") else None
                if phase == "sending":
                    self.assertGreater(store.claim_triage_reply(
                        old_run["run_id"], store.maintenance_epoch, recovering=False, shadow=False,
                    ), 0)
                elif phase in ("answered", "answered_while_processing"):
                    greeting = ingest("greeting", "你好")
                    store.record_outbound_reply(
                        account_id="library", reader_id="reader", trigger_kind="staff_dashboard_reply",
                        trigger_ref_id=greeting.seq, outbox_event_seq=greeting.seq, outbox_reader_event_seq=greeting.seq,
                        content="图书馆八点开门。", delivery_mode="direct_https", status="sent",
                    )

                newest = ingest("next", "是东海岸校区")
                prepared = store.prepare_immediate_generation(newest.batch.batch_id, newest.batch.generation)
                history = store.get_effective_message_history(
                    "library", "reader", batch_id=newest.batch.batch_id,
                    source_seq=newest.seq, received_at_epoch=newest.received_at_epoch,
                )
                self.assertNotIn(prompt, [turn["content"] for turn in history])
                if phase in ("sending", "answered", "answered_while_processing"):
                    self.assertNotEqual(newest.batch.batch_id, first.batch.batch_id)
                    self.assertEqual(prepared.event_seqs, (newest.seq,))
                    if phase == "sending":
                        self.assertEqual(store.list_outbound_replies()[0]["status"], "sending")
                    elif phase == "answered":
                        self.assertEqual(store.claim_triage_reply(
                            old_run["run_id"], store.maintenance_epoch, recovering=False, shadow=False,
                        ), 0)
                    else:
                        self.assertEqual(newest.preempted_batch_id, first.batch.batch_id)
                        self.assertIsNone(flush(first))
                    continue

                self.assertEqual(prepared.event_seqs, (first.seq, newest.seq))
                self.assertEqual(prepared.batch.merged_text, "图书馆什么时候开门\n是东海岸校区")
                self.assertIsNone(commit(old, old_plan))
                self.assertNotIn("decision_clarify", store.overview_metrics()["triage_stages"])
                if old_run is not None:
                    self.assertEqual(store.claim_triage_reply(
                        old_run["run_id"], store.maintenance_epoch, recovering=False, shadow=False,
                    ), 0)
                    self.assertEqual(store.list_outbound_replies()[0]["status"], "cancelled")
                    self.assertEqual(store.get_triage_run(old_run["run_id"])["reader_text"], "图书馆什么时候开门")

                current = flush(newest)
                self.assertEqual(store.recover_uncommitted_flushed_batches()[0].event_seqs, (first.seq, newest.seq))
                answer = "东海岸校区八点开门。"
                current_run = commit(current, TriagePlan(
                    stage_path="tier2_short", clarified_already=False,
                    combined_question=current.batch.merged_text, reply_text=answer, trigger_kind="tier2_short",
                ))
                send = Mock(return_value={"ok": True})
                pipeline = SupportPipeline(store, auto_reply_enabled=True, auto_reply_allowlist=("reader",), send_text_fn=send)
                await pipeline.deliver_reply(
                    account_id="library", reader_id="reader", trigger_kind="tier2_short",
                    trigger_ref_id=current.batch.batch_id, content=answer, outbox_run_id=current_run["run_id"],
                )
                send.assert_called_once_with("reader", answer)

    def test_remediation_cannot_change_new_members_of_preempted_batch(self):
        for action, field in (("convert_triage_run_to_feedback", "feedback_id"),
                              ("escalate_triage_run_to_staff_case", "staff_case_id")):
            with self.subTest(action=action), SupportStore(Path(":memory:"), merge_enabled=False, max_preempts=None) as store:
                def incoming(key, text):
                    return store.ingest_event({
                        "to_user": "library", "from_user": "reader", "msg_type": "text",
                        "msg_id": key, "content": text,
                    }, classify_message("text", text))

                def record(event):
                    batch = event.batch
                    store.commit_batch_generation(batch.batch_id, batch.generation, route_stage="ready_for_triage")
                    return store.record_triage_run(
                        batch_id=batch.batch_id, account_id="library", reader_id="reader", generation=batch.generation,
                        clarified_already=False, stage_path="tier2_short", reply_preview="请看数据库导航。",
                        outbound=("tier2_short", batch.batch_id, event.seq),
                    )

                first = incoming("first", "知网怎么访问？")
                old_run = record(first)
                latest = incoming("next", "在校外也可以吗？")
                self.assertEqual(first.batch.batch_id, latest.batch.batch_id)
                remediate = getattr(store, action)
                self.assertIsNone(remediate(old_run))
                current_run = record(latest)
                self.assertIsNone(remediate(old_run))
                self.assertIsNone(store.get_triage_run(old_run)["audit_feedback"])
                self.assertIsNone(store._conn.execute(
                    "SELECT 1 FROM inbound_events WHERE feedback_id IS NOT NULL OR staff_case_id IS NOT NULL"
                ).fetchone())
                result = remediate(current_run)
                expected = result["case_id" if field == "staff_case_id" else field]
                linked = store._conn.execute(f"SELECT seq FROM inbound_events WHERE {field} = ? ORDER BY seq", (expected,))
                self.assertEqual([r[0] for r in linked], [first.seq, latest.seq])

    async def test_restart_sends_committed_reply_once(self):
        reader = "reader"
        question = "请问图书馆几点开门？"
        answer = "图书馆早上八点开门。"
        payload = {
            "to_user": "library", "from_user": reader, "msg_type": "text",
            "msg_id": "opening-hours", "content": question,
        }
        plan = TriagePlan(
            stage_path="tier2_short", clarified_already=False, combined_question=question,
            reply_text=answer,
        )

        with TemporaryDirectory() as folder:
            path = Path(folder) / "support.sqlite"
            sent = []

            def send_text(reader_id, text):
                sent.append((reader_id, text))
                return {"ok": True}

            with closing(SupportStore(path, merge_enabled=True)) as before:
                inbound = before.ingest_event(payload, classify_message("text", question))
                outcome = before.flush_batch(inbound.batch.batch_id)
                responder = SupportResponder(store=before, preset_catalog=PresetCatalog([]))
                sent_body = answer + "\n\n" + responder.get_builtin_reply("ai_disclosure")
                pipeline = SupportPipeline(
                    before, send_text_fn=send_text, auto_reply_enabled=True,
                    auto_reply_allowlist=(reader,),
                )
                commit = before.commit_triage_plan

                def exit_after_commit(**kwargs):
                    commit(**kwargs)
                    raise SystemExit

                with patch.object(before, "commit_triage_plan", side_effect=exit_after_commit):
                    with self.assertRaises(SystemExit):
                        await responder.apply_committed_plan(
                            outcome, plan, deliver_reply_fn=pipeline.deliver_reply,
                        )

                [run] = before.list_triage_runs()
                self.assertEqual(run["reply_preview"], sent_body)
                _, pending = before.recover_pending_outbound_replies()
                self.assertEqual(
                    [(row["outbox_run_id"], row["outbox_event_seq"], row["content"]) for row in pending],
                    [(run["run_id"], inbound.seq, sent_body)],
                )
                self.assertEqual(sent, [])

            for _ in range(2):
                with closing(SupportStore(path, merge_enabled=True)) as after:
                    recovered = SupportPipeline(
                        after, send_text_fn=send_text, auto_reply_enabled=True,
                        auto_reply_allowlist=(reader,),
                    )
                    responder = SupportResponder(store=after, preset_catalog=PresetCatalog([]))
                    recovered.commit_handler = lambda out, route: responder.apply_committed_plan(
                        out, route, deliver_reply_fn=recovered.deliver_reply,
                    )
                    try:
                        self.assertEqual(await recovered.start(), [])
                        await recovered.wait_for_idle()
                    finally:
                        await recovered.stop()

                    self.assertEqual(sent, [(reader, sent_body)])
                    self.assertEqual(
                        [(row["status"], row["trigger_ref_id"]) for row in after.list_outbound_replies()],
                        [("sent", outcome.batch.batch_id)],
                    )
                    self.assertEqual(after.list_triage_runs(), [run])

    async def test_shadow_reply_keeps_shadow_behavior_without_outbox_intent(self):
        reader = "reader"
        question = "请问图书馆几点开门？"
        answer = "图书馆早上八点开门。"
        with TemporaryDirectory() as folder:
            path = Path(folder) / "support.sqlite"
            sent = []

            def send_text(reader_id, text):
                sent.append((reader_id, text))
                return {"ok": True}

            with closing(SupportStore(path, merge_enabled=True)) as store:
                inbound = store.ingest_event(
                    {
                        "to_user": "library", "from_user": reader, "msg_type": "text",
                        "msg_id": "shadow-opening-hours", "content": question,
                    },
                    classify_message("text", question),
                )
                outcome = store.flush_batch(inbound.batch.batch_id)
                responder = SupportResponder(store=store, preset_catalog=PresetCatalog([]))
                pipeline = SupportPipeline(
                    store, send_text_fn=send_text, auto_reply_enabled=True,
                    auto_reply_allowlist=("another-reader",),
                )
                await responder.apply_committed_plan(
                    outcome,
                    TriagePlan(
                        stage_path="exact_alias", clarified_already=False,
                        combined_question=question, reply_text=answer,
                        trigger_kind="preset_exact",
                    ),
                    deliver_reply_fn=pipeline.deliver_reply,
                )

                self.assertEqual(sent, [])
                self.assertEqual(store.recover_pending_outbound_replies()[1], [])
                [reply] = store.list_outbound_replies()
                self.assertEqual((reply["status"], reply["delivery_mode"], reply["content"]), (
                    "shadow", "shadow", answer,
                ))

    async def test_empty_reply_creates_no_outbox_or_delivery(self):
        question = "请问图书馆几点开门？"
        sent = []

        def send_text(reader_id, text):
            sent.append((reader_id, text))
            return {"ok": True}

        with TemporaryDirectory() as folder:
            with closing(SupportStore(Path(folder) / "support.sqlite", merge_enabled=True)) as store:
                inbound = store.ingest_event(
                    {
                        "to_user": "library", "from_user": "reader", "msg_type": "text",
                        "msg_id": "empty-opening-hours", "content": question,
                    },
                    classify_message("text", question),
                )
                outcome = store.flush_batch(inbound.batch.batch_id)
                responder = SupportResponder(store=store, preset_catalog=PresetCatalog([]))
                pipeline = SupportPipeline(store, send_text_fn=send_text, auto_reply_enabled=True)
                await responder.apply_committed_plan(
                    outcome,
                    TriagePlan(stage_path="tier2_error_fallback", clarified_already=False,
                               combined_question=question),
                    deliver_reply_fn=pipeline.deliver_reply,
                )

                self.assertEqual(sent, [])
                self.assertEqual(store.recover_pending_outbound_replies()[1], [])
                self.assertEqual(store.list_outbound_replies(), [])
