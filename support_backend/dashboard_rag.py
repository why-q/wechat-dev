"""Admin RAG document catalog, Markdown upload/staging, and Reading Room SSR renderer.

Inspects all knowledge layers without invoking embedding/LLM APIs:
- Tier 2 (`0.*.md`) corpus docs + real indexed chunk cards from ``index_v2/docstore.json``
- Tier 1 (`1.*.md`) fixed-answer preset cards (static repo + runtime dynamic presets)
- Background (`9.*.md`) reference documents
- Staged/uploaded `.md` documents in ``SUPPORT_ARTICLES_DIR`` (isolated from live RAG index)
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import html
import json
import os
from pathlib import Path
import re
import tempfile
from typing import Any
from urllib.parse import quote, urlsplit

from .articles import _COLLAPSE_DASH_RE, _SAFE_SLUG_STRIP_RE, _normalize_article_url
from .knowledge import _chunk_sections_pure_python
from .obsidian_cleaner import (
    clean_obsidian_clipper_markdown,
    safe_obsidian_output_filename,
)
from .presets import PresetCatalog, split_frontmatter


UTC_PLUS_8 = timezone(timedelta(hours=8))

VALID_RAG_TABS = frozenset({"all", "tier2", "presets", "background", "staged"})
MAX_UPLOAD_FILE_BYTES = 512 * 1024
MAX_UPLOAD_BATCH_FILES = 20

_ORIGIN_LABELS: dict[str, str] = {
    "obsidian_clipper": "Obsidian 清洗上传",
    "manual_upload": "手动原样上传",
    "freepublish": "公众号发布同步",
    "material": "公众号素材同步",
    "local_file": "暂存目录文件",
}

_NOTICE_CLASS_BY_KIND: dict[str, tuple[str, str]] = {
    "error": ("form-notice form-notice--error", "alert"),
    "warn": ("form-notice form-notice--warn", "status"),
    "warning": ("form-notice form-notice--warn", "status"),
    "info": ("form-notice", "status"),
    "success": ("form-notice", "status"),
}

RAG_DRAWER_SCRIPT: str = (
    "(function(){"
    "document.addEventListener('click',function(e){"
    "var btn=e.target&&e.target.closest?e.target.closest('.rag-drawer-btn'):null;"
    "if(!btn)return;"
    "var box=btn.closest('[data-rag-doc]');"
    "if(!box)return;"
    "var target=btn.getAttribute('data-rag-target');"
    "var wasOpen=btn.getAttribute('aria-expanded')==='true';"
    "var btns=box.querySelectorAll('.rag-drawer-btn');"
    "var panes=box.querySelectorAll('.rag-drawer-pane');"
    "for(var i=0;i<btns.length;i++){"
    "var b=btns[i];"
    "var open=!wasOpen&&b.getAttribute('data-rag-target')===target;"
    "b.setAttribute('aria-expanded',open?'true':'false');"
    "}"
    "for(var j=0;j<panes.length;j++){"
    "var p=panes[j];"
    "var show=!wasOpen&&p.getAttribute('data-rag-pane')===target;"
    "p.hidden=!show;"
    "}"
    "});"
    "var allCb=document.getElementById('rag-staged-select-all');"
    "var checks=[].slice.call(document.querySelectorAll('.rag-staged-check'));"
    "var countEls=[].slice.call(document.querySelectorAll('.rag-staged-selected-count'));"
    "var batchDets=[].slice.call(document.querySelectorAll('.rag-batch-details'));"
    "var batchBtns=[].slice.call(document.querySelectorAll('.rag-batch-action-btn'));"
    "if(allCb&&checks.length){"
    "function syncSel(){"
    "var n=checks.filter(function(x){return x.checked;}).length;"
    "allCb.checked=n===checks.length;"
    "allCb.indeterminate=n>0&&n<checks.length;"
    "countEls.forEach(function(el){el.textContent=n?' ('+n+')':'';});"
    "batchBtns.forEach(function(b){b.disabled=n===0;});"
    "if(!n)batchDets.forEach(function(d){d.removeAttribute('open');});"
    "}"
    "allCb.addEventListener('change',function(){checks.forEach(function(x){x.checked=allCb.checked;});syncSel();});"
    "checks.forEach(function(x){x.addEventListener('change',syncSel);});"
    "syncSel();"
    "}"
    "})();"
)

RAG_DOCS_EXTRA_CSS: str = """
/* ============================================================
   Admin RAG Document Library (.rag-*)
   Follows Reading Room OKLCH tokens from dashboard.css
   ============================================================ */
.rag-kpi-strip {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 14px;
  margin-bottom: 16px;
}

.rag-kpi {
  background: var(--surface);
  border: 1px solid var(--rule);
  border-radius: var(--radius-medium);
  padding: 14px 16px;
  display: flex;
  flex-direction: column;
  gap: 4px;
}

.rag-kpi-label {
  font-size: 12.5px;
  color: var(--muted);
}

.rag-kpi-value {
  font-family: var(--font-serif);
  font-size: 26px;
  line-height: 1.2;
  color: var(--ink);
  font-weight: 600;
}

.rag-kpi-sub {
  font-size: 12px;
  color: var(--muted);
}

.rag-upload-form {
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.rag-upload-row {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 12px;
}

.rag-file-input {
  flex: 1 1 280px;
  padding: 9px 12px;
  border: 1px dashed var(--rule-strong);
  border-radius: var(--radius-small);
  background: var(--surface-tint);
  color: var(--ink);
  font-size: 13.5px;
}

.rag-file-input:focus-visible {
  outline: 2px solid var(--green);
  outline-offset: 2px;
}

.rag-upload-options {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 10px 16px;
}

.rag-check-label {
  display: inline-flex;
  align-items: center;
  gap: 7px;
  font-size: 13.5px;
  color: var(--ink);
  cursor: pointer;
}

.rag-toolbar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 12px 16px;
  margin: 16px 0 14px;
  border-bottom: 1px solid var(--rule);
  padding-bottom: 2px;
}

.rag-tabs {
  display: flex;
  flex-wrap: wrap;
  gap: 4px 18px;
}

.rag-tab {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 8px 2px 10px;
  font-size: 13.5px;
  color: var(--muted);
  text-decoration: none;
  border-bottom: 2px solid transparent;
  margin-bottom: -3px;
  transition: color 0.15s var(--ease), border-color 0.15s var(--ease);
}

.rag-tab:hover {
  color: var(--ink);
}

.rag-tab[aria-current="page"] {
  color: var(--green);
  font-weight: 600;
  border-bottom-color: var(--green);
}

.rag-tab-count {
  font-size: 12px;
  color: var(--muted);
  font-variant-numeric: tabular-nums;
}

.rag-search-form {
  display: flex;
  align-items: center;
  gap: 8px;
  padding-bottom: 6px;
}

.rag-search-input {
  width: 220px;
  padding: 6px 10px;
  border: 1px solid var(--rule-strong);
  border-radius: var(--radius-small);
  background: var(--surface);
  color: var(--ink);
  font-size: 13px;
}

.rag-search-input:focus-visible {
  outline: 2px solid var(--green);
  outline-offset: 1px;
}

.rag-doc-list {
  display: flex;
  flex-direction: column;
}

.rag-doc-row {
  padding: 9px 0;
  border-top: 1px solid var(--rule);
}

.rag-doc-row:first-child {
  border-top: 0;
  padding-top: 2px;
}

.rag-doc-head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 4px 12px;
}

.rag-doc-title-group {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 4px 8px;
  min-width: 0;
}

.rag-doc-title {
  margin: 0;
  font-family: var(--font-sans);
  font-size: 14.5px;
  font-weight: 600;
  color: var(--ink);
  word-break: break-word;
}

.rag-file-code {
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  font-size: 11.5px;
  color: var(--muted);
  background: var(--surface-tint);
  padding: 1px 6px;
  border-radius: 3px;
  max-width: 240px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.rag-inline-meta {
  font-size: 12px;
  color: var(--muted);
  white-space: nowrap;
}

.rag-tier-tag {
  font-size: 11.5px;
  font-weight: 600;
  padding: 1px 7px;
  border-radius: 3px;
  border: 1px solid var(--rule);
  background: var(--surface-tint);
  color: var(--muted);
  white-space: nowrap;
}

.rag-tier-tag--tier2 {
  background: var(--green-soft);
  border-color: var(--green-border);
  color: var(--green);
}

.rag-tier-tag--preset {
  background: var(--teal-soft);
  border-color: var(--teal-border);
  color: var(--teal);
}

.rag-tier-tag--staged {
  background: var(--ochre-soft);
  border-color: var(--ochre-border);
  color: var(--ochre);
}

.rag-doc-meta {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px 12px;
  margin-top: 5px;
  font-size: 12.5px;
  color: var(--muted);
}

.rag-doc-meta code {
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  font-size: 12px;
  color: var(--body-ink);
  background: var(--surface-tint);
  padding: 1px 5px;
  border-radius: 3px;
}

.rag-doc-meta a {
  color: var(--green);
  text-decoration: none;
  word-break: break-all;
}

.rag-doc-meta a:hover {
  text-decoration: underline;
}

.rag-source-link {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 24px;
  height: 24px;
  border-radius: 4px;
  color: var(--muted);
  text-decoration: none;
  vertical-align: middle;
  transition: color 0.15s var(--ease), background-color 0.15s var(--ease);
}

.rag-source-link:hover,
.rag-source-link:focus-visible {
  color: var(--green);
  background: var(--green-soft);
}

.rag-source-link:focus-visible {
  outline: 2px solid var(--green);
  outline-offset: 1px;
}

.rag-alias-row {
  display: flex;
  flex-wrap: wrap;
  gap: 5px;
  margin-top: 5px;
}

.rag-alias-chip {
  font-size: 11.5px;
  padding: 1px 7px;
  border-radius: 3px;
  background: var(--surface-tint);
  border: 1px solid var(--rule);
  color: var(--body-ink);
}

.rag-applicability {
  margin: 4px 0 0;
  font-size: 12.5px;
  color: var(--muted);
}

.rag-doc-tabs {
  margin-top: 5px;
}

.rag-tab-triggers {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px 18px;
}

.rag-drawer-btn {
  appearance: none;
  border: 0;
  background: transparent;
  padding: 2px 0;
  cursor: pointer;
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-family: var(--font-sans);
  font-size: 12.5px;
  font-weight: 500;
  color: var(--green);
  user-select: none;
}

.rag-drawer-btn:hover {
  color: var(--green-hover);
}

.rag-drawer-btn:focus-visible {
  outline: 2px solid var(--green);
  outline-offset: 2px;
  border-radius: 3px;
}

.rag-drawer-btn::before {
  content: "";
  width: 6px;
  height: 6px;
  border-right: 1.5px solid currentColor;
  border-bottom: 1.5px solid currentColor;
  transform: rotate(-45deg);
  transition: transform 0.15s var(--ease);
}

.rag-drawer-btn[aria-expanded="true"] {
  font-weight: 600;
  color: var(--ink);
}

.rag-drawer-btn[aria-expanded="true"]::before {
  color: var(--green);
  transform: rotate(45deg);
}

.rag-drawer-pane {
  margin-top: 8px;
}

.rag-drawer-pane[hidden] {
  display: none;
}

.rag-chunk-grid {
  display: flex;
  flex-direction: column;
  margin-top: 10px;
  border-left: 2px solid var(--rule);
  padding-left: 14px;
}

.rag-chunk-item {
  padding: 10px 0;
  border-top: 1px solid var(--rule);
}

.rag-chunk-item:first-child {
  border-top: 0;
  padding-top: 2px;
}

.rag-chunk-head {
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  justify-content: space-between;
  gap: 6px 12px;
  margin-bottom: 4px;
}

.rag-chunk-path {
  font-size: 12.5px;
  font-weight: 600;
  color: var(--ink);
  font-family: var(--font-sans);
}

.rag-chunk-idx {
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  font-size: 11.5px;
  color: var(--muted);
  margin-right: 6px;
}

.rag-chunk-text {
  margin: 0;
  white-space: pre-wrap;
  word-break: break-word;
  font-size: 13px;
  line-height: 1.65;
  color: var(--body-ink);
  font-family: var(--font-sans);
}

.rag-md-pre {
  margin: 10px 0 0;
  padding: 12px 14px;
  background: var(--surface-tint);
  border: 1px solid var(--rule);
  border-radius: var(--radius-small);
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  font-size: 12.5px;
  line-height: 1.6;
  color: var(--body-ink);
  white-space: pre-wrap;
  word-break: break-word;
  max-height: 460px;
  overflow: auto;
}

.rag-row-actions {
  display: flex;
  align-items: center;
  gap: 10px;
}

.rag-delete-confirm {
  display: inline-block;
}

.rag-delete-confirm > summary {
  list-style: none;
  cursor: pointer;
  font-size: 12.5px;
  color: var(--rust);
}

.rag-delete-confirm > summary::-webkit-details-marker {
  display: none;
}

.rag-delete-confirm[open] {
  display: inline-flex;
  align-items: center;
  gap: 8px;
}

.rag-batch-bar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 8px 14px;
  padding: 6px 0 10px;
  border-bottom: 1px solid var(--rule);
  margin-bottom: 4px;
  font-size: 13px;
  color: var(--muted);
}

.rag-batch-bar .rag-check-label {
  margin: 0;
  padding: 0;
  gap: 8px;
}

#rag-staged-select-all,
.rag-staged-check {
  width: 15px;
  height: 15px;
  margin: 0;
  padding: 0;
  cursor: pointer;
  flex: 0 0 auto;
}

.rag-batch-actions {
  display: inline-flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 12px;
}

.rag-promote-menu {
  position: relative;
  display: inline-block;
}

.rag-promote-menu > summary {
  list-style: none;
  cursor: pointer;
  display: inline-flex;
  align-items: center;
  gap: 4px;
  font-size: 12.5px;
  font-weight: 500;
  color: var(--green);
  padding: 2px 7px;
  border-radius: 4px;
  border: 1px solid var(--green-border);
  background: var(--green-soft);
  user-select: none;
}

.rag-promote-menu > summary::-webkit-details-marker {
  display: none;
}

.rag-promote-menu[open] > summary {
  background: var(--green);
  color: var(--surface);
  border-color: var(--green);
}

.rag-promote-popover {
  position: absolute;
  right: 0;
  top: calc(100% + 4px);
  z-index: 30;
  min-width: 196px;
  background: var(--surface);
  border: 1px solid var(--rule-strong);
  border-radius: var(--radius-small);
  box-shadow: var(--shadow-md);
  padding: 6px;
  display: flex;
  flex-direction: column;
  gap: 4px;
}

.rag-promote-option {
  width: 100%;
  text-align: left;
  appearance: none;
  border: 0;
  background: transparent;
  padding: 6px 8px;
  border-radius: 4px;
  cursor: pointer;
  font-family: var(--font-sans);
  font-size: 12.5px;
  color: var(--ink);
  display: flex;
  flex-direction: column;
  gap: 1px;
}

.rag-promote-option:hover:not(:disabled) {
  background: var(--surface-hover);
  color: var(--green);
}

.rag-promote-option:disabled {
  opacity: 0.45;
  cursor: not-allowed;
}

.rag-promote-option small {
  font-size: 11px;
  color: var(--muted);
}

.rag-pipeline-bar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 8px 14px;
  padding: 10px 14px;
  margin-bottom: 14px;
  border-radius: var(--radius-medium);
  border: 1px solid var(--rule);
  background: var(--surface);
  font-size: 13px;
  color: var(--body-ink);
}

.rag-pipeline-bar--running {
  border-color: var(--ochre-border);
  background: var(--ochre-soft);
  color: var(--ink);
}

.rag-pipeline-bar--failed {
  border-color: var(--rust-border);
  background: var(--rust-soft);
  color: var(--rust);
}

.rag-pipeline-bar--succeeded {
  border-color: var(--green-border);
  background: var(--green-soft);
}

.rag-dynamic-pill {
  font-size: 11px;
  padding: 1px 5px;
  border-radius: 3px;
  border: 1px solid var(--green-border);
  background: var(--green-soft);
  color: var(--green);
  white-space: nowrap;
}

.rag-empty {
  padding: 20px 0;
  color: var(--muted);
  font-size: 13.5px;
}

@media (max-width: 960px) {
  .rag-kpi-strip {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
  .rag-search-input {
    width: 100%;
  }
}
"""


@dataclass(frozen=True)
class RagChunkCard:
    """Single RAG chunk/card (either indexed in docstore.json or pure-Python preview)."""

    index: int
    node_id: str
    section_title: str
    header_path: str
    source_url: str
    text: str
    char_count: int
    from_live_index: bool


@dataclass(frozen=True)
class RagTier2Doc:
    """Tier 2 (`0.*.md`) source document paired with its indexed chunk cards."""

    file_name: str
    title: str
    source_url: str
    char_count: int
    byte_size: int
    updated_at: str
    raw_markdown: str
    chunks: tuple[RagChunkCard, ...]
    indexed: bool
    is_dynamic: bool = False


@dataclass(frozen=True)
class RagPresetCard:
    """Tier 1 (`1.*.md`) fixed-answer preset card."""

    preset_id: str
    title: str
    aliases: tuple[str, ...]
    applicability: str
    source_kind: str  # "static" | "dynamic"
    file_name: str
    char_count: int
    body_text: str
    raw_markdown: str


@dataclass(frozen=True)
class RagBackgroundDoc:
    """Background (`9.*.md`) reference document (excluded from vector retrieval)."""

    file_name: str
    title: str
    source_url: str
    char_count: int
    byte_size: int
    raw_markdown: str
    is_dynamic: bool = False


@dataclass(frozen=True)
class RagStagedDoc:
    """Uploaded or synced `.md` document residing in isolated staging directory."""

    file_name: str
    title: str
    source_url: str
    author: str
    published: str
    origin_source: str
    char_count: int
    empty_content: bool
    raw_markdown: str
    preview_chunks: tuple[RagChunkCard, ...]


@dataclass(frozen=True)
class RagDocumentInventory:
    """Snapshot of all RAG document layers visible in the admin dashboard."""

    tier2_docs: tuple[RagTier2Doc, ...]
    preset_cards: tuple[RagPresetCard, ...]
    background_docs: tuple[RagBackgroundDoc, ...]
    staged_docs: tuple[RagStagedDoc, ...]
    index_chunk_count: int
    index_ready: bool
    corpus_dir: str
    index_dir: str
    staged_dir: str


def _esc(value: object) -> str:
    return html.escape(str(value), quote=True)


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


def load_rag_document_inventory(
    *,
    corpus_dir: Path,
    dynamic_corpus_dir: Path | None = None,
    dynamic_presets_dir: Path | None = None,
    index_dir: Path | None = None,
    staged_dir: Path | None = None,
) -> RagDocumentInventory:
    """Load read-only snapshots of all 4 RAG knowledge layers (static + runtime overlay)."""
    corpus_path = Path(corpus_dir)
    live_chunks_by_file, index_ready = _read_live_index_chunks(index_dir)

    merged_corpus_files: dict[str, tuple[Path, bool]] = {}
    if corpus_path.is_dir():
        for path in sorted(corpus_path.iterdir()):
            if path.is_file() and path.suffix.lower() in {".md", ".txt"}:
                merged_corpus_files[path.name] = (path, False)
    if dynamic_corpus_dir is not None:
        dyn_corpus_path = Path(dynamic_corpus_dir)
        if dyn_corpus_path.is_dir():
            for path in sorted(dyn_corpus_path.iterdir()):
                if path.is_file() and path.suffix.lower() in {".md", ".txt"}:
                    merged_corpus_files[path.name] = (path, True)

    tier2_docs: list[RagTier2Doc] = []
    background_docs: list[RagBackgroundDoc] = []
    for file_name in sorted(merged_corpus_files):
        path, is_dynamic = merged_corpus_files[file_name]
        try:
            raw_text = path.read_text(encoding="utf-8")
            byte_size = path.stat().st_size
        except OSError:
            continue
        fm, body = split_frontmatter(raw_text)
        title = str(fm.get("title") or path.stem).strip()
        source_url = str(fm.get("source") or "").strip()

        if path.name.startswith("0."):
            live_chunks = live_chunks_by_file.get(path.name)
            if live_chunks:
                chunks = tuple(live_chunks)
                indexed = True
            else:
                chunks = _preview_chunks_for_markdown(
                    body,
                    doc_title=title,
                    file_name=path.name,
                    source_url=source_url,
                )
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
                )
            )

    preset_cards: list[RagPresetCard] = []
    catalog = PresetCatalog.from_corpus_dirs(corpus_path, dynamic_presets_dir)
    for preset in catalog.presets:
        preset_path = Path(preset.source_path) if getattr(preset, "source_path", None) else None
        raw_text = ""
        if preset_path is not None and preset_path.is_file():
            try:
                raw_text = preset_path.read_text(encoding="utf-8")
            except OSError:
                raw_text = preset.body
        else:
            raw_text = preset.body
        is_dynamic = bool(getattr(preset, "is_dynamic", False))
        preset_cards.append(
            RagPresetCard(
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
        )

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
                        if isinstance(entry, dict) and isinstance(entry.get("filename"), str):
                            manifest_by_file[entry["filename"]] = entry
            except (OSError, ValueError):
                pass

        md_files = sorted(
            (p for p in staged_path.glob("*.md") if p.is_file() and not p.name.startswith(".")),
            key=lambda p: (
                str(manifest_by_file.get(p.name, {}).get("published") or manifest_by_file.get(p.name, {}).get("update_time") or ""),
                p.stat().st_mtime,
            ),
            reverse=True,
        )
        for md_file in md_files:
            try:
                raw_text = md_file.read_text(encoding="utf-8")
            except OSError:
                continue
            fm, body = split_frontmatter(raw_text)
            meta = manifest_by_file.get(md_file.name, {})
            title = str(fm.get("title") or meta.get("title") or md_file.stem).strip()
            source_url = str(fm.get("source") or meta.get("source") or "").strip()
            author = str(fm.get("author") or meta.get("author") or "").strip()
            published = str(
                fm.get("published")
                or fm.get("update_time")
                or meta.get("published")
                or meta.get("update_time")
                or _format_mtime_utc8(md_file)
            ).strip()
            if len(published) > 16 and "T" in published:
                published = published[:10]
            origin_source = str(
                fm.get("origin_source") or meta.get("origin_source") or "local_file"
            ).strip()
            clean_body = body.strip()
            empty_content = bool(fm.get("empty_content", not bool(clean_body)))
            preview_chunks = _preview_chunks_for_markdown(
                clean_body,
                doc_title=title,
                file_name=md_file.name,
                source_url=source_url,
            )
            staged_docs.append(
                RagStagedDoc(
                    file_name=md_file.name,
                    title=title,
                    source_url=source_url,
                    author=author,
                    published=published,
                    origin_source=origin_source,
                    char_count=len(clean_body),
                    empty_content=empty_content,
                    raw_markdown=raw_text,
                    preview_chunks=preview_chunks,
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
        corpus_dir=str(corpus_path),
        index_dir=str(index_dir) if index_dir is not None else "",
        staged_dir=str(staged_dir) if staged_dir is not None else "",
    )


def _atomic_write_staged(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp-", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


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
    manifest_path = root / "manifest.json"
    manifest_articles: dict[str, dict[str, Any]] = {}
    if manifest_path.is_file():
        try:
            raw_m = json.loads(manifest_path.read_text(encoding="utf-8"))
            if isinstance(raw_m, dict) and isinstance(raw_m.get("articles"), dict):
                manifest_articles = {
                    str(k): dict(v)
                    for k, v in raw_m["articles"].items()
                    if isinstance(k, str) and isinstance(v, dict)
                }
        except (OSError, ValueError):
            manifest_articles = {}

    now_iso = datetime.now(UTC_PLUS_8).isoformat(timespec="seconds")
    saved = 0
    skipped = 0
    errors: list[str] = []
    saved_files: list[str] = []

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
            cleaned = clean_obsidian_clipper_markdown(decoded, fallback_title=Path(safe_base).stem)
            filename = safe_obsidian_output_filename(cleaned)
            target_path = root / filename
            _atomic_write_staged(target_path, cleaned.markdown_text)
            doc_key = f"obsidian_clipper:{filename}"
            manifest_articles[doc_key] = {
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
            }
        else:
            fm, body = split_frontmatter(decoded)
            content_sha256 = hashlib.sha256(decoded.encode("utf-8")).hexdigest()
            filename = _safe_raw_upload_filename(safe_base, content_sha256)
            target_path = root / filename
            final_text = decoded if decoded.endswith("\n") else (decoded + "\n")
            _atomic_write_staged(target_path, final_text)
            title = str(fm.get("title") or Path(safe_base).stem).strip()
            source = _normalize_article_url(fm.get("source"))
            published = str(fm.get("published") or fm.get("created") or "").strip()
            doc_key = f"manual_upload:{filename}"
            manifest_articles[doc_key] = {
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
            }

        saved += 1
        saved_files.append(filename)

    if saved:
        manifest_payload = {
            "schema_version": 1,
            "updated_at": now_iso,
            "count": len(manifest_articles),
            "articles": manifest_articles,
        }
        _atomic_write_staged(
            manifest_path,
            json.dumps(manifest_payload, ensure_ascii=False, indent=2) + "\n",
        )

    return {
        "saved": saved,
        "skipped": skipped,
        "files": saved_files,
        "errors": errors,
    }


def delete_staged_markdown_files(staged_dir: Path, filenames: Sequence[str]) -> int:
    """Safely delete one or more `.md` files inside `staged_dir` and update manifest.json once."""
    root = Path(staged_dir).resolve()
    if not root.is_dir():
        return 0

    deleted_names: set[str] = set()
    for raw_name in filenames:
        clean_name = str(raw_name or "").strip()
        if (
            not clean_name
            or clean_name in deleted_names
            or "/" in clean_name
            or "\\" in clean_name
            or ".." in clean_name
            or clean_name.startswith(".")
            or not clean_name.lower().endswith(".md")
        ):
            continue
        target = (root / clean_name).resolve()
        if target.parent != root or not target.is_file():
            continue
        try:
            target.unlink()
            deleted_names.add(clean_name)
        except OSError:
            continue

    if not deleted_names:
        return 0

    manifest_path = root / "manifest.json"
    if manifest_path.is_file():
        try:
            raw_m = json.loads(manifest_path.read_text(encoding="utf-8"))
            if isinstance(raw_m, dict) and isinstance(raw_m.get("articles"), dict):
                filtered = {
                    k: v
                    for k, v in raw_m["articles"].items()
                    if not (isinstance(v, dict) and v.get("filename") in deleted_names)
                }
                raw_m["articles"] = filtered
                raw_m["count"] = len(filtered)
                raw_m["updated_at"] = datetime.now(UTC_PLUS_8).isoformat(timespec="seconds")
                _atomic_write_staged(
                    manifest_path,
                    json.dumps(raw_m, ensure_ascii=False, indent=2) + "\n",
                )
        except (OSError, ValueError):
            pass
    return len(deleted_names)


def delete_staged_markdown_file(staged_dir: Path, filename: str) -> bool:
    """Safely delete a single `.md` file inside `staged_dir` and update manifest.json."""
    return delete_staged_markdown_files(staged_dir, (filename,)) > 0


_LINK_ICON_SVG = (
    '<svg width="14" height="14" viewBox="0 0 16 16" fill="none" stroke="currentColor" '
    'stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
    '<path d="M6.8 9.2a3.2 3.2 0 0 0 4.5 0l1.9-1.9a3.2 3.2 0 0 0-4.5-4.5L7.6 3.9"/>'
    '<path d="M9.2 6.8a3.2 3.2 0 0 0-4.5 0L2.8 8.7a3.2 3.2 0 0 0 4.5 4.5l1.1-1.1"/>'
    "</svg>"
)


def _render_source_link_icon(url: str) -> str:
    safe_url = _safe_http_url(url)
    if not safe_url:
        return ""
    return (
        f'<a class="rag-source-link" href="{_esc(safe_url)}" target="_blank" '
        f'rel="noopener noreferrer" aria-label="打开原文链接" title="打开原文链接">'
        f"{_LINK_ICON_SVG}</a>"
    )


def _render_notice(notice: str, notice_kind: str = "info") -> str:
    clean = str(notice or "").strip()
    if not clean:
        return ""
    css_class, role = _NOTICE_CLASS_BY_KIND.get(
        str(notice_kind or "info").strip().lower(), ("form-notice", "status")
    )
    return f'<p class="{css_class}" role="{role}">{_esc(clean)}</p>'


def _render_exclusive_drawers(panes: Sequence[tuple[str, str, str]]) -> str:
    """Render fixed-position, mutually exclusive drawer buttons and panels below."""
    triggers = "".join(
        f'<button type="button" class="rag-drawer-btn" data-rag-target="{_esc(key)}" aria-expanded="false">'
        f"{_esc(label)}</button>"
        for key, label, _ in panes
    )
    bodies = "".join(
        f'<div class="rag-drawer-pane" data-rag-pane="{_esc(key)}" hidden>{body_html}</div>'
        for key, _, body_html in panes
    )
    return (
        '<div class="rag-doc-tabs" data-rag-doc>'
        f'<div class="rag-tab-triggers">{triggers}</div>'
        f"{bodies}"
        "</div>"
    )


def _render_chunk_cards(chunks: Sequence[RagChunkCard]) -> str:
    if not chunks:
        return '<p class="rag-empty">暂无切块内容。</p>'
    items: list[str] = []
    for card in chunks:
        items.append(
            '<article class="rag-chunk-item">'
            '<div class="rag-chunk-head">'
            f'<span class="rag-chunk-path"><span class="rag-chunk-idx">#{card.index}</span>{_esc(card.header_path)}</span>'
            f'<span class="rag-tab-count">{card.char_count:,} 字</span>'
            "</div>"
            f'<p class="rag-chunk-text">{_esc(card.text)}</p>'
            "</article>"
        )
    return f'<div class="rag-chunk-grid">{"".join(items)}</div>'


def _matches_query(query_lower: str, *fields: str) -> bool:
    if not query_lower:
        return True
    return any(query_lower in (field or "").lower() for field in fields)


def render_admin_rag_page(
    inventory: RagDocumentInventory,
    *,
    active_tab: str = "all",
    query: str = "",
    notice: str = "",
    notice_kind: str = "info",
    rebuild_status: Any = None,
) -> str:
    """Render Reading Room HTML fragment for the admin RAG document library & upload page."""
    tab = active_tab if active_tab in VALID_RAG_TABS else "all"
    clean_query = str(query or "").strip()
    q_lower = clean_query.lower()

    tier2_filtered = [
        doc
        for doc in inventory.tier2_docs
        if _matches_query(q_lower, doc.title, doc.file_name, doc.source_url, doc.raw_markdown)
    ]
    presets_filtered = [
        card
        for card in inventory.preset_cards
        if _matches_query(
            q_lower,
            card.title,
            card.preset_id,
            " ".join(card.aliases),
            card.applicability,
            card.body_text,
        )
    ]
    bg_filtered = [
        doc
        for doc in inventory.background_docs
        if _matches_query(q_lower, doc.title, doc.file_name, doc.source_url, doc.raw_markdown)
    ]
    staged_filtered = [
        doc
        for doc in inventory.staged_docs
        if _matches_query(
            q_lower,
            doc.title,
            doc.file_name,
            doc.source_url,
            doc.author,
            doc.raw_markdown,
        )
    ]

    total_docs = (
        len(inventory.tier2_docs)
        + len(inventory.preset_cards)
        + len(inventory.background_docs)
        + len(inventory.staged_docs)
    )
    index_status_text = (
        f"已建索引 · {inventory.index_chunk_count:,} 个向量块"
        if inventory.index_ready
        else "未检测到 docstore.json · 显示模拟切块"
    )
    dynamic_preset_count = sum(1 for c in inventory.preset_cards if c.source_kind == "dynamic")
    non_empty_staged = sum(1 for d in inventory.staged_docs if not d.empty_content)

    kpi_strip = (
        '<section class="rag-kpi-strip" aria-label="知识库规模概览">'
        '<div class="rag-kpi">'
        '<span class="rag-kpi-label">向量检索文档（0. 语料）</span>'
        f'<span class="rag-kpi-value">{len(inventory.tier2_docs):,}</span>'
        f'<span class="rag-kpi-sub">{_esc(index_status_text)}</span>'
        "</div>"
        '<div class="rag-kpi">'
        '<span class="rag-kpi-label">固定答案卡片（1. 预设）</span>'
        f'<span class="rag-kpi-value">{len(inventory.preset_cards):,}</span>'
        f'<span class="rag-kpi-sub">内置 {len(inventory.preset_cards) - dynamic_preset_count} 张 · 动态热更 {dynamic_preset_count} 张</span>'
        "</div>"
        '<div class="rag-kpi">'
        '<span class="rag-kpi-label">背景参考资料（9. 语料）</span>'
        f'<span class="rag-kpi-value">{len(inventory.background_docs):,}</span>'
        '<span class="rag-kpi-sub">仅作背景参考 · 不入向量库</span>'
        "</div>"
        '<div class="rag-kpi">'
        '<span class="rag-kpi-label">已上传 / 暂存文档</span>'
        f'<span class="rag-kpi-value">{len(inventory.staged_docs):,}</span>'
        f'<span class="rag-kpi-sub">有效正文 {non_empty_staged} 篇 · 与线上索引隔离</span>'
        "</div>"
        "</section>"
    )

    rebuild_state = str(getattr(rebuild_status, "state", "idle") or "idle")
    rebuild_bar_class = "rag-pipeline-bar"
    if rebuild_state == "running":
        rebuild_bar_class += " rag-pipeline-bar--running"
        pending_note = "（已排队下一轮）" if getattr(rebuild_status, "pending_rerun", False) else ""
        rebuild_text = f"向量索引后台重建中{pending_note}（触发源：{getattr(rebuild_status, 'trigger_reason', '') or '-'}）· 完成后自动热重载，刷新可查看最新块数。"
    elif rebuild_state == "succeeded":
        rebuild_bar_class += " rag-pipeline-bar--succeeded"
        rebuild_text = (
            f"向量索引已就绪 · 最近重建于 {getattr(rebuild_status, 'finished_at', '') or '-'}："
            f"{getattr(rebuild_status, 'doc_count', 0)} 篇 · {getattr(rebuild_status, 'chunk_count', 0)} 块"
            f"（耗时 {getattr(rebuild_status, 'duration_ms', 0)} ms）"
        )
    elif rebuild_state == "failed":
        rebuild_bar_class += " rag-pipeline-bar--failed"
        rebuild_text = f"最近一次向量索引重建失败：{getattr(rebuild_status, 'error_message', '') or '未知错误'}（线上检索仍保持旧索引可用）"
    else:
        rebuild_text = f"自动化分流管线就绪：分流至 0. 向量库后自动后台重建并热重载；当前已索引 {inventory.index_chunk_count:,} 个向量块。"

    pipeline_bar = (
        f'<div class="{rebuild_bar_class}" role="status">'
        f"<span>{_esc(rebuild_text)}</span>"
        '<form method="post" action="/dashboard/admin/rag/index/rebuild">'
        f'<input type="hidden" name="tab" value="{_esc(tab)}">'
        '<button class="button button--ghost" type="submit"'
        + (" disabled" if rebuild_state == "running" else "")
        + ">立即重建向量索引</button>"
        "</form>"
        "</div>"
    )

    upload_panel = (
        '<section class="panel panel--span-12" aria-labelledby="rag-upload-title">'
        '<div class="panel-head">'
        "<div>"
        '<h2 id="rag-upload-title">上传 Markdown 文档</h2>'
        '<p class="panel-note">支持多选上传 <code>.md</code> 文件（单文件 ≤ 512 KiB，单次 ≤ 20 篇），存入独立暂存区供预览核对，不会直接改写线上向量索引。</p>'
        "</div>"
        "</div>"
        '<form class="rag-upload-form" method="post" action="/dashboard/admin/rag/upload" enctype="multipart/form-data">'
        f'<input type="hidden" name="tab" value="{_esc(tab)}">'
        '<div class="rag-upload-row">'
        '<input class="rag-file-input" type="file" name="files" accept=".md,.markdown,text/markdown" multiple required aria-label="选择 Markdown 文件">'
        '<button class="button" type="submit">上传并处理</button>'
        "</div>"
        '<div class="rag-upload-options">'
        '<label class="rag-check-label">'
        '<input type="checkbox" name="clean_obsidian" value="1" checked>'
        "<span>自动按 Obsidian Web Clipper 规则清洗（回填作者与发布日期、移除图片与编审尾注、修复转义、提升小节标题）</span>"
        "</label>"
        "</div>"
        "</form>"
        "</section>"
    )

    def _tab_href(target_tab: str) -> str:
        qs = f"tab={target_tab}"
        if clean_query:
            qs += f"&q={quote(clean_query)}"
        return f"/dashboard/admin/rag?{qs}"

    tab_defs = (
        ("all", "全部文档", total_docs),
        ("tier2", "向量检索 (0.)", len(inventory.tier2_docs)),
        ("presets", "固定卡片 (1.)", len(inventory.preset_cards)),
        ("background", "背景资料 (9.)", len(inventory.background_docs)),
        ("staged", "已上传 / 暂存", len(inventory.staged_docs)),
    )
    tabs_html = "".join(
        f'<a class="rag-tab" href="{_tab_href(t_key)}"'
        + (' aria-current="page"' if tab == t_key else "")
        + f">{_esc(t_label)}<span class=\"rag-tab-count\">{t_count}</span></a>"
        for t_key, t_label, t_count in tab_defs
    )

    toolbar = (
        '<div class="rag-toolbar">'
        f'<nav class="rag-tabs" aria-label="文档分类筛选">{tabs_html}</nav>'
        '<form class="rag-search-form" method="get" action="/dashboard/admin/rag">'
        f'<input type="hidden" name="tab" value="{_esc(tab)}">'
        f'<input class="rag-search-input" type="search" name="q" value="{_esc(clean_query)}" placeholder="搜索标题、文件名或正文…">'
        '<button class="button button--ghost" type="submit">筛选</button>'
        + (f'<a class="button button--ghost" href="/dashboard/admin/rag?tab={_esc(tab)}">清空</a>' if clean_query else "")
        + "</form>"
        "</div>"
    )

    sections: list[str] = []

    if tab in {"all", "tier2"}:
        rows: list[str] = []
        for doc in tier2_filtered:
            link_icon = _render_source_link_icon(doc.source_url)
            missing_url_note = "" if link_icon else '<span class="rag-inline-meta">未配置原文链接</span>'
            idx_badge = "已建索引" if doc.indexed else "待建索引"
            dyn_pill = '<span class="rag-dynamic-pill">动态入库</span>' if doc.is_dynamic else ""
            dyn_delete = (
                '<details class="rag-delete-confirm">'
                "<summary>移除</summary>"
                '<form method="post" action="/dashboard/admin/rag/dynamic/delete">'
                f'<input type="hidden" name="filename" value="{_esc(doc.file_name)}">'
                f'<input type="hidden" name="tab" value="{_esc(tab)}">'
                '<button class="button button--danger" type="submit">确认移除并重建索引</button>'
                "</form>"
                "</details>"
                if doc.is_dynamic
                else ""
            )
            rows.append(
                '<article class="rag-doc-row">'
                '<div class="rag-doc-head">'
                '<div class="rag-doc-title-group">'
                '<span class="rag-tier-tag rag-tier-tag--tier2">0. 向量库</span>'
                f"{dyn_pill}"
                f'<h3 class="rag-doc-title">{_esc(doc.title)}</h3>'
                f"{link_icon}"
                f'<code class="rag-file-code" title="{_esc(doc.file_name)}">{_esc(doc.file_name)}</code>'
                + (f'<span class="rag-inline-meta">更新 {_esc(doc.updated_at)}</span>' if doc.updated_at else "")
                + f"{missing_url_note}"
                + "</div>"
                '<div class="rag-row-actions">'
                f'<span class="rag-tab-count">{_esc(idx_badge)} · {len(doc.chunks)} 块 · {doc.char_count:,} 字</span>'
                f"{dyn_delete}"
                "</div>"
                "</div>"
                + _render_exclusive_drawers(
                    (
                        ("chunks", f"查看分块卡片（{len(doc.chunks)} 张）", _render_chunk_cards(doc.chunks)),
                        ("md", "查看原始 Markdown 文档", f'<pre class="rag-md-pre">{_esc(doc.raw_markdown)}</pre>'),
                    )
                )
                + "</article>"
            )
        body_html = f'<div class="rag-doc-list">{"".join(rows)}</div>' if rows else '<p class="rag-empty">没有匹配的 0. 向量检索文档。</p>'
        sections.append(
            '<section class="panel panel--span-12" aria-labelledby="rag-tier2-title">'
            '<div class="panel-head">'
            "<div>"
            '<h2 id="rag-tier2-title">向量检索文档（0. Tier 2 语料）</h2>'
            '<p class="panel-note">唯一进入 Tier 2 向量库的公开文档；展示实际切分后的检索分块卡片与原始 Markdown。</p>'
            "</div>"
            "</div>"
            f"{body_html}"
            "</section>"
        )

    if tab in {"all", "presets"}:
        rows = []
        for card in presets_filtered:
            source_label = "动态热更" if card.source_kind == "dynamic" else "内置静态"
            alias_chips = "".join(
                f'<span class="rag-alias-chip">{_esc(alias)}</span>' for alias in card.aliases
            )
            rows.append(
                '<article class="rag-doc-row">'
                '<div class="rag-doc-head">'
                '<div class="rag-doc-title-group">'
                '<span class="rag-tier-tag rag-tier-tag--preset">1. 固定卡片</span>'
                f'<h3 class="rag-doc-title">{_esc(card.title)}</h3>'
                f'<code class="rag-file-code" title="{_esc(card.preset_id)}">{_esc(card.preset_id)}</code>'
                f'<code class="rag-file-code" title="{_esc(card.file_name)}">{_esc(card.file_name)}</code>'
                "</div>"
                f'<span class="rag-tab-count">{_esc(source_label)} · {len(card.aliases)} 个别名 · {card.char_count:,} 字</span>'
                "</div>"
                + (f'<p class="rag-applicability">适用条件：{_esc(card.applicability)}</p>' if card.applicability else "")
                + (f'<div class="rag-alias-row" aria-label="触发别名">{alias_chips}</div>' if alias_chips else "")
                + _render_exclusive_drawers(
                    (("md", "查看直返正文与原始 Markdown", f'<pre class="rag-md-pre">{_esc(card.raw_markdown)}</pre>'),)
                )
                + "</article>"
            )
        body_html = f'<div class="rag-doc-list">{"".join(rows)}</div>' if rows else '<p class="rag-empty">没有匹配的 1. 固定答案卡片。</p>'
        sections.append(
            '<section class="panel panel--span-12" aria-labelledby="rag-presets-title">'
            '<div class="panel-head">'
            "<div>"
            '<h2 id="rag-presets-title">固定答案卡片（1. Tier 1 预设）</h2>'
            '<p class="panel-note">用于精确别名匹配与决策路由直返，不入向量库；如需审核或发布草稿请前往 <a href="/dashboard/presets">标准模板</a>。</p>'
            "</div>"
            "</div>"
            f"{body_html}"
            "</section>"
        )

    if tab in {"all", "background"}:
        rows = []
        for doc in bg_filtered:
            link_icon = _render_source_link_icon(doc.source_url)
            dyn_pill = '<span class="rag-dynamic-pill">动态入库</span>' if doc.is_dynamic else ""
            dyn_delete = (
                '<details class="rag-delete-confirm">'
                "<summary>移除</summary>"
                '<form method="post" action="/dashboard/admin/rag/dynamic/delete">'
                f'<input type="hidden" name="filename" value="{_esc(doc.file_name)}">'
                f'<input type="hidden" name="tab" value="{_esc(tab)}">'
                '<button class="button button--danger" type="submit">确认移除</button>'
                "</form>"
                "</details>"
                if doc.is_dynamic
                else ""
            )
            rows.append(
                '<article class="rag-doc-row">'
                '<div class="rag-doc-head">'
                '<div class="rag-doc-title-group">'
                '<span class="rag-tier-tag">9. 背景资料</span>'
                f"{dyn_pill}"
                f'<h3 class="rag-doc-title">{_esc(doc.title)}</h3>'
                f"{link_icon}"
                f'<code class="rag-file-code" title="{_esc(doc.file_name)}">{_esc(doc.file_name)}</code>'
                "</div>"
                '<div class="rag-row-actions">'
                f'<span class="rag-tab-count">不入向量库 · {doc.char_count:,} 字</span>'
                f"{dyn_delete}"
                "</div>"
                "</div>"
                + _render_exclusive_drawers(
                    (("md", "查看原始 Markdown 文档", f'<pre class="rag-md-pre">{_esc(doc.raw_markdown)}</pre>'),)
                )
                + "</article>"
            )
        body_html = f'<div class="rag-doc-list">{"".join(rows)}</div>' if rows else '<p class="rag-empty">没有匹配的 9. 背景资料。</p>'
        sections.append(
            '<section class="panel panel--span-12" aria-labelledby="rag-bg-title">'
            '<div class="panel-head">'
            "<div>"
            '<h2 id="rag-bg-title">背景参考资料（9. 语料）</h2>'
            '<p class="panel-note">馆情背景资料，仅供人工查阅参考，不纳入自动客服检索。</p>'
            "</div>"
            "</div>"
            f"{body_html}"
            "</section>"
        )

    if tab in {"all", "staged"}:
        rows = []
        for doc in staged_filtered:
            link_icon = _render_source_link_icon(doc.source_url)
            origin_label = _ORIGIN_LABELS.get(doc.origin_source, doc.origin_source or "暂存")
            empty_suffix = " · 纯图/空正文" if doc.empty_content else ""
            promote_menu = (
                '<details class="rag-promote-menu">'
                "<summary>分流 ▾</summary>"
                '<form class="rag-promote-popover" method="post" action="/dashboard/admin/rag/staged/promote">'
                f'<input type="hidden" name="filename" value="{_esc(doc.file_name)}">'
                f'<input type="hidden" name="tab" value="{_esc(tab)}">'
                '<button class="rag-promote-option" type="submit" name="target" value="tier2">'
                "<span>→ 0. 向量检索文档</span><small>入动态 0. 语料并自动重建索引</small>"
                "</button>"
                '<button class="rag-promote-option" type="submit" name="target" value="preset">'
                "<span>→ 1. 固定答案卡片</span><small>自动生成标准模板待审核草稿</small>"
                "</button>"
                '<button class="rag-promote-option" type="submit" name="target" value="background">'
                "<span>→ 9. 背景参考资料</span><small>归档参考，不入向量库</small>"
                "</button>"
                "</form>"
                "</details>"
                if not doc.empty_content
                else ""
            )
            delete_form = (
                '<details class="rag-delete-confirm">'
                "<summary>删除</summary>"
                '<form method="post" action="/dashboard/admin/rag/staged/delete">'
                f'<input type="hidden" name="filename" value="{_esc(doc.file_name)}">'
                f'<input type="hidden" name="tab" value="{_esc(tab)}">'
                '<button class="button button--danger" type="submit">确认删除</button>'
                "</form>"
                "</details>"
            )
            rows.append(
                '<article class="rag-doc-row">'
                '<div class="rag-doc-head">'
                '<div class="rag-doc-title-group">'
                f'<input class="rag-staged-check" type="checkbox" form="rag-staged-batch-form" name="filename" value="{_esc(doc.file_name)}" aria-label="选择 {_esc(doc.title)}">'
                '<span class="rag-tier-tag rag-tier-tag--staged">暂存文档</span>'
                f'<h3 class="rag-doc-title">{_esc(doc.title)}</h3>'
                f"{link_icon}"
                f'<code class="rag-file-code" title="{_esc(doc.file_name)}">{_esc(doc.file_name)}</code>'
                + (f'<span class="rag-inline-meta">{_esc(doc.published)}</span>' if doc.published else "")
                + (f'<span class="rag-inline-meta">{_esc(doc.author)}</span>' if doc.author else "")
                + "</div>"
                '<div class="rag-row-actions">'
                f'<span class="rag-tab-count">{_esc(origin_label)} · {len(doc.preview_chunks)} 模拟块 · {doc.char_count:,} 字{_esc(empty_suffix)}</span>'
                f"{promote_menu}"
                f"{delete_form}"
                "</div>"
                "</div>"
                + _render_exclusive_drawers(
                    (
                        ("chunks", f"查看模拟切块卡片（{len(doc.preview_chunks)} 张）", _render_chunk_cards(doc.preview_chunks)),
                        ("md", "查看 Markdown 文档内容", f'<pre class="rag-md-pre">{_esc(doc.raw_markdown)}</pre>'),
                    )
                )
                + "</article>"
            )
        batch_bar = (
            '<div class="rag-batch-bar">'
            '<label class="rag-check-label">'
            '<input type="checkbox" id="rag-staged-select-all">'
            f"<span>全选当前 {len(rows)} 篇</span>"
            "</label>"
            '<div class="rag-batch-actions">'
            '<details class="rag-promote-menu rag-batch-details">'
            '<summary>批量分流<span class="rag-staged-selected-count"></span> ▾</summary>'
            '<div class="rag-promote-popover">'
            '<button class="rag-promote-option rag-batch-action-btn" type="submit" form="rag-staged-batch-form" formaction="/dashboard/admin/rag/staged/promote-batch" name="target" value="tier2">'
            "<span>→ 0. 向量检索文档</span><small>合并一次后台重建索引并热重载</small>"
            "</button>"
            '<button class="rag-promote-option rag-batch-action-btn" type="submit" form="rag-staged-batch-form" formaction="/dashboard/admin/rag/staged/promote-batch" name="target" value="preset">'
            "<span>→ 1. 固定答案卡片</span><small>逐篇生成标准模板待审核草稿</small>"
            "</button>"
            '<button class="rag-promote-option rag-batch-action-btn" type="submit" form="rag-staged-batch-form" formaction="/dashboard/admin/rag/staged/promote-batch" name="target" value="background">'
            "<span>→ 9. 背景参考资料</span><small>批量归档背景资料，不入向量库</small>"
            "</button>"
            "</div>"
            "</details>"
            '<details id="rag-staged-batch-details" class="rag-delete-confirm rag-batch-details">'
            '<summary>批量删除<span class="rag-staged-selected-count"></span></summary>'
            '<form id="rag-staged-batch-form" method="post" action="/dashboard/admin/rag/staged/delete-batch">'
            f'<input type="hidden" name="tab" value="{_esc(tab)}">'
            '<button id="rag-staged-batch-submit" class="button button--danger rag-batch-action-btn" type="submit">确认批量删除</button>'
            "</form>"
            "</details>"
            "</div>"
            "</div>"
            if rows
            else ""
        )
        body_html = (
            f'{batch_bar}<div class="rag-doc-list">{"".join(rows)}</div>'
            if rows
            else '<p class="rag-empty">暂存区暂无文档，可通过上方表单上传 .md 文件。</p>'
        )
        sections.append(
            '<section class="panel panel--span-12" aria-labelledby="rag-staged-title">'
            '<div class="panel-head">'
            "<div>"
            '<h2 id="rag-staged-title">已上传 / 暂存文档</h2>'
            f'<p class="panel-note">存放于独立暂存目录 <code>{_esc(inventory.staged_dir)}</code>；核对切块后可一键分流至 0./1./9. 分类。</p>'
            "</div>"
            "</div>"
            f"{body_html}"
            "</section>"
        )

    notice_html = _render_notice(notice, notice_kind)
    return (
        notice_html
        + kpi_strip
        + pipeline_bar
        + upload_panel
        + toolbar
        + f'<div class="dashboard-grid">{"".join(sections)}</div>'
    )
