"""Idempotent runtime asset seeding, seed-state tracking, and export helpers.

Migrates static/seed Markdown assets into a single writable runtime directory
(e.g. ``/var/lib/private/wechat-relay/``) with per-category state tracked in
``.seed-state.json`` so user-deleted files are never resurrected across restarts.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager, nullcontext
from datetime import datetime, timedelta, timezone
import fcntl
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import threading
from typing import Any

from .presets import (
    _extract_preset_id,
    _preset_document,
    render_preset_markdown,
    safe_preset_filename,
    split_frontmatter,
)
from .shared import FRONTMATTER_RE, atomic_write_text

from ._assets_state import (
    ASSET_CATEGORIES,
    EVAL_CASES_FILENAME,
    SEED_STATE_FILENAME,
    _SEED_STATE_LOCK,
    _UTC_PLUS_8,
    _asset_seeded,
    _create_asset_file,
    _ensure_dir,
    _is_corpus_markdown,
    _is_eval_cases_file,
    _is_plain_markdown,
    _is_preset_markdown,
    _list_matching_files,
    _lock_seed_migration,
    _normalize_categories,
    _read_sqlite_builtin_overrides,
    _replace_markdown_body_preserving_frontmatter,
    is_category_seeded,
    read_seed_state,
    resolve_active_corpus_dirs,
    resolve_active_eval_cases_path,
    resolve_active_presets_dirs,
    resolve_runtime_root,
    uses_external_seed_state,
)
from ._assets_export import (
    _empty_export_directory,
    export_runtime_assets,
)


def _now_iso() -> str:
    return datetime.now(_UTC_PLUS_8).isoformat(timespec="seconds")


def record_seeded_category(state: dict[str, Any], category: str, details: Mapping[str, Any] | None) -> None:
    """Apply the same marker to a migration or a not-yet-published restore snapshot."""
    if not isinstance(state.get("seeded_categories"), dict):
        state["seeded_categories"] = {}
    now_iso = _now_iso()
    state["seeded_categories"][category] = {**(details or {}), "seeded": True, "seeded_at": now_iso}
    state["schema_version"] = int(state.get("schema_version") or 1)
    state["updated_at"] = now_iso


def mark_category_seeded(
    runtime_root: Path,
    category: str,
    *,
    details: Mapping[str, Any] | None = None,
    file_mode: int = 0o600,
    dir_mode: int = 0o700,
) -> dict[str, Any]:
    """Atomically record ``category`` as seeded in ``<runtime_root>/.seed-state.json``."""
    root = Path(runtime_root)
    clean_cat = str(category or "").strip()
    if not clean_cat:
        raise ValueError("category must not be empty")
    state_path = root / SEED_STATE_FILENAME
    if state_path.is_symlink():
        raise ValueError(f"Refusing to write seed state through symlink: {state_path}")

    with _SEED_STATE_LOCK:
        state = read_seed_state(root)
        record_seeded_category(state, clean_cat, details)
        rendered = json.dumps(state, ensure_ascii=False, indent=2) + "\n"
        atomic_write_text(
            state_path,
            rendered,
            mode=file_mode,
            dir_mode=dir_mode,
        )
        return state


def ensure_external_seed_state(root: Path, directory: Path, category: str, *,
                               file_mode: int = 0o600, dir_mode: int = 0o700) -> None:
    """Keep a local marker for readers that only receive the asset directory."""
    if uses_external_seed_state(root, directory, category):
        if not is_category_seeded(directory, category):
            mark_category_seeded(directory, category, file_mode=file_mode, dir_mode=dir_mode)


def _migrate_corpus_category(
    *,
    root: Path,
    src_dir: Path | None,
    dst_dir: Path,
    dry_run: bool,
    file_mode: int,
    dir_mode: int,
) -> dict[str, Any]:
    copied: list[str] = []
    skipped_existing: list[str] = []
    errors: list[str] = []
    existing_count = len(_list_matching_files(dst_dir, "corpus"))

    if src_dir is None or not src_dir.is_dir():
        return {
            "already_seeded": False,
            "copied": copied,
            "skipped_existing": skipped_existing,
            "inherited_overrides": [],
            "final_count": existing_count,
            "seeded_now": False,
            "errors": errors,
        }

    for src_file in _list_matching_files(src_dir, "corpus"):
        dst_file = dst_dir / src_file.name
        if dst_file.exists() or dst_file.is_symlink():
            skipped_existing.append(src_file.name)
            continue
        try:
            content = src_file.read_text(encoding="utf-8")
            if dry_run or _create_asset_file(dst_file, content, mode=file_mode, dir_mode=dir_mode):
                copied.append(src_file.name)
            else:
                skipped_existing.append(src_file.name)
        except (OSError, UnicodeDecodeError) as exc:
            errors.append(f"{src_file.name}: {type(exc).__name__}: {exc}")

    if not dry_run:
        _ensure_dir(dst_dir, dir_mode)

    final_count = (
        existing_count + len(copied)
        if dry_run
        else len(_list_matching_files(dst_dir, "corpus"))
    )
    seeded_now = False
    if not dry_run and not errors:
        mark_category_seeded(
            root,
            "corpus",
            details={
                "copied_count": len(copied),
                "skipped_count": len(skipped_existing),
                "final_count": final_count,
            },
            file_mode=file_mode,
            dir_mode=dir_mode,
        )
        seeded_now = True

    return {
        "already_seeded": False,
        "copied": copied,
        "skipped_existing": skipped_existing,
        "inherited_overrides": [],
        "final_count": final_count,
        "seeded_now": seeded_now,
        "errors": errors,
    }


def _migrate_presets_category(
    *,
    root: Path,
    src_dir: Path | None,
    dst_dir: Path,
    dry_run: bool,
    file_mode: int,
    dir_mode: int,
) -> dict[str, Any]:
    copied: list[str] = []
    skipped_existing: list[str] = []
    errors: list[str] = []
    existing_files = _list_matching_files(dst_dir, "presets")
    existing_count = len(existing_files)

    if src_dir is None or not src_dir.is_dir():
        return {
            "already_seeded": False,
            "copied": copied,
            "skipped_existing": skipped_existing,
            "inherited_overrides": [],
            "final_count": existing_count,
            "seeded_now": False,
            "errors": errors,
        }

    existing_filenames = {path.name for path in existing_files}
    empty_filenames: set[str] = set()
    existing_preset_ids: set[str] = set()
    for existing in existing_files:
        try:
            meta, body = split_frontmatter(existing.read_text(encoding="utf-8"))
        except Exception:
            continue
        if body:
            existing_preset_ids.add(_extract_preset_id(meta, existing))
        else:
            empty_filenames.add(existing.name)

    def occupied(path: Path) -> bool:
        return path.name in existing_filenames or path.exists() or path.is_symlink()

    seed_files = _list_matching_files(src_dir, "presets")
    seed_filenames = {path.name for path in seed_files}
    for src_file in seed_files:
        dst_file = dst_dir / src_file.name
        try:
            raw = src_file.read_text(encoding="utf-8")
            meta, body = split_frontmatter(raw)
            preset_id = _extract_preset_id(meta, src_file)
        except Exception as exc:
            errors.append(f"{src_file.name}: {type(exc).__name__}: {exc}")
            continue

        if preset_id in existing_preset_ids:
            skipped_existing.append(src_file.name)
            continue

        use_alternate_path = bool(body) and dst_file.name in empty_filenames
        if use_alternate_path:
            # Keep the empty override in place and publish the seed under an unused name.
            filename_title = src_file.stem.removeprefix("1.").strip()
            index = 1
            while dst_file.name in seed_filenames or occupied(dst_file):
                dst_file = dst_dir / safe_preset_filename(f"seed-{index} {filename_title}", preset_id)
                index += 1
            if not all(isinstance(meta.get(key), str) and str(meta[key]).strip() for key in ("id", "title")):
                preset = _preset_document(meta, body, src_file, is_dynamic=False)
                raw = render_preset_markdown(
                    preset_id=preset_id,
                    title=preset.title,
                    aliases=preset.aliases,
                    applicability=preset.applicability,
                    body=body,
                )
        elif occupied(dst_file):
            skipped_existing.append(src_file.name)
            continue

        try:
            if dry_run or _create_asset_file(dst_file, raw, mode=file_mode, dir_mode=dir_mode):
                copied.append(dst_file.name)
                if body:
                    existing_preset_ids.add(preset_id)
                existing_filenames.add(dst_file.name)
            elif use_alternate_path:
                errors.append(f"{dst_file.name}: seed destination appeared during migration")
            else:
                skipped_existing.append(src_file.name)
        except OSError as exc:
            errors.append(f"{src_file.name}: {type(exc).__name__}: {exc}")

    if not dry_run:
        _ensure_dir(dst_dir, dir_mode)

    final_count = (
        existing_count + len(copied)
        if dry_run
        else len(_list_matching_files(dst_dir, "presets"))
    )
    seeded_now = False
    if not dry_run and not errors:
        mark_category_seeded(
            root,
            "presets",
            details={
                "copied_count": len(copied),
                "skipped_count": len(skipped_existing),
                "final_count": final_count,
            },
            file_mode=file_mode,
            dir_mode=dir_mode,
        )
        seeded_now = True

    return {
        "already_seeded": False,
        "copied": copied,
        "skipped_existing": skipped_existing,
        "inherited_overrides": [],
        "final_count": final_count,
        "seeded_now": seeded_now,
        "errors": errors,
    }


def _migrate_templates_category(
    *,
    root: Path,
    src_dir: Path | None,
    dst_dir: Path,
    db_path: Path | None,
    dry_run: bool,
    file_mode: int,
    dir_mode: int,
) -> dict[str, Any]:
    copied: list[str] = []
    skipped_existing: list[str] = []
    inherited_overrides: list[str] = []
    errors: list[str] = []
    existing_count = len(_list_matching_files(dst_dir, "templates"))

    if src_dir is None or not src_dir.is_dir():
        return {
            "already_seeded": False,
            "copied": copied,
            "skipped_existing": skipped_existing,
            "inherited_overrides": inherited_overrides,
            "final_count": existing_count,
            "seeded_now": False,
            "errors": errors,
        }

    overrides = _read_sqlite_builtin_overrides(db_path)

    for src_file in _list_matching_files(src_dir, "templates"):
        dst_file = dst_dir / src_file.name
        if dst_file.exists() or dst_file.is_symlink():
            skipped_existing.append(src_file.name)
            continue
        try:
            raw = src_file.read_text(encoding="utf-8")
            meta, _ = split_frontmatter(raw)
            template_id = str(meta.get("id") or "").strip()
            override_body = overrides.get(template_id, "") if template_id else ""
            if override_body:
                content = _replace_markdown_body_preserving_frontmatter(raw, override_body)
            else:
                content = raw
            if dry_run or _create_asset_file(dst_file, content, mode=file_mode, dir_mode=dir_mode):
                copied.append(src_file.name)
                if override_body:
                    inherited_overrides.append(template_id)
            else:
                skipped_existing.append(src_file.name)
        except Exception as exc:
            errors.append(f"{src_file.name}: {type(exc).__name__}: {exc}")

    if not dry_run:
        _ensure_dir(dst_dir, dir_mode)

    final_count = (
        existing_count + len(copied)
        if dry_run
        else len(_list_matching_files(dst_dir, "templates"))
    )
    seeded_now = False
    if not dry_run and not errors:
        mark_category_seeded(
            root,
            "templates",
            details={
                "copied_count": len(copied),
                "skipped_count": len(skipped_existing),
                "inherited_overrides": list(inherited_overrides),
                "final_count": final_count,
            },
            file_mode=file_mode,
            dir_mode=dir_mode,
        )
        seeded_now = True

    return {
        "already_seeded": False,
        "copied": copied,
        "skipped_existing": skipped_existing,
        "inherited_overrides": inherited_overrides,
        "final_count": final_count,
        "seeded_now": seeded_now,
        "errors": errors,
    }


def _migrate_plain_markdown_category(
    *,
    root: Path,
    category: str,
    src_dir: Path | None,
    dst_dir: Path,
    dry_run: bool,
    file_mode: int,
    dir_mode: int,
) -> dict[str, Any]:
    copied: list[str] = []
    skipped_existing: list[str] = []
    errors: list[str] = []
    existing_count = len(_list_matching_files(dst_dir, category))

    if src_dir is None or not src_dir.is_dir():
        return {
            "already_seeded": False,
            "copied": copied,
            "skipped_existing": skipped_existing,
            "inherited_overrides": [],
            "final_count": existing_count,
            "seeded_now": False,
            "errors": errors,
        }

    for src_file in _list_matching_files(src_dir, category):
        dst_file = dst_dir / src_file.name
        if dst_file.exists() or dst_file.is_symlink():
            skipped_existing.append(src_file.name)
            continue
        try:
            content = src_file.read_text(encoding="utf-8")
            if dry_run or _create_asset_file(dst_file, content, mode=file_mode, dir_mode=dir_mode):
                copied.append(src_file.name)
            else:
                skipped_existing.append(src_file.name)
        except (OSError, UnicodeDecodeError) as exc:
            errors.append(f"{src_file.name}: {type(exc).__name__}: {exc}")

    if not dry_run:
        _ensure_dir(dst_dir, dir_mode)

    final_count = (
        existing_count + len(copied)
        if dry_run
        else len(_list_matching_files(dst_dir, category))
    )
    seeded_now = False
    if not dry_run and not errors:
        mark_category_seeded(
            root,
            category,
            details={
                "copied_count": len(copied),
                "skipped_count": len(skipped_existing),
                "final_count": final_count,
            },
            file_mode=file_mode,
            dir_mode=dir_mode,
        )
        seeded_now = True

    return {
        "already_seeded": False,
        "copied": copied,
        "skipped_existing": skipped_existing,
        "inherited_overrides": [],
        "final_count": final_count,
        "seeded_now": seeded_now,
        "errors": errors,
    }


def _migrate_eval_category(
    *,
    root: Path,
    src_dir: Path | None,
    dst_dir: Path,
    static_corpus_dir: Path | None,
    dynamic_corpus_dir: Path | None,
    legacy_dynamic_cases_path: Path | None,
    dry_run: bool,
    file_mode: int,
    dir_mode: int,
) -> dict[str, Any]:
    # Function-local import breaks circular dependency with eval_schema (which imports assets_migration).
    from .eval_schema import (
        _scan_corpus_headers,
        load_eval_cases,
        normalize_section_title,
        serialize_eval_cases_jsonl,
    )

    dst_file = dst_dir / EVAL_CASES_FILENAME

    def existing_result() -> dict[str, Any]:
        existing_count = len(_list_matching_files(dst_dir, "eval"))
        seeded_now = False
        if not dry_run:
            mark_category_seeded(
                root,
                "eval",
                details={
                    "copied_count": 0,
                    "skipped_count": 1,
                    "final_count": existing_count,
                },
                file_mode=file_mode,
                dir_mode=dir_mode,
            )
            seeded_now = True
        return {
            "already_seeded": False,
            "copied": [],
            "skipped_existing": [EVAL_CASES_FILENAME],
            "inherited_overrides": [],
            "final_count": existing_count,
            "seeded_now": seeded_now,
            "errors": [],
        }

    if dst_file.exists() or dst_file.is_symlink():
        return existing_result()

    seed_file = (src_dir / EVAL_CASES_FILENAME) if src_dir is not None else None
    if seed_file is None or seed_file.is_symlink() or not seed_file.is_file():
        return {
            "already_seeded": False,
            "copied": [],
            "skipped_existing": [],
            "inherited_overrides": [],
            "final_count": 0,
            "seeded_now": False,
            "errors": [],
        }

    errors: list[str] = []
    try:
        unified_cases = load_eval_cases(seed_file, split="all")
    except (OSError, ValueError) as exc:
        return {
            "already_seeded": False,
            "copied": [],
            "skipped_existing": [],
            "inherited_overrides": [],
            "final_count": 0,
            "seeded_now": False,
            "errors": [f"{EVAL_CASES_FILENAME}: {exc}"],
        }

    if (
        legacy_dynamic_cases_path is not None
        and not Path(legacy_dynamic_cases_path).is_symlink()
        and Path(legacy_dynamic_cases_path).is_file()
    ):
        try:
            dyn_cases = load_eval_cases(Path(legacy_dynamic_cases_path), split="all")
            eff_corpus = static_corpus_dir if static_corpus_dir is not None else dynamic_corpus_dir
            eff_dyn = dynamic_corpus_dir if static_corpus_dir is not None else None
            section_urls: dict[tuple[str, str], set[str]] = {}
            if eff_corpus is not None and (eff_corpus.is_dir() or (eff_dyn is not None and eff_dyn.is_dir())):
                for fn, _doc_title, sec_title, src_url in _scan_corpus_headers(
                    eff_corpus,
                    dynamic_corpus_dir=eff_dyn,
                ):
                    section_urls.setdefault((fn, normalize_section_title(sec_title)), set())
                    if src_url:
                        section_urls[(fn, normalize_section_title(sec_title))].add(src_url)
            active_dyn = []
            for dcase in dyn_cases:
                if not dcase.evidence_refs:
                    active_dyn.append(dcase)
                    continue
                if not section_urls:
                    continue
                all_refs_ok = True
                for ref in dcase.evidence_refs:
                    key = (ref.file_name, normalize_section_title(ref.section_title))
                    urls = section_urls.get(key)
                    if urls is None or (ref.source_url and urls and ref.source_url not in urls):
                        all_refs_ok = False
                        break
                if all_refs_ok:
                    active_dyn.append(dcase)
            activating_keys = {
                (c.intent_group, c.split, c.question)
                for c in active_dyn
                if c.expected_action == "answer" and c.evidence_refs
            }
            unified_cases = [
                c
                for c in unified_cases
                if not (
                    c.abstain_reason == "corpus_gap"
                    and (c.intent_group, c.split, c.question) in activating_keys
                )
            ]
            seen_ids = {c.case_id for c in unified_cases}
            for dcase in active_dyn:
                if dcase.case_id not in seen_ids:
                    unified_cases.append(dcase)
                    seen_ids.add(dcase.case_id)
        except (OSError, ValueError) as exc:
            errors.append(f"legacy_dynamic_cases: {exc}")

    inherited_overrides: list[str] = []
    legacy_custom = dst_dir / "custom_cases.jsonl"
    if not legacy_custom.is_symlink() and legacy_custom.is_file():
        try:
            custom_cases = load_eval_cases(legacy_custom, split="all")
            by_id = {c.case_id: idx for idx, c in enumerate(unified_cases)}
            for ccase in custom_cases:
                if ccase.case_id in by_id:
                    unified_cases[by_id[ccase.case_id]] = ccase
                else:
                    by_id[ccase.case_id] = len(unified_cases)
                    unified_cases.append(ccase)
                inherited_overrides.append(ccase.case_id)
        except (OSError, ValueError) as exc:
            errors.append(f"custom_cases.jsonl: {exc}")

    if errors:
        return {
            "already_seeded": False,
            "copied": [],
            "skipped_existing": [],
            "inherited_overrides": inherited_overrides,
            "final_count": 0,
            "seeded_now": False,
            "errors": errors,
        }

    seeded_now = False
    if not dry_run:
        if not _create_asset_file(
            dst_file,
            serialize_eval_cases_jsonl(unified_cases),
            mode=file_mode,
            dir_mode=dir_mode,
        ):
            return existing_result()
        mark_category_seeded(
            root,
            "eval",
            details={
                "copied_count": 1,
                "case_count": len(unified_cases),
                "inherited_override_count": len(inherited_overrides),
                "final_count": 1,
            },
            file_mode=file_mode,
            dir_mode=dir_mode,
        )
        seeded_now = True

    return {
        "already_seeded": False,
        "copied": [EVAL_CASES_FILENAME],
        "skipped_existing": [],
        "inherited_overrides": inherited_overrides,
        "final_count": 1,
        "seeded_now": seeded_now,
        "errors": [],
    }


def migrate_runtime_assets(
    *,
    runtime_root: Path,
    static_corpus_dir: Path | None = None,
    dynamic_corpus_dir: Path | None = None,
    dynamic_presets_dir: Path | None = None,
    templates_dir: Path | None = None,
    filters_dir: Path | None = None,
    prompts_dir: Path | None = None,
    policies_dir: Path | None = None,
    eval_dir: Path | None = None,
    seed_assets_dir: Path | None = None,
    legacy_dynamic_cases_path: Path | None = None,
    db_path: Path | None = None,
    categories: Sequence[str] | None = None,
    dry_run: bool = False,
    file_mode: int = 0o600,
    dir_mode: int = 0o700,
) -> dict[str, Any]:
    """Idempotently seed runtime asset directories and record state in ``.seed-state.json``."""
    root = Path(runtime_root)
    requested = _normalize_categories(categories)

    corpus_dst = Path(dynamic_corpus_dir) if dynamic_corpus_dir is not None else root / "corpus"
    presets_dst = Path(dynamic_presets_dir) if dynamic_presets_dir is not None else root / "presets"
    templates_dst = Path(templates_dir) if templates_dir is not None else root / "templates"
    filters_dst = Path(filters_dir) if filters_dir is not None else root / "filters"
    prompts_dst = Path(prompts_dir) if prompts_dir is not None else root / "prompts"
    policies_dst = Path(policies_dir) if policies_dir is not None else root / "policies"
    eval_dst = Path(eval_dir) if eval_dir is not None else root / "eval"

    static_src = Path(static_corpus_dir) if static_corpus_dir is not None else None
    templates_src = (Path(seed_assets_dir) / "templates") if seed_assets_dir is not None else None
    filters_src = (Path(seed_assets_dir) / "filters") if seed_assets_dir is not None else None
    prompts_src = (Path(seed_assets_dir) / "prompts") if seed_assets_dir is not None else None
    policies_src = (Path(seed_assets_dir) / "policies") if seed_assets_dir is not None else None
    eval_src = (Path(seed_assets_dir) / "eval") if seed_assets_dir is not None else None

    target_by_cat = {
        "corpus": corpus_dst,
        "presets": presets_dst,
        "templates": templates_dst,
        "filters": filters_dst,
        "prompts": prompts_dst,
        "policies": policies_dst,
        "eval": eval_dst,
    }
    plain_src_by_cat = {
        "filters": filters_src,
        "prompts": prompts_src,
        "policies": policies_src,
    }

    category_results: dict[str, dict[str, Any]] = {}
    with nullcontext() if dry_run or not requested else _lock_seed_migration(root, dir_mode):
        for cat in requested:
            dst_dir = target_by_cat[cat]
            if is_category_seeded(root, cat):
                category_results[cat] = {
                    "already_seeded": True,
                    "copied": [],
                    "skipped_existing": [],
                    "inherited_overrides": [],
                    "final_count": len(_list_matching_files(dst_dir, cat)),
                    "seeded_now": False,
                    "errors": [],
                }
            elif cat == "corpus":
                category_results[cat] = _migrate_corpus_category(
                    root=root,
                    src_dir=static_src,
                    dst_dir=dst_dir,
                    dry_run=dry_run,
                    file_mode=file_mode,
                    dir_mode=dir_mode,
                )
            elif cat == "presets":
                category_results[cat] = _migrate_presets_category(
                    root=root,
                    src_dir=static_src,
                    dst_dir=dst_dir,
                    dry_run=dry_run,
                    file_mode=file_mode,
                    dir_mode=dir_mode,
                )
            elif cat == "templates":
                category_results[cat] = _migrate_templates_category(
                    root=root,
                    src_dir=templates_src,
                    dst_dir=dst_dir,
                    db_path=db_path,
                    dry_run=dry_run,
                    file_mode=file_mode,
                    dir_mode=dir_mode,
                )
            elif cat in plain_src_by_cat:
                category_results[cat] = _migrate_plain_markdown_category(
                    root=root,
                    category=cat,
                    src_dir=plain_src_by_cat[cat],
                    dst_dir=dst_dir,
                    dry_run=dry_run,
                    file_mode=file_mode,
                    dir_mode=dir_mode,
                )
            elif cat == "eval":
                category_results[cat] = _migrate_eval_category(
                    root=root,
                    src_dir=eval_src,
                    dst_dir=dst_dir,
                    static_corpus_dir=static_src,
                    dynamic_corpus_dir=corpus_dst,
                    legacy_dynamic_cases_path=legacy_dynamic_cases_path,
                    dry_run=dry_run,
                    file_mode=file_mode,
                    dir_mode=dir_mode,
                )

            result = category_results[cat]
            if not dry_run and (result["already_seeded"] or result["seeded_now"]):
                ensure_external_seed_state(root, dst_dir, cat, file_mode=file_mode, dir_mode=dir_mode)

    return {
        "runtime_root": str(root),
        "dry_run": bool(dry_run),
        "seed_state_path": str(root / SEED_STATE_FILENAME),
        "categories": category_results,
    }
