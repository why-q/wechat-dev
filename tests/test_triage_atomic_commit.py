"""Business state and outbound drafts survive triage commit as one unit."""

import asyncio
from contextlib import closing, contextmanager
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import patch

from support_backend import PresetCatalog, SupportPipeline, SupportResponder, SupportStore
from support_backend.filters import classify_message
from support_backend.responder import TriagePlan


class TriageAtomicCommitTests(unittest.IsolatedAsyncioTestCase):
    def new_store(self, *, merge_enabled=False):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        store = SupportStore(
            Path(directory.name) / "support.sqlite", merge_enabled=merge_enabled,
            defer_case_routing_to_triage=True,
        )
        self.addCleanup(store.close)
        return store

    @staticmethod
    def ingest(store, key, text="预约系统提示账号异常"):
        return store.ingest_event(
            {"to_user": "library", "from_user": "reader", "msg_type": "text", "msg_id": key, "content": text},
            classify_message("text", text),
        )

    def flushed(self, store, key):
        inbound = self.ingest(store, key)
        batch = inbound.batch
        if batch.status == "processing":
            outcome, _ = store.commit_batch_generation(batch.batch_id, batch.generation, route_stage="ready_for_triage")
        else:
            outcome = store.flush_batch(batch.batch_id)
        self.assertIsNotNone(outcome)
        return outcome

    @staticmethod
    def fallback(outcome):
        return TriagePlan(
            stage_path="decision_staff", clarified_already=False, combined_question=outcome.batch.merged_text,
            create_staff_todo=True, allow_closed_case_reopen=False,
            reply_text="已登记馆员跟进", trigger_kind="fallback_staff",
        )

    @staticmethod
    def feedback(outcome):
        return TriagePlan(
            stage_path="decision_feedback", clarified_already=False, combined_question=outcome.batch.merged_text,
            record_feedback=True, reply_text="已登记您的反馈", trigger_kind="feedback",
        )

    @staticmethod
    def responder(store):
        return SupportResponder(store=store, preset_catalog=PresetCatalog([]))

    @staticmethod
    def followup_to(outcome, case_id):
        return TriagePlan(
            stage_path="decision_case_followup", clarified_already=False, combined_question=outcome.batch.merged_text,
            target_staff_case_id=case_id, append_to_staff_case=True, trigger_kind="staff_case_reopened",
        )

    def triage_pipeline(self, store, triage):
        responder = self.responder(store)
        pipeline = SupportPipeline(store, triage_fn=triage)
        pipeline.commit_handler = lambda outcome, plan: responder.apply_committed_plan(
            outcome, plan, deliver_reply_fn=pipeline.deliver_reply,
        )
        return pipeline

    @contextmanager
    def pause_before_write(self, store, previous_method):
        loop = asyncio.get_running_loop()
        entered = asyncio.Event()
        release = threading.Event()
        if hasattr(store, "commit_triage_plan"):
            previous_method = "commit_triage_plan"

        def pause(write):
            def gated(*args, **kwargs):
                loop.call_soon_threadsafe(entered.set)
                if not release.wait(2):
                    raise TimeoutError("test did not release the triage write")
                return write(*args, **kwargs)
            return gated

        with patch.object(store, previous_method, side_effect=pause(getattr(store, previous_method))), patch.object(
            store, "record_triage_run", side_effect=pause(store.record_triage_run),
        ):
            try:
                yield entered, release
            finally:
                release.set()

    async def test_preempted_answer_leaves_only_the_sent_clarification_in_history(self):
        store = self.new_store()
        store.max_preempts = None
        question = self.ingest(store, "loan", "请问怎么借书？")
        original = question.batch
        store.commit_batch_generation(original.batch_id, original.generation, route_stage="ready_for_triage")
        prompt = "请问您想在哪个校区借书？"
        store.record_triage_run(
            batch_id=original.batch_id, account_id="library", reader_id="reader", generation=original.generation,
            clarified_already=False, stage_path="decision_clarify", reply_preview=prompt,
        )
        store.record_outbound_reply(
            account_id="library", reader_id="reader", trigger_kind="clarify", trigger_ref_id=original.batch_id,
            content=prompt, delivery_mode="direct_https", status="sent",
        )
        response = self.ingest(store, "campus", "东海岸校区")
        batch = response.batch
        outcome, _ = store.commit_batch_generation(batch.batch_id, batch.generation, route_stage="ready_for_triage")
        plan = TriagePlan(stage_path="tier2_short", clarified_already=True,
                          combined_question=outcome.batch.merged_text, reply_text="请带校园卡", trigger_kind="tier2_short")
        committed = store.commit_triage_plan(
            outcome=outcome, plan=plan, expected_maintenance_epoch=store.maintenance_epoch,
            stage_path=plan.stage_path, reply_preview=plan.reply_text,
            closed_reopen_window_seconds=3600, persist_outbound=True, shadow_reasons={},
        )
        self.assertEqual(committed["outbound_status"], "pending")
        followup = self.ingest(store, "followup", "校友也可以吗")
        history = store.get_effective_message_history(
            "library", "reader", batch_id=followup.batch.batch_id,
            source_seq=followup.seq, received_at_epoch=followup.received_at_epoch,
        )
        self.assertEqual(
            [(turn["content"], turn.get("kind")) for turn in history if turn["role"] == "assistant"],
            [(prompt, "clarify")],
        )
        self.assertEqual(store.list_outbound_replies()[0]["status"], "cancelled")

    async def test_reply_insert_failure_rolls_back_case_and_audit(self):
        for mode in ("pending", "shadow"):
            with self.subTest(mode=mode):
                store = self.new_store()
                outcome = self.flushed(store, "fault")
                responder = self.responder(store)
                sent = []
                pipeline = SupportPipeline(
                    store, send_text_fn=lambda reader, text: sent.append((reader, text)) or {"ok": True},
                    auto_reply_enabled=mode == "pending",
                )
                with closing(sqlite3.connect(store.db_path)) as conn:
                    conn.execute(f"""CREATE TRIGGER interrupt_reply BEFORE INSERT ON outbound_replies
                        WHEN NEW.status = '{mode}'
                        BEGIN SELECT RAISE(ABORT, 'interrupted reply'); END""")
                    conn.commit()
                with self.assertRaisesRegex(sqlite3.IntegrityError, "interrupted reply"):
                    await responder.apply_committed_plan(outcome, self.fallback(outcome), deliver_reply_fn=pipeline.deliver_reply)

                self.assertEqual(store.list_staff_cases(), [])
                self.assertEqual(store.list_triage_runs(), [])
                self.assertEqual(store.list_outbound_replies(), [])
                self.assertIsNone(store.get_batch(outcome.batch.batch_id).staff_case_id)
                self.assertEqual(sent, [])

                with closing(sqlite3.connect(store.db_path)) as conn:
                    conn.execute("DROP TRIGGER interrupt_reply")
                    conn.commit()
                await responder.apply_committed_plan(outcome, self.fallback(outcome), deliver_reply_fn=pipeline.deliver_reply)
                [case] = store.list_staff_cases()
                [run] = store.list_triage_runs()
                [reply] = store.list_outbound_replies()
                self.assertEqual(run["staff_case_id"], case["case_id"])
                self.assertEqual(reply["trigger_ref_id"], case["case_id"])
                self.assertEqual(reply["status"], "sent" if mode == "pending" else "shadow")
                self.assertEqual(sent, [("reader", "已登记馆员跟进")] if mode == "pending" else [])

    async def test_repeated_commit_does_not_duplicate_audit_or_outbound(self):
        store = self.new_store()
        outcome = self.flushed(store, "repeat")
        responder = self.responder(store)
        sent = []
        pipeline = SupportPipeline(
            store, send_text_fn=lambda reader, text: sent.append((reader, text)) or {"ok": True},
            auto_reply_enabled=True, auto_reply_allowlist=("reader",),
        )
        plan = TriagePlan(
            stage_path="exact_alias", clarified_already=False,
            combined_question=outcome.batch.merged_text, reply_text="已确认开放时间", trigger_kind="preset_exact",
        )
        await responder.apply_committed_plan(outcome, plan, deliver_reply_fn=pipeline.deliver_reply)
        await responder.apply_committed_plan(outcome, plan, deliver_reply_fn=pipeline.deliver_reply)
        self.assertEqual(len(store.list_triage_runs()), 1)
        self.assertEqual(len(store.list_outbound_replies()), 1)
        self.assertEqual(sent, [("reader", "已确认开放时间")])

    async def test_ignored_target_retriages_live_followup_without_send_lock(self):
        for merge_enabled in (False, True):
            with self.subTest(merge_enabled=merge_enabled):
                store = self.new_store(merge_enabled=merge_enabled)
                original = self.flushed(store, "original")
                target = store.create_staff_case(
                    account_id="library", reader_id="reader", summary="预约系统异常",
                    source_batch_id=original.batch.batch_id, source_event_seq=original.event_seqs[-1],
                )
                followup = self.ingest(store, "live-followup", "重新登录后还是无法预约")
                if merge_enabled:
                    store.flush_batch(followup.batch.batch_id)
                attempts = []

                async def can_send():
                    async with pipeline.staff_reply_context("library", "reader") as epoch:
                        return epoch is not None

                async def triage(outcome):
                    attempts.append(outcome.event_seqs)
                    if len(attempts) == 1:
                        plan = self.followup_to(outcome, target.case_id)
                        store.ignore_staff_case(target.case_id)
                        return plan
                    if await asyncio.wait_for(can_send(), 1):
                        return self.fallback(outcome)

                pipeline = self.triage_pipeline(store, triage)
                try:
                    await pipeline.start()
                    await pipeline.wait_for_idle(timeout=2)
                finally:
                    await pipeline.stop()
                self.assertEqual(attempts, [(followup.seq,), (followup.seq,)])
                [run] = store.list_triage_runs()
                self.assertEqual(run["batch_id"], followup.batch.batch_id)
                self.assertNotEqual(run["staff_case_id"], target.case_id)
                [reply] = store.list_outbound_replies()
                self.assertEqual(reply["content"], "已登记馆员跟进")
                self.assertEqual(reply["trigger_ref_id"], run["staff_case_id"])
                self.assertEqual(store.get_staff_case_target(target.case_id)["status"], "ignored")
                events = {event["seq"]: event for event in store.list_events()}
                self.assertEqual(events[original.event_seqs[-1]]["staff_case_id"], target.case_id)
                self.assertEqual(events[followup.seq]["staff_case_id"], run["staff_case_id"])

    async def test_ignored_target_does_not_retriage_ignored_or_expired_followup(self):
        for discard in ("ignore", "expire"):
            with self.subTest(discard=discard):
                store = self.new_store()
                target = store.create_staff_case(account_id="library", reader_id="reader", summary="原工单")
                self.flushed(store, "discarded-followup")
                attempts = []

                async def triage(outcome):
                    attempts.append(outcome.event_seqs)
                    plan = self.followup_to(outcome, target.case_id)
                    store.ignore_staff_case(target.case_id)
                    if discard == "ignore":
                        store.ignore_inbox_event(outcome.event_seqs[-1])
                    return plan

                commit = store.commit_triage_plan

                def commit_then_expire(**kwargs):
                    try:
                        return commit(**kwargs)
                    finally:
                        if discard == "expire" and kwargs["plan"].target_staff_case_id == target.case_id:
                            with closing(sqlite3.connect(store.db_path)) as conn:
                                conn.execute("UPDATE inbound_events SET expires_at_epoch = ? WHERE seq = ?",
                                             (store.now(), attempts[0][-1]))
                                conn.commit()

                pipeline = self.triage_pipeline(store, triage)
                with patch.object(store, "commit_triage_plan", side_effect=commit_then_expire):
                    try:
                        await pipeline.start()
                        await pipeline.wait_for_idle(timeout=2)
                    finally:
                        await pipeline.stop()
                self.assertEqual(len(attempts), 1)
                self.assertEqual(store.list_triage_runs(), [])
                self.assertEqual(store.list_outbound_replies(), [])
                self.assertEqual([(case["case_id"], case["status"]) for case in store.list_staff_cases()],
                                 [(target.case_id, "ignored")])

    async def test_second_ignored_target_uses_atomic_fallback(self):
        store = self.new_store()
        targets = [store.create_staff_case(account_id="library", reader_id="reader", summary=summary)
                   for summary in ("原工单", "另一工单")]
        followup = self.flushed(store, "two-conflicts")
        attempts = []

        async def triage(outcome):
            attempts.append(outcome.event_seqs)
            target = targets[len(attempts) - 1]
            plan = self.followup_to(outcome, target.case_id)
            store.ignore_staff_case(target.case_id)
            return plan

        pipeline = self.triage_pipeline(store, triage)
        try:
            await pipeline.start()
            await pipeline.wait_for_idle(timeout=2)
        finally:
            await pipeline.stop()
        self.assertEqual(attempts, [followup.event_seqs, followup.event_seqs])
        [run] = store.list_triage_runs()
        self.assertEqual(run["stage_path"], "tier2_error_fallback")
        [reply] = store.list_outbound_replies()
        self.assertEqual(reply["trigger_ref_id"], run["staff_case_id"])
        self.assertEqual(store.get_batch(followup.batch.batch_id).staff_case_id, run["staff_case_id"])

    async def test_stop_during_target_retry_leaves_followup_for_startup_recovery(self):
        store = self.new_store()
        target = store.create_staff_case(account_id="library", reader_id="reader", summary="原工单")
        followup = self.flushed(store, "retry-after-restart")
        retry_started = asyncio.Event()
        attempts = []

        async def triage(outcome):
            attempts.append(outcome.event_seqs)
            if len(attempts) == 1:
                plan = self.followup_to(outcome, target.case_id)
                store.ignore_staff_case(target.case_id)
                return plan
            if len(attempts) == 2:
                retry_started.set()
                await asyncio.Event().wait()
            return self.fallback(outcome)

        pipeline = self.triage_pipeline(store, triage)
        try:
            await pipeline.start(wait_for_recovery=False)
            await asyncio.wait_for(retry_started.wait(), 2)
            await pipeline.stop(drain_timeout_seconds=0)
            self.assertEqual(store.list_triage_runs(), [])
            self.assertEqual(store.list_outbound_replies(), [])
            await pipeline.start()
            await pipeline.wait_for_idle(timeout=2)
        finally:
            await pipeline.stop(drain_timeout_seconds=0)
        self.assertEqual(attempts, [followup.event_seqs] * 3)
        [run] = store.list_triage_runs()
        self.assertEqual(run["batch_id"], followup.batch.batch_id)
        [reply] = store.list_outbound_replies()
        self.assertEqual(reply["trigger_ref_id"], run["staff_case_id"])

    async def test_old_immediate_feedback_cannot_write_after_clear(self):
        store = self.new_store()
        outcome = self.flushed(store, "clear")
        responder = self.responder(store)
        pipeline = SupportPipeline(store)
        with self.pause_before_write(store, "create_feedback_record") as (entered, release):
            task = asyncio.create_task(responder.apply_committed_plan(
                outcome, self.feedback(outcome), deliver_reply_fn=pipeline.deliver_reply,
            ))
            await asyncio.wait_for(entered.wait(), 2)
            store.clear_operational_history()
            release.set()
            with self.subTest("worker result"):
                await task
        self.assertEqual(store.list_feedbacks(), [])
        self.assertEqual(store.list_triage_runs(), [])
        self.assertEqual(store.list_outbound_replies(), [])

        fresh = self.flushed(store, "fresh")
        await responder.apply_committed_plan(fresh, self.feedback(fresh), deliver_reply_fn=pipeline.deliver_reply)
        [feedback] = store.list_feedbacks()
        self.assertEqual(feedback["event_seq"], fresh.event_seqs[-1])
        self.assertEqual(store.list_outbound_replies()[0]["trigger_ref_id"], feedback["feedback_id"])

    async def test_old_immediate_ticket_cannot_write_into_restored_batch_with_same_ids(self):
        store = self.new_store()
        outcome = self.flushed(store, "restore")
        responder = self.responder(store)
        pipeline = SupportPipeline(store)
        backup = store.db_path.with_name("backup.sqlite")
        store.export_sqlite_backup(backup)
        with self.pause_before_write(store, "create_staff_case") as (entered, release):
            task = asyncio.create_task(responder.apply_committed_plan(
                outcome, self.fallback(outcome), deliver_reply_fn=pipeline.deliver_reply,
            ))
            await asyncio.wait_for(entered.wait(), 2)
            store.restore_from_sqlite(backup)
            restored = store.get_batch(outcome.batch.batch_id)
            self.assertEqual(restored.generation, outcome.batch.generation)
            self.assertEqual([event["seq"] for event in store.list_events()], list(outcome.event_seqs))
            release.set()
            await task
        self.assertEqual(store.list_staff_cases(), [])
        self.assertIsNone(store.get_batch(outcome.batch.batch_id).staff_case_id)
        self.assertEqual(store.list_triage_runs(), [])
        self.assertEqual(store.list_outbound_replies(), [])

        # A delayed call that only starts after restore still holds the old batch snapshot.
        await responder.apply_committed_plan(outcome, self.fallback(outcome), deliver_reply_fn=pipeline.deliver_reply)
        self.assertEqual(store.list_staff_cases(), [])
        self.assertEqual(store.list_triage_runs(), [])

    async def test_explicit_handoff_wins_before_case_write(self):
        store = self.new_store()
        outcome = self.flushed(store, "handoff")
        responder = self.responder(store)
        pipeline = SupportPipeline(store)
        with self.pause_before_write(store, "create_staff_case") as (entered, release):
            task = asyncio.create_task(responder.apply_committed_plan(
                outcome, self.fallback(outcome), deliver_reply_fn=pipeline.deliver_reply,
            ))
            await asyncio.wait_for(entered.wait(), 2)
            handoff = self.ingest(store, "human", "人工")
            release.set()
            await task
        cases = store.list_staff_cases()
        self.assertEqual(len(cases), 1)
        case = cases[0]
        self.assertEqual(case["case_id"], handoff.staff_case_id)
        self.assertEqual(store.get_batch(outcome.batch.batch_id).staff_case_id, handoff.staff_case_id)
        timeline = store.get_staff_case_with_messages(handoff.staff_case_id)["messages"]
        self.assertEqual([entry["content"] for entry in timeline], [outcome.batch.merged_text, "人工"])
        self.assertEqual(store.list_triage_runs(), [])
        self.assertEqual(store.list_outbound_replies(), [])
