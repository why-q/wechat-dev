from __future__ import annotations

import asyncio
from pathlib import Path
import tempfile
import unittest
from support_backend.db import SupportStore
from support_backend.pipeline import SupportPipeline
from support_backend.rag_pipeline import RagPromotionManager
from support_backend.runtime_logs import attach_log_store, detach_log_store

if __package__:
    from tests._logs_instrumentation_fixtures import (
        _FakeClock,
        _LogsInstrumentationFlowTestsSupport,
    )
else:
    from _logs_instrumentation_fixtures import (
        _FakeClock,
        _LogsInstrumentationFlowTestsSupport,
    )

class LogsInstrumentationFlowTestsRagAndMaintenance(_LogsInstrumentationFlowTestsSupport):
    def test_rag_pipeline_logs_promote_rebuild_and_corrupt_manifest(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            store = SupportStore(root / "support.db")
            attach_log_store(store)
            try:
                corpus_dir = root / "corpus"
                dyn_dir = root / "dyn_corpus"
                idx_dir = root / "runtime_idx"
                staged_dir = root / "staged"
                for d in (corpus_dir, dyn_dir, idx_dir, staged_dir):
                    d.mkdir(parents=True, exist_ok=True)
                (staged_dir / "notice.md").write_text(
                    "---\ntitle: 寒假开馆安排\nsource: https://mp.weixin.qq.com/s/winter\n---\n\n寒假期间桑浦山校区图书馆每日 08:30-17:30 开放阅览室。\n",
                    encoding="utf-8",
                )

                mgr = RagPromotionManager(
                    corpus_dir=corpus_dir,
                    dynamic_corpus_dir=dyn_dir,
                    runtime_index_dir=idx_dir,
                    staged_dir=staged_dir,
                    build_index_fn=lambda **kw: (1, 3),
                    reload_index_fn=lambda path: True,
                )
                outcome = mgr.promote_staged_files(
                    ["notice.md"],
                    target="tier2",
                    actor="admin",
                    store=store,
                    synchronous_rebuild=True,
                )
                self.assertTrue(outcome.ok)

                # Trigger failing rebuild
                fail_mgr = RagPromotionManager(
                    corpus_dir=corpus_dir,
                    dynamic_corpus_dir=dyn_dir,
                    runtime_index_dir=idx_dir,
                    staged_dir=staged_dir,
                    build_index_fn=lambda **kw: (_ for _ in ()).throw(RuntimeError("embed_down")),
                )
                fail_mgr.trigger_index_rebuild(reason="manual_test", synchronous=True)

                # Corrupt manifest
                (staged_dir / "manifest.json").write_text("{bad-json", encoding="utf-8")
                corrupt_out = mgr.promote_staged_files(["notice.md"], target="background", actor="admin", store=store)
                self.assertFalse(corrupt_out.ok)

                rag_logs = store.query_system_logs(component="rag", order="asc")["items"]
                rag_events = {x.event: x for x in rag_logs}
                self.assertIn("rag.rebuild_start", rag_events)
                self.assertIn("rag.rebuild_ok", rag_events)
                self.assertEqual(rag_events["rag.rebuild_ok"].flow_stage, "知识库 → 索引热重载完成")
                self.assertIn("rag.promoted", rag_events)
                self.assertEqual(rag_events["rag.promoted"].flow_stage, "知识库 → 暂存文档分流")
                self.assertIn("rag.rebuild_failed", rag_events)
                self.assertEqual(rag_events["rag.rebuild_failed"].level, "error")
                self.assertIn("rag.manifest_corrupt", rag_events)
                self.assertEqual(rag_events["rag.manifest_corrupt"].level, "error")
            finally:
                detach_log_store(store)
                store.close()

    def test_maintenance_purge_cleans_expired_system_logs(self) -> None:
        clock = _FakeClock()
        with tempfile.TemporaryDirectory() as tmpdir:
            store = SupportStore(Path(tmpdir) / "support.db", clock=clock)
            try:
                now = clock()
                store.record_system_log(
                    level="debug",
                    component="tier2",
                    event="old.debug",
                    summary="expired debug",
                    created_at_epoch=now - 4 * 86400,
                )
                store.record_system_log(
                    level="debug",
                    component="tier2",
                    event="fresh.debug",
                    summary="fresh debug",
                    created_at_epoch=now - 1 * 86400,
                )
                store.record_system_log(
                    level="info",
                    component="relay",
                    event="old.info",
                    summary="expired info",
                    created_at_epoch=now - 8 * 86400,
                )
                store.record_system_log(
                    level="info",
                    component="relay",
                    event="fresh.info",
                    summary="fresh info",
                    created_at_epoch=now - 2 * 86400,
                )

                pipeline = SupportPipeline(
                    store,
                    log_retention_seconds=7 * 86400.0,
                    log_debug_retention_seconds=3 * 86400.0,
                    log_max_rows=50000,
                )
                asyncio.run(pipeline.purge_expired_now())

                remaining = store.query_system_logs(limit=50, now_epoch=now)["items"]
                remaining_events = {x.event for x in remaining}
                self.assertNotIn("old.debug", remaining_events)
                self.assertNotIn("old.info", remaining_events)
                self.assertIn("fresh.debug", remaining_events)
                self.assertIn("fresh.info", remaining_events)
                self.assertIn("maintenance.purged", remaining_events)
                purged_entry = [x for x in remaining if x.event == "maintenance.purged"][0]
                self.assertEqual(purged_entry.detail["purged_logs"], 2)
            finally:
                store.close()

if __name__ == "__main__":
    unittest.main()
