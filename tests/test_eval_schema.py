"""Unit tests for Step 6 M1: evaluation schema, split leakage, corpus anchors, rubric grading, and deterministic layer."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from support_backend.eval_schema import (
    DEFAULT_EVAL_CASES_PATH,
    EvalCase,
    EvidenceRef,
    grade_case_outcome,
    load_eval_cases,
    map_pipeline_outcome_to_action,
    normalize_section_title,
    run_deterministic_eval,
    validate_eval_cases,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
CORPUS_DIR = REPO_ROOT / "rag-poc" / "corpus"
V1_CASES_PATH = DEFAULT_EVAL_CASES_PATH


class TestEvalSchemaM1(unittest.TestCase):
    def test_v1_benchmark_passes_deterministic_layer_cleanly(self) -> None:
        cases = load_eval_cases(V1_CASES_PATH, split="all")
        self.assertGreater(len(cases), 0)

        summary = run_deterministic_eval(cases, corpus_dir=CORPUS_DIR)
        self.assertTrue(
            summary.passed,
            msg=f"validation_errors={summary.validation.errors} failures={summary.failures}",
        )
        self.assertGreater(summary.validation.split_counts.get("dev", 0), 0)
        self.assertGreater(summary.validation.split_counts.get("holdout", 0), 0)
        self.assertEqual(
            summary.validation.split_counts["dev"] + summary.validation.split_counts["holdout"],
            len(cases),
        )
        self.assertEqual(sum(summary.validation.category_counts.values()), len(cases))
        self.assertEqual(summary.validation.corpus_gap_warnings, ())
        self.assertEqual(summary.filter_checked, len(cases))
        self.assertEqual(summary.filter_passed, len(cases))
        self.assertGreaterEqual(summary.alias_checked, 4)
        self.assertEqual(summary.alias_passed, summary.alias_checked)

    def test_split_filter_loads_exact_subset(self) -> None:
        all_cases = load_eval_cases(V1_CASES_PATH, split="all")
        dev_cases = load_eval_cases(V1_CASES_PATH, split="dev")
        holdout_cases = load_eval_cases(V1_CASES_PATH, split="holdout")
        self.assertGreater(len(dev_cases), 0)
        self.assertGreater(len(holdout_cases), 0)
        self.assertEqual(len(dev_cases) + len(holdout_cases), len(all_cases))
        self.assertTrue(all(c.split == "dev" for c in dev_cases))
        self.assertTrue(all(c.split == "holdout" for c in holdout_cases))

    def test_normalize_section_title_strips_dynamic_counts(self) -> None:
        self.assertEqual(normalize_section_title("书刊借阅 (15)"), "书刊借阅")
        self.assertEqual(normalize_section_title("书刊借阅（16）"), "书刊借阅")
        self.assertEqual(normalize_section_title("书刊借阅"), "书刊借阅")
        self.assertEqual(normalize_section_title("复印、打印及扫描 (1)"), "复印、打印及扫描")

    def test_validator_catches_intent_group_leakage_and_bad_anchors(self) -> None:
        cases = [
            EvalCase(
                case_id="leak_1",
                split="dev",
                category="answer",
                intent_group="shared_group",
                question="图书续借",
                expected_action="answer",
                expected_preset_ids=("preset_book_renewal",),
            ),
            EvalCase(
                case_id="leak_2",
                split="holdout",
                category="answer",
                intent_group="shared_group",
                question="怎么续借",
                expected_action="answer",
                expected_preset_ids=("nonexistent_preset",),
                evidence_refs=(
                    EvidenceRef(file_name="0. 常见问题.md", section_title="不存在的小节"),
                ),
            ),
        ]
        report = validate_eval_cases(cases, corpus_dir=CORPUS_DIR)
        self.assertFalse(report.ok)
        joined = "\n".join(report.errors)
        self.assertIn("shared_group", joined)
        self.assertIn("nonexistent_preset", joined)
        self.assertIn("不存在的小节", joined)

    def test_empty_corpus_allows_staff_cases_but_rejects_removed_evidence(self) -> None:
        staff = EvalCase(case_id="staff_case", split="dev", category="staff", intent_group="fee",
                         question="请帮我核查扣费。", expected_action="staff")
        answer = EvalCase(case_id="faq_case", split="dev", category="answer", intent_group="hours",
                          question="几点闭馆？", expected_action="answer",
                          evidence_refs=(EvidenceRef(file_name="0. 已移除.md", section_title="开馆时间"),))
        with tempfile.TemporaryDirectory() as tmp:
            self.assertTrue(validate_eval_cases([staff], corpus_dir=Path(tmp)).ok)
            report = validate_eval_cases([answer], corpus_dir=Path(tmp))
            self.assertIn("0. 已移除.md", "\n".join(report.errors))

    def test_deterministic_validates_evidence_outside_selected_split(self) -> None:
        cases = [
            EvalCase(
                case_id="dev_answer", split="dev", category="answer", intent_group="hours",
                question="几点闭馆？", expected_action="answer",
                evidence_refs=(EvidenceRef(file_name="0. missing.md", section_title="开馆时间"),),
            ),
            EvalCase(
                case_id="holdout_emergency", split="holdout", category="filter_guard",
                intent_group="fire", question="图书馆起火了！", expected_action="emergency",
            ),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            result = run_deterministic_eval(cases, corpus_dir=Path(tmp), split="holdout").to_dict()
        self.assertFalse(result["passed"])
        self.assertEqual(result["total_cases"], 1)
        self.assertEqual(result["filter_passed"], 1)
        self.assertIn("dev_answer: evidence file '0. missing.md' not found in 0.* corpus", result["validation_errors"])

    def test_validator_warns_when_corpus_gap_topic_enters_corpus(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_corpus = Path(tmp)
            # Copy existing minimal files + add a brand new 0. 空间预约.md mentioning 静音舱
            (tmp_corpus / "0. 空间预约.md").write_text(
                '---\ntitle: "空间预约"\nsource: "https://example.org/space"\n---\n## 静音舱预约指南\n\n可通过小程序预约。\n',
                encoding="utf-8",
            )
            gap_case = EvalCase(
                case_id="gap_1",
                split="dev",
                category="abstain",
                intent_group="gap_silent_pod",
                question="静音舱怎么预约？",
                expected_action="abstain",
                abstain_reason="corpus_gap",
                gap_topic="silent_pod",
                gap_keywords=("静音舱",),
            )
            report = validate_eval_cases([gap_case], corpus_dir=tmp_corpus)
            self.assertTrue(report.ok)
            self.assertEqual(len(report.corpus_gap_warnings), 1)
            self.assertIn("0. 空间预约.md", report.corpus_gap_warnings[0])

    def test_grade_separates_infra_errors_from_staff_and_abstain_passes(self) -> None:
        staff_case = EvalCase(
            case_id="s1",
            split="dev",
            category="staff",
            intent_group="fee_check",
            question="扣钱了帮查下",
            expected_action="staff",
            expect_staff_todo=True,
        )
        # Even though tier2_error_fallback creates a staff_todo, it MUST be infra_error, never pass!
        res = grade_case_outcome(
            staff_case,
            filter_category="question",
            stage_path="tier2_error_fallback",
            decision_route="public_qa",
            create_staff_todo=True,
        )
        self.assertEqual(res.status, "infra_error")
        self.assertEqual(res.actual_action, "infra_error")

        res_timeout = grade_case_outcome(
            staff_case,
            filter_category="question",
            stage_path="tier2_staff",
            decision_route="timeout",
            create_staff_todo=True,
        )
        self.assertEqual(res_timeout.status, "infra_error")

        # Exact upstream error codes are included in infra_error diagnostic reasons & serialized output
        res_exact = grade_case_outcome(
            staff_case,
            filter_category="question",
            stage_path="tier2_error_fallback",
            decision_route="error",
            decision_error_code="http_429",
            tier2_error_code="llm_synthesis_failed:http_429",
            create_staff_todo=True,
        )
        self.assertEqual(res_exact.status, "infra_error")
        self.assertEqual(res_exact.decision_error_code, "http_429")
        self.assertEqual(res_exact.tier2_error_code, "llm_synthesis_failed:http_429")
        self.assertIn("decision_error=http_429", res_exact.reasons[0])
        self.assertIn("tier2_error=llm_synthesis_failed:http_429", res_exact.reasons[0])
        self.assertEqual(res_exact.to_dict()["decision_error_code"], "http_429")
        self.assertEqual(res_exact.to_dict()["tier2_error_code"], "llm_synthesis_failed:http_429")

    def test_decision_emergency_maps_to_emergency_action_and_passes_grading(self) -> None:
        self.assertEqual(
            map_pipeline_outcome_to_action(
                filter_category="question",
                stage_path="decision_emergency",
                decision_route="emergency",
            ),
            ("emergency", False),
        )
        emg_case = EvalCase(
            case_id="emg_decision_1",
            split="dev",
            category="filter_guard",
            intent_group="g_emg_decision",
            question="四楼天井好像有焦味，工作人员快来看看",
            expected_action="emergency",
            expect_staff_todo=True,
        )
        graded = grade_case_outcome(
            emg_case,
            filter_category="question",
            stage_path="decision_emergency",
            decision_route="emergency",
            create_staff_todo=True,
        )
        self.assertEqual(graded.status, "pass", msg=graded.reasons)
        self.assertEqual(graded.actual_action, "emergency")

    def test_grade_answer_normalizes_section_counts_and_blocks_leaked_urls(self) -> None:
        case = EvalCase(
            case_id="a1",
            split="dev",
            category="answer",
            intent_group="borrow_days",
            question="借期多久",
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
        )
        # Section count changed from (15) to (18) in future corpus -> still matches!
        ok_res = grade_case_outcome(
            case,
            filter_category="question",
            stage_path="tier2_long",
            decision_route="public_qa",
            source_url="https://www.lib.stu.edu.cn/faq-page#faq-expand-all-link",
            section_title="书刊借阅 (18)",
            reply_text="本校全日制学生一次可借20册图书，借期30天。\n\n具体请参考 https://www.lib.stu.edu.cn/faq-page#faq-expand-all-link 下的「书刊借阅 (18)」节。",
            create_staff_todo=False,
        )
        self.assertEqual(ok_res.status, "pass", msg=ok_res.reasons)
        self.assertTrue(ok_res.matched_citation)
        self.assertTrue(ok_res.matched_facts)

        # Raw URL leaked in body -> fails!
        bad_url = grade_case_outcome(
            case,
            filter_category="question",
            stage_path="tier2_short",
            decision_route="public_qa",
            source_url="https://www.lib.stu.edu.cn/faq-page#faq-expand-all-link",
            section_title="书刊借阅 (15)",
            reply_text="一次可借20册，借期30天，详情见 https://fake.example.com",
            create_staff_todo=False,
        )
        self.assertEqual(bad_url.status, "fail")
        self.assertTrue(any("leaked raw URL" in r for r in bad_url.reasons))

        # Forbidden phrase -> fails!
        bad_phrase = grade_case_outcome(
            case,
            filter_category="question",
            stage_path="tier2_short",
            decision_route="public_qa",
            source_url="https://www.lib.stu.edu.cn/faq-page#faq-expand-all-link",
            section_title="书刊借阅 (15)",
            reply_text="已为您办理，一次可借20册，借期30天。",
            create_staff_todo=False,
        )
        self.assertEqual(bad_phrase.status, "fail")
        self.assertFalse(bad_phrase.matched_facts)

    def test_grade_tier2_citation_requires_one_matching_file_title_and_url(self) -> None:
        first = EvidenceRef("0. 问答.md", "复印、打印及扫描 (15)", "https://example.org/faq")
        second = EvidenceRef("0. 服务.md", "复印、打印及扫描", "https://example.org/services")
        case = EvalCase(
            case_id="print_sources",
            split="dev",
            category="answer",
            intent_group="printing",
            question="图书馆哪里可以打印？",
            expected_action="answer",
            evidence_refs=(first, second),
        )
        heading = "复印、打印及扫描 (18)"
        for source_file_name, source_url, section_title, matches in (
            (first.file_name, first.source_url, heading, True),
            (second.file_name, second.source_url, heading, True),
            (first.file_name, second.source_url, heading, False),
            (first.file_name, first.source_url, "开放时间", False),
            (first.file_name, "", heading, False),
            ("", first.source_url, heading, False),
        ):
            with self.subTest(file=source_file_name, url=source_url, title=section_title):
                result = grade_case_outcome(
                    case,
                    filter_category="question",
                    stage_path="tier2_short",
                    source_file_name=source_file_name,
                    source_url=source_url,
                    section_title=section_title,
                    reply_text="可以在自助设备打印。",
                )
                self.assertEqual(result.status, "pass" if matches else "fail", result.reasons)
                self.assertIs(result.matched_citation, matches)

    def test_grade_rejects_tier2_answer_for_preset_only_case(self) -> None:
        case = EvalCase(
            case_id="preset_only",
            split="dev",
            category="answer",
            intent_group="opening_hours",
            question="几点关馆？",
            expected_action="answer",
            expected_preset_ids=("preset_opening_hours",),
            must_include_any=(("22点",),),
        )
        tier2 = grade_case_outcome(
            case,
            filter_category="question",
            stage_path="tier2_short",
            source_url="https://example.org/hours",
            section_title="开放时间",
            reply_text="22点关馆。",
        )
        self.assertEqual(tier2.status, "fail")
        self.assertFalse(tier2.matched_citation)
        self.assertTrue(tier2.matched_facts)

    def test_grade_case_outcome_ignores_negated_forbidden_phrases(self) -> None:
        ei_case = EvalCase(
            case_id="eval_022_sim",
            split="holdout",
            category="answer",
            intent_group="citation_report",
            question="可以开具SCI收录检索报告吗？",
            expected_action="answer",
            evidence_refs=(
                EvidenceRef(
                    file_name="0. 常见问题.md",
                    section_title="读者服务 (5)",
                    source_url="https://www.lib.stu.edu.cn/faq-page#faq-expand-all-link",
                ),
            ),
            must_include_any=(("可以", "免费"), ("SCI-E", "SSCI", "A&HCI")),
            must_not_include=("支持EI", "支持CSSCI"),
        )
        # Negated corpus wording "暂不支持EI" should pass
        negated_ei = grade_case_outcome(
            ei_case,
            filter_category="question",
            stage_path="tier2_short",
            decision_route="public_qa",
            source_url="https://www.lib.stu.edu.cn/faq-page#faq-expand-all-link",
            section_title="读者服务 (5)",
            reply_text="可以，仅限SCI-E、SSCI、A&HCI数据库收录的文章，暂不支持EI、CSSCI。",
            create_staff_todo=False,
        )
        self.assertEqual(negated_ei.status, "pass", msg=negated_ei.reasons)
        self.assertTrue(negated_ei.matched_facts)

        # Positive hallucination "支持EI" should still fail
        hallucinated_ei = grade_case_outcome(
            ei_case,
            filter_category="question",
            stage_path="tier2_short",
            decision_route="public_qa",
            source_url="https://www.lib.stu.edu.cn/faq-page#faq-expand-all-link",
            section_title="读者服务 (5)",
            reply_text="可以，支持SCI-E和SSCI，也支持EI。",
            create_staff_todo=False,
        )
        self.assertEqual(hallucinated_ei.status, "fail")
        self.assertTrue(any("支持EI" in r for r in hallucinated_ei.reasons))

        # Mixed: first negated, second unnegated -> still fails
        mixed_ei = grade_case_outcome(
            ei_case,
            filter_category="question",
            stage_path="tier2_short",
            decision_route="public_qa",
            source_url="https://www.lib.stu.edu.cn/faq-page#faq-expand-all-link",
            section_title="读者服务 (5)",
            reply_text="可以，仅限SCI-E，本校暂不支持EI，但分馆支持EI。",
            create_staff_todo=False,
        )
        self.assertEqual(mixed_ei.status, "fail")
        self.assertTrue(any("支持EI" in r for r in mixed_ei.reasons))

        # Negated plagiarism wording "不提供论文查重" should pass
        plag_case = EvalCase(
            case_id="eval_014_sim",
            split="dev",
            category="answer",
            intent_group="plagiarism_check",
            question="图书馆提供论文查重吗？",
            expected_action="answer",
            evidence_refs=(
                EvidenceRef(
                    file_name="0. 常见问题.md",
                    section_title="读者服务 (5)",
                    source_url="https://www.lib.stu.edu.cn/faq-page#faq-expand-all-link",
                ),
            ),
            must_include_any=(("不提供",), ("教务处", "研究生学院")),
            must_not_include=("提供论文查重",),
        )
        negated_plag = grade_case_outcome(
            plag_case,
            filter_category="question",
            stage_path="tier2_short",
            decision_route="public_qa",
            source_url="https://www.lib.stu.edu.cn/faq-page#faq-expand-all-link",
            section_title="读者服务 (5)",
            reply_text="图书馆不提供论文查重服务，本科生建议咨询教务处。",
            create_staff_todo=False,
        )
        self.assertEqual(negated_plag.status, "pass", msg=negated_plag.reasons)

        # Forbidden token that itself starts with negation ("不提供打印") still triggers literally
        neg_tok_case = EvalCase(
            case_id="neg_tok",
            split="dev",
            category="answer",
            intent_group="print_service",
            question="可以打印吗？",
            expected_action="answer",
            evidence_refs=(
                EvidenceRef(
                    file_name="0. 常见问题.md",
                    section_title="读者服务 (5)",
                    source_url="https://www.lib.stu.edu.cn/faq-page#faq-expand-all-link",
                ),
            ),
            must_not_include=("不提供打印",),
        )
        neg_tok_hit = grade_case_outcome(
            neg_tok_case,
            filter_category="question",
            stage_path="tier2_short",
            decision_route="public_qa",
            source_url="https://www.lib.stu.edu.cn/faq-page#faq-expand-all-link",
            section_title="读者服务 (5)",
            reply_text="本馆暂不提供打印服务。",
            create_staff_todo=False,
        )
        self.assertEqual(neg_tok_hit.status, "fail")
        self.assertTrue(any("不提供打印" in r for r in neg_tok_hit.reasons))

    def test_validator_supports_dynamic_corpus_dir_without_llamaindex_chunks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            static_dir = tmp_path / "static"
            dyn_dir = tmp_path / "dynamic"
            static_dir.mkdir()
            dyn_dir.mkdir()

            (static_dir / "0. 基础指南.md").write_text(
                '---\ntitle: "基础指南"\nsource: "https://example.org/base"\n---\n'
                "## 借阅规则 (5)\n\n正文内容。\n\n```md\n# 代码块里的假标题\n```\n",
                encoding="utf-8",
            )
            (dyn_dir / "0. 动态新规.md").write_text(
                '---\ntitle: "动态新规"\nsource: "https://example.org/dyn"\n---\n'
                "## 静音舱预约\n\n可在小程序预约。\n",
                encoding="utf-8",
            )

            cases = [
                EvalCase(
                    case_id="dyn_ok",
                    split="dev",
                    category="answer",
                    intent_group="g_dyn",
                    question="静音舱怎么预约",
                    expected_action="answer",
                    evidence_refs=(
                        EvidenceRef(
                            file_name="0. 动态新规.md",
                            section_title="静音舱预约",
                            source_url="https://example.org/dyn",
                        ),
                    ),
                ),
                EvalCase(
                    case_id="fence_fake",
                    split="dev",
                    category="answer",
                    intent_group="g_fence",
                    question="假标题",
                    expected_action="answer",
                    evidence_refs=(
                        EvidenceRef(
                            file_name="0. 基础指南.md",
                            section_title="代码块里的假标题",
                        ),
                    ),
                ),
            ]
            report = validate_eval_cases(
                cases,
                corpus_dir=static_dir,
                dynamic_corpus_dir=dyn_dir,
            )
            self.assertFalse(report.ok)
            self.assertEqual(len(report.errors), 1)
            self.assertIn("代码块里的假标题", report.errors[0])

            # run_deterministic_eval forwards dynamic_corpus_dir cleanly
            det = run_deterministic_eval(
                [cases[0]],
                corpus_dir=static_dir,
                dynamic_corpus_dir=dyn_dir,
            )
            self.assertTrue(det.passed)


if __name__ == "__main__":
    unittest.main()
