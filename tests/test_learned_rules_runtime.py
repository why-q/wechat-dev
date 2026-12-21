"""Runtime integration tests for feedback-enhancement learned routing rules."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import tempfile
import unittest

from support_backend.db import SupportStore
from support_backend.decision_client import DecisionAnswer, DecisionClientError
from support_backend.filters import GREETING_REPLY, classify_message
from support_backend.llm_client import UnifiedModelRouter
from support_backend.model_config import ModelRegistry
from support_backend.pipeline import SupportPipeline
from support_backend.presets import PresetCatalog, write_dynamic_preset
from support_backend.responder import (
    SupportResponder,
    UNKNOWN_SCOPE_TEMPLATE_REPLY,
    VAGUE_COMPLAINT_REPLY,
)


class _StubDecisionClient:
    def __init__(self, answers: dict[str, DecisionAnswer]) -> None:
        self.answers = answers
        self.calls = 0

    def evaluate(self, *, state, questions, timeout_seconds=None):
        self.calls += 1
        return self.answers, 12


def _make_catalog(tmp_path: Path) -> PresetCatalog:
    corpus_dir = tmp_path / "corpus"
    corpus_dir.mkdir(exist_ok=True)
    write_dynamic_preset(
        corpus_dir,
        preset_id="preset_opening_hours",
        title="开馆时间",
        aliases=["开馆时间"],
        applicability="常规开馆时间",
        body="每天 8:00-22:00 开放。",
    )
    return PresetCatalog.from_corpus_dir(corpus_dir)


class LearnedRulesRuntimeTests(unittest.TestCase):
    def test_runtime_preset_auto_promote_and_bypass_decision_model(self) -> None:
        tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(tmpdir.cleanup)
        tmp_path = Path(tmpdir.name)
        store = SupportStore(tmp_path / "support.db", merge_enabled=True)
        catalog = _make_catalog(tmp_path)
        stub = _StubDecisionClient(
            {
                "route": DecisionAnswer(choice="public_qa", confidence=0.96),
                "preset_id": DecisionAnswer(choice="preset_opening_hours", confidence=0.95),
            }
        )
        responder = SupportResponder(
            store=store,
            preset_catalog=catalog,
            decision_client=stub,
            auto_learn_enabled=True,
            learn_auto_min_readers=2,
        )
        replies: list[str] = []

        async def _deliver(**kwargs):
            replies.append(kwargs["content"])
            return len(replies)

        async def _run_one(reader_id: str, msg_id: str, text: str):
            ingest = store.ingest_event(
                {
                    "to_user": "acc1",
                    "from_user": reader_id,
                    "msg_id": msg_id,
                    "msg_type": "text",
                    "content": text,
                },
                classify_message("text", text),
            )
            assert ingest.batch is not None
            outcome = store.flush_due_batches(now_epoch=store.now() + 30.0)[0]
            plan = await responder.triage(outcome)
            await responder.apply_committed_plan(outcome, plan, deliver_reply_fn=_deliver)
            return plan

        try:
            # Reader 1: goes through Tier 1b -> creates candidate
            plan1 = asyncio.run(_run_one("r1", "m1", "啥时候开馆"))
            assert plan1.stage_path == "decision_preset"
            assert stub.calls == 1
            assert len(store.list_learned_rules(status="candidate")) == 1
            assert len(store.list_learned_rules(status="active")) == 0

            # Reader 2: goes through Tier 1b -> reaches quorum (2) -> auto-promoted & hot-reloaded!
            plan2 = asyncio.run(_run_one("r2", "m2", "啥时候开馆？"))
            assert plan2.stage_path == "decision_preset"
            assert stub.calls == 2
            active = store.list_learned_rules(status="active")
            assert len(active) == 1
            assert active[0].source == "auto_promoted"

            # Reader 3: bypasses Tier 1b completely via learned_exact!
            plan3 = asyncio.run(_run_one("r3", "m3", "啥时候开馆！"))
            assert plan3.stage_path == "learned_exact"
            assert plan3.preset_id == "preset_opening_hours"
            assert plan3.learned_rule_id == active[0].rule_id
            assert stub.calls == 2  # No new decision model call!
            assert store.get_learned_rule(active[0].rule_id).hit_count == 1
        finally:
            store.close()

    def test_learning_requires_standalone_context_across_routes(self) -> None:
        for text, route, target, stage in (
            ("啥时候开馆", "public_qa", "preset", "decision_preset"),
            ("早上好呀", "greeting", "greeting", "decision_greeting"),
            ("系统太差了", "vague_complaint", "vague_complaint", "decision_vague_complaint"),
            ("今天天气咋样", "unknown", "unknown", "decision_unknown_fallback"),
            ("图书馆好热", "staff_action", "onsite", "campus_staff"),
        ):
            with self.subTest(target=target), tempfile.TemporaryDirectory() as tmp:
                tmp_path = Path(tmp)
                with SupportStore(tmp_path / "support.db", merge_enabled=True) as store:
                    stub = _StubDecisionClient({})
                    responder = SupportResponder(
                        store=store, preset_catalog=_make_catalog(tmp_path), decision_client=stub,
                        auto_learn_enabled=True, learn_auto_min_readers=2,
                    )

                    def flush(reader: str, message: str, suffix: str):
                        store.ingest_event(
                            {"to_user": "acc1", "from_user": reader, "msg_id": f"{reader}-{suffix}",
                             "msg_type": "text", "content": message},
                            classify_message("text", message),
                        )
                        return store.flush_due_batches(now_epoch=store.now() + 30.0)[0]

                    async def deliver(**kwargs):
                        return 1

                    async def ask(reader: str, context: DecisionAnswer | None, *, with_history: bool = True):
                        if with_history:
                            flush(reader, "周末能进图书馆吗？", "prior")
                        stub.answers = {
                            "route": DecisionAnswer(choice=route, confidence=0.96),
                            "preset_id": DecisionAnswer(
                                choice="preset_opening_hours" if target == "preset" else "none", confidence=0.96,
                            ),
                            "campus": DecisionAnswer(choice="onsite_unknown" if target == "onsite" else "none",
                                                     confidence=0.96),
                        }
                        if context is not None:
                            stub.answers["message_context"] = context
                        outcome = flush(reader, text, "current")
                        plan = await responder.triage(outcome)
                        self.assertEqual(plan.stage_path, stage)
                        await responder.apply_committed_plan(outcome, plan, deliver_reply_fn=deliver)

                    for index, context in enumerate((
                        None,
                        DecisionAnswer(choice="1", confidence=0.99),
                        DecisionAnswer(choice="invalid", confidence=0.99),
                        DecisionAnswer(choice="standalone"),
                        DecisionAnswer(choice="standalone", confidence=0.85),
                        DecisionAnswer(choice="standalone", confidence=1.01),
                        DecisionAnswer(choice="standalone", confidence=0.99, protocol="openai_chat"),
                    )):
                        with self.subTest(context=context):
                            asyncio.run(ask(f"blocked-{index}", context))
                            self.assertEqual(store.list_learned_rules(), [])

                    asyncio.run(ask("first", None, with_history=False))
                    asyncio.run(ask("standalone", DecisionAnswer(choice="standalone", confidence=0.99)))
                    rule, = store.list_learned_rules()
                    self.assertEqual(rule.target_kind, target)
                    self.assertEqual(rule.distinct_readers_count, 2)
                    self.assertEqual(rule.status, "candidate" if target == "onsite" else "active")

    def test_mixed_preset_route_confidence_requires_qualified_readers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            with SupportStore(tmp_path / "support.db", merge_enabled=True) as store:
                stub = _StubDecisionClient({})
                responder = SupportResponder(
                    store=store, preset_catalog=_make_catalog(tmp_path), decision_client=stub,
                    auto_learn_enabled=True, learn_auto_min_readers=2,
                )

                async def deliver(**kwargs):
                    return 1

                async def ask(reader: str, msg_id: str, route_confidence: float):
                    stub.answers = {
                        "route": DecisionAnswer(choice="public_qa", confidence=route_confidence),
                        "preset_id": DecisionAnswer(choice="preset_opening_hours", confidence=0.95),
                        "message_context": DecisionAnswer(choice="standalone", confidence=0.96),
                    }
                    text = "啥时候开馆"
                    store.ingest_event(
                        {"to_user": "acc1", "from_user": reader, "msg_id": msg_id,
                         "msg_type": "text", "content": text},
                        classify_message("text", text),
                    )
                    outcome = store.flush_due_batches(now_epoch=store.now() + 30.0)[0]
                    plan = await responder.triage(outcome)
                    await responder.apply_committed_plan(outcome, plan, deliver_reply_fn=deliver)
                    return plan

                for index, (reader, route_confidence) in enumerate(
                    (("low", 0.85), ("high", 0.96), ("high", 0.96), ("low", 0.96))
                ):
                    plan = asyncio.run(ask(reader, f"mixed-{index}", route_confidence))
                    assert plan.stage_path == "decision_preset"
                    rule = store.list_learned_rules()[0]
                    assert rule.status == ("active" if index == 3 else "candidate")
                    assert rule.capture_count == index + 1
                    assert rule.distinct_readers_count == min(index + 1, 2)
                plan = asyncio.run(ask("third", "mixed-4", 0.96))
                assert plan.stage_path == "learned_exact"
                assert stub.calls == 4

    def test_chat_fallback_routes_without_learning_from_distinct_readers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            registry = ModelRegistry(tmp_path / "models.json", env={
                "SUPPORT_DECISION_BASE_URL": "https://dec.example.com",
                "SUPPORT_DECISION_API_KEY": "test-systemone-key",
                "RAG_LLM_API_BASE": "https://chat.example.com/v1",
                "RAG_LLM_API_KEY": "test-chat-key",
                "RAG_LLM_MODEL": "test-chat-model",
            })
            choices = {"route": "public_qa", "preset_id": "preset_opening_hours", "campus": "none"}
            chat_output = json.dumps({
                qid: {"choice": choice, "confidence": 0.96} for qid, choice in choices.items()
            })
            systemone_available = False

            def systemone(resolved, *, state, questions):
                if not systemone_available:
                    raise DecisionClientError("http_502", status_code=502)
                return {qid: DecisionAnswer(choice=choice, confidence=0.96) for qid, choice in choices.items()}, 12

            router = UnifiedModelRouter(
                registry, systemone_caller=systemone, chat_caller=lambda *_args, **_kwargs: chat_output,
            )
            with SupportStore(tmp_path / "support.db", merge_enabled=True) as store:
                responder = SupportResponder(
                    store=store, preset_catalog=_make_catalog(tmp_path), model_router=router,
                    auto_learn_enabled=True, learn_auto_min_readers=2,
                )
                replies: list[str] = []

                async def deliver(**kwargs):
                    replies.append(kwargs["content"])
                    return len(replies)

                async def ask(reader_id: str):
                    text = "啥时候开馆"
                    store.ingest_event(
                        {"to_user": "acc1", "from_user": reader_id, "msg_id": reader_id,
                         "msg_type": "text", "content": text},
                        classify_message("text", text),
                    )
                    outcome = store.flush_due_batches(now_epoch=store.now() + 30.0)[0]
                    plan = await responder.triage(outcome)
                    await responder.apply_committed_plan(outcome, plan, deliver_reply_fn=deliver)
                    self.assertEqual(plan.stage_path, "decision_preset")
                    return plan

                chat_plan1 = asyncio.run(ask("r1"))
                chat_plan2 = asyncio.run(ask("r2"))
                self.assertEqual(chat_plan1.decision_protocol, "openai_chat")
                self.assertEqual(chat_plan2.decision_protocol, "openai_chat")
                self.assertEqual(chat_plan1.decision_confidence, 0.96)
                self.assertEqual(replies, ["每天 8:00-22:00 开放。"] * 2)
                self.assertEqual(store.list_learned_rules(status="candidate"), [])
                self.assertEqual(store.list_learned_rules(status="active"), [])

                systemone_available = True
                systemone_plan1 = asyncio.run(ask("r3"))
                self.assertEqual(systemone_plan1.decision_protocol, "systemone")
                self.assertEqual(len(store.list_learned_rules(status="candidate")), 1)
                asyncio.run(ask("r4"))
                self.assertEqual(
                    [rule.target_id for rule in store.list_learned_rules(status="active")],
                    ["preset_opening_hours"],
                )

    def test_runtime_greeting_route_confidence_and_filter_zero_latency(self) -> None:
        tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(tmpdir.cleanup)
        tmp_path = Path(tmpdir.name)
        store = SupportStore(tmp_path / "support.db", merge_enabled=True)
        catalog = _make_catalog(tmp_path)
        # Note: preset_id confidence is low (0.40) while route=greeting confidence is high (0.96).
        stub = _StubDecisionClient(
            {
                "route": DecisionAnswer(choice="greeting", confidence=0.96),
                "preset_id": DecisionAnswer(choice="none", confidence=0.40),
            }
        )
        responder = SupportResponder(
            store=store,
            preset_catalog=catalog,
            decision_client=stub,
            auto_learn_enabled=True,
            learn_auto_min_readers=2,
        )
        pipeline = SupportPipeline(store=store, responder=responder)

        async def _deliver(**kwargs):
            return 1

        async def _run_triage(reader_id: str, msg_id: str, text: str):
            res = pipeline.ingest_sync(
                {
                    "to_user": "acc1",
                    "from_user": reader_id,
                    "msg_id": msg_id,
                    "msg_type": "text",
                    "content": text,
                }
            )
            if res.batch is None:
                return res, None
            outcome = store.flush_due_batches(now_epoch=store.now() + 30.0)[0]
            plan = await responder.triage(outcome)
            await responder.apply_committed_plan(outcome, plan, deliver_reply_fn=_deliver)
            return res, plan

        try:
            _, plan1 = asyncio.run(_run_triage("r1", "mg1", "早上好呀"))
            assert plan1 is not None
            assert plan1.stage_path == "decision_greeting"
            # Verify route_confidence (0.96) was stored instead of preset_confidence (0.40).
            assert plan1.decision_confidence == 0.96
            assert plan1.reply_text == GREETING_REPLY

            _, plan2 = asyncio.run(_run_triage("r2", "mg2", "早上好呀！"))
            assert plan2 is not None
            assert stub.calls == 2
            active = store.list_learned_rules(status="active")
            assert len(active) == 1
            assert active[0].target_kind == "greeting"

            # Reader 3: Filter catches it at zero latency (category="greeting", reason="learned_greeting")!
            res3, plan3 = asyncio.run(_run_triage("r3", "mg3", "早上好呀"))
            assert res3.filter_decision.category == "greeting"
            assert res3.filter_decision.reason == "learned_greeting"
            assert plan3 is None
            assert stub.calls == 2
            assert store.get_learned_rule(active[0].rule_id).hit_count == 1
        finally:
            store.close()

    def test_runtime_low_confidence_candidate_then_human_approve_all_targets(self) -> None:
        tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(tmpdir.cleanup)
        tmp_path = Path(tmpdir.name)
        store = SupportStore(tmp_path / "support.db", merge_enabled=True)
        catalog = _make_catalog(tmp_path)
        stub = _StubDecisionClient(
            {
                "route": DecisionAnswer(choice="vague_complaint", confidence=0.72),
                "preset_id": DecisionAnswer(choice="none", confidence=0.90),
            }
        )
        responder = SupportResponder(
            store=store,
            preset_catalog=catalog,
            decision_client=stub,
            auto_learn_enabled=True,
            learn_auto_min_readers=2,
        )

        async def _deliver(**kwargs):
            return 1

        async def _run(reader_id: str, msg_id: str, text: str):
            store.ingest_event(
                {
                    "to_user": "acc1",
                    "from_user": reader_id,
                    "msg_id": msg_id,
                    "msg_type": "text",
                    "content": text,
                },
                classify_message("text", text),
            )
            outcome = store.flush_due_batches(now_epoch=store.now() + 30.0)[0]
            plan = await responder.triage(outcome)
            await responder.apply_committed_plan(outcome, plan, deliver_reply_fn=_deliver)
            return plan

        try:
            # 2 readers with low confidence (0.72 < 0.92) -> stays candidate for librarian review.
            asyncio.run(_run("r1", "mc1", "系统太差了"))
            asyncio.run(_run("r2", "mc2", "系统太差了"))
            cands = store.list_learned_rules(status="candidate")
            assert len(cands) == 1
            assert cands[0].target_kind == "vague_complaint"
            assert stub.calls == 2

            # Librarian approves & converts to anchored regex + hot reloads.
            store.approve_learned_rule(
                cands[0].rule_id,
                operator_username="lib1",
                match_type="regex",
                normalized_pattern=r"^(?:系统|网络)太差了?$",
            )
            responder.reload_learned_rules()

            plan3 = asyncio.run(_run("r3", "mc3", "网络太差了"))
            assert plan3.stage_path == "learned_regex"
            assert plan3.reply_text == VAGUE_COMPLAINT_REPLY
            assert stub.calls == 2

            # Unknown target also supported when approved.
            r_unk = store.record_learned_rule_candidate(
                target_kind="unknown",
                target_id="unknown",
                normalized_pattern="今天天气咋样",
                raw_example="今天天气咋样",
                reader_hash="h1",
                confidence=0.80,
                auto_eligible=False,
            )["rule"]
            store.approve_learned_rule(r_unk.rule_id, operator_username="lib1")
            responder.reload_learned_rules()

            plan4 = asyncio.run(_run("r4", "mc4", "今天天气咋样？"))
            assert plan4.stage_path == "learned_exact"
            assert plan4.reply_text == UNKNOWN_SCOPE_TEMPLATE_REPLY
            assert stub.calls == 2
        finally:
            store.close()


if __name__ == "__main__":
    unittest.main()
