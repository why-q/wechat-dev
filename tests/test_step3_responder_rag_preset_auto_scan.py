from __future__ import annotations

import asyncio
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from support_backend import (
    PresetCatalog,
    SupportPipeline,
    SupportResponder,
    SupportStore,
    Tier2Result,
    normalize_alias_text,
)
from support_backend.templates import SYSTEM_TEMPLATE_MAP

if __package__:
    from tests._step3_responder_fixtures import (
        FakeTier2Responder,
        _commit_ready_for_triage,
    )
else:
    from _step3_responder_fixtures import (
        FakeTier2Responder,
        _commit_ready_for_triage,
    )

class RagPresetAutoScanTests(unittest.TestCase):
    """Tier 2 (RAG) auto-replies can sediment 1. preset drafts when opted in."""

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmpdir.name)
        self.db_path = self.root / "rag_scan.db"
        self.catalog = PresetCatalog.from_corpus_dir(Path("rag-poc/corpus"))

    def tearDown(self):
        self.tmpdir.cleanup()

    @staticmethod
    def _fake_tier2(question: str, ctx: str, allow_clarify: bool) -> Tier2Result:
        return Tier2Result(
            outcome="answered",
            reply_text="东海岸静音舱请通过图书馆空间预约系统提前一天预约，凭校园卡刷卡进入。",
            short_conclusion="通过空间预约系统预约。",
            source_url="https://www.lib.stu.edu.cn/article-11.html",
            section_title="空间预约",
        )

    def _build_router(self, *, on_call=None, payload_fn=None):
        from support_backend.llm_client import UnifiedModelRouter
        from support_backend.model_config import SLOT_PRESET_WORKFLOW, ModelRegistry

        reg = ModelRegistry(self.root / "rag_scan_models.json", env={})
        reg.upsert_provider(
            provider_id="p_chat",
            name="Mock Chat",
            protocol="openai_chat",
            base_url="https://mock.example.com/v1",
            api_key="sk-mock-key-1234",
            enabled=True,
        )
        reg.upsert_model(
            {
                "id": "m_preset",
                "name": "Preset Model",
                "provider_id": "p_chat",
                "model_name": "mock-preset-llm",
                "capabilities": ["chat"],
                "enabled": True,
            }
        )
        reg.update_slots({SLOT_PRESET_WORKFLOW: {"primary": "m_preset", "fallbacks": []}})
        calls: list[str] = []

        def fake_chat_caller(*args, **kwargs) -> str:
            calls.append("called")
            if on_call is not None:
                on_call(*args, **kwargs)
            payload = (
                payload_fn(*args, **kwargs)
                if payload_fn is not None
                else {
                    "should_create_draft": True,
                    "mode": "create",
                    "target_preset_id": "",
                    "preset_id": "preset_east_coast_quiet_room",
                    "title": "东海岸静音舱预约",
                    "aliases": ["东海岸静音舱", "静音舱预约"],
                    "applicability": "适用于咨询东海岸校区静音舱预约方式。",
                    "body": "东海岸静音舱请通过图书馆空间预约系统提前一天预约，凭校园卡刷卡进入。",
                    "note": "RAG 自动命中沉淀",
                }
            )
            return json.dumps(payload, ensure_ascii=False)

        return UnifiedModelRouter(reg, chat_caller=fake_chat_caller), calls

    async def _drive_one_hit(self, pipeline, msg_id: str, reader: str, text: str) -> None:
        payload = {
            "to_user": "gh_lib",
            "from_user": reader,
            "msg_type": "text",
            "msg_id": msg_id,
            "content": text,
        }
        res = pipeline.ingest_sync(payload)
        await pipeline.process_ingest_side_effects(res, payload)

    def _scenario(self, *, enabled: bool, texts: list[tuple[str, str]]) -> list[str]:
        router, calls = self._build_router()
        store = SupportStore(self.db_path, merge_enabled=False)
        responder = SupportResponder(
            store=store,
            preset_catalog=self.catalog,
            knowledge_responder=FakeTier2Responder(self._fake_tier2),
            model_router=router,
            rag_preset_scan_enabled=enabled,
        )
        pipeline = SupportPipeline(store, auto_reply_enabled=False, triage_fn=responder.triage)
        pipeline.commit_handler = lambda outcome, plan: responder.apply_committed_plan(
            outcome, plan, deliver_reply_fn=pipeline.deliver_reply
        )

        async def scenario():
            await pipeline.start()
            try:
                for msg_id, text in texts:
                    await self._drive_one_hit(pipeline, msg_id, f"o_{msg_id}", text)
                await pipeline.wait_for_idle(timeout=2.0)
            finally:
                await pipeline.stop()
                store.close()

        asyncio.run(scenario())
        return calls

    def test_rag_hit_with_flag_creates_single_rag_auto_draft(self):
        calls = self._scenario(enabled=True, texts=[("r1", "东海岸静音舱怎么预约？开放到几点？")])
        self.assertEqual(len(calls), 1)
        verify = SupportStore(self.db_path, merge_enabled=False)
        try:
            drafts = verify.list_preset_drafts(status="draft", limit=50)
            self.assertEqual(len(drafts), 1)
            self.assertEqual(drafts[0]["created_by"], "rag_auto")
            self.assertEqual(drafts[0]["preset_id"], "preset_east_coast_quiet_room")
            self.assertIn("RAG 自动命中", drafts[0]["ai_generation_note"])
        finally:
            verify.close()

    def test_rag_hit_dedupes_repeated_question(self):
        calls = self._scenario(
            enabled=True,
            texts=[("r1", "东海岸静音舱怎么预约？开放到几点？"), ("r2", "东海岸静音舱怎么预约？开放到几点？")],
        )
        self.assertEqual(len(calls), 1)
        verify = SupportStore(self.db_path, merge_enabled=False)
        try:
            self.assertEqual(len(verify.list_preset_drafts(status="draft", limit=50)), 1)
        finally:
            verify.close()

    def test_rag_hit_flag_off_creates_no_draft(self):
        calls = self._scenario(enabled=False, texts=[("r1", "东海岸静音舱怎么预约？开放到几点？")])
        self.assertEqual(calls, [])
        verify = SupportStore(self.db_path, merge_enabled=False)
        try:
            self.assertEqual(verify.list_preset_drafts(status="draft", limit=50), [])
        finally:
            verify.close()

    def test_tier2_preset_scan_receives_raw_answer_after_outbound_footer(self):
        from support_backend.filters import classify_message
        from support_backend.responder import TriagePlan
        from support_backend.schema import FlushOutcome

        store = SupportStore(self.db_path, merge_enabled=False)
        try:
            question = "东海岸静音舱怎么预约？开放到几点？"
            payload = {"to_user": "gh_lib", "from_user": "o_scan_footer", "msg_type": "text", "msg_id": "scan-footer", "content": question}
            event = store.ingest_event(payload, classify_message("text", question))
            self.assertIsNotNone(event.batch)
            outcome = FlushOutcome(batch=event.batch, event_seqs=(event.seq,), route_stage="ready_for_triage")
            responder = SupportResponder(
                store=store,
                preset_catalog=self.catalog,
                rag_preset_scan_enabled=True,
            )
            responder.auto_learn_enabled = False
            raw_answer = "东海岸静音舱需提前预约。"
            delivered: list[dict[str, object]] = []
            scanned: list[dict[str, object]] = []

            async def fake_deliver(**kwargs):
                delivered.append(kwargs)
                return 1

            with patch.object(responder, "_schedule_rag_preset_scan", side_effect=lambda **kwargs: scanned.append(kwargs)):
                asyncio.run(
                    responder.apply_committed_plan(
                        _commit_ready_for_triage(store, outcome),
                        TriagePlan(
                            stage_path="tier2_short",
                            clarified_already=False,
                            combined_question=question,
                            reply_text=raw_answer,
                        ),
                        deliver_reply_fn=fake_deliver,
                    )
                )

            self.assertEqual(delivered[0]["content"], raw_answer + "\n\n" + SYSTEM_TEMPLATE_MAP["ai_disclosure"].default_body)
            self.assertEqual(scanned[0]["reply_text"], raw_answer)
        finally:
            store.close()

    def test_disclosure_reload_and_fixed_reply_boundary(self):
        from support_backend.filters import classify_message
        from support_backend.responder import TriagePlan
        from support_backend.schema import FlushOutcome
        from support_backend.templates import write_template_file

        store = SupportStore(self.db_path, merge_enabled=False)
        try:
            templates_dir = self.root / "templates"
            responder = SupportResponder(store=store, preset_catalog=self.catalog, templates_dir=templates_dir)
            responder.auto_learn_enabled = False
            footer = "新提" * 100
            write_template_file(templates_dir, template_id="ai_disclosure", title="AI 答复提示", body=footer)
            responder.reload_templates()
            delivered = []

            async def deliver(**kwargs):
                delivered.append(kwargs["content"])
                return 1

            for index, stage in enumerate(("tier2_short", "exact_alias")):
                question = f"测试问题{index}"
                payload = {"to_user": "gh_lib", "from_user": f"reader{index}", "msg_type": "text",
                           "msg_id": f"footer{index}", "content": question}
                event = store.ingest_event(payload, classify_message("text", question))
                outcome = FlushOutcome(batch=event.batch, event_seqs=(event.seq,), route_stage="ready_for_triage")
                asyncio.run(responder.apply_committed_plan(
                    _commit_ready_for_triage(store, outcome),
                    TriagePlan(stage_path=stage, clarified_already=False, combined_question=question,
                               reply_text="答" * 1000 if index == 0 else "固定回复"),
                    deliver_reply_fn=deliver,
                ))
            self.assertTrue(delivered[0].endswith("\n\n" + footer))
            self.assertTrue(delivered[0].startswith("答"))
            self.assertLessEqual(len(delivered[0].encode("utf-8")), 1800)
            self.assertEqual(delivered[1], "固定回复")
        finally:
            store.close()

    def test_rag_preset_scan_runs_after_delivery_and_survives_blocked_cancel_on_shutdown(self):
        events: list[str] = []
        scan_entered = threading.Event()
        scan_release = threading.Event()

        def slow_scan(*_args, **_kwargs) -> None:
            events.append("scan_entered")
            scan_entered.set()
            scan_release.wait(timeout=5.0)

        router, calls = self._build_router(on_call=slow_scan)
        store = SupportStore(self.db_path, merge_enabled=False)
        sent: list[tuple[str, str]] = []

        def fake_send(reader_id: str, content: str) -> dict:
            events.append("delivered")
            sent.append((reader_id, content))
            return {"ok": True, "errcode": 0, "errmsg": "ok", "duration_ms": 5}

        responder = SupportResponder(
            store=store,
            preset_catalog=self.catalog,
            knowledge_responder=FakeTier2Responder(self._fake_tier2),
            model_router=router,
            rag_preset_scan_enabled=True,
        )
        pipeline = SupportPipeline(
            store,
            send_text_fn=fake_send,
            auto_reply_enabled=True,
            triage_fn=responder.triage,
        )
        pipeline.commit_handler = lambda outcome, plan: responder.apply_committed_plan(
            outcome, plan, deliver_reply_fn=pipeline.deliver_reply
        )

        async def scenario() -> float:
            await pipeline.start()
            try:
                await self._drive_one_hit(pipeline, "r_block", "o_block", "东海岸静音舱怎么预约？开放到几点？")
                # Delivery and immediate task finish promptly even while preset scan is still blocked.
                await pipeline.wait_for_idle(timeout=1.0)
                self.assertEqual(len(sent), 1)
                self.assertEqual(sent[0][0], "o_block")
                self.assertTrue(await asyncio.to_thread(scan_entered.wait, 1.0))
                self.assertEqual(events[:2], ["delivered", "scan_entered"])

                t0 = time.monotonic()
                await pipeline.stop(drain_timeout_seconds=0.05)
                return time.monotonic() - t0
            finally:
                scan_release.set()
                await pipeline.stop(drain_timeout_seconds=0.05)
                store.close()

        stop_elapsed = asyncio.run(scenario())
        self.assertLess(stop_elapsed, 0.5)
        self.assertEqual(len(calls), 1)

        verify = SupportStore(self.db_path, merge_enabled=False)
        try:
            replies = verify.list_outbound_replies(limit=20)
            self.assertEqual(len(replies), 1)
            self.assertEqual(replies[0]["status"], "sent")
            self.assertEqual(replies[0]["reader_id"], "o_block")
            # Cancelled background scan must not write a ghost draft after shutdown cancellation.
            self.assertEqual(verify.list_preset_drafts(status="draft", limit=50), [])
        finally:
            verify.close()

    def test_rag_preset_scan_does_not_stall_followup_promotion_or_merge_flush_lock(self):
        scan_entered = threading.Event()
        scan_release = threading.Event()

        def slow_scan(*_args, **_kwargs) -> None:
            scan_entered.set()
            scan_release.wait(timeout=5.0)

        # Part A: immediate mode with max_preempts=0 -> queued follow-up batch promotes without waiting on scan.
        router_imm, _ = self._build_router(on_call=slow_scan)
        store_imm = SupportStore(self.db_path, merge_enabled=False, max_preempts=0)
        triage1_entered = threading.Event()
        triage1_release = threading.Event()
        sent_imm: list[tuple[str, str]] = []

        def controlled_tier2(question: str, ctx: str, allow_clarify: bool) -> Tier2Result:
            if "第一条" in question:
                triage1_entered.set()
                triage1_release.wait(timeout=5.0)
            return self._fake_tier2(question, ctx, allow_clarify)

        responder_imm = SupportResponder(
            store=store_imm,
            preset_catalog=self.catalog,
            knowledge_responder=FakeTier2Responder(controlled_tier2),
            model_router=router_imm,
            rag_preset_scan_enabled=True,
        )
        pipeline_imm = SupportPipeline(
            store_imm,
            send_text_fn=lambda rid, txt: (sent_imm.append((rid, txt)) or {"ok": True, "errcode": 0, "errmsg": "ok"}),
            auto_reply_enabled=True,
            triage_fn=responder_imm.triage,
        )
        pipeline_imm.commit_handler = lambda outcome, plan: responder_imm.apply_committed_plan(
            outcome, plan, deliver_reply_fn=pipeline_imm.deliver_reply
        )

        async def run_immediate() -> None:
            await pipeline_imm.start()
            try:
                await self._drive_one_hit(pipeline_imm, "q1", "o_same", "东海岸静音舱怎么预约？第一条")
                self.assertTrue(await asyncio.to_thread(triage1_entered.wait, 1.0))
                # Second message for same reader is queued behind batch 1 (max_preempts=0).
                await self._drive_one_hit(pipeline_imm, "q2", "o_same", "东海岸静音舱开放到几点？第二条")
                triage1_release.set()
                # Both batch 1 and promoted batch 2 must finish while batch 1's preset scan stays blocked.
                await pipeline_imm.wait_for_idle(timeout=1.0)
                self.assertTrue(await asyncio.to_thread(scan_entered.wait, 1.0))
                self.assertEqual(len(sent_imm), 2)
                self.assertFalse(scan_release.is_set())
            finally:
                await pipeline_imm.stop(drain_timeout_seconds=0.05)
                scan_release.set()
                store_imm.close()

        asyncio.run(run_immediate())

        # Part B: debounce/merge mode -> flush_due_now releases _flush_lock while preset scan is blocked.
        merge_entered = threading.Event()
        merge_release = threading.Event()

        def slow_merge_scan(*_args, **_kwargs) -> None:
            merge_entered.set()
            merge_release.wait(timeout=5.0)

        router_m, _ = self._build_router(on_call=slow_merge_scan)
        clock = [1000.0]
        store_m = SupportStore(
            self.root / "merge_scan.db",
            merge_enabled=True,
            quiet_seconds=1.0,
            max_wait_seconds=2.0,
            clock=lambda: clock[0],
        )
        sent_m: list[str] = []
        responder_m = SupportResponder(
            store=store_m,
            preset_catalog=self.catalog,
            knowledge_responder=FakeTier2Responder(self._fake_tier2),
            model_router=router_m,
            rag_preset_scan_enabled=True,
        )
        pipeline_m = SupportPipeline(
            store_m,
            send_text_fn=lambda rid, _txt: (sent_m.append(rid) or {"ok": True, "errcode": 0, "errmsg": "ok"}),
            auto_reply_enabled=True,
            triage_fn=responder_m.triage,
            poll_interval_seconds=10.0,
        )
        pipeline_m.commit_handler = lambda outcome, plan: responder_m.apply_committed_plan(
            outcome, plan, deliver_reply_fn=pipeline_m.deliver_reply
        )

        async def run_merge() -> None:
            await pipeline_m.start()
            try:
                await self._drive_one_hit(pipeline_m, "m1", "o_m1", "东海岸静音舱怎么预约？")
                clock[0] += 5.0
                flushed1 = await asyncio.wait_for(pipeline_m.flush_due_now(), timeout=1.0)
                self.assertEqual(len(flushed1), 1)
                self.assertEqual(sent_m, ["o_m1"])
                self.assertTrue(await asyncio.to_thread(merge_entered.wait, 1.0))
                # _flush_lock is free even while reader 1's preset scan is still blocked.
                await self._drive_one_hit(pipeline_m, "m2", "o_m2", "东海岸静音舱开放到几点？")
                clock[0] += 5.0
                flushed2 = await asyncio.wait_for(pipeline_m.flush_due_now(), timeout=1.0)
                self.assertEqual(len(flushed2), 1)
                self.assertEqual(sent_m, ["o_m1", "o_m2"])
                self.assertFalse(merge_release.is_set())
            finally:
                await pipeline_m.stop(drain_timeout_seconds=0.05)
                merge_release.set()
                store_m.close()

        asyncio.run(run_merge())

    def test_rag_hit_does_not_recreate_rejected_published_or_beyond_100_drafts(self):
        question_rejected = "东海岸静音舱怎么预约？开放到几点？"
        question_published = "图书馆寒假借书期限怎么计算？"
        router, calls = self._build_router()
        store = SupportStore(self.db_path, merge_enabled=False)
        responder = SupportResponder(
            store=store,
            preset_catalog=self.catalog,
            knowledge_responder=FakeTier2Responder(self._fake_tier2),
            model_router=router,
            rag_preset_scan_enabled=True,
        )
        pipeline = SupportPipeline(store, auto_reply_enabled=False, triage_fn=responder.triage)
        pipeline.commit_handler = lambda outcome, plan: responder.apply_committed_plan(
            outcome, plan, deliver_reply_fn=pipeline.deliver_reply
        )

        async def run_hits(items: list[tuple[str, str]]) -> None:
            await pipeline.start()
            try:
                for msg_id, text in items:
                    await self._drive_one_hit(pipeline, msg_id, f"o_{msg_id}", text)
                await pipeline.wait_for_idle(timeout=2.0)
            finally:
                await pipeline.stop()

        try:
            # 1) First RAG hit creates a draft; librarian rejects it.
            asyncio.run(run_hits([("rej_1", question_rejected)]))
            self.assertEqual(len(calls), 1)
            drafts = store.list_preset_drafts(status="draft", limit=50)
            self.assertEqual(len(drafts), 1)
            rejected = store.reject_preset_draft(
                drafts[0]["draft_id"], reviewed_by="librarian", reason="时效通知不入预设"
            )
            self.assertIsNotNone(rejected)

            # 2) Insert >100 newer unrelated drafts so the rejected row falls beyond LIMIT 100.
            for idx in range(105):
                store.create_preset_draft(
                    source_question=f"无关占位问题编号 {idx}",
                    staff_reply="占位回复内容用于测试超过一百条草稿的去重能力。",
                    preset_id=f"preset_filler_{idx}",
                    title=f"占位模板 {idx}",
                    aliases=[f"占位问题{idx}"],
                    body="占位模板正文内容。",
                    created_by="seed",
                )

            # 3) Subsequent RAG hit (with trailing punctuation variance) must NOT call LLM or resurrect draft.
            asyncio.run(run_hits([("rej_2", "东海岸静音舱怎么预约？开放到几点")]))
            self.assertEqual(len(calls), 1)
            self.assertEqual(store.count_preset_drafts_by_status()["rejected"], 1)
            self.assertEqual(store.count_preset_drafts_by_status()["draft"], 105)

            # 4) Published draft must likewise not be re-created on subsequent identical RAG hits.
            asyncio.run(run_hits([("pub_1", question_published)]))
            self.assertEqual(len(calls), 2)
            newest_draft = store.list_preset_drafts(status="draft", limit=1)[0]
            self.assertEqual(newest_draft["source_question"], question_published)
            self.assertIsNotNone(store.mark_preset_draft_published(newest_draft["draft_id"], reviewed_by="admin"))

            asyncio.run(run_hits([("pub_2", "图书馆寒假借书期限怎么计算")]))
            self.assertEqual(len(calls), 2)
            self.assertEqual(store.count_preset_drafts_by_status()["published"], 1)
            self.assertEqual(store.count_preset_drafts_by_status()["draft"], 105)
        finally:
            store.close()

    def test_concurrent_slow_rag_hits_coalesce_to_single_llm_call_and_draft(self):
        from support_backend.preset_workflow import maybe_scan_preset_draft

        first_entered = threading.Event()
        release_llm = threading.Event()

        def slow_llm(*_args, **_kwargs) -> None:
            first_entered.set()
            release_llm.wait(timeout=5.0)

        router, calls = self._build_router(on_call=slow_llm)
        store = SupportStore(self.db_path, merge_enabled=False)
        responder = SupportResponder(
            store=store,
            preset_catalog=self.catalog,
            knowledge_responder=FakeTier2Responder(self._fake_tier2),
            model_router=router,
            rag_preset_scan_enabled=True,
        )
        pipeline = SupportPipeline(
            store,
            auto_reply_enabled=False,
            triage_fn=responder.triage,
            max_concurrent_triage=4,
        )
        pipeline.commit_handler = lambda outcome, plan: responder.apply_committed_plan(
            outcome, plan, deliver_reply_fn=pipeline.deliver_reply
        )

        variants = [
            ("c1", "东海岸静音舱怎么预约？开放到几点？"),
            ("c2", "东海岸静音舱怎么预约？开放到几点！"),
            ("c3", "  东海岸静音舱怎么预约？开放到几点  "),
            ("c4", "东海岸静音舱怎么预约？开放到几点？"),
        ]

        async def scenario() -> None:
            await pipeline.start()
            try:
                await asyncio.gather(
                    *(
                        self._drive_one_hit(pipeline, msg_id, f"o_{msg_id}", text)
                        for msg_id, text in variants
                    )
                )
                await pipeline.wait_for_idle(timeout=2.0)
                self.assertTrue(await asyncio.to_thread(first_entered.wait, 2.0))
                # Wait until the 3 duplicate tasks coalesce and exit while the 1st call is still in flight.
                deadline = time.monotonic() + 2.0
                while len(responder._preset_scan_tasks) > 1 and time.monotonic() < deadline:
                    await asyncio.sleep(0.01)
                self.assertEqual(len(responder._preset_scan_tasks), 1)
                release_llm.set()
            finally:
                release_llm.set()
                await pipeline.stop()

        try:
            asyncio.run(scenario())
            self.assertEqual(len(calls), 1)
            self.assertEqual(len(store.list_outbound_replies(limit=20)), 4)
            drafts = store.list_preset_drafts(status="draft", limit=50)
            self.assertEqual(len(drafts), 1)

            # Store-level TOCTOU re-check: if a matching row is inserted during LLM execution, skip insert.
            raced_q = "电子资源校外访问 VPN 怎么登录？"

            def racing_llm(_sys: str, _usr: str) -> dict:
                store.create_preset_draft(
                    source_question=raced_q,
                    staff_reply="通过学校 VPN 或 CARSI 登录后即可访问图书馆电子资源。",
                    preset_id="preset_vpn_existing",
                    title="校外访问电子资源",
                    aliases=["校外访问"],
                    body="通过学校 VPN 或 CARSI 登录后即可访问图书馆电子资源。",
                    created_by="librarian_manual",
                )
                return {
                    "should_create_draft": True,
                    "mode": "create",
                    "target_preset_id": "",
                    "preset_id": "preset_vpn_dup",
                    "title": "校外访问电子资源重复",
                    "aliases": ["VPN登录"],
                    "applicability": "适用于校外访问电子资源咨询。",
                    "body": "通过学校 VPN 或 CARSI 登录后即可访问图书馆电子资源。",
                    "note": "并发竞态测试",
                }

            created = maybe_scan_preset_draft(
                store=store,
                catalog=self.catalog,
                question=raced_q,
                staff_reply="通过学校 VPN 或 CARSI 登录后即可访问图书馆电子资源。",
                created_by="rag_auto",
                source_question_key=normalize_alias_text(raced_q),
                llm_fn=racing_llm,
            )
            self.assertFalse(created)
            vpn_drafts = [
                d for d in store.list_preset_drafts(status="draft", limit=50)
                if d["source_question"] == raced_q
            ]
            self.assertEqual(len(vpn_drafts), 1)
            self.assertEqual(vpn_drafts[0]["preset_id"], "preset_vpn_existing")
        finally:
            store.close()

if __name__ == "__main__":
    unittest.main()
