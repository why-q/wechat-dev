from __future__ import annotations

from frontend.assets import join_script_lines

RAG_DRAWER_SCRIPT: str = join_script_lines("rag-drawer.js", include="rag-editor.js")
