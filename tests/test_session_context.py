from __future__ import annotations

from io import BytesIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from support_backend import (
    DecisionAnswer,
    DecisionClientError,
    PresetCatalog,
    PresetDocument,
    SupportPipeline,
    SupportResponder,
    SupportStore,
    SystemOneClient,
    Tier2KnowledgeResponder,
    Tier2Result,
)
from support_backend.filters import FilterDecision
from support_backend.llm_client import _parse_chat_decision_json
from support_backend.responder import WaitForSupplement


ACCOUNT = "library"
READER = "reader"
DAY = 24 * 3600


class SessionContextTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.now = 1_800_000_000.0
        self.serial = 0
        self.store = self.enterContext(SupportStore(
            Path(temp) / "support.db", clock=lambda: self.now, merge_enabled=False,
            defer_case_routing_to_triage=True,
        ))

    def message(self, text, *, category="question", account=ACCOUNT, reader=READER, finish=True, msg_type="text"):
        self.serial += 1
        self.now += 1
        event = self.store.ingest_event(
            {"to_user": account, "from_user": reader, "msg_id": str(self.serial),
             "msg_type": msg_type, "content": text},
            FilterDecision(category=category, reason="test", normalized_text=text),
        )
        if finish and event.batch is not None:
            self.commit(event)
        return event

    def commit(self, event):
        committed, _ = self.store.commit_batch_generation(
            event.batch.batch_id, event.batch.generation, route_stage="ready_for_triage",
        )
        self.assertIsNotNone(committed)
        return committed

    def reply(self, kind, ref, content, *, status="sent", account=ACCOUNT, reader=READER, **fields):
        self.now += 1
        self.store.record_outbound_reply(
            account_id=account, reader_id=reader, trigger_kind=kind, trigger_ref_id=ref,
            content=content, status=status, delivery_mode="direct_https", **fields,
        )

    def prepare(self, event):
        outcome = self.store.prepare_immediate_generation(event.batch.batch_id, event.batch.generation)
        self.assertIsNotNone(outcome)
        return outcome

    def load(self, event):
        return self.store.get_effective_message_history(
            ACCOUNT, READER, batch_id=event.batch.batch_id, source_seq=event.seq,
            received_at_epoch=event.received_at_epoch,
        )

    def test_history_window_order_scope_and_no_round_cap(self):
        old = self.message("超过窗口的来信")
        first = "  图书馆可以访问知网吗？\n"
        boundary = self.message(first)
        anchor = boundary.received_at_epoch + DAY
        self.reply("tier2_short", old.batch.batch_id, "旧问题的近期确认回复")
        expected = [
            {"role": "reader", "content": first},
            {"role": "assistant", "content": "旧问题的近期确认回复"},
        ]
        for i in range(7):
            question = f"第 {i} 个问题"
            answer = f"第 {i} 个答复"
            event = self.message(question)
            self.reply("staff_dashboard_reply", event.seq, answer)
            expected.extend(({"role": "reader", "content": question}, {"role": "staff", "content": answer}))
        image = self.message("", category="unsupported", msg_type="image")
        self.reply("staff_dashboard_reply", image.seq, "", msg_type="image")
        self.message("https://example.invalid/private-link", category="unsupported", msg_type="link")
        expected.extend((
            {"role": "reader", "content": "[图片消息]"},
            {"role": "staff", "content": "[图片回复]"},
            {"role": "reader", "content": "[链接消息]"},
        ))
        self.message("另一公众号来信", account="branch")
        self.message("另一读者来信", reader="other")
        self.reply("tier2_short", boundary.batch.batch_id, "另一公众号答复", account="branch")
        self.reply("tier2_short", boundary.batch.batch_id, "另一读者答复", reader="other")
        self.now = anchor - 1
        first_bubble = self.message("我想问", finish=False)
        current = self.message("手机也可以吗？", finish=False)
        self.assertEqual(current.batch.batch_id, first_bubble.batch.batch_id)

        self.assertEqual(self.load(current), expected[1:])
        self.assertEqual(self.load(first_bubble), expected)

    def test_history_excludes_ignored_unconfirmed_and_case_private_content(self):
        valid = self.message("如何查图书所在楼层？")
        self.reply("tier2_short", valid.batch.batch_id, "请查看书刊检索结果。")
        for status in ("shadow", "pending", "sending", "unknown", "failed"):
            self.reply("tier2_short", valid.batch.batch_id, f"不应公开：{status}", status=status)
        ignored = self.message("稍后忽略这条问题")
        self.reply("staff_dashboard_reply", ignored.seq, "稍后忽略这条问题的答复")
        self.assertIsNotNone(self.store.ignore_inbox_event(ignored.seq))
        self.message("不应公开的灰度口令", category="gray_enroll")
        private = self.message("工单专用：个人借阅问题")
        case = self.store.create_staff_case(
            account_id=ACCOUNT, reader_id=READER, summary="工单内部摘要", latest_message="工单内部内容",
            source_batch_id=private.batch.batch_id, source_event_seq=private.seq,
        )
        self.store.append_staff_case_reply(case.case_id, "馆员内部备注", operator_username="staff")
        self.reply("staff_case_reply", case.case_id, "已送达的工单私信")
        self.reply("staff_dashboard_reply", private.seq, "未显式标为工单的私信")
        self.store.close_staff_case(case.case_id, resolution_note="内部结案详情")
        current = self.message("这要怎么查？", finish=False)

        self.assertEqual(self.load(current), [
            {"role": "reader", "content": "如何查图书所在楼层？"},
            {"role": "assistant", "content": "请查看书刊检索结果。"},
        ])

    async def test_followup_uses_relevant_history_for_routing_and_rag_only(self):
        old = self.message("想办理图书预约。")
        self.reply("clarify", old.batch.batch_id, "请问要预约哪本书？")
        prior = self.message("图书馆可以访问知网吗？")
        self.reply("tier2_short", prior.batch.batch_id, "可以通过图书馆的知网入口访问。")
        self.message("图书馆周日几点开门？")
        current = self.message("手机也可以吗？", finish=False)
        decision = Mock(spec=SystemOneClient)
        knowledge = Mock(spec=Tier2KnowledgeResponder)
        knowledge.query.side_effect = lambda question, **_: Tier2Result(
            outcome="answered" if "知网" in question and "周日" not in question and "预约" not in question else "unsupported",
            reply_text="手机可打开数据库入口。",
        )

        def decide(*, state, questions):
            if state["question"] == "手机也可以吗？":
                for key, turn in state.get("conversation_history", {}).items():
                    if "知网入口" in turn["content"] and key in questions["message_context"]["criteria"]:
                        return ({"route": DecisionAnswer(choice="public_qa", confidence=0.95),
                                 "message_context": DecisionAnswer(choice=key, confidence=0.95)}, 1)
            return ({"route": DecisionAnswer(choice="clarify", confidence=0.95)}, 1)

        decision.evaluate.side_effect = decide
        responder = SupportResponder(
            store=self.store, preset_catalog=PresetCatalog([]), decision_client=decision, knowledge_responder=knowledge,
        )
        plan = await responder.triage(self.prepare(current))

        self.assertEqual(plan.reply_text, "手机可打开数据库入口。")
        self.assertEqual(plan.combined_question, "手机也可以吗？")
        self.assertFalse(plan.clarified_already)
        self.assertIn("手机也可以吗？", knowledge.query.call_args.args[0])
        self.assertTrue(knowledge.query.call_args.kwargs["allow_clarify"])
        self.assertEqual(decision.evaluate.call_count, 1)

        self.commit(current)
        unrelated = self.message("怎样预约研讨室？", finish=False)
        decision.evaluate.return_value = ({"route": DecisionAnswer(choice="public_qa", confidence=0.95),
                                           "message_context": DecisionAnswer(choice="new_topic", confidence=0.95)}, 1)
        decision.evaluate.side_effect = None
        knowledge.query.side_effect = None
        knowledge.query.return_value = Tier2Result(outcome="answered", reply_text="请使用研讨室预约系统。")
        plan = await responder.triage(self.prepare(unrelated))
        self.assertIn("new_topic", decision.evaluate.call_args.kwargs["questions"]["message_context"]["criteria"])
        knowledge.query.assert_called_with("怎样预约研讨室？", clarification_context="", allow_clarify=True)
        self.assertEqual(plan.combined_question, "怎样预约研讨室？")
        self.assertEqual(plan.reply_text, "请使用研讨室预约系统。")
        self.assertFalse(plan.clarified_already)

    async def test_standalone_public_question_wins_over_conflicting_old_ticket_match(self):
        old = self.message("我的静音舱预约页面打不开")
        case = self.store.create_staff_case(
            account_id=ACCOUNT, reader_id=READER, summary="静音舱预约故障",
            source_batch_id=old.batch.batch_id, source_event_seq=old.seq,
        )
        self.store.mark_staff_case_replied(case.case_id, "请重新登录。")
        self.now += DAY
        decision = Mock(spec=SystemOneClient)
        answers = {
            "route": DecisionAnswer(choice="public_qa", confidence=0.97),
            "preset_id": DecisionAnswer(choice="hours", confidence=0.98),
            "case_relation": DecisionAnswer(choice="same_case_followup", confidence=0.90),
            "message_context": DecisionAnswer(choice="standalone", confidence=0.97),
        }
        decision.evaluate.return_value = (answers, 1)
        responder = SupportResponder(
            store=self.store, decision_client=decision,
            preset_catalog=PresetCatalog([
                PresetDocument("hours", "开馆时间", ("开馆时间",), "", "早上八点开馆。", Path("1.开馆时间.md")),
            ]),
        )
        current = self.message("图书馆平时几点开门呀？", finish=False)
        plan = await responder.triage(self.prepare(current))
        self.assertEqual(decision.evaluate.call_args.kwargs["state"]["active_staff_case"]["case_id"], case.case_id)
        self.assertEqual(plan.reply_text, "早上八点开馆。")
        self.assertFalse(plan.append_to_staff_case)
        self.commit(current)

        answers["message_context"] = DecisionAnswer(choice="case_followup", confidence=0.98)
        followup = self.message("按您说的试过了，还是不行", finish=False)
        plan = await responder.triage(self.prepare(followup))
        self.assertTrue(plan.append_to_staff_case)
        self.assertEqual(plan.target_staff_case_id, case.case_id)
        self.assertEqual(plan.reply_text, "")

    async def test_wait_with_no_history_but_not_when_forced_or_committed(self):
        decision = Mock(spec=SystemOneClient)

        def decide(*, state, questions):
            return ({"route": DecisionAnswer(choice="clarify", confidence=0.95),
                     "message_context": DecisionAnswer(choice="wait", confidence=0.95)}, 1)

        decision.evaluate.side_effect = decide
        knowledge = Mock(spec=Tier2KnowledgeResponder)
        responder = SupportResponder(
            store=self.store, preset_catalog=PresetCatalog([]), decision_client=decision, knowledge_responder=knowledge,
        )
        current = self.message("我想问一下图书馆那个……", finish=False)
        outcome = self.prepare(current)
        with self.assertRaises(WaitForSupplement):
            await responder.triage(outcome)
        self.assertNotIn("conversation_history", decision.evaluate.call_args.kwargs["state"])
        self.assertIn("wait", decision.evaluate.call_args.kwargs["questions"]["message_context"]["criteria"])
        knowledge.query.assert_not_called()

        self.assertEqual((await responder.triage(outcome, allow_wait=False)).stage_path, "decision_clarify")
        self.assertEqual((await responder.triage(self.commit(current))).stage_path, "decision_clarify")

        self.store.merge_enabled = True
        legacy = self.message("还有另一个咨询是……", finish=False)
        flushed = self.store.flush_batch(legacy.batch.batch_id)
        self.assertEqual((await responder.triage(flushed)).stage_path, "decision_clarify")

    async def test_confirmed_clarification_after_thirty_minutes_can_still_be_answered(self):
        original_text = "如何访问知网？"
        original = self.message(original_text)
        prompt = "请问是在校内还是校外访问？"
        self.reply("clarify", original.batch.batch_id, prompt)
        other = self.message("我想办理图书预约。")
        self.reply("clarify", other.batch.batch_id, "请问要预约哪本书？")
        self.now += 31 * 60
        current = self.message("在校外。", finish=False)
        decision = Mock(spec=SystemOneClient)
        knowledge = Mock(spec=Tier2KnowledgeResponder)

        def decide(*, state, questions):
            ref = next(key for key, turn in state["conversation_history"].items()
                       if turn["content"] == original_text and key in questions["clarification_ref"]["criteria"])
            return ({"route": DecisionAnswer(choice="public_qa", confidence=0.95),
                     "message_context": DecisionAnswer(choice="clarified", confidence=0.95),
                     "clarification_ref": DecisionAnswer(choice=ref, confidence=0.95)}, 1)

        decision.evaluate.side_effect = decide
        knowledge.query.return_value = Tier2Result(outcome="answered", reply_text="校外可用远程访问服务。")
        responder = SupportResponder(
            store=self.store, preset_catalog=PresetCatalog([]), decision_client=decision, knowledge_responder=knowledge,
        )

        plan = await responder.triage(self.prepare(current))

        decision.evaluate.assert_called_once()
        call = decision.evaluate.call_args.kwargs
        self.assertEqual(call["state"]["question"], "在校外。")
        self.assertIn({"role": "assistant", "kind": "clarify", "content": prompt},
                      call["state"]["conversation_history"].values())
        self.assertIn("clarified", call["questions"]["message_context"]["criteria"])
        knowledge.query.assert_called_once_with("在校外。", clarification_context=original_text, allow_clarify=False)
        self.assertTrue(plan.clarified_already)
        self.assertEqual(plan.combined_question, "在校外。")
        self.assertEqual(plan.reply_text, "校外可用远程访问服务。")

    async def test_confirmed_clarification_still_ambiguous_goes_to_staff(self):
        original = self.message("我想办预约。")
        prompt = "您想预约图书还是研讨室？"
        self.reply("clarify", original.batch.batch_id, prompt)
        current = self.prepare(self.message("就是之前那个。", finish=False))
        decision = Mock(spec=SystemOneClient)
        knowledge = Mock(spec=Tier2KnowledgeResponder)
        knowledge.query.return_value = Tier2Result(outcome="need_clarify", clarify_question=prompt)
        responder = SupportResponder(
            store=self.store, preset_catalog=PresetCatalog([]), decision_client=decision, knowledge_responder=knowledge,
        )

        for route, stage in (("clarify", "clarify_limit_fallback"), ("public_qa", "tier2_fallback")):
            with self.subTest(route=route):
                decision.evaluate.return_value = ({"route": DecisionAnswer(choice=route, confidence=0.95),
                                                   "message_context": DecisionAnswer(choice="clarified", confidence=0.95)}, 1)
                plan = await responder.triage(current)
                self.assertEqual(plan.stage_path, stage)
                self.assertTrue(plan.clarified_already)
                self.assertTrue(plan.create_staff_todo)
                self.assertNotIn(prompt, plan.reply_text)
        knowledge.query.assert_called_once_with("就是之前那个。", clarification_context="", allow_clarify=False)

    async def test_no_decision_model_does_not_repeat_a_sent_clarification(self):
        original = self.message("我想办预约。")
        prompt = "您想预约图书还是研讨室？"
        self.reply("clarify", original.batch.batch_id, prompt)
        current = self.message("就是之前那个。", finish=False)
        knowledge = Mock(spec=Tier2KnowledgeResponder)
        knowledge.query.return_value = Tier2Result(outcome="need_clarify", clarify_question=prompt)
        responder = SupportResponder(store=self.store, preset_catalog=PresetCatalog([]), knowledge_responder=knowledge)

        plan = await responder.triage(self.prepare(current))

        knowledge.query.assert_called_once_with("就是之前那个。", clarification_context="", allow_clarify=False)
        self.assertTrue(plan.create_staff_todo)
        self.assertFalse(plan.clarified_already)
        self.assertNotIn(prompt, plan.reply_text)

        self.commit(current)
        self.now += DAY
        later = self.message("怎么预约？", finish=False)
        plan = await responder.triage(self.prepare(later))

        knowledge.query.assert_called_with("怎么预约？", clarification_context="", allow_clarify=True)
        self.assertEqual(plan.trigger_kind, "clarify")
        self.assertEqual(plan.reply_text, prompt)

    async def test_unconfirmed_clarification_prompt_reaches_neither_model(self):
        original_text = "我想办理图书预约。"
        original = self.message(original_text)
        prompt = "只留下了草稿的澄清问题"
        self.reply("clarify", original.batch.batch_id, prompt, status="unknown")
        current = self.message("是已借出的书。", finish=False)
        decision = Mock(spec=SystemOneClient)
        decision.evaluate.return_value = ({"route": DecisionAnswer(choice="public_qa", confidence=0.95),
                                           "message_context": DecisionAnswer(choice="clarified", confidence=0.95)}, 1)
        knowledge = Mock(spec=Tier2KnowledgeResponder)
        knowledge.query.return_value = Tier2Result(outcome="answered", reply_text="可在读者中心预约。")
        responder = SupportResponder(
            store=self.store, preset_catalog=PresetCatalog([]), decision_client=decision, knowledge_responder=knowledge,
        )

        plan = await responder.triage(self.prepare(current))

        call = decision.evaluate.call_args.kwargs
        self.assertNotIn(prompt, json.dumps(call["state"], ensure_ascii=False))
        self.assertEqual(list(call["state"]["conversation_history"].values()), [
            {"role": "reader", "content": original_text},
        ])
        self.assertNotIn("clarified", call["questions"]["message_context"]["criteria"])
        self.assertNotIn("clarification_ref", call["questions"])
        knowledge.query.assert_called_once_with("是已借出的书。", clarification_context="", allow_clarify=True)
        self.assertFalse(plan.clarified_already)
        self.assertEqual(plan.reply_text, "可在读者中心预约。")

    async def test_ignored_clarification_fragment_stays_out_of_both_models(self):
        first = self.message("请问如何办理预约？", finish=False)
        ignored_text = "请勿继续使用这一部分。"
        second = self.message(ignored_text)
        self.assertEqual(first.batch.batch_id, second.batch.batch_id)
        prompt = "您咨询的是图书预约吗？"
        self.reply("clarify", second.batch.batch_id, prompt, outbox_event_seq=second.seq)
        self.assertIsNotNone(self.store.ignore_inbox_event(second.seq))
        current = self.message("图书馆有研讨室吗？", finish=False)
        decision = Mock(spec=SystemOneClient)
        decision.evaluate.return_value = ({"route": DecisionAnswer(choice="public_qa", confidence=0.95)}, 1)
        knowledge = Mock(spec=Tier2KnowledgeResponder)
        knowledge.query.return_value = Tier2Result(outcome="answered", reply_text="有研讨室。")
        responder = SupportResponder(
            store=self.store, preset_catalog=PresetCatalog([]), decision_client=decision, knowledge_responder=knowledge,
        )

        plan = await responder.triage(self.prepare(current))

        state = json.dumps(decision.evaluate.call_args.kwargs["state"], ensure_ascii=False)
        self.assertNotIn(ignored_text, state)
        self.assertNotIn(prompt, state)
        knowledge.query.assert_called_once_with("图书馆有研讨室吗？", clarification_context="", allow_clarify=True)
        self.assertEqual(plan.combined_question, "图书馆有研讨室吗？")

    async def test_exact_answer_and_greeting_skip_decision(self):
        self.message("已有的来信")
        decision = Mock(spec=SystemOneClient)
        catalog = PresetCatalog([
            PresetDocument("renewal", "图书续借", ("图书续借",), "", "从读者中心办理续借。", Path("1.续借.md")),
        ])
        responder = SupportResponder(store=self.store, preset_catalog=catalog, decision_client=decision)
        exact = self.message("图书续借？", finish=False)
        plan = await responder.triage(self.prepare(exact))
        self.assertEqual(plan.reply_text, "从读者中心办理续借。")

        pipeline = SupportPipeline(self.store, responder=responder, triage_fn=responder.triage)
        payload = {"to_user": ACCOUNT, "from_user": READER, "msg_type": "text", "msg_id": "hi", "content": "你好"}
        greeting = pipeline.ingest_sync(payload)
        await pipeline.process_ingest_side_effects(greeting, payload)
        self.assertEqual(self.store.list_outbound_replies(limit=1)[0]["trigger_kind"], "greeting")
        decision.evaluate.assert_not_called()


class OptionalDecisionAnswerTests(unittest.TestCase):
    questions = {
        "route": {"type": "choice", "criteria": {"public_qa": "公开咨询"}},
        "message_context": {"type": "choice", "optional": True, "criteria": {"wait": "未说完"}},
    }

    def test_adapters_keep_valid_route_when_context_is_missing_or_invalid(self):
        client = SystemOneClient(base_url="http://127.0.0.1", api_key="test-key", allow_private=True)
        for optional, expected in (
            ({}, None),
            ({"message_context": {"choice": "unknown", "confidence": 0.95}}, None),
            ({"message_context": {"choice": "wait", "confidence": 3}}, None),
            ({"message_context": {"choice": "wait", "confidence": 0.95}}, "wait"),
        ):
            with self.subTest(optional=optional):
                payload = {"answers": {"route": {"choice": "public_qa", "confidence": 0.95}, **optional}}
                raw = json.dumps(payload).encode()
                with patch("support_backend.decision_client._NO_REDIRECT_OPENER.open", return_value=BytesIO(raw)):
                    systemone, _ = client.evaluate(state={}, questions=self.questions)
                for answers in (systemone, _parse_chat_decision_json(payload, self.questions)):
                    self.assertEqual(answers["route"].choice, "public_qa")
                    answer = answers.get("message_context")
                    self.assertEqual(answer.choice if answer else None, expected)

        optional_only = {"answers": {"message_context": "wait"}}
        with patch("support_backend.decision_client._NO_REDIRECT_OPENER.open", return_value=BytesIO(json.dumps(optional_only).encode())):
            with self.assertRaises(DecisionClientError):
                client.evaluate(state={}, questions=self.questions)
        with self.assertRaises(ValueError):
            _parse_chat_decision_json(optional_only, self.questions)
