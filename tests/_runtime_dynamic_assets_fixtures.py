from __future__ import annotations

import json
from pathlib import Path
from support_backend.decision_client import DecisionAnswer

_REPO_ROOT = Path(__file__).resolve().parents[1]

_SEED_ASSETS_DIR = _REPO_ROOT / "data" / "seed-assets"

_STATIC_CORPUS_DIR = _REPO_ROOT / "rag-poc" / "corpus"

class _StubDecisionClient:
    """Deterministic stub replacing `/v1/systemone` for runtime tests."""

    def __init__(self) -> None:
        self.next_route = "unknown"
        self.next_preset_id = "none"
        self.next_case_relation: str | None = None
        self.raise_exc: Exception | None = None

    def evaluate(self, *, state, questions):
        if self.raise_exc is not None:
            raise self.raise_exc
        answers = {
            "route": DecisionAnswer(choice=self.next_route, confidence=0.95),
            "preset_id": DecisionAnswer(choice=self.next_preset_id, confidence=0.95),
        }
        if "case_relation" in questions and self.next_case_relation:
            answers["case_relation"] = DecisionAnswer(
                choice=self.next_case_relation, confidence=0.95
            )
        return answers, 15

def _write_minimal_index(index_dir: Path) -> None:
    index_dir.mkdir(parents=True, exist_ok=True)
    docstore = {
        "docstore/data": {
            "n1": {
                "__data__": {
                    "id_": "n1",
                    "text": "桑浦山校区图书馆开放时间 8:00-22:30",
                    "metadata": {"file_name": "0.开馆时间.md", "doc_title": "开馆时间"},
                }
            }
        }
    }
    (index_dir / "docstore.json").write_text(
        json.dumps(docstore, ensure_ascii=False), encoding="utf-8"
    )
    (index_dir / "default__vector_store.json").write_text("{}", encoding="utf-8")

def _make_payload(
    *,
    reader_id: str,
    content: str,
    msg_id: str,
    account_id: str = "gh_lib",
) -> dict[str, object]:
    return {
        "transport": "cloud",
        "to_user": account_id,
        "from_user": reader_id,
        "msg_type": "text",
        "event": "",
        "msg_id": msg_id,
        "create_time": "1792000000",
        "content": content,
        "wx_headers": {},
        "raw_body": "",
    }
