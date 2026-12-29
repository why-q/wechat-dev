from __future__ import annotations

import os

from collections.abc import Mapping
from dataclasses import replace as dataclass_replace
from datetime import datetime
import inspect
import json
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from .articles import (
    MANIFEST_STATE_STAGED,
    _TOMBSTONE_STATES,
    _coerce_int,
    _staged_markdown_stats,
)
from .assets_migration import (
    resolve_active_corpus_dirs,
    resolve_active_presets_dirs,
)
from .filter_rules import (
    FilterRuleCatalog,
    REQUIRED_SYSTEM_FILTER_RULE_IDS,
)
from .knowledge_corpus import _chunk_sections_pure_python
from .policies import PolicyCatalog
from .presets import (
    PresetCatalog,
    PresetDocument,
    _extract_preset_id,
    _fallback_parse_yaml_mapping,
    normalize_alias_text,
    split_frontmatter,
)
from .prompts import PromptCatalog
from .shared import (
    FRONTMATTER_RE,
    escape_html,
)
from .templates import TemplateCatalog
from .dashboard_rag_constants import (
    UTC_PLUS_8,
    _FILE_PARSE_ERRORS,
    _FM_EMPTY_CONTENT_TRUE_RE,
    _LOGGER,
    _yaml,
)
from .dashboard_rag_types import (
    RagBackgroundDoc,
    RagChunkCard,
    RagDocumentInventory,
    RagPresetCard,
    RagStagedDoc,
    RagTier2Doc,
)

_esc = escape_html
def _filter_supported_kwargs(fn: Any, candidates: Mapping[str, Any]) -> dict[str, Any]:
    """Return only keyword arguments supported by `fn` (for cross-wave compatibility)."""
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return {}
    params = sig.parameters
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return {k: v for k, v in candidates.items() if v is not None}
    return {k: v for k, v in candidates.items() if k in params and v is not None}
def _safe_http_url(url: str) -> str:
    cleaned = str(url or "").strip()
    if not cleaned:
        return ""
    parsed = urlsplit(cleaned)
    if parsed.scheme in {"http", "https"} and parsed.netloc:
        return cleaned
    return ""
def _format_mtime_utc8(path: Path) -> str:
    try:
        ts = path.stat().st_mtime
        return datetime.fromtimestamp(ts, tz=UTC_PLUS_8).strftime("%Y-%m-%d %H:%M")
    except OSError:
        return ""
def _read_live_index_chunks(index_dir: Path | None) -> tuple[dict[str, list[RagChunkCard]], bool]:
    """Read real indexed chunk cards from LlamaIndex ``docstore.json`` without API calls."""
    if index_dir is None:
        return {}, False
    docstore_path = Path(index_dir) / "docstore.json"
    if not docstore_path.is_file():
        return {}, False
    try:
        raw = json.loads(docstore_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}, False
    nodes_map = raw.get("docstore/data") if isinstance(raw, dict) else None
    if not isinstance(nodes_map, dict):
        return {}, False

    grouped: dict[str, list[RagChunkCard]] = {}
    for node_id, entry in nodes_map.items():
        if not isinstance(entry, dict):
            continue
        inner = entry.get("__data__")
        if not isinstance(inner, dict):
            continue
        meta = inner.get("metadata") if isinstance(inner.get("metadata"), dict) else {}
        file_name = str(meta.get("file_name") or "").strip()
        text = str(inner.get("text") or "").strip()
        if not file_name and not text:
            continue
        bucket = grouped.setdefault(file_name, [])
        bucket.append(
            RagChunkCard(
                index=len(bucket) + 1,
                node_id=str(inner.get("id_") or node_id),
                section_title=str(meta.get("section_title") or meta.get("doc_title") or "正文").strip(),
                header_path=str(meta.get("header_path") or "/").strip(),
                source_url=str(meta.get("source") or "").strip(),
                text=text,
                char_count=len(text),
                from_live_index=True,
            )
        )
    return grouped, True
def _preview_chunks_for_markdown(
    body: str,
    *,
    doc_title: str,
    file_name: str,
    source_url: str,
) -> tuple[RagChunkCard, ...]:
    if not body.strip():
        return ()
    previews = _chunk_sections_pure_python(
        body,
        doc_title=doc_title or Path(file_name).stem,
        file_name=file_name,
        source_url=source_url,
    )
    return tuple(
        RagChunkCard(
            index=idx + 1,
            node_id=f"preview-{idx + 1}",
            section_title=item.section_title,
            header_path=item.header_path,
            source_url=item.source_url,
            text=item.text,
            char_count=len(item.text),
            from_live_index=False,
        )
        for idx, item in enumerate(previews)
    )
def _describe_file_parse_error(exc: BaseException) -> str:
    if isinstance(exc, UnicodeDecodeError):
        return "非 UTF-8 编码，无法读取"
    if _yaml is not None and isinstance(exc, _yaml.YAMLError):
        return "YAML Frontmatter 解析失败"
    if isinstance(exc, ValueError):
        return "文档格式异常"
    return "文件读取失败"
def _safe_mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0
def _has_real_staged_body(body: str, title: str) -> bool:
    """Return True if ``body`` has meaningful content beyond a bare ``# <title>`` heading."""
    lines = [line.strip() for line in body.splitlines() if line.strip()]
    if not lines:
        return False
    if len(lines) == 1 and lines[0].startswith("# "):
        heading_text = lines[0][2:].strip()
        if title and heading_text == title.strip():
            return False
    return True
def _clear_empty_content_frontmatter(markdown_text: str, *, title: str) -> tuple[str, bool]:
    """Rewrite ``empty_content: true`` to ``false`` in frontmatter when real body text exists."""
    fm_match = FRONTMATTER_RE.match(markdown_text)
    if fm_match is None:
        return markdown_text, False
    raw_yaml = fm_match.group(1) or ""
    body = markdown_text[fm_match.end() :]
    if not _has_real_staged_body(body.strip(), title):
        return markdown_text, False

    parsed: object
    if _yaml is not None:
        try:
            parsed = _yaml.safe_load(raw_yaml)
        except _yaml.YAMLError:
            return markdown_text, False
    else:
        parsed = _fallback_parse_yaml_mapping(raw_yaml)
    if not isinstance(parsed, dict):
        return markdown_text, False
    raw_flag = parsed.get("empty_content")
    is_marked_empty = raw_flag is True or (
        isinstance(raw_flag, str) and raw_flag.strip().lower() in {"true", "yes", "on"}
    )
    if not is_marked_empty:
        return markdown_text, False

    replaced_yaml, count = _FM_EMPTY_CONTENT_TRUE_RE.subn(r"\g<1>false\g<2>", raw_yaml, count=1)
    used_yaml = replaced_yaml
    if count == 0:
        if _yaml is not None:
            updated_meta = dict(parsed)
            updated_meta["empty_content"] = False
            used_yaml = _yaml.safe_dump(
                updated_meta,
                allow_unicode=True,
                sort_keys=False,
                default_flow_style=False,
            ).strip()
        else:
            return markdown_text, False
    elif _yaml is not None:
        try:
            verify = _yaml.safe_load(replaced_yaml)
        except _yaml.YAMLError:
            verify = None
        if not isinstance(verify, dict) or verify.get("empty_content") is not False:
            updated_meta = dict(parsed)
            updated_meta["empty_content"] = False
            used_yaml = _yaml.safe_dump(
                updated_meta,
                allow_unicode=True,
                sort_keys=False,
                default_flow_style=False,
            ).strip()

    header_prefix = markdown_text[: fm_match.start(1)]
    header_suffix = markdown_text[fm_match.end(1) : fm_match.end()]
    return f"{header_prefix}{used_yaml}{header_suffix}{body}", True
def _preset_doc_to_card(preset: PresetDocument) -> RagPresetCard:
    preset_path = Path(preset.source_path) if getattr(preset, "source_path", None) else None
    raw_text = ""
    if preset_path is not None and preset_path.is_file():
        try:
            raw_text = preset_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            raw_text = preset.body
    else:
        raw_text = preset.body
    is_dynamic = bool(getattr(preset, "is_dynamic", False))
    return RagPresetCard(
        preset_id=preset.preset_id,
        title=preset.title,
        aliases=tuple(preset.aliases),
        applicability=preset.applicability,
        source_kind="dynamic" if is_dynamic else "static",
        file_name=preset_path.name if preset_path is not None else f"1. {preset.title}.md",
        char_count=len(preset.body.strip()),
        body_text=preset.body,
        raw_markdown=raw_text,
    )
def _load_presets_safely(
    corpus_path: Path | None,
    dynamic_presets_dir: Path | None,
) -> tuple[PresetCatalog, list[RagPresetCard]]:
    """Load `1.*.md` presets without letting one malformed or non-UTF-8 file crash the page."""
    try:
        catalog = PresetCatalog.from_corpus_dirs(corpus_path, dynamic_presets_dir)
        return catalog, [_preset_doc_to_card(preset) for preset in catalog.presets]
    except _FILE_PARSE_ERRORS as exc:
        _LOGGER.warning("Falling back to per-file preset scan due to parse error: %s", exc)

    error_cards: list[RagPresetCard] = []

    def _scan_dir(directory: Path | None, *, is_dynamic: bool) -> list[PresetDocument]:
        if directory is None or not Path(directory).is_dir():
            return []
        docs: list[PresetDocument] = []
        seen_ids: set[str] = set()
        for md_path in sorted(Path(directory).glob("1.*.md")):
            raw = ""
            try:
                raw = md_path.read_text(encoding="utf-8")
                meta, body = split_frontmatter(raw)
                if not body:
                    continue
                preset_id = _extract_preset_id(meta, md_path)
                if preset_id in seen_ids:
                    raise ValueError(f"Duplicate preset id: {preset_id}")
                seen_ids.add(preset_id)
                title = (
                    str(meta.get("title")).strip()
                    if isinstance(meta.get("title"), str) and str(meta.get("title")).strip()
                    else md_path.stem.removeprefix("1.").strip()
                )
                raw_aliases = meta.get("aliases") or []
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
                docs.append(
                    PresetDocument(
                        preset_id=preset_id,
                        title=title,
                        aliases=aliases,
                        applicability=applicability,
                        body=body,
                        source_path=md_path,
                        is_dynamic=is_dynamic,
                    )
                )
            except _FILE_PARSE_ERRORS as file_exc:
                _LOGGER.warning("Skipping corrupt preset file %s: %s", md_path, file_exc)
                error_cards.append(
                    RagPresetCard(
                        preset_id=md_path.stem,
                        title=md_path.stem.removeprefix("1.").strip() or md_path.stem,
                        aliases=(),
                        applicability="",
                        source_kind="dynamic" if is_dynamic else "static",
                        file_name=md_path.name,
                        char_count=0,
                        body_text="",
                        raw_markdown=raw,
                        parse_error=_describe_file_parse_error(file_exc),
                    )
                )
        return docs

    static_docs = _scan_dir(corpus_path, is_dynamic=False)
    dynamic_docs = _scan_dir(dynamic_presets_dir, is_dynamic=True)
    dynamic_by_id = {doc.preset_id: doc for doc in dynamic_docs}
    merged: list[PresetDocument] = []
    replaced_ids: set[str] = set()
    for doc in static_docs:
        override = dynamic_by_id.get(doc.preset_id)
        if override is not None:
            merged.append(override)
            replaced_ids.add(doc.preset_id)
        else:
            merged.append(doc)
    for doc in dynamic_docs:
        if doc.preset_id not in replaced_ids:
            merged.append(doc)

    accepted_docs: list[PresetDocument] = []
    seen_norm_aliases: set[str] = set()
    for doc in merged:
        doc_norms = {normalize_alias_text(a) for a in doc.aliases if normalize_alias_text(a)}
        if doc_norms & seen_norm_aliases:
            error_cards.append(
                dataclass_replace(
                    _preset_doc_to_card(doc),
                    parse_error="触发别名与其他卡片冲突",
                )
            )
            continue
        seen_norm_aliases.update(doc_norms)
        accepted_docs.append(doc)

    catalog = PresetCatalog(accepted_docs)
    return catalog, [_preset_doc_to_card(preset) for preset in catalog.presets] + error_cards
def load_rag_document_inventory(
    *,
    corpus_dir: Path,
    dynamic_corpus_dir: Path | None = None,
    dynamic_presets_dir: Path | None = None,
    index_dir: Path | None = None,
    staged_dir: Path | None = None,
    templates_dir: Path | None = None,
    filters_dir: Path | None = None,
    prompts_dir: Path | None = None,
    policies_dir: Path | None = None,
    seed_assets_dir: Path | None = None,
) -> RagDocumentInventory:
    """Load read-only snapshots of all knowledge, template, filter, prompt, and policy asset layers."""
    corpus_path = Path(corpus_dir)
    live_chunks_by_file, index_ready = _read_live_index_chunks(index_dir)

    eff_corpus_dir, eff_dynamic_corpus_dir = resolve_active_corpus_dirs(
        corpus_path,
        dynamic_corpus_dir,
    )
    corpus_seeded = dynamic_corpus_dir is not None and eff_dynamic_corpus_dir is None

    merged_corpus_files: dict[str, tuple[Path, bool]] = {}
    if eff_corpus_dir.is_dir():
        for path in sorted(eff_corpus_dir.iterdir()):
            if not path.is_symlink() and path.is_file() and path.suffix.lower() in {".md", ".txt"}:
                merged_corpus_files[path.name] = (path, corpus_seeded)
    if eff_dynamic_corpus_dir is not None:
        dyn_corpus_path = Path(eff_dynamic_corpus_dir)
        if dyn_corpus_path.is_dir():
            for path in sorted(dyn_corpus_path.iterdir()):
                if not path.is_symlink() and path.is_file() and path.suffix.lower() in {".md", ".txt"}:
                    merged_corpus_files[path.name] = (path, True)

    tier2_docs: list[RagTier2Doc] = []
    background_docs: list[RagBackgroundDoc] = []
    for file_name in sorted(merged_corpus_files):
        path, is_dynamic = merged_corpus_files[file_name]
        if not (path.name.startswith("0.") or path.name.startswith("9.")):
            continue
        raw_text = ""
        byte_size = 0
        fm: dict[str, Any] = {}
        body = ""
        parse_error = ""
        try:
            byte_size = path.stat().st_size
            raw_text = path.read_text(encoding="utf-8")
            fm, body = split_frontmatter(raw_text)
        except _FILE_PARSE_ERRORS as exc:
            _LOGGER.warning("Failed to parse corpus file %s: %s", path, exc)
            parse_error = _describe_file_parse_error(exc)
        title = str(fm.get("title") or path.stem).strip()
        source_url = str(fm.get("source") or "").strip()

        if path.name.startswith("0."):
            live_chunks = live_chunks_by_file.get(path.name)
            if live_chunks:
                chunks = tuple(live_chunks)
                indexed = True
            elif parse_error:
                chunks = ()
                indexed = False
            else:
                try:
                    chunks = _preview_chunks_for_markdown(
                        body,
                        doc_title=title,
                        file_name=path.name,
                        source_url=source_url,
                    )
                except ValueError as exc:
                    _LOGGER.warning("Failed to preview chunks for %s: %s", path, exc)
                    chunks = ()
                    parse_error = _describe_file_parse_error(exc)
                indexed = False
            tier2_docs.append(
                RagTier2Doc(
                    file_name=path.name,
                    title=title,
                    source_url=source_url,
                    char_count=len(body.strip()),
                    byte_size=byte_size,
                    updated_at=_format_mtime_utc8(path),
                    raw_markdown=raw_text,
                    chunks=chunks,
                    indexed=indexed,
                    is_dynamic=is_dynamic,
                    parse_error=parse_error,
                )
            )
        elif path.name.startswith("9."):
            background_docs.append(
                RagBackgroundDoc(
                    file_name=path.name,
                    title=title,
                    source_url=source_url,
                    char_count=len(body.strip()),
                    byte_size=byte_size,
                    raw_markdown=raw_text,
                    is_dynamic=is_dynamic,
                    parse_error=parse_error,
                )
            )

    eff_static_presets_dir, eff_dynamic_presets_dir = resolve_active_presets_dirs(
        corpus_path,
        dynamic_presets_dir,
    )
    presets_seeded = eff_static_presets_dir is None
    _, preset_cards = _load_presets_safely(eff_static_presets_dir, eff_dynamic_presets_dir)

    template_catalog = TemplateCatalog.from_dir(templates_dir)
    filter_catalog = FilterRuleCatalog.from_dir(filters_dir)
    prompt_catalog = PromptCatalog.from_dir(prompts_dir)
    policy_catalog = PolicyCatalog.from_dir(policies_dir)

    seed_filter_ids: frozenset[str]
    if seed_assets_dir is not None and (Path(seed_assets_dir) / "filters").is_dir():
        seed_cat = FilterRuleCatalog.from_dir(Path(seed_assets_dir) / "filters")
        seed_filter_ids = frozenset(doc.rule_id for doc in seed_cat.rules)
    else:
        seed_filter_ids = REQUIRED_SYSTEM_FILTER_RULE_IDS

    staged_docs: list[RagStagedDoc] = []
    if staged_dir is not None and Path(staged_dir).is_dir():
        staged_path = Path(staged_dir)
        manifest_by_file: dict[str, dict[str, Any]] = {}
        manifest_path = staged_path / "manifest.json"
        if manifest_path.is_file():
            try:
                manifest_raw = json.loads(manifest_path.read_text(encoding="utf-8"))
                articles_map = manifest_raw.get("articles") if isinstance(manifest_raw, dict) else None
                if isinstance(articles_map, dict):
                    for entry in articles_map.values():
                        if not isinstance(entry, dict) or not isinstance(entry.get("filename"), str):
                            continue
                        entry_state = str(entry.get("state") or MANIFEST_STATE_STAGED).strip().lower()
                        if entry_state in _TOMBSTONE_STATES:
                            continue
                        manifest_by_file[entry["filename"]] = entry
            except (OSError, UnicodeDecodeError, ValueError) as exc:
                _LOGGER.warning("Could not read staged manifest at %s: %s", manifest_path, exc)

        def staged_sort_key(entry: tuple[str, os.stat_result]) -> tuple[str, float]:
            name, info = entry
            meta = manifest_by_file.get(name, {})
            return str(meta.get("published") or meta.get("update_time") or ""), info.st_mtime

        for name, info in sorted(_staged_markdown_stats(staged_path), key=staged_sort_key, reverse=True):
            meta = manifest_by_file.get(name, {})
            published = str(meta.get("published") or meta.get("update_time") or "").strip()
            if not published:
                published = datetime.fromtimestamp(info.st_mtime, tz=UTC_PLUS_8).strftime("%Y-%m-%d %H:%M")
            elif len(published) > 16 and "T" in published:
                published = published[:10]
            staged_docs.append(
                RagStagedDoc(
                    file_name=name,
                    title=str(meta.get("title") or Path(name).stem).strip(),
                    source_url=str(meta.get("source") or "").strip(),
                    author=str(meta.get("author") or "").strip(),
                    published=published,
                    origin_source=str(meta.get("origin_source") or "local_file").strip(),
                    char_count=_coerce_int(meta.get("char_count")) if "char_count" in meta else None,
                    byte_size=info.st_size,
                    empty_content=not info.st_size or bool(meta.get("empty_content")),
                )
            )

    index_chunk_count = sum(len(chunks) for chunks in live_chunks_by_file.values())
    return RagDocumentInventory(
        tier2_docs=tuple(tier2_docs),
        preset_cards=tuple(preset_cards),
        background_docs=tuple(background_docs),
        staged_docs=tuple(staged_docs),
        index_chunk_count=index_chunk_count,
        index_ready=index_ready,
        corpus_dir=str(eff_corpus_dir if corpus_seeded else corpus_path),
        index_dir=str(index_dir) if index_dir is not None else "",
        staged_dir=str(staged_dir) if staged_dir is not None else "",
        template_cards=template_catalog.templates,
        template_load_errors=template_catalog.load_errors,
        filter_cards=filter_catalog.rules,
        filter_load_errors=filter_catalog.load_errors,
        prompt_cards=prompt_catalog.prompts,
        prompt_load_errors=prompt_catalog.load_errors,
        policy_cards=policy_catalog.policies,
        policy_load_errors=policy_catalog.load_errors,
        corpus_seeded=corpus_seeded,
        presets_seeded=presets_seeded,
        templates_dir=str(templates_dir) if templates_dir is not None else "",
        filters_dir=str(filters_dir) if filters_dir is not None else "",
        prompts_dir=str(prompts_dir) if prompts_dir is not None else "",
        policies_dir=str(policies_dir) if policies_dir is not None else "",
        seed_filter_ids=seed_filter_ids,
    )
