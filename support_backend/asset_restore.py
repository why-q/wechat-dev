"""Durable journal for the runtime assets selected in a history restore."""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager, nullcontext
import fcntl
from fnmatch import fnmatchcase
import json
import os
from pathlib import Path
import shutil
import stat
import tempfile
from typing import Any
import uuid
from zipfile import ZipFile

from .assets_migration import (
    ASSET_CATEGORIES,
    EVAL_CASES_FILENAME,
    SEED_STATE_FILENAME,
    record_seeded_category,
    uses_external_seed_state,
)
from .shared import atomic_write_text

MAX_SEED_STATE_BYTES = 64 * 1024


def matches_asset_pattern(cat: str, filename: str) -> bool:
    """Include unsupported names here so export cannot mistake them for an empty category."""
    if cat == "eval":
        return filename == EVAL_CASES_FILENAME
    if cat == "corpus":
        return filename.startswith(("0.", "9.")) and filename.lower().endswith((".md", ".txt"))
    return filename.lower().endswith(".md") and (cat != "presets" or filename.startswith("1."))


def is_backup_asset_file(cat: str, filename: str) -> bool:
    """Only files accepted by both the archive and the runtime loader may be replaced."""
    if cat == "eval":
        return filename == EVAL_CASES_FILENAME
    if cat == "corpus":
        if not matches_asset_pattern(cat, filename) or not filename.lower().endswith(".md"):
            return False
    elif not fnmatchcase(filename, "1.*.md" if cat == "presets" else "*.md"):
        return False
    return (
        not filename.startswith(".")
        and "/" not in filename and "\\" not in filename
        and not any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in filename)
    )


def fsync_asset_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _reject_asset_directory_symlink(path: Path) -> None:
    if path.is_symlink():
        raise OSError("unsafe_asset_path")


def _ensure_asset_directory(path: Path) -> None:
    _reject_asset_directory_symlink(path)
    if not path.is_dir():
        _ensure_asset_directory(path.parent)
        path.mkdir(mode=0o700, exist_ok=True)
        fsync_asset_directory(path.parent)


def _parse_seed_state(text: str | None) -> dict[str, Any]:
    if text is None:
        return {}
    try:
        state = json.loads(text)
    except (ValueError, RecursionError) as exc:
        raise ValueError("invalid_backup_assets") from exc
    if not isinstance(state, dict):
        raise ValueError("invalid_backup_assets")
    version = state.get("schema_version", 1)
    categories = state.get("seeded_categories", {})
    if type(version) is not int or version < 1 or not isinstance(categories, dict):
        raise ValueError("invalid_backup_assets")
    for entry in categories.values():
        if not isinstance(entry, dict) or not isinstance(entry.get("seeded", False), bool):
            raise ValueError("invalid_backup_assets")
    return state


def _prepare_seed_state(
    backup_text: str | None, local_text: str | None, counts: Mapping[str, int], *, external: bool = False,
) -> str:
    """Freeze the merged state including timestamps, preserving unmodified bytes."""
    local = _parse_seed_state(local_text)
    state = local if backup_text is None else _parse_seed_state(backup_text)
    original = local_text if backup_text is None else backup_text
    categories = state.get("seeded_categories", {})
    changed = False
    if backup_text is not None:
        merged = {cat: marker for cat, marker in categories.items() if cat in counts}
        merged.update((cat, marker) for cat, marker in local.get("seeded_categories", {}).items() if cat not in counts)
        # Preserve JSON types: Python equality alone conflates booleans with numbers.
        if merged.keys() != categories.keys() or any(
            json.dumps(marker, sort_keys=True) != json.dumps(categories[cat], sort_keys=True)
            for cat, marker in merged.items() if cat not in counts
        ):
            changed = True
            state["seeded_categories"] = categories = merged
    for cat, count in counts.items():
        if categories.get(cat, {}).get("seeded") is not True:
            details = None if external else {"restored_from_backup": True, "file_count": count}
            record_seeded_category(state, cat, details)
            changed = True
    try:
        if changed or original is None:
            original = json.dumps(state, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
        size = len(original.encode("utf-8"))
    except (ValueError, RecursionError) as exc:
        raise ValueError("invalid_backup_assets") from exc
    if size > MAX_SEED_STATE_BYTES:
        raise ValueError("backup_too_large")
    return original


def _local_seed_text(directory: Path) -> str | None:
    try:
        fd = os.open(directory / SEED_STATE_FILENAME, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as source:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("unsafe_assets_zip_path")
        raw = source.read(MAX_SEED_STATE_BYTES + 1)
    if len(raw) > MAX_SEED_STATE_BYTES:
        raise ValueError("backup_too_large")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError("invalid_backup_assets") from exc


def prepare_seed_targets(
    runtime_root: Path | None, by_category: Mapping[str, Mapping[str, str]],
    target_dirs: Mapping[str, Path | None], *, local_text: str | None, backup_text: str | None,
) -> dict[str, str]:
    counts = {cat: len(files) for cat, files in by_category.items() if target_dirs.get(cat) is not None}
    targets = {"root": _prepare_seed_state(backup_text, local_text, counts)}
    if runtime_root is None:
        return targets
    # Multiple categories can share one external directory and therefore one marker.
    external: dict[Path, dict[str, int]] = {}
    for cat, count in counts.items():
        directory = target_dirs[cat]
        assert directory is not None
        if uses_external_seed_state(runtime_root, directory, cat):
            _reject_asset_directory_symlink(directory)
            external.setdefault(directory, {})[cat] = count
    for directory, group in external.items():
        targets[next(iter(group))] = _prepare_seed_state(None, _local_seed_text(directory), group, external=True)
    return targets


def write_validated_backup_assets(
    by_category: Mapping[str, Mapping[str, str]],
    seed_targets: Mapping[str, str],
    *,
    target_dirs: Mapping[str, Path | None],
    runtime_root: Path,
) -> tuple[int, set[str], bool]:
    """Publish previously validated assets and sync deletions and replacements."""
    restored_count = 0
    restored_categories: set[str] = set()
    changed_dirs: set[Path] = set()

    for cat, files_map in by_category.items():
        dst_dir = target_dirs.get(cat)
        if dst_dir is None:
            continue
        _ensure_asset_directory(dst_dir)
        try:
            dst_dir.chmod(0o700)
        except OSError:
            pass
        for existing in sorted(dst_dir.iterdir()):
            if existing.is_symlink() or not existing.is_file():
                continue
            if is_backup_asset_file(cat, existing.name) and existing.name not in files_map:
                existing.unlink(missing_ok=True)
        for leaf, content in sorted(files_map.items()):
            atomic_write_text(dst_dir / leaf, content, mode=0o600, dir_mode=0o700)
            restored_count += 1
        restored_categories.add(cat)
        changed_dirs.add(dst_dir)

    for key, text in seed_targets.items():
        directory = runtime_root if key == "root" else target_dirs[key]
        if directory is None or (key != "root" and key not in restored_categories):
            raise OSError("invalid_history_asset_restore_journal")
        atomic_write_text(directory / SEED_STATE_FILENAME, text, mode=0o600, dir_mode=0o700)
        changed_dirs.add(directory)

    for path in changed_dirs:
        fsync_asset_directory(path)

    # An empty corpus also removes indexed documents.
    return restored_count, restored_categories, "corpus" in restored_categories


def _rollback_path(stage: Path) -> Path:
    return stage.with_name(f"{stage.name}.rollback")


def _journal_paths(db_path: Path) -> tuple[Path, Path, Path]:
    stage = db_path.with_name(f".{db_path.name}.history-assets")
    return stage, stage.with_name(f"{stage.name}.pending"), _rollback_path(stage)


def _corpus_rebuild_request_path(db_path: Path) -> Path:
    return db_path.with_name(f".{db_path.name}.corpus-index-request")


def _corpus_index_mutation_path(db_path: Path) -> Path:
    return db_path.with_name(f".{db_path.name}.corpus-index-dirty")


@contextmanager
def _lock_corpus_rebuild_request(db_path: Path) -> Iterator[None]:
    lock_path = _corpus_rebuild_request_path(db_path).with_suffix(".lock")
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _read_corpus_rebuild_request(db_path: Path) -> int | None:
    path = _corpus_rebuild_request_path(db_path)
    try:
        if not stat.S_ISREG(path.lstat().st_mode):
            raise OSError("invalid_corpus_index_request")
        generation = int(path.read_text(encoding="ascii"))
    except FileNotFoundError:
        return None
    except (UnicodeError, ValueError):
        raise OSError("invalid_corpus_index_request") from None
    if generation == 0:
        raise OSError("invalid_corpus_index_request")
    return generation


def pending_corpus_index_rebuild(db_path: Path) -> int | None:
    try:
        _corpus_rebuild_request_path(db_path).lstat()
    except FileNotFoundError:
        return None
    with _lock_corpus_rebuild_request(db_path):
        return _read_corpus_rebuild_request(db_path)


def request_corpus_index_rebuild(db_path: Path, generation: int) -> None:
    if type(generation) is not int or generation < 1:
        raise ValueError("invalid_corpus_index_generation")
    with _lock_corpus_rebuild_request(db_path):
        current = _read_corpus_rebuild_request(db_path)
        if current is None or generation > current:
            path = _corpus_rebuild_request_path(db_path)
            atomic_write_text(path, f"{generation}\n")
            fsync_asset_directory(path.parent)


def acknowledge_corpus_index_rebuild(db_path: Path, generation: int) -> bool:
    try:
        _corpus_rebuild_request_path(db_path).lstat()
    except FileNotFoundError:
        return False
    with _lock_corpus_rebuild_request(db_path):
        if _read_corpus_rebuild_request(db_path) != generation:
            return False
        _corpus_rebuild_request_path(db_path).unlink()
        fsync_asset_directory(db_path.parent)
        return True


def _quarantine_invalid_marker(path: Path) -> None:
    try:
        path.lstat()
    except FileNotFoundError:
        return
    quarantine = path.with_name(f"{path.name}.invalid-{uuid.uuid4().hex}")
    path.rename(quarantine)
    fsync_asset_directory(path.parent)


def _read_corpus_index_mutation(db_path: Path) -> str | None:
    path = _corpus_index_mutation_path(db_path)
    try:
        if not stat.S_ISREG(path.lstat().st_mode):
            raise OSError("invalid_corpus_index_mutation_request")
        request = path.read_text(encoding="ascii").strip()
    except FileNotFoundError:
        return None
    except (UnicodeError, ValueError):
        raise OSError("invalid_corpus_index_mutation_request") from None
    token = request[1:] if request.startswith("!") else request
    if len(token) != 32 or any(char not in "0123456789abcdef" for char in token):
        raise OSError("invalid_corpus_index_mutation_request")
    return request


def pending_corpus_index_mutation(
    db_path: Path, *, published_generation: int = 0,
) -> str | None:
    try:
        _corpus_index_mutation_path(db_path).lstat()
    except FileNotFoundError:
        return None
    with _lock_corpus_rebuild_request(db_path):
        try:
            request = _read_corpus_index_mutation(db_path)
        except OSError:
            rebuild_path = _corpus_rebuild_request_path(db_path)
            try:
                generation = _read_corpus_rebuild_request(db_path)
            except OSError:
                _quarantine_invalid_marker(rebuild_path)
                generation = None
            recovery_generation = min(
                generation if generation is not None and generation < 0 else 0,
                published_generation if published_generation < 0 else 0,
            ) - 1
            atomic_write_text(
                rebuild_path, f"{recovery_generation}\n", mode=0o600, dir_mode=0o700,
            )
            fsync_asset_directory(rebuild_path.parent)
            path = _corpus_index_mutation_path(db_path)
            _quarantine_invalid_marker(path)
            request = uuid.uuid4().hex
            atomic_write_text(path, f"{request}\n", mode=0o600, dir_mode=0o700)
            fsync_asset_directory(path.parent)
        if request is not None and request.startswith("!"):
            request = uuid.uuid4().hex
            path = _corpus_index_mutation_path(db_path)
            atomic_write_text(path, f"{request}\n", mode=0o600, dir_mode=0o700)
            fsync_asset_directory(path.parent)
        return request


@contextmanager
def corpus_index_mutation_request(db_path: Path) -> Iterator[None]:
    """Persist an unacknowledgeable request until a corpus mutation finishes."""
    with _lock_corpus_rebuild_request(db_path):
        path = _corpus_index_mutation_path(db_path)
        atomic_write_text(path, f"!{uuid.uuid4().hex}\n", mode=0o600, dir_mode=0o700)
        fsync_asset_directory(path.parent)
        try:
            yield
        except BaseException:
            raise
        else:
            atomic_write_text(path, f"{uuid.uuid4().hex}\n", mode=0o600, dir_mode=0o700)
            fsync_asset_directory(path.parent)


def acknowledge_corpus_index_mutation(db_path: Path, request: str) -> bool:
    if request.startswith("!"):
        return False
    try:
        _corpus_index_mutation_path(db_path).lstat()
    except FileNotFoundError:
        return False
    with _lock_corpus_rebuild_request(db_path):
        if _read_corpus_index_mutation(db_path) != request:
            return False
        _corpus_index_mutation_path(db_path).unlink()
        fsync_asset_directory(db_path.parent)
        return True


def _selected_paths(categories: Iterable[str], target_dirs: Mapping[str, Path | None]) -> dict[str, str | None]:
    return {
        cat: str(path.resolve()) if (path := target_dirs.get(cat)) is not None else None
        for cat in categories
    }


def _retained_asset_sizes(
    by_category: Mapping[str, Mapping[str, str]], target_dirs: Mapping[str, Path | None],
) -> Iterator[int]:
    for cat in ASSET_CATEGORIES:
        directory = target_dirs.get(cat)
        if cat in by_category or directory is None or directory.is_symlink() or not directory.is_dir():
            continue
        with os.scandir(directory) as entries:
            for entry in entries:
                if is_backup_asset_file(cat, entry.name) and entry.is_file(follow_symlinks=False):
                    yield entry.stat(follow_symlinks=False).st_size


def stage_asset_restore(
    db_path: Path,
    epoch: int,
    by_category: Mapping[str, Mapping[str, str]],
    seed_state_text: str | None,
    target_dirs: Mapping[str, Path | None],
    *,
    max_bytes: int,
    max_files: int,
) -> tuple[Path, dict[str, str]]:
    """Persist both asset snapshots under the asset locks, before SQLite commits."""
    stage, pending, rollback = _journal_paths(db_path)
    if any(path.exists() or path.is_symlink() for path in (stage, rollback)):
        raise FileExistsError("history_asset_restore_pending")
    seed_targets = prepare_seed_targets(
        db_path.parent, by_category, target_dirs,
        local_text=_local_seed_text(db_path.parent), backup_text=seed_state_text,
    )
    # The next backup counts the root marker once and includes untouched categories.
    target_bytes = len(seed_targets["root"].encode("utf-8"))
    target_files = 1 + sum(map(len, by_category.values()))
    if target_files > max_files or target_bytes > max_bytes:
        raise ValueError("backup_too_large")
    for size in _retained_asset_sizes(by_category, target_dirs):
        target_files += 1
        target_bytes += size
        if target_files > max_files or target_bytes > max_bytes:
            raise ValueError("backup_too_large")
    fd = os.open(pending, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as state_file:
            with ZipFile(state_file, "w") as archive:
                remaining_bytes, remaining_files = max_bytes, max_files
                # Only markers published outside the root have a separate per-directory budget.
                external_seed_paths = set(_selected_paths(seed_targets.keys() - {"root"}, target_dirs).values())
                saved_seed_paths = {str(db_path.parent.resolve())}

                def snapshot_file(path: Path, member: str, *, external_marker: bool = False) -> None:
                    nonlocal remaining_bytes, remaining_files
                    if not external_marker and remaining_files <= 0:
                        raise ValueError("backup_too_large")
                    limit = MAX_SEED_STATE_BYTES if external_marker else remaining_bytes
                    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                    with os.fdopen(fd, "rb") as source:
                        info = os.fstat(source.fileno())
                        if not stat.S_ISREG(info.st_mode):
                            raise OSError("unsafe_asset_path")
                        if info.st_size > limit:
                            raise ValueError("backup_too_large")
                        with archive.open(member, "w") as snapshot:
                            while chunk := source.read(min(64 * 1024, limit + 1)):
                                limit -= len(chunk)
                                if limit < 0:
                                    raise ValueError("backup_too_large")
                                snapshot.write(chunk)
                    if not external_marker:
                        remaining_bytes -= archive.getinfo(member).file_size
                        remaining_files -= 1

                previous = {}
                for cat in by_category:
                    directory = target_dirs.get(cat)
                    if directory is None:
                        continue
                    _reject_asset_directory_symlink(directory)
                    names = []
                    if directory.is_dir():
                        directory_key = str(directory.resolve())
                        with os.scandir(directory) as entries:
                            for entry in entries:
                                managed = is_backup_asset_file(cat, entry.name)
                                # A retained text source would still be indexed after an empty restore.
                                if cat == "corpus" and matches_asset_pattern(cat, entry.name) and (
                                    entry.is_symlink() or (not managed and entry.is_file(follow_symlinks=False))
                                ):
                                    raise ValueError("unsafe_assets_zip_path")
                                marker = entry.name == SEED_STATE_FILENAME
                                if marker:
                                    if directory_key in saved_seed_paths:
                                        continue
                                elif not managed:
                                    continue
                                if entry.is_symlink() and entry.name in by_category[cat]:
                                    raise ValueError("unsafe_assets_zip_path")
                                if entry.is_file(follow_symlinks=False):
                                    snapshot_file(
                                        Path(entry.path), f"previous/{cat}/{len(names)}",
                                        external_marker=marker and directory_key in external_seed_paths,
                                    )
                                    names.append(entry.name)
                                    if marker:
                                        saved_seed_paths.add(directory_key)
                    previous[cat] = (directory.exists(), names)
                seed_path = db_path.parent / SEED_STATE_FILENAME
                if not seed_path.is_symlink() and seed_path.is_file():
                    snapshot_file(seed_path, "previous/seed")

                for cat, files in by_category.items():
                    for index, text in enumerate(files.values()):
                        member = f"target/{cat}/{index}"
                        archive.writestr(member, text)
                        target_bytes += archive.getinfo(member).file_size
                        if target_bytes > max_bytes:
                            raise ValueError("backup_too_large")
                archive.writestr("manifest.json", json.dumps({
                    "epoch": epoch,
                    "seed_targets": seed_targets,
                    "paths": _selected_paths(by_category, target_dirs),
                    "target": {cat: list(files) for cat, files in by_category.items()},
                    "previous": previous,
                }))
            state_file.flush()
            os.fsync(state_file.fileno())
        pending.replace(stage)
        try:
            fsync_asset_directory(stage.parent)
        except OSError:
            # This attempt must not bind to the next history operation's epoch.
            stage.unlink()
            raise
    finally:
        pending.unlink(missing_ok=True)
    return stage, seed_targets


def mark_asset_restore_rollback(stage: Path) -> Path:
    rollback = _rollback_path(stage)
    stage.replace(rollback)
    fsync_asset_directory(rollback.parent)
    return rollback


def finish_asset_restore(stage: Path) -> None:
    stage.unlink(missing_ok=True)
    fsync_asset_directory(stage.parent)


def _staged_asset_members(snapshot: str, category: str, names: list[str]) -> Iterator[tuple[str, str]]:
    # Older rollback journals may contain hidden Markdown from the original directory.
    matches = matches_asset_pattern if snapshot == "previous" else is_backup_asset_file
    for index, name in enumerate(names):
        if Path(name).name != name or not (
            (snapshot == "previous" and name == SEED_STATE_FILENAME) or matches(category, name)
        ):
            raise OSError("invalid_history_asset_restore_journal")
        yield name, f"{snapshot}/{category}/{index}"


def _write_staged_asset(archive: ZipFile, member: str, target: Path) -> None:
    with archive.open(member) as source:
        with tempfile.NamedTemporaryFile(dir=target.parent, prefix=".history-asset-", delete=False) as output:
            temporary = Path(output.name)
            try:
                shutil.copyfileobj(source, output, length=64 * 1024)
                output.flush()
                os.fsync(output.fileno())
                temporary.replace(target)
            finally:
                temporary.unlink(missing_ok=True)


def _restore_previous_assets(
    archive: ZipFile,
    previous: Mapping[str, tuple[bool, list[str]]],
    paths: Mapping[str, str | None],
    target_dirs: Mapping[str, Path | None],
    runtime_root: Path,
) -> None:
    if previous.keys() - paths.keys():
        raise OSError("invalid_history_asset_restore_journal")
    seed_paths = {paths[cat] for cat, (_, names) in previous.items() if SEED_STATE_FILENAME in names}
    seed_paths.add(str(runtime_root.resolve()))
    for cat, (existed, names) in previous.items():
        directory = target_dirs.get(cat)
        if directory is None:
            raise OSError("invalid_history_asset_restore_journal")
        _reject_asset_directory_symlink(directory)
        members = dict(_staged_asset_members("previous", cat, names))
        if directory.is_dir():
            for path in directory.iterdir():
                if path.is_symlink() or not path.is_file():
                    continue
                if path.name == SEED_STATE_FILENAME:
                    if paths[cat] in seed_paths:
                        continue
                elif not is_backup_asset_file(cat, path.name):
                    continue
                if path.name not in members:
                    path.unlink(missing_ok=True)
        if members:
            _ensure_asset_directory(directory)
        for name, member in members.items():
            _write_staged_asset(archive, member, directory / name)
        if directory.is_dir():
            fsync_asset_directory(directory)
            if not existed:
                try:
                    directory.rmdir()
                except OSError:
                    pass
                else:
                    fsync_asset_directory(directory.parent)

    seed_path = runtime_root / SEED_STATE_FILENAME
    if not seed_path.is_symlink():
        try:
            _write_staged_asset(archive, "previous/seed", seed_path)
        except KeyError:
            seed_path.unlink(missing_ok=True)
        fsync_asset_directory(seed_path.parent)


def _validate_staged_paths(paths: Mapping[str, str | None], target_dirs: Mapping[str, Path | None]) -> None:
    if any(cat not in ASSET_CATEGORIES for cat in paths) or paths != _selected_paths(paths, target_dirs):
        raise OSError("invalid_history_asset_restore_journal")


def restore_backup_asset_targets(stage: Path, target_dirs: Mapping[str, Path | None]) -> None:
    """Restore previous files from the journal while the restore still holds the asset locks."""
    with ZipFile(stage) as archive:
        state = json.loads(archive.read("manifest.json"))
        _validate_staged_paths(state["paths"], target_dirs)
        _restore_previous_assets(archive, state["previous"], state["paths"], target_dirs, stage.parent)


def _read_seed(archive: ZipFile, snapshot: str) -> bytes | None:
    try:
        return archive.read(f"{snapshot}/seed")
    except KeyError:
        return None


def recover_asset_restore(
    db_path: Path, committed_epoch: int, target_dirs: Mapping[str, Path | None],
) -> bool:
    """Replay the snapshot matching SQLite before any asset catalogs read its files."""
    stage, pending, rollback = _journal_paths(db_path)
    if not any(path.exists() or path.is_symlink() for path in (stage, pending, rollback)):
        return False
    # Imported here because the corpus manager also records mutations in this module.
    from .rag_pipeline_support import _lock_corpus_writes

    corpus_dir = target_dirs.get("corpus")
    corpus_guard = _lock_corpus_writes(corpus_dir) if corpus_dir is not None else nullcontext()
    with corpus_guard:
        pending.unlink(missing_ok=True)
        rolling_back = rollback.exists() or rollback.is_symlink()
        if rolling_back:
            stage = rollback
        try:
            info = stage.lstat()
        except FileNotFoundError:
            return False
        if not stat.S_ISREG(info.st_mode):
            raise OSError("invalid_history_asset_restore_journal")
        rebuild_corpus = False
        with ZipFile(stage) as archive:
            state = json.loads(archive.read("manifest.json"))
            epoch = state["epoch"]
            if type(epoch) is not int or epoch < 1:
                raise OSError("invalid_history_asset_restore_journal")
            if committed_epoch == epoch or (rolling_back and committed_epoch > epoch):
                paths = state["paths"]
                _validate_staged_paths(paths, target_dirs)
                if committed_epoch == epoch:
                    categories = {
                        cat: {
                            name: archive.read(member).decode("utf-8")
                            for name, member in _staged_asset_members("target", cat, names)
                        }
                        for cat, names in state["target"].items() if cat in paths
                    }
                    if "seed_targets" in state:
                        seed_targets = state["seed_targets"]
                    else:
                        # Journals staged before this version only pinned the incoming marker.
                        seed = _read_seed(archive, "target")
                        seed_targets = prepare_seed_targets(
                            db_path.parent, categories, target_dirs, local_text=_local_seed_text(db_path.parent),
                            backup_text=seed.decode("utf-8") if seed is not None else None,
                        )
                    _, _, rebuild_corpus = write_validated_backup_assets(
                        categories, seed_targets,
                        target_dirs=target_dirs, runtime_root=db_path.parent,
                    )
                else:
                    previous = state["previous"]
                    _restore_previous_assets(archive, previous, paths, target_dirs, db_path.parent)
                    rebuild_corpus = "corpus" in previous
        if rebuild_corpus:
            request_corpus_index_rebuild(db_path, committed_epoch)
        finish_asset_restore(stage)
        return rebuild_corpus
