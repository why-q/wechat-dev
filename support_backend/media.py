"""Multimodal helpers: WeChat raw link/image parsing and local 0600 image storage."""

from __future__ import annotations

from collections.abc import Iterable
import hashlib
import os
from pathlib import Path
import stat
import uuid


from ._media_metadata import (
    MediaValidationError,
    STAFF_FEEDBACK_MAX_FILE_BYTES,
    STAFF_FEEDBACK_MAX_IMAGE_BYTES,
    STAFF_FEEDBACK_MAX_VIDEO_BYTES,
    StoredStaffFeedbackFile,
    _STAFF_FEEDBACK_DELETE_PREFIX,
    _STAFF_FEEDBACK_DELETE_RE,
    is_safe_staff_feedback_storage_name,
    sanitize_attachment_display_name,
    validate_staff_feedback_attachment,
)
from ._media_store import (
    MediaStore,
)
from ._media_metadata import (
    ALLOWED_INBOUND_IMAGE_MIMES as ALLOWED_INBOUND_IMAGE_MIMES,
    ALLOWED_OUTBOUND_WECHAT_IMAGE_MIMES as ALLOWED_OUTBOUND_WECHAT_IMAGE_MIMES,
    DEFAULT_CONTEXT_MEDIA_WINDOW_SECONDS as DEFAULT_CONTEXT_MEDIA_WINDOW_SECONDS,
    ImagePayloadMetadata as ImagePayloadMetadata,
    LinkMetadata as LinkMetadata,
    MAX_IMAGE_BYTES as MAX_IMAGE_BYTES,
    MAX_LINK_DESCRIPTION_CHARS as MAX_LINK_DESCRIPTION_CHARS,
    MAX_LINK_TITLE_CHARS as MAX_LINK_TITLE_CHARS,
    MAX_LINK_URL_CHARS as MAX_LINK_URL_CHARS,
    STAFF_FEEDBACK_MAX_ATTACHMENTS as STAFF_FEEDBACK_MAX_ATTACHMENTS,
    STAFF_FEEDBACK_MAX_FILENAME_CHARS as STAFF_FEEDBACK_MAX_FILENAME_CHARS,
    STAFF_FEEDBACK_MAX_TOTAL_BYTES as STAFF_FEEDBACK_MAX_TOTAL_BYTES,
    STAFF_FEEDBACK_MAX_VIDEOS as STAFF_FEEDBACK_MAX_VIDEOS,
    StoredMediaFile as StoredMediaFile,
    detect_image_mime as detect_image_mime,
    detect_staff_feedback_attachment as detect_staff_feedback_attachment,
    detect_video_mime as detect_video_mime,
    extract_image_metadata as extract_image_metadata,
    extract_link_metadata as extract_link_metadata,
    format_link_context_text as format_link_context_text,
    format_link_display_summary as format_link_display_summary,
    is_allowed_wechat_pic_url as is_allowed_wechat_pic_url,
    is_safe_storage_name as is_safe_storage_name,
    parse_link_metadata_json as parse_link_metadata_json,
    sanitize_http_url as sanitize_http_url,
    serialize_link_metadata as serialize_link_metadata,
    validate_image_bytes as validate_image_bytes,
)
from ._media_store import (
    finish_pending_uploads as finish_pending_uploads,
    recover_pending_uploads as recover_pending_uploads,
)


class StaffFeedbackMediaStore:
    """Local 0700/0600 store for staff-to-admin feedback images, screen videos, and safe documents."""

    def __init__(
        self,
        root_dir: str | Path,
        *,
        max_image_bytes: int = STAFF_FEEDBACK_MAX_IMAGE_BYTES,
        max_video_bytes: int = STAFF_FEEDBACK_MAX_VIDEO_BYTES,
        max_file_bytes: int = STAFF_FEEDBACK_MAX_FILE_BYTES,
    ) -> None:
        self.root_dir = Path(root_dir)
        self.max_image_bytes = max(1024, int(max_image_bytes))
        self.max_video_bytes = max(1024, int(max_video_bytes))
        self.max_file_bytes = max(1024, int(max_file_bytes))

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

    def resolve_safe_path(
        self, storage_name: str, *, require_exists: bool = True, feedback_id: int | None = None,
    ) -> Path | None:
        """Resolve a live attachment or its staged copy if the caller has its feedback row."""
        if not is_safe_staff_feedback_storage_name(storage_name) or self.root_dir.is_symlink():
            return None
        root = self.root_dir.resolve()
        candidate = root / storage_name
        if candidate.is_symlink():
            return None
        if not require_exists or candidate.is_file():
            return candidate
        if feedback_id is not None:
            staged = root / self._staged_delete_name(feedback_id, storage_name)
            if not staged.is_symlink() and staged.is_file():
                return staged
        return None

    def save_bytes(
        self,
        data: bytes,
        *,
        original_filename: str = "",
        pending: bool = False,
    ) -> StoredStaffFeedbackFile:
        """Persist a private attachment; pending uploads need their database outcome recorded."""
        kind, mime_type, ext = validate_staff_feedback_attachment(
            data,
            original_filename,
            max_image_bytes=self.max_image_bytes,
            max_video_bytes=self.max_video_bytes,
            max_file_bytes=self.max_file_bytes,
        )
        raw = bytes(data)
        safe_display = sanitize_attachment_display_name(original_filename, fallback_ext=ext)
        final_name = f"{uuid.uuid4().hex}{ext}"

        MediaStore._write_new_file(self._ensure_dir() / final_name, raw, pending=pending)

        digest = hashlib.sha256(raw).hexdigest()
        return StoredStaffFeedbackFile(
            storage_name=final_name,
            kind=kind,
            mime_type=mime_type,
            byte_size=len(raw),
            sha256=digest,
            original_filename=safe_display,
        )

    @staticmethod
    def sniff_header(path: Path, nbytes: int = 128) -> bytes:
        """Read leading header bytes from a stored attachment without loading entire videos."""
        try:
            with path.open("rb") as handle:
                return handle.read(max(1, int(nbytes)))
        except OSError:
            return b""

    @staticmethod
    def _staged_delete_name(feedback_id: int, name: str) -> str:
        return f"{_STAFF_FEEDBACK_DELETE_PREFIX}{feedback_id}-{name}"

    @staticmethod
    def _stat_delete_file(directory_fd: int, name: str) -> os.stat_result | None:
        try:
            info = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
        except FileNotFoundError:
            return None
        if not stat.S_ISREG(info.st_mode):
            raise OSError("invalid_staff_feedback_attachment_file")
        return info

    def stage_delete(self, feedback_id: int, storage_names: Iterable[str]) -> None:
        """Move attachments into hidden names that record their owner and original name."""
        try:
            directory_fd = os.open(self.root_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except FileNotFoundError:
            return
        try:
            for name in storage_names:
                if not is_safe_staff_feedback_storage_name(name):
                    raise OSError("invalid_staff_feedback_storage_name")
                staged = self._staged_delete_name(feedback_id, name)
                live = self._stat_delete_file(directory_fd, name)
                isolated = self._stat_delete_file(directory_fd, staged)
                if live is None:
                    continue  # Missing, or already staged by an interrupted attempt.
                if isolated is not None:
                    if os.path.samestat(live, isolated):
                        os.unlink(name, dir_fd=directory_fd)
                        continue
                    raise FileExistsError("staff_feedback_delete_stage_exists")
                os.rename(name, staged, src_dir_fd=directory_fd, dst_dir_fd=directory_fd)
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)

    def staged_delete_ids(self) -> set[int]:
        """Find feedback IDs with staged attachment files after a restart."""
        try:
            directory_fd = os.open(self.root_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except FileNotFoundError:
            return set()
        try:
            ids: set[int] = set()
            with os.scandir(directory_fd) as entries:
                for entry in entries:
                    match = _STAFF_FEEDBACK_DELETE_RE.fullmatch(entry.name)
                    if match and is_safe_staff_feedback_storage_name(match[2]):
                        fid = int(match[1])
                        if fid <= 2**63 - 1:
                            ids.add(fid)
            return ids
        finally:
            os.close(directory_fd)

    def finish_staged_delete(
        self, feedback_id: int, storage_names: Iterable[str], *, committed: bool,
    ) -> None:
        """Clean up committed deletes or restore indexed files without overwriting a live path."""
        try:
            directory_fd = os.open(self.root_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except FileNotFoundError:
            return
        try:
            failure: OSError | None = None
            for name in storage_names:
                if not is_safe_staff_feedback_storage_name(name):
                    continue
                staged = self._staged_delete_name(feedback_id, name)
                try:
                    isolated = self._stat_delete_file(directory_fd, staged)
                    if isolated is None:
                        continue
                    if not committed:
                        try:
                            os.link(staged, name, src_dir_fd=directory_fd, dst_dir_fd=directory_fd)
                        except FileExistsError:
                            live = self._stat_delete_file(directory_fd, name)
                            if live is None or not os.path.samestat(live, isolated):
                                raise
                    os.unlink(staged, dir_fd=directory_fd)
                except OSError as exc:
                    if failure is None:
                        failure = exc
            os.fsync(directory_fd)
            if failure is not None:
                raise failure
        finally:
            os.close(directory_fd)

    def delete_files(self, storage_names: Iterable[str], *, strict: bool = False) -> int:
        """Unlink named regular attachments, raising on unsafe paths or I/O errors in strict mode."""
        try:
            directory_fd = os.open(self.root_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except OSError:
            if strict:
                raise
            return 0
        removed = 0
        try:
            for name in storage_names:
                try:
                    if not is_safe_staff_feedback_storage_name(name):
                        raise OSError("invalid_staff_feedback_storage_name")
                    if not stat.S_ISREG(os.stat(name, dir_fd=directory_fd, follow_symlinks=False).st_mode):
                        raise OSError("invalid_staff_feedback_attachment_file")
                    os.unlink(name, dir_fd=directory_fd)
                    removed += 1
                except FileNotFoundError:
                    continue
                except OSError:
                    if strict:
                        raise
            if strict:
                # A retry may need to sync unlinks from a previous failure.
                os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
        return removed
