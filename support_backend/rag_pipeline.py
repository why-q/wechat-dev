"""Automated RAG promotion manager with async index hot reload."""

from __future__ import annotations

import fcntl
from pathlib import Path
import threading
from typing import Any

from .knowledge_index import build_tier2_index
from .rag_pipeline_corpus import _RagPromotionCorpusMixin, export_dynamic_corpus
from .rag_pipeline_promotion import _RagPromotionPromotionMixin
from .rag_pipeline_rebuild import _RagPromotionRebuildMixin
from .rag_pipeline_support import (
    BuildIndexFn,
    CorpusMoveOutcome,
    IndexRebuildStatus,
    PresetLlmFn,
    PromotionOutcome,
    ReloadIndexFn,
    UTC_PLUS_8,
    VALID_CORPUS_MOVE_TARGETS,
    VALID_PROMOTE_TARGETS,
    safe_promoted_filename,
)
from .shared import atomic_write_text


class RagPromotionManager(_RagPromotionRebuildMixin, _RagPromotionPromotionMixin, _RagPromotionCorpusMixin):
    """Coordinates staged document promotion, dynamic corpus overlay, and async index hot-reload."""

    def __init__(
        self,
        *,
        corpus_dir: Path,
        dynamic_corpus_dir: Path,
        runtime_index_dir: Path,
        staged_dir: Path,
        build_index_fn: BuildIndexFn | None = None,
        reload_index_fn: ReloadIndexFn | None = None,
        model_router: Any = None,
        db_path: Path | None = None,
    ) -> None:
        self.corpus_dir = Path(corpus_dir)
        self.dynamic_corpus_dir = Path(dynamic_corpus_dir)
        self.runtime_index_dir = Path(runtime_index_dir)
        self.staged_dir = Path(staged_dir)
        self._build_index_fn = build_index_fn or build_tier2_index
        self._uses_default_builder = build_index_fn is None
        self._reload_index_fn = reload_index_fn
        self._model_router = model_router
        self.db_path = Path(db_path) if db_path is not None else None
        self._lock = threading.Lock()
        self._status = IndexRebuildStatus()
        self._running = False
        self._pending_rerun = False
        self._pending_reason = ""
        self._worker_thread: threading.Thread | None = None
