"""Campus routing and continuity through the real SQLite-backed pipeline."""

from __future__ import annotations

import asyncio
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest

from support_backend.campus import campus_from_text, campus_reply
from support_backend.decision_client import DecisionAnswer
from support_backend.filters import classify_message
from support_backend.knowledge import Tier2KnowledgeResponder, Tier2Result, build_chunks_from_corpus
from support_backend.pipeline import SupportPipeline
from support_backend.presets import PresetCatalog
from support_backend.prompts import PromptCatalog
from support_backend.responder import SupportResponder, TriagePlan
from support_backend.db import FlushOutcome, SupportStore


EXAMPLE = "图书馆太热了😭降温也不用开这么大的暖气吧"


class CampusRoutingTests(unittest.TestCase):
    def test_unlearned_complaints_reach_triage_without_bypassing_emergency(self):
        for text in (EXAMPLE, "图书馆好热", "东海岸图书馆空调太冷了", "去年图书馆太热的意见", "图书馆太热怎么联系服务台报修"):
            self.assertEqual(classify_message("text", text).category, "question", text)
        self.assertEqual(classify_message("text", "人工").category, "human_request")
        self.assertEqual(classify_message("text", "图书馆着火了，太热了").category, "emergency")
        self.assertEqual(classify_message("text", "反馈：建议增加座位").category, "feedback")

    def test_actionable_feedback_keeps_campus_policy(self):
        self.assertEqual(classify_message("text", "反馈：馆内有人占座").category, "question")
        self.assertEqual(classify_message("text", "反馈：建议增加座位").category, "feedback")

    def test_campus_parser_rejects_mixed_new_topics(self):
        self.assertEqual(campus_from_text("东海岸校区太热"), "east_coast")
        self.assertIsNone(campus_from_text("桑浦山和东海岸"))
        for text in ("东海岸", "东海岸校区，三楼", "更正，桑浦山校区二楼"):
            self.assertIsNotNone(campus_reply(text), text)
        self.assertIsNone(campus_reply("桑浦山", "east_coast"))
        self.assertEqual(campus_reply("更正，桑浦山校区二楼", "east_coast"), "sangpushan")
        self.assertIsNone(campus_reply("东海岸三楼，另外开馆时间是几点？"))
        self.assertEqual(campus_reply("东海岸三楼，暖气还是太热", None, EXAMPLE), "east_coast")
        self.assertIsNone(campus_reply("东海岸三楼，暖气还是太热", None, "馆内有人占座", allow_explanation=False))
        self.assertIsNone(campus_reply("东海岸三楼，暖气还是太热，另外开馆时间？", None, EXAMPLE))

    def test_builtin_and_seeded_prompt_instruct_grounded_parallel_answers(self):
        for directory in (None, Path("data/seed-assets/prompts")):
            prompt = PromptCatalog.from_dir(directory).render_tier2_synthesis(
                question="服务台电话", clarification_context="", context_text="verified sources",
                source_count=1, allow_clarify=True,
            )
            self.assertIn("both side by side", prompt)
            self.assertIn("answer only that campus", prompt)
            self.assertIn("Never infer one campus from the other", prompt)

    def test_existing_prompt_migrates_default_but_preserves_custom_rule(self):
        source = Path("data/seed-assets/prompts/tier2_rag_synthesis.md").read_text(encoding="utf-8")
        current = PromptCatalog.from_dir(None).get("tier2_rag_synthesis").extra_meta["clarify_allowed_rule"]
        legacy = "- If the sources show different rules (e.g. campus/role differences) and the reader hasn't specified which applies, set outcome='need_clarify' and ask one short specific question in clarify_question."
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "tier2_rag_synthesis.md"
            for rule, expected in ((legacy, "both side by side"), ("custom policy", "custom policy")):
                path.write_text(source.replace(current, rule), encoding="utf-8")
                prompt = PromptCatalog.from_dir(Path(directory)).render_tier2_synthesis(
                    question="服务台电话", clarification_context="", context_text="source",
                    source_count=1, allow_clarify=True,
                )
                self.assertIn(expected, prompt)


class CampusDecision:
    def __init__(self, choice, route="staff_action", relation="same_case_ack", confidence=0.97):
        self.choice = choice
        self.route = route
        self.relation = relation
        self.confidence = confidence
        self.calls = 0

    def evaluate(self, *, state, questions):
        self.calls += 1
        if self.choice not in questions["campus"]["criteria"]:
            raise ValueError("unsupported campus choice")
        return {
            "route": DecisionAnswer(self.route, 0.99),
            "campus": DecisionAnswer(self.choice, self.confidence),
            "case_relation": DecisionAnswer(self.relation, 0.95 if self.relation == "new_topic" else 0.296),
        }, 1


class CampusPipelineTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = SupportStore(Path(self.tmp.name) / "campus.db", merge_enabled=False, defer_case_routing_to_triage=True)
        self.responder = SupportResponder(
            store=self.store, preset_catalog=PresetCatalog([]), decision_client=CampusDecision("onsite_unknown"),
        )
        self.sent = []
        self.pipeline = SupportPipeline(
            self.store, auto_reply_enabled=True, send_text_fn=self.send,
            triage_fn=self.responder.triage,
        )
        self.pipeline.commit_handler = lambda outcome, plan: self.responder.apply_committed_plan(
            outcome, plan, deliver_reply_fn=self.pipeline.deliver_reply,
        )
        await self.pipeline.start()
        self.counter = 0

    async def asyncTearDown(self):
        await self.pipeline.stop()
        self.store.close()
        self.tmp.cleanup()

    def send(self, reader, content):
        self.sent.append((reader, content))
        return {"ok": True, "errcode": 0}

    async def message(self, text, reader="reader"):
        self.counter += 1
        payload = {"to_user": "library", "from_user": reader, "msg_type": "text", "msg_id": str(self.counter), "content": text}
        result = self.pipeline.ingest_sync(payload)
        await self.pipeline.process_ingest_side_effects(result, payload)
        await self.pipeline.wait_for_idle(timeout=2)
        return result

    def cases(self):
        return self.store._conn.execute("SELECT * FROM staff_cases ORDER BY case_id").fetchall()

    async def test_semantic_campus_answers_beat_low_confidence_ack(self):
        self.pipeline.auto_reply_allowlist = frozenset({"another-reader"})
        for reader, text, choice in (
            ("typo", "桑埔山校区二楼，刚才是系统测试，无需现场处理。", "sangpushan"),
            ("main", "本部，三楼靠窗。", "sangpushan"),
            ("new", "我在新校区", "east_coast"),
            ("floor", "在二楼靠窗", "partial"),
        ):
            self.responder.decision_client = CampusDecision("onsite_unknown")
            await self.message(EXAMPLE, reader)
            original = self.cases()[-1]["case_id"]
            self.responder.decision_client = CampusDecision(choice)
            await self.message(text, reader)
            case = self.store.get_staff_case_with_messages(original)
            self.assertEqual(case["messages"][-1]["content"], text)
            self.assertEqual(self.cases()[-1]["case_id"], original)
            self.assertEqual(self.cases()[-1]["campus"], None if choice == "partial" else choice)
            self.assertEqual(self.cases()[-1]["status"], "open")
        self.assertEqual(self.sent, [])

    async def test_onsite_exact_requires_approval_and_never_matches_a_longer_message(self):
        model = self.responder.decision_client
        for reader in ("first", "second"):
            await self.message("图书馆好热", reader)
        self.assertEqual(model.calls, 2)
        candidate, = self.store.list_learned_rules(status="candidate", target_kind="onsite")
        self.assertEqual(candidate.distinct_readers_count, 2)
        self.store.approve_learned_rule(candidate.rule_id, operator_username="reviewer")
        self.responder.reload_learned_rules()
        await self.message("图书馆好热！", "approved")
        self.assertEqual(model.calls, 2)
        self.assertEqual(self.store.get_learned_rule(candidate.rule_id).hit_count, 1)
        self.assertIn("还是东海岸", dict(self.sent)["approved"])
        model.choice = "onsite_east_coast"
        await self.message("图书馆好热，我在新校区", "longer")
        self.assertEqual(model.calls, 3)
        self.assertEqual(self.cases()[-1]["campus"], "east_coast")
        self.assertEqual(len(self.store.list_learned_rules(target_kind="onsite")), 1)
        self.store.set_learned_rule_status(candidate.rule_id, status="denylisted", operator_username="reviewer")
        self.responder.reload_learned_rules()
        model.choice = "onsite_unknown"
        await self.message("图书馆好热", "revoked")
        self.assertEqual(model.calls, 4)
        self.assertEqual(self.store.get_learned_rule(candidate.rule_id).status, "denylisted")

    async def test_unlearned_onsite_uses_semantic_decision_and_followup(self):
        await self.message("图书馆太热了", "unlearned")
        self.assertIn("还是东海岸", dict(self.sent)["unlearned"])
        self.assertEqual(self.responder.decision_client.calls, 1)
        await self.message("图书馆好热")
        self.assertTrue(self.cases()[-1]["needs_campus"])
        self.assertIsNone(self.cases()[-1]["campus"])
        self.assertIn("还是东海岸", dict(self.sent)["reader"])
        self.responder.decision_client = CampusDecision("sangpushan")
        await self.message("桑埔山校区二楼，刚才是系统测试，无需现场处理。")
        self.assertEqual(len(self.cases()), 2)
        self.assertEqual(self.cases()[-1]["campus"], "sangpushan")
        self.assertEqual(len(self.sent), 2)
        self.responder.decision_client = CampusDecision("onsite_east_coast", "vague_complaint")
        await self.message("新校区图书馆闷得不行", "known")
        self.assertEqual(self.cases()[-1]["campus"], "east_coast")
        self.assertNotIn("还是东海岸", dict(self.sent)["known"])

    async def test_uncertain_onsite_does_not_turn_staff_check_into_campus_question(self):
        self.responder.decision_client = CampusDecision("onsite_unknown", confidence=0.2)
        await self.message("请帮我查一下借阅记录")
        self.assertFalse(self.cases()[0]["needs_campus"])
        self.assertNotIn("还是东海岸", self.sent[0][1])

    async def test_onsite_campus_requires_confident_evidence(self):
        self.responder.decision_client = CampusDecision("onsite_east_coast")
        await self.message("新校区图书馆空调太冷了", "known")
        self.assertEqual(self.cases()[0]["campus"], "east_coast")
        self.assertNotIn("还是东海岸", dict(self.sent)["known"])
        self.responder.decision_client = CampusDecision("onsite_unknown")
        await self.message("图书馆里温度太高了", "unknown")
        self.assertIsNone(self.cases()[-1]["campus"])
        self.assertIn("还是东海岸", dict(self.sent)["unknown"])

    async def test_campus_independent_reservation_does_not_answer_pending_location(self):
        await self.message(EXAMPLE)
        self.responder.decision_client = CampusDecision("common", "clarify", "new_topic")

        class Booking:
            def query(self, question, *, clarification_context="", allow_clarify=True):
                if allow_clarify:
                    return Tier2Result(outcome="need_clarify", clarify_question="哪个校区？")
                return Tier2Result(outcome="answered", reply_text="请在检索系统提交预约。")

        self.responder.knowledge_responder = Booking()
        await self.message("本部图书怎么预约？")
        self.assertEqual(len(self.sent), 1)
        self.assertIsNone(self.cases()[0]["campus"])
        self.assertEqual(self.cases()[1]["latest_message"], "本部图书怎么预约？")
        self.assertIsNone(self.store.get_active_clarification("library", "reader"))

    async def test_independent_campus_questions_without_model_reach_triage(self):
        questions = []

        class Booking:
            def query(self, question, *, clarification_context="", allow_clarify=True):
                questions.append(question)
                return Tier2Result(outcome="answered", reply_text="请在检索系统提交预约。")

        class UnavailableDecision:
            def evaluate(self, *, state, questions):
                raise TimeoutError

        self.responder.knowledge_responder = Booking()
        for reader, text, router in (
            ("no-router", "东海岸校区怎么预约", None),
            ("question-mark", "东海岸校区，怎么预约？", None),
            ("book-title", "东海岸图书怎么预约", None),
            ("unavailable-router", "东海岸校区怎么预约", UnavailableDecision()),
        ):
            with self.subTest(reader=reader):
                self.responder.decision_client = CampusDecision("onsite_unknown")
                await self.message(EXAMPLE, reader)
                case_id = self.cases()[-1]["case_id"]
                original = self.store.get_staff_case_with_messages(case_id)
                self.responder.decision_client = router
                questions.clear()
                result = await self.message(text, reader)
                self.assertIsNotNone(result.batch)
                self.assertEqual(questions, [])
                self.assertEqual(self.cases()[-1]["latest_message"], text)
                self.assertNotEqual(self.cases()[-1]["case_id"], case_id)
                self.assertEqual(sum(r == reader for r, _ in self.sent), 1)
                saved = self.store.get_staff_case_with_messages(case_id)
                self.assertIsNone(saved["campus"])
                self.assertEqual(saved["messages"], original["messages"])

    async def test_campus_fallback_keeps_followup_context_but_not_new_questions(self):
        self.responder.decision_client = None
        answers = []

        class Booking:
            def query(self, question, *, clarification_context="", allow_clarify=True):
                answers.append(question)
                return Tier2Result(outcome="answered", reply_text="请在检索系统提交预约。")

        self.responder.knowledge_responder = Booking()
        supplements = (
            "东海岸三楼，暖气还是太热",
            "桑浦山校区，二楼。现在已经解决了，谢谢。",
            "桑浦山校区二楼，刚才是系统测试，无需现场处理。",
        )
        for index, text in enumerate(supplements):
            reader = f"fallback-context-{index}"
            original_text = "图书馆里温度太高了，请馆员帮忙处理。"
            case = self.store.create_campus_case(
                account_id="library", reader_id=reader, summary=original_text, latest_message=original_text,
            )
            result = await self.message(text, reader)
            self.assertIsNone(result.batch)
            self.assertEqual(result.staff_case_id, case.case_id)
            saved = self.store.get_staff_case_with_messages(case.case_id)
            self.assertEqual(saved["campus"], "east_coast" if index == 0 else "sangpushan")
            self.assertEqual(saved["messages"][-1]["content"], text)

        for index, text in enumerate((
            "东海岸校区怎么预约",
            "东海岸校区，怎么预约？",
            "东海岸图书怎么预约",
        )):
            reader = f"fallback-new-topic-{index}"
            original_text = "图书馆太热了"
            case = self.store.create_campus_case(
                account_id="library", reader_id=reader, summary=original_text, latest_message=original_text,
            )
            result = await self.message(text, reader)
            self.assertIsNotNone(result.batch)
            self.assertEqual(answers, [])
            self.assertEqual(self.cases()[-1]["latest_message"], text)
            self.assertNotEqual(self.cases()[-1]["case_id"], case.case_id)
            saved = self.store.get_staff_case_with_messages(case.case_id)
            self.assertIsNone(saved["campus"])
            self.assertEqual(saved["messages"][-1]["content"], original_text)

    async def test_pending_campus_accepts_location_and_full_explanation(self):
        self.pipeline.auto_reply_allowlist = frozenset({"another-reader"})
        for reader, text in enumerate((
            "桑浦山校区二楼，刚才是系统测试，无需现场处理。",
            "桑浦山校区二楼靠窗的位置，坐了十分钟了。",
            "桑浦山校区，二楼。现在已经解决了，谢谢。",
        )):
            await self.message("图书馆里温度太高了，请馆员帮忙处理。", str(reader))
            case_id = self.cases()[-1]["case_id"]
            self.responder.decision_client = CampusDecision("sangpushan")
            await self.message(text, str(reader))
            self.responder.decision_client = CampusDecision("onsite_unknown")
            original = self.store.get_staff_case_with_messages(case_id)
            self.assertEqual(original["messages"][-1]["content"], text)
            self.assertEqual(self.cases()[-1]["campus"], "sangpushan")
            self.assertEqual(len(self.cases()), reader + 1)
        self.assertEqual(self.sent, [])

    async def test_pending_reply_and_correction_update_same_case_without_batch(self):
        await self.message(EXAMPLE)
        cases = self.cases()
        self.assertEqual(len(cases), 1)
        case_id = cases[0]["case_id"]
        self.assertEqual(cases[0]["department"], "circulation")
        self.assertIsNone(cases[0]["campus"])
        self.assertTrue(cases[0]["needs_campus"])
        self.assertIsNotNone(cases[0]["campus_asked_at_epoch"])
        self.assertEqual(len(self.sent), 1)
        self.assertIn("桑浦山校区还是东海岸校区", self.sent[0][1])
        reply = await self.message("东海岸校区，三楼")
        self.assertIsNone(reply.batch)
        self.assertEqual(reply.staff_case_id, case_id)
        self.assertEqual(self.cases()[0]["campus"], "east_coast")
        correction = await self.message("更正，桑浦山校区二楼")
        self.assertIsNone(correction.batch)
        self.assertEqual(correction.staff_case_id, case_id)
        self.assertEqual(self.cases()[0]["campus"], "sangpushan")
        messages = self.store._conn.execute("SELECT content FROM staff_case_messages WHERE case_id=? ORDER BY item_id", (case_id,)).fetchall()
        self.assertIn("东海岸校区，三楼", [row["content"] for row in messages])
        self.assertIn("更正，桑浦山校区二楼", [row["content"] for row in messages])
        self.assertEqual(len(self.cases()), 1)
        self.assertEqual(len(self.sent), 1)

    async def test_campus_with_same_temperature_detail_reuses_case(self):
        await self.message(EXAMPLE)
        case_id = self.cases()[0]["case_id"]
        text = "东海岸三楼，暖气还是太热"
        self.responder.decision_client = CampusDecision("east_coast")
        await self.message(text)
        self.assertEqual(self.cases()[0]["case_id"], case_id)
        self.assertEqual(len(self.cases()), 1)
        self.assertEqual(self.cases()[0]["campus"], "east_coast")
        messages = self.store._conn.execute("SELECT content FROM staff_case_messages WHERE case_id=?", (case_id,)).fetchall()
        self.assertIn(text, [row["content"] for row in messages])

    async def test_reply_after_staff_response_reopens_same_case(self):
        await self.message(EXAMPLE)
        case_id = self.cases()[0]["case_id"]
        self.assertTrue(self.store.mark_staff_case_replied(case_id, "请补充具体位置"))
        result = await self.message("东海岸，三楼")
        self.assertIsNone(result.batch)
        self.assertEqual(result.staff_case_id, case_id)
        self.assertEqual(self.cases()[0]["campus"], "east_coast")
        self.assertEqual(self.cases()[0]["status"], "open")

    async def test_declined_ack_close_neither_sends_receipt_nor_records_closure(self):
        await self.message(EXAMPLE)
        case_id = self.cases()[0]["case_id"]
        ack = "问题已经解决，谢谢老师，原来是预约页面需要重新登录"
        inbound = self.store.ingest_event(
            {"to_user": "library", "from_user": "reader", "msg_type": "text", "msg_id": "ack", "content": ack},
            classify_message("text", ack),
        )
        self.assertIsNotNone(inbound.batch)
        outcome, _ = self.store.commit_batch_generation(
            inbound.batch.batch_id, inbound.batch.generation, route_stage="ready_for_triage",
        )
        self.assertIsNotNone(outcome)
        plan = TriagePlan(
            stage_path="decision_case_ack_close", clarified_already=False,
            combined_question="谢谢", reply_text="工单已结案",
            close_case_on_ack=True, target_staff_case_id=case_id,
        )
        sent_before = list(self.sent)
        await self.responder.apply_committed_plan(outcome, plan, deliver_reply_fn=self.pipeline.deliver_reply)
        self.assertEqual(self.cases()[0]["status"], "open")
        self.assertEqual(self.sent, sent_before)
        self.assertEqual(self.store.list_triage_runs(limit=1)[0]["stage_path"], "decision_case_ack_not_closed")

    async def test_campus_reply_after_window_does_not_update_old_case(self):
        await self.message(EXAMPLE)
        case = self.cases()[0]
        self.store._clock = lambda: case["updated_at_epoch"] + 1801
        result = await self.message("东海岸")
        self.assertIsNotNone(result.batch)
        self.assertIsNone(self.cases()[0]["campus"])

    async def test_known_campus_and_no_reply_stay_open(self):
        self.responder.decision_client = CampusDecision("onsite_east_coast")
        await self.message("东海岸图书馆空调太冷了")
        case = self.cases()[0]
        self.assertEqual(case["campus"], "east_coast")
        self.assertEqual(case["status"], "open")
        self.assertNotIn("还是", self.sent[0][1])
        self.assertIsNone(case["campus_asked_at_epoch"])

    async def test_shadow_and_send_failure_do_not_mark_question_sent(self):
        self.pipeline.auto_reply_enabled = False
        await self.message(EXAMPLE, "shadow")
        self.pipeline.auto_reply_enabled = True
        self.pipeline.send_text_fn = lambda reader, text: {"ok": False, "errcode": 1}
        await self.message(EXAMPLE, "failure")
        cases = self.cases()
        self.assertEqual(len(cases), 2)
        self.assertTrue(all(case["status"] == "open" and case["campus_asked_at_epoch"] is None for case in cases))

    async def test_released_shadow_question_is_marked_sent(self):
        self.pipeline.auto_reply_enabled = False
        result_in = await self.message(EXAMPLE)
        case = self.cases()[0]
        self.assertIsNone(case["campus_asked_at_epoch"])
        reply = self.store.list_outbound_replies(limit=1)[0]
        self.assertIsNotNone(self.store.get_inbox_shadow_reply_target(result_in.seq, reply["reply_id"]))
        result = await self.pipeline.deliver_shadow_reply(
            reply_id=reply["reply_id"], account_id="library", reader_id="reader",
            trigger_kind="campus_clarify", content=reply["content"], case_id=case["case_id"],
        )
        self.assertTrue(result["ok"])
        self.assertIsNotNone(self.cases()[0]["campus_asked_at_epoch"])

    async def test_stale_shadow_question_is_not_sent_after_campus_reply(self):
        self.pipeline.auto_reply_enabled = False
        await self.message(EXAMPLE)
        case_id = self.cases()[0]["case_id"]
        reply = self.store.list_outbound_replies(limit=1)[0]
        await self.message("东海岸")
        result = await self.pipeline.deliver_shadow_reply(
            reply_id=reply["reply_id"], account_id="library", reader_id="reader",
            trigger_kind="campus_clarify", content=reply["content"], case_id=case_id,
        )
        self.assertFalse(result["ok"])
        self.assertEqual(self.sent, [])

    async def test_reply_with_new_topic_is_a_separate_case_not_a_campus_answer(self):
        await self.message(EXAMPLE)
        original_id = self.cases()[0]["case_id"]
        sent_before = list(self.sent)
        questions = []

        class Answer:
            def query(self, question, *, clarification_context="", allow_clarify=True):
                questions.append(question)
                return Tier2Result(outcome="answered", reply_text="请查阅图书馆开放时间。")

        self.responder.decision_client = CampusDecision("common", "public_qa", "new_topic")
        self.responder.knowledge_responder = Answer()
        result = await self.message("东海岸三楼，另外开馆时间是几点？")
        self.assertIsNotNone(result.batch)
        self.assertEqual(len(self.cases()), 2)
        self.assertIsNone(self.store.get_staff_case_target(original_id)["campus"])
        self.assertEqual(self.cases()[1]["summary"], "开馆时间是几点？")
        self.assertEqual(self.sent, sent_before)
        self.assertEqual(questions, [])

    async def test_different_bare_campus_does_not_override_known_campus(self):
        self.responder.decision_client = CampusDecision("onsite_east_coast")
        await self.message("东海岸图书馆空调太冷了")
        result = await self.message("桑浦山")
        self.assertIsNotNone(result.batch)
        self.assertEqual(self.cases()[0]["campus"], "east_coast")

    async def test_new_topic_ends_old_campus_continuity(self):
        await self.message(EXAMPLE)

        class Answer:
            def query(self, question, *, clarification_context="", allow_clarify=True):
                return Tier2Result(outcome="answered", reply_text="请查阅图书馆开放时间。")

        self.responder.decision_client = CampusDecision("common", "public_qa", "new_topic")
        self.responder.knowledge_responder = Answer()
        await self.message("开馆时间是几点？")
        result = await self.message("东海岸")
        self.assertIsNotNone(result.batch)
        self.assertIsNone(self.cases()[0]["campus"])

    async def test_transfer_wins_before_queued_auto_send(self):
        initial = await self.message(EXAMPLE)
        batch_id = initial.batch.batch_id
        sent_before = list(self.sent)
        async with self.pipeline.reader_reply_locks.acquire("library", "reader"):
            task = asyncio.create_task(self.pipeline.deliver_reply(
                account_id="library", reader_id="reader", trigger_kind="triage_reply",
                trigger_ref_id=batch_id, content="过期的 AI 答复", batch_id=batch_id,
            ))
            await asyncio.sleep(0)
            with self.store._conn:
                self.store._conn.execute(
                    "UPDATE merge_batches SET route_stage='staff_case_appended' WHERE batch_id=?",
                    (batch_id,),
                )
        self.assertEqual(await task, 0)
        self.assertEqual(self.sent, sent_before)

    async def test_human_and_emergency_take_priority(self):
        human = await self.message("人工", "human")
        emergency = await self.message("图书馆着火了，太热了", "emergency")
        self.assertEqual(human.filter_decision.category, "human_request")
        self.assertEqual(emergency.filter_decision.category, "emergency")
        self.assertFalse(any("还是东海岸" in content for _, content in self.sent))

    async def test_contact_faq_uses_dynamic_corpus_and_falls_back_without_evidence(self):
        source = Path("rag-poc/corpus/0. 联系我们.md").read_text(encoding="utf-8")
        lines = [line.lstrip("- ") for line in source.splitlines() if "服务台（" in line and "电话" in line]
        self.assertEqual(len(lines), 2)
        dynamic = Path(self.tmp.name) / "corpus"
        dynamic.mkdir()
        card = dynamic / "0. 联系我们.md"
        card.write_text(source, encoding="utf-8")

        class Retriever:
            def __init__(self):
                self.reload()

            def reload(self):
                self.chunks = build_chunks_from_corpus(dynamic)

            def retrieve(self, question):
                return [
                    SimpleNamespace(
                        score=0.9,
                        node=SimpleNamespace(
                            metadata={"doc_title": chunk.doc_title, "source": chunk.source_url,
                                      "section_title": chunk.section_title},
                            get_content=lambda chunk=chunk: chunk.text,
                        ),
                    )
                    for chunk in self.chunks
                ]


        rag = Tier2KnowledgeResponder.__new__(Tier2KnowledgeResponder)
        rag._lock = threading.Lock()
        rag._retriever = Retriever()
        rag._llm = None
        rag._model_router = None
        rag._prompt_catalog_getter = lambda: self.responder.get_prompt_catalog()
        rag.min_score = 0.2
        rag.top_k = 4
        rag.long_threshold = 220
        self.responder.knowledge_responder = rag
        await self.message("服务台电话", "both")
        await self.message("桑浦山服务台电话", "single")
        replies = dict(self.sent)
        numbers = [line.split("：", 1)[1] for line in lines]
        self.assertIn(numbers[0], replies["both"])
        self.assertIn(numbers[1], replies["both"])
        self.assertIn(numbers[0], replies["single"])
        self.assertNotIn(numbers[1], replies["single"])
        self.assertEqual(self.cases(), [])

        self.responder.decision_client = CampusDecision("desk_east_coast", "public_qa")
        await self.message("新校区的服务台电话是多少", "alias")
        self.assertIn(numbers[1], dict(self.sent)["alias"])
        self.assertNotIn(numbers[0], dict(self.sent)["alias"])
        self.responder.decision_client = None

        card.write_text("---\ntitle: 联系我们\n---\n其他业务内容\n", encoding="utf-8")
        rag._retriever.reload()
        await self.message("服务台电话", "missing")
        self.assertEqual(len(self.cases()), 1)
        self.assertNotIn(numbers[0], dict(self.sent)["missing"])
        self.assertNotIn(numbers[1], dict(self.sent)["missing"])

        card.write_text(source.replace("- " + lines[1], ""), encoding="utf-8")
        rag._retriever.reload()
        await self.message("服务台电话", "partial")
        await self.message("桑浦山服务台电话", "available")
        self.assertIn(numbers[0], dict(self.sent)["available"])
        self.assertNotIn(numbers[0], dict(self.sent)["partial"])
        self.assertNotIn(numbers[1], dict(self.sent)["partial"])

        card.write_text(source + "\n- " + lines[1].replace("东海岸", "桑浦山") + "\n", encoding="utf-8")
        rag._retriever.reload()
        await self.message("桑浦山服务台电话", "conflict")
        self.assertNotIn(numbers[0], dict(self.sent)["conflict"])
        self.assertNotIn(numbers[1], dict(self.sent)["conflict"])

    async def test_contact_faq_without_model_falls_back_to_staff(self):
        await self.message("服务台电话")
        self.assertEqual(len(self.cases()), 1)
        self.assertEqual(self.store.list_triage_runs(limit=1)[0]["stage_path"], "tier2_unavailable_fallback")


if __name__ == "__main__":
    unittest.main()
