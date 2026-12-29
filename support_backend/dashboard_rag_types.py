from __future__ import annotations

from .filter_rules import (
    FilterLoadError,
    FilterRuleDocument,
)
from .policies import (
    PolicyDocument,
    PolicyLoadError,
)
from .prompts import (
    PromptDocument,
    PromptLoadError,
)
from .templates import (
    TemplateDocument,
    TemplateLoadError,
)

from dataclasses import dataclass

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
    parse_error: str = ""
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
    parse_error: str = ""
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
    parse_error: str = ""
@dataclass(frozen=True)
class RagStagedDoc:
    """List metadata for an uploaded or synced Markdown document."""

    file_name: str
    title: str
    source_url: str
    author: str
    published: str
    origin_source: str
    char_count: int | None
    byte_size: int
    empty_content: bool
@dataclass(frozen=True)
class RagDocumentInventory:
    """Snapshot of all RAG knowledge, template, filter, prompt, and policy asset layers."""

    tier2_docs: tuple[RagTier2Doc, ...]
    preset_cards: tuple[RagPresetCard, ...]
    background_docs: tuple[RagBackgroundDoc, ...]
    staged_docs: tuple[RagStagedDoc, ...]
    index_chunk_count: int
    index_ready: bool
    corpus_dir: str
    index_dir: str
    staged_dir: str
    template_cards: tuple[TemplateDocument, ...] = ()
    template_load_errors: tuple[TemplateLoadError, ...] = ()
    filter_cards: tuple[FilterRuleDocument, ...] = ()
    filter_load_errors: tuple[FilterLoadError, ...] = ()
    prompt_cards: tuple[PromptDocument, ...] = ()
    prompt_load_errors: tuple[PromptLoadError, ...] = ()
    policy_cards: tuple[PolicyDocument, ...] = ()
    policy_load_errors: tuple[PolicyLoadError, ...] = ()
    corpus_seeded: bool = False
    presets_seeded: bool = False
    templates_dir: str = ""
    filters_dir: str = ""
    prompts_dir: str = ""
    policies_dir: str = ""
    seed_filter_ids: frozenset[str] = frozenset()
