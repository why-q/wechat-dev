from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from support_backend import (
    PresetCatalog,
    SupportPipeline,
    SupportResponder,
    SupportStore,
    classify_message,
)

if __package__:
    from tests._support_backend_fixtures import (
        FakeClock,
        _AsyncPipelineAndHttpTestsSupport,
    )
else:
    from _support_backend_fixtures import (
        FakeClock,
        _AsyncPipelineAndHttpTestsSupport,
    )

class AsyncPipelineAndHttpTestsBatchHandoffAndRecovery(_AsyncPipelineAndHttpTestsSupport):
    def test_preflushed_snapshot_skips_triage_after_explicit_handoff(self):
        clock = FakeClock()
        store = SupportStore(
            self.db_path,
            quiet_seconds=3.0,
            max_wait_seconds=10.0,
            merge_enabled=True,
            clock=clock,
        )
        triaged: list[int] = []

        async def triage(outcome):
            triaged.append(outcome.batch.batch_id)

        pipeline = SupportPipeline(store, triage_fn=triage)

        async def scenario():
            await pipeline.start()
            try:
                first_payload = {"to_user": "gh_lib", "from_user": "late_handoff", "msg_type": "text", "msg_id": "late-q1", "content": "第一条未处理问题"}
                first = pipeline.ingest_sync(first_payload)
                clock.advance(3.5)

                second_payload = {"to_user": "gh_lib", "from_user": "late_handoff", "msg_type": "text", "msg_id": "late-q2", "content": "第二条待处理问题"}
                second = pipeline.ingest_sync(second_payload)
                self.assertEqual(len(second.pre_flushed), 1)
                self.assertEqual(second.pre_flushed[0].route_stage, "ready_for_triage")

                handoff_payload = {"to_user": "gh_lib", "from_user": "late_handoff", "msg_type": "text", "msg_id": "late-handoff", "content": "人工"}
                handoff = pipeline.ingest_sync(handoff_payload)
                self.assertEqual(handoff.filter_decision.category, "human_request")
                self.assertEqual(store.get_batch(first.batch.batch_id).route_stage, "staff_case_appended")
                self.assertEqual(store.get_batch(second.batch.batch_id).route_stage, "staff_case_appended")

                await pipeline.process_ingest_side_effects(second, second_payload)
                await pipeline.process_ingest_side_effects(handoff, handoff_payload)
                self.assertEqual(triaged, [])
                self.assertEqual(len(store.list_staff_cases(status="open")), 1)
            finally:
                await pipeline.stop()
                store.close()

        asyncio.run(scenario())

    def test_preflush_respects_history_maintenance(self):
        from support_backend.responder import TriagePlan

        async def scenario(store, clock, mode, backup):
            responder = SupportResponder(store=store, preset_catalog=PresetCatalog([]), auto_learn_enabled=False)
            commit_started = asyncio.Event()
            release_commit = asyncio.Event()
            maintenance_started = asyncio.Event()
            sent = []

            async def commit(outcome, plan):
                if outcome.batch.reader_id == "old_reader":
                    commit_started.set()
                    await release_commit.wait()
                await responder.apply_committed_plan(
                    outcome,
                    TriagePlan(
                        stage_path="staff_fallback", clarified_already=False,
                        combined_question=outcome.batch.merged_text or "",
                        reply_text="已登记，等待馆员跟进", create_staff_todo=True,
                    ),
                    deliver_reply_fn=pipeline.deliver_reply,
                )

            pipeline = SupportPipeline(
                store, commit_handler=commit, gray_enroll_keyword="", auto_reply_enabled=True,
                send_text_fn=lambda reader, _text: sent.append((reader, store.maintenance_epoch)) or {"ok": True},
            )

            async def maintain():
                maintenance_started.set()
                if mode == "clear":
                    await pipeline.clear_operational_history()
                else:
                    await pipeline.restore_from_sqlite(backup)

            first = {"to_user": "lib", "from_user": "old_reader", "msg_type": "text",
                     "msg_id": "old-1", "content": "第一条未解决的问题"}
            pipeline.ingest_sync(first)
            clock.advance(6)
            second = {**first, "msg_id": "old-2", "content": "第二条未解决的问题"}
            result = pipeline.ingest_sync(second)
            callback = asyncio.create_task(pipeline.process_ingest_side_effects(result, second))
            maintenance = None
            try:
                await asyncio.wait_for(commit_started.wait(), 2)
                maintenance = asyncio.create_task(maintain())
                await maintenance_started.wait()
                await asyncio.wait((maintenance,), timeout=0.3)
                self.assertFalse(maintenance.done())
            finally:
                release_commit.set()
                await asyncio.wait_for(callback, 2)
                if maintenance is not None:
                    await asyncio.wait_for(maintenance, 2)

            self.assertEqual({case["summary"] for case in store.list_staff_cases()},
                             {"备份中的工单"} if mode == "restore" else set())
            self.assertEqual(store.list_triage_runs(), [])
            self.assertEqual(store.list_outbound_replies(), [])
            self.assertEqual(sent, [("old_reader", result.maintenance_epoch)])

            fresh = {**first, "from_user": "new_reader", "msg_id": "new", "content": "维护后的新问题"}
            pipeline.ingest_sync(fresh)
            clock.advance(6)
            await asyncio.wait_for(pipeline.flush_due_now(), 2)
            self.assertEqual(sent[-1], ("new_reader", store.maintenance_epoch))
            self.assertEqual([run["reader_id"] for run in store.list_triage_runs()], ["new_reader"])

        for mode in ("clear", "restore"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp:
                clock = FakeClock()
                with SupportStore(Path(tmp) / "live.db", clock=clock) as store:
                    backup = Path(tmp) / "backup.db"
                    if mode == "restore":
                        store.create_staff_case(account_id="lib", reader_id="backup_reader", summary="备份中的工单")
                        store.export_sqlite_backup(backup)
                    asyncio.run(scenario(store, clock, mode, backup))

    def test_due_batches_dispatch_across_readers(self):
        async def scenario(store, clock, startup):
            started = asyncio.Queue()
            first_release = asyncio.Event()
            second_release = asyncio.Event()
            committed = []

            async def triage(outcome):
                reader = outcome.batch.reader_id
                started.put_nowait(reader)
                if reader == "first":
                    await first_release.wait()
                elif reader == "second":
                    await second_release.wait()

            def commit(outcome, _plan):
                committed.append(outcome.batch.reader_id)

            pipeline = SupportPipeline(store, triage_fn=triage, commit_handler=commit, max_concurrent_triage=2)
            for reader in ("first", "second", "third"):
                pipeline.ingest_sync({"to_user": "lib", "from_user": reader, "msg_type": "text",
                                      "msg_id": reader, "content": "请问静音舱怎么预约"})
            clock.advance(6)
            flush = asyncio.create_task(pipeline.start() if startup else pipeline.flush_due_now())
            try:
                self.assertEqual({await asyncio.wait_for(started.get(), 2) for _ in range(2)}, {"first", "second"})
                self.assertTrue(started.empty())
                second_release.set()
                self.assertEqual(await asyncio.wait_for(started.get(), 2), "third")
                self.assertIn("second", committed)
                self.assertNotIn("first", committed)
            finally:
                first_release.set()
                second_release.set()
                try:
                    outcomes = await asyncio.wait_for(flush, 2)
                finally:
                    if startup:
                        await pipeline.stop()
            self.assertEqual([outcome.batch.reader_id for outcome in outcomes], ["first", "second", "third"])
            self.assertCountEqual(committed, ["first", "second", "third"])

        for startup in (False, True):
            with self.subTest(startup=startup), tempfile.TemporaryDirectory() as tmp:
                clock = FakeClock()
                with SupportStore(Path(tmp) / "due.db", clock=clock) as store:
                    asyncio.run(scenario(store, clock, startup))

    def test_due_batches_keep_reader_order(self):
        async def scenario(store, clock):
            release_first = asyncio.Event()
            first_started = asyncio.Event()
            other_committed = asyncio.Event()
            seen_case = []
            committed = []

            async def triage(outcome):
                text = outcome.batch.merged_text
                if text == "第一条消息":
                    first_started.set()
                    await release_first.wait()
                elif text == "后来的补充问题":
                    seen_case.append(store.get_latest_active_staff_case("lib", "reader") is not None)
                return text

            def commit(outcome, text):
                if text == "第一条消息":
                    store.create_staff_case(account_id="lib", reader_id="reader", summary=text,
                                            source_batch_id=outcome.batch.batch_id)
                committed.append(text)
                if outcome.batch.reader_id == "other":
                    other_committed.set()

            pipeline = SupportPipeline(store, triage_fn=triage, commit_handler=commit, max_concurrent_triage=2)
            first = {"to_user": "lib", "from_user": "reader", "msg_type": "text",
                     "msg_id": "first", "content": "第一条消息"}
            pipeline.ingest_sync(first)
            clock.advance(6)
            second = {**first, "msg_id": "second", "content": "后来的补充问题"}
            delayed = pipeline.ingest_sync(second)
            preflush = asyncio.create_task(pipeline.process_ingest_side_effects(delayed, second))
            try:
                await asyncio.wait_for(first_started.wait(), 2)
                pipeline.ingest_sync({**first, "from_user": "other", "msg_id": "other", "content": "其他读者的问题"})
                clock.advance(6)
                flush = asyncio.create_task(pipeline.flush_due_now())
                await asyncio.wait_for(other_committed.wait(), 2)
                self.assertEqual(seen_case, [])
            finally:
                release_first.set()
                await asyncio.wait_for(preflush, 2)
                if "flush" in locals():
                    await asyncio.wait_for(flush, 2)
            # A busy reader can be skipped until the next scheduler pass.
            await pipeline.flush_due_now()
            self.assertEqual(seen_case, [True])
            self.assertEqual(committed, ["其他读者的问题", "第一条消息", "后来的补充问题"])

        clock = FakeClock()
        with SupportStore(self.db_path, clock=clock, defer_case_routing_to_triage=True) as store:
            asyncio.run(scenario(store, clock))

    def test_due_batch_failure_preserves_other_readers(self):
        async def scenario(store, clock):
            async def triage(outcome):
                if outcome.batch.reader_id == "triage_error":
                    raise RuntimeError("synthetic triage failure")
                return outcome.batch.merged_text

            async def commit(outcome, plan):
                if outcome.batch.reader_id == "commit_error":
                    raise RuntimeError("synthetic commit failure")
                if plan is not None:
                    await pipeline.deliver_reply(
                        account_id="lib", reader_id=outcome.batch.reader_id, trigger_kind="tier1_preset",
                        trigger_ref_id=outcome.batch.batch_id, content=plan, batch_id=outcome.batch.batch_id,
                    )

            pipeline = SupportPipeline(store, triage_fn=triage, commit_handler=commit, max_concurrent_triage=2)
            for reader in ("triage_error", "commit_error", "healthy"):
                pipeline.ingest_sync({"to_user": "lib", "from_user": reader, "msg_type": "text",
                                      "msg_id": reader, "content": "请问静音舱怎么预约"})
            clock.advance(6)
            await asyncio.wait_for(pipeline.flush_due_now(), 2)
            self.assertEqual({case["reader_id"] for case in store.list_staff_cases()}, {"triage_error", "commit_error"})
            self.assertEqual({reply["reader_id"]: reply["trigger_kind"] for reply in store.list_outbound_replies()}, {
                "triage_error": "fallback_tier2_error", "commit_error": "fallback_tier2_error", "healthy": "tier1_preset",
            })

        clock = FakeClock()
        with SupportStore(self.db_path, clock=clock) as store:
            asyncio.run(scenario(store, clock))

    def test_handoff_arriving_before_reply_delivery_suppresses_ai_reply(self):
        from support_backend.responder import TriagePlan

        clock = FakeClock()
        store = SupportStore(self.db_path, quiet_seconds=3.0, merge_enabled=True, clock=clock)
        try:
            payload = {"to_user": "gh_lib", "from_user": "reply_handoff", "msg_type": "text", "msg_id": "reply-q1", "content": "请问几点开门"}
            store.ingest_event(payload, classify_message("text", payload["content"]))
            clock.advance(3.5)
            outcome = store.flush_due_batches()[0]
            responder = SupportResponder(
                store=store,
                preset_catalog=PresetCatalog.from_corpus_dir(Path("rag-poc/corpus")),
            )
            responder.auto_learn_enabled = False
            delivered: list[dict[str, object]] = []

            async def fake_deliver(**kwargs):
                delivered.append(kwargs)
                return 1

            commit_triage_plan = store.commit_triage_plan

            def commit_then_handoff(*args, **kwargs):
                committed = commit_triage_plan(*args, **kwargs)
                handoff = {"to_user": "gh_lib", "from_user": "reply_handoff", "msg_type": "text", "msg_id": "reply-handoff", "content": "人工"}
                store.ingest_event(handoff, classify_message("text", handoff["content"]))
                return committed

            with patch.object(store, "commit_triage_plan", side_effect=commit_then_handoff):
                asyncio.run(
                    responder.apply_committed_plan(
                        outcome,
                        TriagePlan(
                            stage_path="tier2_short",
                            clarified_already=False,
                            combined_question="请问几点开门",
                            reply_text="AI answer",
                        ),
                        deliver_reply_fn=fake_deliver,
                    )
                )

            self.assertTrue(store.session_has_human_case("gh_lib", "reply_handoff", outcome.event_seqs[-1]))
            self.assertEqual(delivered, [])
        finally:
            store.close()

    def test_explicit_handoff_preempts_queued_batches_and_appends_followups_silently(self):
        started = asyncio.Event()
        cancelled = asyncio.Event()
        triaged: list[int] = []
        sent: list[tuple[str, str]] = []

        async def slow_triage(outcome):
            triaged.append(outcome.batch.batch_id)
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.set()
                raise

        catalog = PresetCatalog.from_corpus_dir(Path("rag-poc/corpus"))
        store = SupportStore(self.db_path, merge_enabled=False, max_preempts=0, defer_case_routing_to_triage=True)
        pipeline = SupportPipeline(
            store,
            send_text_fn=lambda user, text: sent.append((user, text)) or {"ok": True, "errcode": 0},
            auto_reply_enabled=True,
            auto_reply_allowlist={"reader_handoff"},
            triage_fn=slow_triage,
        )

        async def scenario():
            await pipeline.start()
            try:
                p1 = {"to_user": "gh_lib", "from_user": "reader_handoff", "msg_type": "text", "msg_id": "handoff-q1", "content": "续借遇到问题"}
                r1 = pipeline.ingest_sync(p1)
                await pipeline.process_ingest_side_effects(r1, p1)
                await asyncio.wait_for(started.wait(), 2)

                p2 = {"to_user": "gh_lib", "from_user": "reader_handoff", "msg_type": "text", "msg_id": "handoff-q2", "content": "还想问开放时间"}
                r2 = pipeline.ingest_sync(p2)
                self.assertEqual(r2.batch.status, "queued")
                await pipeline.process_ingest_side_effects(r2, p2)
                stale_outcome = store.prepare_immediate_generation(r1.batch.batch_id, r1.batch.generation)
                self.assertIsNotNone(stale_outcome)

                handoff_payload = {"to_user": "gh_lib", "from_user": "reader_handoff", "msg_type": "text", "msg_id": "handoff-command", "content": "人工"}
                handoff = pipeline.ingest_sync(handoff_payload)
                self.assertEqual(handoff.filter_decision.category, "human_request")
                self.assertIsNone(handoff.batch)
                await pipeline.process_ingest_side_effects(handoff, handoff_payload)
                await asyncio.wait_for(cancelled.wait(), 2)
                await pipeline.wait_for_idle(timeout=2)

                self.assertEqual(triaged, [r1.batch.batch_id])
                cases = store.list_staff_cases(status="open")
                self.assertEqual(len(cases), 1)
                case_id = handoff.staff_case_id
                self.assertEqual(cases[0]["case_id"], case_id)
                for batch_id in (r1.batch.batch_id, r2.batch.batch_id):
                    batch = store.get_batch(batch_id)
                    self.assertEqual((batch.status, batch.route_stage, batch.staff_case_id), ("flushed", "staff_case_appended", case_id))
                stale_commit, promoted = store.commit_batch_generation(r1.batch.batch_id, r1.batch.generation, route_stage="ready_for_triage")
                self.assertIsNone(stale_commit)
                self.assertIsNone(promoted)

                responder = SupportResponder(store=store, preset_catalog=catalog)
                runs_before = store.list_triage_runs(limit=10)
                await responder.apply_committed_plan(stale_outcome, None, deliver_reply_fn=pipeline.deliver_reply)
                self.assertEqual(store.list_triage_runs(limit=10), runs_before)

                followup_payload = {"to_user": "gh_lib", "from_user": "reader_handoff", "msg_type": "text", "msg_id": "handoff-followup", "content": "人工"}
                followup = pipeline.ingest_sync(followup_payload)
                self.assertEqual(followup.filter_decision.category, "human_request")
                self.assertEqual(followup.staff_case_id, case_id)
                await pipeline.process_ingest_side_effects(followup, followup_payload)

                pipeline.triage_fn = responder.triage
                pipeline.commit_handler = lambda outcome, plan: responder.apply_committed_plan(
                    outcome, plan, deliver_reply_fn=pipeline.deliver_reply,
                )
                detail_payload = {"to_user": "gh_lib", "from_user": "reader_handoff", "msg_type": "text", "msg_id": "handoff-detail", "content": "补充说明：系统显示仍可续借"}
                detail = pipeline.ingest_sync(detail_payload)
                self.assertEqual(detail.filter_decision.category, "question")
                self.assertIsNotNone(detail.batch)
                await pipeline.process_ingest_side_effects(detail, detail_payload)
                await pipeline.wait_for_idle(timeout=2)
                self.assertEqual(store.get_staff_case_target(case_id)["latest_message"], detail_payload["content"])
                self.assertEqual(len(store.list_staff_cases(status="open")), 1)
                self.assertTrue(all("不经过 AI 分诊" in text for user, text in sent if user == "reader_handoff"))
                self.assertEqual(
                    sum("不经过 AI 分诊" in text for user, text in sent if user == "reader_handoff"),
                    1,
                )
                self.assertEqual(triaged, [r1.batch.batch_id])

                store.create_staff_case(account_id="gh_lib", reader_id="ordinary_reader", summary="普通待办")
                ordinary_payload = {"to_user": "gh_lib", "from_user": "ordinary_reader", "msg_type": "text", "msg_id": "ordinary-followup", "content": "另一个普通问题"}
                ordinary = pipeline.ingest_sync(ordinary_payload)
                self.assertEqual(ordinary.filter_decision.category, "question")
                self.assertIsNotNone(ordinary.batch)
            finally:
                await pipeline.stop()
                store.close()

        asyncio.run(scenario())

    def test_immediate_mode_preemption_barrier_cap_and_restart_recovery(self):
        clock = FakeClock()
        store = SupportStore(
            self.db_path,
            quiet_seconds=3.0,
            max_wait_seconds=10.0,
            merge_enabled=False,
            max_preempts=2,
            clock=clock,
        )
        r1 = store.ingest_event(
            {"to_user": "gh_lib", "from_user": "o_r1", "msg_type": "text", "msg_id": "i1", "content": "你好请问"},
            classify_message("text", "你好请问"),
        )
        self.assertEqual((r1.batch.status, r1.batch.generation, r1.batch.preempt_count), ("processing", 1, 0))

        # Second message preempts generation 1 before commit.
        clock.advance(0.5)
        r2 = store.ingest_event(
            {"to_user": "gh_lib", "from_user": "o_r1", "msg_type": "text", "msg_id": "i2", "content": "几点关门"},
            classify_message("text", "几点关门"),
        )
        self.assertEqual(r2.preempted_batch_id, r1.batch.batch_id)
        self.assertEqual((r2.batch.generation, r2.batch.preempt_count), (2, 1))

        # Stale generation 1 commit barrier MUST reject.
        stale_commit, _ = store.commit_batch_generation(r1.batch.batch_id, 1, route_stage="ready_for_triage")
        self.assertIsNone(stale_commit)
        self.assertEqual(store.get_batch(r1.batch.batch_id).status, "processing")

        # Duplicate retry of i2 must NOT trigger a 2nd preempt.
        r2_dup = store.ingest_event(
            {"to_user": "gh_lib", "from_user": "o_r1", "msg_type": "text", "msg_id": "i2", "content": "几点关门"},
            classify_message("text", "几点关门"),
        )
        self.assertTrue(r2_dup.duplicate)
        self.assertEqual(store.get_batch(r1.batch.batch_id).preempt_count, 1)

        # Third message hits preempt_count=2, fourth locks batch 1 and queues into batch 2.
        r3 = store.ingest_event(
            {"to_user": "gh_lib", "from_user": "o_r1", "msg_type": "text", "msg_id": "i3", "content": "东海岸校区"},
            classify_message("text", "东海岸校区"),
        )
        self.assertEqual((r3.batch.generation, r3.batch.preempt_count), (3, 2))
        r4 = store.ingest_event(
            {"to_user": "gh_lib", "from_user": "o_r1", "msg_type": "text", "msg_id": "i4", "content": "另外明天开馆吗"},
            classify_message("text", "另外明天开馆吗"),
        )
        self.assertEqual(r4.queued_behind_batch_id, r1.batch.batch_id)
        self.assertEqual(r4.batch.status, "queued")
        self.assertTrue(store.get_batch(r1.batch.batch_id).preempt_locked)

        # Commit batch 1 gen 3 -> atomically promotes queued batch 2 to processing.
        committed1, promoted = store.commit_batch_generation(r1.batch.batch_id, 3, route_stage="ready_for_triage")
        self.assertEqual(committed1.batch.merged_text, "你好请问\n几点关门\n东海岸校区")
        self.assertIsNotNone(promoted)
        self.assertEqual((promoted.batch_id, promoted.status, promoted.merged_text), (r4.batch.batch_id, "processing", "另外明天开馆吗"))
        store.close()

        # Simulate process restart with unfinished batch 2 still in processing status.
        flushed_texts: list[str] = []
        store2 = SupportStore(self.db_path, merge_enabled=False, max_preempts=2, clock=clock)
        pipeline2 = SupportPipeline(store2, on_batch_flushed=lambda out: flushed_texts.append(out.batch.merged_text or ""))

        async def finish_recovery():
            await pipeline2.start()
            try:
                await pipeline2.wait_for_idle(timeout=2.0)
            finally:
                await pipeline2.stop()
                store2.close()

        asyncio.run(finish_recovery())
        self.assertEqual(flushed_texts, ["另外明天开馆吗"])

    def test_immediate_unlimited_preemption_survives_legacy_count_and_time_caps(self):
        clock = FakeClock()
        parts = ("图书馆几点开门", "想问东海岸校区", "我周六过去", "要预约座位吗")
        received = []
        with SupportStore(self.db_path, merge_enabled=False, max_preempts=None, clock=clock) as store:
            for msg_id, text in enumerate(parts, start=1):
                received.append(store.ingest_event({
                    "to_user": "gh_lib", "from_user": "o_r1", "msg_type": "text",
                    "msg_id": str(msg_id), "content": text,
                }, classify_message("text", text)))
                clock.advance(16)

            first, newest = received[0].batch, received[-1].batch
            self.assertEqual(newest.batch_id, first.batch_id)
            self.assertEqual(newest.status, "processing")
            stale, _ = store.commit_batch_generation(first.batch_id, first.generation, route_stage="ready_for_triage")
            self.assertIsNone(stale)
            prepared = store.prepare_immediate_generation(newest.batch_id, newest.generation)
            self.assertEqual(prepared.event_seqs, tuple(event.seq for event in received))
            self.assertEqual(prepared.batch.merged_text, "\n".join(parts))

    def test_immediate_async_preempt_cancels_slow_triage_and_delivers_once(self):
        triage_started: list[str] = []
        cancelled_runs: list[str] = []
        committed_texts: list[str] = []

        async def slow_triage(outcome):
            text = outcome.batch.merged_text or ""
            triage_started.append(text)
            try:
                await asyncio.sleep(0.12)
            except asyncio.CancelledError:
                cancelled_runs.append(text)
                raise

        store = SupportStore(self.db_path, merge_enabled=False, max_preempts=2)
        pipeline = SupportPipeline(
            store,
            triage_fn=slow_triage,
            on_batch_flushed=lambda out: committed_texts.append(out.batch.merged_text or ""),
        )

        async def scenario():
            await pipeline.start()
            try:
                p1 = {"to_user": "gh_lib", "from_user": "o_imm", "msg_type": "text", "msg_id": "imm1", "content": "第一句"}
                res1 = pipeline.ingest_sync(p1)
                await pipeline.process_ingest_side_effects(res1, p1)
                await asyncio.sleep(0.03)

                p2 = {"to_user": "gh_lib", "from_user": "o_imm", "msg_type": "text", "msg_id": "imm2", "content": "第二句"}
                res2 = pipeline.ingest_sync(p2)
                await pipeline.process_ingest_side_effects(res2, p2)

                await pipeline.wait_for_idle(timeout=2.0)
            finally:
                await pipeline.stop()
                store.close()

        asyncio.run(scenario())
        self.assertEqual(triage_started, ["第一句", "第一句\n第二句"])
        self.assertEqual(cancelled_runs, ["第一句"])
        self.assertEqual(committed_texts, ["第一句\n第二句"])

if __name__ == "__main__":
    unittest.main()
