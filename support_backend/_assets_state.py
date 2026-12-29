"""Static data and helpers for assets migration."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import timedelta, timezone
import fcntl
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import threading
from typing import Any
from .shared import FRONTMATTER_RE, atomic_write_text

SEED_STATE_FILENAME = ".seed-state.json"

EVAL_CASES_FILENAME = "cases.jsonl"

ASSET_CATEGORIES: tuple[str, ...] = (
    "corpus",
    "presets",
    "templates",
    "filters",
    "prompts",
    "policies",
    "eval",
)

_UTC_PLUS_8 = timezone(timedelta(hours=8))

_SEED_STATE_LOCK = threading.Lock()

def _ensure_dir(path: Path, mode: int) -> None:
    existed = path.exists()
    path.mkdir(parents=True, exist_ok=True)
    if not existed:
        try:
            os.chmod(path, mode)
        except OSError:
            pass

@contextmanager
def _lock_seed_migration(root: Path, dir_mode: int) -> Iterator[None]:
    _ensure_dir(root, dir_mode)
    # Keep this lock separate from the index and log locks on directory inodes.
    fd = os.open(root / ".seed-migration.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)

def _create_asset_file(target: Path, content: str, *, mode: int, dir_mode: int) -> bool:
    _ensure_dir(target.parent, dir_mode)
    with tempfile.TemporaryDirectory(dir=target.parent, prefix=".seed-") as staging:
        staged = Path(staging) / target.name
        atomic_write_text(staged, content, mode=mode, dir_mode=dir_mode)
        try:
            os.link(staged, target)
        except FileExistsError:
            return False
    return True

def _normalize_categories(categories: Sequence[str] | None) -> tuple[str, ...]:
    if categories is None:
        return ASSET_CATEGORIES
    normalized: list[str] = []
    seen: set[str] = set()
    for raw in categories:
        cat = str(raw or "").strip().lower()
        if cat not in ASSET_CATEGORIES:
            raise ValueError(f"Unknown asset category: {raw!r}")
        if cat not in seen:
            seen.add(cat)
            normalized.append(cat)
    return tuple(normalized)

def _is_corpus_markdown(path: Path) -> bool:
    return (
        not path.is_symlink()
        and path.is_file()
        and path.suffix.lower() == ".md"
        and (path.name.startswith("0.") or path.name.startswith("9."))
    )

def _is_preset_markdown(path: Path) -> bool:
    return (
        not path.is_symlink()
        and path.is_file()
        and path.suffix.lower() == ".md"
        and path.name.startswith("1.")
    )

def _is_plain_markdown(path: Path) -> bool:
    return not path.is_symlink() and path.is_file() and path.suffix.lower() == ".md"

def _is_eval_cases_file(path: Path) -> bool:
    return not path.is_symlink() and path.is_file() and path.name == EVAL_CASES_FILENAME

def _list_matching_files(directory: Path, category: str) -> list[Path]:
    if not directory.is_dir():
        return []
    predicate = {
        "corpus": _is_corpus_markdown,
        "presets": _is_preset_markdown,
        "templates": _is_plain_markdown,
        "filters": _is_plain_markdown,
        "prompts": _is_plain_markdown,
        "policies": _is_plain_markdown,
        "eval": _is_eval_cases_file,
    }[category]
    return [path for path in sorted(directory.iterdir()) if predicate(path)]

def _replace_markdown_body_preserving_frontmatter(raw_markdown: str, new_body: str) -> str:
    """Replace the Markdown body of a document while keeping YAML frontmatter bytes intact."""
    normalized = raw_markdown.lstrip("\ufeff")
    clean_body = str(new_body).strip()
    match = FRONTMATTER_RE.match(normalized)
    if match is None:
        return f"{clean_body}\n" if clean_body else ""
    header = normalized[: match.end()]
    if not header.endswith("\n"):
        header += "\n"
    remainder = normalized[match.end() :]
    separator = "\n" if remainder.startswith(("\n", "\r\n")) else ""
    if clean_body:
        return f"{header}{separator}{clean_body}\n"
    return header

def read_seed_state(runtime_root: Path) -> dict[str, Any]:
    """Parse seed state, returning ``{}`` only when its file is missing."""
    state_path = Path(runtime_root) / SEED_STATE_FILENAME
    if state_path.is_symlink():
        raise ValueError(f"Refusing to read seed state through symlink: {state_path}")
    try:
        parsed = json.loads(state_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"Invalid seed state file: {state_path}") from exc
    if not isinstance(parsed, dict):
        raise ValueError(f"Invalid seed state format: {state_path}")
    return parsed

def is_category_seeded(runtime_root: Path | None, category: str) -> bool:
    """Return True iff ``seeded_categories[category]["seeded"]`` is explicitly ``True``."""
    if runtime_root is None:
        return False
    clean_cat = str(category or "").strip()
    if not clean_cat:
        return False
    state = read_seed_state(Path(runtime_root))
    seeded_categories = state.get("seeded_categories")
    if not isinstance(seeded_categories, dict):
        return False
    entry = seeded_categories.get(clean_cat)
    return isinstance(entry, dict) and entry.get("seeded") is True

def uses_external_seed_state(root: Path, directory: Path, category: str) -> bool:
    return directory != root and directory.parent != root and category in {"corpus", "presets", "eval"}

def _asset_seeded(directory: Path, category: str, runtime_root: Path | None) -> bool:
    if runtime_root is not None:
        return is_category_seeded(runtime_root, category)
    return is_category_seeded(directory.parent, category) or is_category_seeded(directory, category)

def resolve_runtime_root(
    *,
    dynamic_corpus_dir: Path | None = None,
    dynamic_presets_dir: Path | None = None,
    templates_dir: Path | None = None,
    filters_dir: Path | None = None,
    prompts_dir: Path | None = None,
    policies_dir: Path | None = None,
    eval_dir: Path | None = None,
    db_path: Path | None = None,
) -> Path | None:
    """Resolve the shared writable runtime root from DB path or any runtime asset subdir."""
    if db_path is not None:
        return Path(db_path).parent
    for candidate in (
        dynamic_corpus_dir,
        dynamic_presets_dir,
        templates_dir,
        filters_dir,
        prompts_dir,
        policies_dir,
        eval_dir,
    ):
        if candidate is not None:
            return Path(candidate).parent
    return None

def resolve_active_eval_cases_path(
    seed_cases_path: Path,
    eval_dir: Path | None,
    *,
    runtime_root: Path | None = None,
) -> Path:
    """Return runtime ``eval/cases.jsonl`` once seeded or present, else ``seed_cases_path``."""
    if eval_dir is not None:
        ev_dir = Path(eval_dir)
        runtime_file = ev_dir / EVAL_CASES_FILENAME
        if runtime_file.is_file() or _asset_seeded(ev_dir, "eval", runtime_root):
            return runtime_file
    return Path(seed_cases_path)

def resolve_active_corpus_dirs(
    static_corpus_dir: Path,
    dynamic_corpus_dir: Path | None,
    *,
    runtime_root: Path | None = None,
) -> tuple[Path, Path | None]:
    """Return ``(dynamic_corpus_dir, None)`` once seeded, else ``(static_corpus_dir, dynamic_corpus_dir)``."""
    static_path = Path(static_corpus_dir)
    if dynamic_corpus_dir is not None:
        dyn_path = Path(dynamic_corpus_dir)
        if _asset_seeded(dyn_path, "corpus", runtime_root):
            return (dyn_path, None)
        return (static_path, dyn_path)
    return (static_path, None)

def resolve_active_presets_dirs(
    static_corpus_dir: Path | None,
    dynamic_presets_dir: Path | None,
    *,
    runtime_root: Path | None = None,
) -> tuple[Path | None, Path | None]:
    """Return ``(None, dynamic_presets_dir)`` once seeded, else ``(static_corpus_dir, dynamic_presets_dir)``."""
    static_path = Path(static_corpus_dir) if static_corpus_dir is not None else None
    dyn_path = Path(dynamic_presets_dir) if dynamic_presets_dir is not None else None
    if dyn_path is not None:
        if _asset_seeded(dyn_path, "presets", runtime_root):
            return (None, dyn_path)
    return (static_path, dyn_path)

def _read_sqlite_builtin_overrides(db_path: Path | None) -> dict[str, str]:
    """Read non-empty ``builtin_template_overrides`` rows from SQLite in read-only mode."""
    if db_path is None:
        return {}
    path = Path(db_path)
    if path.is_symlink() or not path.is_file():
        return {}
    conn: sqlite3.Connection | None = None
    try:
        uri = f"{path.resolve().as_uri()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=5.0)
        table_row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'builtin_template_overrides'"
        ).fetchone()
        if table_row is None:
            return {}
        rows = conn.execute(
            "SELECT template_id, body FROM builtin_template_overrides"
        ).fetchall()
        overrides: dict[str, str] = {}
        for template_id, body in rows:
            if isinstance(template_id, str) and template_id.strip() and isinstance(body, str) and body.strip():
                overrides[template_id.strip()] = body.strip()
        return overrides
    except (sqlite3.Error, OSError):
        return {}
    finally:
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass
