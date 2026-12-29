from __future__ import annotations

import asyncio
import unittest
from support_backend import (
    DecisionAnswer,
    DecisionClientError,
    FALLBACK_TEMPLATE_REPLY,
    SupportResponder,
    SupportStore,
    Tier2Result,
)

if __package__:
    from tests._step3_responder_fixtures import (
        FakeTier2Responder,
        _PipelineFiltersAndKnowledgeRegressionTestsSupport,
        _commit_ready_for_triage,
    )
else:
    from _step3_responder_fixtures import (
        FakeTier2Responder,
        _PipelineFiltersAndKnowledgeRegressionTestsSupport,
        _commit_ready_for_triage,
    )

class PipelineFiltersAndKnowledgeRegressionTestsCaseClosureAndFollowups(_PipelineFiltersAndKnowledgeRegressionTestsSupport):
    def test_closed_case_relation_72h_windows_and_fallback(self):
        from support_backend.decision_client import DecisionAnswer, DecisionClientError
        from support_backend.filters import classify_message
        from support_backend.schema import FlushOutcome

        now = [1_764_500_000.0]
        store = SupportStore(
            self.db_path,
            merge_enabled=False,
            defer_case_routing_to_triage=True,
            clock=lambda: now[0],
        )
        try:
            closed_case = store.create_staff_case(
                account_id="gh_lib",
                reader_id="o_closed",
                summary="静音舱刷卡失败",
                latest_message="静音舱门禁打不开",
            )
            store.close_staff_case(closed_case.case_id, resolution_note="已处理", closed_by="staff")
            closed_at = now[0]

            # Advance 48 hours (> 24h replied window, > 1800s default, < 72h closed window).
            now[0] = closed_at + 48 * 3600.0

            decision_mode: dict[str, object] = {"mode": "ack"}

            class ClosedCaseDecisionClient:
                def evaluate(self, *, state, questions):
                    self.last_questions = questions
                    if decision_mode["mode"] == "timeout":
                        raise DecisionClientError("timeout")
                    if decision_mode["mode"] == "ack":
                        return (
                            {
                                "route": DecisionAnswer(choice="unknown", confidence=0.8),
                                "preset_id": DecisionAnswer(choice="none", confidence=0.9),
                                "case_relation": DecisionAnswer(choice="same_case_ack", confidence=0.91),
                            },
                            20,
                        )
                    return (
                        {
                            "route": DecisionAnswer(choice="clarify", confidence=0.7),
                            "preset_id": DecisionAnswer(choice="none", confidence=0.9),
                            "case_relation": DecisionAnswer(choice="same_case_followup", confidence=0.89),
                        },
                        25,
                    )

            client = ClosedCaseDecisionClient()
            responder = SupportResponder(
                store=store,
                preset_catalog=self.catalog,
                decision_client=client,
            )
            self.assertEqual(responder.closed_reopen_window_seconds, 72 * 3600.0)

            delivered: list[dict[str, object]] = []

            async def fake_deliver(**kwargs):
                delivered.append(kwargs)
                return len(delivered)

            # An acknowledgment for a closed case is a silent no-op.
            res_ack = store.ingest_event(
                {"to_user": "gh_lib", "from_user": "o_closed", "msg_type": "text", "msg_id": "cl_ack", "content": "搞定了谢谢馆员"},
                classify_message("text", "搞定了谢谢馆员"),
            )
            out_ack = FlushOutcome(batch=res_ack.batch, event_seqs=(res_ack.seq,), route_stage="ready_for_triage")
            plan_ack = asyncio.run(responder.triage(out_ack))
            self.assertIn("closed", client.last_questions["case_relation"]["instructions"])
            self.assertEqual(plan_ack.stage_path, "decision_case_ack_close")
            self.assertEqual(plan_ack.reply_text, "")
            self.assertFalse(plan_ack.close_case_on_ack)
            self.assertFalse(plan_ack.create_staff_todo)
            asyncio.run(responder.apply_committed_plan(_commit_ready_for_triage(store, out_ack), plan_ack, deliver_reply_fn=fake_deliver))
            self.assertEqual(len(delivered), 0)
            self.assertEqual(len(store.list_staff_cases(status="open")), 0)

            # A closed case can still be recognized after 48h, within the 72h reopen window.
            decision_mode["mode"] = "timeout"
            res_fb = store.ingest_event(
                {"to_user": "gh_lib", "from_user": "o_closed", "msg_type": "text", "msg_id": "cl_fb", "content": "试过了还是不行"},
                classify_message("text", "试过了还是不行"),
            )
            out_fb = FlushOutcome(batch=res_fb.batch, event_seqs=(res_fb.seq,), route_stage="ready_for_triage")
            plan_fb = asyncio.run(responder.triage(out_fb))
            self.assertEqual(plan_fb.stage_path, "fallback_case_followup")
            self.assertTrue(plan_fb.append_to_staff_case)
            self.assertEqual(plan_fb.target_staff_case_id, closed_case.case_id)
            self.assertEqual(plan_fb.reply_text, "")

            decision_mode["mode"] = "followup"
            res_fu = store.ingest_event(
                {"to_user": "gh_lib", "from_user": "o_closed", "msg_type": "text", "msg_id": "cl_fu", "content": "今天又刷不开了"},
                classify_message("text", "今天又刷不开了"),
            )
            out_fu = FlushOutcome(batch=res_fu.batch, event_seqs=(res_fu.seq,), route_stage="ready_for_triage")
            plan_fu = asyncio.run(responder.triage(out_fu))
            self.assertEqual(plan_fu.stage_path, "decision_case_followup")
            self.assertTrue(plan_fu.append_to_staff_case)
            self.assertEqual(plan_fu.reply_text, "")
            self.assertEqual(plan_fu.trigger_kind, "staff_case_reopened")
            asyncio.run(responder.apply_committed_plan(_commit_ready_for_triage(store, out_fu), plan_fu, deliver_reply_fn=fake_deliver))
            open_cases = store.list_staff_cases(status="open")
            self.assertEqual([c["case_id"] for c in open_cases], [closed_case.case_id])
            self.assertEqual(delivered, [])

            # A replied case remains part of the session after six hours.
            replied_at = now[0] - 6 * 3600.0
            replied_case = store.create_staff_case(
                account_id="gh_lib", reader_id="o_rep6h", summary="借书证异常", now_epoch=replied_at,
            )
            store.mark_staff_case_replied(replied_case.case_id, "请重新刷卡。", now_epoch=replied_at)
            decision_mode["mode"] = "timeout"
            res_rep = store.ingest_event(
                {"to_user": "gh_lib", "from_user": "o_rep6h", "msg_type": "text", "msg_id": "rep6h", "content": "试过了还是不行"},
                classify_message("text", "试过了还是不行"),
            )
            out_rep = FlushOutcome(batch=res_rep.batch, event_seqs=(res_rep.seq,), route_stage="ready_for_triage")
            plan_rep = asyncio.run(responder.triage(out_rep))
            self.assertEqual(plan_rep.stage_path, "fallback_case_followup")
            self.assertEqual(plan_rep.target_staff_case_id, replied_case.case_id)

            # A missing plan still sends the reader's question to a librarian.
            res_np = store.ingest_event(
                {"to_user": "gh_lib", "from_user": "o_null_plan", "msg_type": "text", "msg_id": "np1", "content": "静音舱"},
                classify_message("text", "静音舱"),
            )
            out_np = FlushOutcome(batch=res_np.batch, event_seqs=(res_np.seq,), route_stage="ready_for_triage")
            asyncio.run(responder.apply_committed_plan(_commit_ready_for_triage(store, out_np), None, deliver_reply_fn=fake_deliver))
            case, = (row for row in store.list_staff_cases(status="open") if row["reader_id"] == "o_null_plan")
            self.assertEqual(case["latest_message"], "静音舱")
        finally:
            store.close()

    def test_closed_case_new_topic_does_not_reopen_on_clarify_staff_or_tier2_fallback(self):
        from support_backend.decision_client import DecisionAnswer
        from support_backend.filters import classify_message
        from support_backend.schema import FlushOutcome

        now = [1_764_500_000.0]
        store = SupportStore(
            self.db_path,
            merge_enabled=False,
            defer_case_routing_to_triage=True,
            clock=lambda: now[0],
        )
        try:
            def seed_closed_case(reader_id: str) -> int:
                case = store.create_staff_case(
                    account_id="gh_lib",
                    reader_id=reader_id,
                    summary="借阅证刷闸机失败",
                    latest_message="我的借阅证刷闸机失败进不去",
                )
                store.close_staff_case(
                    case.case_id,
                    resolution_note="已重置借阅证门禁权限",
                    closed_by="lib_staff",
                )
                return case.case_id

            case_clarify = seed_closed_case("o_nt_clarify")
            case_staff = seed_closed_case("o_nt_staff")
            case_tier2 = seed_closed_case("o_nt_tier2")
            case_low_conf = seed_closed_case("o_nt_lowconf")

            # Advance 12h (inside the 72h closed reopen window).
            now[0] += 12 * 3600.0

            next_answers: dict[str, DecisionAnswer] = {}

            class ScriptedDecisionClient:
                def evaluate(self, *, state, questions):
                    return dict(next_answers), 18

            tier2 = FakeTier2Responder(
                lambda q, ctx, allow: Tier2Result(outcome="staff_action")
            )
            responder = SupportResponder(
                store=store,
                preset_catalog=self.catalog,
                decision_client=ScriptedDecisionClient(),
                knowledge_responder=tier2,
                clarify_generator=lambda q, p: "请问您想预约图书还是研习室空间？",
            )
            delivered: list[dict[str, object]] = []

            async def fake_deliver(**kwargs):
                delivered.append(kwargs)
                return len(delivered)

            def assert_closed_case_untouched(case_id: int) -> None:
                snap = store.get_staff_case_with_messages(case_id)
                self.assertIsNotNone(snap)
                assert snap is not None
                self.assertEqual(snap["status"], "closed")
                self.assertEqual(snap["closed_by"], "lib_staff")
                self.assertEqual(snap["resolution_note"], "已重置借阅证门禁权限")
                self.assertEqual(
                    [m["content"] for m in snap["messages"]],
                    ["我的借阅证刷闸机失败进不去", "已重置借阅证门禁权限"],
                )

            # 1) clarify route + new_topic with "请问一下..." must clarify, NOT reopen closed case.
            next_answers.clear()
            next_answers.update(
                {
                    "route": DecisionAnswer(choice="clarify", confidence=0.90),
                    "preset_id": DecisionAnswer(choice="none", confidence=0.95),
                    "case_relation": DecisionAnswer(choice="new_topic", confidence=0.95),
                }
            )
            res1 = store.ingest_event(
                {"to_user": "gh_lib", "from_user": "o_nt_clarify", "msg_type": "text", "msg_id": "nt_c1", "content": "请问一下那个预约"},
                classify_message("text", "请问一下那个预约"),
            )
            out1 = FlushOutcome(batch=res1.batch, event_seqs=(res1.seq,), route_stage="ready_for_triage")
            plan1 = asyncio.run(responder.triage(out1))
            self.assertEqual(plan1.stage_path, "decision_clarify")
            self.assertFalse(plan1.create_staff_todo)
            self.assertFalse(plan1.allow_closed_case_reopen)
            asyncio.run(responder.apply_committed_plan(_commit_ready_for_triage(store, out1), plan1, deliver_reply_fn=fake_deliver))
            self.assertEqual(delivered[-1]["content"], "请问您想预约图书还是研习室空间？")
            store.record_outbound_reply(
                account_id="gh_lib", reader_id="o_nt_clarify", trigger_kind="clarify",
                trigger_ref_id=res1.batch.batch_id, content=delivered[-1]["content"],
                delivery_mode="direct_https", status="sent",
            )
            assert_closed_case_untouched(case_clarify)

            # 2) Same clarification topic, unrelated to the closed case: create a new case.
            next_answers["message_context"] = DecisionAnswer(choice="clarified", confidence=0.95)
            res2 = store.ingest_event(
                {"to_user": "gh_lib", "from_user": "o_nt_clarify", "msg_type": "text", "msg_id": "nt_c2", "content": "就是那个"},
                classify_message("text", "就是那个"),
            )
            out2 = FlushOutcome(batch=res2.batch, event_seqs=(res2.seq,), route_stage="ready_for_triage")
            plan2 = asyncio.run(responder.triage(out2))
            self.assertEqual(plan2.stage_path, "clarify_limit_fallback")
            self.assertTrue(plan2.create_staff_todo)
            self.assertFalse(plan2.allow_closed_case_reopen)
            asyncio.run(responder.apply_committed_plan(_commit_ready_for_triage(store, out2), plan2, deliver_reply_fn=fake_deliver))
            self.assertEqual(delivered[-1]["content"], FALLBACK_TEMPLATE_REPLY)
            assert_closed_case_untouched(case_clarify)
            clarify_open = [c for c in store.list_staff_cases(status="open") if c["reader_id"] == "o_nt_clarify"]
            self.assertEqual(len(clarify_open), 1)
            self.assertNotEqual(clarify_open[0]["case_id"], case_clarify)

            # 3) staff_action route + new_topic with "请问一下..." must create a NEW case, NOT hijack closed case.
            next_answers.clear()
            next_answers.update(
                {
                    "route": DecisionAnswer(choice="staff_action", confidence=0.94),
                    "preset_id": DecisionAnswer(choice="none", confidence=0.95),
                    "case_relation": DecisionAnswer(choice="new_topic", confidence=0.95),
                }
            )
            res3 = store.ingest_event(
                {"to_user": "gh_lib", "from_user": "o_nt_staff", "msg_type": "text", "msg_id": "nt_s1", "content": "请问一下我的账号莫名其妙被扣费了怎么退？"},
                classify_message("text", "请问一下我的账号莫名其妙被扣费了怎么退？"),
            )
            out3 = FlushOutcome(batch=res3.batch, event_seqs=(res3.seq,), route_stage="ready_for_triage")
            plan3 = asyncio.run(responder.triage(out3))
            self.assertEqual(plan3.stage_path, "decision_staff")
            self.assertTrue(plan3.create_staff_todo)
            self.assertFalse(plan3.allow_closed_case_reopen)
            asyncio.run(responder.apply_committed_plan(_commit_ready_for_triage(store, out3), plan3, deliver_reply_fn=fake_deliver))
            self.assertEqual(delivered[-1]["content"], FALLBACK_TEMPLATE_REPLY)
            assert_closed_case_untouched(case_staff)
            staff_open = [c for c in store.list_staff_cases(status="open") if c["reader_id"] == "o_nt_staff"]
            self.assertEqual(len(staff_open), 1)
            self.assertNotEqual(staff_open[0]["case_id"], case_staff)
            self.assertIn("扣费", staff_open[0]["summary"])
            runs_staff = [r for r in store.list_triage_runs(limit=20) if r["reader_id"] == "o_nt_staff"]
            self.assertEqual(runs_staff[0]["stage_path"], "decision_staff")
            self.assertEqual(runs_staff[0]["staff_case_id"], staff_open[0]["case_id"])

            # 4) public_qa -> Tier 2 staff_action + new_topic must also create a NEW case, NOT hijack closed case.
            next_answers.clear()
            next_answers.update(
                {
                    "route": DecisionAnswer(choice="public_qa", confidence=0.88),
                    "preset_id": DecisionAnswer(choice="none", confidence=0.95),
                    "case_relation": DecisionAnswer(choice="new_topic", confidence=0.93),
                }
            )
            res4 = store.ingest_event(
                {"to_user": "gh_lib", "from_user": "o_nt_tier2", "msg_type": "text", "msg_id": "nt_t2", "content": "请问一下我的账号莫名其妙被扣费了怎么查？"},
                classify_message("text", "请问一下我的账号莫名其妙被扣费了怎么查？"),
            )
            out4 = FlushOutcome(batch=res4.batch, event_seqs=(res4.seq,), route_stage="ready_for_triage")
            plan4 = asyncio.run(responder.triage(out4))
            self.assertEqual(plan4.stage_path, "tier2_staff")
            self.assertTrue(plan4.create_staff_todo)
            self.assertFalse(plan4.allow_closed_case_reopen)
            asyncio.run(responder.apply_committed_plan(_commit_ready_for_triage(store, out4), plan4, deliver_reply_fn=fake_deliver))
            self.assertEqual(delivered[-1]["content"], FALLBACK_TEMPLATE_REPLY)
            assert_closed_case_untouched(case_tier2)
            tier2_open = [c for c in store.list_staff_cases(status="open") if c["reader_id"] == "o_nt_tier2"]
            self.assertEqual(len(tier2_open), 1)
            self.assertNotEqual(tier2_open[0]["case_id"], case_tier2)

            # 5) Low-confidence new_topic (< case_relation_min_confidence) still permits fallback reopen.
            next_answers.clear()
            next_answers.update(
                {
                    "route": DecisionAnswer(choice="staff_action", confidence=0.85),
                    "preset_id": DecisionAnswer(choice="none", confidence=0.95),
                    "case_relation": DecisionAnswer(choice="new_topic", confidence=0.40),
                }
            )
            res5 = store.ingest_event(
                {"to_user": "gh_lib", "from_user": "o_nt_lowconf", "msg_type": "text", "msg_id": "nt_lc", "content": "请问一下门禁还是刷不开"},
                classify_message("text", "请问一下门禁还是刷不开"),
            )
            out5 = FlushOutcome(batch=res5.batch, event_seqs=(res5.seq,), route_stage="ready_for_triage")
            plan5 = asyncio.run(responder.triage(out5))
            delivered.clear()
            self.assertTrue(plan5.allow_closed_case_reopen)
            asyncio.run(responder.apply_committed_plan(_commit_ready_for_triage(store, out5), plan5, deliver_reply_fn=fake_deliver))
            self.assertEqual(delivered, [])
            reopened = store.get_staff_case_with_messages(case_low_conf)
            assert reopened is not None
            self.assertEqual(reopened["status"], "open")
        finally:
            store.close()

    def test_coexisting_open_or_replied_and_closed_case_never_hijacks_older_closed_case(self):
        from support_backend.decision_client import DecisionAnswer
        from support_backend.filters import classify_message
        from support_backend.schema import FlushOutcome

        now = [1_764_500_000.0]
        store = SupportStore(
            self.db_path,
            merge_enabled=False,
            defer_case_routing_to_triage=True,
            clock=lambda: now[0],
        )
        try:
            def seed_closed_and_active(reader_id: str, *, active_status: str) -> tuple[int, int]:
                closed_case = store.create_staff_case(
                    account_id="gh_lib",
                    reader_id=reader_id,
                    summary="借阅证刷闸机失败",
                    latest_message="我的借阅证刷闸机失败进不去",
                    now_epoch=now[0] - 12 * 3600,
                )
                store.close_staff_case(
                    closed_case.case_id,
                    resolution_note="已重置借阅证门禁权限",
                    closed_by="lib_staff",
                    now_epoch=now[0] - 12 * 3600,
                )
                active_case = store.create_staff_case(
                    account_id="gh_lib",
                    reader_id=reader_id,
                    summary="账号莫名扣费退费",
                    latest_message="我的账号被扣费了怎么退",
                    now_epoch=now[0] - 3600,
                )
                if active_status == "replied":
                    store.mark_staff_case_replied(
                        active_case.case_id,
                        "正在后台为您核查扣费记录。",
                        operator_username="lib_staff",
                        now_epoch=now[0] - 3600,
                    )
                return closed_case.case_id, active_case.case_id

            closed_o_c, open_o_c = seed_closed_and_active("o_co_open_c", active_status="open")
            closed_o_s, open_o_s = seed_closed_and_active("o_co_open_s", active_status="open")
            closed_r_c, rep_r_c = seed_closed_and_active("o_co_rep_c", active_status="replied")
            closed_r_s, rep_r_s = seed_closed_and_active("o_co_rep_s", active_status="replied")

            next_answers: dict[str, DecisionAnswer] = {}

            class ScriptedDecisionClient:
                def evaluate(self, *, state, questions):
                    return dict(next_answers), 15

            responder = SupportResponder(
                store=store,
                preset_catalog=self.catalog,
                decision_client=ScriptedDecisionClient(),
                clarify_generator=lambda q, p: "请问您想预约图书还是研习室空间？",
            )
            delivered: list[dict[str, object]] = []

            async def fake_deliver(**kwargs):
                delivered.append(kwargs)
                return len(delivered)

            def assert_closed_untouched(case_id: int) -> None:
                snap = store.get_staff_case_with_messages(case_id)
                assert snap is not None
                self.assertEqual(snap["status"], "closed")
                self.assertEqual(snap["closed_by"], "lib_staff")
                self.assertEqual(snap["resolution_note"], "已重置借阅证门禁权限")
                self.assertEqual(
                    [m["content"] for m in snap["messages"]],
                    ["我的借阅证刷闸机失败进不去", "已重置借阅证门禁权限"],
                )

            # A new topic gets its own case, not an automatic clarification or the old closed case.
            next_answers.update(
                {
                    "route": DecisionAnswer(choice="clarify", confidence=0.92),
                    "preset_id": DecisionAnswer(choice="none", confidence=0.95),
                    "case_relation": DecisionAnswer(choice="new_topic", confidence=0.95),
                }
            )
            for idx, (reader_id, closed_id, active_id, expected_active_status) in enumerate(
                [
                    ("o_co_open_c", closed_o_c, open_o_c, "open"),
                    ("o_co_rep_c", closed_r_c, rep_r_c, "replied"),
                ],
                start=1,
            ):
                res = store.ingest_event(
                    {"to_user": "gh_lib", "from_user": reader_id, "msg_type": "text", "msg_id": f"co_c_{idx}", "content": "请问一下那个预约"},
                    classify_message("text", "请问一下那个预约"),
                )
                out = FlushOutcome(batch=res.batch, event_seqs=(res.seq,), route_stage="ready_for_triage")
                plan = asyncio.run(responder.triage(out))
                self.assertEqual(plan.stage_path, "decision_staff")
                self.assertTrue(plan.create_staff_todo)
                self.assertFalse(plan.allow_closed_case_reopen)
                asyncio.run(responder.apply_committed_plan(_commit_ready_for_triage(store, out), plan, deliver_reply_fn=fake_deliver))
                self.assertEqual(delivered, [])
                assert_closed_untouched(closed_id)
                active_snap = store.get_staff_case_with_messages(active_id)
                assert active_snap is not None
                self.assertEqual(active_snap["status"], expected_active_status)

            # staff_action with "请问一下..." alongside an open or replied case must create a NEW case, not hijack older closed case.
            next_answers.clear()
            next_answers.update(
                {
                    "route": DecisionAnswer(choice="staff_action", confidence=0.94),
                    "preset_id": DecisionAnswer(choice="none", confidence=0.95),
                    "case_relation": DecisionAnswer(choice="new_topic", confidence=0.95),
                }
            )
            for idx, (reader_id, closed_id, active_id) in enumerate(
                [
                    ("o_co_open_s", closed_o_s, open_o_s),
                    ("o_co_rep_s", closed_r_s, rep_r_s),
                ],
                start=1,
            ):
                res = store.ingest_event(
                    {"to_user": "gh_lib", "from_user": reader_id, "msg_type": "text", "msg_id": f"co_s_{idx}", "content": "请问一下二楼插座坏了"},
                    classify_message("text", "请问一下二楼插座坏了"),
                )
                out = FlushOutcome(batch=res.batch, event_seqs=(res.seq,), route_stage="ready_for_triage")
                plan = asyncio.run(responder.triage(out))
                self.assertEqual(plan.stage_path, "decision_staff")
                self.assertTrue(plan.create_staff_todo)
                self.assertFalse(plan.allow_closed_case_reopen)
                asyncio.run(responder.apply_committed_plan(_commit_ready_for_triage(store, out), plan, deliver_reply_fn=fake_deliver))
                self.assertEqual(delivered, [])
                assert_closed_untouched(closed_id)
                new_open = [
                    c for c in store.list_staff_cases(status="open")
                    if c["reader_id"] == reader_id and c["case_id"] not in (closed_id, active_id)
                ]
                self.assertEqual(len(new_open), 1)
                self.assertIn("插座坏了", new_open[0]["summary"])
        finally:
            store.close()

    def test_followups_after_clarification_match_closed_cases_on_current_text(self):
        from support_backend.decision_client import DecisionAnswer, DecisionClientError
        from support_backend.filters import classify_message
        from support_backend.schema import FlushOutcome

        now = [1_764_500_000.0]
        store = SupportStore(
            self.db_path,
            merge_enabled=False,
            defer_case_routing_to_triage=True,
            clock=lambda: now[0],
        )
        try:
            closed_at = now[0]
            now[0] += 12 * 3600

            def seed_closed_and_clarify(reader_id: str, *, orig_q: str) -> int:
                closed_case = store.create_staff_case(
                    account_id="gh_lib", reader_id=reader_id, summary="借阅证刷闸机失败",
                    latest_message="我的借阅证刷闸机失败进不去", now_epoch=closed_at,
                )
                store.close_staff_case(
                    closed_case.case_id, resolution_note="已重置借阅证门禁权限",
                    closed_by="lib_staff", now_epoch=closed_at,
                )
                original = store.ingest_event(
                    {"to_user": "gh_lib", "from_user": reader_id, "msg_type": "text", "msg_id": f"original-{reader_id}",
                     "content": orig_q},
                    classify_message("text", orig_q),
                )
                batch = original.batch
                store.commit_batch_generation(batch.batch_id, batch.generation, route_stage="ready_for_triage")
                store.record_outbound_reply(
                    account_id="gh_lib", reader_id=reader_id, trigger_kind="clarify", trigger_ref_id=batch.batch_id,
                    content="请问具体想咨询哪项业务？", delivery_mode="direct_https", status="sent",
                )
                return closed_case.case_id

            case_timeout = seed_closed_and_clarify("o_t2_to", orig_q="预约")
            case_lowconf_new = seed_closed_and_clarify("o_t2_lc_new", orig_q="预约")
            case_lowconf_real = seed_closed_and_clarify("o_t2_lc_real", orig_q="那个进不去")
            now[0] += 30

            mode: dict[str, object] = {"kind": "timeout", "answers": {}}

            class ScriptedDecisionClient:
                def evaluate(self, *, state, questions):
                    if mode["kind"] == "timeout":
                        raise DecisionClientError("timeout")
                    return dict(mode["answers"]), 20

            tier2 = FakeTier2Responder(lambda q, ctx, allow: Tier2Result(outcome="unsupported"))
            responder = SupportResponder(
                store=store,
                preset_catalog=self.catalog,
                decision_client=ScriptedDecisionClient(),
                knowledge_responder=tier2,
            )
            delivered: list[dict[str, object]] = []

            async def fake_deliver(**kwargs):
                delivered.append(kwargs)
                return len(delivered)

            def assert_closed_untouched(case_id: int) -> None:
                snap = store.get_staff_case_with_messages(case_id)
                assert snap is not None
                self.assertEqual(snap["status"], "closed")
                self.assertEqual(snap["closed_by"], "lib_staff")
                self.assertEqual(snap["resolution_note"], "已重置借阅证门禁权限")
                self.assertEqual(
                    [m["content"] for m in snap["messages"]],
                    ["我的借阅证刷闸机失败进不去", "已重置借阅证门禁权限"],
                )

            # 1) After a model timeout, an unrelated follow-up must not reopen the closed case.
            res1 = store.ingest_event(
                {"to_user": "gh_lib", "from_user": "o_t2_to", "msg_type": "text", "msg_id": "t2_to_1", "content": "研习室座位"},
                classify_message("text", "研习室座位"),
            )
            out1 = FlushOutcome(batch=res1.batch, event_seqs=(res1.seq,), route_stage="ready_for_triage")
            plan1 = asyncio.run(responder.triage(out1))
            self.assertEqual(plan1.stage_path, "tier2_fallback")
            self.assertTrue(plan1.create_staff_todo)
            self.assertFalse(plan1.allow_closed_case_reopen)
            asyncio.run(responder.apply_committed_plan(_commit_ready_for_triage(store, out1), plan1, deliver_reply_fn=fake_deliver))
            self.assertEqual(delivered[-1]["content"], FALLBACK_TEMPLATE_REPLY)
            assert_closed_untouched(case_timeout)
            to_open = [c for c in store.list_staff_cases(status="open") if c["reader_id"] == "o_t2_to"]
            self.assertEqual(len(to_open), 1)
            self.assertNotEqual(to_open[0]["case_id"], case_timeout)
            self.assertEqual(to_open[0]["latest_message"], "研习室座位")
            self.assertEqual(tier2.calls[-1]["question"], "研习室座位")

            # 2) A clarification limit fallback keeps an unrelated closed case untouched.
            mode["kind"] = "ok"
            mode["answers"] = {
                "route": DecisionAnswer(choice="clarify", confidence=0.80),
                "preset_id": DecisionAnswer(choice="none", confidence=0.95),
                "case_relation": DecisionAnswer(choice="new_topic", confidence=0.45),
                "message_context": DecisionAnswer(choice="clarified", confidence=0.95),
            }
            res2 = store.ingest_event(
                {"to_user": "gh_lib", "from_user": "o_t2_lc_new", "msg_type": "text", "msg_id": "t2_lc_1", "content": "研习室座位"},
                classify_message("text", "研习室座位"),
            )
            out2 = FlushOutcome(batch=res2.batch, event_seqs=(res2.seq,), route_stage="ready_for_triage")
            plan2 = asyncio.run(responder.triage(out2))
            self.assertEqual(plan2.stage_path, "clarify_limit_fallback")
            self.assertTrue(plan2.create_staff_todo)
            self.assertTrue(plan2.allow_closed_case_reopen)
            asyncio.run(responder.apply_committed_plan(_commit_ready_for_triage(store, out2), plan2, deliver_reply_fn=fake_deliver))
            self.assertEqual(delivered[-1]["content"], FALLBACK_TEMPLATE_REPLY)
            assert_closed_untouched(case_lowconf_new)
            lc_new_open = [c for c in store.list_staff_cases(status="open") if c["reader_id"] == "o_t2_lc_new"]
            self.assertEqual(len(lc_new_open), 1)
            self.assertNotEqual(lc_new_open[0]["case_id"], case_lowconf_new)
            self.assertEqual(lc_new_open[0]["latest_message"], "研习室座位")

            # 3) A genuine match reopens the old case and appends only the actual follow-up.
            mode["answers"] = {
                "route": DecisionAnswer(choice="staff_action", confidence=0.88),
                "preset_id": DecisionAnswer(choice="none", confidence=0.95),
                "case_relation": DecisionAnswer(choice="new_topic", confidence=0.45),
            }
            res3 = store.ingest_event(
                {"to_user": "gh_lib", "from_user": "o_t2_lc_real", "msg_type": "text", "msg_id": "t2_lc_2", "content": "借阅证刷闸机还是失败"},
                classify_message("text", "借阅证刷闸机还是失败"),
            )
            out3 = FlushOutcome(batch=res3.batch, event_seqs=(res3.seq,), route_stage="ready_for_triage")
            plan3 = asyncio.run(responder.triage(out3))
            delivered.clear()
            self.assertTrue(plan3.allow_closed_case_reopen)
            asyncio.run(responder.apply_committed_plan(_commit_ready_for_triage(store, out3), plan3, deliver_reply_fn=fake_deliver))
            self.assertEqual(delivered, [])
            reopened = store.get_staff_case_with_messages(case_lowconf_real)
            assert reopened is not None
            self.assertEqual(reopened["status"], "open")
            self.assertEqual(reopened["messages"][-1]["content"], "借阅证刷闸机还是失败")
        finally:
            store.close()

if __name__ == "__main__":
    unittest.main()
