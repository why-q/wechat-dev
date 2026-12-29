from __future__ import annotations

import asyncio
from pathlib import Path
import unittest
from unittest.mock import patch
from support_backend import SupportPipeline, SupportStore

if __package__:
    from tests._step3_responder_fixtures import (
        _PipelineFiltersAndKnowledgeRegressionTestsSupport,
    )
else:
    from _step3_responder_fixtures import (
        _PipelineFiltersAndKnowledgeRegressionTestsSupport,
    )

class PipelineFiltersAndKnowledgeRegressionTestsSchedulerRecovery(_PipelineFiltersAndKnowledgeRegressionTestsSupport):
    def test_pipeline_bounded_scheduler_drain_draining_tasks_on_purge_and_sqlite_recovery(self):
        import sqlite3

        async def scenario():
            now = [1_764_500_000.0]
            store = SupportStore(
                Path(self.tmpdir.name) / "bounded_sched.db",
                merge_enabled=True,
                quiet_seconds=0.01,
                max_wait_seconds=0.02,
                clock=lambda: now[0],
            )
            purge_hook_calls: list[str] = []

            async def on_purge_hook():
                purge_hook_calls.append("ran")

            scheduler_hung_started = asyncio.Event()
            scheduler_cancelled = False

            async def hanging_triage(_outcome):
                nonlocal scheduler_cancelled
                scheduler_hung_started.set()
                try:
                    await asyncio.sleep(30.0)
                except asyncio.CancelledError:
                    scheduler_cancelled = True
                    raise

            pipeline = SupportPipeline(
                store,
                triage_fn=hanging_triage,
                on_purge=on_purge_hook,
                purge_interval_seconds=0.0,
                poll_interval_seconds=0.02,
            )
            try:
                await pipeline.start()
                self.assertEqual(purge_hook_calls, ["ran"])

                # Trigger debounce flush inside _scheduler_task which hangs in triage.
                p = {"to_user": "gh_lib", "from_user": "o_sched_hang", "msg_type": "text", "msg_id": "sh1", "content": "卡住调度器"}
                res = pipeline.ingest_sync(p)
                await pipeline.process_ingest_side_effects(res, p)
                now[0] += 1.0
                pipeline.notify_scheduler()
                await asyncio.wait_for(scheduler_hung_started.wait(), timeout=2.0)

                t0 = asyncio.get_running_loop().time()
                await pipeline.stop(drain_timeout_seconds=0.2)
                elapsed = asyncio.get_running_loop().time() - t0
                self.assertTrue(scheduler_cancelled)
                self.assertLess(elapsed, 1.5)
                self.assertIsNone(pipeline._scheduler_task)
            finally:
                store.close()

            # Immediate mode: verify _draining_tasks drains cancelled predecessors, SQLite retry works,
            # and stale processing recovery respawns wedged batches.
            now2 = [1_764_600_000.0]
            store2 = SupportStore(
                Path(self.tmpdir.name) / "sqlite_retry.db",
                merge_enabled=False,
                max_preempts=2,
                clock=lambda: now2[0],
            )
            pred_cancelled = asyncio.Event()
            pred_cleanup_done = False
            committed_batches: list[int] = []

            async def preempt_triage(outcome):
                nonlocal pred_cleanup_done
                if outcome.batch.generation == 1 and "抢占测试" in (outcome.batch.merged_text or ""):
                    try:
                        await asyncio.sleep(30.0)
                    except asyncio.CancelledError:
                        pred_cancelled.set()
                        await asyncio.sleep(0.03)
                        pred_cleanup_done = True
                        raise
                return "ok"

            async def on_commit(outcome, _plan):
                committed_batches.append(outcome.batch.batch_id)

            pipeline2 = SupportPipeline(
                store2,
                triage_fn=preempt_triage,
                commit_handler=on_commit,
                purge_interval_seconds=0.0,
            )
            try:
                await pipeline2.start()

                # 1) Preempted predecessor task is tracked in _draining_tasks and drained cleanly on stop().
                p1 = {"to_user": "gh_lib", "from_user": "o_pre", "msg_type": "text", "msg_id": "pre1", "content": "抢占测试一"}
                r1 = pipeline2.ingest_sync(p1)
                await pipeline2.process_ingest_side_effects(r1, p1)
                await asyncio.sleep(0.02)
                p2 = {"to_user": "gh_lib", "from_user": "o_pre", "msg_type": "text", "msg_id": "pre2", "content": "抢占测试二"}
                r2 = pipeline2.ingest_sync(p2)
                await pipeline2.process_ingest_side_effects(r2, p2)
                await asyncio.wait_for(pred_cancelled.wait(), timeout=2.0)

                # 2) Transient sqlite3.OperationalError during prepare_immediate_generation retries once and succeeds.
                prep_calls = [0]
                orig_prepare = store2.prepare_immediate_generation

                p3 = {"to_user": "gh_lib", "from_user": "o_retry", "msg_type": "text", "msg_id": "ret1", "content": "重试测试"}
                r3 = pipeline2.ingest_sync(p3)

                def flaky_prepare(batch_id, expected_generation, **kwargs):
                    if batch_id == r3.batch.batch_id:
                        prep_calls[0] += 1
                        if prep_calls[0] == 1:
                            raise sqlite3.OperationalError("database is locked")
                    return orig_prepare(batch_id, expected_generation, **kwargs)

                with patch.object(store2, "prepare_immediate_generation", side_effect=flaky_prepare):
                    await pipeline2.process_ingest_side_effects(r3, p3)
                    await pipeline2.wait_for_idle(timeout=2.0)
                self.assertEqual(prep_calls[0], 2)
                self.assertEqual(store2.get_batch(r3.batch.batch_id).status, "flushed")

                # 3) Stale wedged processing batch with no active task is recovered by recover_stale_processing_now().
                p4 = {"to_user": "gh_lib", "from_user": "o_stale", "msg_type": "text", "msg_id": "st1", "content": "卡死恢复测试"}
                r4 = pipeline2.ingest_sync(p4)  # Deliberately skip spawning task to simulate crashed task.
                self.assertEqual(store2.get_batch(r4.batch.batch_id).status, "processing")
                # Too fresh (< 5s grace) -> skipped to avoid racing ingest.
                self.assertEqual(await pipeline2.recover_stale_processing_now(), 0)
                # After grace period -> respawned and flushed cleanly!
                now2[0] += 10.0
                self.assertEqual(await pipeline2.recover_stale_processing_now(), 1)
                await pipeline2.wait_for_idle(timeout=2.0)
                self.assertEqual(store2.get_batch(r4.batch.batch_id).status, "flushed")

                await pipeline2.stop(drain_timeout_seconds=1.0)
                self.assertTrue(pred_cleanup_done)
                self.assertEqual(pipeline2._draining_tasks, set())
            finally:
                store2.close()

        asyncio.run(scenario())

if __name__ == "__main__":
    unittest.main()
