from __future__ import annotations

import asyncio
import threading
import time
from typing import Any
import unittest
from unittest.mock import patch
from support_backend import SupportPipeline, SupportStore
from support_backend.filters import FilterDecision

if __package__:
    from tests._history_maintenance_fixtures import (
        _HistoryMaintenanceStoreTestsSupport,
        _seed_full_store,
    )
else:
    from _history_maintenance_fixtures import (
        _HistoryMaintenanceStoreTestsSupport,
        _seed_full_store,
    )

class HistoryMaintenanceStoreTestsPurgeAndDispatch(_HistoryMaintenanceStoreTestsSupport):
    def test_purge_expired_events_holds_lock_during_media_delete_against_restore(self) -> None:
        now = [1_760_000_000.0]
        png_bytes = b"\x89PNG\r\n\x1a\n" + b"P" * 40
        store = SupportStore(
            self.root / "r5_02_purge_restore.sqlite",
            retention_seconds=10.0,
            clock=lambda: now[0],
        )
        try:
            assert store.media_store is not None
            stored = store.media_store.save_bytes(png_bytes)
            att_id = store.create_outbound_image_attachment(
                account_id="official-acct",
                reader_id="openid-r502",
                mime_type=stored.mime_type,
                byte_size=stored.byte_size,
                storage_name=stored.storage_name,
                sha256=stored.sha256,
                fetch_status="ready",
            )
            backup_path = self.root / "r5_02_backup.sqlite"
            store.export_sqlite_backup(backup_path)

            # Expire the attachment so purge_expired_events deletes the DB row and unlinks stored.storage_name
            now[0] += 20.0

            restore_started = threading.Event()
            restore_completed = threading.Event()
            restore_errors: list[BaseException] = []
            restore_threads: list[threading.Thread] = []
            completed_during_delete = [False]
            orig_delete_files = store.media_store.delete_files

            def _spawn_restore() -> None:
                restore_started.set()
                try:
                    store.restore_from_sqlite(
                        backup_path,
                        media_files={stored.storage_name: png_bytes},
                        sync_media=True,
                    )
                except BaseException as exc:  # pragma: no cover - surfaced by assertion below
                    restore_errors.append(exc)
                finally:
                    restore_completed.set()

            def _hooked_delete_files(storage_names: Any) -> int:
                t = threading.Thread(target=_spawn_restore)
                restore_threads.append(t)
                t.start()
                restore_started.wait(timeout=5.0)
                completed_during_delete[0] = restore_completed.wait(timeout=0.15)
                return orig_delete_files(storage_names)

            with patch.object(store.media_store, "delete_files", side_effect=_hooked_delete_files):
                store.purge_expired_events()

            for t in restore_threads:
                t.join(timeout=5.0)

            self.assertEqual(len(restore_threads), 1)
            self.assertEqual(restore_errors, [])
            self.assertFalse(completed_during_delete[0])

            restored_att = store.get_media_attachment(att_id)
            assert restored_att is not None
            self.assertEqual(restored_att["fetch_status"], "ready")
            self.assertEqual(restored_att["storage_name"], stored.storage_name)
            self.assertTrue(store.media_store.exists(stored.storage_name))
            self.assertEqual(store.media_store.read_bytes(stored.storage_name), png_bytes)
        finally:
            store.close()

    def test_clear_and_restore_cancel_mid_dispatch_do_not_spawn_promoted_queued_batch(self) -> None:
        async def _run_case(mode: str) -> None:
            case_store = SupportStore(
                self.root / f"promoted_cancel_{mode}.sqlite",
                merge_enabled=False,
                max_preempts=0,
            )
            backup_path = self.root / f"promoted_backup_{mode}.sqlite"
            backup_counts: dict[str, int] = {}
            if mode == "restore":
                b_src = SupportStore(
                    self.root / f"promoted_backup_src_{mode}.sqlite",
                    merge_enabled=False,
                    max_preempts=0,
                )
                try:
                    b_src.ingest_event(
                        {
                            "to_user": "official-acct",
                            "from_user": "openid-backup-only",
                            "msg_type": "text",
                            "msg_id": "msg-backup-1",
                            "content": "备份里的历史问题",
                        },
                        FilterDecision(category="question", reason="normal", normalized_text="备份里的历史问题"),
                    )
                    backup_counts = b_src.export_sqlite_backup(backup_path)
                finally:
                    b_src.close()

            triage1_entered = asyncio.Event()
            release_triage1 = asyncio.Event()
            dispatch1_entered = asyncio.Event()
            release_dispatch1 = asyncio.Event()
            batch2_triaged: list[str] = []
            sent_replies: list[tuple[str, str]] = []

            async def staged_triage(outcome: Any) -> str:
                text = outcome.batch.merged_text or ""
                if text == "第一条在途消息":
                    triage1_entered.set()
                    await release_triage1.wait()
                else:
                    batch2_triaged.append(text)
                return text

            async def staged_commit(outcome: Any, plan: Any) -> None:
                if plan == "第一条在途消息":
                    dispatch1_entered.set()
                    await release_dispatch1.wait()
                    return
                await pipeline.deliver_reply(
                    account_id=outcome.batch.account_id,
                    reader_id=outcome.batch.reader_id,
                    trigger_kind="tier2_short",
                    trigger_ref_id=outcome.batch.batch_id,
                    content=f"回复：{plan}",
                    batch_id=outcome.batch.batch_id,
                )
                case_store.record_triage_run(
                    batch_id=outcome.batch.batch_id,
                    account_id=outcome.batch.account_id,
                    reader_id=outcome.batch.reader_id,
                    generation=outcome.batch.generation,
                    clarified_already=False,
                    stage_path="tier2_short",
                )
                case_store.create_staff_case(
                    account_id=outcome.batch.account_id,
                    reader_id=outcome.batch.reader_id,
                    summary=str(plan),
                    latest_message=str(plan),
                    source_batch_id=outcome.batch.batch_id,
                )

            pipeline = SupportPipeline(
                case_store,
                send_text_fn=lambda rid, txt: (
                    sent_replies.append((rid, txt)) or {"ok": True, "errcode": 0, "errmsg": "ok"}
                ),
                auto_reply_enabled=True,
                triage_fn=staged_triage,
                commit_handler=staged_commit,
                purge_interval_seconds=0.0,
                stale_recovery_interval_seconds=0.0,
            )
            await pipeline.start()
            try:
                p1 = {
                    "to_user": "official-acct",
                    "from_user": "openid-r501",
                    "msg_type": "text",
                    "msg_id": f"msg-r501-{mode}-1",
                    "content": "第一条在途消息",
                }
                p2 = {
                    "to_user": "official-acct",
                    "from_user": "openid-r501",
                    "msg_type": "text",
                    "msg_id": f"msg-r501-{mode}-2",
                    "content": "第二条排队消息",
                }
                r1 = pipeline.ingest_sync(p1)
                await pipeline.process_ingest_side_effects(r1, p1)
                await asyncio.wait_for(triage1_entered.wait(), timeout=2.0)

                r2 = pipeline.ingest_sync(p2)
                assert r2.batch is not None
                self.assertEqual(r2.batch.status, "queued")
                await pipeline.process_ingest_side_effects(r2, p2)

                release_triage1.set()
                await asyncio.wait_for(dispatch1_entered.wait(), timeout=2.0)
                batch2_after_promote = case_store.get_batch(r2.batch.batch_id)
                assert batch2_after_promote is not None
                self.assertEqual(batch2_after_promote.status, "processing")
                self.assertIn(r2.batch.batch_id, pipeline._pending_promoted_batches)

                if mode == "clear":
                    orig_clear = case_store.clear_operational_history

                    def _slow_clear() -> dict[str, int]:
                        time.sleep(0.05)
                        return orig_clear()

                    with patch.object(case_store, "clear_operational_history", side_effect=_slow_clear):
                        await pipeline.clear_operational_history()
                elif mode == "restore":
                    orig_restore = case_store.restore_from_sqlite

                    def _slow_restore(*args: Any, **kwargs: Any) -> dict[str, int]:
                        time.sleep(0.05)
                        return orig_restore(*args, **kwargs)

                    with patch.object(case_store, "restore_from_sqlite", side_effect=_slow_restore):
                        await pipeline.restore_from_sqlite(backup_path)
                else:
                    await asyncio.to_thread(case_store.clear_operational_history)
                    release_dispatch1.set()
                    await pipeline.wait_for_idle(timeout=2.0)

                await asyncio.sleep(0.05)
                self.assertEqual(batch2_triaged, [], f"mode={mode}: promoted batch must not run")
                self.assertEqual(sent_replies, [], f"mode={mode}: promoted batch must not send WeChat reply")
                self.assertEqual(pipeline._active_tasks, {})
                self.assertEqual(pipeline._draining_tasks, set())
                self.assertEqual(pipeline._pending_promoted_batches, set())
                promoted_logs = [
                    item
                    for item in case_store.query_system_logs(limit=200)["items"]
                    if item.event == "batch.queued_promoted"
                ]
                self.assertEqual(promoted_logs, [], f"mode={mode}: must not log batch.queued_promoted")
                if mode in ("clear", "direct_clear"):
                    self.assertEqual(sum(case_store.history_table_counts().values()), 0)
                else:
                    self.assertEqual(case_store.history_table_counts(), backup_counts)
            finally:
                await pipeline.stop()
                case_store.close()

        for case_mode in ("clear", "restore", "direct_clear"):
            with self.subTest(mode=case_mode):
                asyncio.run(_run_case(case_mode))

    def test_cancel_inflight_tasks_cancels_tasks_spawned_during_cancellation(self) -> None:
        _seed_full_store(self.store)
        pipeline = SupportPipeline(self.store)

        async def _run() -> None:
            parent_started = asyncio.Event()
            child_completed = [False]
            child_holder: list[asyncio.Task[None]] = []

            async def _child() -> None:
                await asyncio.sleep(0.02)
                child_completed[0] = True

            async def _parent() -> None:
                parent_started.set()
                try:
                    await asyncio.sleep(60)
                finally:
                    child_task = asyncio.create_task(_child())
                    child_holder.append(child_task)
                    pipeline._active_tasks[1002] = (1, child_task)

            parent_task = asyncio.create_task(_parent())
            await parent_started.wait()
            pipeline._active_tasks[1001] = (1, parent_task)

            await pipeline.clear_operational_history()
            await asyncio.sleep(0.05)

            self.assertTrue(parent_task.cancelled())
            self.assertEqual(len(child_holder), 1)
            self.assertTrue(child_holder[0].cancelled())
            self.assertFalse(child_completed[0])
            self.assertEqual(pipeline._active_tasks, {})
            self.assertEqual(pipeline._draining_tasks, set())

        asyncio.run(_run())

if __name__ == "__main__":
    unittest.main()
