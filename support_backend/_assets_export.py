"""Static data and helpers for assets migration."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from contextlib import contextmanager
import fcntl
import os
from pathlib import Path
from ._assets_state import (
    _create_asset_file,
    _ensure_dir,
    _list_matching_files,
    _normalize_categories,
)

@contextmanager
def _empty_export_directory(path: Path) -> Iterator[None]:
    if path.is_symlink():
        raise ValueError(f"Export target is a symlink: {path}. Choose a new or empty directory.")
    _ensure_dir(path, 0o755)
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        with os.scandir(fd) as entries:
            if next(entries, None) is not None:
                raise ValueError(f"Export target is not empty: {path}. Choose a new or empty directory.")
        yield
    finally:
        os.close(fd)

def export_runtime_assets(
    *,
    runtime_root: Path,
    target_dir: Path,
    dynamic_corpus_dir: Path | None = None,
    dynamic_presets_dir: Path | None = None,
    templates_dir: Path | None = None,
    filters_dir: Path | None = None,
    prompts_dir: Path | None = None,
    policies_dir: Path | None = None,
    eval_dir: Path | None = None,
    categories: Sequence[str] | None = None,
) -> dict[str, list[Path]]:
    """Export a runtime asset snapshot into a new or empty ``target_dir``."""
    root = Path(runtime_root)
    dst_root = Path(target_dir)
    requested = _normalize_categories(categories)

    src_by_cat = {
        "corpus": Path(dynamic_corpus_dir) if dynamic_corpus_dir is not None else root / "corpus",
        "presets": Path(dynamic_presets_dir) if dynamic_presets_dir is not None else root / "presets",
        "templates": Path(templates_dir) if templates_dir is not None else root / "templates",
        "filters": Path(filters_dir) if filters_dir is not None else root / "filters",
        "prompts": Path(prompts_dir) if prompts_dir is not None else root / "prompts",
        "policies": Path(policies_dir) if policies_dir is not None else root / "policies",
        "eval": Path(eval_dir) if eval_dir is not None else root / "eval",
    }

    exported: dict[str, list[Path]] = {}
    with _empty_export_directory(dst_root):
        for cat in requested:
            dst_dir = dst_root / cat
            written: list[Path] = []
            files = _list_matching_files(src_by_cat[cat], cat)
            if files:
                dst_dir.mkdir(mode=0o755)
                dst_dir.chmod(0o755)
            for src_file in files:
                content = src_file.read_text(encoding="utf-8")
                dst_file = dst_dir / src_file.name
                if not _create_asset_file(dst_file, content, mode=0o644, dir_mode=0o755):
                    raise FileExistsError(f"Export would overwrite an existing file: {dst_file}")
                written.append(dst_file)
            exported[cat] = written
    return exported
