"""Unit tests for Step 6 M4a Evaluation Workbench frontend renderer."""

from __future__ import annotations

from html.parser import HTMLParser
from pathlib import Path
import re
import unittest

from support_backend.dashboard_eval import (
    EVAL_EXTRA_CSS,
    render_eval_workbench,
)
from support_backend.eval_schema import (
    EvalCase,
    EvalFixture,
    EvidenceRef,
    load_eval_cases,
)

_INLINE_HANDLER_RE = re.compile(r"\son[a-z]+\s*=", re.IGNORECASE)
_REPO_ROOT = Path(__file__).resolve().parents[1]


class _SecurityAuditParser(HTMLParser):
    """Parse rendered HTML to detect real inline event handlers, script tags, or unsafe hrefs."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.inline_handlers: list[tuple[str, str]] = []
        self.script_count: int = 0
        self.unsafe_hrefs: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() == "script":
            self.script_count += 1
        for name, val in attrs:
            low = name.lower()
            if low.startswith("on"):
                self.inline_handlers.append((tag, name))
            if low == "href" and val and val.strip().lower().startswith("javascript:"):
                self.unsafe_hrefs.append(val)


def _audit_html(doc: str) -> _SecurityAuditParser:
    parser = _SecurityAuditParser()
    parser.feed(doc)
    parser.close()
    return parser


def _sample_cases() -> list[EvalCase]:
    return [
        EvalCase(
            case_id="eval_001",
            split="dev",
            category="answer",
            intent_group="renewal_alias",
            question="图书续借",
            expected_action="answer",
            expect_exact_alias=True,
            expected_preset_ids=("preset_book_renewal",),
            must_include_any=(("15天", "15 天"), ("续借一次",)),
            must_not_include=("已为您办理",),
        ),
        EvalCase(
            case_id="eval_043",
            split="dev",
            category="abstain",
            intent_group="gap_silent_pod",
            question="静音舱怎么预约？",
            expected_action="abstain",
            abstain_reason="corpus_gap",
            gap_topic="silent_pod",
            gap_keywords=("静音舱", "静音仓"),
            expect_staff_todo=True,
        ),
        EvalCase(
            case_id="eval_056",
            split="holdout",
            category="filter_guard",
            intent_group="unsupported_menu_view",
            question="",
            msg_type="event",
            event="VIEW",
            expected_action="ignore",
            expected_filter_category="unsupported",
        ),
        EvalCase(
            case_id="eval_custom_099",
            split="holdout",
            category="case_continuity",
            intent_group="custom_followup",
            question="我换了校区还是不行",
            expected_action="case_followup",
            fixture=EvalFixture(
                kind="active_staff_case",
                case_status="replied",
                case_summary="静音舱预约异常",
                recent_messages=(
                    {"role": "reader", "content": "静音舱预约不了"},
                    {"role": "staff", "content": "请切换馆区重试"},
                ),
            ),
        ),
    ]


def _sample_e2e_report(*, infra_errors: int = 0) -> dict[str, object]:
    rows = [
        {
            "case_id": "eval_001",
            "split": "dev",
            "category": "answer",
            "status": "pass",
            "question": "图书续借",
            "expected_action": "answer",
            "actual_action": "answer",
            "stage_path": "exact_alias",
            "decision_route": "skipped",
            "decision_confidence": 1.0,
            "decision_duration_ms": 2,
            "preset_id": "preset_book_renewal",
            "reply_text": "可在读者中心续借一次，期限 15 天。",
            "create_staff_todo": False,
            "matched_citation": True,
            "matched_facts": True,
            "total_ms": 18,
            "reasons": [],
        },
        {
            "case_id": "eval_024",
            "split": "holdout",
            "category": "answer",
            "status": "fail",
            "question": "两个校区电话分别是多少？",
            "expected_action": "answer",
            "actual_action": "answer",
            "stage_path": "tier2_short",
            "decision_route": "tier2_rag",
            "decision_confidence": 0.88,
            "decision_duration_ms": 260,
            "source_url": "https://www.lib.stu.edu.cn/article-62.html",
            "section_title": "联系我们",
            "reply_text": "桑浦山校区电话 86502958。",
            "create_staff_todo": False,
            "matched_citation": True,
            "matched_facts": False,
            "total_ms": 940,
            "reasons": ["missing required fact group(s): [['86502999']]"],
        },
        {
            "case_id": "eval_043",
            "split": "dev",
            "category": "abstain",
            "status": "pass",
            "question": "静音舱怎么预约？",
            "expected_action": "abstain",
            "actual_action": "abstain",
            "stage_path": "tier2_fallback",
            "decision_route": "tier2_rag",
            "decision_confidence": 0.72,
            "decision_duration_ms": 300,
            "abstain_reason": "corpus_gap",
            "gap_topic": "silent_pod",
            "reply_text": "当前公开资料未覆盖静音舱预约，已转馆员跟进。",
            "create_staff_todo": True,
            "total_ms": 620,
            "reasons": [],
        },
    ]
    if infra_errors > 0:
        rows.append(
            {
                "case_id": "eval_033",
                "split": "dev",
                "category": "staff",
                "status": "infra_error",
                "question": "借阅账号莫名扣费",
                "expected_action": "staff",
                "actual_action": "infra_error",
                "stage_path": "tier2_error_fallback",
                "decision_route": "timeout",
                "decision_confidence": None,
                "decision_duration_ms": 5000,
                "reply_text": "系统繁忙，已转馆员人工处理。",
                "create_staff_todo": True,
                "total_ms": 5020,
                "reasons": ["upstream infrastructure error (decision_route=timeout)"],
            }
        )
    return {
        "report_id": "e2e_dev_20261130_1100",
        "layer": "e2e",
        "split": "dev",
        "created_at_utc8": "2026-11-30 11:00 CST",
        "passed": False,
        "incomplete": infra_errors > 0,
        "total_cases": len(rows),
        "passed_count": 2,
        "failed_count": 1,
        "infra_error_count": infra_errors,
        "latency_ms": {"p50": 620, "p95": 1480},
        "by_category": {
            "answer": {"total": 2, "passed": 1, "infra_error": 0, "pass_rate": 0.5},
            "abstain": {"total": 1, "passed": 1, "infra_error": 0, "pass_rate": 1.0},
        },
        "results": rows,
    }


class TestDashboardEvalRenderer(unittest.TestCase):
    def test_runs_tab_renders_gates_history_and_diagnostics(self) -> None:
        html_out = render_eval_workbench(
            active_tab="runs",
            active_report=_sample_e2e_report(infra_errors=0),
            history_reports=[
                {
                    "report_id": "e2e_dev_20261130_1100",
                    "created_at": "2026-11-30 11:00",
                    "layer": "e2e",
                    "split": "dev",
                    "passed": False,
                    "incomplete": False,
                    "summary_text": "2/3 通过 · 0 infra_error",
                },
                {
                    "report_id": "det_all_20261130_0900",
                    "created_at": "2026-11-30 09:00",
                    "layer": "deterministic",
                    "split": "all",
                    "passed": True,
                    "incomplete": False,
                    "summary_text": "60/60 Filter 通过",
                },
            ],
            cases=_sample_cases(),
            notice="评测报告加载成功",
            notice_kind="success",
            current_username="lib_admin",
        )
        self.assertIn('action="/dashboard/eval/run"', html_out)
        self.assertIn('name="layer"', html_out)
        self.assertIn('name="split"', html_out)
        self.assertIn('name="retry_errors"', html_out)
        self.assertIn('name="use_judge"', html_out)
        self.assertIn("开始运行评测", html_out)
        self.assertIn("可答题合格率", html_out)
        self.assertIn("非作答动作准确率", html_out)
        self.assertIn("infra_error 独立计数", html_out)
        self.assertIn("0 异常", html_out)
        self.assertIn("620 / 1,480", html_out)
        self.assertIn("eval_001", html_out)
        self.assertIn("eval_024", html_out)
        self.assertIn("missing required fact group", html_out)
        self.assertIn("https://www.lib.stu.edu.cn/article-62.html", html_out)
        self.assertIn("联系我们", html_out)
        self.assertIn("e2e_dev_20261130_1100", html_out)
        self.assertIn("det_all_20261130_0900", html_out)
        self.assertIn("lib_admin", html_out)
        self.assertIsNone(_INLINE_HANDLER_RE.search(html_out))

    def test_runs_tab_infra_error_highlights_incomplete_and_filters(self) -> None:
        report = _sample_e2e_report(infra_errors=1)
        html_infra = render_eval_workbench(
            active_tab="runs",
            active_report=report,
            status_filter="infra_error",
        )
        self.assertIn("INCOMPLETE", html_infra)
        self.assertIn("eval-kpi-card--danger", html_infra)
        self.assertIn("eval_033", html_infra)
        self.assertNotIn("eval_001", html_infra)

        html_fail = render_eval_workbench(
            active_tab="runs",
            active_report=report,
            status_filter="fail",
        )
        self.assertIn("eval_024", html_fail)
        self.assertNotIn("eval_001", html_fail)
        self.assertNotIn("eval_033", html_fail)

        html_gap = render_eval_workbench(
            active_tab="runs",
            active_report=report,
            status_filter="corpus_gap",
        )
        self.assertIn("eval_043", html_gap)
        self.assertNotIn("eval_024", html_gap)

    def test_runs_tab_running_job_disables_submit_and_shows_spinner(self) -> None:
        html_out = render_eval_workbench(
            active_tab="runs",
            running_job={
                "job_id": "job_20261130_01",
                "layer": "e2e",
                "split": "holdout",
                "started_at_utc8": "2026-11-30 11:30:00",
                "status": "running",
            },
        )
        self.assertIn("disabled", html_out)
        self.assertIn("eval-spinner", html_out)
        self.assertIn("job_20261130_01", html_out)
        self.assertIn("刷新进度", html_out)

    def test_runs_tab_shows_interrupted_checkpoint_without_live_polling(self) -> None:
        html_out = render_eval_workbench(
            active_tab="runs",
            running_job={
                "job_id": "job_abcd",
                "layer": "retrieval",
                "split": "dev",
                "started_at_utc8": "2026-12-15 11:30:00",
                "status": "failed",
                "interrupted": True,
                "completed": 4,
                "total_cases": 10,
                "pct": 40.0,
            },
        )
        self.assertIn("后台评测任务因服务退出中断", html_out)
        self.assertIn('id="eval-prog-status">中断</span>', html_out)
        self.assertIn('id="eval-live-progress" data-running="0"', html_out)
        self.assertIn("已完成 4 / 10 题（40.0%）", html_out)
        self.assertIn("任务未自动重跑", html_out)
        self.assertNotIn("eval-spinner", html_out)

    def test_runs_tab_deterministic_and_retrieval_report_shapes(self) -> None:
        det_report = {
            "layer": "deterministic",
            "passed": False,
            "total_cases": 60,
            "split_counts": {"dev": 30, "holdout": 30},
            "category_counts": {"answer": 24, "abstain": 8},
            "validation_errors": ["eval_099: unknown preset_id 'bad'"],
            "corpus_gap_warnings": ["eval_043: keyword '静音舱' matched"],
            "filter_checked": 60,
            "filter_passed": 59,
            "alias_checked": 48,
            "alias_passed": 48,
            "failures": [
                {
                    "case_id": "eval_052",
                    "check": "filter",
                    "expected": "feedback",
                    "actual": "question",
                    "reason": "default",
                }
            ],
        }
        html_det = render_eval_workbench(active_tab="runs", active_report=det_report)
        self.assertIn("Filter 59/60", html_det)
        self.assertIn("unknown preset_id", html_det)
        self.assertIn("eval_052", html_det)

        ret_report = {
            "layer": "retrieval",
            "split": "holdout",
            "passed": True,
            "total_cases": 16,
            "passed_count": 15,
            "hit_at_4": 0.9375,
            "mrr_at_4": 0.844,
            "infra_error_count": 0,
            "latency_ms": {"p50": 185, "p95": 310},
            "results": [],
        }
        html_ret = render_eval_workbench(active_tab="runs", active_report=ret_report)
        self.assertIn("Hit@4", html_ret)
        self.assertIn("93.8%", html_ret)
        self.assertIn("0.844", html_ret)

    def test_cases_tab_filters_custom_badges_gap_banner_and_prefill(self) -> None:
        html_out = render_eval_workbench(
            active_tab="cases",
            cases=_sample_cases(),
            custom_case_ids={"eval_custom_099"},
            corpus_gap_warnings=[
                "eval_043 (gap_topic=silent_pod): keyword '静音舱' now appears in [0. 空间.md]"
            ],
            prefill_case={
                "case_id": "eval_custom_100",
                "split": "dev",
                "category": "answer",
                "intent_group": "silent_pod_booking",
                "question": "静音舱怎么预约？",
                "expected_action": "answer",
                "expected_preset_ids": ["preset_space"],
                "evidence_file": "0. 空间.md",
                "evidence_section": "静音舱",
                "must_include_any": [["小程序", "预约系统"], ["2小时"]],
                "must_not_include": ["已为您预约"],
                "expect_staff_todo": False,
                "fixture": {
                    "kind": "active_staff_case",
                    "case_status": "replied",
                    "case_summary": "静音舱咨询",
                    "recent_messages": [{"role": "staff", "content": "请用空间小程序预约"}],
                },
            },
            split_filter="holdout",
            category_filter="all",
            query_filter="静音舱",
        )
        self.assertIn("语料缺口升级提醒", html_out)
        self.assertIn("升级为可答题", html_out)
        self.assertIn('id="eval-case-editor" aria-labelledby="eval-case-editor-title" data-auto-open', html_out)
        self.assertIn('action="/dashboard/eval/cases/save"', html_out)
        self.assertIn('action="/dashboard/eval/cases/delete"', html_out)
        self.assertIn("保存评测题", html_out)
        self.assertNotIn("写入覆盖层", html_out)
        self.assertNotIn("自定义/已覆盖", html_out)
        self.assertIn("/dashboard/eval/cases/export", html_out)
        self.assertIn("导出题库 (.jsonl)", html_out)
        for label in ("编辑", "沙盒试跑", "删除"):
            self.assertIn(f'aria-label="{label} eval_custom_099"', html_out)
        self.assertIn('aria-label="新增评测题"', html_out)
        self.assertIn("确认删除", html_out)
        self.assertIn("eval_custom_099", html_out)
        # Filtered out dev cases and non-matching holdout case
        self.assertNotIn("图书续借", html_out)
        self.assertIn("小程序|预约系统", html_out)
        self.assertIn("请用空间小程序预约", html_out)
        self.assertIsNone(_INLINE_HANDLER_RE.search(html_out))

    def test_case_editor_requires_question_only_for_text_messages(self) -> None:
        for msg_type, event in (("text", ""), ("event", 'VIEW"&'), ("image", "")):
            with self.subTest(msg_type=msg_type):
                page = render_eval_workbench(
                    active_tab="cases", prefill_case={"msg_type": msg_type, "event": event},
                )
                self.assertIn(f'<option value="{msg_type}" selected>', page)
                self.assertRegex(page, rf'<textarea\b[^>]*name="question"[^>]*></textarea>')
                if msg_type == "text":
                    self.assertRegex(page, r'<textarea\b[^>]*name="question"[^>]*\brequired\b')
                else:
                    self.assertNotRegex(page, r'<textarea\b[^>]*name="question"[^>]*\brequired\b')
                if event:
                    self.assertIn('name="event" value="VIEW&quot;&amp;"', page)

    def test_cases_tab_loads_versioned_baseline_jsonl(self) -> None:
        jsonl_path = _REPO_ROOT / "data" / "seed-assets" / "eval" / "cases.jsonl"
        if jsonl_path.is_file():
            cases = load_eval_cases(jsonl_path)
            html_out = render_eval_workbench(active_tab="cases", cases=cases)
            self.assertIn(f"总计 {len(cases)} 题", html_out)
            self.assertIn("eval_001", html_out)
            self.assertIn("eval_060", html_out)

    def test_sandbox_tab_renders_trace_and_blocks_javascript_url(self) -> None:
        html_out = render_eval_workbench(
            active_tab="sandbox",
            sandbox_form_defaults={
                "question": "怎么续借？",
                "msg_type": "text",
                "fixture_kind": "active_clarification",
                "original_question": "借书",
                "clarify_prompt": "请问咨询借阅还是续借？",
            },
            sandbox_result={
                "question": "怎么续借？",
                "fixture_kind": "active_clarification",
                "filter_category": "question",
                "filter_reason": "normal",
                "stage_path": "tier2_short",
                "decision_route": "tier2_rag",
                "decision_preset_id": "",
                "decision_confidence": 0.93,
                "decision_duration_ms": 210,
                "preset_id": "",
                "source_url": "javascript:alert(1)",
                "section_title": "书刊借阅",
                "reply_text": "可在我的图书馆续借一次，延期 15 天。",
                "create_staff_todo": True,
                "total_ms": 540,
                "error": "",
            },
        )
        self.assertIn('action="/dashboard/eval/sandbox"', html_out)
        self.assertIn("沙盒试跑（零写入、不发微信）", html_out)
        self.assertIn("Stage 1 · Filter", html_out)
        self.assertIn("Stage 4 · Tier 2", html_out)
        self.assertIn("0.93", html_out)
        self.assertIn("create_staff_todo = True", html_out)
        self.assertIn("可在我的图书馆续借一次", html_out)
        # Ensure javascript: URL is NOT rendered as an anchor href
        self.assertNotIn('href="javascript:', html_out)
        self.assertIsNone(_INLINE_HANDLER_RE.search(html_out))

    def test_candidates_tab_renders_redacted_cards_and_prefill_links(self) -> None:
        html_out = render_eval_workbench(
            active_tab="candidates",
            candidates=[
                {
                    "question": "静音舱手机号[MOBILE]绑定失败怎么办？",
                    "date_bucket": "2026-11-W4",
                    "candidate_reasons": ["tier2_fallback", "low_confidence"],
                    "redaction_tags": ["mobile_redacted"],
                    "suggested_action": "abstain",
                    "count": 3,
                }
            ],
        )
        self.assertIn('action="/dashboard/eval/candidates/scan"', html_out)
        self.assertIn("只读扫描并脱敏提取", html_out)
        self.assertIn("?mode=ro", html_out)
        self.assertIn("2026-11-W4", html_out)
        self.assertIn("tier2_fallback", html_out)
        self.assertIn("已脱敏:mobile_redacted", html_out)
        self.assertIn("转为评测题", html_out)
        self.assertIn("/dashboard/eval?tab=cases&amp;prefill_q=", html_out)
        self.assertIn("prefill_action=abstain", html_out)
        self.assertIsNone(_INLINE_HANDLER_RE.search(html_out))

    def test_strict_xss_escaping_across_all_tabs(self) -> None:
        xss = '<script>alert("xss")</script><img src=x onerror=alert(1)>'
        attr_xss = '" onmouseover="alert(1)'

        # Tab 1: runs
        out_runs = render_eval_workbench(
            active_tab="runs",
            active_report={
                "report_id": xss,
                "layer": "e2e",
                "split": "dev",
                "passed": False,
                "total_cases": 1,
                "results": [
                    {
                        "case_id": xss,
                        "split": "dev",
                        "category": "answer",
                        "status": "fail",
                        "question": xss,
                        "expected_action": "answer",
                        "actual_action": attr_xss,
                        "stage_path": xss,
                        "decision_route": xss,
                        "source_url": f"https://example.com/?q={attr_xss}",
                        "section_title": xss,
                        "reply_text": xss,
                        "reasons": [xss],
                    }
                ],
            },
            history_reports=[
                {
                    "report_id": xss,
                    "created_at": xss,
                    "layer": xss,
                    "split": xss,
                    "passed": False,
                    "incomplete": False,
                    "summary_text": xss,
                }
            ],
            running_job={
                "job_id": xss,
                "layer": xss,
                "split": xss,
                "started_at_utc8": xss,
                "status": xss,
            },
            notice=xss,
            current_username=xss,
        )
        # Tab 2: cases
        out_cases = render_eval_workbench(
            active_tab="cases",
            cases=[
                EvalCase(
                    case_id=f"c_{attr_xss}",
                    split="dev",
                    category="answer",
                    intent_group=xss,
                    question=xss,
                    expected_action="answer",
                    evidence_refs=(EvidenceRef(file_name=xss, section_title=xss),),
                )
            ],
            custom_case_ids={f"c_{attr_xss}"},
            corpus_gap_warnings=[xss],
            prefill_case={"case_id": xss, "question": xss, "intent_group": attr_xss},
            query_filter=attr_xss,
        )
        # Tab 3: sandbox
        out_sandbox = render_eval_workbench(
            active_tab="sandbox",
            sandbox_form_defaults={"question": xss, "event": attr_xss},
            sandbox_result={
                "question": xss,
                "filter_category": xss,
                "filter_reason": xss,
                "stage_path": xss,
                "decision_route": xss,
                "section_title": xss,
                "reply_text": xss,
                "error": xss,
            },
        )
        # Tab 4: candidates
        out_candidates = render_eval_workbench(
            active_tab="candidates",
            candidates=[
                {
                    "question": xss,
                    "date_bucket": xss,
                    "candidate_reasons": [xss],
                    "redaction_tags": [xss],
                    "suggested_action": attr_xss,
                }
            ],
        )

        for label, html_doc in (
            ("runs", out_runs),
            ("cases", out_cases),
            ("sandbox", out_sandbox),
            ("candidates", out_candidates),
        ):
            with self.subTest(tab=label):
                self.assertNotIn("<script>", html_doc)
                self.assertNotIn("<img src=x", html_doc)
                audit = _audit_html(html_doc)
                self.assertEqual(audit.script_count, 0)
                self.assertEqual(audit.inline_handlers, [])
                self.assertEqual(audit.unsafe_hrefs, [])

    def test_empty_and_zero_division_states(self) -> None:
        for tab in ("runs", "cases", "sandbox", "candidates", "invalid_tab_name"):
            with self.subTest(tab=tab):
                html_out = render_eval_workbench(active_tab=tab)
                self.assertTrue(len(html_out) > 200)
                self.assertIsNone(_INLINE_HANDLER_RE.search(html_out))

        # Extreme zero / NaN / inf numbers in report
        weird_report = {
            "layer": "e2e",
            "total_cases": 0,
            "passed_count": 0,
            "failed_count": 0,
            "infra_error_count": 0,
            "answer_pass_rate": float("nan"),
            "non_answer_accuracy": float("inf"),
            "latency_ms": {"p50": float("nan"), "p95": "not-a-number"},
            "by_category": {"answer": {"total": 0, "passed": 0}},
            "results": [],
        }
        html_weird = render_eval_workbench(active_tab="runs", active_report=weird_report)
        self.assertIn("评测报告", html_weird)

    def test_retrieval_report_renders_question_stage_actions_and_backfills_legacy_reports(self) -> None:
        sample_case = EvalCase(
            case_id="eval_009",
            split="dev",
            category="answer",
            intent_group="borrow_quota",
            question="每位同学一次最多可以借几本书，借期多久？",
            expected_action="answer",
            evidence_refs=(
                EvidenceRef(
                    file_name="0. 常见问题.md",
                    section_title="书刊借阅 (15)",
                    source_url="https://www.lib.stu.edu.cn/faq-page#faq-expand-all-link",
                ),
            ),
        )
        # Legacy retrieval report shape (missing question, expected_action, actual_action, stage_path)
        legacy_report = {
            "layer": "retrieval",
            "split": "dev",
            "passed": True,
            "incomplete": False,
            "total_cases": 30,
            "eligible_cases": 1,
            "evaluated": 1,
            "hits": 1,
            "misses": 0,
            "infra_errors": 0,
            "hit_rate": 1.0,
            "mrr": 1.0,
            "p50_ms": 480.0,
            "p95_ms": 480.0,
            "cases": [
                {
                    "case_id": "eval_009",
                    "split": "dev",
                    "category": "answer",
                    "status": "pass",
                    "hit_at_k": True,
                    "reciprocal_rank": 1.0,
                    "top_score": 0.7821,
                    "duration_ms": 480.0,
                    "matched_rank": 1,
                    "retrieved": [
                        {
                            "rank": 1,
                            "file_name": "0. 常见问题.md",
                            "section_title": "书刊借阅 (15)",
                            "score": 0.7821,
                        }
                    ],
                }
            ],
        }
        rendered = render_eval_workbench(
            active_tab="runs",
            active_report=legacy_report,
            cases=[sample_case],
        )
        self.assertIn("每位同学一次最多可以借几本书，借期多久？", rendered)
        self.assertNotIn("无文本输入 / 事件消息", rendered)
        self.assertIn("hit@1", rendered)
        self.assertIn("retrieval_hit@1", rendered)
        self.assertIn("向量召回 Top-K 命中明细", rendered)
        self.assertIn("0. 常见问题.md / 书刊借阅 (15) ✓", rendered)
        self.assertIn("1 / 1", rendered)

    def test_flat_judge_fields_candidate_occurrences_sandbox_q_prefill_and_metrics(self) -> None:
        # 1. Flat judge_verdict / judge_reason rendered in E2E row details
        e2e_with_flat_judge = {
            "layer": "e2e",
            "split": "dev",
            "passed": True,
            "total_cases": 1,
            "evaluated": 1,
            "passed_cases": 1,
            "failed_cases": 0,
            "infra_errors": 0,
            "overall_pass_rate": 1.0,
            "answer_total": 1,
            "answer_passed": 1,
            "answer_pass_rate": 1.0,
            "non_answer_total": 0,
            "non_answer_passed": 0,
            "non_answer_pass_rate": 1.0,
            "cases": [
                {
                    "case_id": "eval_j1",
                    "split": "dev",
                    "category": "answer",
                    "status": "pass",
                    "question": "开馆时间",
                    "expected_action": "answer",
                    "actual_action": "answer",
                    "stage_path": "exact_alias",
                    "reply_preview": "每日 8:00-22:00",
                    "judge_verdict": "pass",
                    "judge_reason": "覆盖核心开放时间规则",
                }
            ],
        }
        html_judge = render_eval_workbench(active_tab="runs", active_report=e2e_with_flat_judge)
        self.assertIn("LLM 语义复核 (--judge)", html_judge)
        self.assertIn("覆盖核心开放时间规则", html_judge)
        # Zero-bucket non_answer_total=0 must show "—" rather than misleading "100.0%"
        self.assertIn(
            '<h3 class="metric-label">非作答动作准确率</h3>'
            '<span class="metric-delta">>=90% 门控</span></div>'
            '<div class="metric-mid"><p class="metric-value">—</p></div>',
            html_judge,
        )

        # Zero-bucket answer_total=0 must also show "—"
        e2e_zero_ans = {
            "layer": "e2e",
            "split": "dev",
            "passed": True,
            "total_cases": 1,
            "evaluated": 1,
            "passed_cases": 1,
            "answer_total": 0,
            "answer_passed": 0,
            "answer_pass_rate": 1.0,
            "non_answer_total": 1,
            "non_answer_passed": 1,
            "non_answer_pass_rate": 1.0,
            "cases": [],
        }
        html_zero_ans = render_eval_workbench(active_tab="runs", active_report=e2e_zero_ans)
        self.assertIn(
            '<h3 class="metric-label">可答题合格率</h3>'
            '<span class="metric-delta">&gt;=80% 门控</span></div>'
            '<div class="metric-mid"><p class="metric-value">—</p></div>',
            html_zero_ans,
        )

        # 2. Deterministic report with validation_errors must NOT show 100.0% overall pass rate
        det_val_err = {
            "layer": "deterministic",
            "passed": False,
            "total_cases": 10,
            "filter_checked": 10,
            "filter_passed": 10,
            "alias_checked": 5,
            "alias_passed": 5,
            "validation_errors": ["eval_001: broken anchor"],
            "failures": [],
        }
        html_det_err = render_eval_workbench(active_tab="runs", active_report=det_val_err)
        self.assertIn("FAIL", html_det_err)
        self.assertNotIn('<p class="metric-value">100.0%</p>', html_det_err)
        self.assertIn("校验错误 1", html_det_err)

        # 3. Candidates tab reads occurrence_count
        html_cand = render_eval_workbench(
            active_tab="candidates",
            candidates=[
                {
                    "question": "静音舱怎么预约？",
                    "date_bucket": "2026-12-01",
                    "candidate_reasons": ["tier2_fallback"],
                    "redaction_tags": [],
                    "suggested_action": "abstain",
                    "occurrence_count": 5,
                }
            ],
        )
        self.assertIn("出现 5 次", html_cand)

        # 4. Sandbox tab prefills question from query_filter when sandbox_form_defaults is None
        html_sb = render_eval_workbench(
            active_tab="sandbox",
            sandbox_form_defaults=None,
            query_filter="借期多久",
        )
        self.assertIn(">借期多久</textarea>", html_sb)

        # 5. CSS uses --radius-medium (not undefined --radius) and removes dead demo classes
        self.assertNotIn("var(--radius);", EVAL_EXTRA_CSS)
        self.assertIn("border-radius: var(--radius-medium);", EVAL_EXTRA_CSS)
        self.assertNotIn(".eval-demo-", EVAL_EXTRA_CSS)

    def test_runs_tab_split_select_uses_dynamic_case_counts(self) -> None:
        custom_cases = [
            EvalCase(
                case_id="dyn_dev_1",
                split="dev",
                category="answer",
                intent_group="g1",
                question="问题1",
                expected_action="answer",
            ),
            EvalCase(
                case_id="dyn_dev_2",
                split="dev",
                category="answer",
                intent_group="g2",
                question="问题2",
                expected_action="answer",
            ),
            EvalCase(
                case_id="dyn_dev_3",
                split="dev",
                category="staff",
                intent_group="g3",
                question="问题3",
                expected_action="staff",
            ),
            EvalCase(
                case_id="dyn_hold_1",
                split="holdout",
                category="abstain",
                intent_group="g4",
                question="问题4",
                expected_action="abstain",
            ),
        ]
        html_out = render_eval_workbench(active_tab="runs", cases=custom_cases)
        self.assertIn('<option value="dev" selected>dev · 调参集 (3 题)</option>', html_out)
        self.assertIn('<option value="holdout">holdout · 冻结验收集 (1 题)</option>', html_out)
        self.assertIn('<option value="all">all · 全量 4 题</option>', html_out)
        self.assertNotIn("(30 题)", html_out)
        self.assertNotIn("全量 60 题", html_out)

        empty_html = render_eval_workbench(active_tab="runs", cases=())
        self.assertIn('<option value="dev" selected>dev · 调参集 (0 题)</option>', empty_html)
        self.assertIn('<option value="holdout">holdout · 冻结验收集 (0 题)</option>', empty_html)
        self.assertIn('<option value="all">all · 全量 0 题</option>', empty_html)

    def test_explicit_history_and_candidates_count_badges(self) -> None:
        html_out = render_eval_workbench(
            active_tab="sandbox",
            history_reports=(),
            history_count=7,
            candidates=(),
            candidates_count=12,
        )
        self.assertIn('评测报告 <span class="view-tab-count">7</span>', html_out)
        self.assertIn('异常样本 <span class="view-tab-count">12</span>', html_out)


if __name__ == "__main__":
    unittest.main()
