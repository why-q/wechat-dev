"""Static data and helpers for media."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import json
from pathlib import Path
import re
from typing import Any
from urllib.parse import urlsplit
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
