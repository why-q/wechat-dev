"""Multimodal helpers: WeChat raw link/image parsing and local 0600 image storage."""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterable, Mapping
from contextlib import suppress
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import stat
from threading import Lock
from typing import Any
from urllib.parse import urlsplit
import uuid
import xml.etree.ElementTree as ET

from defusedxml import ElementTree as SafeET
from defusedxml.common import DefusedXmlException

DEFAULT_CONTEXT_MEDIA_WINDOW_SECONDS = 180.0
MAX_IMAGE_BYTES = 10 * 1024 * 1024  # 10 MB (WeChat temporary image upload limit)
MAX_LINK_TITLE_CHARS = 240
MAX_LINK_DESCRIPTION_CHARS = 500
MAX_LINK_URL_CHARS = 2048

STAFF_FEEDBACK_MAX_ATTACHMENTS = 6
STAFF_FEEDBACK_MAX_VIDEOS = 2
STAFF_FEEDBACK_MAX_IMAGE_BYTES = 10 * 1024 * 1024  # 10 MB
STAFF_FEEDBACK_MAX_VIDEO_BYTES = 50 * 1024 * 1024  # 50 MB
STAFF_FEEDBACK_MAX_FILE_BYTES = 10 * 1024 * 1024  # 10 MB
STAFF_FEEDBACK_MAX_TOTAL_BYTES = 80 * 1024 * 1024  # 80 MB
STAFF_FEEDBACK_MAX_FILENAME_CHARS = 120

ALLOWED_INBOUND_IMAGE_MIMES = frozenset(
    {
        "image/jpeg",
        "image/png",
        "image/gif",
        "image/webp",
    }
)
ALLOWED_OUTBOUND_WECHAT_IMAGE_MIMES = frozenset(
    {
        "image/jpeg",
        "image/png",
        "image/gif",
    }
)
_MIME_TO_EXT: dict[str, str] = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/gif": ".gif",
    "image/webp": ".webp",
}
_EXT_TO_MIME: dict[str, str] = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".gif": "image/gif",
    ".webp": "image/webp",
}
_SAFE_STORAGE_NAME_RE = re.compile(r"[a-f0-9]{32}\.(?:jpg|png|gif|webp)")
_TEMP_STORAGE_NAME_RE = re.compile(r"\.tmp-[a-f0-9]{32}")
_PENDING_UPLOAD_DIR = ".pending-uploads"
_PENDING_UPLOAD_OWNER = ".wechat-media-uploads-v1"
_PENDING_UPLOAD_INIT_LOCK = Lock()
_RESTORE_STAGE_NAME_RE = re.compile(r"\.restore-[a-f0-9]{32}")
_RESTORE_STAGE_MARKER = ".owner"
_RESTORE_STAGE_MARKER_BYTES = b"wechat-media-restore-stage-v1\n"
_SAFE_STAFF_FEEDBACK_STORAGE_NAME_RE = re.compile(
    r"^[a-f0-9]{32}\.(?:jpg|png|gif|webp|mp4|webm|mov|mkv|pdf|txt|log|md|csv|json)$"
)
_STAFF_FEEDBACK_DELETE_PREFIX = ".delete-feedback-"
_STAFF_FEEDBACK_DELETE_RE = re.compile(r"\.delete-feedback-([1-9][0-9]{0,18})-(.+)")
_STAFF_FEEDBACK_TEXT_EXT_TO_MIME: dict[str, str] = {
    ".txt": "text/plain",
    ".log": "text/plain",
    ".md": "text/plain",
    ".csv": "text/csv",
    ".json": "application/json",
}
_STAFF_FEEDBACK_HTML_SIGNATURES: tuple[bytes, ...] = (
    b"<!doctype",
    b"<html",
    b"<script",
    b"<svg",
)
_ALLOWED_MP4_BRANDS: frozenset[bytes] = frozenset(
    {
        b"isom",
        b"iso2",
        b"iso3",
        b"iso4",
        b"iso5",
        b"iso6",
        b"mp41",
        b"mp42",
        b"avc1",
        b"M4V ",
        b"M4VH",
        b"M4VP",
        b"f4v ",
        b"dash",
        b"msdh",
        b"msix",
        b"3gp4",
        b"3gp5",
        b"3gp6",
        b"mp71",
    }
)
_REJECTED_ISO_BRANDS: frozenset[bytes] = frozenset(
    {
        b"heic",
        b"heix",
        b"hevc",
        b"hevx",
        b"mif1",
        b"msf1",
        b"avif",
        b"avis",
        b"M4A ",
    }
)
_WECHAT_PIC_HOST_SUFFIXES = (
    "qpic.cn",
    "qq.com",
    "wechat.com",
)


class MediaValidationError(ValueError):
    """Raised when an image payload or media identifier fails validation."""


@dataclass(frozen=True, slots=True)
class LinkMetadata:
    """Validated link card or bare URL metadata extracted from an inbound message."""

    url: str
    title: str = ""
    description: str = ""

    def to_dict(self) -> dict[str, str]:
        return {
            "url": self.url,
            "title": self.title,
            "description": self.description,
        }


@dataclass(frozen=True, slots=True)
class ImagePayloadMetadata:
    """WeChat inbound image callback identifiers extracted from raw payload."""

    media_id: str = ""
    pic_url: str = ""


@dataclass(frozen=True, slots=True)
class StoredMediaFile:
    """Metadata returned after safely writing validated image bytes to disk."""

    storage_name: str
    mime_type: str
    byte_size: int
    sha256: str
    is_gif: bool = False


@dataclass(frozen=True, slots=True)
class StoredStaffFeedbackFile:
    """Metadata returned after safely writing a validated staff-feedback attachment."""

    storage_name: str
    kind: str
    mime_type: str
    byte_size: int
    sha256: str
    original_filename: str


def sanitize_http_url(raw: object, *, max_chars: int = MAX_LINK_URL_CHARS) -> str:
    """Return a clean http(s) URL without control characters, or empty string if unsafe."""
    if not isinstance(raw, str):
        return ""
    cleaned = raw.strip()
    if not cleaned or len(cleaned) > max_chars:
        return ""
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in cleaned):
        return ""
    if cleaned.lower().startswith("www."):
        cleaned = "https://" + cleaned
    try:
        parsed = urlsplit(cleaned)
        _ = parsed.port
    except ValueError:
        return ""
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc or not parsed.hostname:
        return ""
    if parsed.username or parsed.password or "@" in parsed.netloc:
        return ""
    return cleaned


def is_allowed_wechat_pic_url(raw_url: str) -> bool:
    """Return True only for https/http URLs hosted on official WeChat image CDN domains."""
    clean = sanitize_http_url(raw_url)
    if not clean:
        return False
    host = (urlsplit(clean).hostname or "").strip().lower().rstrip(".")
    if not host:
        return False
    return any(host == suffix or host.endswith("." + suffix) for suffix in _WECHAT_PIC_HOST_SUFFIXES)


def _clean_text_field(value: object, *, max_chars: int) -> str:
    if not isinstance(value, str):
        return ""
    collapsed = " ".join(value.split()).strip()
    if len(collapsed) > max_chars:
        return collapsed[: max(0, max_chars - 1)].rstrip() + "…"
    return collapsed


def _parse_raw_wechat_fields(raw_body: str) -> dict[str, str]:
    """Extract scalar top-level XML or JSON fields from a WeChat callback raw_body."""
    text = (raw_body or "").strip()
    if not text:
        return {}
    if text.startswith("{"):
        try:
            parsed = json.loads(text)
        except (ValueError, TypeError):
            return {}
        if not isinstance(parsed, dict):
            return {}
        out: dict[str, str] = {}
        for k, v in parsed.items():
            if not isinstance(k, str):
                continue
            if isinstance(v, str):
                out[k] = v
            elif type(v) is int:
                out[k] = str(v)
        return out
    if text.startswith("<"):
        try:
            root = SafeET.fromstring(text, forbid_dtd=True)
        except (ET.ParseError, DefusedXmlException, ValueError):
            return {}
        if root.tag != "xml":
            return {}
        out = {}
        for child in root:
            if isinstance(child.tag, str) and child.text is not None:
                out[child.tag] = child.text
        return out
    return {}


def extract_link_metadata(
    *,
    msg_type: str,
    content: str = "",
    raw_body: str = "",
    payload: Mapping[str, Any] | None = None,
) -> LinkMetadata | None:
    """Extract validated LinkMetadata from a WeChat `link` callback or bare-URL text message."""
    mtype = (msg_type or "").strip().lower()
    raw_fields = _parse_raw_wechat_fields(raw_body)
    payload_map = payload if isinstance(payload, Mapping) else {}

    def _pick(*keys: str) -> str:
        for key in keys:
            val = raw_fields.get(key)
            if isinstance(val, str) and val.strip():
                return val
            pval = payload_map.get(key)
            if isinstance(pval, str) and pval.strip():
                return pval
        return ""

    if mtype == "link":
        url = sanitize_http_url(_pick("Url", "url"))
        title = _clean_text_field(_pick("Title", "title"), max_chars=MAX_LINK_TITLE_CHARS)
        desc = _clean_text_field(_pick("Description", "description"), max_chars=MAX_LINK_DESCRIPTION_CHARS)
        if not url and not title and not desc:
            return None
        return LinkMetadata(url=url, title=title, description=desc)

    if mtype == "text":
        tokens = [tok.strip() for tok in (content or "").split() if tok.strip()]
        if not tokens:
            return None
        urls = [sanitize_http_url(tok) for tok in tokens]
        if urls and all(urls):
            return LinkMetadata(url=urls[0], title="", description="")
    return None


def extract_image_metadata(
    *,
    msg_type: str,
    raw_body: str = "",
    payload: Mapping[str, Any] | None = None,
) -> ImagePayloadMetadata | None:
    """Extract WeChat MediaId and PicUrl from a WeChat `image` callback."""
    if (msg_type or "").strip().lower() != "image":
        return None
    raw_fields = _parse_raw_wechat_fields(raw_body)
    payload_map = payload if isinstance(payload, Mapping) else {}

    def _pick(*keys: str) -> str:
        for key in keys:
            val = raw_fields.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
            pval = payload_map.get(key)
            if isinstance(pval, str) and pval.strip():
                return pval.strip()
        return ""

    media_id = _pick("MediaId", "media_id")[:256]
    pic_url = sanitize_http_url(_pick("PicUrl", "pic_url"))
    return ImagePayloadMetadata(media_id=media_id, pic_url=pic_url)


def serialize_link_metadata(meta: LinkMetadata | Mapping[str, Any] | None) -> str:
    """Serialize LinkMetadata to compact JSON, or empty string when absent."""
    if meta is None:
        return ""
    if isinstance(meta, LinkMetadata):
        data = meta.to_dict()
    else:
        url = sanitize_http_url(meta.get("url"))
        title = _clean_text_field(meta.get("title"), max_chars=MAX_LINK_TITLE_CHARS)
        desc = _clean_text_field(meta.get("description"), max_chars=MAX_LINK_DESCRIPTION_CHARS)
        if not url and not title and not desc:
            return ""
        data = {"url": url, "title": title, "description": desc}
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"))


def parse_link_metadata_json(raw_json: object) -> dict[str, str] | None:
    """Parse stored link_meta_json back into a sanitized dict, or None."""
    if not isinstance(raw_json, str) or not raw_json.strip():
        return None
    try:
        parsed = json.loads(raw_json)
    except ValueError:
        return None
    if not isinstance(parsed, dict):
        return None
    url = sanitize_http_url(parsed.get("url"))
    title = _clean_text_field(parsed.get("title"), max_chars=MAX_LINK_TITLE_CHARS)
    desc = _clean_text_field(parsed.get("description"), max_chars=MAX_LINK_DESCRIPTION_CHARS)
    if not url and not title and not desc:
        return None
    return {"url": url, "title": title, "description": desc}


def format_link_context_text(
    meta: LinkMetadata | Mapping[str, Any] | None,
    *,
    prefix: str = "附带链接",
) -> str:
    """Format LinkMetadata into concise, readable context text for AI triage or case logs."""
    if meta is None:
        return ""
    if isinstance(meta, LinkMetadata):
        title, desc, url = meta.title, meta.description, meta.url
    else:
        title = _clean_text_field(meta.get("title"), max_chars=MAX_LINK_TITLE_CHARS)
        desc = _clean_text_field(meta.get("description"), max_chars=MAX_LINK_DESCRIPTION_CHARS)
        url = sanitize_http_url(meta.get("url"))
    parts: list[str] = []
    if title:
        parts.append(f"标题：{title}")
    if desc and desc != title:
        parts.append(f"摘要：{desc}")
    if url:
        parts.append(f"链接：{url}")
    if not parts:
        return ""
    return f"[{prefix}] " + "｜".join(parts)


def format_link_display_summary(meta: LinkMetadata | Mapping[str, Any] | None) -> str:
    """Return a short human-readable summary string for inbound_events.content or notifications."""
    if meta is None:
        return ""
    if isinstance(meta, LinkMetadata):
        title, url = meta.title, meta.url
    else:
        title = _clean_text_field(meta.get("title"), max_chars=MAX_LINK_TITLE_CHARS)
        url = sanitize_http_url(meta.get("url"))
    if title:
        return title
    return url


def detect_image_mime(data: bytes) -> tuple[str, str] | None:
    """Detect raster image MIME and canonical extension strictly from file header magic bytes."""
    if not data or len(data) < 12:
        return None
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg", ".jpg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png", ".png"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif", ".gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp", ".webp"
    return None


def validate_image_bytes(
    data: bytes,
    *,
    max_bytes: int = MAX_IMAGE_BYTES,
    outbound_wechat_only: bool = False,
) -> tuple[str, str]:
    """Validate image magic bytes and byte length; return `(mime_type, ext)` or raise MediaValidationError."""
    if not isinstance(data, (bytes, bytearray)) or not data:
        raise MediaValidationError("empty_image")
    raw = bytes(data)
    if len(raw) > max_bytes:
        raise MediaValidationError("image_too_large")
    detected = detect_image_mime(raw)
    if detected is None:
        raise MediaValidationError("unsupported_image_format")
    mime_type, ext = detected
    allowed = ALLOWED_OUTBOUND_WECHAT_IMAGE_MIMES if outbound_wechat_only else ALLOWED_INBOUND_IMAGE_MIMES
    if mime_type not in allowed:
        raise MediaValidationError("unsupported_wechat_outbound_format")
    return mime_type, ext


def is_safe_storage_name(name: object) -> bool:
    """Return True iff `name` matches our strict flat UUID+ext filename grammar."""
    return isinstance(name, str) and _SAFE_STORAGE_NAME_RE.fullmatch(name) is not None


def _owned_pending_upload_dir(root: Path) -> Path | None:
    stage = root / _PENDING_UPLOAD_DIR
    try:
        if not stat.S_ISDIR(root.lstat().st_mode) or not stat.S_ISDIR(stage.lstat().st_mode):
            return None
        owner = (stage / _PENDING_UPLOAD_OWNER).lstat()
    except FileNotFoundError:
        return None
    return stage if stat.S_ISREG(owner.st_mode) and owner.st_size == 0 else None


def _ensure_pending_upload_dir(root: Path) -> Path:
    with _PENDING_UPLOAD_INIT_LOCK:
        owned = _owned_pending_upload_dir(root)
        if owned is not None:
            return owned
        stage = root / _PENDING_UPLOAD_DIR
        stage.mkdir(mode=0o700, exist_ok=True)
        if not stat.S_ISDIR(stage.lstat().st_mode) or next(stage.iterdir(), None) is not None:
            raise FileExistsError("invalid_pending_upload_directory")
        stage.chmod(0o700)
        # The empty marker is created atomically, before any payload can be written.
        (stage / _PENDING_UPLOAD_OWNER).touch(mode=0o600, exist_ok=False)
        return stage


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


def sanitize_attachment_display_name(raw: str, *, fallback_ext: str = "") -> str:
    """Return a safe display filename stripped of path segments, leading dots, and control chars."""
    text = str(raw or "").replace("\x00", "")
    # Split on both POSIX and Windows separators regardless of host platform.
    leaf = re.split(r"[\\/]+", text)[-1]
    cleaned_chars = [ch for ch in leaf if ord(ch) >= 0x20 and ord(ch) != 0x7F]
    collapsed = " ".join("".join(cleaned_chars).split()).strip().lstrip(".")
    if not collapsed:
        ext = str(fallback_ext or "").strip()
        if ext and not ext.startswith("."):
            ext = "." + ext
        return f"attachment{ext}"
    if len(collapsed) > STAFF_FEEDBACK_MAX_FILENAME_CHARS:
        stem, _, suffix = collapsed.rpartition(".")
        if stem and suffix and len(suffix) <= 12:
            keep = max(1, STAFF_FEEDBACK_MAX_FILENAME_CHARS - len(suffix) - 1)
            collapsed = f"{stem[:keep]}.{suffix}"
        else:
            collapsed = collapsed[:STAFF_FEEDBACK_MAX_FILENAME_CHARS]
    return collapsed


def is_safe_staff_feedback_storage_name(name: object) -> bool:
    """Return True iff `name` matches our strict flat UUID+ext grammar for staff feedback."""
    return isinstance(name, str) and _SAFE_STAFF_FEEDBACK_STORAGE_NAME_RE.fullmatch(name) is not None


def detect_video_mime(data: bytes) -> tuple[str, str] | None:
    """Detect MP4/MOV/WebM/MKV video MIME and canonical extension from magic header bytes."""
    if not data:
        return None
    if len(data) >= 12 and data[4:8] == b"ftyp":
        box_len = int.from_bytes(data[:4], "big")
        if box_len != 0 and not (12 <= box_len <= 4096):
            return None
        major = data[8:12]
        scan_end = min(len(data), box_len if box_len else 128, 128)
        compat_brands: list[bytes] = []
        pos = 16
        while pos + 4 <= scan_end:
            compat_brands.append(data[pos : pos + 4])
            pos += 4
        if major in _REJECTED_ISO_BRANDS:
            return None
        if major == b"qt  ":
            return "video/quicktime", ".mov"
        if major in _ALLOWED_MP4_BRANDS or any(b in _ALLOWED_MP4_BRANDS for b in compat_brands):
            return "video/mp4", ".mp4"
        if b"qt  " in compat_brands:
            return "video/quicktime", ".mov"
        return None
    if len(data) >= 16 and data[:4] == b"\x1a\x45\xdf\xa3":
        head = data[:96].lower()
        if b"webm" in head:
            return "video/webm", ".webm"
        if b"matroska" in head:
            return "video/x-matroska", ".mkv"
        return None
    return None


def detect_staff_feedback_attachment(data: bytes, filename: str = "") -> tuple[str, str, str] | None:
    """Detect `(kind, mime_type, canonical_ext)` for an allowed staff-feedback attachment."""
    if not data:
        return None
    img = detect_image_mime(data)
    if img is not None:
        return "image", img[0], img[1]
    vid = detect_video_mime(data)
    if vid is not None:
        return "video", vid[0], vid[1]
    if data[:5] == b"%PDF-":
        return "file", "application/pdf", ".pdf"

    suffix = Path(sanitize_attachment_display_name(filename)).suffix.lower()
    if suffix in _STAFF_FEEDBACK_TEXT_EXT_TO_MIME:
        if b"\x00" in data:
            return None
        try:
            data.decode("utf-8")
        except UnicodeDecodeError:
            return None
        trimmed = data.lstrip().lower()
        if any(trimmed.startswith(sig) for sig in _STAFF_FEEDBACK_HTML_SIGNATURES):
            return None
        return "file", _STAFF_FEEDBACK_TEXT_EXT_TO_MIME[suffix], suffix
    return None


def validate_staff_feedback_attachment(
    data: bytes,
    filename: str = "",
    *,
    max_image_bytes: int = STAFF_FEEDBACK_MAX_IMAGE_BYTES,
    max_video_bytes: int = STAFF_FEEDBACK_MAX_VIDEO_BYTES,
    max_file_bytes: int = STAFF_FEEDBACK_MAX_FILE_BYTES,
) -> tuple[str, str, str]:
    """Validate staff-feedback attachment magic bytes and kind-specific size limits."""
    if not isinstance(data, (bytes, bytearray)) or not data:
        raise MediaValidationError("empty_attachment")
    raw = bytes(data)
    detected = detect_staff_feedback_attachment(raw, filename)
    if detected is None:
        raise MediaValidationError("unsupported_attachment_format")
    kind, mime_type, ext = detected
    limit = (
        max_image_bytes
        if kind == "image"
        else (max_video_bytes if kind == "video" else max_file_bytes)
    )
    if len(raw) > limit:
        raise MediaValidationError("attachment_too_large")
    return kind, mime_type, ext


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
