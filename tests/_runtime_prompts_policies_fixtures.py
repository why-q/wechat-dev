from __future__ import annotations

import json
import os
from pathlib import Path
from support_backend.db import BatchSnapshot, FlushOutcome
from support_backend.knowledge import Tier2KnowledgeResponder
from support_backend.llm_client import UnifiedModelRouter
from support_backend.model_config import ModelRegistry

os.environ.setdefault("WECHAT_TOKEN", "test-only-token")

_REPO_ROOT = Path(__file__).resolve().parents[1]

_SEED_ASSETS_DIR = _REPO_ROOT / "data" / "seed-assets"

_STATIC_CORPUS_DIR = _REPO_ROOT / "rag-poc" / "corpus"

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

def _make_models_config(path: Path) -> ModelRegistry:
    payload = {
        "version": 1,
        "allow_private_urls": True,
        "providers": [
            {
                "id": "prov_chat",
                "name": "Stub Chat",
                "base_url": "https://stub.invalid/v1",
                "api_key": "sk-stub",
                "protocol": "openai_chat",
                "enabled": True,
            }
        ],
        "models": [
            {
                "id": "m_chat",
                "provider_id": "prov_chat",
                "model_name": "stub-chat-model",
                "capabilities": ["chat"],
                "enabled": True,
            }
        ],
        "slots": {
            "tier1_decision": {"primary": "m_chat", "fallbacks": []},
            "tier2_rag_chat": {"primary": "m_chat", "fallbacks": []},
            "preset_workflow": {"primary": "m_chat", "fallbacks": []},
            "eval_judge": {"primary": "m_chat", "fallbacks": []},
        },
    }
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return ModelRegistry(path)

class _FakeRetrievedItem:
    def __init__(self, text: str, metadata: dict[str, str], score: float = 0.9) -> None:
        self.score = score
        self._text = text
        self.metadata = metadata
        self.node = self

    def get_content(self) -> str:
        return self._text

class _FakeRetriever:
    def __init__(self, items: list[_FakeRetrievedItem]) -> None:
        self._items = items

    def retrieve(self, _query: str) -> list[_FakeRetrievedItem]:
        return list(self._items)

def _make_stub_knowledge_responder(
    *,
    model_router: UnifiedModelRouter,
    items: list[_FakeRetrievedItem],
    long_threshold: int = 20,
) -> Tier2KnowledgeResponder:
    kr = Tier2KnowledgeResponder.__new__(Tier2KnowledgeResponder)
    kr._env = None
    kr._timeout_seconds = 10.0
    kr._model_router = model_router
    kr._prompt_catalog_getter = None
    kr._policy_catalog_getter = None
    kr.index_dir = Path(".")
    kr.top_k = 4
    kr.min_score = 0.2
    kr.long_threshold = long_threshold
    import threading

    kr._lock = threading.Lock()
    kr._legacy_http_clients = []
    kr._embed_model = None
    kr._embed_signature = None
    kr._router_version = model_router.registry.version
    kr._index = None
    kr._retriever = _FakeRetriever(items)
    kr._llm = None
    return kr

def _make_flush_outcome(batch_id: int, reader_id: str, text: str, now_epoch: float) -> FlushOutcome:
    return FlushOutcome(
        batch=BatchSnapshot(
            batch_id=batch_id,
            account_id="gh_lib",
            reader_id=reader_id,
            status="flushed",
            first_received_at_epoch=now_epoch,
            last_received_at_epoch=now_epoch,
            quiet_deadline_epoch=now_epoch,
            max_deadline_epoch=now_epoch,
            flush_at_epoch=now_epoch,
            message_count=1,
            merged_text=text,
            flushed_at_epoch=now_epoch,
            route_stage="ready_for_triage",
            staff_case_id=None,
        ),
        event_seqs=(batch_id,),
        route_stage="ready_for_triage",
    )
