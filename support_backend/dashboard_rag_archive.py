from __future__ import annotations

from collections.abc import Sequence
import io
from pathlib import (
    Path,
    PurePosixPath,
)
import stat
import zipfile
from .assets_migration import (
    resolve_active_corpus_dirs,
    resolve_active_presets_dirs,
)
from .filter_rules import (
    FilterRuleCatalog,
    VALID_FILTER_CATEGORIES,
    render_filter_rule_markdown,
)
from .policies import (
    PolicyCatalog,
    REQUIRED_SYSTEM_POLICY_IDS,
    render_policy_markdown,
)
from .presets import split_frontmatter
from .prompts import (
    PromptCatalog,
    REQUIRED_SYSTEM_PROMPT_IDS,
    render_prompt_markdown,
)
from .templates import (
    REQUIRED_SYSTEM_TEMPLATE_IDS,
    TemplateCatalog,
    render_template_markdown,
)
from .dashboard_rag_constants import (
    MAX_UPLOAD_FILE_BYTES,
    MAX_ZIP_IMPORT_FILES,
    MAX_ZIP_IMPORT_TOTAL_BYTES,
    VALID_EXPORT_SCOPES,
    _MAX_ZIP_IMPORT_DIRECTORY_BYTES,
    _MAX_ZIP_IMPORT_ENTRIES,
    _POLICY_CLASSIFY_KEYS,
    _PROMPT_CLASSIFY_KEYS,
    _ZIP_DIRECTORY_HEADER,
)
from .dashboard_rag_inventory import (
    _load_presets_safely,
)

class _ZipDirectoryTooLarge(zipfile.BadZipFile):
    pass
def _preflight_zip_directory(
    payload: bytes, *, max_directory_bytes: int, max_entries: int,
) -> io.BytesIO:
    """Bound the directory that ZipFile will read and parse into ZipInfo objects."""
    stream = io.BytesIO(payload)
    try:
        # Use ZipFile's bounded footer lookup so it cannot pick a different end record.
        end_record = zipfile._EndRecData(stream)
    except OSError as exc:
        raise zipfile.BadZipFile("Cannot read ZIP end record") from exc
    if end_record is None or len(end_record[zipfile._ECD_COMMENT]) != end_record[zipfile._ECD_COMMENT_SIZE]:
        raise zipfile.BadZipFile("Missing or truncated ZIP end record")

    directory_bytes = end_record[zipfile._ECD_SIZE]
    declared_entries = end_record[zipfile._ECD_ENTRIES_TOTAL]
    if directory_bytes > max_directory_bytes or declared_entries > max_entries:
        raise _ZipDirectoryTooLarge("ZIP directory exceeds import limits")
    if (
        end_record[zipfile._ECD_DISK_NUMBER]
        or end_record[zipfile._ECD_DISK_START]
        or end_record[zipfile._ECD_ENTRIES_THIS_DISK] != declared_entries
    ):
        raise zipfile.BadZipFile("Unsupported split ZIP archive")

    directory_end = end_record[zipfile._ECD_LOCATION]
    if (
        end_record[zipfile._ECD_SIGNATURE] == zipfile.stringEndArchive64
        and payload.startswith(zipfile.stringEndArchive, directory_end)
    ):
        # Older Python versions leave the location at the classic record for ZIP64.
        directory_end -= zipfile.sizeEndCentDir64 + zipfile.sizeEndCentDir64Locator
    position = directory_end - directory_bytes
    if position < end_record[zipfile._ECD_OFFSET]:
        raise zipfile.BadZipFile("Invalid ZIP directory offset")

    entries = 0
    while position < directory_end:
        if entries == max_entries:
            raise _ZipDirectoryTooLarge("ZIP directory contains too many entries")
        if (
            directory_end - position < _ZIP_DIRECTORY_HEADER.size
            or not payload.startswith(zipfile.stringCentralDir, position)
        ):
            raise zipfile.BadZipFile("Invalid ZIP directory header")
        name_bytes, extra_bytes, comment_bytes = _ZIP_DIRECTORY_HEADER.unpack_from(payload, position)
        position += _ZIP_DIRECTORY_HEADER.size + name_bytes + extra_bytes + comment_bytes
        if position > directory_end:
            raise zipfile.BadZipFile("Truncated ZIP directory entry")
        entries += 1
    if entries != declared_entries:
        raise zipfile.BadZipFile("ZIP directory entry count does not match end record")
    return stream
def _read_bounded_zip_entry(zf: zipfile.ZipFile, info: zipfile.ZipInfo, *, max_bytes: int) -> bytes:
    if info.file_size > max_bytes:
        raise ValueError("zip_entry_too_large")
    out = bytearray()
    with zf.open(info, "r") as handle:
        while True:
            chunk = handle.read(65536)
            if not chunk:
                break
            if len(out) + len(chunk) > max_bytes:
                raise ValueError("zip_entry_too_large")
            out.extend(chunk)
    return bytes(out)
def unpack_asset_upload_entries(
    uploads: Sequence[tuple[str, bytes]],
) -> tuple[list[tuple[str, str, bytes]], list[str], bool]:
    """Safely expand uploaded `.md`/`.markdown` and `.zip` bundles with Zip Slip & Zip Bomb guards.

    Returns ``(entries, skip_errors, unsafe_zip_detected)``, where each entry is
    ``(hint_dir, base_filename, raw_bytes)``.
    """
    entries: list[tuple[str, str, bytes]] = []
    errors: list[str] = []
    total_extracted_bytes = 0

    for raw_name, raw_bytes in uploads:
        safe_base = Path(str(raw_name or "")).name
        suffix = Path(safe_base).suffix.lower()
        if suffix == ".zip":
            if not raw_bytes:
                errors.append(f"已跳过空压缩包：{safe_base}")
                continue
            try:
                stream = _preflight_zip_directory(
                    raw_bytes,
                    max_directory_bytes=_MAX_ZIP_IMPORT_DIRECTORY_BYTES,
                    max_entries=_MAX_ZIP_IMPORT_ENTRIES,
                )
                zf = zipfile.ZipFile(stream, "r")
            except _ZipDirectoryTooLarge:
                return [], [f"压缩包目录大小或条目数超出安全上限：{safe_base}"], True
            except zipfile.BadZipFile:
                return [], [f"压缩包损坏或格式非法：{safe_base}"], True
            with zf:
                all_infos = zf.infolist()
                for info in all_infos:
                    entry_name = info.filename
                    if (
                        entry_name.startswith("/")
                        or entry_name.startswith("\\")
                        or "\\" in entry_name
                        or ".." in PurePosixPath(entry_name).parts
                    ):
                        return [], [f"压缩包包含非法路径穿越条目：{entry_name}"], True
                    if stat.S_ISLNK(info.external_attr >> 16):
                        return [], [f"压缩包包含禁止的符号链接条目：{entry_name}"], True

                for info in all_infos:
                    if info.is_dir():
                        continue
                    parts = PurePosixPath(info.filename).parts
                    if not parts or any(p == "__MACOSX" for p in parts):
                        continue
                    leaf = parts[-1]
                    if leaf.startswith("."):
                        continue
                    if Path(leaf).suffix.lower() not in {".md", ".markdown"}:
                        errors.append(f"压缩包内跳过非 Markdown 文件：{leaf}")
                        continue
                    if len(entries) >= MAX_ZIP_IMPORT_FILES:
                        return [], [f"压缩包内 Markdown 文件数量超过上限（{MAX_ZIP_IMPORT_FILES}）"], True
                    remaining = MAX_ZIP_IMPORT_TOTAL_BYTES - total_extracted_bytes
                    if remaining <= 0:
                        return [], ["压缩包解压总大小超出安全上限（8 MiB）"], True
                    cap = min(MAX_UPLOAD_FILE_BYTES, remaining)
                    try:
                        data = _read_bounded_zip_entry(zf, info, max_bytes=cap)
                    except ValueError:
                        return [], [f"压缩包条目超出大小限制（单文件 ≤ 512 KiB，总量 ≤ 8 MiB）：{leaf}"], True
                    total_extracted_bytes += len(data)
                    hint_dir = ""
                    for seg in reversed(parts[:-1]):
                        seg_low = seg.strip().lower()
                        if seg_low in {"corpus", "presets", "templates", "filters", "prompts", "policies", "staged"}:
                            hint_dir = seg_low
                            break
                    entries.append((hint_dir, leaf, data))
        elif suffix in {".md", ".markdown"}:
            if not raw_bytes or not raw_bytes.strip():
                errors.append(f"已跳过空文件：{safe_base}")
                continue
            if len(raw_bytes) > MAX_UPLOAD_FILE_BYTES:
                errors.append(f"文件超过 512 KiB 上限：{safe_base}")
                continue
            entries.append(("", safe_base, raw_bytes))
        else:
            errors.append(f"已跳过不支持的文件类型：{safe_base or '(未命名)'}")

    return entries, errors, False
def classify_markdown_asset_layer(hint_dir: str, filename: str, raw_text: str) -> str:
    """Deterministically classify a Markdown file into `tier2|presets|templates|filters|prompts|policies|background|staged`."""
    clean_hint = str(hint_dir or "").strip().lower()
    clean_name = Path(str(filename or "")).name

    if clean_hint == "presets":
        return "presets"
    if clean_hint == "templates":
        return "templates"
    if clean_hint == "filters":
        return "filters"
    if clean_hint == "prompts":
        return "prompts"
    if clean_hint == "policies":
        return "policies"
    if clean_hint == "corpus":
        if clean_name.startswith("0."):
            return "tier2"
        if clean_name.startswith("9."):
            return "background"

    if clean_name.startswith("0."):
        return "tier2"
    if clean_name.startswith("1."):
        return "presets"
    if clean_name.startswith("9."):
        return "background"

    try:
        meta, _ = split_frontmatter(raw_text)
    except Exception:
        meta = {}

    if isinstance(meta, dict) and meta:
        cat = str(meta.get("category") or "").strip()
        if cat in VALID_FILTER_CATEGORIES:
            return "filters"
        raw_id = str(meta.get("id") or "").strip()
        raw_slot = str(meta.get("slot") or "").strip()
        if "aliases" in meta and raw_id:
            return "presets"
        if (
            raw_id in REQUIRED_SYSTEM_PROMPT_IDS
            or raw_slot in REQUIRED_SYSTEM_PROMPT_IDS
            or raw_slot in {"prompt", "prompts"}
            or any(key in meta for key in _PROMPT_CLASSIFY_KEYS)
        ):
            return "prompts"
        if (
            raw_id in REQUIRED_SYSTEM_POLICY_IDS
            or raw_slot in REQUIRED_SYSTEM_POLICY_IDS
            or raw_slot in {"policy", "policies"}
            or any(key in meta for key in _POLICY_CLASSIFY_KEYS)
        ):
            return "policies"
        if (
            "slot" in meta
            or "required" in meta
            or raw_id in REQUIRED_SYSTEM_TEMPLATE_IDS
        ):
            return "templates"

    return "staged"
def build_assets_export_zip(
    *,
    scope: str,
    corpus_dir: Path,
    dynamic_corpus_dir: Path | None,
    dynamic_presets_dir: Path | None,
    templates_dir: Path | None,
    filters_dir: Path | None,
    prompts_dir: Path | None = None,
    policies_dir: Path | None = None,
) -> tuple[bytes, dict[str, int]]:
    """Build a downloadable ZIP archive of active Markdown assets for `scope`."""
    clean_scope = str(scope or "all").strip().lower()
    if clean_scope not in VALID_EXPORT_SCOPES:
        raise ValueError(f"Unsupported export scope: {scope!r}")

    categories = (
        ("corpus", "presets", "templates", "filters", "prompts", "policies")
        if clean_scope == "all"
        else (clean_scope,)
    )
    counts: dict[str, int] = {cat: 0 for cat in categories}
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        if "corpus" in categories:
            eff_corpus, eff_dyn_corpus = resolve_active_corpus_dirs(Path(corpus_dir), dynamic_corpus_dir)
            merged_corpus: dict[str, Path] = {}
            for directory in (eff_corpus, eff_dyn_corpus):
                if directory is None or not Path(directory).is_dir():
                    continue
                for path in sorted(Path(directory).iterdir()):
                    if (
                        not path.is_symlink()
                        and path.is_file()
                        and path.suffix.lower() == ".md"
                        and (path.name.startswith("0.") or path.name.startswith("9."))
                    ):
                        merged_corpus[path.name] = path
            for name in sorted(merged_corpus):
                try:
                    raw = merged_corpus[name].read_bytes()
                except OSError:
                    continue
                zf.writestr(f"corpus/{name}", raw)
                counts["corpus"] += 1

        if "presets" in categories:
            eff_static_presets, eff_dyn_presets = resolve_active_presets_dirs(
                Path(corpus_dir),
                dynamic_presets_dir,
            )
            _, preset_cards = _load_presets_safely(eff_static_presets, eff_dyn_presets)
            seen_names: set[str] = set()
            for card in preset_cards:
                if not card.raw_markdown:
                    continue
                arc_leaf = Path(card.file_name).name or f"1. {card.preset_id}.md"
                if arc_leaf in seen_names:
                    arc_leaf = f"1. {card.preset_id}.md"
                seen_names.add(arc_leaf)
                zf.writestr(f"presets/{arc_leaf}", card.raw_markdown.encode("utf-8"))
                counts["presets"] += 1

        if "templates" in categories:
            tpl_catalog = TemplateCatalog.from_dir(templates_dir)
            for doc in tpl_catalog.templates:
                raw_text = doc.raw_markdown or render_template_markdown(
                    template_id=doc.template_id,
                    title=doc.title,
                    body=doc.body,
                    slot=doc.slot,
                    required=doc.required,
                    enabled=doc.enabled,
                    description=doc.description,
                )
                zf.writestr(f"templates/{doc.template_id}.md", raw_text.encode("utf-8"))
                counts["templates"] += 1

        if "filters" in categories:
            filter_catalog = FilterRuleCatalog.from_dir(filters_dir)
            for doc in filter_catalog.rules:
                raw_text = doc.raw_markdown or render_filter_rule_markdown(doc)
                zf.writestr(f"filters/{doc.rule_id}.md", raw_text.encode("utf-8"))
                counts["filters"] += 1

        if "prompts" in categories:
            prompt_catalog = PromptCatalog.from_dir(prompts_dir)
            for doc in prompt_catalog.prompts:
                raw_text = doc.raw_markdown or render_prompt_markdown(
                    prompt_id=doc.prompt_id,
                    title=doc.title,
                    body=doc.body,
                    slot=doc.slot,
                    required=doc.required,
                    enabled=doc.enabled,
                    description=doc.description,
                    extra_meta=doc.extra_meta,
                )
                zf.writestr(f"prompts/{doc.prompt_id}.md", raw_text.encode("utf-8"))
                counts["prompts"] += 1

        if "policies" in categories:
            policy_catalog = PolicyCatalog.from_dir(policies_dir)
            for doc in policy_catalog.policies:
                raw_text = doc.raw_markdown or render_policy_markdown(
                    policy_id=doc.policy_id,
                    title=doc.title,
                    slot=doc.slot,
                    required=doc.required,
                    enabled=doc.enabled,
                    description=doc.description,
                    config=doc.config,
                    notes=doc.notes,
                )
                zf.writestr(f"policies/{doc.policy_id}.md", raw_text.encode("utf-8"))
                counts["policies"] += 1

    return buf.getvalue(), counts
