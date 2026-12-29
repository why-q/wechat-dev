from __future__ import annotations

from html.parser import HTMLParser
from pathlib import Path
import re
from support_backend.eval_schema import EvalCase, EvalFixture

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
