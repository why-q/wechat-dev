"""Reader ordering and recovery at the merge scheduler's concurrency boundaries."""

import asyncio
from datetime import datetime
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import patch

from support_backend import SupportPipeline, SupportStore
from support_backend.filters import FEEDBACK_RECEIVED_REPLY
from support_backend.responder import WaitForSupplement
from test_support_backend import _async_asgi_request, relay_receiver


def _text(msg_id, content="请问图书馆几点开门？", *, reader="reader"):
    return {"to_user": "lib", "from_user": reader, "msg_type": "text", "msg_id": msg_id, "content": content}


class DispatchRecoveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.db_path = Path(folder.name) / "support.sqlite"
        self.now = 1_800_000_000.0

    def _store(self, **kwargs):
        return SupportStore(self.db_path, quiet_seconds=2, clock=lambda: self.now, **kwargs)

    async def test_supplement_wait_does_not_hold_slot_and_new_input_restarts_triage(self):
        with self._store(merge_enabled=False, max_preempts=None) as store:
            completed = []

            def triage(outcome):
                if outcome.batch.merged_text == "请问如何":
                    raise WaitForSupplement
                return outcome.batch.merged_text

            pipeline = SupportPipeline(store, triage_fn=triage, max_concurrent_triage=1,
                                       commit_handler=lambda _, text: completed.append(text))
            await pipeline.start()
            try:
                for payload in (_text("1", "请问如何"), _text("2", "查找期刊", reader="other"), _text("3", "借书")):
                    event = pipeline.ingest_sync(payload)
                    await pipeline.process_ingest_side_effects(event, payload)
                    await pipeline.wait_for_idle()
                    self.now += 10
                self.assertEqual(completed, ["查找期刊", "请问如何\n借书"])
            finally:
                await pipeline.stop()

    async def test_due_supplement_uses_next_slot_before_immediate_backlog(self):
        with self._store(merge_enabled=False, max_preempts=None) as store:
            started = asyncio.Queue()
            release_blocker = asyncio.Event()

            async def triage(outcome, *, allow_wait=True):
                reader = outcome.batch.reader_id
                started.put_nowait((reader, allow_wait))
                if reader == "waiting" and allow_wait:
                    raise WaitForSupplement
                if reader == "blocker":
                    await release_blocker.wait()

            pipeline = SupportPipeline(store, triage_fn=triage, max_concurrent_triage=1,
                                       stale_recovery_interval_seconds=0)

            async def ingest(payload):
                await pipeline.process_ingest_side_effects(pipeline.ingest_sync(payload), payload)

            await pipeline.start()
            try:
                # Delay the older batch's callback so FIFO alone cannot give the timeout priority.
                older = _text("older", reader="older")
                pending = pipeline.ingest_sync(older)
                await ingest(_text("wait", "请问如何", reader="waiting"))
                await pipeline.wait_for_idle()
                self.assertEqual(started.get_nowait(), ("waiting", True))

                await ingest(_text("blocker", reader="blocker"))
                self.assertEqual(await asyncio.wait_for(started.get(), 2), ("blocker", True))
                await pipeline.process_ingest_side_effects(pending, older)
                await ingest(_text("newer", reader="newer"))
                self.now += 30
                pipeline.notify_scheduler()
                self.assertEqual(await pipeline.recover_stale_processing_now(), 0)
                self.assertEqual(pipeline._background_slots(), 0)
                release_blocker.set()

                self.assertEqual(await asyncio.wait_for(started.get(), 2), ("waiting", False))
                await pipeline.wait_for_idle()
                self.assertEqual([started.get_nowait(), started.get_nowait()], [("older", True), ("newer", True)])
                self.assertTrue(started.empty())
            finally:
                release_blocker.set()
                await pipeline.stop(drain_timeout_seconds=1)

    async def test_supplement_wait_survives_restart_and_times_out_once(self):
        with self._store(merge_enabled=False, max_preempts=None) as store:
            calls = []
            answered = asyncio.Event()

            def triage(outcome, *, allow_wait=True):
                calls.append((outcome.batch.merged_text, allow_wait))
                if allow_wait:
                    raise WaitForSupplement
                return "请补充具体问题"

            pipeline = SupportPipeline(store, triage_fn=triage, commit_handler=lambda *_: answered.set())
            await pipeline.start()
            try:
                payload = _text("wait", "请问如何")
                await pipeline.process_ingest_side_effects(pipeline.ingest_sync(payload), payload)
                await pipeline.wait_for_idle()
            finally:
                await pipeline.stop()
            self.now += 29
            await pipeline.start()
            try:
                await pipeline.wait_for_idle()
                self.assertEqual(calls, [("请问如何", True)])
                self.now += 1
                pipeline.notify_scheduler()
                await asyncio.wait_for(answered.wait(), 2)
                await pipeline.wait_for_idle()
                self.assertEqual(calls, [("请问如何", True), ("请问如何", False)])
            finally:
                await pipeline.stop()

    async def test_callbacks_resume_only_if_maintenance_leaves_their_epoch(self):
        for rollback in (True, False):
            with self.subTest(rollback=rollback), self._store() as store:
                loop = asyncio.get_running_loop()
                maintenance_started = asyncio.Event()
                release = threading.Event()
                sent = []
                dispatched = []
                clear = store.clear_operational_history

                def maintain():
                    loop.call_soon_threadsafe(maintenance_started.set)
                    if not release.wait(5):
                        raise TimeoutError("test did not release maintenance")
                    if rollback:
                        raise OSError("maintenance rolled back")
                    return clear()

                pipeline = SupportPipeline(
                    store, on_batch_flushed=lambda outcome: dispatched.append(outcome.event_seqs),
                    auto_reply_enabled=True,
                    send_text_fn=lambda reader, text: sent.append((reader, text)) or {"ok": True},
                )
                first = pipeline.ingest_sync(_text("first"))
                with patch.object(store, "clear_operational_history", side_effect=maintain):
                    maintenance = asyncio.create_task(pipeline.clear_operational_history())
                    callbacks = []
                    try:
                        await asyncio.wait_for(maintenance_started.wait(), 1)
                        self.now += 2
                        for payload in (_text("next"), _text("feedback", "建议二楼多加电源插座", reader="feedback")):
                            result = pipeline.ingest_sync(payload)
                            callbacks.append(asyncio.create_task(pipeline.process_ingest_side_effects(result, payload)))
                        await asyncio.sleep(0)
                        self.assertEqual(dispatched, [])
                        self.assertEqual(sent, [])
                    finally:
                        release.set()
                        if rollback:
                            with self.assertRaisesRegex(OSError, "maintenance rolled back"):
                                await asyncio.wait_for(maintenance, 1)
                        else:
                            await asyncio.wait_for(maintenance, 1)
                        await asyncio.wait_for(asyncio.gather(*callbacks), 1)

                self.assertEqual(dispatched, [(first.seq,)] if rollback else [])
                self.assertEqual(sent, [("feedback", FEEDBACK_RECEIVED_REPLY)] if rollback else [])
                self.assertEqual(store.pending_inbound_replies()[1], [])
                if rollback:
                    clear()

    async def test_late_preflush_cannot_be_overtaken_by_a_due_batch(self):
        with self._store(defer_case_routing_to_triage=True) as store:
            observed = []
            committed = []
            other_committed = asyncio.Event()

            def triage(outcome):
                if outcome.batch.merged_text == "后来的补充问题":
                    observed.append(store.get_latest_active_staff_case("lib", "reader") is not None)

            def commit(outcome, _plan):
                text = outcome.batch.merged_text
                if text == "第一条消息":
                    store.create_staff_case(account_id="lib", reader_id="reader", summary=text,
                                            source_batch_id=outcome.batch.batch_id)
                committed.append(text)
                if outcome.batch.reader_id == "other":
                    other_committed.set()

            pipeline = SupportPipeline(store, triage_fn=triage, commit_handler=commit, max_concurrent_triage=2)
            pipeline.ingest_sync(_text("first", "第一条消息"))
            self.now += 2
            second = _text("second", "后来的补充问题")
            delayed = pipeline.ingest_sync(second)
            pipeline.ingest_sync(_text("other", "另一个读者的问题", reader="other"))
            self.now += 2

            flush = asyncio.create_task(pipeline.flush_due_now())
            try:
                await asyncio.wait_for(other_committed.wait(), 1)
            finally:
                await asyncio.wait_for(pipeline.process_ingest_side_effects(delayed, second), 1)
                await asyncio.wait_for(flush, 1)
            await asyncio.wait_for(pipeline.flush_due_now(), 1)

            self.assertEqual(observed, [True])
            self.assertEqual([text for text in committed if text != "另一个读者的问题"], ["第一条消息", "后来的补充问题"])

    async def test_preflushed_batches_keep_order_when_callbacks_arrive_backwards(self):
        with self._store() as store:
            dispatched = []
            pipeline = SupportPipeline(store, on_batch_flushed=lambda outcome: dispatched.extend(outcome.event_seqs))
            first = pipeline.ingest_sync(_text("first"))
            self.now += 2
            second_payload = _text("second")
            second = pipeline.ingest_sync(second_payload)
            self.now += 2
            third_payload = _text("third")
            third = pipeline.ingest_sync(third_payload)

            newer = asyncio.create_task(pipeline.process_ingest_side_effects(third, third_payload))
            try:
                await asyncio.sleep(0)
                await asyncio.wait_for(pipeline.process_ingest_side_effects(second, second_payload), 1)
            finally:
                await asyncio.wait_for(newer, 1)
            self.assertEqual(dispatched, [first.seq, second.seq])

    async def test_later_deadline_uses_an_empty_slot_while_another_reader_blocks(self):
        with self._store() as store:
            started = asyncio.Queue()
            release_first = asyncio.get_running_loop().create_future()
            release_second = asyncio.get_running_loop().create_future()

            async def triage(outcome):
                reader = outcome.batch.reader_id
                started.put_nowait(reader)
                if reader == "first":
                    await release_first
                elif reader == "second":
                    await release_second

            pipeline = SupportPipeline(store, triage_fn=triage, max_concurrent_triage=2)
            await pipeline.start()
            try:
                pipeline.ingest_sync(_text("first", reader="first"))
                self.now += 1
                pipeline.ingest_sync(_text("second", reader="second"))
                pipeline.ingest_sync(_text("third", reader="third"))
                self.now += 1
                pipeline.notify_scheduler()
                self.assertEqual(await asyncio.wait_for(started.get(), 1), "first")
                self.now += 1
                pipeline.notify_scheduler()
                self.assertEqual(await asyncio.wait_for(started.get(), 1), "second")
                self.assertTrue(started.empty())
                release_second.set_result(None)
                self.assertEqual(await asyncio.wait_for(started.get(), 1), "third")
                self.assertFalse(release_first.done())
            finally:
                for release in (release_first, release_second):
                    if not release.done():
                        release.set_result(None)
                await pipeline.stop(drain_timeout_seconds=1)

    async def test_startup_shares_slots_across_pending_replies_and_batches(self):
        with self._store() as store:
            loop = asyncio.get_running_loop()
            send_started = asyncio.Event()
            release_send = threading.Event()
            started = asyncio.Queue()
            release_flushed = loop.create_future()
            sent = []

            def send(reader, _text):
                loop.call_soon_threadsafe(send_started.set)
                if not release_send.wait(5):
                    raise TimeoutError("test did not release send")
                sent.append(reader)
                return {"ok": True}

            async def triage(outcome):
                reader = outcome.batch.reader_id
                started.put_nowait(reader)
                if reader == "flushed":
                    await release_flushed

            pipeline = SupportPipeline(store, triage_fn=triage, commit_handler=lambda *_: None,
                                       auto_reply_enabled=True, send_text_fn=send, max_concurrent_triage=2)
            replied = pipeline.ingest_sync(_text("pending", reader="pending"))
            store.flush_batch(replied.batch.batch_id)
            store.record_triage_run(
                batch_id=replied.batch.batch_id, account_id="lib", reader_id="pending", generation=1,
                clarified_already=False, stage_path="exact_alias", reply_preview="早上八点开门。",
                outbound=("preset_exact", replied.batch.batch_id, replied.seq),
            )
            flushed = pipeline.ingest_sync(_text("flushed", reader="flushed"))
            store.flush_batch(flushed.batch.batch_id)
            pipeline.ingest_sync(_text("open", reader="open"))
            pipeline.ingest_sync(_text("followup", reader="pending"))
            self.now += 2

            startup = asyncio.create_task(pipeline.start())
            try:
                await asyncio.wait_for(send_started.wait(), 1)
                self.assertEqual(await asyncio.wait_for(started.get(), 1), "flushed")
                self.assertTrue(started.empty())
                release_flushed.set_result(None)
                self.assertEqual(await asyncio.wait_for(started.get(), 1), "open")
                self.assertEqual(sent, [])
                release_send.set()
                self.assertEqual(await asyncio.wait_for(started.get(), 1), "pending")
                self.assertEqual(sent, ["pending"])
            finally:
                release_send.set()
                if not release_flushed.done():
                    release_flushed.set_result(None)
                try:
                    recovered = await asyncio.wait_for(startup, 1)
                finally:
                    await pipeline.stop(drain_timeout_seconds=1)
            self.assertCountEqual([outcome.batch.reader_id for outcome in recovered], ["flushed", "open", "pending"])

    async def test_live_preflush_waits_for_older_startup_reply_without_blocking_another_reader(self):
        with self._store() as store:
            loop = asyncio.get_running_loop()
            send_started = asyncio.Event()
            release_send = threading.Event()
            prior_status = []
            committed = []

            def send(_reader, _text):
                loop.call_soon_threadsafe(send_started.set)
                if not release_send.wait(5):
                    raise TimeoutError("test did not release startup send")
                return {"ok": True}

            def triage(outcome):
                if outcome.batch.reader_id == "reader":
                    [reply] = store.list_outbound_replies()
                    prior_status.append(reply["status"])

            pipeline = SupportPipeline(
                store, triage_fn=triage, commit_handler=lambda outcome, _plan: committed.extend(outcome.event_seqs),
                auto_reply_enabled=True, send_text_fn=send, max_concurrent_triage=2,
            )
            old = pipeline.ingest_sync(_text("old"))
            store.flush_batch(old.batch.batch_id)
            store.record_triage_run(
                batch_id=old.batch.batch_id, account_id="lib", reader_id="reader", generation=old.batch.generation,
                clarified_already=False, stage_path="exact_alias", reply_preview="早上八点开门。",
                outbound=("preset_exact", old.batch.batch_id, old.seq),
            )

            callback = None
            try:
                await pipeline.start(wait_for_recovery=False)
                await asyncio.wait_for(send_started.wait(), 1)
                live = pipeline.ingest_sync(_text("live"))
                other = pipeline.ingest_sync(_text("other", reader="other"))
                self.now += 2
                same_payload = _text("followup")
                other_payload = _text("other-followup", reader="other")
                same = pipeline.ingest_sync(same_payload)
                independent = pipeline.ingest_sync(other_payload)
                callback = asyncio.create_task(pipeline.process_ingest_side_effects(same, same_payload))
                await asyncio.sleep(0)
                await asyncio.wait_for(pipeline.process_ingest_side_effects(independent, other_payload), 1)
                self.assertEqual(committed, [other.seq])
                release_send.set()
                await asyncio.wait_for(callback, 1)
                self.assertEqual(prior_status, ["sent"])
                self.assertEqual(committed, [other.seq, live.seq])
            finally:
                release_send.set()
                if callback is not None:
                    await asyncio.wait_for(callback, 1)
                await pipeline.stop(drain_timeout_seconds=1)

    async def test_immediate_recovery_keeps_older_flush_or_reply_ahead_of_later_work(self):
        for pending_reply in (False, True):
            with self.subTest(pending_reply=pending_reply), SupportStore(
                self.db_path.with_name(f"{pending_reply}.sqlite"), clock=lambda: self.now, merge_enabled=False,
            ) as store:
                loop = asyncio.get_running_loop()
                prior_started = asyncio.Event()
                prior_done = asyncio.Event()
                other_done = asyncio.Event()
                release_triage = asyncio.Event()
                release_send = threading.Event()
                later_saw_prior = []

                def send(_reader, _text):
                    loop.call_soon_threadsafe(prior_started.set)
                    if not release_send.wait(5):
                        raise TimeoutError("test did not release startup send")
                    loop.call_soon_threadsafe(prior_done.set)
                    return {"ok": True}

                async def triage(outcome):
                    if outcome.batch.batch_id == old.batch.batch_id:
                        prior_started.set()
                        await release_triage.wait()
                        prior_done.set()
                    elif outcome.batch.reader_id == "reader":
                        later_saw_prior.append(prior_done.is_set())
                    else:
                        other_done.set()

                pipeline = SupportPipeline(
                    store, triage_fn=triage, commit_handler=lambda *_: None,
                    auto_reply_enabled=True, send_text_fn=send, max_concurrent_triage=2,
                )
                old = pipeline.ingest_sync(_text("old"))
                store.commit_batch_generation(old.batch.batch_id, old.batch.generation, route_stage="ready_for_triage")
                if pending_reply:
                    store.record_triage_run(
                        batch_id=old.batch.batch_id, account_id="lib", reader_id="reader", generation=old.batch.generation,
                        clarified_already=False, stage_path="exact_alias", reply_preview="早上八点开门。",
                        outbound=("preset_exact", old.batch.batch_id, old.seq),
                    )
                pipeline.ingest_sync(_text("later"))
                pipeline.ingest_sync(_text("other", reader="other"))

                try:
                    await pipeline.start(wait_for_recovery=False)
                    await asyncio.wait_for(prior_started.wait(), 1)
                    await asyncio.wait_for(other_done.wait(), 1)
                    self.assertEqual(later_saw_prior, [])
                    release_triage.set()
                    release_send.set()
                    await pipeline.wait_for_idle(timeout=1)
                    self.assertEqual(later_saw_prior, [True])
                finally:
                    release_triage.set()
                    release_send.set()
                    await pipeline.stop(drain_timeout_seconds=1)

    async def test_relay_ready_and_dispatches_new_reader_during_startup_recovery(self):
        with self._store() as store:
            old = SupportPipeline(store).ingest_sync(_text("old", reader="old"))
            store.flush_batch(old.batch.batch_id)
        root = self.db_path.parent
        ready = asyncio.Event()
        stopped = asyncio.Event()
        old_started = asyncio.Event()
        new_started = asyncio.Event()
        release = asyncio.get_running_loop().create_future()

        async def triage(_responder, outcome):
            if outcome.batch.reader_id == "old":
                old_started.set()
                await release
            else:
                new_started.set()

        async def commit(_responder, *_args, **_kwargs):
            pass

        async def serve():
            async with relay_receiver._lifespan(relay_receiver.app):
                ready.set()
                await stopped.wait()

        with (
            patch.multiple(
                relay_receiver, _LOG_PATH=root / "relay.jsonl", _SUPPORT_DB_PATH_RAW=str(self.db_path),
                _SUPPORT_CORPUS_DIR_RAW=str(root / "static"), _SUPPORT_TIER2_ENABLED=False,
                _SUPPORT_MONITOR_ENABLED=False, _SUPPORT_AUTO_REPLY_ENABLED=False, _SUPPORT_MERGE_ENABLED=True,
                _SUPPORT_MAX_CONCURRENT_TRIAGE=2, _SUPPORT_QUIET_SECONDS=2,
                _INGEST_TOKEN="synthetic-ingest-token", _CLOUD_EXPECTED_SOURCE="", _CLOUD_EXPECTED_ENV="",
                _CLOUD_EXPECTED_APPID="", _DIRECT_ECHO_TEXT="", _CLOUD_ECHO_TEXT="",
            ),
            patch.dict(os.environ, {
                "SUPPORT_SEED_ASSETS_DIR": str(root / "empty-seed"),
                "SUPPORT_MODELS_CONFIG_PATH": str(root / "models.json"),
            }),
            patch.object(relay_receiver, "datetime", wraps=datetime) as clock,
            patch.object(relay_receiver, "SupportStore", new=lambda path, **kwargs: SupportStore(
                path, clock=lambda: self.now, **kwargs,
            )),
            patch.object(relay_receiver.SupportResponder, "triage", new=triage),
            patch.object(relay_receiver.SupportResponder, "apply_committed_plan", new=commit),
        ):
            clock.now.side_effect = lambda tz=None: datetime.fromtimestamp(self.now, tz)
            service = asyncio.create_task(serve())
            try:
                await asyncio.wait_for(old_started.wait(), 1)
                await asyncio.wait_for(ready.wait(), 1)
                status, body = await _async_asgi_request(
                    relay_receiver.app, "POST", "/relay/wechat",
                    headers={"authorization": "Bearer synthetic-ingest-token", "content-type": "application/json"},
                    body=json.dumps(_text("new", reader="new")).encode(),
                )
                self.assertEqual(status, 200)
                self.assertTrue(json.loads(body)["accepted"])
                pipeline = relay_receiver.app.state.support_pipeline
                self.now += 2
                pipeline.notify_scheduler()
                await asyncio.wait_for(new_started.wait(), 1)
                self.assertFalse(release.done())
                idle = asyncio.create_task(pipeline.wait_for_idle())
                await asyncio.sleep(0)
                self.assertFalse(idle.done())
                release.set_result(None)
                await asyncio.wait_for(idle, 1)
            finally:
                if not release.done():
                    release.set_result(None)
                stopped.set()
                await asyncio.wait_for(service, 2)
