from __future__ import annotations

from pathlib import Path
from .dashboard_assets import _load_stylesheet

RAG_DOCS_EXTRA_CSS: str = _load_stylesheet((
    Path(__file__).parent / "styles" / "rag-docs-library.css",
    Path(__file__).parent / "styles" / "rag-docs-panels.css",
)).decode("utf-8")
