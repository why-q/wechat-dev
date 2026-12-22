"""Loader, dynamic overlay writer, and symmetric exact-alias matcher for `1.` preset FAQ markdown documents."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import unicodedata

from .shared import FRONTMATTER_RE, atomic_write_text

try:
    import yaml as _yaml
except ModuleNotFoundError:  # pragma: no cover - root venv without PyYAML
    _yaml = None

_UNSAFE_FILENAME_RE = re.compile(r'[/\\:*?"<>|\x00-\x1f\x7f]+')


def _strip_yaml_quotes(value: str) -> str:
    stripped = value.strip()
    if len(stripped) >= 2 and stripped[0] == '"' and stripped[-1] == '"':
        try:
            decoded = json.loads(stripped)
            if isinstance(decoded, str):
                return decoded
        except ValueError:
            pass
        return stripped[1:-1]
    if len(stripped) >= 2 and stripped[0] == "'" and stripped[-1] == "'":
        return stripped[1:-1].replace("''", "'")
    return stripped


def _fallback_parse_yaml_mapping(raw_yaml: str) -> dict[str, object]:
    """Minimal safe parser for flat frontmatter keys and indented dash lists."""
    parsed: dict[str, object] = {}
    current_list_key: str | None = None
    for raw_line in raw_yaml.splitlines():
        if not raw_line.strip() or raw_line.lstrip().startswith("#"):
            continue
        if current_list_key is not None and re.match(r"^[ \t]*-\s+", raw_line):
            item = re.sub(r"^[ \t]*-\s+", "", raw_line)
            target = parsed.get(current_list_key)
            if isinstance(target, list):
                target.append(_strip_yaml_quotes(item))
            continue
        current_list_key = None
        if ":" not in raw_line:
            continue
        key, value = raw_line.split(":", 1)
        clean_key = key.strip()
        if not clean_key:
            continue
        clean_val = value.strip()
        if not clean_val:
            parsed[clean_key] = []
            current_list_key = clean_key
        elif clean_val == "[]":
            parsed[clean_key] = []
        else:
            parsed[clean_key] = _strip_yaml_quotes(clean_val)
    return parsed


def split_frontmatter(raw_markdown: str) -> tuple[dict[str, object], str]:
    """Extract YAML frontmatter metadata dict (if present) and return (meta, body)."""
    normalized = raw_markdown.lstrip("\ufeff")
    match = FRONTMATTER_RE.match(normalized)
    if match is None:
        return {}, normalized.strip()
    raw_yaml = match.group(1) or ""
    parsed = _yaml.safe_load(raw_yaml) if _yaml is not None else _fallback_parse_yaml_mapping(raw_yaml)
    meta = parsed if isinstance(parsed, dict) else {}
    body = normalized[match.end() :].strip()
    return meta, body


def normalize_alias_text(text: str) -> str:
    """Apply symmetric normalization (NFKC, collapse space, strip trailing punctuation/symbols)."""
    nfkc = unicodedata.normalize("NFKC", text)
    collapsed = " ".join(nfkc.split()).strip()
    while collapsed:
        last_cat = unicodedata.category(collapsed[-1])
        if last_cat.startswith(("P", "S", "Z", "C")):
            collapsed = collapsed[:-1]
            continue
        break
    return " ".join(collapsed.split()).strip().casefold()


def _extract_preset_id(meta: dict[str, object], md_path: Path) -> str:
    raw_id = meta.get("id")
    if isinstance(raw_id, str) and raw_id.strip():
        return raw_id.strip()
    return re.sub(r"[^A-Za-z0-9_\u4e00-\u9fff]+", "_", md_path.stem).strip("_")


def _load_presets_from_dir(corpus_dir: Path, *, is_dynamic: bool) -> list[PresetDocument]:
    corpus_path = Path(corpus_dir)
    if not corpus_path.is_dir():
        return []
    presets: list[PresetDocument] = []
    seen_ids: set[str] = set()
    for md_path in sorted(corpus_path.glob("1.*.md")):
        raw = md_path.read_text(encoding="utf-8")
        meta, body = split_frontmatter(raw)
        if not body:
            continue
        preset = _preset_document(meta, body, md_path, is_dynamic=is_dynamic)
        if preset.preset_id in seen_ids:
            raise ValueError(f"Duplicate preset id: {preset.preset_id}")
        seen_ids.add(preset.preset_id)
        presets.append(preset)
    return presets


def _preset_document(
    meta: dict[str, object], body: str, md_path: Path, *, is_dynamic: bool
) -> PresetDocument:
    title = (
        str(meta.get("title")).strip()
        if isinstance(meta.get("title"), str) and str(meta.get("title")).strip()
        else md_path.stem.removeprefix("1.").strip()
    )
    raw_aliases = meta.get("aliases")
    aliases = (
        tuple(
            str(item).strip()
            for item in raw_aliases
            if isinstance(item, (str, int, float)) and str(item).strip()
        )
        if isinstance(raw_aliases, list)
        else ()
    )
    applicability = (
        str(meta.get("applicability")).strip()
        if isinstance(meta.get("applicability"), str)
        else ""
    )
    return PresetDocument(
        preset_id=_extract_preset_id(meta, md_path),
        title=title,
        aliases=aliases,
        applicability=applicability,
        body=body,
        source_path=md_path,
        is_dynamic=is_dynamic,
    )


def render_preset_markdown(
    *,
    preset_id: str,
    title: str,
    aliases: Sequence[str],
    applicability: str,
    body: str,
) -> str:
    """Render a `1.` preset markdown file with safe JSON-quoted YAML frontmatter."""
    clean_id = str(preset_id).strip()
    clean_title = str(title).strip()
    clean_applicability = str(applicability).strip()
    clean_body = str(body).strip()

    deduped_aliases: list[str] = []
    seen_aliases: set[str] = set()
    for raw_alias in aliases:
        alias = str(raw_alias).strip()
        if not alias or alias in seen_aliases:
            continue
        seen_aliases.add(alias)
        deduped_aliases.append(alias)

    lines = [
        "---",
        f"id: {json.dumps(clean_id, ensure_ascii=False)}",
        f"title: {json.dumps(clean_title, ensure_ascii=False)}",
    ]
    if deduped_aliases:
        lines.append("aliases:")
        for alias in deduped_aliases:
            lines.append(f"  - {json.dumps(alias, ensure_ascii=False)}")
    else:
        lines.append("aliases: []")
    lines.append(f"applicability: {json.dumps(clean_applicability, ensure_ascii=False)}")
    lines.append("---")
    frontmatter = "\n".join(lines)
    if clean_body:
        return f"{frontmatter}\n{clean_body}\n"
    return f"{frontmatter}\n"


def _sanitize_filename_segment(raw: str) -> str:
    text = raw.replace("..", "")
    text = _UNSAFE_FILENAME_RE.sub(" ", text)
    text = " ".join(text.split()).strip(" .")
    if len(text) > 60:
        text = text[:60].rstrip(" .")
    return text


def safe_preset_filename(title: str, preset_id: str) -> str:
    """Build a safe `1. <title>.md` filename, falling back to `preset_id` if title has no safe chars."""
    clean_title = _sanitize_filename_segment(str(title))
    if not clean_title:
        clean_title = _sanitize_filename_segment(str(preset_id))
    if not clean_title:
        clean_title = "preset"
    return f"1. {clean_title}.md"


def _existing_file_belongs_to_other(path: Path, preset_id: str) -> bool:
    if not path.exists():
        return False
    try:
        raw = path.read_text(encoding="utf-8")
        meta, _ = split_frontmatter(raw)
    except Exception:
        return True
    return _extract_preset_id(meta, path) != preset_id


def _resolve_preset_target_path(directory: Path, filename: str, preset_id: str) -> Path:
    candidate = directory / filename
    if not _existing_file_belongs_to_other(candidate, preset_id):
        return candidate
    stem = candidate.stem
    safe_id = _sanitize_filename_segment(preset_id) or "id"
    disambiguated = directory / f"{stem}-{safe_id}{candidate.suffix}"
    if not _existing_file_belongs_to_other(disambiguated, preset_id):
        return disambiguated
    idx = 2
    while True:
        numbered = directory / f"{stem}-{safe_id}-{idx}{candidate.suffix}"
        if not _existing_file_belongs_to_other(numbered, preset_id):
            return numbered
        idx += 1


def _remove_stale_preset_files(directory: Path, preset_id: str, keep_path: Path) -> None:
    keep_resolved = keep_path.resolve()
    for existing in sorted(directory.glob("1.*.md")):
        if existing.resolve() == keep_resolved:
            continue
        try:
            raw = existing.read_text(encoding="utf-8")
            meta, _ = split_frontmatter(raw)
        except Exception:
            continue
        if _extract_preset_id(meta, existing) == preset_id:
            existing.unlink(missing_ok=True)


def snapshot_dynamic_preset_files(dynamic_dir: Path, preset_id: str) -> dict[Path, str]:
    """Capture existing dynamic markdown files owned by `preset_id` for rollback."""
    dynamic_path = Path(dynamic_dir)
    clean_id = str(preset_id).strip()
    snapshot: dict[Path, str] = {}
    if not clean_id or not dynamic_path.is_dir():
        return snapshot
    for existing in sorted(dynamic_path.glob("1.*.md")):
        try:
            raw = existing.read_text(encoding="utf-8")
            meta, _ = split_frontmatter(raw)
        except Exception:
            continue
        if _extract_preset_id(meta, existing) == clean_id:
            snapshot[existing] = raw
    return snapshot


def restore_dynamic_preset_files(
    dynamic_dir: Path,
    preset_id: str,
    snapshot: Mapping[Path, str],
    written_path: Path | None = None,
    *,
    file_mode: int = 0o600,
    dir_mode: int = 0o700,
) -> None:
    """Restore dynamic preset files owned by `preset_id` back to `snapshot`."""
    dynamic_path = Path(dynamic_dir)
    clean_id = str(preset_id).strip()
    snapshot_resolved = {p.resolve() for p in snapshot}
    if written_path is not None and written_path.resolve() not in snapshot_resolved:
        written_path.unlink(missing_ok=True)
    if clean_id and dynamic_path.is_dir():
        for existing in sorted(dynamic_path.glob("1.*.md")):
            if existing.resolve() in snapshot_resolved:
                continue
            try:
                raw = existing.read_text(encoding="utf-8")
                meta, _ = split_frontmatter(raw)
            except Exception:
                continue
            if _extract_preset_id(meta, existing) == clean_id:
                existing.unlink(missing_ok=True)
    for path, content in snapshot.items():
        atomic_write_text(path, content, mode=file_mode, dir_mode=dir_mode)


def write_dynamic_preset(
    dynamic_dir: Path,
    *,
    preset_id: str,
    title: str,
    aliases: Sequence[str],
    applicability: str,
    body: str,
    file_mode: int = 0o600,
    dir_mode: int = 0o700,
) -> Path:
    """Atomically write a dynamic `1.` preset markdown file and clean stale renamed files."""
    dynamic_path = Path(dynamic_dir)
    existed = dynamic_path.exists()
    dynamic_path.mkdir(mode=dir_mode, parents=True, exist_ok=True)
    if not existed:
        os.chmod(dynamic_path, dir_mode)

    clean_id = str(preset_id).strip()
    snapshot = snapshot_dynamic_preset_files(dynamic_path, clean_id)
    rendered = render_preset_markdown(
        preset_id=clean_id,
        title=title,
        aliases=aliases,
        applicability=applicability,
        body=body,
    )

    target_path = _resolve_preset_target_path(dynamic_path, safe_preset_filename(title, clean_id), clean_id)
    atomic_write_text(target_path, rendered, mode=file_mode, dir_mode=dir_mode)

    # Re-parse written file to verify YAML frontmatter and body integrity.
    try:
        parsed_meta, parsed_body = split_frontmatter(target_path.read_text(encoding="utf-8"))
        if str(parsed_meta.get("id") or "").strip() != clean_id or not parsed_body:
            raise ValueError(f"Written preset failed frontmatter sanity check: {target_path}")
    except Exception:
        restore_dynamic_preset_files(
            dynamic_path,
            clean_id,
            snapshot,
            target_path,
            file_mode=file_mode,
            dir_mode=dir_mode,
        )
        raise

    _remove_stale_preset_files(dynamic_path, clean_id, target_path)
    return target_path


def delete_dynamic_preset(dynamic_dir: Path, preset_id: str) -> list[Path]:
    """Safely remove all `1.*.md` files in `dynamic_dir` owned by `preset_id`."""
    dynamic_path = Path(dynamic_dir)
    clean_id = str(preset_id or "").strip()
    if not clean_id or dynamic_path.is_symlink() or not dynamic_path.is_dir():
        return []
    root = dynamic_path.resolve()
    deleted: list[Path] = []
    for existing in sorted(dynamic_path.glob("1.*.md")):
        if existing.is_symlink():
            continue
        try:
            resolved = existing.resolve()
        except OSError:
            continue
        if resolved.parent != root or not resolved.is_file():
            continue
        try:
            raw = existing.read_text(encoding="utf-8")
            meta, _ = split_frontmatter(raw)
        except Exception:
            continue
        if _extract_preset_id(meta, existing) == clean_id:
            try:
                existing.unlink()
                deleted.append(existing)
            except FileNotFoundError:
                continue
    return deleted


def export_dynamic_presets(dynamic_dir: Path, target_corpus_dir: Path) -> list[Path]:
    """Copy/sync dynamic `1.*.md` presets into a target corpus directory."""
    src_dir = Path(dynamic_dir)
    if not src_dir.is_dir():
        return []
    dst_dir = Path(target_corpus_dir)
    dst_dir.mkdir(parents=True, exist_ok=True)

    written: list[Path] = []
    for src_path in sorted(src_dir.glob("1.*.md")):
        raw = src_path.read_text(encoding="utf-8")
        meta, body = split_frontmatter(raw)
        if not body:
            continue
        preset_id = _extract_preset_id(meta, src_path)
        target_path = _resolve_preset_target_path(dst_dir, src_path.name, preset_id)
        atomic_write_text(target_path, raw, mode=0o644, dir_mode=0o755)
        _remove_stale_preset_files(dst_dir, preset_id, target_path)
        written.append(target_path)
    return written


@dataclass(frozen=True, slots=True)
class PresetDocument:
    """A single approved `1.` fixed answer with aliases and applicability."""

    preset_id: str
    title: str
    aliases: tuple[str, ...]
    applicability: str
    body: str
    source_path: Path
    is_dynamic: bool = False


class PresetConflictError(ValueError):
    def __init__(self, preset: PresetDocument, message: str) -> None:
        super().__init__(message)
        self.source_path = preset.source_path


class PresetCatalog:
    """In-memory catalog of `1.` preset answers with collision-free exact alias lookup."""

    def __init__(self, presets: list[PresetDocument]) -> None:
        self._presets: tuple[PresetDocument, ...] = tuple(presets)
        self._by_id: dict[str, PresetDocument] = {}
        self._alias_map: dict[str, PresetDocument] = {}

        for preset in self._presets:
            if preset.preset_id in self._by_id:
                raise PresetConflictError(preset, f"Duplicate preset id: {preset.preset_id}")
            self._by_id[preset.preset_id] = preset
            for alias in preset.aliases:
                key = normalize_alias_text(alias)
                if not key:
                    continue
                existing = self._alias_map.get(key)
                if existing is not None and existing.preset_id != preset.preset_id:
                    raise PresetConflictError(
                        preset, f"Normalized alias {key!r} maps to multiple presets: "
                        f"{existing.preset_id} and {preset.preset_id}"
                    )
                self._alias_map[key] = preset

    @classmethod
    def from_dir(cls, presets_dir: Path, *, is_dynamic: bool = True) -> "PresetCatalog":
        """Load all `1.*.md` presets from a single unified directory."""
        presets = _load_presets_from_dir(Path(presets_dir), is_dynamic=is_dynamic)
        return cls(presets)

    @classmethod
    def from_corpus_dirs(
        cls,
        static_dir: Path | None,
        dynamic_dir: Path | None = None,
    ) -> "PresetCatalog":
        if (
            static_dir is not None
            and dynamic_dir is not None
            and Path(static_dir).resolve() == Path(dynamic_dir).resolve()
        ):
            return cls.from_dir(Path(dynamic_dir), is_dynamic=True)
        static_presets = (
            _load_presets_from_dir(Path(static_dir), is_dynamic=False)
            if static_dir is not None
            else []
        )
        dynamic_presets = (
            _load_presets_from_dir(Path(dynamic_dir), is_dynamic=True)
            if dynamic_dir is not None and Path(dynamic_dir).is_dir()
            else []
        )
        dynamic_by_id = {preset.preset_id: preset for preset in dynamic_presets}

        merged: list[PresetDocument] = []
        replaced_ids: set[str] = set()
        for preset in static_presets:
            override = dynamic_by_id.get(preset.preset_id)
            if override is not None:
                merged.append(override)
                replaced_ids.add(preset.preset_id)
            else:
                merged.append(preset)

        for preset in dynamic_presets:
            if preset.preset_id not in replaced_ids:
                merged.append(preset)

        return cls(merged)

    @classmethod
    def from_corpus_dir(cls, corpus_dir: Path) -> "PresetCatalog":
        return cls.from_corpus_dirs(corpus_dir, None)

    @property
    def presets(self) -> tuple[PresetDocument, ...]:
        return self._presets

    def get_by_id(self, preset_id: str) -> PresetDocument | None:
        return self._by_id.get(preset_id)

    def match_exact(self, question: str) -> PresetDocument | None:
        """Return matching preset only on whole-message normalized exact alias hit."""
        key = normalize_alias_text(question)
        if not key:
            return None
        return self._alias_map.get(key)
