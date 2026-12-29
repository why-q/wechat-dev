"""Static data and helpers for media."""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterable, Mapping
from contextlib import suppress
import hashlib
import os
from pathlib import Path
import stat
import uuid
from ._media_metadata import (
    MAX_IMAGE_BYTES,
    MediaValidationError,
    StoredMediaFile,
    _EXT_TO_MIME,
    _TEMP_STORAGE_NAME_RE,
    is_safe_staff_feedback_storage_name,
    is_safe_storage_name,
    validate_image_bytes,
)
from ._media_pending import (
    _RESTORE_STAGE_MARKER,
    _RESTORE_STAGE_MARKER_BYTES,
    _RESTORE_STAGE_NAME_RE,
    _ensure_pending_upload_dir,
    _owned_pending_upload_dir,
)

def _finish_pending_upload(record: Path, target: Path, *, committed: bool) -> None:
    if not committed:
        with suppress(FileNotFoundError):
            if os.path.samestat(record.lstat(), target.lstat()):
                target.unlink()
                MediaStore._fsync_directory(target.parent)
    record.unlink(missing_ok=True)

def finish_pending_uploads(root: Path, storage_names: Iterable[str], *, committed: bool) -> None:
    """Drop completed upload records; keep a record for startup if cleanup fails."""
    with suppress(OSError):
        stage = _owned_pending_upload_dir(root)
        if stage is not None:
            for name in storage_names:
                if is_safe_staff_feedback_storage_name(name):
                    with suppress(OSError):
                        _finish_pending_upload(stage / name, root / name, committed=committed)

def recover_pending_uploads(root: Path, load_referenced_names: Callable[[], Collection[str]]) -> None:
    """Reclaim only owned uploads when the relay starts, before accepting writes."""
    stage = _owned_pending_upload_dir(root)
    if stage is None:
        return
    referenced: set[str] | None = None
    failure: OSError | None = None
    for record in stage.iterdir():
        if not is_safe_staff_feedback_storage_name(record.name):
            continue
        try:
            if not stat.S_ISREG(record.lstat().st_mode):
                continue
            if referenced is None:
                referenced = set(load_referenced_names())
            _finish_pending_upload(record, root / record.name, committed=record.name in referenced)
        except OSError as exc:
            if failure is None:
                failure = exc
    if failure is not None:
        raise failure

class MediaStore:
    """Local 0700/0600 raster image store with strict path containment and magic-byte validation."""

    def __init__(self, root_dir: str | Path, *, max_bytes: int = MAX_IMAGE_BYTES) -> None:
        self.root_dir = Path(root_dir)
        self.max_bytes = max(1024, int(max_bytes))

    def _ensure_dir(self) -> Path:
        if self.root_dir.is_symlink():
            raise MediaValidationError("media_dir_symlink_not_allowed")
        if not self.root_dir.exists():
            self.root_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.root_dir, 0o700)
        except OSError:
            pass
        return self.root_dir.resolve()

    def _safe_path(self, storage_name: str, *, require_existing_dir: bool = False) -> Path | None:
        if not is_safe_storage_name(storage_name):
            return None
        if require_existing_dir and not self.root_dir.exists():
            return None
        if self.root_dir.is_symlink():
            return None
        root_resolved = self.root_dir.resolve()
        candidate = root_resolved / storage_name
        if candidate.parent != root_resolved:
            return None
        return candidate

    def save_bytes(
        self,
        data: bytes,
        *,
        outbound_wechat_only: bool = False,
        storage_name: str | None = None,
        pending: bool = False,
    ) -> StoredMediaFile:
        """Persist a private image; pending uploads need their database outcome recorded."""
        mime_type, ext = validate_image_bytes(
            data,
            max_bytes=self.max_bytes,
            outbound_wechat_only=outbound_wechat_only,
        )
        raw = bytes(data)
        if storage_name is not None:
            if not is_safe_storage_name(storage_name):
                raise MediaValidationError("invalid_storage_name")
            expected_mime = _EXT_TO_MIME.get(Path(storage_name).suffix.lower())
            if expected_mime != mime_type:
                raise MediaValidationError("storage_name_mime_mismatch")
            final_name = storage_name
        else:
            final_name = f"{uuid.uuid4().hex}{ext}"

        self._write_new_file(self._ensure_dir() / final_name, raw, pending=pending)
        digest = hashlib.sha256(raw).hexdigest()
        return StoredMediaFile(
            storage_name=final_name,
            mime_type=mime_type,
            byte_size=len(raw),
            sha256=digest,
            is_gif=(mime_type == "image/gif"),
        )

    @staticmethod
    def _write_new_file(target: Path, raw: bytes, *, pending: bool = False) -> None:
        if pending:
            tmp_path = _ensure_pending_upload_dir(target.parent) / target.name
        else:
            tmp_path = target.with_name(f".tmp-{uuid.uuid4().hex}")
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "wb") as handle:
                os.fchmod(handle.fileno(), 0o600)
                handle.write(raw)
                handle.flush()
                os.fsync(handle.fileno())
            if pending:
                MediaStore._fsync_directory(tmp_path.parent)
                MediaStore._fsync_directory(target.parent)
            # The retained hard link proves which file this upload published.
            os.link(tmp_path, target)
            if pending:
                MediaStore._fsync_directory(target.parent)
        except BaseException:
            if pending:
                with suppress(OSError):
                    _finish_pending_upload(tmp_path, target, committed=False)
            raise
        finally:
            if not pending:
                tmp_path.unlink(missing_ok=True)

    def read_bytes(
        self, storage_name: str, *, retained_names: Collection[str] = (),
    ) -> bytes | None:
        """Read a published image or a stage file explicitly retained by restored history."""
        if not is_safe_storage_name(storage_name):
            return None
        path = self._safe_path(storage_name, require_existing_dir=True)
        if path is not None and not path.is_symlink() and path.is_file():
            try:
                size = path.stat().st_size
                if 0 < size <= self.max_bytes:
                    return path.read_bytes()
            except OSError:
                pass
        if storage_name not in retained_names:
            return None
        staged = self._find_staged_restore_file(storage_name)
        if staged is None:
            return None
        try:
            size = staged.stat().st_size
            return staged.read_bytes() if 0 < size <= self.max_bytes else None
        except OSError:
            return None

    def exists(self, storage_name: str) -> bool:
        path = self._safe_path(storage_name, require_existing_dir=True)
        return path is not None and not path.is_symlink() and path.is_file()

    def _find_staged_restore_file(self, storage_name: str) -> Path | None:
        if not is_safe_storage_name(storage_name) or self.root_dir.is_symlink():
            return None
        try:
            stages = self.root_dir.iterdir()
            for stage in stages:
                if not _RESTORE_STAGE_NAME_RE.fullmatch(stage.name) or not self._restore_stage_is_owned(stage):
                    continue
                candidate = stage / storage_name
                try:
                    if stat.S_ISREG(candidate.lstat().st_mode):
                        return candidate
                except FileNotFoundError:
                    continue
        except OSError:
            return None
        return None

    def count_staged_restore_files(self, stage: Path, live_names: Collection[str]) -> int:
        """Count committed image names still present in an owned restore stage."""
        if not self._restore_stage_is_owned(stage):
            return 0
        keep = {name for name in live_names if is_safe_storage_name(name)}
        try:
            return sum(
                1 for entry in stage.iterdir()
                if entry.name in keep and is_safe_storage_name(entry.name)
                and stat.S_ISREG(entry.lstat().st_mode)
            )
        except OSError:
            return sum(1 for name in keep if (stage / name).is_file())

    def delete_files(self, storage_names: Iterable[str]) -> int:
        """Delete specified managed regular files, raising on failures other than missing files."""
        removed = 0
        for name in storage_names:
            if not is_safe_storage_name(name):
                continue
            try:
                if not stat.S_ISDIR(self.root_dir.lstat().st_mode):
                    raise NotADirectoryError("invalid_media_directory")
                path = self.root_dir / name
                if stat.S_ISREG(path.lstat().st_mode):
                    path.unlink()
                    removed += 1
            except FileNotFoundError:
                continue
        return removed

    def delete_expired_files(self, storage_names: Iterable[str]) -> tuple[set[str], OSError | None]:
        """Try all expired files, returning failed names and the first error."""
        failed: set[str] = set()
        failure: OSError | None = None
        for name in storage_names:
            try:
                self.delete_files((name,))
            except OSError as exc:
                failed.add(name)
                if failure is None:
                    failure = exc
        return failed, failure

    def _history_clear_dir(self, epoch: int) -> Path:
        if type(epoch) is not int or epoch < 1:
            raise ValueError("invalid_history_clear_epoch")
        return self.root_dir / f".history-clear-{epoch}"

    def stage_history_clear(self, epoch: int, *, keep: Collection[str] = ()) -> int:
        """Move unreferenced managed files out of the live directory before history clear."""
        try:
            root_stat = self.root_dir.lstat()
        except FileNotFoundError:
            return 0
        if not stat.S_ISDIR(root_stat.st_mode):
            raise NotADirectoryError("invalid_media_directory")

        stage = self._history_clear_dir(epoch)
        if stage.exists() or stage.is_symlink():
            raise FileExistsError("history_clear_stage_exists")

        moved = 0
        try:
            for entry in self.root_dir.iterdir():
                if entry.name in keep or not (
                    is_safe_storage_name(entry.name) or _TEMP_STORAGE_NAME_RE.fullmatch(entry.name)
                ):
                    continue
                if not stat.S_ISREG(entry.lstat().st_mode):
                    continue
                if moved == 0:
                    stage.mkdir(mode=0o700)
                entry.replace(stage / entry.name)
                moved += 1
            if not moved:
                return 0
            self._fsync_directory(stage)
            self._fsync_directory(self.root_dir)
        except BaseException:
            try:
                self.restore_history_clear(epoch)
            except OSError as rollback_error:
                raise OSError("history_clear_media_rollback_failed") from rollback_error
            raise
        return moved

    def has_staged_history_clear(self, epoch: int) -> bool:
        stage = self._history_clear_dir(epoch)
        return stage.is_dir() and not stage.is_symlink()

    def restore_history_clear(self, epoch: int) -> None:
        """Restore a staged clear after another store fails before its database commit."""
        stage = self._history_clear_dir(epoch)
        if not stage.exists() and not stage.is_symlink():
            return
        if stage.is_symlink() or not stat.S_ISDIR(stage.lstat().st_mode):
            raise NotADirectoryError("invalid_history_clear_stage")
        moved: list[str] = []
        try:
            for entry in stage.iterdir():
                if not (is_safe_storage_name(entry.name) or _TEMP_STORAGE_NAME_RE.fullmatch(entry.name)):
                    raise OSError("invalid_history_clear_stage_file")
                if not stat.S_ISREG(entry.lstat().st_mode):
                    raise OSError("invalid_history_clear_stage_file")
                target = self.root_dir / entry.name
                if target.exists() or target.is_symlink():
                    raise FileExistsError("history_clear_media_target_exists")
                entry.replace(target)
                moved.append(entry.name)
            stage.rmdir()
            self._fsync_directory(self.root_dir)
        except BaseException:
            for name in reversed(moved):
                target = self.root_dir / name
                if target.exists() and not (stage / name).exists():
                    target.replace(stage / name)
            raise

    def cleanup_staged_history_clear(self, epoch: int) -> int:
        """Delete only files isolated by this committed history-clear generation."""
        stage = self._history_clear_dir(epoch)
        if not stage.exists() and not stage.is_symlink():
            return 0
        if stage.is_symlink() or not stat.S_ISDIR(stage.lstat().st_mode):
            raise NotADirectoryError("invalid_history_clear_stage")
        removed = 0
        failure: OSError | None = None
        for entry in stage.iterdir():
            if not (is_safe_storage_name(entry.name) or _TEMP_STORAGE_NAME_RE.fullmatch(entry.name)):
                continue
            try:
                if stat.S_ISREG(entry.lstat().st_mode):
                    entry.unlink()
                    removed += 1
            except FileNotFoundError:
                continue
            except OSError as exc:
                if failure is None:
                    failure = exc
        if failure is not None:
            raise failure
        stage.rmdir()
        self._fsync_directory(self.root_dir)
        return removed

    @staticmethod
    def _fsync_directory(path: Path) -> None:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    def clear_all_files(self, *, keep: Collection[str] = ()) -> int:
        """Delete managed regular files, including temporary files. Raise on cleanup failure."""
        try:
            root_stat = self.root_dir.lstat()
        except FileNotFoundError:
            return 0
        if not stat.S_ISDIR(root_stat.st_mode):
            raise NotADirectoryError("invalid_media_directory")
        removed = 0
        failure: OSError | None = None
        for entry in self.root_dir.iterdir():
            if entry.name in keep or not (
                is_safe_storage_name(entry.name) or _TEMP_STORAGE_NAME_RE.fullmatch(entry.name)
            ):
                continue
            try:
                if stat.S_ISREG(entry.lstat().st_mode):
                    entry.unlink()
                    removed += 1
            except FileNotFoundError:
                continue
            except OSError as exc:
                if failure is None:
                    failure = exc
        if failure is not None:
            raise failure
        return removed

    def list_existing_files(self) -> list[str]:
        """Return sorted valid storage names currently present on disk."""
        if not self.root_dir.exists() or self.root_dir.is_symlink():
            return []
        names: list[str] = []
        try:
            for entry in self.root_dir.iterdir():
                if entry.is_symlink() or not entry.is_file():
                    continue
                if is_safe_storage_name(entry.name):
                    names.append(entry.name)
        except OSError:
            return []
        names.sort()
        return names

    def _validate_backup_file(self, name: str, payload: bytes) -> None:
        if not is_safe_storage_name(name):
            raise MediaValidationError("invalid_backup_media_name")
        _, ext = validate_image_bytes(payload, max_bytes=self.max_bytes)
        if not name.endswith(ext):
            raise MediaValidationError("backup_media_mime_mismatch")

    def restore_files(self, files: Mapping[str, bytes], *, clear_existing: bool = True) -> int:
        """Restore files without overwriting a different image at the same name."""
        for name, payload in files.items():
            self._validate_backup_file(name, payload)
        if files:
            root = self._ensure_dir()
            for name, payload in files.items():
                if self.read_bytes(name) != payload:
                    self._write_new_file(root / name, payload)
            fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        if clear_existing:
            self.clear_all_files(keep=files)
        return len(files)

    def stage_restore_files(
        self, files: Mapping[str, bytes], live_names: Collection[str],
    ) -> tuple[dict[str, str], Path | None]:
        """Write backup images to an owned durable stage without touching live files."""
        root = self._ensure_dir()
        names: dict[str, str] = {}
        aliases: set[str] = set()
        to_write: dict[str, bytes] = {}
        for name, payload in files.items():
            self._validate_backup_file(name, payload)
            local_name = name
            existing = self.read_bytes(name)
            if existing != payload and (name in live_names or os.path.lexists(root / name)):
                ext = Path(name).suffix
                digest = hashlib.sha256(name.encode("ascii"))
                digest.update(payload)
                local_name = f"{digest.hexdigest()[:32]}{ext}"
                while True:
                    if local_name not in files and local_name not in aliases:
                        existing = self.read_bytes(local_name)
                        if existing == payload or (
                            local_name not in live_names and not os.path.lexists(root / local_name)
                        ):
                            break
                    local_name = f"{uuid.uuid4().hex}{ext}"
                aliases.add(local_name)
            names[name] = local_name
            if existing != payload:
                to_write[local_name] = payload

        if not to_write:
            return names, None
        stage = root / f".restore-{uuid.uuid4().hex}"
        created = False
        try:
            stage.mkdir(mode=0o700)
            created = True
            marker_fd = os.open(
                stage / _RESTORE_STAGE_MARKER,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                0o600,
            )
            with os.fdopen(marker_fd, "wb") as marker:
                os.fchmod(marker.fileno(), 0o600)
                marker.write(_RESTORE_STAGE_MARKER_BYTES)
                marker.flush()
                os.fsync(marker.fileno())
            for name, payload in to_write.items():
                self._write_new_file(stage / name, payload)
            self._fsync_directory(stage)
            self._fsync_directory(root)
        except BaseException:
            if created:
                try:
                    self._finish_restore_stage(stage, (), require_marker=False)
                except OSError as cleanup_error:
                    raise OSError("restore_media_rollback_failed") from cleanup_error
            raise
        return names, stage

    def publish_staged_restore_files(
        self, stage: Path, live_names: Collection[str],
    ) -> int:
        """Publish only staged files referenced by committed history; discard all other staged files."""
        if not self._restore_stage_is_owned(stage):
            return 0
        removed = self._finish_restore_stage(stage, live_names)
        if not removed:
            raise OSError("invalid_restore_media_stage_contents")
        return removed

    def recover_staged_restore_files(self, live_names: Collection[str]) -> int:
        """Finish or discard only owned restore stages after a process restart."""
        try:
            root_stat = self.root_dir.lstat()
        except FileNotFoundError:
            return 0
        if not stat.S_ISDIR(root_stat.st_mode):
            raise NotADirectoryError("invalid_media_directory")
        keep = {name for name in live_names if is_safe_storage_name(name)}
        removed = 0
        for entry in self.root_dir.iterdir():
            if not _RESTORE_STAGE_NAME_RE.fullmatch(entry.name):
                continue
            if not self._restore_stage_is_owned(entry):
                continue
            removed += self.publish_staged_restore_files(entry, keep)
        return removed

    def _restore_stage_is_owned(self, stage: Path) -> bool:
        try:
            if not _RESTORE_STAGE_NAME_RE.fullmatch(stage.name):
                return False
            if stage.parent.resolve() != self.root_dir.resolve():
                return False
            if not stat.S_ISDIR(stage.lstat().st_mode):
                return False
            marker = stage / _RESTORE_STAGE_MARKER
            if not stat.S_ISREG(marker.lstat().st_mode):
                return False
            return marker.read_bytes() == _RESTORE_STAGE_MARKER_BYTES
        except OSError:
            return False

    def _finish_restore_stage(
        self, stage: Path, live_names: Collection[str], *, require_marker: bool = True,
    ) -> int:
        if not self._restore_stage_is_owned(stage) and require_marker:
            return 0
        if stage.parent.resolve() != self.root_dir.resolve():
            raise OSError("invalid_restore_media_stage")
        keep = {name for name in live_names if is_safe_storage_name(name)}
        removed = 0
        changed_root = False
        invalid_content = False
        failure: OSError | None = None
        for entry in stage.iterdir():
            if entry.name == _RESTORE_STAGE_MARKER:
                continue
            try:
                mode = entry.lstat().st_mode
            except FileNotFoundError:
                continue
            if _TEMP_STORAGE_NAME_RE.fullmatch(entry.name):
                if stat.S_ISREG(mode):
                    try:
                        entry.unlink()
                        removed += 1
                    except OSError as exc:
                        failure = failure or exc
                else:
                    invalid_content = True
                continue
            if not is_safe_storage_name(entry.name) or not stat.S_ISREG(mode):
                invalid_content = True
                continue
            if entry.name in keep:
                target = self.root_dir / entry.name
                try:
                    os.link(entry, target)
                    changed_root = True
                except FileExistsError:
                    try:
                        matches = self.read_bytes(entry.name) == entry.read_bytes()
                    except OSError as exc:
                        failure = failure or exc
                        continue
                    if not matches:
                        failure = failure or FileExistsError("restore_media_target_changed")
                        continue
                except OSError as exc:
                    failure = failure or exc
                    continue
                try:
                    self._fsync_directory(self.root_dir)
                    entry.unlink()
                    removed += 1
                except OSError as exc:
                    failure = failure or exc
            else:
                try:
                    entry.unlink()
                    removed += 1
                except OSError as exc:
                    failure = failure or exc
        try:
            self._fsync_directory(stage)
            if changed_root:
                self._fsync_directory(self.root_dir)
        except OSError as exc:
            failure = failure or exc
        if failure is not None:
            raise failure
        if invalid_content:
            return 0
        marker = stage / _RESTORE_STAGE_MARKER
        if marker.exists() or marker.is_symlink():
            if not stat.S_ISREG(marker.lstat().st_mode):
                return 0
            marker.unlink()
            removed += 1
        stage.rmdir()
        self._fsync_directory(self.root_dir)
        return removed
