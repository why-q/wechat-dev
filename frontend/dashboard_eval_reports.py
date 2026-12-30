from __future__ import annotations

from collections.abc import (
    Mapping,
    Sequence,
)
import math
from typing import Any
from urllib.parse import quote
from support_backend.eval_schema import EvalCase
from support_backend.shared import escape_html
from .dashboard_controls import render_notice_html
from .dashboard_eval_constants import (
    _CATEGORY_LABELS,
    _CATEGORY_ORDER,
)

_esc = escape_html
def _url_q(value: object) -> str:
    return quote(str(value if value is not None else ""), safe="")
def _safe_float(value: object, default: float = 0.0) -> float:
    if isinstance(value, bool):
        return float(int(value))
    try:
        num = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        return default
    return num if math.isfinite(num) else default
def _safe_int(value: object, default: int = 0) -> int:
    num = _safe_float(value, float(default))
    try:
        return int(round(num))
    except (ValueError, OverflowError):
        return default
def _fmt_ms(value: object) -> str:
    val = _safe_float(value, -1.0)
    if val < 0:
        return "—"
    if val >= 1000:
        return f"{val:,.0f} ms"
    return f"{val:.0f} ms"
def _is_safe_http_url(url: str) -> bool:
    clean = (url or "").strip().lower()
    return clean.startswith("https://") or clean.startswith("http://")
_render_notice = render_notice_html
def _normalize_str_list(raw: Any) -> list[str]:
    if raw is None or isinstance(raw, (str, bytes)):
        return []
    if not isinstance(raw, (Sequence, set, frozenset)):
        return []
    return [str(x).strip() for x in raw if str(x).strip()]
def _percentile(values: Sequence[float], pct: float) -> float | None:
    cleaned = sorted(v for v in values if math.isfinite(v) and v >= 0)
    if not cleaned:
        return None
    if len(cleaned) == 1:
        return cleaned[0]
    rank = (pct / 100.0) * (len(cleaned) - 1)
    lo = int(math.floor(rank))
    hi = min(len(cleaned) - 1, lo + 1)
    frac = rank - lo
    return cleaned[lo] * (1.0 - frac) + cleaned[hi] * frac
def _extract_report_rows(
    report: Mapping[str, Any],
    *,
    cases_by_id: Mapping[str, EvalCase] | None = None,
) -> list[dict[str, Any]]:
    """Extract normalized per-case diagnostic rows from deterministic, retrieval, or e2e reports."""
    raw_rows = report.get("results")
    if not isinstance(raw_rows, Sequence) or isinstance(raw_rows, (str, bytes)):
        raw_rows = report.get("cases")
    if not isinstance(raw_rows, Sequence) or isinstance(raw_rows, (str, bytes)):
        raw_rows = report.get("case_results")

    layer = str(report.get("layer") or "").strip().lower()
    lookup = cases_by_id or {}

    rows: list[dict[str, Any]] = []
    if isinstance(raw_rows, Sequence) and not isinstance(raw_rows, (str, bytes)):
        for item in raw_rows:
            if not isinstance(item, Mapping):
                continue
            cid = str(item.get("case_id") or "").strip()
            ref_case = lookup.get(cid)
            status_raw = str(item.get("status") or "").strip().lower()
            if status_raw not in {"pass", "fail", "infra_error"}:
                if item.get("infra_error") or item.get("is_infra_error"):
                    status_raw = "infra_error"
                elif item.get("passed") is True:
                    status_raw = "pass"
                elif item.get("passed") is False:
                    status_raw = "fail"
                else:
                    status_raw = "pass" if not _normalize_str_list(item.get("reasons")) else "fail"

            is_retrieval_row = (
                layer == "retrieval"
                or "hit_at_k" in item
                or "retrieved" in item
            )
            retrieved_list = [
                dict(entry)
                for entry in (item.get("retrieved") or ())
                if isinstance(entry, Mapping)
            ]
            matched_rank = item.get("matched_rank")

            question = str(item.get("question") or "").strip()
            if not question and ref_case is not None:
                question = ref_case.question

            expected_action = str(item.get("expected_action") or "").strip()
            if not expected_action and ref_case is not None:
                expected_action = ref_case.expected_action
            if not expected_action and is_retrieval_row:
                expected_action = "answer"

            actual_action = str(item.get("actual_action") or "").strip()
            stage_path = str(item.get("stage_path") or "").strip()
            matched_citation = item.get("matched_citation")
            source_url = str(item.get("source_url") or "").strip()
            section_title = str(item.get("section_title") or "").strip()
            reasons = _normalize_str_list(item.get("reasons"))

            if is_retrieval_row:
                hit_val = item.get("hit_at_k")
                if not actual_action:
                    if status_raw == "infra_error":
                        actual_action = "infra_error"
                    elif hit_val is True and matched_rank is not None:
                        actual_action = f"hit@{matched_rank}"
                    elif hit_val is True:
                        actual_action = "hit"
                    else:
                        actual_action = "miss"
                if not stage_path:
                    if status_raw == "infra_error":
                        stage_path = "retrieval_infra_error"
                    elif hit_val is True and matched_rank is not None:
                        stage_path = f"retrieval_hit@{matched_rank}"
                    elif hit_val is True:
                        stage_path = "retrieval_hit"
                    else:
                        stage_path = "retrieval_miss"
                if matched_citation is None and isinstance(hit_val, bool):
                    matched_citation = hit_val
                if not section_title and retrieved_list:
                    primary = (
                        retrieved_list[int(matched_rank) - 1]
                        if isinstance(matched_rank, int) and 1 <= matched_rank <= len(retrieved_list)
                        else retrieved_list[0]
                    )
                    section_title = str(primary.get("section_title") or "").strip()
                    if not source_url:
                        source_url = str(primary.get("source_url") or "").strip()
                if not source_url and ref_case is not None and ref_case.evidence_refs:
                    for eref in ref_case.evidence_refs:
                        if eref.source_url:
                            source_url = eref.source_url
                            break
                if not reasons:
                    err_txt = str(item.get("error") or "").strip()
                    if status_raw == "infra_error" and err_txt:
                        reasons = [f"retrieval error: {err_txt}"]
                    elif status_raw == "fail":
                        reasons = ["expected evidence not found in top-K retrieved chunks"]

            judge_obj: Mapping[str, Any] | None = (
                item.get("judge") if isinstance(item.get("judge"), Mapping) else None
            )
            if judge_obj is None and (
                item.get("judge_verdict") is not None or item.get("judge_reason")
            ):
                judge_obj = {
                    "verdict": str(item.get("judge_verdict") or "").strip(),
                    "reason": str(item.get("judge_reason") or "").strip(),
                }

            rows.append(
                {
                    "case_id": cid,
                    "split": str(item.get("split") or (ref_case.split if ref_case else "")).strip(),
                    "category": str(item.get("category") or (ref_case.category if ref_case else "")).strip(),
                    "status": status_raw,
                    "question": question,
                    "expected_action": expected_action,
                    "actual_action": actual_action,
                    "stage_path": stage_path,
                    "decision_route": str(item.get("decision_route") or "").strip(),
                    "decision_error_code": str(item.get("decision_error_code") or "").strip(),
                    "tier2_error_code": str(item.get("tier2_error_code") or "").strip(),
                    "decision_confidence": item.get("decision_confidence"),
                    "decision_preset_id": str(item.get("decision_preset_id") or "").strip(),
                    "decision_duration_ms": item.get("decision_duration_ms"),
                    "preset_id": str(item.get("preset_id") or "").strip(),
                    "source_url": source_url,
                    "section_title": section_title,
                    "reply_text": str(
                        item.get("reply_text")
                        if item.get("reply_text") is not None
                        else item.get("reply_preview") or ""
                    ).strip(),
                    "create_staff_todo": item.get("create_staff_todo"),
                    "matched_citation": matched_citation,
                    "matched_facts": item.get("matched_facts"),
                    "abstain_reason": str(item.get("abstain_reason") or "").strip(),
                    "gap_topic": str(item.get("gap_topic") or "").strip(),
                    "total_ms": item.get("total_ms")
                    if item.get("total_ms") is not None
                    else item.get("duration_ms"),
                    "reasons": reasons,
                    "top_score": item.get("top_score"),
                    "matched_rank": matched_rank,
                    "retrieved": retrieved_list,
                    "judge": judge_obj,
                }
            )
        return rows

    # Fallback for DeterministicEvalSummary.to_dict() shape (which has `failures`)
    raw_failures = report.get("failures")
    if isinstance(raw_failures, Sequence) and not isinstance(raw_failures, (str, bytes)):
        for f in raw_failures:
            if not isinstance(f, Mapping):
                continue
            cid = str(f.get("case_id") or "").strip()
            ref_case = lookup.get(cid)
            check = str(f.get("check") or "check").strip()
            exp = f.get("expected")
            act = f.get("actual")
            reason = str(f.get("reason") or "").strip()
            reason_text = f"[{check}] expected={exp}, actual={act}" + (
                f" ({reason})" if reason else ""
            )
            rows.append(
                {
                    "case_id": cid,
                    "split": str(report.get("split") or (ref_case.split if ref_case else "")).strip(),
                    "category": "filter_guard" if check == "filter" else "answer",
                    "status": "fail",
                    "question": str(f.get("question") or (ref_case.question if ref_case else "")).strip(),
                    "expected_action": str(exp or ""),
                    "actual_action": str(act or ""),
                    "stage_path": check,
                    "decision_route": "",
                    "decision_confidence": None,
                    "decision_preset_id": "",
                    "decision_duration_ms": None,
                    "preset_id": "",
                    "source_url": "",
                    "section_title": "",
                    "reply_text": "",
                    "create_staff_todo": None,
                    "matched_citation": None,
                    "matched_facts": None,
                    "abstain_reason": "",
                    "gap_topic": "",
                    "total_ms": None,
                    "reasons": [reason_text],
                    "top_score": None,
                    "matched_rank": None,
                    "retrieved": [],
                    "judge": None,
                }
            )
    return rows
def _summarize_report(
    report: Mapping[str, Any] | None,
    *,
    cases: Sequence[EvalCase] = (),
) -> dict[str, Any]:
    """Compute safe, zero-division-proof KPIs and category breakdown from any report dict."""
    if not isinstance(report, Mapping) or not report:
        return {
            "has_report": False,
            "layer": "",
            "split": "",
            "report_id": "",
            "created_at": "",
            "gate_state": "NONE",
            "total": 0,
            "passed": 0,
            "failed": 0,
            "infra_errors": 0,
            "overall_pct": None,
            "answer_passed": 0,
            "answer_total": 0,
            "answer_pct": None,
            "non_answer_passed": 0,
            "non_answer_total": 0,
            "non_answer_pct": None,
            "p50_ms": None,
            "p95_ms": None,
            "by_category": [],
            "rows": [],
            "validation_errors": [],
            "corpus_gap_warnings": [],
            "hit_at_4": None,
            "mrr_at_4": None,
        }

    layer = str(report.get("layer") or "e2e").strip().lower()
    split = str(report.get("split") or "all").strip().lower()
    report_id = str(report.get("report_id") or "").strip()
    created_at = str(
        report.get("created_at_utc8")
        or report.get("created_at")
        or report.get("created_at_utc")
        or ""
    ).strip()

    cases_by_id = {c.case_id: c for c in cases} if cases else {}
    rows = _extract_report_rows(report, cases_by_id=cases_by_id)
    summary_sub = report.get("summary") if isinstance(report.get("summary"), Mapping) else {}
    metrics_sub = report.get("metrics") if isinstance(report.get("metrics"), Mapping) else {}

    def _pick(*keys: str, default: Any = None) -> Any:
        for container in (report, summary_sub, metrics_sub):
            for k in keys:
                if k in container and container[k] is not None:
                    return container[k]
        return default

    infra_errors_raw = _pick("infra_error_count", "infra_errors", "infra_error")
    if isinstance(infra_errors_raw, (list, tuple)):
        infra_errors = len(infra_errors_raw)
    elif infra_errors_raw is not None:
        infra_errors = max(0, _safe_int(infra_errors_raw, 0))
    else:
        infra_errors = sum(1 for r in rows if r["status"] == "infra_error")

    incomplete = bool(_pick("incomplete", default=False)) or infra_errors > 0
    passed_flag = _pick("passed", default=None)

    if layer == "deterministic" and not report.get("results"):
        val_errors = _normalize_str_list(report.get("validation_errors"))
        filter_checked = max(0, _safe_int(report.get("filter_checked"), 0))
        filter_passed = max(0, _safe_int(report.get("filter_passed"), 0))
        alias_checked = max(0, _safe_int(report.get("alias_checked"), 0))
        alias_passed = max(0, _safe_int(report.get("alias_passed"), 0))
        base_total = max(
            filter_checked + alias_checked,
            max(0, _safe_int(report.get("total_cases"), 0)),
        )
        passed_cnt = (
            filter_passed + alias_passed
            if (filter_checked + alias_checked) > 0
            else (0 if val_errors else base_total)
        )
        total = base_total + len(val_errors)
        failed_cnt = max(0, base_total - passed_cnt) + len(val_errors)
        if passed_flag is None:
            passed_flag = failed_cnt == 0
    elif layer == "retrieval":
        total_raw = _pick("evaluated", "eligible_cases", "evaluated_cases")
        total = max(0, _safe_int(total_raw, len(rows))) if total_raw is not None else len(rows)
        passed_raw = _pick("hits", "hit_count", "passed_count")
        passed_cnt = (
            max(0, _safe_int(passed_raw, 0))
            if passed_raw is not None
            else sum(1 for r in rows if r["status"] == "pass")
        )
        failed_raw = _pick("misses", "failed_count", "fail_count")
        failed_cnt = (
            max(0, _safe_int(failed_raw, 0))
            if failed_raw is not None
            else sum(1 for r in rows if r["status"] == "fail")
        )
    else:
        total_raw = _pick("total_cases", "evaluated_cases", "total")
        total = max(0, _safe_int(total_raw, len(rows))) if total_raw is not None else len(rows)
        passed_raw = _pick("passed_count", "pass_count", "passed_cases", "hit_count")
        if passed_raw is not None:
            passed_cnt = max(0, _safe_int(passed_raw, 0))
        else:
            passed_cnt = sum(1 for r in rows if r["status"] == "pass")
        failed_raw = _pick("failed_count", "fail_count", "failed_cases")
        if failed_raw is not None:
            failed_cnt = max(0, _safe_int(failed_raw, 0))
        else:
            failed_cnt = sum(1 for r in rows if r["status"] == "fail")

    # Overall pass rate (business denominator excludes infra_error if explicit or uses total)
    overall_pct_raw = _pick("overall_pass_rate", "pass_rate")
    if overall_pct_raw is not None:
        raw_val = _safe_float(overall_pct_raw, 0.0)
        overall_pct: float | None = raw_val * 100.0 if raw_val <= 1.0 else raw_val
    elif total > 0:
        overall_pct = (passed_cnt / total) * 100.0
    else:
        overall_pct = None

    # Answerable & Non-answerable metrics
    answer_rows = [
        r for r in rows if (r["expected_action"] == "answer" or r["category"] == "answer")
    ]
    non_answer_rows = [
        r for r in rows if not (r["expected_action"] == "answer" or r["category"] == "answer")
    ]

    answer_biz = [r for r in answer_rows if r["status"] != "infra_error"]
    non_answer_biz = [r for r in non_answer_rows if r["status"] != "infra_error"]

    answer_passed = _safe_int(
        _pick("answer_passed"),
        sum(1 for r in answer_biz if r["status"] == "pass"),
    )
    answer_total = _safe_int(_pick("answer_total"), len(answer_biz))
    ans_rate_raw = _pick("answer_pass_rate", "answerable_pass_rate")
    if answer_total <= 0:
        answer_pct: float | None = None
    elif ans_rate_raw is not None and _safe_float(ans_rate_raw, -1.0) >= 0.0:
        v = _safe_float(ans_rate_raw, 0.0)
        answer_pct = v * 100.0 if v <= 1.0 else v
    else:
        answer_pct = (answer_passed / answer_total) * 100.0

    non_answer_passed = _safe_int(
        _pick("non_answer_passed"),
        sum(1 for r in non_answer_biz if r["status"] == "pass"),
    )
    non_answer_total = _safe_int(_pick("non_answer_total"), len(non_answer_biz))
    non_ans_rate_raw = _pick("non_answer_accuracy", "non_answer_pass_rate")
    if non_answer_total <= 0:
        non_answer_pct: float | None = None
    elif non_ans_rate_raw is not None and _safe_float(non_ans_rate_raw, -1.0) >= 0.0:
        v = _safe_float(non_ans_rate_raw, 0.0)
        non_answer_pct = v * 100.0 if v <= 1.0 else v
    else:
        non_answer_pct = (non_answer_passed / non_answer_total) * 100.0

    # Retrieval-specific metrics
    hit_at_4_raw = _pick("hit_at_4", "hit_rate")
    hit_at_4: float | None = None
    if hit_at_4_raw is not None:
        v = _safe_float(hit_at_4_raw, 0.0)
        hit_at_4 = v * 100.0 if v <= 1.0 else v
    mrr_raw = _pick("mrr_at_4", "mrr")
    mrr_at_4 = _safe_float(mrr_raw, -1.0) if mrr_raw is not None else None
    if mrr_at_4 is not None and mrr_at_4 < 0:
        mrr_at_4 = None

    # Latency p50 / p95
    lat_map = report.get("latency_ms")
    if not isinstance(lat_map, Mapping):
        lat_map = report.get("latency") if isinstance(report.get("latency"), Mapping) else {}
    p50_raw = (
        lat_map.get("p50")
        if lat_map.get("p50") is not None
        else lat_map.get("total_p50_ms")
        if lat_map.get("total_p50_ms") is not None
        else _pick("p50_ms", "latency_p50_ms")
    )
    p95_raw = (
        lat_map.get("p95")
        if lat_map.get("p95") is not None
        else lat_map.get("total_p95_ms")
        if lat_map.get("total_p95_ms") is not None
        else _pick("p95_ms", "latency_p95_ms")
    )
    row_latencies = [
        _safe_float(r["total_ms"], -1.0)
        for r in rows
        if r.get("total_ms") is not None and _safe_float(r["total_ms"], -1.0) >= 0
    ]
    p50_ms = _safe_float(p50_raw, -1.0) if p50_raw is not None else _percentile(row_latencies, 50)
    p95_ms = _safe_float(p95_raw, -1.0) if p95_raw is not None else _percentile(row_latencies, 95)
    if p50_ms is not None and p50_ms < 0:
        p50_ms = None
    if p95_ms is not None and p95_ms < 0:
        p95_ms = None

    # Category breakdown
    by_category_list: list[dict[str, Any]] = []
    raw_by_cat = report.get("by_category")
    if isinstance(raw_by_cat, Mapping) and raw_by_cat:
        ordered_keys = [k for k in _CATEGORY_ORDER if k in raw_by_cat] + [
            k for k in sorted(raw_by_cat.keys()) if k not in _CATEGORY_ORDER
        ]
        for cat in ordered_keys:
            entry = raw_by_cat.get(cat)
            if isinstance(entry, Mapping):
                cat_total = max(0, _safe_int(entry.get("total"), 0))
                cat_pass = max(0, _safe_int(entry.get("passed", entry.get("pass")), 0))
                cat_infra = max(0, _safe_int(entry.get("infra_error", entry.get("infra_errors")), 0))
                rate_raw = entry.get("pass_rate")
                if rate_raw is not None:
                    rv = _safe_float(rate_raw, 0.0)
                    cat_pct = rv * 100.0 if rv <= 1.0 else rv
                elif cat_total > 0:
                    cat_pct = (cat_pass / cat_total) * 100.0
                else:
                    cat_pct = 0.0
                by_category_list.append(
                    {
                        "category": str(cat),
                        "label": _CATEGORY_LABELS.get(str(cat), str(cat)),
                        "passed": cat_pass,
                        "total": cat_total,
                        "infra_error": cat_infra,
                        "pct": max(0.0, min(100.0, cat_pct)),
                    }
                )
    elif rows:
        grouped: dict[str, list[dict[str, Any]]] = {}
        for r in rows:
            cat = r["category"] or "other"
            grouped.setdefault(cat, []).append(r)
        ordered_keys = [k for k in _CATEGORY_ORDER if k in grouped] + [
            k for k in sorted(grouped.keys()) if k not in _CATEGORY_ORDER
        ]
        for cat in ordered_keys:
            grp = grouped[cat]
            c_total = len(grp)
            c_pass = sum(1 for r in grp if r["status"] == "pass")
            c_infra = sum(1 for r in grp if r["status"] == "infra_error")
            c_pct = (c_pass / c_total) * 100.0 if c_total > 0 else 0.0
            by_category_list.append(
                {
                    "category": cat,
                    "label": _CATEGORY_LABELS.get(cat, cat),
                    "passed": c_pass,
                    "total": c_total,
                    "infra_error": c_infra,
                    "pct": max(0.0, min(100.0, c_pct)),
                }
            )
    elif isinstance(report.get("category_counts"), Mapping):
        raw_cc = report["category_counts"]
        ordered_keys = [k for k in _CATEGORY_ORDER if k in raw_cc] + [
            k for k in sorted(raw_cc.keys()) if k not in _CATEGORY_ORDER
        ]
        for cat in ordered_keys:
            cnt = max(0, _safe_int(raw_cc.get(cat), 0))
            by_category_list.append(
                {
                    "category": str(cat),
                    "label": _CATEGORY_LABELS.get(str(cat), str(cat)),
                    "passed": cnt,
                    "total": cnt,
                    "infra_error": 0,
                    "pct": 100.0 if cnt > 0 else 0.0,
                }
            )

    if incomplete:
        gate_state = "INCOMPLETE"
    elif passed_flag is True:
        gate_state = "PASS"
    elif passed_flag is False:
        gate_state = "FAIL"
    else:
        gate_state = "PASS" if failed_cnt == 0 and total > 0 else ("FAIL" if failed_cnt > 0 else "NONE")

    return {
        "has_report": True,
        "layer": layer,
        "split": split,
        "report_id": report_id,
        "created_at": created_at,
        "gate_state": gate_state,
        "total": total,
        "passed": passed_cnt,
        "failed": failed_cnt,
        "infra_errors": infra_errors,
        "overall_pct": overall_pct,
        "answer_passed": answer_passed,
        "answer_total": answer_total,
        "answer_pct": answer_pct,
        "non_answer_passed": non_answer_passed,
        "non_answer_total": non_answer_total,
        "non_answer_pct": non_answer_pct,
        "p50_ms": p50_ms,
        "p95_ms": p95_ms,
        "by_category": by_category_list,
        "rows": rows,
        "validation_errors": _normalize_str_list(report.get("validation_errors")),
        "corpus_gap_warnings": _normalize_str_list(report.get("corpus_gap_warnings")),
        "filter_checked": _safe_int(report.get("filter_checked"), 0),
        "filter_passed": _safe_int(report.get("filter_passed"), 0),
        "alias_checked": _safe_int(report.get("alias_checked"), 0),
        "alias_passed": _safe_int(report.get("alias_passed"), 0),
        "hit_at_4": hit_at_4,
        "mrr_at_4": mrr_at_4,
    }
