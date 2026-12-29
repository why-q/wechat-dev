from __future__ import annotations

from collections.abc import Sequence
from contextlib import ExitStack
from datetime import datetime
import hashlib
from pathlib import Path
import stat
from typing import Any
from uuid import uuid4
from .articles import (
    ArticleArchiveStore,
    MANIFEST_STATE_DELETED,
    MANIFEST_STATE_PROMOTED,
    MANIFEST_STATE_STAGED,
    _COLLAPSE_DASH_RE,
    _SAFE_SLUG_STRIP_RE,
    _StagedArchiveBudget,
    _backup_archive_file,
    _normalize_article_url,
    _remove_archive_file,
    _restore_archive_file,
)
from .obsidian_cleaner import (
    clean_obsidian_clipper_markdown,
    safe_obsidian_output_filename,
)
from .policies import PolicyCatalog
from .presets import split_frontmatter
from .shared import atomic_write_text
from .dashboard_rag_constants import (
    MAX_UPLOAD_BATCH_FILES,
    MAX_UPLOAD_FILE_BYTES,
    UTC_PLUS_8,
    _FILE_PARSE_ERRORS,
    _LOGGER,
    _STAGED_ARCHIVE_FULL,
)
from .dashboard_rag_inventory import (
    _filter_supported_kwargs,
)

def _safe_raw_upload_filename(original_name: str, content_sha256: str) -> str:
    stem = Path(original_name).stem
    slug = _SAFE_SLUG_STRIP_RE.sub("-", stem).strip("-_")
    slug = _COLLAPSE_DASH_RE.sub("-", slug)[:48].rstrip("-_") or "uploaded"
    date_prefix = datetime.now(UTC_PLUS_8).strftime("%Y-%m-%d")
    return f"{date_prefix}_{content_sha256[:8]}_{slug}.md"
def save_uploaded_markdown_files(
    staged_dir: Path,
    uploads: Sequence[tuple[str, bytes]],
    *,
    clean_obsidian: bool = True,
    policy_catalog: PolicyCatalog | None = None,
    reject_duplicate_targets: bool = False,
) -> dict[str, Any]:
    """Validate, optionally clean, and atomically save uploaded `.md` files into staging."""
    if not uploads:
        return {"saved": 0, "skipped": 0, "errors": ["未选择任何 .md 文件"]}
    if len(uploads) > MAX_UPLOAD_BATCH_FILES:
        return {
            "saved": 0,
            "skipped": len(uploads),
            "errors": [f"单次最多上传 {MAX_UPLOAD_BATCH_FILES} 个文件"],
        }

    root = Path(staged_dir)
    root.mkdir(parents=True, exist_ok=True)

    now_iso = datetime.now(UTC_PLUS_8).isoformat(timespec="seconds")
    skipped = 0
    errors: list[str] = []
    prepared: list[tuple[str, str, str, str, dict[str, Any]]] = []

    for raw_name, raw_bytes in uploads:
        safe_base = Path(str(raw_name or "")).name
        suffix = Path(safe_base).suffix.lower()
        if suffix not in {".md", ".markdown"}:
            skipped += 1
            errors.append(f"已跳过非 Markdown 文件：{safe_base or '(未命名)'}")
            continue
        if not raw_bytes or not raw_bytes.strip():
            skipped += 1
            errors.append(f"已跳过空文件：{safe_base}")
            continue
        if len(raw_bytes) > MAX_UPLOAD_FILE_BYTES:
            skipped += 1
            errors.append(f"文件超过 512 KiB 上限：{safe_base}")
            continue
        try:
            decoded = raw_bytes.decode("utf-8-sig")
        except UnicodeDecodeError:
            skipped += 1
            errors.append(f"文件不是有效的 UTF-8 编码：{safe_base}")
            continue

        if clean_obsidian:
            cleaner_kwargs = _filter_supported_kwargs(
                clean_obsidian_clipper_markdown,
                {"policy_catalog": policy_catalog},
            )
            cleaned = clean_obsidian_clipper_markdown(
                decoded,
                fallback_title=Path(safe_base).stem,
                **cleaner_kwargs,
            )
            legacy_filename = safe_obsidian_output_filename(cleaned)
            filename = safe_obsidian_output_filename(cleaned, include_content_hash=True)
            doc_key = f"obsidian_clipper:{filename}"
            entry = {
                "doc_key": doc_key,
                "title": cleaned.title,
                "source": cleaned.source,
                "author": cleaned.author,
                "published": cleaned.published,
                "origin_source": "obsidian_clipper",
                "content_sha256": cleaned.content_sha256,
                "empty_content": cleaned.empty_content,
                "char_count": len(cleaned.body_markdown),
                "filename": filename,
                "fetched_at": now_iso,
                "state": MANIFEST_STATE_STAGED,
            }
            prepared.append((filename, legacy_filename, cleaned.markdown_text, doc_key, entry))
        else:
            try:
                fm, body = split_frontmatter(decoded)
            except _FILE_PARSE_ERRORS as exc:
                _LOGGER.warning("Malformed frontmatter in raw upload %s: %s", safe_base, exc)
                fm, body = {}, decoded
            content_sha256 = hashlib.sha256(decoded.encode("utf-8")).hexdigest()
            filename = _safe_raw_upload_filename(safe_base, content_sha256)
            final_text = decoded if decoded.endswith("\n") else (decoded + "\n")
            title = str(fm.get("title") or Path(safe_base).stem).strip()
            source = _normalize_article_url(fm.get("source"))
            published = str(fm.get("published") or fm.get("created") or "").strip()
            doc_key = f"manual_upload:{filename}"
            entry = {
                "doc_key": doc_key,
                "title": title,
                "source": source,
                "author": str(fm.get("author") or "").strip(),
                "published": published,
                "origin_source": "manual_upload",
                "content_sha256": content_sha256,
                "empty_content": not bool(body.strip()),
                "char_count": len(body.strip()),
                "filename": filename,
                "fetched_at": now_iso,
                "state": MANIFEST_STATE_STAGED,
            }
            prepared.append((filename, "", final_text, doc_key, entry))

    saved_files: list[str] = []
    archive_full = False
    if prepared:
        store = ArticleArchiveStore(root)
        with store.locked(), ExitStack() as rollback:
            manifest = store.load_manifest()
            targets: list[tuple[str, str, str, dict[str, Any]]] = []
            for filename, legacy_filename, final_text, doc_key, entry in prepared:
                target_filename = filename
                target_doc_key = doc_key
                target_entry = entry
                if legacy_filename and doc_key not in manifest:
                    legacy_doc_key = f"obsidian_clipper:{legacy_filename}"
                    legacy_entry = manifest.get(legacy_doc_key)
                    if legacy_entry is not None:
                        digest = str(entry["content_sha256"])
                        matches_legacy = str(legacy_entry.get("content_sha256") or "") == digest
                        legacy_path = root / legacy_filename
                        if not matches_legacy and legacy_path.is_file():
                            try:
                                legacy_text = legacy_path.read_text(encoding="utf-8")
                                legacy_frontmatter, _ = split_frontmatter(legacy_text)
                            except _FILE_PARSE_ERRORS:
                                pass
                            else:
                                matches_legacy = str(legacy_frontmatter.get("content_sha256") or "") == digest
                        if matches_legacy:
                            target_filename = legacy_filename
                            target_doc_key = legacy_doc_key
                            target_entry = {**entry, "doc_key": legacy_doc_key, "filename": legacy_filename}
                targets.append((target_filename, final_text, target_doc_key, target_entry))

            target_texts: dict[str, str] = {}
            conflicting_content = False
            for filename, final_text, _, _ in targets:
                if filename in target_texts and target_texts[filename] != final_text:
                    conflicting_content = True
                target_texts[filename] = final_text
            if conflicting_content or (reject_duplicate_targets and len(target_texts) != len(targets)):
                return {
                    "saved": 0,
                    "skipped": skipped + len(prepared),
                    "conflict": True,
                    "errors": errors,
                }

            budget = _StagedArchiveBudget(root)
            new_entries: dict[str, dict[str, Any]] = {}
            seen_targets: set[str] = set()
            backups: list[Path] = []
            for filename, final_text, doc_key, entry in targets:
                if filename in seen_targets:
                    skipped += 1
                    continue
                seen_targets.add(filename)
                if not budget.reserve(filename, len(final_text.encode("utf-8"))):
                    archive_full = True
                    skipped += 1
                    continue
                target = root / filename
                if target.exists() or target.is_symlink():
                    backup = _backup_archive_file(target)
                    backups.append(backup)
                    rollback.callback(_restore_archive_file, backup, target)
                else:
                    rollback.callback(_remove_archive_file, target)
                atomic_write_text(target, final_text, mode=0o600)
                new_entries[doc_key] = entry
                saved_files.append(filename)
            store.upsert_staged_entries(new_entries)
            rollback.pop_all()
            for backup in backups:
                _remove_archive_file(backup)

    if archive_full:
        errors.append(_STAGED_ARCHIVE_FULL)
    return {
        "saved": len(saved_files),
        "skipped": skipped,
        "files": saved_files,
        "errors": errors,
        "archive_full": archive_full,
    }
def delete_staged_markdown_files(
    staged_dir: Path,
    filenames: Sequence[str],
    *,
    state: str = MANIFEST_STATE_DELETED,
) -> int:
    """Safely delete staged `.md` files and write manifest tombstones under archive lock."""
    root = Path(staged_dir).resolve()
    if not root.is_dir():
        return 0

    store = ArticleArchiveStore(root)
    backups: dict[str, Path] = {}
    with store.locked():
        store.load_manifest()
        try:
            for raw_name in filenames:
                clean_name = str(raw_name or "").strip()
                if (
                    not clean_name
                    or clean_name in backups
                    or "/" in clean_name
                    or "\\" in clean_name
                    or ".." in clean_name
                    or clean_name.startswith(".")
                    or not clean_name.lower().endswith(".md")
                ):
                    continue
                target = root / clean_name
                try:
                    if not stat.S_ISREG(target.lstat().st_mode):
                        continue
                    # Keep each original recoverable until the manifest write succeeds.
                    backups[clean_name] = target.rename(root / f".staged-delete-{uuid4().hex}.bak")
                except OSError:
                    continue

            if backups:
                store.mark_files_state(list(backups), state=state)
        except BaseException:
            for name, backup in backups.items():
                _restore_archive_file(backup, root / name)
            raise

        for backup in backups.values():
            _remove_archive_file(backup)
    return len(backups)
def mark_staged_files_promoted(staged_dir: Path, filenames: Sequence[str]) -> int:
    """Safely remove promoted staged `.md` files and record ``promoted`` tombstones under lock."""
    return delete_staged_markdown_files(staged_dir, filenames, state=MANIFEST_STATE_PROMOTED)
def delete_staged_markdown_file(staged_dir: Path, filename: str) -> bool:
    """Safely delete a single `.md` file inside `staged_dir` and write its manifest tombstone."""
    return delete_staged_markdown_files(staged_dir, (filename,)) > 0
