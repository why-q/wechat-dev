"""Runtime evaluation workspace manager for `/dashboard/eval` (Plan A overlay, reports, sandbox probe, async jobs)."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
import tempfile
import threading
import time
from typing import Any, Mapping

from .assets_migration import resolve_active_presets_dirs
from .db import BatchSnapshot, FlushOutcome, SupportStore
from .eval_export import export_eval_candidates
from .eval_runner import (
    _maybe_build_decision_client,
    _maybe_build_knowledge_responder,
    _safe_error_tag,
    _seed_case_fixture,
    load_env_map,
    run_e2e_eval,
    run_retrieval_eval,
    write_eval_report,
)
from .eval_schema import (
    EvalCase,
    EvalFixture,
    filter_eval_cases_to_current_evidence,
    load_compiled_eval_cases,
    load_eval_cases,
    run_deterministic_eval,
    validate_eval_cases,
)
from .filter_rules import FilterRuleCatalog
from .filters import classify_message
from .llm_client import UnifiedModelRouter
from .policies import PolicyCatalog
from .presets import PresetCatalog
from .prompts import PromptCatalog
from .responder import SupportResponder
from .runtime_logs import override_log_store
from .shared import atomic_write_text

_UTC8 = timezone(timedelta(hours=8))
_SAFE_ID_RE = re.compile(r"^[a-zA-Z0-9_.-]{1,120}$")
_REPORT_SUFFIX_RE = re.compile(r"^(.*)-(\d+)$")
DEFAULT_MAX_REPORTS = 100


def _report_sort_key(path: Path) -> tuple[str, int]:
    """Sort report files newest-first naturally, handling `-2`, `-10` same-second suffixes."""
    stem = path.stem
    match = _REPORT_SUFFIX_RE.match(stem)
    if match is not None:
        return (match.group(1), int(match.group(2)))
    return (stem, 1)


def _safe_eval_error(exc: Exception) -> str:
    """Keep explicit ValueError guidance while redacting unexpected internal exception details."""
    if isinstance(exc, ValueError):
        return str(exc)[:180] or "ValueError"
    return _safe_error_tag(exc)


def eval_case_to_dict(case: EvalCase) -> dict[str, Any]:
    """Serialize an EvalCase back to canonical JSONL-compatible dict."""
    out: dict[str, Any] = {
        "case_id": case.case_id,
        "split": case.split,
        "category": case.category,
        "intent_group": case.intent_group,
        "question": case.question,
        "expected_action": case.expected_action,
    }
    if case.msg_type and case.msg_type != "text":
        out["msg_type"] = case.msg_type
    if case.event:
        out["event"] = case.event
    if case.expected_filter_category:
        out["expected_filter_category"] = case.expected_filter_category
    if case.expect_exact_alias is not None:
        out["expect_exact_alias"] = case.expect_exact_alias
    if case.expected_preset_ids:
        out["expected_preset_ids"] = list(case.expected_preset_ids)
    if case.evidence_refs:
        out["evidence_refs"] = [r.to_dict() for r in case.evidence_refs]
    if case.must_include_any:
        out["must_include_any"] = [list(g) for g in case.must_include_any]
    if case.must_not_include:
        out["must_not_include"] = list(case.must_not_include)
    if case.abstain_reason:
        out["abstain_reason"] = case.abstain_reason
    if case.gap_topic:
        out["gap_topic"] = case.gap_topic
    if case.gap_keywords:
        out["gap_keywords"] = list(case.gap_keywords)
    if case.expect_staff_todo is not None:
        out["expect_staff_todo"] = case.expect_staff_todo
    if case.fixture.kind:
        out["fixture"] = case.fixture.to_dict()
    if case.reference_points:
        out["reference_points"] = list(case.reference_points)
    if case.notes:
        out["notes"] = case.notes
    return out


class EvalWorkspace:
    """Manages static/supplementary benchmarks, runtime overlays, reports, and async runs."""

    def __init__(
        self,
        *,
        static_cases_path: Path,
        runtime_dir: Path,
        corpus_dir: Path,
        index_dir: Path,
        dynamic_corpus_dir: Path | None = None,
        dynamic_cases_path: Path | None = None,
        dynamic_presets_dir: Path | None = None,
        templates_dir: Path | None = None,
        filters_dir: Path | None = None,
        prompts_dir: Path | None = None,
        policies_dir: Path | None = None,
        runtime_index_dir: Path | None = None,
        db_path: Path | None = None,
        env_map: Mapping[str, str] | None = None,
        model_router: UnifiedModelRouter | None = None,
        max_reports: int = DEFAULT_MAX_REPORTS,
    ) -> None:
        self.static_cases_path = Path(static_cases_path)
        self.runtime_dir = Path(runtime_dir)
        self.corpus_dir = Path(corpus_dir)
        self.index_dir = Path(index_dir)
        self.dynamic_corpus_dir = Path(dynamic_corpus_dir) if dynamic_corpus_dir else None
        self.dynamic_cases_path = Path(dynamic_cases_path) if dynamic_cases_path else None
        self.dynamic_presets_dir = Path(dynamic_presets_dir) if dynamic_presets_dir else None
        self.templates_dir = Path(templates_dir) if templates_dir else None
        self.filters_dir = Path(filters_dir) if filters_dir else None
        self.prompts_dir = Path(prompts_dir) if prompts_dir else None
        self.policies_dir = Path(policies_dir) if policies_dir else None
        self.runtime_index_dir = Path(runtime_index_dir) if runtime_index_dir else None
        self.db_path = Path(db_path) if db_path else None
        self._env_override = dict(env_map) if env_map is not None else None
        self.model_router = model_router
        self.max_reports = max(1, int(max_reports))
        self._lock = threading.RLock()
        self._running_job: dict[str, Any] | None = None
        self._last_finished_report_id: str = ""

    def active_index_dir(self) -> Path:
        """Resolve the live RAG index directory, preferring runtime_index_dir when populated."""
        if (
            self.runtime_index_dir is not None
            and (self.runtime_index_dir / "docstore.json").is_file()
        ):
            return self.runtime_index_dir
        return self.index_dir

    @property
    def custom_cases_path(self) -> Path:
        return self.runtime_dir / "custom_cases.jsonl"

    @property
    def reports_dir(self) -> Path:
        return self.runtime_dir / "reports"

    @property
    def candidates_path(self) -> Path:
        return self.runtime_dir / "candidates.jsonl"

    def _active_env(self) -> dict[str, str]:
        if self._env_override is not None:
            return dict(self._env_override)
        return load_env_map(None)

    def _load_active_filter_catalog(self) -> FilterRuleCatalog | None:
        if self.filters_dir is not None and self.filters_dir.is_dir():
            return FilterRuleCatalog.from_dir(self.filters_dir)
        return None

    def _load_active_prompt_catalog(self) -> PromptCatalog | None:
        if self.prompts_dir is not None and self.prompts_dir.is_dir():
            return PromptCatalog.from_dir(self.prompts_dir)
        return None

    def _load_active_policy_catalog(self) -> PolicyCatalog | None:
        if self.policies_dir is not None and self.policies_dir.is_dir():
            return PolicyCatalog.from_dir(self.policies_dir)
        return None

    def _ensure_dirs(self) -> None:
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        self.reports_dir.mkdir(parents=True, exist_ok=True)

    def load_merged_cases(self, *, split: str = "all") -> tuple[list[EvalCase], frozenset[str]]:
        """Load compiled static/dynamic cases overlaid by runtime custom_cases.jsonl."""
        with self._lock:
            base_cases = (
                load_compiled_eval_cases(
                    self.static_cases_path,
                    dynamic_cases_path=self.dynamic_cases_path,
                    corpus_dir=self.corpus_dir,
                    dynamic_corpus_dir=self.dynamic_corpus_dir,
                )
                if self.static_cases_path.is_file()
                else []
            )
            custom_cases = (
                load_eval_cases(self.custom_cases_path, split="all")
                if self.custom_cases_path.is_file()
                else []
            )
            custom_answers = [
                case
                for case in custom_cases
                if case.expected_action == "answer" and case.evidence_refs
            ]
            # Admin-reviewed answers may grade paraphrases absent from verbatim source text.
            active_custom_answers = (
                filter_eval_cases_to_current_evidence(
                    custom_answers,
                    corpus_dir=self.corpus_dir,
                    dynamic_corpus_dir=self.dynamic_corpus_dir,
                    require_declared_facts=False,
                )
                if custom_answers
                else []
            )
            custom_gap_keys = {
                (case.intent_group, case.split, case.question) for case in active_custom_answers
            }
            base_cases = [
                case
                for case in base_cases
                if not (
                    case.abstain_reason == "corpus_gap"
                    and (case.intent_group, case.split, case.question) in custom_gap_keys
                )
            ]
            merged: dict[str, EvalCase] = {}
            order: list[str] = []
            for case in base_cases:
                merged[case.case_id] = case
                order.append(case.case_id)
            custom_ids = {case.case_id for case in custom_cases}
            for case in custom_cases:
                if case.case_id not in merged:
                    order.append(case.case_id)
                merged[case.case_id] = case
            result = [
                merged[cid]
                for cid in order
                if split == "all" or merged[cid].split == split
            ]
            return result, frozenset(custom_ids)

    def save_custom_case(self, case: EvalCase) -> None:
        """Validate and atomically persist a custom or overriding EvalCase."""
        with self._lock:
            self._ensure_dirs()
            existing_custom: dict[str, EvalCase] = {}
            order: list[str] = []
            if self.custom_cases_path.is_file():
                for item in load_eval_cases(self.custom_cases_path, split="all"):
                    existing_custom[item.case_id] = item
                    order.append(item.case_id)
            if case.case_id not in existing_custom:
                order.append(case.case_id)
            existing_custom[case.case_id] = case

            # Validate against active compiled cases before writing.
            merged = {
                item.case_id: item
                for item in (
                    load_compiled_eval_cases(
                        self.static_cases_path,
                        dynamic_cases_path=self.dynamic_cases_path,
                        corpus_dir=self.corpus_dir,
                        dynamic_corpus_dir=self.dynamic_corpus_dir,
                    )
                    if self.static_cases_path.is_file()
                    else []
                )
            }
            merged.update(existing_custom)
            validation = validate_eval_cases(
                list(merged.values()),
                corpus_dir=self.corpus_dir,
                dynamic_corpus_dir=self.dynamic_corpus_dir,
                dynamic_presets_dir=self.dynamic_presets_dir,
            )
            if not validation.ok:
                raise ValueError("；".join(validation.errors[:3]))

            lines = [
                json.dumps(eval_case_to_dict(existing_custom[cid]), ensure_ascii=False)
                for cid in order
            ]
            atomic_write_text(self.custom_cases_path, "\n".join(lines) + ("\n" if lines else ""))

    def delete_custom_case(self, case_id: str) -> bool:
        """Remove a runtime custom/override entry by case_id."""
        clean_id = (case_id or "").strip()
        if not clean_id:
            return False
        with self._lock:
            if not self.custom_cases_path.is_file():
                return False
            items = load_eval_cases(self.custom_cases_path, split="all")
            kept = [item for item in items if item.case_id != clean_id]
            if len(kept) == len(items):
                return False
            lines = [json.dumps(eval_case_to_dict(c), ensure_ascii=False) for c in kept]
            atomic_write_text(self.custom_cases_path, "\n".join(lines) + ("\n" if lines else ""))
            return True

    def list_reports(self, *, limit: int = 20) -> list[dict[str, Any]]:
        """List saved JSON evaluation reports newest-first."""
        if not self.reports_dir.is_dir():
            return []
        files = sorted(self.reports_dir.glob("*.json"), key=_report_sort_key, reverse=True)[: max(1, limit)]
        summaries: list[dict[str, Any]] = []
        for path in files:
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(data, dict):
                continue
            layer = str(data.get("layer") or "unknown")
            split = str(data.get("split") or "all")
            passed = bool(data.get("passed"))
            incomplete = bool(data.get("incomplete"))
            created_at = str(data.get("created_at_utc8") or path.stem)
            if layer == "deterministic":
                summary_text = f"{data.get('filter_passed', 0)}/{data.get('total_cases', 0)} Filter"
            elif layer == "retrieval":
                hr = data.get("hit_rate")
                pct = f"{hr * 100:.1f}%" if isinstance(hr, (int, float)) else "-"
                summary_text = f"Hit@K {pct} ({data.get('hits', 0)}/{data.get('evaluated', 0)})"
            else:
                summary_text = f"{data.get('passed_cases', data.get('passed_count', 0))}/{data.get('total_cases', 0)} PASS"
            summaries.append(
                {
                    "report_id": path.stem,
                    "created_at": created_at,
                    "layer": layer,
                    "split": split,
                    "passed": passed,
                    "incomplete": incomplete,
                    "summary_text": summary_text,
                }
            )
        return summaries

    def load_report(self, report_id: str | None = None) -> dict[str, Any] | None:
        """Load a specific report by stem or the latest valid report when omitted."""
        if not self.reports_dir.is_dir():
            return None
        if report_id:
            clean = report_id.strip()
            if not _SAFE_ID_RE.match(clean):
                return None
            target = self.reports_dir / f"{clean}.json"
            if not target.is_file():
                return None
            try:
                data = json.loads(target.read_text(encoding="utf-8"))
                return data if isinstance(data, dict) else None
            except (OSError, ValueError):
                return None
        files = sorted(self.reports_dir.glob("*.json"), key=_report_sort_key, reverse=True)
        for path in files:
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return data
            except (OSError, ValueError):
                continue
        return None

    def get_running_job(self) -> dict[str, Any] | None:
        with self._lock:
            if self._running_job is None:
                return None
            copy = dict(self._running_job)
            if "recent_events" in copy and isinstance(copy["recent_events"], list):
                copy["recent_events"] = [dict(ev) for ev in copy["recent_events"]]
            return copy

    def get_job_status_snapshot(self) -> dict[str, Any]:
        """Return JSON-safe live progress snapshot for `/dashboard/eval/status` polling."""
        with self._lock:
            job = self.get_running_job()
            running = bool(job is not None and job.get("status") == "running")
            latest_id = self._last_finished_report_id
        if not latest_id:
            reports = self.list_reports(limit=1)
            if reports:
                latest_id = str(reports[0].get("report_id") or "")
        return {
            "running": running,
            "job": job,
            "latest_report_id": latest_id,
        }

    def _prune_old_reports(self, *, keep_path: Path | None = None) -> None:
        """Delete oldest `*.json` report files exceeding `self.max_reports`."""
        if not self.reports_dir.is_dir():
            return
        files = sorted(self.reports_dir.glob("*.json"), key=_report_sort_key, reverse=True)
        if len(files) <= self.max_reports:
            return
        kept: list[Path] = []
        if keep_path is not None and keep_path in files:
            kept.append(keep_path)
        for path in files:
            if len(kept) >= self.max_reports:
                break
            if path not in kept:
                kept.append(path)
        kept_set = set(kept)
        for old_path in files:
            if old_path in kept_set:
                continue
            try:
                old_path.unlink()
            except OSError:
                pass

    def _save_report_with_meta(self, report: dict[str, Any], *, layer: str, split: str) -> str:
        with self._lock:
            self._ensure_dirs()
            now_utc8 = datetime.now(_UTC8)
            stamp = now_utc8.strftime("%Y%m%d-%H%M%S")
            base_id = f"{stamp}-{split}-{layer}"
            max_suffix = 0
            for existing in self.reports_dir.glob(f"{base_id}*.json"):
                stem = existing.stem
                if stem == base_id:
                    max_suffix = max(max_suffix, 1)
                elif stem.startswith(f"{base_id}-"):
                    tail = stem[len(base_id) + 1 :]
                    if tail.isdigit():
                        max_suffix = max(max_suffix, int(tail))
            report_id = base_id if max_suffix == 0 else f"{base_id}-{max_suffix + 1}"
            enriched = dict(report)
            enriched["report_id"] = report_id
            enriched["split"] = split
            enriched["created_at_utc8"] = now_utc8.strftime("%Y-%m-%d %H:%M:%S")
            target_path = self.reports_dir / f"{report_id}.json"
            write_eval_report(enriched, target_path)
            self._prune_old_reports(keep_path=target_path)
            return report_id

    def run_sync_or_start_job(
        self,
        *,
        layer: str,
        split: str = "all",
        retry_errors: int = 0,
        use_judge: bool = False,
        concurrency: int = 1,
        request_delay_seconds: float = 0.0,
    ) -> tuple[str | None, dict[str, Any] | None]:
        """Run deterministic synchronously; launch retrieval/e2e in a background daemon thread."""
        if layer not in {"deterministic", "retrieval", "e2e"}:
            raise ValueError(f"Unsupported layer: {layer}")
        if split not in {"all", "dev", "holdout"}:
            raise ValueError(f"Unsupported split: {split}")

        cases, _ = self.load_merged_cases(split=split)
        if layer == "deterministic":
            with self._lock:
                if self._running_job is not None and self._running_job.get("status") == "running":
                    raise RuntimeError("已有评测任务正在运行，请等待完成后再发起新任务。")
            with override_log_store(None):
                summary = run_deterministic_eval(
                    cases,
                    corpus_dir=self.corpus_dir,
                    dynamic_corpus_dir=self.dynamic_corpus_dir,
                    dynamic_presets_dir=self.dynamic_presets_dir,
                    filter_rule_catalog=self._load_active_filter_catalog(),
                )
            report = summary.to_dict()
            report_id = self._save_report_with_meta(report, layer=layer, split=split)
            with self._lock:
                self._last_finished_report_id = report_id
                if self._running_job is not None and self._running_job.get("status") == "failed":
                    self._running_job = None
            return report_id, None

        expected_total = (
            sum(1 for c in cases if c.expected_action == "answer" and c.evidence_refs)
            if layer == "retrieval"
            else len(cases)
        )

        with self._lock:
            if self._running_job is not None and self._running_job.get("status") == "running":
                raise RuntimeError("已有评测任务正在运行，请等待完成后再发起新任务。")
            now_utc8 = datetime.now(_UTC8)
            job_id = f"job-{now_utc8.strftime('%H%M%S')}"
            job_info: dict[str, Any] = {
                "job_id": job_id,
                "layer": layer,
                "split": split,
                "total_cases": expected_total,
                "completed": 0,
                "pct": 0.0,
                "passed": 0,
                "failed": 0,
                "infra_errors": 0,
                "elapsed_seconds": 0.0,
                "eta_seconds": None,
                "current_case_id": "",
                "current_question": "",
                "last_status": "",
                "last_stage_path": "",
                "last_duration_ms": None,
                "recent_events": [],
                "started_at_utc8": now_utc8.strftime("%Y-%m-%d %H:%M:%S"),
                "status": "running",
                "error": "",
            }
            self._running_job = job_info

        def _on_progress(prog: Mapping[str, Any]) -> None:
            completed = int(prog.get("completed") or 0)
            total = max(0, int(prog.get("total") or expected_total))
            elapsed = float(prog.get("elapsed_seconds") or 0.0)
            pct = round((completed / total) * 100.0, 1) if total > 0 else 0.0
            eta: float | None = None
            if completed > 0 and total > completed and elapsed > 0:
                eta = round((elapsed / completed) * (total - completed), 1)
            cid = str(prog.get("current_case_id") or "")
            cq = str(prog.get("current_question") or "")
            lstatus = str(prog.get("last_status") or "")
            lstage = str(prog.get("last_stage_path") or "")
            lms = prog.get("last_duration_ms")
            with self._lock:
                if self._running_job is None or self._running_job.get("job_id") != job_id:
                    return
                recent = list(self._running_job.get("recent_events") or [])
                if cid:
                    recent.insert(
                        0,
                        {
                            "case_id": cid,
                            "question": cq,
                            "status": lstatus,
                            "stage_path": lstage,
                            "duration_ms": lms,
                        },
                    )
                    recent = recent[:8]
                self._running_job.update(
                    {
                        "total_cases": total,
                        "completed": completed,
                        "pct": pct,
                        "passed": int(prog.get("passed") or 0),
                        "failed": int(prog.get("failed") or 0),
                        "infra_errors": int(prog.get("infra_errors") or 0),
                        "elapsed_seconds": round(elapsed, 1),
                        "eta_seconds": eta,
                        "current_case_id": cid,
                        "current_question": cq,
                        "last_status": lstatus,
                        "last_stage_path": lstage,
                        "last_duration_ms": lms,
                        "recent_events": recent,
                    }
                )

        def _worker() -> None:
            try:
                with override_log_store(None):
                    env_map = self._active_env()
                    active_idx = self.active_index_dir()
                    if layer == "retrieval":
                        report = run_retrieval_eval(
                            cases,
                            index_dir=active_idx,
                            env=env_map,
                            model_router=self.model_router,
                            retry_errors=max(0, min(2, int(retry_errors))),
                            request_delay_seconds=max(0.0, min(5.0, float(request_delay_seconds))),
                            on_progress=_on_progress,
                        )
                    else:
                        report = run_e2e_eval(
                            cases,
                            corpus_dir=self.corpus_dir,
                            index_dir=active_idx,
                            env=env_map,
                            dynamic_corpus_dir=self.dynamic_corpus_dir,
                            dynamic_presets_dir=self.dynamic_presets_dir,
                            templates_dir=self.templates_dir,
                            filters_dir=self.filters_dir,
                            prompts_dir=self.prompts_dir,
                            policies_dir=self.policies_dir,
                            filter_rule_catalog=self._load_active_filter_catalog(),
                            prompt_catalog=self._load_active_prompt_catalog(),
                            policy_catalog=self._load_active_policy_catalog(),
                            concurrency=max(1, min(4, int(concurrency))),
                            retry_errors=max(0, min(2, int(retry_errors))),
                            request_delay_seconds=max(0.0, min(5.0, float(request_delay_seconds))),
                            use_judge=bool(use_judge),
                            model_router=self.model_router,
                            on_progress=_on_progress,
                        )
                    report_id = self._save_report_with_meta(report, layer=layer, split=split)
                    with self._lock:
                        self._last_finished_report_id = report_id
                        if self._running_job is not None and self._running_job.get("job_id") == job_id:
                            self._running_job = None
            except Exception as exc:
                with self._lock:
                    if self._running_job is not None and self._running_job.get("job_id") == job_id:
                        self._running_job = {
                            **self._running_job,
                            "status": "failed",
                            "error": _safe_eval_error(exc),
                        }
            finally:
                with self._lock:
                    if (
                        self._running_job is not None
                        and self._running_job.get("job_id") == job_id
                        and self._running_job.get("status") == "running"
                    ):
                        self._running_job = {
                            **self._running_job,
                            "status": "failed",
                            "error": "评测后台任务异常中断",
                        }

        thread = threading.Thread(target=_worker, name=f"eval-{job_id}", daemon=True)
        try:
            thread.start()
        except BaseException:
            with self._lock:
                if self._running_job is not None and self._running_job.get("job_id") == job_id:
                    self._running_job = None
            raise
        return None, dict(job_info)

    def run_sandbox_probe(
        self,
        *,
        question: str,
        msg_type: str = "text",
        event: str = "",
        fixture: EvalFixture | None = None,
        decision_client: Any | None = None,
        knowledge_responder: Any | None = None,
    ) -> dict[str, Any]:
        """Run one isolated single-question sandbox trace (zero prod DB writes, zero WeChat sends)."""
        started = time.perf_counter()
        active_filter_catalog = self._load_active_filter_catalog()
        decision = classify_message(
            msg_type,
            question,
            event,
            rule_catalog=active_filter_catalog,
        )
        active_fixture = fixture if fixture is not None else EvalFixture()
        base: dict[str, Any] = {
            "question": question,
            "msg_type": msg_type,
            "event": event,
            "fixture_kind": active_fixture.kind or "none",
            "filter_category": decision.category,
            "filter_reason": decision.reason,
            "stage_path": f"filter_{decision.category}",
            "decision_route": "skipped",
            "decision_error_code": "",
            "tier2_error_code": "",
            "decision_preset_id": "",
            "decision_confidence": None,
            "decision_duration_ms": None,
            "preset_id": "",
            "source_url": "",
            "section_title": "",
            "reply_text": "",
            "create_staff_todo": decision.category == "emergency",
            "error": "",
        }
        if decision.category != "question":
            base["total_ms"] = int(round((time.perf_counter() - started) * 1000))
            return base

        env_map = self._active_env()
        with override_log_store(None):
            try:
                active_static_presets, active_dynamic_presets = resolve_active_presets_dirs(
                    self.corpus_dir, self.dynamic_presets_dir
                )
                preset_catalog = PresetCatalog.from_corpus_dirs(
                    active_static_presets, active_dynamic_presets
                )
                active_prompt_catalog = self._load_active_prompt_catalog()
                active_policy_catalog = self._load_active_policy_catalog()
                dc = decision_client
                if dc is None and self.model_router is None:
                    dc = _maybe_build_decision_client(env_map)
                kr = knowledge_responder
                active_idx = self.active_index_dir()
                if kr is None:
                    kr = _maybe_build_knowledge_responder(
                        index_dir=active_idx,
                        env=env_map,
                        model_router=self.model_router,
                        prompt_catalog_getter=(
                            (lambda: active_prompt_catalog)
                            if active_prompt_catalog is not None
                            else None
                        ),
                        policy_catalog_getter=(
                            (lambda: active_policy_catalog)
                            if active_policy_catalog is not None
                            else None
                        ),
                    )

                with tempfile.TemporaryDirectory(prefix="eval-sandbox-") as tmp:
                    store = SupportStore(
                        Path(tmp) / "sandbox.db",
                        merge_enabled=False,
                        filter_rules_getter=(
                            (lambda: active_filter_catalog)
                            if active_filter_catalog is not None
                            else None
                        ),
                    )
                    try:
                        account_id = "sandbox_acc"
                        reader_id = "sandbox_reader"
                        _seed_case_fixture(
                            store,
                            account_id=account_id,
                            reader_id=reader_id,
                            fixture=active_fixture,
                        )

                        responder = SupportResponder(
                            store=store,
                            preset_catalog=preset_catalog,
                            decision_client=dc,
                            model_router=self.model_router,
                            knowledge_responder=kr,
                            clarify_generator=(kr.generate_clarify_question if kr is not None else None),
                            corpus_dir=self.corpus_dir,
                            dynamic_corpus_dir=self.dynamic_corpus_dir,
                            dynamic_presets_dir=self.dynamic_presets_dir,
                            templates_dir=self.templates_dir,
                            filters_dir=self.filters_dir,
                            prompts_dir=self.prompts_dir,
                            policies_dir=self.policies_dir,
                            filter_rule_catalog=active_filter_catalog,
                            prompt_catalog=active_prompt_catalog,
                            policy_catalog=active_policy_catalog,
                            runtime_index_dir=self.runtime_index_dir,
                        )
                        now = time.time()
                        batch = BatchSnapshot(
                            batch_id=1,
                            account_id=account_id,
                            reader_id=reader_id,
                            status="flushed",
                            first_received_at_epoch=now,
                            last_received_at_epoch=now,
                            quiet_deadline_epoch=now,
                            max_deadline_epoch=now,
                            flush_at_epoch=now,
                            message_count=1,
                            merged_text=decision.normalized_text or question,
                            flushed_at_epoch=now,
                            route_stage="ready_for_triage",
                            staff_case_id=None,
                        )
                        outcome = FlushOutcome(
                            batch=batch,
                            event_seqs=(1,),
                            route_stage="ready_for_triage",
                        )
                        plan = asyncio.run(responder.triage(outcome))
                    finally:
                        store.close()
                    base.update(
                        {
                            "stage_path": plan.stage_path,
                            "decision_route": plan.decision_route,
                            "decision_error_code": plan.decision_error_code,
                            "tier2_error_code": plan.tier2_error_code,
                            "decision_preset_id": plan.decision_preset_id,
                            "decision_confidence": plan.decision_confidence,
                            "decision_duration_ms": plan.decision_duration_ms,
                            "preset_id": plan.preset_id,
                            "source_url": plan.source_url,
                            "section_title": plan.section_title,
                            "reply_text": plan.reply_text,
                            "create_staff_todo": bool(plan.create_staff_todo),
                        }
                    )
            except Exception as exc:
                base["error"] = _safe_eval_error(exc)
        base["total_ms"] = int(round((time.perf_counter() - started) * 1000))
        return base

    def scan_candidates(
        self,
        *,
        days: int = 7,
        limit: int = 100,
        min_confidence: float = 0.75,
    ) -> dict[str, Any]:
        """Run read-only redacted candidate scan against production SQLite and cache to runtime dir."""
        if self.db_path is None or not self.db_path.is_file():
            raise FileNotFoundError("未找到可读的 SQLite 运行数据库")
        self._ensure_dirs()
        return export_eval_candidates(
            db_path=self.db_path,
            out_path=self.candidates_path,
            days=max(1, min(90, int(days))),
            limit=max(1, min(300, int(limit))),
            min_confidence_threshold=max(0.0, min(1.0, float(min_confidence))),
            policy_catalog=self._load_active_policy_catalog(),
        )

    def load_cached_candidates(self) -> list[dict[str, Any]]:
        if not self.candidates_path.is_file():
            return []
        items: list[dict[str, Any]] = []
        for raw in self.candidates_path.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
                if isinstance(obj, dict):
                    items.append(obj)
            except json.JSONDecodeError:
                continue
        return items
