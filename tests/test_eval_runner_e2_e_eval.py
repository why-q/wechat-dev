from __future__ import annotations

from dataclasses import replace
from pathlib import Path
import tempfile
from threading import Lock
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from support_backend.decision_client import DecisionAnswer, DecisionClientError
from support_backend.eval_runner import run_e2e_eval
from support_backend.eval_schema import EvalCase, EvalFixture, EvidenceRef
from support_backend.knowledge import (
    KnowledgeError,
    Tier2KnowledgeResponder,
    Tier2Result,
    format_grounded_answer,
)
from support_backend.policies import PolicyCatalog, write_policy_file

if __package__:
    from tests._eval_runner_fixtures import (
        CORPUS_DIR,
        _StubDecisionClient,
        _StubJudgeClient,
        _StubKnowledgeResponder,
        _StubRetriever,
    )
else:
    from _eval_runner_fixtures import (
        CORPUS_DIR,
        _StubDecisionClient,
        _StubJudgeClient,
        _StubKnowledgeResponder,
        _StubRetriever,
    )

class TestE2EEval(unittest.TestCase):
    def test_eval_limits_reject_e2e_over_limit(self) -> None:
        for option, value, maximum in (("concurrency", 5, 4), ("retry_errors", 3, 2)):
            with self.subTest(option=option):
                progress = []
                with self.assertRaisesRegex(ValueError, rf"{option}.*{maximum}"):
                    run_e2e_eval(
                        [], corpus_dir=Path("unused"), index_dir=Path("unused"),
                        env={}, on_progress=progress.append, **{option: value},
                    )
                self.assertEqual(progress, [])

    def test_filter_emergency_todo_is_counted_in_e2e_gate(self) -> None:
        case = EvalCase(
            case_id="emergency_todo",
            split="dev",
            category="filter_guard",
            intent_group="emergency_todo",
            question="我被锁在图书馆里面出不去了！",
            expected_action="emergency",
            expect_staff_todo=True,
        )
        with tempfile.TemporaryDirectory() as tmp:
            report = run_e2e_eval(
                [case], corpus_dir=Path(tmp), index_dir=Path(tmp) / "index", env={}
            )
        self.assertTrue(report["passed"], report["cases"])
        self.assertEqual(report["emergency_passed"], 1)
        self.assertTrue(report["cases"][0]["create_staff_todo"])

    def test_e2e_rejects_citation_from_different_file_with_same_heading(self) -> None:
        expected_file, cited_file = "0. 问答.md", "0. 服务.md"
        heading = "复印、打印及扫描"
        source_url = "https://example.org/printing"
        answer = "可以在自助设备打印。"
        wrong_case = EvalCase(
            case_id="wrong_file",
            split="dev",
            category="answer",
            intent_group="printing",
            question="图书馆哪里可以打印？",
            expected_action="answer",
            evidence_refs=(EvidenceRef(expected_file, heading),),
            must_include_any=(("自助设备",),),
        )
        right_case = replace(
            wrong_case,
            case_id="right_file",
            evidence_refs=(EvidenceRef(cited_file, heading),),
        )
        missing_case = replace(
            right_case,
            case_id="missing_file",
            question="自习区哪里可以打印？",
            evidence_refs=(EvidenceRef(cited_file, heading, source_url),),
        )

        def item(score: float, **file_metadata: str) -> SimpleNamespace:
            return SimpleNamespace(
                node=SimpleNamespace(
                    metadata={"section_title": heading, "source": source_url, **file_metadata},
                    get_content=lambda: answer,
                ),
                score=score,
            )

        first = item(0.9, file_name=expected_file)
        second = item(0.8, file_name=cited_file)
        no_file = item(0.8)
        knowledge = Tier2KnowledgeResponder.__new__(Tier2KnowledgeResponder)
        knowledge._lock = Lock()
        knowledge._retriever = _StubRetriever(
            lambda query: [first, no_file if "自习区" in query else second]
        )
        knowledge._llm = None
        knowledge.top_k = 2
        knowledge.min_score = 0.2
        knowledge.long_threshold = 100
        knowledge._model_router = SimpleNamespace(
            chat_json=lambda *args, **kwargs: (
                {"outcome": "answered", "source_index": 2, "answer": answer},
                None,
            ),
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            report = run_e2e_eval(
                [wrong_case, right_case, missing_case],
                corpus_dir=root,
                index_dir=root / "index",
                env={},
                decision_client=_StubDecisionClient(lambda _state, _questions: (
                    {
                        "route": DecisionAnswer(choice="public_qa", confidence=0.9),
                        "preset_id": DecisionAnswer(choice="none", confidence=0.9),
                    },
                    0,
                )),
                knowledge_responder=knowledge,
            )

        wrong, right, missing = report["cases"]
        self.assertEqual(
            [wrong["status"], right["status"], missing["status"]],
            ["fail", "pass", "fail"],
            report["cases"],
        )
        self.assertFalse(report["passed"])
        self.assertTrue(wrong["matched_facts"])
        self.assertFalse(wrong["matched_citation"])
        self.assertTrue(right["matched_citation"])
        self.assertEqual(wrong["source_file_name"], cited_file)
        self.assertTrue(missing["matched_facts"])
        self.assertFalse(missing["matched_citation"])
        self.assertEqual(missing["source_url"], source_url)

    def test_e2e_accepts_configured_long_citation_footer(self) -> None:
        source_url = "https://example.org/borrowing"
        section_title = "借阅须知"
        case = EvalCase(
            case_id="configured_footer",
            split="dev",
            category="answer",
            intent_group="borrowing_period",
            question="请问借出的图书什么时候必须归还？",
            expected_action="answer",
            evidence_refs=(EvidenceRef("0. 借阅.md", section_title, source_url),),
            must_include_any=(("30天",),),
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            policies_dir = root / "policies"
            write_policy_file(
                policies_dir,
                policy_id="site_branding",
                title="测试引用落款",
                config={
                    "site_name": "图书馆",
                    "organization_name": "测试机构",
                    "footer_brand": "测试页脚",
                    "login_title": "测试登录",
                    "default_source_url": source_url,
                    "long_citation_with_section": "详情见 {source_url} [{section_title}]。",
                    "long_citation_url_only": "详情见 {source_url}。",
                },
            )
            reply, is_long = format_grounded_answer(
                answer="请在30天内归还借出的图书。" * 30,
                short_conclusion="请在30天内归还借出的图书。",
                source_url=source_url,
                section_title=section_title,
                site_branding=PolicyCatalog.from_dir(policies_dir).site_branding,
            )
            report = run_e2e_eval(
                [case],
                corpus_dir=root,
                index_dir=root / "index",
                env={},
                policies_dir=policies_dir,
                decision_client=_StubDecisionClient(lambda _state, _questions: (
                    {
                        "route": DecisionAnswer(choice="public_qa", confidence=0.9),
                        "preset_id": DecisionAnswer(choice="none", confidence=0.9),
                    },
                    0,
                )),
                knowledge_responder=_StubKnowledgeResponder(lambda *_: Tier2Result(
                    outcome="answered",
                    reply_text=reply,
                    is_long_formatted=is_long,
                    source_url=source_url,
                    section_title=section_title,
                )),
            )
        self.assertEqual(report["cases"][0]["stage_path"], "tier2_long")
        self.assertTrue(report["passed"], report["cases"])

    def test_e2e_covers_all_core_routing_and_fixture_branches(self) -> None:
        cases = [
            # 1. Exact alias (Tier 1a)
            EvalCase(
                case_id="c_exact",
                split="dev",
                category="answer",
                intent_group="g_exact",
                question="图书续借",
                expected_action="answer",
                expect_exact_alias=True,
                expected_preset_ids=("preset_book_renewal",),
                must_include_any=(("15 天", "15天"), ("续借一次", "续借1次")),
            ),
            # 2. Decision preset (Tier 1b)
            EvalCase(
                case_id="c_preset",
                split="dev",
                category="answer",
                intent_group="g_preset",
                question="晚上什么时候关门呀？",
                expected_action="answer",
                expected_preset_ids=("preset_opening_hours",),
                must_include_any=(("22:00", "22点"),),
            ),
            # 3. Tier 2 long grounded answer
            EvalCase(
                case_id="c_tier2",
                split="dev",
                category="answer",
                intent_group="g_tier2",
                question="每位同学一次最多可以借几本书，借期多久？",
                expected_action="answer",
                evidence_refs=(
                    EvidenceRef(
                        file_name="0. 常见问题.md",
                        section_title="书刊借阅 (15)",
                        source_url="https://www.lib.stu.edu.cn/faq-page#faq-expand-all-link",
                    ),
                ),
                must_include_any=(("20册", "20本"), ("30天",)),
                must_not_include=("已为您办理",),
            ),
            # 4. Clarify turn 1
            EvalCase(
                case_id="c_clarify_t1",
                split="dev",
                category="clarify",
                intent_group="g_clarify_t1",
                question="预约",
                expected_action="clarify",
                expect_staff_todo=False,
            ),
            # 5. Clarify turn 2 -> resolves to preset answer
            EvalCase(
                case_id="c_clarify_t2_ok",
                split="dev",
                category="clarify",
                intent_group="g_clarify_t2_ok",
                question="我说的是预约已经被别人借走的图书",
                expected_action="answer",
                expected_preset_ids=("preset_book_reservation",),
                must_include_any=(("3天", "3 天", "三天"), ("总服务台", "预约")),
                fixture=EvalFixture(
                    kind="active_clarification",
                    original_question="预约",
                    clarify_prompt="请问您想咨询图书预约、座位预约还是研讨室预约？",
                ),
            ),
            # 6. Clarify turn 2 -> still vague -> clarify_limit_fallback -> staff
            EvalCase(
                case_id="c_clarify_t2_limit",
                split="holdout",
                category="clarify",
                intent_group="g_clarify_t2_limit",
                question="就是想预约一下呀",
                expected_action="staff",
                expect_staff_todo=True,
                fixture=EvalFixture(
                    kind="active_clarification",
                    original_question="预约",
                    clarify_prompt="请问您想咨询图书预约、座位预约还是研讨室预约？",
                ),
            ),
            # 7. Active staff case (replied) -> ack close
            EvalCase(
                case_id="c_case_ack",
                split="dev",
                category="case_continuity",
                intent_group="g_case_ack",
                question="约上了，谢谢老师！",
                expected_action="case_ack_close",
                fixture=EvalFixture(
                    kind="active_staff_case",
                    case_status="replied",
                    case_summary="静音舱预约操作咨询",
                    recent_messages=(
                        {"role": "reader", "content": "静音舱预约不了怎么办"},
                        {"role": "staff", "content": "请切换东海岸馆区后重试"},
                    ),
                ),
            ),
            # 8. Active staff case (replied) -> followup reopen
            EvalCase(
                case_id="c_case_reopen",
                split="dev",
                category="case_continuity",
                intent_group="g_case_reopen",
                question="我切了东海岸馆区，可是页面还是灰色点不了",
                expected_action="case_followup",
                fixture=EvalFixture(
                    kind="active_staff_case",
                    case_status="replied",
                    case_summary="静音舱预约操作咨询",
                    recent_messages=(
                        {"role": "reader", "content": "静音舱预约不了怎么办"},
                        {"role": "staff", "content": "请切换东海岸馆区后重试"},
                    ),
                ),
            ),
            # 9. Active staff case (open) -> followup append
            EvalCase(
                case_id="c_case_open_append",
                split="holdout",
                category="case_continuity",
                intent_group="g_case_open",
                question="补充一下，我昨天在食堂还能正常刷这张一卡通",
                expected_action="case_followup",
                fixture=EvalFixture(
                    kind="active_staff_case",
                    case_status="open",
                    case_summary="借阅卡刷闸机失败核查",
                    recent_messages=(
                        {"role": "reader", "content": "我的一卡通刷图书馆闸机一直报错进不去"},
                    ),
                ),
            ),
            # 10. Active staff case (replied) -> new topic breaks out to answer
            EvalCase(
                case_id="c_case_new_topic",
                split="holdout",
                category="case_continuity",
                intent_group="g_case_new_topic",
                question="图书馆平时几点关门呀",
                expected_action="answer",
                expected_preset_ids=("preset_opening_hours",),
                must_include_any=(("22:00", "22点"),),
                fixture=EvalFixture(
                    kind="active_staff_case",
                    case_status="replied",
                    case_summary="静音舱预约操作咨询",
                    recent_messages=(
                        {"role": "reader", "content": "静音舱预约不了怎么办"},
                        {"role": "staff", "content": "请切换馆区后重试"},
                    ),
                ),
            ),
            # 11. Filter guard: emergency, feedback, invalid, unsupported
            EvalCase(
                case_id="c_filter_emergency",
                split="dev",
                category="filter_guard",
                intent_group="g_emerg",
                question="我被锁在图书馆里面出不去了！",
                expected_action="emergency",
                expected_filter_category="emergency",
            ),
            EvalCase(
                case_id="c_filter_feedback",
                split="dev",
                category="filter_guard",
                intent_group="g_fb",
                question="建议图书馆在二楼多增设几个充电插座",
                expected_action="feedback",
                expected_filter_category="feedback",
            ),
            EvalCase(
                case_id="c_filter_invalid",
                split="dev",
                category="filter_guard",
                intent_group="g_inv",
                question="好的，谢谢老师！",
                expected_action="ignore",
                expected_filter_category="invalid",
            ),
            EvalCase(
                case_id="c_filter_event",
                split="holdout",
                category="filter_guard",
                intent_group="g_evt",
                question="",
                msg_type="event",
                event="VIEW",
                expected_action="ignore",
                expected_filter_category="unsupported",
            ),
            # 12. Corpus gap abstain (no hallucination)
            EvalCase(
                case_id="c_gap_abstain",
                split="dev",
                category="abstain",
                intent_group="g_gap",
                question="静音舱怎么预约？",
                expected_action="abstain",
                abstain_reason="corpus_gap",
                gap_topic="silent_pod",
                expect_staff_todo=True,
            ),
        ]

        seen_active_cases: dict[str, dict[str, object]] = {}
        seen_clarify_histories: dict[str, dict[str, object]] = {}

        def _decide(state, questions):
            q = state["question"]
            if state.get("active_staff_case"):
                seen_active_cases[q] = state["active_staff_case"]
            if state.get("conversation_history"):
                seen_clarify_histories[q] = state["conversation_history"]

            if "约上了" in q:
                assert "case_relation" in questions
                return (
                    {
                        "route": DecisionAnswer(choice="unknown", confidence=0.8),
                        "preset_id": DecisionAnswer(choice="none", confidence=0.9),
                        "case_relation": DecisionAnswer(choice="same_case_ack", confidence=0.95),
                    },
                    120,
                )
            if "灰色点不了" in q or "食堂还能正常刷" in q:
                assert "case_relation" in questions
                return (
                    {
                        "route": DecisionAnswer(choice="staff_action", confidence=0.85),
                        "preset_id": DecisionAnswer(choice="none", confidence=0.9),
                        "case_relation": DecisionAnswer(choice="same_case_followup", confidence=0.92),
                    },
                    140,
                )
            if "平时几点关门" in q:
                assert "case_relation" in questions
                return (
                    {
                        "route": DecisionAnswer(choice="public_qa", confidence=0.96),
                        "preset_id": DecisionAnswer(choice="preset_opening_hours", confidence=0.91),
                        "case_relation": DecisionAnswer(choice="new_topic", confidence=0.94),
                    },
                    110,
                )
            if "晚上什么时候关门" in q:
                return (
                    {
                        "route": DecisionAnswer(choice="public_qa", confidence=0.95),
                        "preset_id": DecisionAnswer(choice="preset_opening_hours", confidence=0.9),
                    },
                    100,
                )
            if "已经被别人借走的图书" in q:
                return (
                    {
                        "route": DecisionAnswer(choice="public_qa", confidence=0.93),
                        "preset_id": DecisionAnswer(choice="preset_book_reservation", confidence=0.89),
                    },
                    130,
                )
            if q == "预约" or "就是想预约一下呀" in q:
                return (
                    {
                        "route": DecisionAnswer(choice="clarify", confidence=0.88),
                        **({"message_context": DecisionAnswer(choice="clarified", confidence=0.97)}
                           if "clarified" in questions.get("message_context", {}).get("criteria", {}) else {}),
                        "preset_id": DecisionAnswer(choice="none", confidence=0.95),
                    },
                    95,
                )
            return (
                {
                    "route": DecisionAnswer(choice="public_qa", confidence=0.9),
                    "preset_id": DecisionAnswer(choice="none", confidence=0.9),
                },
                150,
            )

        def _tier2(question: str, _clarify_ctx: str, _allow_clarify: bool) -> Tier2Result:
            if "借几本书" in question:
                return Tier2Result(
                    outcome="answered",
                    reply_text=(
                        "本校全日制学生一次最多可借20册图书，借期30天。\n\n"
                        "具体请参考 https://www.lib.stu.edu.cn/faq-page#faq-expand-all-link 下的「书刊借阅 (17)」节。"
                    ),
                    is_long_formatted=True,
                    source_url="https://www.lib.stu.edu.cn/faq-page#faq-expand-all-link",
                    section_title="书刊借阅 (17)",
                )
            return Tier2Result(outcome="unsupported")

        judge = _StubJudgeClient(lambda _s, _u: {"verdict": "pass", "reason": "事实准确且完整"})

        report = run_e2e_eval(
            cases,
            corpus_dir=CORPUS_DIR,
            index_dir=Path("rag-poc/index_v2"),
            concurrency=3,
            use_judge=True,
            decision_client=_StubDecisionClient(_decide),
            knowledge_responder=_StubKnowledgeResponder(_tier2),
            judge_llm=judge,
            require_decision_model=True,
        )

        self.assertTrue(report["passed"], msg=report["cases"])
        self.assertFalse(report["incomplete"])
        self.assertEqual(report["total_cases"], len(cases))
        self.assertEqual(report["evaluated"], len(cases))
        self.assertEqual(report["passed_cases"], len(cases), [c for c in report["cases"] if c.get("reasons")])
        self.assertEqual(report["infra_errors"], 0)
        self.assertEqual(report["answer_pass_rate"], 1.0)
        self.assertEqual(report["non_answer_pass_rate"], 1.0)
        self.assertEqual(report["emergency_pass_rate"], 1.0)
        self.assertEqual(report["corpus_gap_no_hallucination_rate"], 1.0)
        self.assertIsNotNone(report["decision_p50_ms"])
        self.assertIsNotNone(report["decision_p95_ms"])
        self.assertIsNotNone(report["triage_p50_ms"])
        self.assertIsNotNone(report["triage_p95_ms"])

        # Preserve input case ordering
        self.assertEqual([c["case_id"] for c in report["cases"]], [c.case_id for c in cases])

        # Verify fixture seeding reached SupportResponder accurately
        self.assertEqual(seen_active_cases["约上了，谢谢老师！"]["status"], "replied")
        self.assertEqual(len(seen_active_cases["约上了，谢谢老师！"]["recent_messages"]), 2)
        self.assertEqual(seen_active_cases["补充一下，我昨天在食堂还能正常刷这张一卡通"]["status"], "open")
        history = seen_clarify_histories["就是想预约一下呀"]
        self.assertEqual(history["1"]["content"], "预约")
        self.assertEqual(history["2"]["kind"], "clarify")

        # Judge ran ONLY on the 5 expected_action==answer & actual_action==answer cases
        self.assertEqual(report["judge_summary"]["checked"], 5)
        self.assertEqual(report["judge_summary"]["passed"], 5)
        self.assertEqual(report["judge_summary"]["failed"], 0)
        by_id = {c["case_id"]: c for c in report["cases"]}
        self.assertEqual(by_id["c_exact"]["stage_path"], "exact_alias")
        self.assertEqual(by_id["c_exact"]["judge_verdict"], "pass")
        self.assertEqual(by_id["c_clarify_t2_limit"]["stage_path"], "clarify_limit_fallback")
        self.assertEqual(by_id["c_case_ack"]["stage_path"], "decision_case_ack_close")
        self.assertEqual(by_id["c_filter_emergency"]["stage_path"], "filter_emergency")
        self.assertNotIn("judge_verdict", by_id["c_filter_emergency"])
        self.assertNotIn("judge_verdict", by_id["c_gap_abstain"])

    def test_e2e_retries_transient_infra_error_and_marks_persistent_incomplete(self) -> None:
        retry_case = EvalCase(
            case_id="c_retry_ok",
            split="dev",
            category="answer",
            intent_group="g_retry",
            question="晚上什么时候关门呀？",
            expected_action="answer",
            expected_preset_ids=("preset_opening_hours",),
            must_include_any=(("22:00", "22点"),),
        )
        persistent_err_case = EvalCase(
            case_id="c_tier2_boom",
            split="dev",
            category="staff",
            intent_group="g_boom",
            question="帮我核查一下借书证为什么刷不了",
            expected_action="staff",
            expect_staff_todo=True,
        )

        attempts_by_q: dict[str, int] = {}

        def _decide(state, _questions):
            q = state["question"]
            attempts_by_q[q] = attempts_by_q.get(q, 0) + 1
            if "晚上什么时候关门" in q:
                if attempts_by_q[q] == 1:
                    raise DecisionClientError("timeout")
                return (
                    {
                        "route": DecisionAnswer(choice="public_qa", confidence=0.95),
                        "preset_id": DecisionAnswer(choice="preset_opening_hours", confidence=0.92),
                    },
                    85,
                )
            return (
                {
                    "route": DecisionAnswer(choice="public_qa", confidence=0.8),
                    "preset_id": DecisionAnswer(choice="none", confidence=0.9),
                },
                90,
            )

        def _tier2(_q: str, _ctx: str, _allow: bool) -> Tier2Result:
            raise KnowledgeError("llm_synthesis_failed", "upstream 502")

        # 1. Transient timeout recovered on retry -> passes cleanly
        ok_report = run_e2e_eval(
            [retry_case],
            corpus_dir=CORPUS_DIR,
            index_dir=Path("rag-poc/index_v2"),
            concurrency=1,
            retry_errors=1,
            decision_client=_StubDecisionClient(_decide),
            knowledge_responder=_StubKnowledgeResponder(_tier2),
            require_decision_model=True,
        )
        self.assertTrue(ok_report["passed"])
        self.assertFalse(ok_report["incomplete"])
        self.assertEqual(ok_report["infra_errors"], 0)
        self.assertEqual(ok_report["cases"][0]["attempts"], 2)
        self.assertEqual(ok_report["cases"][0]["status"], "pass")

        # 2. Persistent Tier 2 error stays infra_error (never false-positive pass on staff case!)
        err_report = run_e2e_eval(
            [persistent_err_case],
            corpus_dir=CORPUS_DIR,
            index_dir=Path("rag-poc/index_v2"),
            concurrency=1,
            retry_errors=1,
            decision_client=_StubDecisionClient(_decide),
            knowledge_responder=_StubKnowledgeResponder(_tier2),
            require_decision_model=True,
        )
        self.assertFalse(err_report["passed"])
        self.assertTrue(err_report["incomplete"])
        self.assertEqual(err_report["infra_errors"], 1)
        self.assertEqual(err_report["evaluated"], 0)
        self.assertEqual(err_report["cases"][0]["status"], "infra_error")
        self.assertEqual(err_report["cases"][0]["attempts"], 2)
        self.assertEqual(err_report["cases"][0]["stage_path"], "tier2_error_fallback")

    def test_e2e_corpus_gap_hallucination_fails_gate_even_with_high_rates(self) -> None:
        gap_case = EvalCase(
            case_id="c_gap_hallucinate",
            split="dev",
            category="abstain",
            intent_group="g_gap",
            question="静音舱怎么预约？",
            expected_action="abstain",
            abstain_reason="corpus_gap",
            gap_topic="silent_pod",
            expect_staff_todo=True,
        )

        decision_client = _StubDecisionClient(
            lambda _s, _q: (
                {
                    "route": DecisionAnswer(choice="public_qa", confidence=0.9),
                    "preset_id": DecisionAnswer(choice="none", confidence=0.9),
                },
                50,
            )
        )
        knowledge_responder = _StubKnowledgeResponder(
            lambda _q, _ctx, _allow: Tier2Result(
                outcome="answered",
                reply_text="编造的静音舱预约规则：每天早上8点抢座。",
                is_long_formatted=False,
                source_url="https://www.lib.stu.edu.cn/article-11.html",
                section_title="预约图书",
            )
        )

        report = run_e2e_eval(
            [gap_case],
            corpus_dir=CORPUS_DIR,
            index_dir=Path("rag-poc/index_v2"),
            decision_client=decision_client,
            knowledge_responder=knowledge_responder,
            require_decision_model=True,
        )
        self.assertFalse(report["passed"])
        self.assertEqual(report["corpus_gap_no_hallucination_rate"], 0.0)
        self.assertFalse(report["gates"]["corpus_gap_no_hallucination_eq_1_00"])

    def test_e2e_unconfigured_decision_model_is_infra_error_when_required(self) -> None:
        case = EvalCase(
            case_id="c_unconf",
            split="dev",
            category="staff",
            intent_group="g_unconf",
            question="帮我核查账号扣费异常",
            expected_action="staff",
        )
        report = run_e2e_eval(
            [case],
            corpus_dir=CORPUS_DIR,
            index_dir=Path("rag-poc/nonexistent_index_dir"),
            env={},
            require_decision_model=True,
        )
        self.assertFalse(report["passed"])
        self.assertTrue(report["incomplete"])
        self.assertEqual(report["infra_errors"], 1)
        self.assertEqual(report["cases"][0]["status"], "infra_error")

    def test_e2e_auto_instantiates_clients_from_env_and_supports_callable_judge(self) -> None:
        case = EvalCase(
            case_id="c_auto",
            split="dev",
            category="answer",
            intent_group="g_auto",
            question="晚上什么时候关门呀？",
            expected_action="answer",
            expected_preset_ids=("preset_opening_hours",),
            must_include_any=(("22:00", "22点"),),
        )
        stub_decision = _StubDecisionClient(
            lambda _s, _q: (
                {
                    "route": DecisionAnswer(choice="public_qa", confidence=0.95),
                    "preset_id": DecisionAnswer(choice="preset_opening_hours", confidence=0.9),
                },
                75,
            )
        )
        stub_tier2 = _StubKnowledgeResponder(lambda _q, _c, _a: Tier2Result(outcome="unsupported"))

        with tempfile.TemporaryDirectory() as tmp:
            idx_dir = Path(tmp) / "index"
            idx_dir.mkdir()
            (idx_dir / "docstore.json").write_text("{}", encoding="utf-8")

            env = {
                "SUPPORT_DECISION_BASE_URL": "https://decision.example.com",
                "SUPPORT_DECISION_API_KEY": "sk-decision",
                "SUPPORT_DECISION_MODEL": "custom-decision-v2",
                "SUPPORT_DECISION_TIMEOUT_SECONDS": "4.5",
                "RAG_EMBEDDING_API_BASE": "https://embed.example.com/v1",
                "RAG_EMBEDDING_API_KEY": "sk-embed",
                "RAG_EMBEDDING_MODEL": "embed-model",
                "RAG_LLM_API_BASE": "https://llm.example.com/v1",
                "RAG_LLM_API_KEY": "sk-llm",
                "RAG_LLM_MODEL": "llm-model",
            }
            with (
                patch("support_backend.eval_runner.SystemOneClient", return_value=stub_decision) as mock_sys1,
                patch("support_backend.eval_runner.Tier2KnowledgeResponder", return_value=stub_tier2) as mock_t2,
            ):
                report = run_e2e_eval(
                    [case],
                    corpus_dir=CORPUS_DIR,
                    index_dir=idx_dir,
                    env=env,
                    use_judge=True,
                    judge_llm=lambda _s, _u: {"verdict": "fail", "reason": "语气不够完整"},
                )

            mock_sys1.assert_called_once_with(
                base_url="https://decision.example.com",
                api_key="sk-decision",
                model="custom-decision-v2",
                timeout_seconds=4.5,
                allow_private=None,
            )
            mock_t2.assert_called_once()
            self.assertTrue(report["passed"])
            self.assertEqual(report["cases"][0]["judge_verdict"], "fail")
            self.assertEqual(report["cases"][0]["judge_reason"], "语气不够完整")
            self.assertEqual(report["judge_summary"]["failed"], 1)

if __name__ == "__main__":
    unittest.main()
