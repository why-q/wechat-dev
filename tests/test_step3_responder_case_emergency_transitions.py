from __future__ import annotations

import asyncio
import json
from pathlib import Path
import unittest
from unittest.mock import patch
from support_backend import (
    DecisionAnswer,
    SupportResponder,
    SupportStore,
    SystemOneClient,
    Tier2Result,
)

if __package__:
    from tests._step3_responder_fixtures import (
        _PipelineFiltersAndKnowledgeRegressionTestsSupport,
        _commit_ready_for_triage,
    )
else:
    from _step3_responder_fixtures import (
        _PipelineFiltersAndKnowledgeRegressionTestsSupport,
        _commit_ready_for_triage,
    )

class PipelineFiltersAndKnowledgeRegressionTestsCaseEmergencyTransitions(_PipelineFiltersAndKnowledgeRegressionTestsSupport):
    def test_decision_route_emergency_overrides_active_case_and_creates_emergency_case(self):
        from support_backend.decision_client import DecisionAnswer
        from support_backend.filters import EMERGENCY_CONTACT_REPLY, classify_message
        from support_backend.schema import FlushOutcome

        store = SupportStore(self.db_path, merge_enabled=False, defer_case_routing_to_triage=True)
        try:
            # Seed an active replied staff_todo case for the same reader.
            prior_case = store.create_staff_case(
                account_id="gh_lib",
                reader_id="o_emg",
                summary="静音舱预约咨询",
                latest_message="静音舱怎么预约",
            )
            store.mark_staff_case_replied(
                prior_case.case_id,
                "请通过空间预约系统办理。",
                operator_username="lib_staff",
            )

            seen_questions: list[dict[str, object]] = []

            class EmergencyDecisionClient:
                def evaluate(self, *, state, questions):
                    seen_questions.append(questions)
                    return (
                        {
                            "route": DecisionAnswer(choice="emergency", confidence=0.96),
                            "preset_id": DecisionAnswer(choice="none", confidence=0.95),
                            "case_relation": DecisionAnswer(choice="same_case_followup", confidence=0.80),
                        },
                        42,
                    )

            responder = SupportResponder(
                store=store,
                preset_catalog=self.catalog,
                decision_client=EmergencyDecisionClient(),
            )
            delivered: list[dict[str, object]] = []

            async def fake_deliver(**kwargs):
                delivered.append(kwargs)
                return 1

            res = store.ingest_event(
                {
                    "to_user": "gh_lib",
                    "from_user": "o_emg",
                    "msg_type": "text",
                    "msg_id": "emg_dec_1",
                    "content": "四楼天井好像有焦味冒烟了，工作人员快来看看",
                },
                classify_message("text", "四楼天井好像有焦味，工作人员快来看看"),
            )
            outcome = FlushOutcome(batch=res.batch, event_seqs=(res.seq,), route_stage="ready_for_triage")
            plan = asyncio.run(responder.triage(outcome))

            self.assertIn("emergency", seen_questions[0]["route"]["criteria"])
            self.assertEqual(plan.stage_path, "decision_emergency")
            self.assertEqual(plan.reply_text, EMERGENCY_CONTACT_REPLY)
            self.assertEqual(plan.trigger_kind, "emergency")
            self.assertTrue(plan.create_staff_todo)
            self.assertEqual(plan.staff_case_kind, "emergency")

            asyncio.run(responder.apply_committed_plan(_commit_ready_for_triage(store, outcome), plan, deliver_reply_fn=fake_deliver))

            open_cases = store.list_staff_cases(status="open")
            self.assertEqual(len(open_cases), 1)
            self.assertEqual(open_cases[0]["case_kind"], "emergency")
            self.assertNotEqual(open_cases[0]["case_id"], prior_case.case_id)
            # Prior replied case remains untouched.
            replied_cases = store.list_staff_cases(status="replied")
            self.assertEqual([c["case_id"] for c in replied_cases], [prior_case.case_id])
            self.assertEqual(len(delivered), 1)
            self.assertEqual(delivered[0]["trigger_kind"], "emergency")
            self.assertEqual(delivered[0]["content"], EMERGENCY_CONTACT_REPLY)
        finally:
            store.close()

    def test_decision_route_emergency_overrides_same_case_ack_across_active_statuses(self):
        from support_backend.decision_client import DecisionAnswer
        from support_backend.filters import EMERGENCY_CONTACT_REPLY, classify_message
        from support_backend.schema import FlushOutcome

        for idx, prior_status in enumerate(("open", "replied", "closed"), start=1):
            with self.subTest(prior_status=prior_status):
                db_path = Path(self.tmpdir.name) / f"emg_ack_{prior_status}.db"
                store = SupportStore(db_path, merge_enabled=False, defer_case_routing_to_triage=True)
                try:
                    reader_id = f"o_emg_ack_{prior_status}"
                    prior_case = store.create_staff_case(
                        account_id="gh_lib",
                        reader_id=reader_id,
                        summary="静音舱预约咨询",
                        latest_message="静音舱怎么预约",
                    )
                    if prior_status == "replied":
                        store.mark_staff_case_replied(
                            prior_case.case_id,
                            "请通过空间预约系统办理。",
                            operator_username="lib_staff",
                        )
                    elif prior_status == "closed":
                        store.close_staff_case(
                            prior_case.case_id,
                            resolution_note="已处理",
                            closed_by="lib_staff",
                        )

                    class EmergencyWithSameCaseAckClient:
                        def evaluate(self, *, state, questions):
                            return (
                                {
                                    "route": DecisionAnswer(choice="emergency", confidence=0.95),
                                    "preset_id": DecisionAnswer(choice="none", confidence=0.95),
                                    "case_relation": DecisionAnswer(choice="same_case_ack", confidence=0.85),
                                },
                                35,
                            )

                    tier2_calls: list[str] = []

                    class Tier2Recorder:
                        def query(self, question, **kwargs):
                            tier2_calls.append(question)
                            return Tier2Result(outcome="answered", reply_text="无关知识库回答")

                    responder = SupportResponder(
                        store=store,
                        preset_catalog=self.catalog,
                        decision_client=EmergencyWithSameCaseAckClient(),
                        knowledge_responder=Tier2Recorder(),
                    )
                    delivered: list[dict[str, object]] = []

                    async def fake_deliver(**kwargs):
                        delivered.append(kwargs)
                        return len(delivered)

                    msg = "刚才预约的事不用管了，四楼天花板一直往下滴水滴到配电箱，闻到焦味了快来看看"
                    decision = classify_message("text", msg)
                    self.assertEqual(decision.category, "question")
                    res = store.ingest_event(
                        {
                            "to_user": "gh_lib",
                            "from_user": reader_id,
                            "msg_type": "text",
                            "msg_id": f"emg_ack_msg_{idx}",
                            "content": msg,
                        },
                        decision,
                    )
                    outcome = FlushOutcome(
                        batch=res.batch,
                        event_seqs=(res.seq,),
                        route_stage="ready_for_triage",
                    )
                    plan = asyncio.run(responder.triage(outcome))

                    self.assertEqual(plan.stage_path, "decision_emergency")
                    self.assertEqual(plan.reply_text, EMERGENCY_CONTACT_REPLY)
                    self.assertEqual(plan.trigger_kind, "emergency")
                    self.assertTrue(plan.create_staff_todo)
                    self.assertEqual(plan.staff_case_kind, "emergency")
                    self.assertFalse(plan.close_case_on_ack)
                    self.assertEqual(tier2_calls, [])

                    asyncio.run(responder.apply_committed_plan(_commit_ready_for_triage(store, outcome), plan, deliver_reply_fn=fake_deliver))

                    emergency_cases = [
                        c for c in store.list_staff_cases(status="open") if c["case_kind"] == "emergency"
                    ]
                    self.assertEqual(len(emergency_cases), 1)
                    self.assertNotEqual(emergency_cases[0]["case_id"], prior_case.case_id)

                    prior_rows = [
                        c for c in store.list_staff_cases(status=prior_status) if c["case_id"] == prior_case.case_id
                    ]
                    self.assertEqual(len(prior_rows), 1)
                    self.assertEqual(len(delivered), 1)
                    self.assertEqual(delivered[0]["trigger_kind"], "emergency")
                    self.assertEqual(delivered[0]["content"], EMERGENCY_CONTACT_REPLY)
                finally:
                    store.close()

    def test_open_case_same_case_ack_auto_closes_and_gates_tier1b_log_dest(self):
        from support_backend.decision_client import DecisionAnswer
        from support_backend.filters import classify_message
        from support_backend.schema import FlushOutcome

        # 1) High-confidence same_case_ack on an unanswered open case must auto-close
        #    identically to replied cases across all generic routes (no wrong reply, no duplicate case).
        for idx, route in enumerate(("unknown", "clarify", "staff_action", "public_qa")):
            with self.subTest(route=route):
                db_path = Path(self.tmpdir.name) / f"open_ack_{route}.db"
                store = SupportStore(db_path, merge_enabled=False, defer_case_routing_to_triage=True)
                try:
                    reader_id = f"o_open_ack_{idx}"
                    open_case = store.create_staff_case(
                        account_id="gh_lib",
                        reader_id=reader_id,
                        summary="静音舱预约不了",
                        latest_message="静音舱一直约不上怎么回事",
                        case_kind="staff_todo",
                    )

                    class OpenAckDecisionClient:
                        def evaluate(self, *, state, questions):
                            return (
                                {
                                    "route": DecisionAnswer(choice=route, confidence=0.82),
                                    "preset_id": DecisionAnswer(choice="none", confidence=0.95),
                                    "case_relation": DecisionAnswer(choice="same_case_ack", confidence=0.93),
                                },
                                15,
                            )

                    tier2_calls: list[str] = []

                    class FailIfCalledTier2:
                        is_ready = True

                        def query(self, question: str):
                            tier2_calls.append(question)
                            raise AssertionError("Tier 2 must not run for high-confidence same_case_ack")

                    responder = SupportResponder(
                        store=store,
                        preset_catalog=self.catalog,
                        decision_client=OpenAckDecisionClient(),
                        knowledge_responder=FailIfCalledTier2(),
                    )
                    delivered: list[dict[str, object]] = []

                    async def fake_deliver(**kwargs):
                        delivered.append(kwargs)
                        return len(delivered)

                    msg = "我自己约上了，不用麻烦老师了"
                    res = store.ingest_event(
                        {
                            "to_user": "gh_lib",
                            "from_user": reader_id,
                            "msg_type": "text",
                            "msg_id": f"open_ack_msg_{idx}",
                            "content": msg,
                        },
                        classify_message("text", msg),
                    )
                    outcome = FlushOutcome(
                        batch=res.batch,
                        event_seqs=(res.seq,),
                        route_stage="ready_for_triage",
                    )
                    plan = asyncio.run(responder.triage(outcome))
                    self.assertEqual(plan.stage_path, "decision_case_ack_close")
                    self.assertEqual(plan.reply_text, "")
                    self.assertEqual(plan.trigger_kind, "case_ack_close")
                    self.assertEqual(plan.target_staff_case_id, open_case.case_id)
                    self.assertTrue(plan.close_case_on_ack)
                    self.assertFalse(plan.create_staff_todo)
                    self.assertEqual(tier2_calls, [])

                    asyncio.run(responder.apply_committed_plan(_commit_ready_for_triage(store, outcome), plan, deliver_reply_fn=fake_deliver))

                    self.assertEqual(delivered, [])
                    self.assertEqual(store.list_staff_cases(status="open"), [])
                    closed_cases = store.list_staff_cases(status="closed")
                    self.assertEqual(len(closed_cases), 1)
                    self.assertEqual(closed_cases[0]["case_id"], open_case.case_id)
                    self.assertEqual(closed_cases[0]["closed_by"], "auto:reader_ack")
                    self.assertEqual(closed_cases[0]["messages"][-1]["content"], msg)

                    logs = store.query_system_logs(seq=res.seq, limit=50)["items"]
                    decided_logs = [x for x in logs if x.event == "tier1b.decided"]
                    self.assertEqual(len(decided_logs), 1)
                    self.assertEqual(decided_logs[0].flow_stage, "Tier 1b 决策 → 工单致谢结案")
                    transition_logs = [x for x in logs if x.event == "case.transition"]
                    self.assertEqual(len(transition_logs), 1)
                    self.assertEqual(transition_logs[0].detail.get("action"), "auto_close_on_ack")
                finally:
                    store.close()

        # 2) Low-confidence same_case_ack / same_case_followup must NOT auto-close/attach
        #    and tier1b.decided flow_stage must reflect the actual fallback route.
        for idx, (rel, route, expected_stage, expected_dest) in enumerate(
            (
                ("same_case_ack", "unknown", "decision_staff", "人工待办"),
                ("same_case_followup", "staff_action", "decision_staff", "人工待办"),
            )
        ):
            with self.subTest(low_conf_rel=rel):
                db_path = Path(self.tmpdir.name) / f"low_conf_{rel}.db"
                store = SupportStore(db_path, merge_enabled=False, defer_case_routing_to_triage=True)
                try:
                    reader_id = f"o_low_conf_{idx}"
                    open_case = store.create_staff_case(
                        account_id="gh_lib",
                        reader_id=reader_id,
                        summary="静音舱预约不了",
                        latest_message="静音舱一直约不上怎么回事",
                        case_kind="staff_todo",
                    )

                    class LowConfDecisionClient:
                        def evaluate(self, *, state, questions):
                            return (
                                {
                                    "route": DecisionAnswer(choice=route, confidence=0.85),
                                    "preset_id": DecisionAnswer(choice="none", confidence=0.95),
                                    "case_relation": DecisionAnswer(choice=rel, confidence=0.40),
                                },
                                12,
                            )

                    responder = SupportResponder(
                        store=store,
                        preset_catalog=self.catalog,
                        decision_client=LowConfDecisionClient(),
                    )
                    msg = "帮我查一下今天的安排"
                    res = store.ingest_event(
                        {
                            "to_user": "gh_lib",
                            "from_user": reader_id,
                            "msg_type": "text",
                            "msg_id": f"low_conf_msg_{idx}",
                            "content": msg,
                        },
                        classify_message("text", msg),
                    )
                    outcome = FlushOutcome(
                        batch=res.batch,
                        event_seqs=(res.seq,),
                        route_stage="ready_for_triage",
                    )
                    plan = asyncio.run(responder.triage(outcome))
                    self.assertEqual(plan.stage_path, expected_stage)
                    self.assertFalse(plan.close_case_on_ack)

                    logs = store.query_system_logs(seq=res.seq, limit=50)["items"]
                    decided_logs = [x for x in logs if x.event == "tier1b.decided"]
                    self.assertEqual(len(decided_logs), 1)
                    self.assertEqual(decided_logs[0].flow_stage, f"Tier 1b 决策 → {expected_dest}")
                    # Original open case remains open
                    still_open = [c for c in store.list_staff_cases(status="open") if c["case_id"] == open_case.case_id]
                    self.assertEqual(len(still_open), 1)
                finally:
                    store.close()

    def test_decision_payload_excludes_closure_notes_from_reopened_case(self):
        from io import BytesIO
        from support_backend.filters import classify_message
        from support_backend.schema import FlushOutcome

        now = [1_764_500_000.0]
        reader_id = "o_closed"
        original = "我的借阅证刷闸机失败进不去"
        public_reply = "请在服务台重新激活借阅证"
        inbox_reply = "办理时需要出示校园卡"
        closure_note = "私有结案记录，只供馆员查看"
        followup = "补充一下，激活后借阅证还是刷不了"
        with SupportStore(self.db_path, merge_enabled=False, defer_case_routing_to_triage=True, clock=lambda: now[0]) as store:
            case = store.create_staff_case(
                account_id="gh_lib", reader_id=reader_id, summary="借阅证门禁故障", latest_message=original,
            )
            now[0] += 1
            for status, content in (
                ("sent", public_reply), ("sending", "尚未确认的答复"),
                ("failed", "发送失败的答复"), ("shadow", "影子答复"),
            ):
                store.record_outbound_reply(
                    account_id="gh_lib", reader_id=reader_id, trigger_kind="staff_case_reply",
                    trigger_ref_id=case.case_id, content=content, delivery_mode="direct_https", status=status,
                    operator_username="staff",
                )
                store.append_staff_case_reply(case.case_id, content, operator_username="staff")
            for account, reader, case_id in (
                ("other_account", reader_id, case.case_id),
                ("gh_lib", "other_reader", case.case_id),
                ("gh_lib", reader_id, case.case_id + 1),
            ):
                store.record_outbound_reply(
                    account_id=account, reader_id=reader, trigger_kind="staff_case_reply",
                    trigger_ref_id=case_id, content="不属于此工单的答复", delivery_mode="direct_https", status="sent",
                )
            now[0] += 1
            for linked_case_id, content in ((case.case_id, inbox_reply), (None, "未关联工单的答复")):
                store.record_outbound_reply(
                    account_id="gh_lib", reader_id=reader_id, trigger_kind="staff_dashboard_reply",
                    trigger_ref_id=case.case_id, content=content, delivery_mode="direct_https", status="sent",
                    outbox_case_id=linked_case_id,
                )
            store.transfer_staff_case(
                case.case_id, expected_department="circulation", target_department="technology", actor="staff",
            )
            store.close_staff_case(case.case_id, resolution_note=closure_note, closed_by="staff")

            responder = SupportResponder(
                store=store, preset_catalog=self.catalog,
                decision_client=SystemOneClient(base_url="http://127.0.0.1", api_key="test-key", allow_private=True),
            )
            response_body = json.dumps({"answers": {
                name: {"choice": choice, "confidence": 0.95}
                for name, choice in (
                    ("route", "staff_action"), ("preset_id", "none"),
                    ("case_relation", "same_case_followup"), ("campus", "none"),
                )
            }}).encode()

            def triage(text, msg_id):
                result = store.ingest_event(
                    {"to_user": "gh_lib", "from_user": reader_id, "msg_type": "text", "msg_id": msg_id, "content": text},
                    classify_message("text", text),
                )
                return asyncio.run(responder.triage(FlushOutcome(
                    batch=result.batch, event_seqs=(result.seq,), route_stage="ready_for_triage",
                )))

            with patch("support_backend.decision_client._NO_REDIRECT_OPENER.open", side_effect=lambda *args, **kwargs: BytesIO(response_body)) as send:
                now[0] += 1
                closed_plan = triage(followup, "before_reopen")
                self.assertEqual(closed_plan.target_staff_case_id, case.case_id)
                store.append_followup_to_staff_case(case.case_id, merged_text=followup)
                now[0] += 1
                triage("借阅证今天仍然刷不进去", "after_reopen")

            closed_payload, open_payload = (json.loads(call.args[0].data) for call in send.call_args_list)
            expected = [
                {"role": "reader", "content": original},
                {"role": "staff", "content": public_reply},
                {"role": "staff", "content": inbox_reply},
            ]
            for payload, status, messages in (
                (closed_payload, "closed", expected),
                (open_payload, "open", [*expected, {"role": "reader", "content": followup}]),
            ):
                with self.subTest(status=status):
                    self.assertNotIn(closure_note, json.dumps(payload, ensure_ascii=False))
                    self.assertEqual(payload["state"]["active_staff_case"], {
                        "case_id": case.case_id,
                        "status": status,
                        "summary": "借阅证门禁故障",
                        "recent_messages": messages,
                    })

if __name__ == "__main__":
    unittest.main()
