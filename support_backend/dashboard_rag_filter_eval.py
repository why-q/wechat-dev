from __future__ import annotations

from pathlib import Path
from typing import Any
from .eval_schema import (
    DEFAULT_EVAL_CASES_PATH,
    load_eval_cases,
)
from .filter_rules import FilterRuleCatalog
from .filters import classify_message
from .dashboard_rag_constants import (
    _LOGGER,
)

class FilterEvalUnavailable(RuntimeError):
    """The active eval bank cannot be used to check a filter rule change."""
def run_filter_eval_regression(
    preview_catalog: FilterRuleCatalog,
    *,
    eval_cases_path: Path | None = None,
) -> list[dict[str, Any]]:
    """Return regression failures, or raise if the active eval bank is unavailable."""
    path = Path(eval_cases_path) if eval_cases_path is not None else DEFAULT_EVAL_CASES_PATH
    try:
        cases = load_eval_cases(path, split="all")
    except FileNotFoundError as exc:
        raise FilterEvalUnavailable("评测题库文件缺失，无法执行回归校验。") from exc
    except (OSError, ValueError) as exc:
        _LOGGER.warning("Cannot run filter eval regression for %s: %s", path, exc)
        raise FilterEvalUnavailable("评测题库无法读取或格式错误，无法执行回归校验。") from exc
    if not cases:
        raise FilterEvalUnavailable("评测题库没有用例，无法执行回归校验。")

    failures: list[dict[str, Any]] = []
    for case in cases:
        decision = classify_message(
            msg_type=case.msg_type,
            content=case.question,
            event=case.event,
            rule_catalog=preview_catalog,
        )
        if case.expected_filter_category:
            if decision.category != case.expected_filter_category:
                failures.append(
                    {
                        "case_id": case.case_id,
                        "question": case.question or f"[{case.msg_type}:{case.event}]",
                        "expected": case.expected_filter_category,
                        "actual": decision.category,
                        "reason": f"预期分类 {case.expected_filter_category}，实际 {decision.category}（{decision.reason}）",
                    }
                )
        elif case.category in {"answer", "clarify", "staff", "abstain"} and case.msg_type == "text":
            if decision.category != "question":
                failures.append(
                    {
                        "case_id": case.case_id,
                        "question": case.question,
                        "expected": "question",
                        "actual": decision.category,
                        "reason": f"正常读者提问被误拦截为 {decision.category}（{decision.reason}）",
                    }
                )
    return failures
