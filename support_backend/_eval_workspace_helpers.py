"""Static data and helpers for eval workspace."""

from __future__ import annotations

from datetime import timedelta, timezone
import os
from pathlib import Path
import re
from .assets_migration import EVAL_CASES_FILENAME
from .eval_runner import _safe_error_tag
from .eval_schema import DEFAULT_EVAL_CASES_PATH

_UTC8 = timezone(timedelta(hours=8))

_SAFE_ID_RE = re.compile(r"^[a-zA-Z0-9_.-]{1,120}$")

_REPORT_SUFFIX_RE = re.compile(r"^(.*)-(\d+)$")

DEFAULT_MAX_REPORTS = 100

_JOB_CHECKPOINT_FIELDS = (
    "job_id", "layer", "split", "started_at_utc8", "status", "interrupted", "report_id",
    "total_cases", "completed", "pct", "passed", "failed", "infra_errors", "elapsed_seconds",
)

def eval_seed_cases_path() -> Path:
    """Select the dashboard's initial bank before a runtime bank exists."""
    explicit = os.environ.get("SUPPORT_EVAL_CASES_PATH", "").strip()
    if explicit and Path(explicit).is_file():
        return Path(explicit)
    seed_dir = os.environ.get("SUPPORT_SEED_ASSETS_DIR", "").strip()
    if seed_dir:
        candidate = Path(seed_dir) / "eval" / EVAL_CASES_FILENAME
        if candidate.is_file():
            return candidate
    return DEFAULT_EVAL_CASES_PATH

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
