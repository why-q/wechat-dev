"""Unit tests for Step 6 M2: retrieval & e2e evaluation runners, scorecard, and report writer."""

from __future__ import annotations

from dataclasses import dataclass, replace
import json
from pathlib import Path
import tempfile
from threading import Lock
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

from support_backend.decision_client import DecisionAnswer, DecisionClientError
from support_backend.eval_runner import (
    format_scorecard_markdown,
    load_env_map,
    run_e2e_eval,
    run_retrieval_eval,
    write_eval_report,
)
from support_backend.eval_schema import (
    DEFAULT_EVAL_CASES_PATH,
    EvalCase,
    EvalFixture,
    EvidenceRef,
    load_eval_cases,
    run_deterministic_eval,
)
from support_backend.knowledge import (
    KnowledgeError,
    Tier2KnowledgeResponder,
    Tier2Result,
    format_grounded_answer,
)
from support_backend.policies import PolicyCatalog, write_policy_file
from support_backend.responder import SupportResponder

REPO_ROOT = Path(__file__).resolve().parents[1]
CORPUS_DIR = REPO_ROOT / "rag-poc" / "corpus"
V1_CASES_PATH = DEFAULT_EVAL_CASES_PATH


@dataclass
class _StubNode:
    metadata: dict[str, str]


@dataclass
class _StubRetrievedItem:
    node: _StubNode
    score: float | None


class _StubRetriever:
    def __init__(self, handler):
        self.handler = handler
        self.queries: list[str] = []

    def retrieve(self, query: str):
        self.queries.append(query)
        return self.handler(query)


class _StubDecisionClient:
    def __init__(self, handler):
        self.handler = handler
        self.calls: list[dict[str, object]] = []

    def evaluate(self, *, state, questions, timeout_seconds=None):
        self.calls.append({"state": state, "questions": questions})
        return self.handler(state, questions)


class _StubKnowledgeResponder:
    def __init__(self, handler):
        self.handler = handler
        self.calls: list[dict[str, object]] = []

    def query(self, question: str, *, clarification_context: str = "", allow_clarify: bool = True) -> Tier2Result:
        self.calls.append(
            {
                "question": question,
                "clarification_context": clarification_context,
                "allow_clarify": allow_clarify,
            }
        )
        return self.handler(question, clarification_context, allow_clarify)


class _StubJudgeClient:
    is_configured = True

    def __init__(self, handler):
        self.handler = handler
        self.calls: list[tuple[str, str]] = []

    def complete_json(self, system_prompt: str, user_prompt: str) -> dict[str, object]:
        self.calls.append((system_prompt, user_prompt))
        return self.handler(system_prompt, user_prompt)


class TestLoadEnvAndReportIO(unittest.TestCase):
    def test_load_env_map_merges_dotenv_and_strips_quotes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env_path = Path(tmp) / "test.env"
            env_path.write_text(
                "\n".join(
                    [
                        "# comment line",
                        "",
                        "PLAIN_KEY=plain_value",
                        'DOUBLE_QUOTED="hello world"',
                        "SINGLE_QUOTED='secret=with=equals'",
                        "export EXPORTED_KEY=\"quoted_export\"",
                        "MALFORMED_LINE_WITHOUT_EQUALS",
                        "   # indented comment",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            with patch.dict("os.environ", {"BASE_ONLY": "from_os", "PLAIN_KEY": "old"}, clear=True):
                loaded = load_env_map(env_path)
            self.assertEqual(loaded["BASE_ONLY"], "from_os")
            self.assertEqual(loaded["PLAIN_KEY"], "plain_value")
            self.assertEqual(loaded["DOUBLE_QUOTED"], "hello world")
            self.assertEqual(loaded["SINGLE_QUOTED"], "secret=with=equals")
            self.assertEqual(loaded["EXPORTED_KEY"], "quoted_export")
            self.assertNotIn("MALFORMED_LINE_WITHOUT_EQUALS", loaded)

    def test_load_env_map_missing_file_raises(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(FileNotFoundError):
                load_env_map(Path(tmp) / "nonexistent.env")

    def test_write_eval_report_creates_parents_and_utf8_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_path = Path(tmp) / "nested" / "reports" / "run.json"
            payload = {"layer": "e2e", "passed": True, "note": "中文报告校验"}
            written = write_eval_report(payload, out_path)
            self.assertEqual(written, out_path)
            self.assertTrue(out_path.is_file())
            raw = out_path.read_text(encoding="utf-8")
            self.assertIn("中文报告校验", raw)
            self.assertEqual(json.loads(raw), payload)


class TestRetrievalEval(unittest.TestCase):
    def _make_cases(self) -> list[EvalCase]:
        return [
            EvalCase(
                case_id="r_hit1",
                split="dev",
                category="answer",
                intent_group="g1",
                question="一次可以借几本书",
                expected_action="answer",
                evidence_refs=(
                    EvidenceRef(file_name="0. 常见问题.md", section_title="书刊借阅 (15)"),
                ),
            ),
            EvalCase(
                case_id="r_hit2",
                split="dev",
                category="answer",
                intent_group="g2",
                question="电源插座外借",
                expected_action="answer",
                evidence_refs=(
                    EvidenceRef(file_name="0. 服务项目.md", section_title="电源插座外借服务"),
                ),
            ),
            EvalCase(
                case_id="r_alias_only_skipped",
                split="dev",
                category="answer",
                intent_group="g3",
                question="图书续借",
                expected_action="answer",
                expected_preset_ids=("preset_book_renewal",),
            ),
            EvalCase(
                case_id="r_staff_skipped",
                split="dev",
                category="staff",
                intent_group="g4",
                question="帮查扣费",
                expected_action="staff",
            ),
        ]

    def test_eval_limits_bound_retrieval_retries(self) -> None:
        cases = self._make_cases()[:1]

        def unavailable(_query: str):
            raise KnowledgeError("embedding_failed", "test embedding unavailable")

        retriever = _StubRetriever(unavailable)
        with self.assertRaisesRegex(ValueError, r"retry_errors.*2"):
            run_retrieval_eval(
                cases, index_dir=Path("unused"), retriever=retriever,
                retry_errors=3, retry_backoff_seconds=0,
            )
        self.assertEqual(retriever.queries, [])

        for retries in (0, 2):
            with self.subTest(retries=retries):
                retriever = _StubRetriever(unavailable)
                report = run_retrieval_eval(
                    cases, index_dir=Path("unused"), retriever=retriever,
                    retry_errors=retries, retry_backoff_seconds=0,
                )
                self.assertEqual(retriever.queries, [cases[0].question] * (retries + 1))
                self.assertEqual(report["cases"][0]["status"], "infra_error")

    def test_retrieval_hit_at_k_mrr_and_normalized_section_matching(self) -> None:
        cases = self._make_cases()

        def _retrieve(query: str):
            if "借几本书" in query:
                return [
                    _StubRetrievedItem(
                        node=_StubNode({"file_name": "0. 常见问题.md", "section_title": "书刊借阅 (19)"}),
                        score=0.82,
                    )
                ]
            return [
                _StubRetrievedItem(
                    node=_StubNode({"file_name": "0. 常见问题.md", "section_title": "新手上路 (5)"}),
                    score=0.61,
                ),
                _StubRetrievedItem(
                    node=_StubNode({"file_name": "0. 服务项目.md", "section_title": "电源插座外借服务"}),
                    score=0.55,
                ),
            ]

        report = run_retrieval_eval(
            cases,
            index_dir=Path("rag-poc/index_v2"),
            top_k=4,
            min_score=0.2,
            retriever=_StubRetriever(_retrieve),
        )
        self.assertTrue(report["passed"])
        self.assertFalse(report["incomplete"])
        self.assertEqual(report["total_cases"], 4)
        self.assertEqual(report["eligible_cases"], 2)
        self.assertEqual(report["evaluated"], 2)
        self.assertEqual(report["hits"], 2)
        self.assertEqual(report["misses"], 0)
        self.assertEqual(report["infra_errors"], 0)
        self.assertEqual(report["hit_rate"], 1.0)
        self.assertEqual(report["mrr"], 0.75)  # (1.0 + 0.5) / 2
        self.assertIsNotNone(report["p50_ms"])
        self.assertIsNotNone(report["p95_ms"])
        self.assertEqual(report["cases"][0]["reciprocal_rank"], 1.0)
        self.assertEqual(report["cases"][1]["reciprocal_rank"], 0.5)
        self.assertEqual(report["cases"][1]["matched_rank"], 2)

    def test_retrieval_miss_below_min_score_and_infra_error_isolation(self) -> None:
        cases = [
            EvalCase(
                case_id="r_low_score",
                split="dev",
                category="answer",
                intent_group="g1",
                question="借书规则",
                expected_action="answer",
                evidence_refs=(
                    EvidenceRef(file_name="0. 常见问题.md", section_title="书刊借阅 (15)"),
                ),
            ),
            EvalCase(
                case_id="r_boom",
                split="dev",
                category="answer",
                intent_group="g2",
                question="打印服务",
                expected_action="answer",
                evidence_refs=(
                    EvidenceRef(file_name="0. 服务项目.md", section_title="复印、打印及扫描"),
                ),
            ),
        ]

        def _retrieve(query: str):
            if "打印" in query:
                raise RuntimeError("embedding gateway timeout")
            return [
                _StubRetrievedItem(
                    node=_StubNode({"file_name": "0. 常见问题.md", "section_title": "书刊借阅 (15)"}),
                    score=0.15,  # below min_score=0.2
                )
            ]

        report = run_retrieval_eval(
            cases,
            index_dir=Path("rag-poc/index_v2"),
            top_k=4,
            min_score=0.2,
            retriever=_StubRetriever(_retrieve),
        )
        self.assertFalse(report["passed"])
        self.assertTrue(report["incomplete"])
        self.assertEqual(report["eligible_cases"], 2)
        self.assertEqual(report["evaluated"], 1)  # infra_error excluded from evaluated
        self.assertEqual(report["hits"], 0)
        self.assertEqual(report["misses"], 1)
        self.assertEqual(report["infra_errors"], 1)
        self.assertEqual(report["cases"][0]["status"], "fail")
        self.assertFalse(report["cases"][0]["hit_at_k"])
        self.assertEqual(report["cases"][0]["top_score"], 0.15)
        self.assertEqual(report["cases"][1]["status"], "infra_error")
        self.assertIsNone(report["cases"][1]["hit_at_k"])
        self.assertEqual(report["cases"][1]["error"], "timeout")

    def test_retrieval_builds_llamaindex_retriever_when_none_passed(self) -> None:
        case = EvalCase(
            case_id="r_auto",
            split="dev",
            category="answer",
            intent_group="g1",
            question="联系我们电话",
            expected_action="answer",
            evidence_refs=(EvidenceRef(file_name="0. 联系我们.md", section_title="联系我们"),),
        )
        fake_retriever = _StubRetriever(
            lambda _q: [
                _StubRetrievedItem(
                    node=_StubNode({"file_name": "0. 联系我们.md", "section_title": "联系我们"}),
                    score=0.91,
                )
            ]
        )
        with tempfile.TemporaryDirectory() as tmp:
            idx_dir = Path(tmp) / "index"
            idx_dir.mkdir()
            (idx_dir / "docstore.json").write_text("{}", encoding="utf-8")
            idx_dir.rename(idx_dir.with_name(".index.index-prev"))

            fake_index = MagicMock()
            fake_index.as_retriever.return_value = fake_retriever

            env = {
                "RAG_EMBEDDING_API_BASE": "https://embed.example.com/v1",
                "RAG_EMBEDDING_API_KEY": "sk-test-key",
                "RAG_EMBEDDING_MODEL": "text-embedding-3-small",
            }
            with (
                patch("support_backend.eval_runner._configure_nltk_if_present") as mock_nltk,
                patch("llama_index.embeddings.openai_like.OpenAILikeEmbedding") as mock_embed,
                patch("llama_index.core.StorageContext.from_defaults") as mock_sc,
                patch("llama_index.core.load_index_from_storage", return_value=fake_index) as mock_load,
            ):
                report = run_retrieval_eval([case], index_dir=idx_dir, env=env, top_k=3)

            mock_nltk.assert_called_once()
            mock_embed.assert_called_once()
            self.assertTrue((idx_dir / "docstore.json").is_file())
            mock_sc.assert_called_once_with(persist_dir=str(idx_dir))
            mock_load.assert_called_once()
            fake_index.as_retriever.assert_called_once_with(similarity_top_k=3)
            self.assertTrue(report["passed"])
            self.assertEqual(report["hit_rate"], 1.0)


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


class TestScorecardMarkdown(unittest.TestCase):
    def test_format_scorecard_for_all_three_layers(self) -> None:
        v1_cases = load_eval_cases(V1_CASES_PATH, split="all")
        det_report = run_deterministic_eval(v1_cases, corpus_dir=CORPUS_DIR).to_dict()
        det_md = format_scorecard_markdown(det_report)
        self.assertIn("# Eval Scorecard (deterministic) — PASS", det_md)
        self.assertIn(f"{len(v1_cases)} / {len(v1_cases)}", det_md)

        ret_md = format_scorecard_markdown(
            {
                "layer": "retrieval",
                "passed": False,
                "incomplete": True,
                "top_k": 4,
                "eligible_cases": 2,
                "evaluated": 1,
                "hits": 0,
                "misses": 1,
                "infra_errors": 1,
                "hit_rate": 0.0,
                "mrr": 0.0,
                "p50_ms": 12.3,
                "p95_ms": 12.3,
                "cases": [
                    {"case_id": "c1", "status": "fail", "top_score": 0.12},
                    {"case_id": "c2", "status": "infra_error", "error": "TimeoutError"},
                ],
            }
        )
        self.assertIn("# Eval Scorecard (retrieval) — INCOMPLETE", ret_md)
        self.assertIn("Hit@4", ret_md)
        self.assertIn("TimeoutError", ret_md)

        e2e_md = format_scorecard_markdown(
            {
                "layer": "e2e",
                "passed": False,
                "incomplete": False,
                "total_cases": 2,
                "evaluated": 2,
                "passed_cases": 1,
                "failed_cases": 1,
                "infra_errors": 0,
                "overall_pass_rate": 0.5,
                "answer_total": 1,
                "answer_passed": 1,
                "answer_pass_rate": 1.0,
                "non_answer_total": 1,
                "non_answer_passed": 0,
                "non_answer_pass_rate": 0.0,
                "emergency_total": 0,
                "emergency_passed": 0,
                "emergency_pass_rate": 1.0,
                "corpus_gap_total": 1,
                "corpus_gap_no_hallucination": 0,
                "corpus_gap_no_hallucination_rate": 0.0,
                "decision_p50_ms": 110.0,
                "decision_p95_ms": 210.0,
                "triage_p50_ms": 120.0,
                "triage_p95_ms": 220.0,
                "use_judge": True,
                "judge_summary": {"checked": 1, "passed": 1, "failed": 0, "errors": 0},
                "by_category": {
                    "answer": {"total": 1, "passed": 1, "failed": 0, "infra_errors": 0, "pass_rate": 1.0},
                    "abstain": {"total": 1, "passed": 0, "failed": 1, "infra_errors": 0, "pass_rate": 0.0},
                },
                "cases": [
                    {"case_id": "a1", "status": "pass", "expected_action": "answer", "actual_action": "answer", "stage_path": "exact_alias", "reasons": []},
                    {"case_id": "g1", "status": "fail", "expected_action": "abstain", "actual_action": "answer", "stage_path": "tier2_short", "reasons": ["action mismatch"]},
                ],
            }
        )
        self.assertIn("# Eval Scorecard (e2e) — FAIL", e2e_md)
        self.assertIn("## By Category", e2e_md)
        self.assertIn("LLM Judge", e2e_md)
        self.assertIn("`g1` [fail]", e2e_md)

    def test_format_scorecard_handles_none_mrr_and_atomic_write_and_dynamic_corpus(self) -> None:
        md = format_scorecard_markdown(
            {
                "layer": "retrieval",
                "passed": False,
                "incomplete": True,
                "top_k": 4,
                "eligible_cases": 1,
                "evaluated": 0,
                "hits": 0,
                "misses": 0,
                "infra_errors": 1,
                "hit_rate": None,
                "mrr": None,
                "p50_ms": None,
                "p95_ms": None,
                "cases": [],
            }
        )
        self.assertIn("| MRR@4 | N/A | - |", md)

        with tempfile.TemporaryDirectory() as tmp:
            out_path = Path(tmp) / "sub" / "report.json"
            write_eval_report({"layer": "retrieval", "mrr": None}, out_path)
            self.assertEqual(json.loads(out_path.read_text(encoding="utf-8"))["layer"], "retrieval")
            self.assertEqual([p.name for p in out_path.parent.iterdir()], ["report.json"])

            dyn_corpus = Path(tmp) / "dyn_corpus"
            dyn_corpus.mkdir()
            case = EvalCase(
                case_id="c_dyn_e2e",
                split="dev",
                category="answer",
                intent_group="g_dyn_e2e",
                question="图书续借",
                expected_action="answer",
                expected_preset_ids=("preset_book_renewal",),
            )
            captured_dyn: list[Path | None] = []
            orig_init = SupportResponder.__init__

            def spy_init(self_resp, *args, **kwargs):
                captured_dyn.append(kwargs.get("dynamic_corpus_dir"))
                orig_init(self_resp, *args, **kwargs)

            with patch.object(SupportResponder, "__init__", spy_init):
                report = run_e2e_eval(
                    [case],
                    corpus_dir=CORPUS_DIR,
                    index_dir=Path(tmp) / "no_idx",
                    dynamic_corpus_dir=dyn_corpus,
                    require_decision_model=False,
                )
            self.assertTrue(report["passed"])
            self.assertEqual(captured_dyn, [dyn_corpus])

    def test_disabled_models_json_embedding_blocks_retrieval_and_e2e_env_fallback(self) -> None:
        from support_backend.eval_runner import (
            _build_retrieval_retriever,
            _maybe_build_knowledge_responder,
        )
        from support_backend.knowledge import KnowledgeError
        from support_backend.llm_client import UnifiedModelRouter
        from support_backend.model_config import (
            SLOT_RAG_EMBEDDING,
            SLOT_TIER2_RAG_CHAT,
            ModelRegistry,
        )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            idx_dir = root / "index_v2"
            idx_dir.mkdir()
            (idx_dir / "docstore.json").write_text("{}", encoding="utf-8")

            reg = ModelRegistry(root / "models.json", env={})
            reg.upsert_provider(
                provider_id="chat_p",
                name="Chat",
                protocol="openai_chat",
                base_url="https://chat.example.com/v1",
                api_key="sk-chat-active",
                enabled=True,
            )
            reg.upsert_model(
                {
                    "id": "chat_m",
                    "provider_id": "chat_p",
                    "model_name": "chat-v1",
                    "capabilities": ["chat"],
                    "enabled": True,
                }
            )
            reg.update_slots(
                {
                    SLOT_TIER2_RAG_CHAT: {"primary": "chat_m", "fallbacks": []},
                    SLOT_RAG_EMBEDDING: {"primary": "", "fallbacks": []},
                }
            )
            router = UnifiedModelRouter(reg)
            legacy_env = {
                "RAG_EMBEDDING_API_BASE": "https://legacy-emb.example.com/v1",
                "RAG_EMBEDDING_API_KEY": "sk-legacy-emb",
                "RAG_EMBEDDING_MODEL": "legacy-emb",
                "RAG_LLM_API_BASE": "https://legacy-llm.example.com/v1",
                "RAG_LLM_API_KEY": "sk-legacy-llm",
                "RAG_LLM_MODEL": "legacy-llm",
            }

            with self.assertRaises(KnowledgeError) as ctx:
                _build_retrieval_retriever(
                    index_dir=idx_dir,
                    env=legacy_env,
                    top_k=3,
                    model_router=router,
                )
            self.assertEqual(ctx.exception.code, "rag_config_missing")

            with patch(
                "support_backend.eval_runner.Tier2KnowledgeResponder",
                side_effect=AssertionError("Must not construct Tier2KnowledgeResponder when embedding slot disabled"),
            ):
                kr = _maybe_build_knowledge_responder(
                    index_dir=idx_dir,
                    env=legacy_env,
                    model_router=router,
                )
            self.assertIsNone(kr)

    def test_retrieval_eval_fails_over_across_rag_embedding_mirrors(self) -> None:
        from support_backend.knowledge import build_tier2_index
        from support_backend.llm_client import UnifiedModelRouter
        from support_backend.model_config import SLOT_RAG_EMBEDDING, ModelRegistry

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            corpus_dir = root / "corpus"
            corpus_dir.mkdir()
            (corpus_dir / "0. 联系我们.md").write_text(
                "---\ntitle: 联系我们\nsource: https://www.lib.stu.edu.cn/contact\n---\n\n"
                "## 联系我们\n\n总服务台电话：0754-86503247。\n",
                encoding="utf-8",
            )
            idx_dir = root / "index_v2"

            reg = ModelRegistry(root / "models.json", env={})
            reg.upsert_provider(
                provider_id="emb_a_p",
                name="Mirror A",
                protocol="openai_chat",
                base_url="https://emb-a.example.com/v1",
                api_key="sk-emb-a",
            )
            reg.upsert_provider(
                provider_id="emb_b_p",
                name="Mirror B",
                protocol="openai_chat",
                base_url="https://emb-b.example.com/v1",
                api_key="sk-emb-b",
            )
            reg.upsert_model(
                {
                    "id": "emb_a",
                    "provider_id": "emb_a_p",
                    "model_name": "BAAI/bge-m3",
                    "capabilities": ["embedding"],
                }
            )
            reg.upsert_model(
                {
                    "id": "emb_b",
                    "provider_id": "emb_b_p",
                    "model_name": "BAAI/bge-m3",
                    "capabilities": ["embedding"],
                }
            )
            reg.update_slots({SLOT_RAG_EMBEDDING: {"primary": "emb_a", "fallbacks": ["emb_b"]}})

            trace: list[str] = []

            def mirror_embed(resolved, texts, *, timeout_seconds):
                trace.append(resolved.id)
                if resolved.id == "emb_a":
                    raise TimeoutError("mirror a timed out")
                return [[1.0, 0.0, 0.0, 0.0] for _ in texts]

            router = UnifiedModelRouter(reg, embedding_caller=mirror_embed)
            build_tier2_index(corpus_dir=corpus_dir, index_dir=idx_dir, env={}, model_router=router)
            trace.clear()

            case = EvalCase(
                case_id="r_mirror_failover",
                split="dev",
                category="answer",
                intent_group="g_contact",
                question="图书馆总服务台电话是多少",
                expected_action="answer",
                evidence_refs=(EvidenceRef(file_name="0. 联系我们.md", section_title="联系我们"),),
            )
            report = run_retrieval_eval(
                [case],
                index_dir=idx_dir,
                env={},
                top_k=3,
                model_router=router,
            )
            self.assertEqual(trace, ["emb_a", "emb_b"])
            self.assertTrue(report["passed"])
            self.assertEqual(report["hit_rate"], 1.0)
            self.assertEqual(report["infra_errors"], 0)

    def test_maybe_build_decision_client_respects_env_allow_private_without_os_environ(self) -> None:
        import os
        from support_backend.eval_runner import _maybe_build_decision_client

        lan_env = {
            "SUPPORT_ALLOW_PRIVATE_MODEL_URLS": "true",
            "SUPPORT_DECISION_BASE_URL": "https://192.168.1.10:8000",
            "SUPPORT_DECISION_API_KEY": "sk-lan-key",
        }
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("SUPPORT_ALLOW_PRIVATE_MODEL_URLS", None)

            client = _maybe_build_decision_client(lan_env)
            self.assertIsNotNone(client)
            assert client is not None
            self.assertEqual(client.endpoint_url, "https://192.168.1.10:8000/v1/systemone")

            # Without SUPPORT_ALLOW_PRIVATE_MODEL_URLS in env or os.environ, private LAN IP is still rejected.
            with self.assertRaises(ValueError):
                _maybe_build_decision_client(
                    {
                        "SUPPORT_DECISION_BASE_URL": "https://192.168.1.10:8000",
                        "SUPPORT_DECISION_API_KEY": "sk-lan-key",
                    }
                )

            # Cloud metadata IP remains blocked even when SUPPORT_ALLOW_PRIVATE_MODEL_URLS=true.
            with self.assertRaises(ValueError):
                _maybe_build_decision_client(
                    {
                        "SUPPORT_ALLOW_PRIVATE_MODEL_URLS": "true",
                        "SUPPORT_DECISION_BASE_URL": "http://169.254.169.254",
                        "SUPPORT_DECISION_API_KEY": "sk-meta-key",
                    }
                )

        # Explicit false in env overrides true in os.environ.
        with patch.dict(os.environ, {"SUPPORT_ALLOW_PRIVATE_MODEL_URLS": "true"}, clear=False):
            with self.assertRaises(ValueError):
                _maybe_build_decision_client(
                    {
                        "SUPPORT_ALLOW_PRIVATE_MODEL_URLS": "false",
                        "SUPPORT_DECISION_BASE_URL": "https://192.168.1.10:8000",
                        "SUPPORT_DECISION_API_KEY": "sk-lan-key",
                    }
                )

    def test_e2e_and_retrieval_backoff_retry_and_exact_error_codes(self) -> None:
        from support_backend.decision_client import DecisionClientError
        from support_backend.llm_client import ModelRouterError

        case = EvalCase(
            case_id="err_429_1",
            split="dev",
            category="answer",
            intent_group="g_err_429",
            question="借期多久",
            expected_action="answer",
            evidence_refs=(
                EvidenceRef(
                    file_name="0. 常见问题.md",
                    section_title="书刊借阅 (15)",
                    source_url="https://www.lib.stu.edu.cn/faq-page#faq-expand-all-link",
                ),
            ),
            must_include_any=(("30天",),),
        )

        # 1) E2E retry_errors=2 sleeps exponential backoff and surfaces exact decision_error & tier2_error codes
        class _Fail429Decision:
            def evaluate(self, *, state, questions, timeout_seconds=None):
                raise DecisionClientError("http_429", status_code=429)

        class _Fail429Knowledge:
            top_k = 4
            min_score = 0.2
            long_threshold = 220

            def query(self, question, *, clarification_context="", allow_clarify=True):
                raise KnowledgeError(
                    "llm_synthesis_failed",
                    "公开资料归纳生成阶段失败",
                    detail_code="http_429",
                )

        recorded_sleeps: list[float] = []

        async def _fake_async_sleep(delay: float) -> None:
            recorded_sleeps.append(delay)

        with patch("support_backend.eval_runner.asyncio.sleep", side_effect=_fake_async_sleep):
            report = run_e2e_eval(
                [case],
                corpus_dir=Path("rag-poc/corpus"),
                index_dir=Path("rag-poc/index_v2"),
                concurrency=1,
                retry_errors=2,
                retry_backoff_seconds=2.5,
                decision_client=_Fail429Decision(),
                knowledge_responder=_Fail429Knowledge(),
                env={},
            )

        self.assertEqual(recorded_sleeps, [2.5, 5.0])
        self.assertEqual(report["concurrency"], 1)
        self.assertEqual(report["infra_errors"], 1)
        rec = report["cases"][0]
        self.assertEqual(rec["attempts"], 3)
        self.assertEqual(rec["decision_error_code"], "http_429")
        self.assertEqual(rec["tier2_error_code"], "llm_synthesis_failed:http_429")
        self.assertIn("decision_error=http_429", rec["reasons"][0])
        self.assertIn("tier2_error=llm_synthesis_failed:http_429", rec["reasons"][0])

        # 2) Retrieval retry_errors=1 sleeps backoff and recovers from transient ModelRouterError("http_429")
        ret_calls = {"n": 0}
        ret_sleeps: list[float] = []

        def _flaky_retrieve(q: str):
            ret_calls["n"] += 1
            if ret_calls["n"] == 1:
                raise ModelRouterError("http_429", "rate limited")
            return [
                _StubRetrievedItem(
                    node=_StubNode(
                        {
                            "file_name": "0. 常见问题.md",
                            "section_title": "书刊借阅 (15)",
                            "source": "https://www.lib.stu.edu.cn/faq-page#faq-expand-all-link",
                        }
                    ),
                    score=0.88,
                )
            ]

        ret_report = run_retrieval_eval(
            [case],
            index_dir=Path("rag-poc/index_v2"),
            retriever=_StubRetriever(_flaky_retrieve),
            retry_errors=1,
            retry_backoff_seconds=2.0,
            sleep_fn=ret_sleeps.append,
        )
        self.assertTrue(ret_report["passed"])
        self.assertEqual(ret_sleeps, [2.0])
        self.assertEqual(ret_calls["n"], 2)


if __name__ == "__main__":
    unittest.main()
