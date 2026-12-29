from __future__ import annotations

from pathlib import Path
import unittest
from support_backend.eval_schema import DEFAULT_EVAL_CASES_PATH

REPO_ROOT = Path(__file__).resolve().parents[1]

CORPUS_DIR = REPO_ROOT / "rag-poc" / "corpus"

V1_CASES = DEFAULT_EVAL_CASES_PATH

class _TestEvalWorkspaceSupport(unittest.TestCase):
    pass
