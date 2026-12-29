from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from support_backend.eval_schema import DEFAULT_EVAL_CASES_PATH
from support_backend.knowledge import Tier2Result

REPO_ROOT = Path(__file__).resolve().parents[1]

CORPUS_DIR = REPO_ROOT / "rag-poc" / "corpus"

V1_CASES_PATH = DEFAULT_EVAL_CASES_PATH

@dataclass
class _StubNode:
    metadata: dict[str, str]

@dataclass
class _StubRetrievedItem:
    node: _StubNode
    score: float | None

class _StubRetriever:
    def __init__(self, handler):
        self.handler = handler
        self.queries: list[str] = []

    def retrieve(self, query: str):
        self.queries.append(query)
        return self.handler(query)

class _StubDecisionClient:
    def __init__(self, handler):
        self.handler = handler
        self.calls: list[dict[str, object]] = []

    def evaluate(self, *, state, questions, timeout_seconds=None):
        self.calls.append({"state": state, "questions": questions})
        return self.handler(state, questions)

class _StubKnowledgeResponder:
    def __init__(self, handler):
        self.handler = handler
        self.calls: list[dict[str, object]] = []

    def query(self, question: str, *, clarification_context: str = "", allow_clarify: bool = True) -> Tier2Result:
        self.calls.append(
            {
                "question": question,
                "clarification_context": clarification_context,
                "allow_clarify": allow_clarify,
            }
        )
        return self.handler(question, clarification_context, allow_clarify)

class _StubJudgeClient:
    is_configured = True

    def __init__(self, handler):
        self.handler = handler
        self.calls: list[tuple[str, str]] = []

    def complete_json(self, system_prompt: str, user_prompt: str) -> dict[str, object]:
        self.calls.append((system_prompt, user_prompt))
        return self.handler(system_prompt, user_prompt)
