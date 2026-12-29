import json
import unittest
from io import BytesIO
from pathlib import Path
from unittest.mock import Mock, patch

from support_backend import PresetCatalog, SupportResponder, SupportStore
from support_backend.db import TriageTargetUnavailable
from support_backend.decision_client import DecisionAnswer, SystemOneClient
from support_backend.filters import classify_message
from support_backend.presets import PresetDocument
from support_backend.responder import TriagePlan


class SessionTakeoverTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.now = 1_800_000_000.0
        self.store = SupportStore(
            Path(":memory:"), clock=lambda: self.now, merge_enabled=True, defer_case_routing_to_triage=True,
        )
        self.addCleanup(self.store.close)
        self.knowledge = Mock(spec=["query"])
        self.responder = SupportResponder(
            store=self.store,
            preset_catalog=PresetCatalog([
                PresetDocument("hours", "开馆时间", ("开馆时间",), "", "早上八点开馆。", Path("1.开馆时间.md")),
            ]),
            knowledge_responder=self.knowledge,
        )
        self.message_id = 0
        self.sent = []

    def ingest(self, text, *, reader="reader"):
        self.message_id += 1
        return self.store.ingest_event(
            {"to_user": "library", "from_user": reader, "msg_type": "text",
             "msg_id": str(self.message_id), "content": text},
            classify_message("text", text),
        )

    def question(self, text, *, reader="reader"):
        inbound = self.ingest(text, reader=reader)
        return self.store.flush_batch(inbound.batch.batch_id)

    def case_for(self, outcome):
        return self.store.create_staff_case(
            account_id="library", reader_id=outcome.batch.reader_id, summary=outcome.batch.merged_text,
            source_batch_id=outcome.batch.batch_id, source_event_seq=outcome.event_seqs[-1],
        )

    async def route(self, outcome):
        async def deliver(**reply):
            self.sent.append(reply["content"])
            return len(self.sent)

        plan = await self.responder.triage(outcome)
        await self.responder.apply_committed_plan(outcome, plan, deliver_reply_fn=deliver)
        return plan

    def commit(self, outcome, plan):
        return self.store.commit_triage_plan(
            outcome=outcome, plan=plan, expected_maintenance_epoch=self.store.maintenance_epoch,
            stage_path=plan.stage_path, reply_preview=plan.reply_text,
            closed_reopen_window_seconds=3600, persist_outbound=True, shadow_reasons={},
        )

    async def test_first_question_after_handoff_sets_topic_then_unrelated_question_splits(self):
        self.responder.decision_client = Mock()
        self.responder.decision_client.evaluate.return_value = ({
            "route": DecisionAnswer("public_qa", 0.99), "case_relation": DecisionAnswer("new_topic", 0.99),
            "campus": DecisionAnswer("common", 0.99),
        }, 10)
        handoff = self.ingest("人工")
        self.assertTrue(handoff.pending_direct_reply)
        self.now += 45
        text = "我想咨询一下续借问题"
        question = self.question(text)
        plan = await self.route(question)
        self.assertEqual(plan.decision_route, "public_qa")
        case, = self.store.list_staff_cases(status="open")
        self.assertEqual((case["case_id"], case["summary"], case["latest_message"]), (handoff.staff_case_id, text, text))
        self.assertEqual([(m["event_seq"], m["content"]) for m in case["messages"]], [
            (handoff.seq, "人工"), (question.event_seqs[0], text),
        ])
        for seq in (handoff.seq, *question.event_seqs):
            self.assertEqual(self.store.get_inbox_event_target(seq)["staff_case_id"], handoff.staff_case_id)

        other = self.question("开馆时间")
        await self.route(other)
        other_id = self.store.get_batch(other.batch.batch_id).staff_case_id
        self.assertNotEqual(other_id, handoff.staff_case_id)
        self.assertEqual(self.store.get_staff_case_target(other_id)["summary"], "开馆时间")
        self.assertEqual(self.store.get_staff_case_target(handoff.staff_case_id)["latest_message"], text)
        self.assertEqual(self.sent, [])
        self.knowledge.query.assert_not_called()

    async def test_common_public_questions_follow_current_topic_despite_older_replied_case(self):
        await self._replay_topic_followups("续借操作说明", "我想咨询一下续借问题")

    async def test_nearly_identical_old_question_does_not_steal_current_topic(self):
        await self._replay_topic_followups("我想咨询一下续借操作", "请问续借需要怎么操作")

    async def test_steps_first_stays_on_current_topic_before_any_repeated_details(self):
        await self._replay_topic_followups("我想咨询一下续借操作", "请问续借需要怎么操作", steps_first=True)

    async def _replay_topic_followups(self, old_summary, old_message, *, steps_first=False):
        topic = "我想咨询一下续借问题"
        old = self.case_for(self.question(old_summary))
        self.store.append_followup_to_staff_case(old.case_id, merged_text=old_message)
        reply = "这是上次办理的答复。"
        self.store.record_outbound_reply(
            account_id="library", reader_id="reader", trigger_kind="staff_case_reply",
            trigger_ref_id=old.case_id, content=reply, status="sent", delivery_mode="direct_https",
        )
        self.store.mark_staff_case_replied(old.case_id, reply)
        self.now += 60
        handoff = self.ingest("人工")
        self.assertTrue(handoff.pending_direct_reply)
        self.assertNotEqual(handoff.staff_case_id, old.case_id)
        self.responder.decision_client = SystemOneClient(
            base_url="http://127.0.0.1", api_key="test-key", allow_private=True,
        )
        # Replay the observed decision fields at the transport boundary, not the chosen case.
        batches = [
            (topic, "same_case_followup", 0.46, 0.94),
            ("图书能续借几次呢？", "same_case_followup", 1.0, 0.99),
            ("续借需要怎么操作？", "same_case_followup", 1.0, 0.98),
            ("另外，图书馆什么时候开门？", "new_topic", 1.0, 0.99),
        ]
        if steps_first:
            batches[1], batches[2] = batches[2], batches[1]
        ids = [handoff.staff_case_id]
        with patch("support_backend.decision_client._NO_REDIRECT_OPENER.open") as send:
            for text, relation, confidence, campus_confidence in batches:
                send.return_value = BytesIO(json.dumps({"answers": {
                    "route": {"choice": "public_qa", "confidence": 1.0},
                    "preset_id": "none",
                    "case_relation": {"choice": relation, "confidence": confidence},
                    "campus": {"choice": "common", "confidence": campus_confidence},
                }}).encode())
                self.now += 45
                outcome = self.question(text)
                plan = await self.route(outcome)
                self.assertEqual(plan.decision_route, "public_qa")
                state = json.loads(send.call_args.args[0].data)["state"]
                self.assertEqual(state["question"], text)
                active = state["active_staff_case"]
                self.assertEqual(active["case_id"], handoff.staff_case_id, text)
                self.assertNotIn(reply, str(active))
                ids.append(self.store.get_inbox_event_target(outcome.event_seqs[0])["staff_case_id"])
        self.assertEqual(ids[:4], [handoff.staff_case_id] * 4)
        self.assertNotIn(ids[4], (old.case_id, handoff.staff_case_id))
        self.assertEqual(self.store.get_staff_case_target(ids[4])["summary"], batches[-1][0])
        current = self.store.get_staff_case_with_messages(handoff.staff_case_id)
        self.assertEqual(current["summary"], topic)
        self.assertEqual([m["content"] for m in current["messages"]], ["人工", *(b[0] for b in batches[:3])])
        self.assertEqual(self.store.get_staff_case_target(old.case_id)["status"], "replied")
        self.assertEqual(self.sent, [])
        self.knowledge.query.assert_not_called()

    def test_without_takeover_preserves_specific_older_question_match(self):
        old = self.case_for(self.question("借阅证需要如何办理？"))
        self.store.mark_staff_case_replied(old.case_id, "请带上证件。")
        self.case_for(self.question("借阅证遗失问题"))
        self.now += 24 * 3600 + 1
        outcome = self.question("请问借阅证需要如何办理？")
        session_id = self.store.get_session_human_case_id("library", "reader", outcome.event_seqs[-1])
        self.assertIsNone(session_id)
        candidate = self.store.get_latest_active_staff_case(
            "library", "reader", question=outcome.batch.merged_text, session_case_id=session_id,
        )
        self.assertEqual(candidate["case_id"], old.case_id)

    async def test_different_old_topic_still_wins_during_ongoing_takeover(self):
        old = self.case_for(self.question("静音舱预约失败"))
        self.store.mark_staff_case_replied(old.case_id, "请重新登录。")
        self.now += 60
        current = self.case_for(self.question("研讨室预约问题"))
        self.store.append_followup_to_staff_case(current.case_id, merged_text="研讨室预约需要几个人？")
        self.responder.decision_client = Mock()
        self.responder.decision_client.evaluate.return_value = ({
            "route": DecisionAnswer("public_qa", 0.99), "campus": DecisionAnswer("common", 0.99),
            "case_relation": DecisionAnswer("same_case_followup", 1.0),
        }, 10)
        plan = await self.route(self.question("静音舱预约还是不行，怎么操作？"))
        self.assertEqual(plan.target_staff_case_id, old.case_id)
        self.assertEqual(self.store.get_staff_case_target(old.case_id)["status"], "open")
        self.assertEqual(self.store.get_staff_case_target(current.case_id)["latest_message"], "研讨室预约需要几个人？")
        self.assertEqual(self.sent, [])

    async def test_merged_first_detail_prefers_current_handoff_over_matching_historical_case(self):
        old = self.case_for(self.question("静音舱门禁刷卡故障，旧单详情"))
        self.now += 24 * 3600 + 1
        handoff = self.ingest("转人工客服")
        self.ingest("人工")
        self.store.mark_staff_case_replied(handoff.staff_case_id, "请说明具体问题。")
        self.responder.decision_client = Mock()
        self.responder.decision_client.evaluate.return_value = ({
            "route": DecisionAnswer("staff_action", 0.99), "case_relation": DecisionAnswer("new_topic", 0.99),
            "campus": DecisionAnswer("onsite_east_coast", 0.99),
        }, 10)
        first = self.ingest("静音舱门禁刷卡故障")
        second = self.ingest("在东海岸校区")
        outcome = self.store.flush_batch(first.batch.batch_id)
        self.assertEqual(outcome.event_seqs, (first.seq, second.seq))
        await self.route(outcome)
        context = self.responder.decision_client.evaluate.call_args.kwargs["state"]["active_staff_case"]
        self.assertEqual(context["case_id"], handoff.staff_case_id)
        self.assertNotIn("旧单详情", str(context))
        case = self.store.get_staff_case_target(handoff.staff_case_id)
        self.assertEqual((case["status"], case["summary"], case["campus"]),
                         ("open", "静音舱门禁刷卡故障\n在东海岸校区", "east_coast"))
        self.assertEqual(self.store.get_staff_case_target(old.case_id)["latest_message"], old.latest_message)
        self.assertEqual(self.sent, [])

    async def test_stale_first_detail_cannot_replace_topic_or_reopen_finished_handoff(self):
        for change in ("topic", "closed", "ignored"):
            with self.subTest(change=change):
                handoff = self.ingest("人工", reader=change)
                pending = self.question("校园网怎么连接？", reader=change)
                plan = await self.responder.triage(pending)
                if change == "topic":
                    await self.route(self.question("怎么预约研讨室？", reader=change))
                elif change == "closed":
                    self.store.close_staff_case(handoff.staff_case_id)
                else:
                    self.store.ignore_staff_case(handoff.staff_case_id)
                with self.assertRaises(TriageTargetUnavailable):
                    self.commit(pending, plan)
                if change == "topic":
                    self.assertEqual(self.store.get_staff_case_target(handoff.staff_case_id)["summary"], "怎么预约研讨室？")
                    await self.route(pending)
                    self.assertNotEqual(self.store.get_batch(pending.batch.batch_id).staff_case_id, handoff.staff_case_id)
                else:
                    self.assertEqual(self.store.get_staff_case_target(handoff.staff_case_id)["status"], change)
        self.assertEqual(self.sent, [])

    async def test_special_routes_do_not_consume_empty_handoff(self):
        self.responder.decision_client = Mock()
        for route in ("emergency", "feedback"):
            with self.subTest(route=route):
                handoff = self.ingest("人工", reader=route)
                self.responder.decision_client.evaluate.return_value = ({
                    "route": DecisionAnswer(route, 0.99), "case_relation": DecisionAnswer("same_case_followup", 0.99),
                }, 10)
                outcome = self.question("请老师来四楼看一下情况", reader=route)
                committed = self.commit(outcome, await self.responder.triage(outcome))
                if route == "emergency":
                    self.assertEqual(self.store.get_staff_case_target(committed["case_id"])["case_kind"], route)
                else:
                    self.assertIsNotNone(committed["feedback_id"])
                case = self.store.get_staff_case_with_messages(handoff.staff_case_id)
                self.assertEqual([m["content"] for m in case["messages"]], ["人工"])

    def test_direct_batch_and_repeated_handoff_set_topic_only_once(self):
        for deferred in (False, True):
            with self.subTest(deferred=deferred):
                self.store.defer_case_routing_to_triage = deferred
                reader = str(deferred)
                handoff = self.ingest("人工", reader=reader)
                detail = self.ingest("储物柜无法识别人脸", reader=reader)
                if deferred:
                    self.ingest("转人工", reader=reader)
                else:
                    self.store.flush_batch(detail.batch.batch_id)
                self.assertEqual(self.store.get_batch(detail.batch.batch_id).staff_case_id, handoff.staff_case_id)
                self.ingest("开馆时间", reader=reader)
                self.ingest("人工", reader=reader)
                self.assertEqual(self.store.get_staff_case_target(handoff.staff_case_id)["summary"], "储物柜无法识别人脸")

    async def test_replied_case_blocks_greetings_exact_and_rag_until_every_case_ends(self):
        first = self.case_for(self.question("储物柜无法识别人脸"))
        self.store.mark_staff_case_replied(first.case_id, "已经联系馆员处理。")
        self.assertFalse(self.ingest("你好").pending_direct_reply)

        for text in ("开馆时间", "可以带水进入阅览室吗？"):
            plan = await self.route(self.question(text))
            self.assertTrue(plan.create_staff_todo)
            self.assertEqual(plan.reply_text, "")
        self.assertEqual(self.sent, [])
        self.knowledge.query.assert_not_called()
        cases = {row["summary"]: row["case_id"] for row in self.store.list_staff_cases(status="open")}
        self.assertEqual(cases.keys(), {"开馆时间", "可以带水进入阅览室吗？"})
        self.assertEqual(self.store.get_staff_case_target(first.case_id)["status"], "replied")

        self.store.close_staff_case(first.case_id)
        self.store.ignore_staff_case(cases["开馆时间"])
        self.assertFalse(self.ingest("您好").pending_direct_reply)
        self.store.close_staff_case(cases["可以带水进入阅览室吗？"])
        self.assertTrue(self.ingest("你好").pending_direct_reply)
        await self.route(self.question("开馆时间"))
        self.assertEqual(self.sent, ["早上八点开馆。"])

    async def test_old_explicit_case_only_reclaims_new_session_when_its_topic_returns(self):
        self.ingest("校园卡验证异常：静音舱门禁刷卡故障")
        handoff = self.ingest("人工")
        self.assertTrue(handoff.pending_direct_reply)
        self.store.mark_staff_case_replied(handoff.staff_case_id, "请重新刷校园卡。")
        self.now += 24 * 3600 + 1

        opening = self.question("开馆时间")
        self.assertFalse(self.store.session_has_human_case("library", "reader", opening.event_seqs[-1]))
        await self.route(opening)
        self.assertEqual(self.sent, ["早上八点开馆。"])

        other = self.case_for(self.question("校园卡验证异常：自助打印机扣费失败"))
        continuation = self.question("校园卡验证异常，静音舱门禁刷卡还是不行")
        plan = await self.route(continuation)
        self.assertEqual(plan.target_staff_case_id, handoff.staff_case_id)
        self.assertEqual(self.store.get_staff_case_target(handoff.staff_case_id)["status"], "open")
        self.store.close_staff_case(other.case_id)
        self.assertTrue(self.store.session_has_human_case("library", "reader", continuation.event_seqs[-1]))
        self.assertFalse(self.ingest("你好").pending_direct_reply)
        self.assertEqual(self.sent, ["早上八点开馆。"])

        self.now += 24 * 3600 + 1
        new_handoff = self.ingest("人工")
        self.assertNotEqual(new_handoff.staff_case_id, handoff.staff_case_id)
        self.assertTrue(new_handoff.pending_direct_reply)

    def test_rolling_session_keeps_replied_case_after_multiple_days_of_contact(self):
        case = self.case_for(self.question("自助借书机识别错误"))
        self.store.mark_staff_case_replied(case.case_id, "正在核实。")
        for _ in range(2):
            self.now += 24 * 3600
            greeting = self.ingest("你好")
            self.assertTrue(self.store.session_has_human_case("library", "reader", greeting.seq))
            self.assertFalse(greeting.pending_direct_reply)
        self.now += 24 * 3600 + 1
        self.assertTrue(self.ingest("你好").pending_direct_reply)
        self.assertEqual(self.store.get_staff_case_target(case.case_id)["status"], "replied")

    def test_only_confirmed_staff_exchange_extends_rolling_takeover(self):
        sources = {status: self.question("校园卡异常", reader=status) for status in ("sent", "failed", "shadow")}
        cases = {status: self.case_for(source) for status, source in sources.items()}
        self.now += 23 * 3600
        for status, source in sources.items():
            self.store.record_outbound_reply(
                account_id="library", reader_id=status, trigger_kind="staff_case_reply",
                trigger_ref_id=cases[status].case_id, content="请到服务台核实。", status=status,
                delivery_mode="shadow" if status == "shadow" else "direct_https",
                outbox_event_seq=source.event_seqs[-1],
            )
        self.now += 3601
        for status in sources:
            with self.subTest(status=status):
                greeting = self.ingest("你好", reader=status)
                self.assertEqual(greeting.pending_direct_reply, status != "sent")

    def test_takeover_after_greeting_ingest_cancels_unclaimed_send(self):
        greeting = self.ingest("你好")
        self.assertTrue(greeting.pending_direct_reply)
        handoff = self.ingest("人工")
        self.assertTrue(handoff.pending_direct_reply)
        self.assertEqual(self.store.record_outbound_reply(
            account_id="library", reader_id="reader", trigger_kind="greeting", trigger_ref_id=greeting.seq,
            content="你好。", delivery_mode="direct_https", status="sending", consume_inbound_event_seq=greeting.seq,
        ), 0)
        _, pending = self.store.pending_inbound_replies()
        self.assertEqual([(row["event_seq"], row["reply_kind"]) for row in pending], [(handoff.seq, "fallback_staff")])

    def test_takeover_between_triage_and_commit_creates_a_separate_silent_case(self):
        outcome = self.question("校园卡怎么挂失？")
        existing = self.case_for(self.question("自助打印机卡纸"))
        committed = self.commit(outcome, TriagePlan(
            stage_path="decision_clarify", clarified_already=False, combined_question="校园卡怎么挂失？",
            reply_text="请问已登录系统了吗？", trigger_kind="clarify",
        ))
        self.assertIsNotNone(committed["case_id"])
        self.assertNotEqual(committed["case_id"], existing.case_id)
        self.assertEqual(committed["reply_preview"], "")
        self.assertEqual(self.store.get_staff_case_target(committed["case_id"])["summary"], "校园卡怎么挂失？")
        self.assertEqual(self.store.list_outbound_replies(), [])

    def test_first_case_ack_is_allowed_but_following_case_does_not_send_one(self):
        first = self.question("自助借书机识别错误")
        plan = TriagePlan(
            stage_path="decision_staff", clarified_already=False, combined_question=first.batch.merged_text,
            reply_text="已经登记给馆员。", trigger_kind="fallback_staff", create_staff_todo=True,
        )
        pending = self.commit(first, plan)
        self.assertGreater(self.store.claim_triage_reply(
            pending["run_id"], self.store.maintenance_epoch, recovering=False, shadow=False,
        ), 0)
        second = self.question("储物柜无法识别人脸")
        committed = self.commit(second, TriagePlan(
            stage_path="decision_staff", clarified_already=False, combined_question=second.batch.merged_text,
            reply_text="已经登记给馆员。", trigger_kind="fallback_staff", create_staff_todo=True,
        ))
        self.assertNotEqual(committed["case_id"], pending["case_id"])
        self.assertIsNone(committed["reply_id"])

    def test_outbox_claim_rechecks_takeover_but_allows_emergency(self):
        for recovering in (False, True):
            with self.subTest(recovering=recovering):
                reader = f"reader-{recovering}"
                answer = self.question("开馆时间", reader=reader)
                pending = self.commit(answer, TriagePlan(
                    stage_path="exact_alias", clarified_already=False, combined_question="开馆时间",
                    reply_text="早上八点开馆。", trigger_kind="preset_exact",
                ))
                self.assertEqual(pending["outbound_status"], "pending")
                self.case_for(self.question("静音舱门禁刷卡故障", reader=reader))
                self.assertEqual(self.store.claim_triage_reply(
                    pending["run_id"], self.store.maintenance_epoch, recovering=recovering, shadow=False,
                ), 0)
                self.assertEqual(self.store.list_outbound_replies()[0]["status"], "cancelled")

                emergency = self.question("四楼天井好像有焦味，工作人员快来看看", reader=reader)
                emergency_reply = self.commit(emergency, TriagePlan(
                    stage_path="decision_emergency", clarified_already=False, combined_question=emergency.batch.merged_text,
                    reply_text="请立即联系急救服务。", trigger_kind="emergency",
                    create_staff_todo=True, staff_case_kind="emergency",
                ))
                self.assertGreater(self.store.claim_triage_reply(
                    emergency_reply["run_id"], self.store.maintenance_epoch, recovering=recovering, shadow=False,
                ), 0)
                feedback = self.ingest("反馈：建议增加自习插座", reader=reader)
                self.assertEqual(feedback.filter_decision.category, "feedback")
                self.assertTrue(feedback.pending_direct_reply)

    def test_short_ack_closes_only_non_emergency_replied_case(self):
        for kind in ("emergency", "staff_todo"):
            for text in ("谢谢老师", "收到，明白了"):
                with self.subTest(kind=kind, text=text):
                    reader = f"{kind}-{text}"
                    case = self.store.create_staff_case(
                        account_id="library", reader_id=reader, summary="四楼现场故障", case_kind=kind,
                    )
                    self.store.mark_staff_case_replied(case.case_id, "馆员正在处理。")
                    ack = self.ingest(text, reader=reader)
                    self.assertIsNone(ack.batch)
                    self.assertEqual(ack.staff_case_id, case.case_id if kind == "staff_todo" else None)
                    self.assertEqual(
                        self.store.get_staff_case_target(case.case_id)["status"],
                        "replied" if kind == "emergency" else "closed",
                    )

    async def test_semantic_ack_retains_emergency_case_and_followup(self):
        decision = Mock()
        self.responder.decision_client = decision
        for kind in ("emergency", "staff_todo"):
            for status in ("open", "replied"):
                with self.subTest(kind=kind, status=status):
                    reader = f"{kind}-{status}"
                    case = self.store.create_staff_case(
                        account_id="library", reader_id=reader, summary="四楼现场故障", case_kind=kind,
                    )
                    if status == "replied":
                        self.store.mark_staff_case_replied(case.case_id, "馆员正在处理。")
                    answers = {
                        "route": DecisionAnswer(choice="unknown", confidence=0.95),
                        "case_relation": DecisionAnswer(choice="same_case_ack", confidence=0.95),
                    }
                    decision.evaluate.return_value = (answers, 15)
                    ack = self.question("已经按老师说的处理好了，不用麻烦您了", reader=reader)
                    plan = await self.route(ack)
                    self.assertEqual(plan.target_staff_case_id, case.case_id)
                    self.assertEqual(plan.close_case_on_ack, kind == "staff_todo")
                    self.assertEqual(
                        self.store.get_staff_case_target(case.case_id)["status"],
                        status if kind == "emergency" else "closed",
                    )
                    if kind == "emergency":
                        self.assertEqual(self.store.list_triage_runs(limit=1)[0]["stage_path"], "decision_case_ack_not_closed")
                        logs = self.store.query_system_logs(seq=ack.event_seqs[-1], limit=50)["items"]
                        self.assertFalse(any(log.event == "case.transition" for log in logs))
                        decision.evaluate.return_value = ({
                            **answers,
                            "case_relation": DecisionAnswer(choice="same_case_followup", confidence=0.95),
                        }, 15)
                        followup = await self.route(self.question("馆员什么时候到四楼看看？", reader=reader))
                        self.assertTrue(followup.append_to_staff_case)
                        self.assertEqual(followup.target_staff_case_id, case.case_id)
                        self.assertEqual(self.store.get_staff_case_target(case.case_id)["status"], "open")
        self.assertEqual(self.sent, [])
        self.knowledge.query.assert_not_called()

    def test_direct_ack_writes_do_not_close_emergency_cases(self):
        for status in ("open", "replied"):
            with self.subTest(status=status):
                case = self.store.create_staff_case(
                    account_id="library", reader_id=status, summary="四楼现场故障", case_kind="emergency",
                )
                if status == "replied":
                    self.store.mark_staff_case_replied(case.case_id, "馆员正在处理。")
                self.assertIsNone(self.store.close_replied_staff_case_on_ack(case.case_id, ack_text="谢谢"))
                self.assertEqual(self.store.get_staff_case_target(case.case_id)["status"], status)
                ack = self.question("已经按老师说的处理好了，不用麻烦您了", reader=status)
                committed = self.commit(ack, TriagePlan(
                    stage_path="decision_case_ack_close", clarified_already=False, combined_question=ack.batch.merged_text,
                    trigger_kind="case_ack_close", target_staff_case_id=case.case_id, close_case_on_ack=True,
                ))
                self.assertTrue(committed["ack_close_skipped"])
                self.assertEqual(committed["stage_path"], "decision_case_ack_not_closed")
                self.assertEqual(self.store.get_staff_case_target(case.case_id)["status"], status)
