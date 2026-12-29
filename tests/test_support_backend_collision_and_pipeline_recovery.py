from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path
from support_backend import SupportPipeline, SupportStore, classify_message

if __package__:
    from tests._support_backend_fixtures import (
        FakeClock,
        _ExpiryPurgeAndDashboardAnalyticsTestsSupport,
    )
else:
    from _support_backend_fixtures import (
        FakeClock,
        _ExpiryPurgeAndDashboardAnalyticsTestsSupport,
    )

class ExpiryPurgeAndDashboardAnalyticsTestsCollisionAndPipelineRecovery(_ExpiryPurgeAndDashboardAnalyticsTestsSupport):
    def test_inbox_older_closed_case_collision_visibility_and_two_turn_reply_scoping(self):
        t0 = self._epoch_utc8(2026, 11, 28, 10, 0)
        clock = FakeClock(t0)
        db_file = Path(self.tmpdir.name) / "inbox_scoping.db"
        with SupportStore(db_file, merge_enabled=True, clock=clock) as store:
            # 1) Older closed case has case_id=1 (created t0, closed t0+60).
            old_case = store.create_staff_case(
                account_id="gh_lib",
                reader_id="o_scoping",
                summary="旧工单",
                latest_message="旧工单问题",
            )
            self.assertEqual(old_case.case_id, 1)
            clock.advance(60)
            store.close_staff_case(old_case.case_id, resolution_note="旧工单已结案", closed_by="lib_a")
            # Old reply tied to old_case before newer message arrives
            store.record_outbound_reply(
                account_id="gh_lib",
                reader_id="o_scoping",
                trigger_kind="fallback_staff",
                trigger_ref_id=1,
                content="旧工单历史兜底提示",
                delivery_mode="live",
                status="sent",
            )

            # Later at t0+3600, reader sends a new message that gets batch_id=1 (staff_case_id IS NULL)
            # and receives a newer legitimate batch-level fallback reply (trigger_ref_id=1).
            clock.advance(3540)
            ev_new = store.ingest_event(
                {"to_user": "gh_lib", "from_user": "o_scoping", "msg_type": "text", "msg_id": "new_b1", "content": "新批次独立消息"},
                classify_message("text", "新批次独立消息"),
            )
            assert ev_new.batch is not None and ev_new.batch.batch_id == 1
            store.flush_batch(1)
            clock.advance(5)
            store.record_outbound_reply(
                account_id="gh_lib",
                reader_id="o_scoping",
                trigger_kind="fallback_unsupported",
                trigger_ref_id=1,
                content="新批次兜底回复",
                delivery_mode="live",
                status="sent",
            )

            inbox_map = {item["seq"]: item for item in store.list_librarian_inbox(limit=20)}
            # Newer legitimate batch fallback reply MUST be visible (NOT hidden by older closed case_id=1!),
            # and older reply created before ev_new MUST NOT leak onto ev_new.
            self.assertEqual(
                [r["content"] for r in inbox_map[ev_new.seq]["auto_replies"]],
                ["新批次兜底回复"],
            )
            self.assertTrue(inbox_map[ev_new.seq]["auto_replied"])

            # 2) Two-turn staff_case_reply non-duplication (including 2 merged messages in Turn 1):
            clock.advance(60)
            ev_t1a = store.ingest_event(
                {"to_user": "gh_lib", "from_user": "o_2turn", "msg_type": "text", "msg_id": "t1a", "content": "第一轮消息A"},
                classify_message("text", "第一轮消息A"),
            )
            clock.advance(1)
            ev_t1b = store.ingest_event(
                {"to_user": "gh_lib", "from_user": "o_2turn", "msg_type": "text", "msg_id": "t1b", "content": "第一轮消息B"},
                classify_message("text", "第一轮消息B"),
            )
            assert ev_t1a.batch is not None and ev_t1b.batch is not None
            self.assertEqual(ev_t1a.batch.batch_id, ev_t1b.batch.batch_id)
            store.flush_batch(ev_t1a.batch.batch_id)
            case_2t = store.create_staff_case(
                account_id="gh_lib",
                reader_id="o_2turn",
                summary="多轮工单",
                latest_message="第一轮消息A 第一轮消息B",
                source_batch_id=ev_t1a.batch.batch_id,
            )

            # Staff sends Turn-1 reply
            clock.advance(30)
            store.record_outbound_reply(
                account_id="gh_lib",
                reader_id="o_2turn",
                trigger_kind="staff_case_reply",
                trigger_ref_id=case_2t.case_id,
                content="第一轮馆员回复",
                delivery_mode="live",
                status="sent",
                operator_username="lib_1",
            )
            store.mark_staff_case_replied(case_2t.case_id, "第一轮馆员回复", operator_username="lib_1")

            # Reader sends Turn-2 follow-up in a distinct batch attached to same case
            clock.advance(120)
            ev_t2 = store.ingest_event(
                {"to_user": "gh_lib", "from_user": "o_2turn", "msg_type": "text", "msg_id": "t2", "content": "还是不行，补充追问"},
                classify_message("text", "还是不行，补充追问"),
            )
            assert ev_t2.batch is not None
            self.assertNotEqual(ev_t2.batch.batch_id, ev_t1a.batch.batch_id)
            store.flush_batch(ev_t2.batch.batch_id)
            store.append_followup_to_staff_case(
                case_2t.case_id,
                merged_text="还是不行，补充追问",
                source_batch_id=ev_t2.batch.batch_id,
            )

            # Staff sends Turn-2 reply
            clock.advance(30)
            store.record_outbound_reply(
                account_id="gh_lib",
                reader_id="o_2turn",
                trigger_kind="staff_case_reply",
                trigger_ref_id=case_2t.case_id,
                content="第二轮馆员回复",
                delivery_mode="live",
                status="sent",
                operator_username="lib_2",
            )

            inbox_2t = {item["seq"]: item for item in store.list_librarian_inbox(limit=20)}
            # Turn-1 merged messages both see ONLY Turn-1 reply (Turn-2 reply must NOT duplicate onto Turn-1!)
            self.assertEqual([r["content"] for r in inbox_2t[ev_t1a.seq]["staff_replies"]], ["第一轮馆员回复"])
            self.assertEqual([r["content"] for r in inbox_2t[ev_t1b.seq]["staff_replies"]], ["第一轮馆员回复"])
            # Turn-2 message sees ONLY Turn-2 reply
            self.assertEqual([r["content"] for r in inbox_2t[ev_t2.seq]["staff_replies"]], ["第二轮馆员回复"])

    def test_decision_emergency_excluded_from_auto_rate_and_labeled_urgent(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            now_ep = self._epoch_utc8(2026, 11, 28, 16, 0)
            store = SupportStore(Path(tmpdir) / "emg_analytics.db", clock=lambda: now_ep)
            self.addCleanup(store.close)

            ev = store.ingest_event(
                {
                    "to_user": "gh_lib",
                    "from_user": "o_reader_emg_dec",
                    "msg_type": "text",
                    "msg_id": "m_emg_dec_1",
                    "content": "四楼天井好像有焦味，工作人员快来看看",
                },
                classify_message("text", "四楼天井好像有焦味，工作人员快来看看"),
                received_at_epoch=now_ep - 120,
            )
            assert ev.batch is not None
            store.flush_batch(ev.batch.batch_id, now_epoch=now_ep - 100)
            emg_case = store.create_staff_case(
                account_id="gh_lib",
                reader_id="o_reader_emg_dec",
                summary="四楼天井有焦味",
                latest_message="四楼天井好像有焦味，工作人员快来看看",
                case_kind="emergency",
                now_epoch=now_ep - 90,
            )
            store.record_triage_run(
                batch_id=ev.batch.batch_id,
                account_id="gh_lib",
                reader_id="o_reader_emg_dec",
                generation=1,
                clarified_already=False,
                stage_path="exact_alias",
                decision_route="skipped",
                reply_preview="每日 08:00-22:30 开放。",
                now_epoch=now_ep - 200,
            )
            store.record_triage_run(
                batch_id=ev.batch.batch_id,
                account_id="gh_lib",
                reader_id="o_reader_emg_dec",
                generation=1,
                clarified_already=False,
                stage_path="decision_emergency",
                decision_route="emergency",
                decision_confidence=0.96,
                reply_preview="已记录您的紧急情况，请拨打总服务台电话。",
                staff_case_id=emg_case.case_id,
                now_epoch=now_ep - 90,
            )

            analytics = store.dashboard_admin_analytics(now_epoch=now_ep)
            self.assertEqual(analytics["routing_7d"]["tier1_preset"], 1)
            self.assertEqual(analytics["routing_7d"]["staff_fallback"], 1)
            self.assertEqual(analytics["routing_7d"]["other"], 0)
            self.assertEqual(analytics["routing_7d"]["total"], 2)
            self.assertEqual(analytics["routing_7d"]["auto_rate_pct"], 50.0)
            latest_run = analytics["recent_triage_runs"][0]
            self.assertEqual(latest_run["stage_path"], "decision_emergency")
            self.assertEqual(latest_run["stage_label"], "决策紧急上报")
            self.assertEqual(latest_run["severity"], "urgent")

    def test_pipeline_limits_concurrent_live_triage_executions(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                store = SupportStore(Path(tmp) / "conc.db", merge_enabled=False)
                active = 0
                peak = 0
                completed = 0

                async def slow_triage(outcome):
                    nonlocal active, peak, completed
                    active += 1
                    peak = max(peak, active)
                    await asyncio.sleep(0.05)
                    active -= 1
                    completed += 1
                    return {"ok": True}

                pipeline = SupportPipeline(
                    store,
                    triage_fn=slow_triage,
                    max_concurrent_triage=2,
                )
                await pipeline.start()
                try:
                    for i in range(6):
                        payload = {
                            "to_user": "gh_lib",
                            "from_user": f"o_reader_burst_{i}",
                            "msg_type": "text",
                            "msg_id": f"m_burst_{i}",
                            "content": f"请问静音舱怎么预约 {i}",
                        }
                        res = pipeline.ingest_sync(payload)
                        await pipeline.process_ingest_side_effects(res, payload)
                    await pipeline.wait_for_idle(timeout=5.0)
                finally:
                    await pipeline.stop()
                    store.close()

                self.assertEqual(completed, 6)
                self.assertLessEqual(peak, 2)

        asyncio.run(_run())

    def test_immediate_triage_bounded_backlog_recovers_after_restart(self):
        async def scenario():
            with tempfile.TemporaryDirectory() as tmp:
                db_path = Path(tmp) / "bounded_immediate.db"
                store = SupportStore(db_path, merge_enabled=False)
                first_started = asyncio.Event()
                release_first = asyncio.Event()
                first_starts = 0

                async def blocked_triage(_outcome):
                    nonlocal first_starts
                    first_starts += 1
                    if first_starts == 2:
                        first_started.set()
                    await release_first.wait()

                pipeline = SupportPipeline(store, triage_fn=blocked_triage, max_concurrent_triage=2)
                await pipeline.start()
                try:
                    for i in range(10):
                        payload = {
                            "to_user": "gh_lib",
                            "from_user": f"o_immediate_burst_{i}",
                            "msg_type": "text",
                            "msg_id": f"immediate_burst_{i}",
                            "content": f"即时积压消息 {i}",
                        }
                        result = pipeline.ingest_sync(payload)
                        await pipeline.process_ingest_side_effects(result, payload)
                    await asyncio.wait_for(first_started.wait(), timeout=2.0)
                    self.assertEqual(first_starts, 2)
                    self.assertEqual(len(pipeline._immediate_tasks), 2)
                    self.assertLessEqual(len(pipeline._active_tasks), 2)
                    self.assertEqual(
                        sum(batch["status"] == "processing" for batch in store.list_batches(limit=20)),
                        10,
                    )
                finally:
                    await pipeline.stop(drain_timeout_seconds=0.0)
                    store.close()

                store = SupportStore(db_path, merge_enabled=False)
                recovered_started = asyncio.Event()
                release_recovered = asyncio.Event()
                recovered_starts = 0

                async def recovered_triage(_outcome):
                    nonlocal recovered_starts
                    recovered_starts += 1
                    if recovered_starts == 2:
                        recovered_started.set()
                    await release_recovered.wait()

                pipeline = SupportPipeline(store, triage_fn=recovered_triage, max_concurrent_triage=2)
                await pipeline.start()
                try:
                    await asyncio.wait_for(recovered_started.wait(), timeout=2.0)
                    self.assertEqual(len(pipeline._immediate_tasks), 2)
                    self.assertLessEqual(len(pipeline._active_tasks), 2)
                    release_recovered.set()
                    await pipeline.wait_for_idle(timeout=5.0)
                    self.assertEqual(recovered_starts, 10)
                    batches = store.list_batches(limit=20)
                    self.assertEqual(len(batches), 10)
                    self.assertTrue(all(batch["status"] == "flushed" for batch in batches))
                finally:
                    release_first.set()
                    release_recovered.set()
                    await pipeline.stop()
                    store.close()

        asyncio.run(scenario())

    def test_immediate_triage_cancelled_generation_is_recovered(self):
        async def scenario():
            with tempfile.TemporaryDirectory() as tmp:
                store = SupportStore(Path(tmp) / "cancelled_immediate.db", merge_enabled=False)
                started = asyncio.Event()
                retry_started = asyncio.Event()
                calls = 0

                async def triage(_outcome):
                    nonlocal calls
                    calls += 1
                    if calls == 1:
                        started.set()
                        await asyncio.Future()
                    retry_started.set()

                pipeline = SupportPipeline(store, triage_fn=triage, max_concurrent_triage=1)
                await pipeline.start()
                try:
                    payload = {
                        "to_user": "gh_lib",
                        "from_user": "o_immediate_cancel",
                        "msg_type": "text",
                        "msg_id": "immediate_cancel",
                        "content": "取消后仍须处理",
                    }
                    result = pipeline.ingest_sync(payload)
                    await pipeline.process_ingest_side_effects(result, payload)
                    await asyncio.wait_for(started.wait(), timeout=2.0)
                    pipeline._cancel_batch_task(result.batch.batch_id)
                    await asyncio.wait_for(retry_started.wait(), timeout=2.0)
                    await pipeline.wait_for_idle(timeout=2.0)
                    self.assertEqual(calls, 2)
                    self.assertEqual(store.get_batch(result.batch.batch_id).status, "flushed")
                finally:
                    await pipeline.stop()
                    store.close()

        asyncio.run(scenario())

    def test_immediate_triage_maintenance_does_not_resurrect_cleared_batches(self):
        async def scenario():
            with tempfile.TemporaryDirectory() as tmp:
                store = SupportStore(Path(tmp) / "cleared_immediate.db", merge_enabled=False)
                started = asyncio.Event()

                async def triage(_outcome):
                    started.set()
                    await asyncio.Future()

                pipeline = SupportPipeline(store, triage_fn=triage, max_concurrent_triage=1)
                await pipeline.start()
                try:
                    payload = {
                        "to_user": "gh_lib",
                        "from_user": "o_immediate_clear",
                        "msg_type": "text",
                        "msg_id": "immediate_clear",
                        "content": "清理后不得复活",
                    }
                    result = pipeline.ingest_sync(payload)
                    await pipeline.process_ingest_side_effects(result, payload)
                    await asyncio.wait_for(started.wait(), timeout=2.0)
                    await pipeline.clear_operational_history()
                    await pipeline.wait_for_idle(timeout=2.0)
                    self.assertEqual(store.history_table_counts()["merge_batches"], 0)
                    self.assertEqual(pipeline._immediate_tasks, set())
                    self.assertIsNone(pipeline._immediate_backlog)
                finally:
                    await pipeline.stop()
                    store.close()

        asyncio.run(scenario())

    def test_followup_reads_committed_case_without_blocking_other_readers(self):
        async def scenario(store):
            committing = asyncio.Event()
            release = asyncio.Event()
            other_done = asyncio.Event()
            followup_started = asyncio.Event()
            seen = []

            async def triage(outcome):
                if outcome.batch.merged_text == "补充说明":
                    followup_started.set()
                    seen.append(store.get_latest_active_staff_case("gh_lib", "reader") is not None)
                return outcome.batch.merged_text

            async def commit(outcome, text):
                if text == "第一条消息":
                    committing.set()
                    await release.wait()
                    store.create_staff_case(account_id="gh_lib", reader_id="reader", summary=text,
                                            source_batch_id=outcome.batch.batch_id)
                elif text == "其他读者的问题":
                    other_done.set()

            pipeline = SupportPipeline(store, triage_fn=triage, commit_handler=commit)

            async def send(reader, text):
                payload = {"to_user": "gh_lib", "from_user": reader, "msg_type": "text",
                           "msg_id": text, "content": text}
                await pipeline.process_ingest_side_effects(pipeline.ingest_sync(payload), payload)

            await pipeline.start()
            try:
                await send("reader", "第一条消息")
                await asyncio.wait_for(committing.wait(), timeout=2)
                await send("reader", "补充说明")
                await send("other", "其他读者的问题")
                await asyncio.wait_for(other_done.wait(), timeout=2)
                with self.assertRaises(asyncio.TimeoutError):
                    await asyncio.wait_for(followup_started.wait(), timeout=0.1)
                release.set()
                await pipeline.wait_for_idle(timeout=2)
                self.assertEqual(seen, [True])
            finally:
                release.set()
                await pipeline.stop()

        with SupportStore(self.db_path, merge_enabled=False, defer_case_routing_to_triage=True) as store:
            asyncio.run(scenario(store))

    def test_recover_stale_processing_skips_pending_promoted_batch_during_commit_dispatch(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                clock = FakeClock()
                store = SupportStore(
                    Path(tmp) / "promoted_race.db",
                    merge_enabled=False,
                    max_preempts=0,
                    clock=clock,
                )
                triage1_entered = asyncio.Event()
                release_triage1 = asyncio.Event()
                dispatch1_entered = asyncio.Event()
                release_dispatch1 = asyncio.Event()
                batch2_triage_count = [0]
                batch2_saw_case: list[bool] = []
                committed_order: list[str] = []

                async def staged_triage(outcome):
                    text = outcome.batch.merged_text or ""
                    if text == "第一条消息":
                        triage1_entered.set()
                        await release_triage1.wait()
                    elif text == "第二条排队消息":
                        batch2_triage_count[0] += 1
                        active_case = store.get_latest_active_staff_case("gh_lib", "o_prom_race")
                        batch2_saw_case.append(active_case is not None)
                    return text

                async def staged_commit(outcome, plan):
                    if plan == "第一条消息":
                        dispatch1_entered.set()
                        await release_dispatch1.wait()
                        store.create_staff_case(
                            account_id="gh_lib",
                            reader_id="o_prom_race",
                            summary="第一条工单",
                            latest_message="第一条消息",
                            source_batch_id=outcome.batch.batch_id,
                        )
                    committed_order.append(str(plan))

                pipeline = SupportPipeline(
                    store,
                    triage_fn=staged_triage,
                    commit_handler=staged_commit,
                    stale_processing_grace_seconds=5.0,
                    purge_interval_seconds=0.0,
                )
                await pipeline.start()
                try:
                    p1 = {
                        "to_user": "gh_lib",
                        "from_user": "o_prom_race",
                        "msg_type": "text",
                        "msg_id": "prom_r1",
                        "content": "第一条消息",
                    }
                    p2 = {
                        "to_user": "gh_lib",
                        "from_user": "o_prom_race",
                        "msg_type": "text",
                        "msg_id": "prom_r2",
                        "content": "第二条排队消息",
                    }
                    r1 = pipeline.ingest_sync(p1)
                    await pipeline.process_ingest_side_effects(r1, p1)
                    await asyncio.wait_for(triage1_entered.wait(), timeout=2.0)

                    r2 = pipeline.ingest_sync(p2)
                    self.assertEqual(r2.batch.status, "queued")
                    await pipeline.process_ingest_side_effects(r2, p2)

                    # Advance clock well past stale_processing_grace_seconds before Batch #1 commits.
                    clock.advance(30.0)
                    release_triage1.set()
                    await asyncio.wait_for(dispatch1_entered.wait(), timeout=2.0)

                    # Batch #2 is now `processing` in SQLite, but guarded by _pending_promoted_batches.
                    self.assertEqual(store.get_batch(r2.batch.batch_id).status, "processing")
                    self.assertIn(r2.batch.batch_id, pipeline._pending_promoted_batches)

                    # Stale recovery running mid-dispatch MUST skip the pending promoted batch!
                    respawned = await pipeline.recover_stale_processing_now()
                    self.assertEqual(respawned, 0)
                    await asyncio.sleep(0.03)
                    self.assertEqual(batch2_triage_count[0], 0)

                    # Release Batch #1 dispatch -> Batch #2 spawns once AFTER Batch #1 commits and sees its state.
                    release_dispatch1.set()
                    await pipeline.wait_for_idle(timeout=2.0)
                    self.assertEqual(committed_order, ["第一条消息", "第二条排队消息"])
                    self.assertEqual(batch2_triage_count[0], 1)
                    self.assertEqual(batch2_saw_case, [True])
                    self.assertEqual(pipeline._pending_promoted_batches, set())

                    # Verify stop() clears _pending_promoted_batches even if populated.
                    pipeline._pending_promoted_batches.add(999999)
                finally:
                    await pipeline.stop()
                    self.assertEqual(pipeline._pending_promoted_batches, set())
                    store.close()

        asyncio.run(_run())

if __name__ == "__main__":
    unittest.main()
