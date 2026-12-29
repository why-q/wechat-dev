from __future__ import annotations

import asyncio
import threading
import time
import unittest
from unittest.mock import patch
from support_backend import (
    DecisionAnswer,
    SupportPipeline,
    SupportResponder,
    SupportStore,
    Tier2Result,
)

if __package__:
    from tests._step3_responder_fixtures import (
        FakeTier2Responder,
        _PipelineFiltersAndKnowledgeRegressionTestsSupport,
    )
else:
    from _step3_responder_fixtures import (
        FakeTier2Responder,
        _PipelineFiltersAndKnowledgeRegressionTestsSupport,
    )

class PipelineFiltersAndKnowledgeRegressionTests(_PipelineFiltersAndKnowledgeRegressionTestsSupport):
    def test_emergency_filter_book_queries_vs_trapped_with_phone_and_card(self):
        from support_backend.filters import classify_message

        # Book / equipment / locker / card lookup queries MUST NOT trigger emergency.
        for non_emergency in (
            "火灾预防的书",
            "急救知识的书",
            "消防安全方面的书",
            "急救箱在哪借",
            "请问图书馆有没有关于火灾逃生和急救方面的书籍？",
            "请问图书馆现在有急救知识的书可以借吗？",
            "请问哪里可以快速找到关于火灾逃生的书籍？",
            "《火灾发生时的应急处理》这本书在几楼？",
            "我正在写一篇关于校园火灾预防的论文，怎么查相关文献？",
            "请问急救箱现在在几楼服务台？",
            "请问有关晕倒急救科普的书在几楼？",
            "储物柜打不开，书包被锁在里面了",
            "存包柜坏了，我的书包锁在里面，能帮我开一下吗？",
            "我的书包被锁在自习室了，怎么找阿姨开门？",
            "校园卡被锁在自助借还机里了",
            "请问如果闭馆了书包还锁在储物柜里怎么办？",
            "我的书包被锁在储物柜里面了",
            "怎么锁定储物柜",
        ):
            decision = classify_message("text", non_emergency)
            self.assertEqual(decision.category, "question", f"false emergency for {non_emergency!r}")

        # Unambiguous live physical / medical / trapped emergencies MUST trigger emergency.
        for emergency in (
            "三楼期刊室起火！",
            "图书区着火！",
            "二楼文献阅览室漏电！",
            "二楼卫生间水管爆管大量漏水了！",
            "我被锁在图书馆里面出不去了！",
            "我被锁在图书馆里面了，门禁卡刷不开，手机快没电了",
            "二楼有同学晕倒了",
            "我被反锁在洗手间里了，手机快没电了",
            "门打不开出不去了，刷校园卡也没用",
            "图书馆着火了！",
            "三楼有人晕倒了，急救箱在哪借",
            "救命！电梯困住了",
            "快打120，这边有人突发心脏病",
        ):
            decision = classify_message("text", emergency)
            self.assertEqual(decision.category, "emergency", f"missed emergency for {emergency!r}")

    def test_default_same_case_matcher_new_topic_stopwords_and_window_expiry(self):
        from support_backend.filters import default_same_case_matcher

        open_case = {
            "summary": "东海岸图书馆静音舱预约失败",
            "latest_message": "请问老师东海岸图书馆静音舱怎么预约不了",
            "updated_at_epoch": 1000.0,
        }

        # Distinct new topics starting with generic polite openers MUST NOT hijack the case.
        for msg in (
            "请问一下图书馆几点关门？",
            "还有饮水机在哪里",
            "另外怎么借书",
        ):
            is_same, reason = default_same_case_matcher(msg, open_case, now_epoch=1100.0)
            self.assertFalse(is_same, f"expected new topic for {msg!r}, got {reason}")
            self.assertEqual(reason, "distinct_new_topic")

        # Shared domain stopwords ("东海岸", "图书馆", "请问", "老师", "怎么") MUST NOT trigger bigram overlap.
        is_same, reason = default_same_case_matcher(
            "东海岸图书馆打印机怎么收费",
            open_case,
            now_epoch=1100.0,
        )
        self.assertFalse(is_same)
        self.assertEqual(reason, "distinct_new_topic")

        # Expired continuation window MUST return False even with a strong follow-up marker.
        expired, exp_reason = default_same_case_matcher(
            "试过了还是不行",
            open_case,
            now_epoch=1000.0 + 1801.0,
            continuation_window_seconds=1800.0,
        )
        self.assertFalse(expired)
        self.assertEqual(exp_reason, "continuation_window_expired")

        # Within window, strong follow-up marker still matches.
        valid, valid_reason = default_same_case_matcher(
            "试过了还是不行",
            open_case,
            now_epoch=1000.0 + 300.0,
            continuation_window_seconds=1800.0,
        )
        self.assertTrue(valid)
        self.assertEqual(valid_reason, "follow_up_marker")

    def test_sync_clarify_generator_offloaded_to_thread_and_async_supported(self):
        store = SupportStore(self.db_path, merge_enabled=False)
        try:
            loop_thread_id: list[int] = []
            gen_thread_id: list[int] = []
            concurrent_ticks: list[int] = []

            def blocking_clarify(question: str, system_prompt: str) -> str:
                gen_thread_id.append(threading.get_ident())
                time.sleep(0.08)
                return "请问您具体想咨询哪项图书馆业务？"

            responder = SupportResponder(
                store=store,
                preset_catalog=self.catalog,
                clarify_generator=blocking_clarify,
            )

            async def run_sync_check():
                loop_thread_id.append(threading.get_ident())

                async def ticker():
                    for i in range(3):
                        await asyncio.sleep(0.015)
                        concurrent_ticks.append(i)

                q_res, _ = await asyncio.gather(
                    responder._generate_clarify_question("预约"),
                    ticker(),
                )
                return q_res

            reply = asyncio.run(run_sync_check())
            self.assertEqual(reply, "请问您具体想咨询哪项图书馆业务？")
            self.assertNotEqual(gen_thread_id[0], loop_thread_id[0])
            self.assertEqual(len(concurrent_ticks), 3)

            async def async_clarify(question: str, system_prompt: str) -> str:
                await asyncio.sleep(0)
                return "请问是哪个校区？"

            responder.clarify_generator = async_clarify
            self.assertEqual(asyncio.run(responder._generate_clarify_question("预约")), "请问是哪个校区？")
        finally:
            store.close()

    def test_out_of_order_immediate_spawn_never_cancels_newer_generation(self):
        store = SupportStore(self.db_path, merge_enabled=False, max_preempts=2)
        completed_gens: list[int] = []
        cancelled_gens: list[int] = []

        async def slow_triage(outcome):
            gen = outcome.batch.generation
            try:
                await asyncio.sleep(0.08)
            except asyncio.CancelledError:
                cancelled_gens.append(gen)
                raise
            completed_gens.append(gen)
            return None

        pipeline = SupportPipeline(store, triage_fn=slow_triage)

        async def scenario():
            await pipeline.start()
            try:
                p1 = {"to_user": "gh_lib", "from_user": "o_ooo", "msg_type": "text", "msg_id": "ooo1", "content": "第一句"}
                res1 = pipeline.ingest_sync(p1)
                p2 = {"to_user": "gh_lib", "from_user": "o_ooo", "msg_type": "text", "msg_id": "ooo2", "content": "第二句"}
                res2 = pipeline.ingest_sync(p2)
                self.assertEqual(res1.batch.batch_id, res2.batch.batch_id)
                self.assertEqual((res1.batch.generation, res2.batch.generation), (1, 2))

                # Deliver newer gen=2 side effects FIRST, then stale gen=1 side effects SECOND.
                await pipeline.process_ingest_side_effects(res2, p2)
                await asyncio.sleep(0.01)
                await pipeline.process_ingest_side_effects(res1, p1)
                await pipeline.wait_for_idle(timeout=2.0)
            finally:
                await pipeline.stop()

        asyncio.run(scenario())
        try:
            self.assertEqual(cancelled_gens, [])
            self.assertEqual(completed_gens, [2])
            batch = store.get_batch(1)
            self.assertEqual(batch.status, "flushed")
            self.assertEqual(batch.generation, 2)
        finally:
            store.close()

    def test_triage_exception_escalates_instead_of_silently_dropping(self):
        store = SupportStore(self.db_path, merge_enabled=False)

        async def crashing_triage(_outcome):
            raise RuntimeError("triage boom")

        responder = SupportResponder(store=store, preset_catalog=self.catalog)
        pipeline = SupportPipeline(store, triage_fn=crashing_triage)
        pipeline.commit_handler = lambda outcome, plan: responder.apply_committed_plan(
            outcome, plan, deliver_reply_fn=pipeline.deliver_reply
        )

        async def scenario():
            await pipeline.start()
            try:
                p = {"to_user": "gh_lib", "from_user": "o_err", "msg_type": "text", "msg_id": "err1", "content": "借书记录异常"}
                res = pipeline.ingest_sync(p)
                await pipeline.process_ingest_side_effects(res, p)
                await pipeline.wait_for_idle(timeout=2.0)
            finally:
                await pipeline.stop()

        asyncio.run(scenario())
        try:
            cases = store.list_staff_cases(status="open")
            self.assertEqual(len(cases), 1)
            self.assertIn("借书记录异常", cases[0]["summary"])
            runs = store.list_triage_runs(limit=5)
            self.assertEqual(len(runs), 1)
            self.assertEqual(runs[0]["stage_path"], "tier2_error_fallback")
            self.assertEqual(store.get_batch(1).status, "flushed")
        finally:
            store.close()

    def test_scheduler_survives_transient_errors_backs_off_and_purges_sessions(self):
        import sqlite3

        store = SupportStore(self.db_path, quiet_seconds=0.02, max_wait_seconds=0.05, merge_enabled=True)
        pipeline = SupportPipeline(store, purge_interval_seconds=0.0, poll_interval_seconds=0.03)

        # Create an expired dashboard session to confirm purge_expired_now cleans sessions too.
        store.create_dashboard_user(
            username="sched_admin",
            password="admin-long-password",
            role="admin",
        )
        store.create_dashboard_session(
            username="sched_admin",
            role="admin",
            ttl_seconds=10.0,
            now_epoch=time.time() - 60.0,
        )
        self.assertEqual(
            store._conn.execute("SELECT COUNT(*) FROM dashboard_sessions").fetchone()[0], 1
        )

        deadline_calls = [0]
        orig_next_deadline = store.next_open_deadline

        def flaky_deadline():
            deadline_calls[0] += 1
            if deadline_calls[0] <= 2:
                raise sqlite3.OperationalError("database is locked")
            return orig_next_deadline()

        flush_calls = [0]
        orig_flush = store.flush_due_batches

        def flaky_flush(*args, **kwargs):
            flush_calls[0] += 1
            if flush_calls[0] <= 2:
                raise sqlite3.OperationalError("database is locked")
            return orig_flush(*args, **kwargs)

        async def scenario():
            await pipeline.start()
            try:
                with (
                    patch.object(store, "next_open_deadline", side_effect=flaky_deadline),
                    patch.object(store, "flush_due_batches", side_effect=flaky_flush),
                ):
                    # Scheduler must still be alive after transient errors and flush once recovered.
                    p = {"to_user": "gh_lib", "from_user": "o_sched", "msg_type": "text", "msg_id": "sc1", "content": "恢复测试问题"}
                    res = pipeline.ingest_sync(p)
                    await pipeline.process_ingest_side_effects(res, p)
                    await asyncio.sleep(0.25)
                    self.assertFalse(pipeline._scheduler_task.done())
                    self.assertEqual(store.overview_metrics()["open_batches"], 0)
                    # Backoff prevents tight CPU spin while actually exercising flaky retries.
                    self.assertGreaterEqual(flush_calls[0], 3)
                    self.assertLess(flush_calls[0], 15)
            finally:
                await pipeline.stop()

            await pipeline.purge_expired_now()

        try:
            asyncio.run(scenario())
            self.assertEqual(
                store._conn.execute("SELECT COUNT(*) FROM dashboard_sessions").fetchone()[0], 0
            )
        finally:
            store.close()

    def test_malformed_route_degrades_to_tier2_and_unknown_copy_is_honest(self):
        from support_backend.decision_client import DecisionAnswer
        from support_backend.filters import classify_message
        from support_backend.responder import UNKNOWN_SCOPE_TEMPLATE_REPLY
        from support_backend.schema import FlushOutcome

        store = SupportStore(self.db_path, merge_enabled=False)
        try:
            class MalformedRouteClient:
                def __init__(self, choice, confidence: float = 0.85):
                    self.choice = choice
                    self.confidence = confidence

                def evaluate(self, *, state, questions):
                    return (
                        {
                            "route": DecisionAnswer(choice=self.choice, confidence=self.confidence),
                            "preset_id": DecisionAnswer(choice="none", confidence=self.confidence),
                        },
                        10,
                    )

            tier2 = FakeTier2Responder(
                lambda q, ctx, allow: Tier2Result(
                    outcome="answered",
                    reply_text="Tier 2 兜底回答内容。",
                    source_url="https://www.lib.stu.edu.cn/faq",
                    section_title="常见问题",
                )
            )
            responder = SupportResponder(
                store=store,
                preset_catalog=self.catalog,
                decision_client=MalformedRouteClient("   "),
                knowledge_responder=tier2,
            )
            res = store.ingest_event(
                {"to_user": "gh_lib", "from_user": "o_mal", "msg_type": "text", "msg_id": "mal1", "content": "借几本书"},
                classify_message("text", "借几本书"),
            )
            plan = asyncio.run(
                responder.triage(FlushOutcome(batch=res.batch, event_seqs=(res.seq,), route_stage="ready_for_triage"))
            )
            self.assertEqual(plan.decision_route, "error")
            self.assertEqual(plan.stage_path, "tier2_short")

            # Explicit unknown route must NOT claim it created a staff todo.
            responder.decision_client = MalformedRouteClient("unknown")
            unknown_plan = asyncio.run(
                responder.triage(FlushOutcome(batch=res.batch, event_seqs=(res.seq,), route_stage="ready_for_triage"))
            )
            self.assertEqual(unknown_plan.stage_path, "decision_unknown_fallback")
            self.assertFalse(unknown_plan.create_staff_todo)
            self.assertEqual(unknown_plan.reply_text, UNKNOWN_SCOPE_TEMPLATE_REPLY)
            self.assertNotIn("登记至馆员待办队列", unknown_plan.reply_text)

            # Explicit greeting route replies with friendly welcome without creating staff todo.
            from support_backend.filters import GREETING_REPLY
            from support_backend.responder import VAGUE_COMPLAINT_REPLY

            responder.decision_client = MalformedRouteClient("greeting")
            greeting_plan = asyncio.run(
                responder.triage(FlushOutcome(batch=res.batch, event_seqs=(res.seq,), route_stage="ready_for_triage"))
            )
            self.assertEqual(greeting_plan.stage_path, "decision_greeting")
            self.assertEqual(greeting_plan.trigger_kind, "greeting")
            self.assertFalse(greeting_plan.create_staff_todo)
            self.assertEqual(greeting_plan.reply_text, GREETING_REPLY)

            # Explicit vague_complaint route comforts reader and guides detailed feedback without creating staff todo.
            responder.decision_client = MalformedRouteClient("vague_complaint")
            vague_plan = asyncio.run(
                responder.triage(FlushOutcome(batch=res.batch, event_seqs=(res.seq,), route_stage="ready_for_triage"))
            )
            self.assertEqual(vague_plan.stage_path, "decision_vague_complaint")
            self.assertEqual(vague_plan.trigger_kind, "vague_complaint")
            self.assertFalse(vague_plan.create_staff_todo)
            self.assertEqual(vague_plan.reply_text, VAGUE_COMPLAINT_REPLY)
            self.assertIn("反馈：", vague_plan.reply_text)
        finally:
            store.close()

if __name__ == "__main__":
    unittest.main()
