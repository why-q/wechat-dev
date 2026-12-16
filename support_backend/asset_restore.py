"""Durable journal for the runtime assets selected in a history restore."""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
import fcntl
import json
import os
from pathlib import Path
import stat
import uuid
from zipfile import ZipFile

from .assets_migration import (
    ASSET_CATEGORIES,
    EVAL_CASES_FILENAME,
    SEED_STATE_FILENAME,
    ensure_external_seed_state,
    is_category_seeded,
    mark_category_seeded,
)
from .shared import atomic_write_text


def is_backup_asset_file(cat: str, filename: str) -> bool:
    if cat == "eval":
        return filename == EVAL_CASES_FILENAME
    if not filename.lower().endswith(".md"):
        return False
    if cat == "corpus":
        return filename.startswith("0.") or filename.startswith("9.")
    if cat == "presets":
        return filename.startswith("1.")
    return True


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


def write_validated_backup_assets(
    by_category: Mapping[str, Mapping[str, str]],
    seed_state_text: str | None,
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

    seed_path = runtime_root / SEED_STATE_FILENAME
    if seed_state_text is not None and not seed_path.is_symlink():
        atomic_write_text(seed_path, seed_state_text, mode=0o600, dir_mode=0o700)
        restored_count += 1
        changed_dirs.add(runtime_root)
    for cat in sorted(restored_categories):
        if not is_category_seeded(runtime_root, cat):
            mark_category_seeded(
                runtime_root, cat,
                details={"restored_from_backup": True, "file_count": len(by_category[cat])},
            )
            changed_dirs.add(runtime_root)
        dst_dir = target_dirs[cat]
        assert dst_dir is not None
        ensure_external_seed_state(runtime_root, dst_dir, cat)

    for path in changed_dirs:
        fsync_asset_directory(path)

    # An empty corpus also removes indexed documents.
    return restored_count, restored_categories, "corpus" in restored_categories


@dataclass(slots=True)
class AssetSnapshot:
    categories: dict[str, tuple[Path, bool, dict[str, bytes]]]
    seed_path: Path
    seed_bytes: bytes | None


def snapshot_backup_asset_targets(
    categories: Iterable[str], target_dirs: Mapping[str, Path | None], runtime_root: Path,
) -> AssetSnapshot:
    snapshots = {}
    for cat in categories:
        dst_dir = target_dirs.get(cat)
        if dst_dir is None:
            continue
        _reject_asset_directory_symlink(dst_dir)
        files = {
            path.name: path.read_bytes() for path in sorted(dst_dir.iterdir())
            if not path.is_symlink() and path.is_file()
            and (path.name == SEED_STATE_FILENAME or is_backup_asset_file(cat, path.name))
        } if dst_dir.is_dir() else {}
        snapshots[cat] = (dst_dir, dst_dir.exists(), files)
    seed_path = runtime_root / SEED_STATE_FILENAME
    seed_bytes = seed_path.read_bytes() if not seed_path.is_symlink() and seed_path.is_file() else None
    return AssetSnapshot(snapshots, seed_path, seed_bytes)


def restore_backup_asset_targets(snapshot: AssetSnapshot) -> None:
    """Restore the exact previous files, including the seed markers."""
    for cat, (dst_dir, existed, prev_files) in snapshot.categories.items():
        _reject_asset_directory_symlink(dst_dir)
        if dst_dir.is_dir():
            for path in sorted(dst_dir.iterdir()):
                if path.is_symlink() or not path.is_file():
                    continue
                if path.name != SEED_STATE_FILENAME and not is_backup_asset_file(cat, path.name):
                    continue
                if path.name not in prev_files:
                    path.unlink(missing_ok=True)
        for leaf, raw_bytes in prev_files.items():
            # Local files may contain bytes that cannot be decoded as UTF-8.
            atomic_write_text(dst_dir / leaf, raw_bytes.decode("latin-1"), encoding="latin-1")
        if dst_dir.is_dir():
            fsync_asset_directory(dst_dir)
            if not existed:
                try:
                    dst_dir.rmdir()
                except OSError:
                    pass
                else:
                    fsync_asset_directory(dst_dir.parent)
    seed_path = snapshot.seed_path
    if not seed_path.is_symlink():
        if snapshot.seed_bytes is None:
            seed_path.unlink(missing_ok=True)
        else:
            atomic_write_text(seed_path, snapshot.seed_bytes.decode("latin-1"), encoding="latin-1")
        fsync_asset_directory(seed_path.parent)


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


def stage_asset_restore(
    db_path: Path,
    epoch: int,
    by_category: Mapping[str, Mapping[str, str]],
    seed_state_text: str | None,
    target_dirs: Mapping[str, Path | None],
    previous: AssetSnapshot,
) -> Path:
    """Persist both asset snapshots before SQLite can commit its restore epoch."""
    stage, pending, rollback = _journal_paths(db_path)
    if any(path.exists() or path.is_symlink() for path in (stage, rollback)):
        raise FileExistsError("history_asset_restore_pending")
    fd = os.open(pending, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as state_file:
            with ZipFile(state_file, "w") as archive:
                archive.writestr("manifest.json", json.dumps({
                    "epoch": epoch,
                    "paths": _selected_paths(by_category, target_dirs),
                    "target": {cat: list(files) for cat, files in by_category.items()},
                    "previous": {cat: [existed, list(files)] for cat, (_, existed, files) in previous.categories.items()},
                }))
                for cat, files in by_category.items():
                    for index, text in enumerate(files.values()):
                        archive.writestr(f"target/{cat}/{index}", text)
                for cat, (_, _, files) in previous.categories.items():
                    for index, raw in enumerate(files.values()):
                        archive.writestr(f"previous/{cat}/{index}", raw)
                if seed_state_text is not None:
                    archive.writestr("target/seed", seed_state_text)
                if previous.seed_bytes is not None:
                    archive.writestr("previous/seed", previous.seed_bytes)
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
    return stage


def mark_asset_restore_rollback(stage: Path) -> Path:
    rollback = _rollback_path(stage)
    stage.replace(rollback)
    fsync_asset_directory(rollback.parent)
    return rollback


def finish_asset_restore(stage: Path) -> None:
    stage.unlink(missing_ok=True)
    fsync_asset_directory(stage.parent)


def _read_staged_assets(
    archive: ZipFile, snapshot: str, category: str, names: list[str],
) -> Iterator[tuple[str, bytes]]:
    for index, name in enumerate(names):
        if Path(name).name != name or not (
            (snapshot == "previous" and name == SEED_STATE_FILENAME) or is_backup_asset_file(category, name)
        ):
            raise OSError("invalid_history_asset_restore_journal")
        yield name, archive.read(f"{snapshot}/{category}/{index}")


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
            if any(cat not in ASSET_CATEGORIES for cat in paths) or paths != _selected_paths(paths, target_dirs):
                raise OSError("invalid_history_asset_restore_journal")
            if committed_epoch == epoch:
                categories = {
                    cat: {name: raw.decode("utf-8") for name, raw in _read_staged_assets(archive, "target", cat, names)}
                    for cat, names in state["target"].items() if cat in paths
                }
                seed = _read_seed(archive, "target")
                _, _, rebuild_corpus = write_validated_backup_assets(
                    categories, seed.decode("utf-8") if seed is not None else None,
                    target_dirs=target_dirs, runtime_root=db_path.parent,
                )
            else:
                previous = {}
                for cat, (existed, names) in state["previous"].items():
                    directory = target_dirs.get(cat) if cat in paths else None
                    if directory is None:
                        raise OSError("invalid_history_asset_restore_journal")
                    files = dict(_read_staged_assets(archive, "previous", cat, names))
                    previous[cat] = (directory, existed, files)
                restore_backup_asset_targets(AssetSnapshot(
                    previous, db_path.parent / SEED_STATE_FILENAME, _read_seed(archive, "previous"),
                ))
                rebuild_corpus = "corpus" in previous
    if rebuild_corpus:
        request_corpus_index_rebuild(db_path, committed_epoch)
    finish_asset_restore(stage)
    return rebuild_corpus
