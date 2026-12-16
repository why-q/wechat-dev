"""Runtime evaluation workspace manager for `/dashboard/eval` (Plan A overlay, reports, sandbox probe, async jobs)."""

from __future__ import annotations

from _thread import RLock
import asyncio
from datetime import datetime, timedelta, timezone
import fcntl
import json
import os
from pathlib import Path
import re
import tempfile
import threading
import time
from typing import Any, Mapping
from uuid import uuid4
from weakref import WeakValueDictionary

from .assets_migration import (
    EVAL_CASES_FILENAME,
    resolve_active_eval_cases_path,
    resolve_active_presets_dirs,
)
from .db import BatchSnapshot, FlushOutcome, SupportStore
from .eval_export import export_eval_candidates
from .eval_runner import (
    MAX_EVAL_CONCURRENCY,
    MAX_EVAL_RETRY_ERRORS,
    _maybe_build_decision_client,
    _maybe_build_knowledge_responder,
    _safe_error_tag,
    _seed_case_fixture,
    load_env_map,
    run_e2e_eval,
    run_retrieval_eval,
    write_eval_report,
    _reserve_eval_report_path,
)
from .eval_schema import (
    DEFAULT_EVAL_CASES_PATH,
    EvalCase,
    EvalFixture,
    eval_case_to_dict,
    load_eval_cases,
    run_deterministic_eval,
    serialize_eval_cases_jsonl,
    validate_eval_cases,
    validated_eval_cases_for_split,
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
_JOB_CHECKPOINT_FIELDS = (
    "job_id", "layer", "split", "started_at_utc8", "status", "interrupted", "report_id",
    "total_cases", "completed", "pct", "passed", "failed", "infra_errors", "elapsed_seconds",
)
_CASE_BANK_LOCKS: WeakValueDictionary[Path, RLock] = WeakValueDictionary()
_CASE_BANK_LOCKS_GUARD = threading.Lock()


def eval_case_bank_lock(eval_dir: Path) -> RLock:
    """Share a runtime case bank's lock across workspaces and backup restores."""
    key = eval_dir.resolve()
    with _CASE_BANK_LOCKS_GUARD:
        lock = _CASE_BANK_LOCKS.get(key)
        if lock is None:
            lock = _CASE_BANK_LOCKS[key] = RLock()
        return lock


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


class EvalWorkspace:
    """Manages unified runtime evaluation cases, reports, sandbox probe, and async runs."""

    def __init__(
        self,
        *,
        static_cases_path: Path = DEFAULT_EVAL_CASES_PATH,
        runtime_dir: Path,
        corpus_dir: Path,
        index_dir: Path,
        dynamic_corpus_dir: Path | None = None,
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
        self.case_bank_lock = eval_case_bank_lock(self.runtime_dir)
        self._lock = threading.RLock()
        self._job_path = self.runtime_dir / ".job.json"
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
    def cases_path(self) -> Path:
        return self.runtime_dir / EVAL_CASES_FILENAME

    def active_cases_path(self) -> Path:
        return resolve_active_eval_cases_path(self.static_cases_path, self.runtime_dir)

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

    def load_cases(self, *, split: str = "all") -> list[EvalCase]:
        """Load unified runtime cases (falling back to read-only seed only before seeded)."""
        with self.case_bank_lock:
            path = self.active_cases_path()
            return load_eval_cases(path, split=split) if path.is_file() else []

    def save_case(self, case: EvalCase) -> None:
        """Validate and atomically persist an added or updated EvalCase to unified cases.jsonl."""
        with self.case_bank_lock:
            self._ensure_dirs()
            updated = self.load_cases(split="all")
            for idx, item in enumerate(updated):
                if item.case_id == case.case_id:
                    updated[idx] = case
                    break
            else:
                updated.append(case)

            validation = validate_eval_cases(
                updated,
                corpus_dir=self.corpus_dir,
                dynamic_corpus_dir=self.dynamic_corpus_dir,
                dynamic_presets_dir=self.dynamic_presets_dir,
            )
            if not validation.ok:
                raise ValueError("；".join(validation.errors[:3]))

            atomic_write_text(
                self.cases_path,
                serialize_eval_cases_jsonl(updated),
                mode=0o600,
                dir_mode=0o700,
            )

    def delete_case(self, case_id: str) -> bool:
        """Remove a case by case_id from unified runtime cases.jsonl."""
        clean_id = (case_id or "").strip()
        if not clean_id:
            return False
        with self.case_bank_lock:
            current = self.load_cases(split="all")
            kept = [item for item in current if item.case_id != clean_id]
            if len(kept) == len(current):
                return False
            self._ensure_dirs()
            atomic_write_text(
                self.cases_path,
                serialize_eval_cases_jsonl(kept),
                mode=0o600,
                dir_mode=0o700,
            )
            return True

    def export_cases_jsonl(self) -> str:
        """Return canonical JSONL serialization of the active case bank."""
        return serialize_eval_cases_jsonl(self.load_cases(split="all"))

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

    def _try_job_lock(self) -> int | None:
        # The directory inode stays stable while the checkpoint is replaced atomically.
        fd = os.open(self.runtime_dir, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BaseException as exc:
            os.close(fd)
            if isinstance(exc, BlockingIOError):
                return None
            raise
        return fd

    def _read_job_checkpoint(self) -> dict[str, Any] | None:
        try:
            job = json.loads(self._job_path.read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError):
            return None
        return job if isinstance(job, dict) else None

    def _save_job_checkpoint(self, job: Mapping[str, Any]) -> None:
        checkpoint = {key: job[key] for key in _JOB_CHECKPOINT_FIELDS if key in job}
        atomic_write_text(self._job_path, json.dumps(checkpoint))

    def _recover_job_checkpoint(self) -> dict[str, Any] | None:
        job = self._read_job_checkpoint()
        if job is None or job.get("status") != "running":
            return job
        report_id = job.get("report_id")
        report = self.load_report(report_id) if report_id else None
        if report and report.get("job_id") == job["job_id"]:
            self._job_path.unlink()
            return None
        # The existing poller treats failed jobs as terminal and opens the runs page.
        job.update(status="failed", interrupted=True)
        self._save_job_checkpoint(job)
        return job

    def get_running_job(self) -> dict[str, Any] | None:
        with self._lock:
            live = self._running_job
            if live is not None and live.get("status") == "running":
                return {**live, "recent_events": [dict(ev) for ev in live.get("recent_events", [])]}
            job = self._read_job_checkpoint()
            if job and job.get("status") == "running":
                fd = self._try_job_lock()
                if fd is not None:
                    try:
                        job = self._recover_job_checkpoint()
                    finally:
                        os.close(fd)
            if job and live is not None and live["job_id"] == job.get("job_id"):
                return {**live, "recent_events": [dict(ev) for ev in live.get("recent_events", [])]}
            return job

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

    def _save_report_with_meta(
        self, report: dict[str, Any], *, layer: str, split: str, job: dict[str, Any] | None = None,
    ) -> str:
        with self._lock:
            self._ensure_dirs()
            now_utc8 = datetime.now(_UTC8)
            stamp = now_utc8.strftime("%Y%m%d-%H%M%S")
            base_id = f"{stamp}-{split}-{layer}"
            with _reserve_eval_report_path(self.reports_dir, base_id) as target_path:
                report_id = target_path.stem
                enriched = dict(report)
                enriched["report_id"] = report_id
                enriched["split"] = split
                enriched["created_at_utc8"] = now_utc8.strftime("%Y-%m-%d %H:%M:%S")
                if job is not None:
                    # Match the committed report even if the process dies before clearing the checkpoint.
                    job["report_id"] = report_id
                    self._save_job_checkpoint(job)
                    enriched["job_id"] = job["job_id"]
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

        bank_cases = self.load_cases()
        if layer == "deterministic":
            with self._lock:
                job = self.get_running_job()
                if job and job.get("status") == "running":
                    raise RuntimeError("已有评测任务正在运行，请等待完成后再发起新任务。")
            with override_log_store(None):
                summary = run_deterministic_eval(
                    bank_cases,
                    corpus_dir=self.corpus_dir,
                    dynamic_corpus_dir=self.dynamic_corpus_dir,
                    dynamic_presets_dir=self.dynamic_presets_dir,
                    filter_rule_catalog=self._load_active_filter_catalog(),
                    split=split,
                )
            report = summary.to_dict()
            report_id = self._save_report_with_meta(report, layer=layer, split=split)
            with self._lock:
                self._last_finished_report_id = report_id
                fd = self._try_job_lock()
                if fd is not None:
                    try:
                        job = self._read_job_checkpoint()
                        if job and job.get("status") == "failed" and not job.get("interrupted"):
                            self._job_path.unlink()
                            self._running_job = None
                    finally:
                        os.close(fd)
            return report_id, None

        expected_total = sum(
            1 for case in bank_cases
            if (split == "all" or case.split == split)
            and (layer == "e2e" or (case.expected_action == "answer" and case.evidence_refs))
        )

        job_id = f"job-{uuid4().hex}"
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
            "started_at_utc8": datetime.now(_UTC8).strftime("%Y-%m-%d %H:%M:%S"),
            "status": "running",
            "error": "",
        }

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
                self._save_job_checkpoint(job_info)

        def _worker() -> None:
            report_id = None
            error = "评测后台任务异常中断"
            try:
                with override_log_store(None):
                    cases = validated_eval_cases_for_split(
                        bank_cases,
                        corpus_dir=self.corpus_dir,
                        dynamic_corpus_dir=self.dynamic_corpus_dir,
                        dynamic_presets_dir=self.dynamic_presets_dir,
                        split=split,
                    )
                    env_map = self._active_env()
                    active_idx = self.active_index_dir()
                    if layer == "retrieval":
                        report = run_retrieval_eval(
                            cases,
                            index_dir=active_idx,
                            env=env_map,
                            model_router=self.model_router,
                            retry_errors=max(0, min(MAX_EVAL_RETRY_ERRORS, int(retry_errors))),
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
                            concurrency=max(1, min(MAX_EVAL_CONCURRENCY, int(concurrency))),
                            retry_errors=max(0, min(MAX_EVAL_RETRY_ERRORS, int(retry_errors))),
                            request_delay_seconds=max(0.0, min(5.0, float(request_delay_seconds))),
                            use_judge=bool(use_judge),
                            model_router=self.model_router,
                            on_progress=_on_progress,
                        )
                    report_id = self._save_report_with_meta(report, layer=layer, split=split, job=job_info)
            except Exception as exc:
                error = _safe_eval_error(exc)
            finally:
                with self._lock:
                    try:
                        if report_id is None:
                            job_info.update(status="failed", error=error)
                            self._save_job_checkpoint(job_info)
                        else:
                            self._last_finished_report_id = report_id
                            self._running_job = None
                            self._job_path.unlink()
                    finally:
                        os.close(job_fd)

        thread = threading.Thread(target=_worker, name=f"eval-{job_id}", daemon=True)
        with self._lock:
            self.runtime_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            job_fd = self._try_job_lock()
            if job_fd is None:
                raise RuntimeError("已有评测任务正在运行，请等待完成后再发起新任务。")
            try:
                self._save_job_checkpoint(job_info)
                self._running_job = job_info
                thread.start()
            except BaseException:
                try:
                    if self._running_job is job_info:
                        self._running_job = None
                        self._job_path.unlink()
                finally:
                    os.close(job_fd)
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
        with self.candidates_path.open(encoding="utf-8") as source:
            for raw in source:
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
