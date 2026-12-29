"""Tier 2 knowledge base builder and citation-verified RAG responder for `0.` corpus docs."""

from __future__ import annotations

from .knowledge_corpus import (
    DEFAULT_CHUNK_OVERLAP,
    DEFAULT_CHUNK_SIZE,
    DEFAULT_LONG_ANSWER_CHARS,
    DEFAULT_MIN_SCORE,
    DEFAULT_RAG_TIMEOUT_SECONDS,
    DEFAULT_TOP_K,
    ChunkPreview,
    KnowledgeError,
    Tier2Result,
    build_chunks_from_corpus,
    format_grounded_answer,
    is_campus_contact_question,
    list_tier2_source_files,
    strip_model_urls,
)
from .knowledge_config import KnowledgeApiConfig, load_knowledge_api_config
from .knowledge_index import build_tier2_index, recover_tier2_index, tier2_index_restore_generation
from .knowledge_responder import Tier2KnowledgeResponder
from .knowledge_cli import main

if __name__ == "__main__":
    raise SystemExit(main())
