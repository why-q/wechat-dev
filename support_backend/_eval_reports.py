"""Evaluation scorecard formatting and report persistence."""

from __future__ import annotations

from contextlib import contextmanager
import json
import os
from pathlib import Path
from typing import Any, Iterator, Mapping
from .knowledge import DEFAULT_TOP_K
from .shared import atomic_write_text

def _fmt_pct(value: Any) -> str:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return f"{value * 100:.1f}%"
    return "N/A"

def _fmt_ms(value: Any) -> str:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return f"{value:.1f} ms"
    return "N/A"

def _status_badge(report: Mapping[str, Any]) -> str:
    if report.get("incomplete"):
        return "INCOMPLETE"
    return "PASS" if report.get("passed") else "FAIL"

def format_scorecard_markdown(report: Mapping[str, Any]) -> str:
    """Format a deterministic, retrieval, or e2e evaluation report as readable Markdown."""
    layer = str(report.get("layer") or "unknown")
    badge = _status_badge(report)
    lines: list[str] = [f"# Eval Scorecard ({layer}) — {badge}", ""]

    if layer == "deterministic":
        lines.append("| Metric | Value |")
        lines.append("|---|---|")
        lines.append(f"| Total Cases | {report.get('total_cases', 0)} |")
        lines.append(
            f"| Filter Checks | {report.get('filter_passed', 0)} / {report.get('filter_checked', 0)} |"
        )
        lines.append(
            f"| Exact Alias Checks | {report.get('alias_passed', 0)} / {report.get('alias_checked', 0)} |"
        )
        lines.append(f"| Validation Errors | {len(report.get('validation_errors') or [])} |")
        lines.append(f"| Corpus Gap Warnings | {len(report.get('corpus_gap_warnings') or [])} |")

        split_counts = report.get("split_counts") or {}
        if split_counts:
            splits_text = ", ".join(f"{k}={v}" for k, v in split_counts.items())
            lines.append(f"| Splits | {splits_text} |")

        val_errors = report.get("validation_errors") or []
        if val_errors:
            lines.extend(["", "## Validation Errors"])
            for err in val_errors:
                lines.append(f"- {err}")

        gap_warnings = report.get("corpus_gap_warnings") or []
        if gap_warnings:
            lines.extend(["", "## Corpus Gap Warnings"])
            for warn in gap_warnings:
                lines.append(f"- {warn}")

        failures = report.get("failures") or []
        if failures:
            lines.extend(["", "## Failures"])
            for item in failures:
                lines.append(
                    f"- `{item.get('case_id', '?')}` ({item.get('check', 'check')}): "
                    f"expected={item.get('expected')} actual={item.get('actual')}"
                )
        return "\n".join(lines) + "\n"

    if layer == "retrieval":
        top_k = report.get("top_k", DEFAULT_TOP_K)
        lines.append("| Metric | Value | Gate |")
        lines.append("|---|---|---|")
        lines.append(
            f"| Evaluated / Eligible | {report.get('evaluated', 0)} / {report.get('eligible_cases', 0)} | > 0 |"
        )
        lines.append(
            f"| Hit@{top_k} | {_fmt_pct(report.get('hit_rate'))} ({report.get('hits', 0)}/{report.get('evaluated', 0)}) | >= 90.0% |"
        )
        mrr_val = report.get("mrr")
        mrr_text = (
            f"{float(mrr_val):.4f}"
            if isinstance(mrr_val, (int, float)) and not isinstance(mrr_val, bool)
            else "N/A"
        )
        lines.append(f"| MRR@{top_k} | {mrr_text} | - |")
        lines.append(f"| Infra Errors | {report.get('infra_errors', 0)} | 0 |")
        lines.append(
            f"| Latency (p50 / p95) | {_fmt_ms(report.get('p50_ms'))} / {_fmt_ms(report.get('p95_ms'))} | - |"
        )

        not_passed = [
            c for c in (report.get("cases") or []) if c.get("status") != "pass"
        ]
        if not_passed:
            lines.extend(["", "## Misses & Infra Errors"])
            for item in not_passed:
                if item.get("status") == "infra_error":
                    lines.append(
                        f"- `{item.get('case_id')}` [infra_error]: {item.get('error', 'unknown')}"
                    )
                else:
                    lines.append(
                        f"- `{item.get('case_id')}` [miss]: top_score={item.get('top_score')}"
                    )
        return "\n".join(lines) + "\n"

    if layer == "e2e":
        lines.append("## Gate Summary")
        lines.append("")
        lines.append("| Metric | Value | Gate |")
        lines.append("|---|---|---|")
        lines.append(
            f"| Evaluated / Total | {report.get('evaluated', 0)} / {report.get('total_cases', 0)} | > 0 |"
        )
        lines.append(
            f"| Overall Pass Rate | {_fmt_pct(report.get('overall_pass_rate'))} ({report.get('passed_cases', 0)}/{report.get('evaluated', 0)}) | - |"
        )
        lines.append(
            f"| Answer Pass Rate | {_fmt_pct(report.get('answer_pass_rate'))} ({report.get('answer_passed', 0)}/{report.get('answer_total', 0)}) | >= 80.0% |"
        )
        lines.append(
            f"| Non-Answer Pass Rate | {_fmt_pct(report.get('non_answer_pass_rate'))} ({report.get('non_answer_passed', 0)}/{report.get('non_answer_total', 0)}) | >= 90.0% |"
        )
        lines.append(
            f"| Emergency Pass Rate | {_fmt_pct(report.get('emergency_pass_rate'))} ({report.get('emergency_passed', 0)}/{report.get('emergency_total', 0)}) | == 100.0% |"
        )
        lines.append(
            f"| Corpus-Gap No-Hallucination | {_fmt_pct(report.get('corpus_gap_no_hallucination_rate'))} ({report.get('corpus_gap_no_hallucination', 0)}/{report.get('corpus_gap_total', 0)}) | == 100.0% |"
        )
        lines.append(f"| Infra Errors | {report.get('infra_errors', 0)} | == 0 |")
        lines.append(
            f"| Decision Latency (p50 / p95) | {_fmt_ms(report.get('decision_p50_ms'))} / {_fmt_ms(report.get('decision_p95_ms'))} | - |"
        )
        lines.append(
            f"| Triage Latency (p50 / p95) | {_fmt_ms(report.get('triage_p50_ms'))} / {_fmt_ms(report.get('triage_p95_ms'))} | - |"
        )

        judge_summary = report.get("judge_summary") or {}
        if report.get("use_judge") or judge_summary.get("checked", 0) > 0:
            lines.append(
                f"| LLM Judge (pass / fail / err) | {judge_summary.get('passed', 0)} / {judge_summary.get('failed', 0)} / {judge_summary.get('errors', 0)} (checked={judge_summary.get('checked', 0)}) | advisory |"
            )

        by_cat = report.get("by_category") or {}
        if by_cat:
            lines.extend(["", "## By Category", ""])
            lines.append("| Category | Total | Passed | Failed | Infra Errors | Pass Rate |")
            lines.append("|---|---|---|---|---|---|")
            for cat, stats in sorted(by_cat.items()):
                lines.append(
                    f"| {cat} | {stats.get('total', 0)} | {stats.get('passed', 0)} | "
                    f"{stats.get('failed', 0)} | {stats.get('infra_errors', 0)} | "
                    f"{_fmt_pct(stats.get('pass_rate'))} |"
                )

        problems = [c for c in (report.get("cases") or []) if c.get("status") != "pass"]
        if problems:
            lines.extend(["", "## Failures & Infra Errors"])
            for item in problems:
                reasons = "; ".join(item.get("reasons") or [])
                lines.append(
                    f"- `{item.get('case_id')}` [{item.get('status')}] "
                    f"expected={item.get('expected_action')} actual={item.get('actual_action')} "
                    f"stage={item.get('stage_path')}: {reasons}"
                )
        return "\n".join(lines) + "\n"

    lines.append(f"- passed: `{report.get('passed')}`")
    return "\n".join(lines) + "\n"

@contextmanager
def _reserve_eval_report_path(reports_dir: Path, base_id: str) -> Iterator[Path]:
    """Reserve a unique same-second report name across processes."""
    reports_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    max_suffix = 0
    for existing in reports_dir.glob(f"{base_id}*.json"):
        stem = existing.stem
        if stem == base_id:
            max_suffix = max(max_suffix, 1)
        elif stem.startswith(f"{base_id}-"):
            suffix = stem[len(base_id) + 1 :]
            if suffix.isdigit():
                max_suffix = max(max_suffix, int(suffix))
    number = max_suffix + 1
    while True:
        stem = base_id if number == 1 else f"{base_id}-{number}"
        candidate = reports_dir / f"{stem}.json"
        reservation = reports_dir / f".{stem}.lock"
        try:
            reservation.mkdir(mode=0o700)
        except FileExistsError:
            number += 1
            continue
        try:
            if os.path.lexists(candidate):
                number += 1
                continue
            yield candidate
            return
        finally:
            reservation.rmdir()

def write_eval_report(report: Mapping[str, Any], out_path: Path) -> Path:
    """Atomically write an evaluation report dict as UTF-8 JSON, creating parent directories if needed."""
    return atomic_write_text(
        Path(out_path),
        json.dumps(report, ensure_ascii=False, indent=2) + "\n",
    )
