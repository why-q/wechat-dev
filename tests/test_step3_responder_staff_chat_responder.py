from __future__ import annotations

from pathlib import Path
import unittest
from unittest.mock import Mock
from support_backend import (
    DecisionAnswer,
    DecisionClientError,
    PresetCatalog,
    PresetDocument,
    SupportResponder,
    SupportStore,
    SystemOneClient,
    Tier2KnowledgeResponder,
    Tier2Result,
)
from support_backend.knowledge import KnowledgeError

class StaffChatResponderTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.store = Mock(spec=SupportStore)
        self.store.list_active_learned_rules.return_value = []
        self.store.get_builtin_template_overrides.return_value = {}
        self.decision = Mock(spec=SystemOneClient)
        self.decision.evaluate.return_value = ({"route": DecisionAnswer(choice="public_qa", confidence=0.9)}, 1)
        self.knowledge = Mock(spec=Tier2KnowledgeResponder)
        self.responder = SupportResponder(
            store=self.store,
            preset_catalog=PresetCatalog([
                PresetDocument("renewal", "图书续借", ("图书续借",), "", "从读者中心办理续借。", Path("1.续借.md")),
            ]),
            decision_client=self.decision,
            knowledge_responder=self.knowledge,
        )
        self.store.reset_mock()

    def tearDown(self):
        self.assertEqual(self.store.mock_calls, [])

    async def test_staff_chat_current_exact_alias_ignores_history(self):
        reply = await self.responder.answer_staff_chat("　图书续借？！", [("几点关门？", "晚上十点。")])

        self.assertEqual(reply, "从读者中心办理续借。")
        self.decision.evaluate.assert_not_called()
        self.knowledge.query.assert_not_called()

    async def test_staff_chat_explicit_handoff_and_feedback_skip_models(self):
        for question, notice in (
            ("转人工客服！", "不会转人工"),
            ("请帮我转人工客服。", "不会转人工"),
            ("转人工：我需要核实借阅明细", "不会转人工"),
            ("我要反馈", "不会记录"),
            ("反馈：你刚才答错了", "不会记录"),
            ("反馈：昨天我被多扣费了", "不会记录"),
        ):
            with self.subTest(question=question):
                reply = await self.responder.answer_staff_chat(question, [])
                self.assertIn("试问", reply)
                self.assertIn(notice, reply)
        self.decision.evaluate.assert_not_called()
        self.knowledge.query.assert_not_called()

    async def test_staff_chat_follow_up_uses_prior_questions_and_answers(self):
        history = [("外校师生能办理哪种证？", "可以申请校外读者证。"), ("在哪办理？", "在服务台办理。")]

        def decide(*, state, questions):
            has_context = state.get("staff_chat_history") == [
                {"question": q, "answer": a} for q, a in history
            ]
            self.assertNotIn("active_staff_case", state)
            self.assertNotIn("case_relation", questions)
            return ({"route": DecisionAnswer(choice="public_qa" if has_context else "clarify", confidence=0.9)}, 1)

        def retrieve(question, *, clarification_context, allow_clarify):
            if question == "要交押金吗？" and "校外读者证" in clarification_context:
                return Tier2Result(outcome="answered", reply_text="校外读者证借阅需要交押金。")
            return Tier2Result(outcome="unsupported")

        self.decision.evaluate.side_effect = decide
        self.knowledge.query.side_effect = retrieve
        self.assertEqual(
            await self.responder.answer_staff_chat("要交押金吗？", history),
            "校外读者证借阅需要交押金。",
        )

    async def test_staff_chat_action_routes_do_not_claim_to_create_records(self):
        for route, notice in (("staff_action", "不会创建工单"), ("feedback", "不会记录"), ("emergency", "未通知馆员")):
            with self.subTest(route=route):
                self.decision.evaluate.return_value = ({"route": DecisionAnswer(choice=route, confidence=0.9)}, 1)
                reply = await self.responder.answer_staff_chat("想核实一项馆内服务。", [])
                self.assertIn("试问", reply)
                self.assertIn(notice, reply)

        self.decision.evaluate.return_value = ({"route": DecisionAnswer(choice="public_qa", confidence=0.9)}, 1)
        for receipt in ("已为您转接人工。", "已记录您的反馈。"):
            with self.subTest(receipt=receipt):
                self.knowledge.query.return_value = Tier2Result(outcome="answered", reply_text=receipt)
                reply = await self.responder.answer_staff_chat("想核实一项馆内服务。", [])
                self.assertNotIn(receipt, reply)
                self.assertIn("暂未找到", reply)

    async def test_staff_chat_no_answer_is_distinct_from_upstream_failure(self):
        question = "能查到某一项服务的具体明细吗？"
        self.knowledge.query.return_value = Tier2Result(outcome="unsupported")
        self.assertIn("暂未找到", await self.responder.answer_staff_chat(question, []))

        for method, error in (
            (self.knowledge.query, KnowledgeError("llm_synthesis_failed", question)),
            (self.decision.evaluate, DecisionClientError("timeout")),
        ):
            with self.subTest(error=type(error).__name__):
                method.side_effect = error
                with self.assertRaises(RuntimeError) as caught:
                    await self.responder.answer_staff_chat(question, [])
                self.assertNotIn(question, str(caught.exception))
                method.side_effect = None

if __name__ == "__main__":
    unittest.main()
