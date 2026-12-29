from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
import relay_receiver
from support_backend import (
    DecisionAnswer,
    DecisionClientError,
    FALLBACK_TEMPLATE_REPLY,
    PresetCatalog,
    SupportPipeline,
    SupportResponder,
    SupportStore,
    SystemOneClient,
    Tier2Result,
)
from support_backend.templates import SYSTEM_TEMPLATE_MAP

if __package__:
    from tests._step3_responder_fixtures import (
        FakeTier2Responder,
        _asgi_req,
    )
else:
    from _step3_responder_fixtures import (
        FakeTier2Responder,
        _asgi_req,
    )

class Step3OrchestrationTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "step3.db"
        self.log_path = Path(self.tmpdir.name) / "relay.jsonl"
        self.catalog = PresetCatalog.from_corpus_dir(Path("rag-poc/corpus"))

    def tearDown(self):
        self.tmpdir.cleanup()

    def _run_question(self, pipeline: SupportPipeline, msg_id: str, reader: str, text: str) -> None:
        payload = {
            "to_user": "gh_lib",
            "from_user": reader,
            "msg_type": "text",
            "msg_id": msg_id,
            "content": text,
        }
        res = pipeline.ingest_sync(payload)
        return res, payload

    def test_explicit_feedback_records_question_and_sends_receipt(self):
        sent = []

        def send(reader_id, content):
            sent.append((reader_id, content))
            return {"ok": True, "errcode": 0, "errmsg": "ok", "duration_ms": 1}

        store = SupportStore(self.db_path, merge_enabled=False)
        try:
            pipeline = SupportPipeline(store, send_text_fn=send, auto_reply_enabled=True)
            text = "反馈：为什么刚才说的开馆时间不对？"
            result, payload = self._run_question(pipeline, "feedback1", "reader", text)
            self.assertEqual(result.filter_decision.category, "feedback")
            self.assertIsNotNone(result.feedback_id)
            self.assertIsNone(result.batch)
            asyncio.run(pipeline.process_ingest_side_effects(result, payload))
            self.assertEqual(store.list_feedbacks()[0]["content"], text)
            self.assertIn("感谢您的意见与反馈", sent[0][1])
        finally:
            store.close()

    def test_decision_timeout_degrades_to_tier2_and_delivery_failure_keeps_staff_todo(self):
        sent: list[tuple[str, str]] = []

        def flaky_send(to_user: str, content: str) -> dict[str, object]:
            sent.append((to_user, content))
            if "登记至馆员待办队列" in content:
                raise RuntimeError("wechat timeout")
            return {"ok": True, "errcode": 0, "errmsg": "ok", "duration_ms": 5, "mode": "direct_https"}

        class TimeoutDecisionClient:
            def evaluate(self, *, state, questions):
                from support_backend import DecisionClientError
                raise DecisionClientError("timeout")

        def tier2_handler(q: str, ctx: str, allow_clarify: bool) -> Tier2Result:
            if "续借出问题" in q:
                return Tier2Result(
                    outcome="answered",
                    reply_text=(
                        "请先检查图书是否已逾期或被他人预约，若仍失败可联系总服务台。"
                        + "图书馆规则说明。" * 400
                    ),
                    short_conclusion="检查是否逾期或被预约。",
                    source_url="https://www.lib.stu.edu.cn/faq-page",
                    section_title="书刊借阅",
                )
            return Tier2Result(outcome="unsupported")

        tier2 = FakeTier2Responder(tier2_handler)
        store = SupportStore(self.db_path, merge_enabled=False)
        responder = SupportResponder(
            store=store,
            preset_catalog=self.catalog,
            decision_client=TimeoutDecisionClient(),
            knowledge_responder=tier2,
        )
        pipeline = SupportPipeline(
            store,
            send_text_fn=flaky_send,
            auto_reply_enabled=True,
            triage_fn=responder.triage,
        )
        pipeline.commit_handler = lambda outcome, plan: responder.apply_committed_plan(
            outcome, plan, deliver_reply_fn=pipeline.deliver_reply
        )

        async def scenario():
            await pipeline.start()
            try:
                for mid, reader, text in [
                    ("d1", "o_exact", "图书续借？"),
                    ("d2", "o_timeout_ok", "图书续借出问题了怎么排查"),
                    ("d3", "o_fallback_fail", "怎么查询我在学校图书馆的个人欠款详情"),
                ]:
                    res, payload = self._run_question(pipeline, mid, reader, text)
                    await pipeline.process_ingest_side_effects(res, payload)
                await pipeline.wait_for_idle(timeout=2.0)
            finally:
                await pipeline.stop()
                store.close()

        asyncio.run(scenario())

        # Re-open store to verify persisted audit & staff to-do despite send exception.
        verify_store = SupportStore(self.db_path, merge_enabled=False)
        try:
            runs_by_batch = {r["batch_id"]: r for r in verify_store.list_triage_runs(limit=10)}
            self.assertEqual(
                [runs_by_batch[1]["stage_path"], runs_by_batch[2]["stage_path"], runs_by_batch[3]["stage_path"]],
                ["exact_alias", "tier2_short", "tier2_fallback"],
            )
            self.assertEqual(runs_by_batch[2]["decision_route"], "timeout")
            tier2_reply = next(content for user, content in sent if user == "o_timeout_ok")
            self.assertTrue(tier2_reply.endswith("\n\n" + SYSTEM_TEMPLATE_MAP["ai_disclosure"].default_body))
            self.assertIn("反馈：具体问题", tier2_reply)
            self.assertIn("需人工协助，请发送「人工」。", tier2_reply)
            self.assertLessEqual(len(tier2_reply.encode("utf-8")), relay_receiver.MAX_CUSTOMER_MESSAGE_BYTES)
            cases = verify_store.list_staff_cases(status="open")
            self.assertEqual(len(cases), 1)
            self.assertIn("个人欠款详情", cases[0]["summary"])
            replies = verify_store.list_outbound_replies(limit=10)
            unconfirmed = [r for r in replies if r["status"] == "unknown"]
            self.assertEqual([r["reader_id"] for r in unconfirmed], ["o_fallback_fail"])
            self.assertIn("o_exact", {user for user, _ in sent})
        finally:
            verify_store.close()

    def test_sent_clarification_limits_only_the_same_topic(self):
        initial, split, unrelated, followup = "预约", "静音舱\n东海岸", "请问那个刷不开", "就是那个"
        prompts = {initial: "请问您想预约图书还是研讨室？", unrelated: "请问是闸机还是储物柜刷不开？"}
        answer = "东海岸静音舱请通过图书馆空间预约系统办理。"
        sent = []
        now = [1_800_000_000.0]

        def decide(*, state, questions):
            question = state["question"]
            context = {split: "clarified", unrelated: "new_topic", followup: "clarified"}.get(question, "standalone")
            self.assertIn(context, questions["message_context"]["criteria"])
            return {
                "route": DecisionAnswer(choice="public_qa" if question == split else "clarify", confidence=0.95),
                "message_context": DecisionAnswer(choice=context, confidence=0.95),
            }, 12

        decision = Mock(spec=SystemOneClient)
        decision.evaluate.side_effect = decide
        knowledge = FakeTier2Responder(lambda q, ctx, allow: Tier2Result(outcome="answered", reply_text=answer))
        with SupportStore(self.db_path, merge_enabled=False, clock=lambda: now[0]) as store:
            responder = SupportResponder(
                store=store, preset_catalog=PresetCatalog([]), decision_client=decision,
                knowledge_responder=knowledge, clarify_generator=lambda question, _: prompts[question],
            )
            pipeline = SupportPipeline(
                store, auto_reply_enabled=True, auto_reply_allowlist=("reader",), triage_fn=responder.triage,
                send_text_fn=lambda reader, content: sent.append(content) or {"ok": True},
            )
            pipeline.commit_handler = lambda outcome, plan: responder.apply_committed_plan(
                outcome, plan, deliver_reply_fn=pipeline.deliver_reply,
            )

            async def run():
                await pipeline.start()
                try:
                    for index, bubbles in enumerate(((initial,), ("静音舱", "东海岸"), (unrelated,), (followup,))):
                        incoming = [
                            self._run_question(pipeline, f"c{index}-{part}", "reader", text)
                            for part, text in enumerate(bubbles)
                        ]
                        for event, payload in incoming:
                            await pipeline.process_ingest_side_effects(event, payload)
                        await pipeline.wait_for_idle(timeout=2.0)
                        now[0] += 31 * 60
                finally:
                    await pipeline.stop()

            asyncio.run(run())
            states = [call.kwargs["state"] for call in decision.evaluate.call_args_list]
            self.assertEqual([state["question"] for state in states], [initial, split, unrelated, followup])
            self.assertEqual(
                [turn["content"] for turn in states[-1]["conversation_history"].values() if turn.get("kind") == "clarify"],
                [prompts[initial], prompts[unrelated]],
            )
            self.assertEqual(knowledge.calls, [{"question": split, "clarification_context": "", "allow_clarify": False}])
            self.assertEqual(
                [(run["stage_path"], run["clarified_already"]) for run in reversed(store.list_triage_runs())],
                [("decision_clarify", False), ("tier2_short", True), ("decision_clarify", False), ("clarify_limit_fallback", True)],
            )
            first_prompt, grounded_reply, second_prompt, fallback = sent
            self.assertEqual((first_prompt, second_prompt, fallback), (prompts[initial], prompts[unrelated], FALLBACK_TEMPLATE_REPLY))
            self.assertIn(answer, grounded_reply)
            case, = store.list_staff_cases(status="open")
            self.assertEqual(case["latest_message"], followup)

    def test_http_endpoints_triage_runs_and_presets(self):
        token = "step3-http-tok"
        auth = {"authorization": f"Bearer {token}"}

        async def run_http():
            with (
                patch.object(relay_receiver, "_AUTH_TOKEN", token),
                patch.object(relay_receiver, "_LOG_PATH", self.log_path),
                patch.object(relay_receiver, "_SUPPORT_DB_PATH_RAW", str(self.db_path)),
                patch.object(relay_receiver, "_SUPPORT_CORPUS_DIR_RAW", "rag-poc/corpus"),
                patch.object(relay_receiver, "_SUPPORT_INDEX_DIR_RAW", str(Path(self.tmpdir.name) / "no_index")),
                patch.dict(os.environ, {"SUPPORT_DECISION_BASE_URL": "", "SUPPORT_DECISION_API_KEY": ""}, clear=False),
                patch.object(relay_receiver, "_SUPPORT_MERGE_ENABLED", False),
                patch.object(relay_receiver, "_SUPPORT_AUTO_REPLY_ENABLED", False),
            ):
                async with relay_receiver._lifespan(relay_receiver.app):
                    _, p_text = await _asgi_req(relay_receiver.app, "GET", "/relay/support/presets", headers=auth)
                    presets_body = json.loads(p_text)
                    self.assertGreaterEqual(presets_body["count"], 3)

                    code, _ = await _asgi_req(
                        relay_receiver.app,
                        "POST",
                        "/relay/wechat",
                        body=json.dumps(
                            {
                                "msg_type": "text",
                                "msg_id": "step3_exact_1",
                                "from_user": "o_http",
                                "to_user": "gh_lib",
                                "content": "开馆时间？",
                            },
                            ensure_ascii=False,
                        ).encode("utf-8"),
                        headers=auth,
                    )
                    self.assertEqual(code, 200)
                    await relay_receiver.app.state.support_pipeline.wait_for_idle(timeout=2.0)

                    _, runs_text = await _asgi_req(
                        relay_receiver.app, "GET", "/relay/support/triage-runs", headers=auth
                    )
                    runs = json.loads(runs_text)
                    self.assertEqual(runs["count"], 1)
                    self.assertEqual(runs["runs"][0]["stage_path"], "exact_alias")
                    self.assertEqual(runs["runs"][0]["preset_id"], "preset_opening_hours")

        asyncio.run(run_http())

    def test_joint_systemone_case_relation_new_topic_ack_and_timeout_during_takeover(self):
        from support_backend.decision_client import DecisionAnswer, DecisionClientError

        async def scenario():
            store = SupportStore(
                self.db_path,
                merge_enabled=False,
                defer_case_routing_to_triage=True,
            )
            sent: list[tuple[str, str]] = []
            decision_calls: list[dict[str, object]] = []
            next_decision: dict[str, object] = {"mode": "ok", "answers": {}}

            class FakeDecisionClient:
                def evaluate(self, *, state, questions, timeout_seconds=None):
                    decision_calls.append({"state": state, "questions": questions})
                    if next_decision["mode"] == "timeout":
                        raise DecisionClientError("timeout")
                    return next_decision["answers"], 120

            class FakeKnowledge:
                def query(self, question, *, clarification_context="", allow_clarify=True):
                    if "打印机" in question:
                        return Tier2Result(
                            outcome="answered",
                            reply_text="三楼自助打印黑白每页 0.2 元。",
                            source_url="https://lib.stu.edu.cn/print",
                            section_title="自助打印",
                            is_long_formatted=False,
                        )
                    return Tier2Result(outcome="no_evidence", reply_text="")

            responder = SupportResponder(
                store=store,
                preset_catalog=self.catalog,
                decision_client=FakeDecisionClient(),
                knowledge_responder=FakeKnowledge(),
            )

            def fake_send(to_user: str, content: str):
                sent.append((to_user, content))
                return {"ok": True, "errcode": 0, "errmsg": "ok", "duration_ms": 5}

            pipeline = SupportPipeline(
                store,
                send_text_fn=fake_send,
                auto_reply_enabled=True,
                triage_fn=responder.triage,
            )
            pipeline.commit_handler = lambda outcome, plan: responder.apply_committed_plan(
                outcome, plan, deliver_reply_fn=pipeline.deliver_reply
            )
            await pipeline.start()
            try:
                # Seed an active `replied` case for reader o_rel
                case = store.create_staff_case(
                    account_id="gh_lib",
                    reader_id="o_rel",
                    summary="静音舱怎么预约",
                    latest_message="静音舱怎么预约？",
                )
                store.mark_staff_case_replied(
                    case.case_id,
                    "静音舱可以通过预约系统提前一天预约。",
                    operator_username="lib_staff",
                )

                # Exact aliases and unrelated public questions become separate cases during takeover.
                next_decision["answers"] = {
                    "route": DecisionAnswer(choice="public_qa", confidence=0.92),
                    "preset_id": DecisionAnswer(choice="none", confidence=0.95),
                    "case_relation": DecisionAnswer(choice="new_topic", confidence=0.94),
                }
                for msg_id, question in (("rel_0", "开馆时间"), ("rel_1", "三楼打印机怎么收费")):
                    result, payload = self._run_question(pipeline, msg_id, "o_rel", question)
                    await pipeline.process_ingest_side_effects(result, payload)
                    await pipeline.wait_for_idle(timeout=2.0)
                self.assertEqual(len(decision_calls), 2)
                self.assertIn("active_staff_case", decision_calls[-1]["state"])
                self.assertIn("case_relation", decision_calls[-1]["questions"])
                self.assertEqual(sent, [])
                self.assertEqual([c["case_id"] for c in store.list_staff_cases(status="replied")], [case.case_id])
                new_cases = store.list_staff_cases(status="open")
                self.assertEqual({c["summary"] for c in new_cases}, {"开馆时间", "三楼打印机怎么收费"})
                for new_case in new_cases:
                    store.close_staff_case(new_case["case_id"])

                # 3) Layer 1 same_case_followup: zero-overlap follow-up flips replied -> open & appends to SAME case
                next_decision["answers"] = {
                    "route": DecisionAnswer(choice="clarify", confidence=0.60),
                    "preset_id": DecisionAnswer(choice="none", confidence=0.90),
                    "case_relation": DecisionAnswer(choice="same_case_followup", confidence=0.5),
                }
                sent_before_followup = len(sent)
                res2, p2 = self._run_question(pipeline, "rel_2", "o_rel", "那周末也能约吗？")
                await pipeline.process_ingest_side_effects(res2, p2)
                await pipeline.wait_for_idle(timeout=2.0)
                self.assertEqual(len(sent), sent_before_followup)
                open_cases = store.list_staff_cases(status="open")
                self.assertEqual(len(open_cases), 1)
                self.assertEqual(open_cases[0]["case_id"], case.case_id)
                self.assertEqual(open_cases[0]["messages"][-1]["content"], "那周末也能约吗？")

                # Staff replies again -> replied
                store.mark_staff_case_replied(
                    case.case_id,
                    "周末同样开放预约，规则一致。",
                    operator_username="lib_staff",
                )

                # 4) Layer 1 same_case_ack: natural-language resolution closes replied case silently
                sent_before_ack = len(sent)
                next_decision["answers"] = {
                    "route": DecisionAnswer(choice="unknown", confidence=0.80),
                    "preset_id": DecisionAnswer(choice="none", confidence=0.95),
                    "case_relation": DecisionAnswer(choice="same_case_ack", confidence=0.93),
                }
                res3, p3 = self._run_question(pipeline, "rel_3", "o_rel", "刚约上了，太棒了")
                await pipeline.process_ingest_side_effects(res3, p3)
                await pipeline.wait_for_idle(timeout=2.0)
                self.assertEqual(len(sent), sent_before_ack)
                self.assertEqual(store.get_staff_case_target(case.case_id)["status"], "closed")
                self.assertEqual(store.get_staff_case_with_messages(case.case_id)["closed_by"], "auto:reader_ack")

                # 5) Layer 2 timeout fallback: blind time window is GONE (new short topic NOT hijacked),
                #    while explicit follow-up marker STILL attaches cleanly.
                case2 = store.create_staff_case(
                    account_id="gh_lib",
                    reader_id="o_rel_timeout",
                    summary="静音舱刷卡打不开",
                    latest_message="静音舱门禁刷卡打不开",
                )
                store.mark_staff_case_replied(
                    case2.case_id,
                    "请重新刷校园卡试一下。",
                    operator_username="lib_staff",
                )
                next_decision["mode"] = "timeout"

                # An unrelated question still gets its own ticket on classifier timeout.
                res4, p4 = self._run_question(pipeline, "rel_4", "o_rel_timeout", "三楼打印机怎么收费")
                await pipeline.process_ingest_side_effects(res4, p4)
                await pipeline.wait_for_idle(timeout=2.0)
                self.assertEqual(sent, [])
                self.assertEqual([c["case_id"] for c in store.list_staff_cases(status="replied")], [case2.case_id])
                new_case, = store.list_staff_cases(status="open")
                self.assertEqual(new_case["summary"], "三楼打印机怎么收费")
                store.close_staff_case(new_case["case_id"])

                # Explicit follow-up marker during timeout -> attaches to case2 & flips replied -> open
                sent_before_followup = len(sent)
                res5, p5 = self._run_question(pipeline, "rel_5", "o_rel_timeout", "试过了还是不行")
                await pipeline.process_ingest_side_effects(res5, p5)
                await pipeline.wait_for_idle(timeout=2.0)
                self.assertEqual(len(sent), sent_before_followup)
                open_after = store.list_staff_cases(status="open")
                self.assertEqual(len(open_after), 1)
                self.assertEqual(open_after[0]["case_id"], case2.case_id)
            finally:
                await pipeline.stop()
                store.close()

        asyncio.run(scenario())

if __name__ == "__main__":
    unittest.main()
