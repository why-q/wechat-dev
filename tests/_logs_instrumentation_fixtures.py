from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import unittest
from support_backend.knowledge import Tier2Result
from support_backend.llm_client import UnifiedModelRouter
from support_backend.model_config import (
    ModelConfig,
    ModelRegistry,
    ModelsConfig,
    ProviderConfig,
    SLOT_TIER1_DECISION,
    SLOT_TIER2_RAG_CHAT,
    SlotConfig,
)
from support_backend.presets import PresetCatalog, PresetDocument

os.environ.setdefault("WECHAT_TOKEN", "test-only-token")

async def _async_asgi_request(
    application,
    method: str,
    path: str,
    *,
    query: str = "",
    body: bytes = b"",
    headers: dict[str, str] | None = None,
    scheme: str = "http",
) -> tuple[int, str, BaseException | None]:
    raw_headers = [
        (key.lower().encode("latin-1"), value.encode("latin-1"))
        for key, value in (headers or {}).items()
    ]
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": scheme,
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": query.encode("latin-1"),
        "headers": raw_headers,
        "client": ("127.0.0.1", 12345),
        "server": ("127.0.0.1", 443 if scheme == "https" else 80),
        "state": {},
    }
    delivered = False
    status_code = 500
    chunks: list[bytes] = []
    raised: BaseException | None = None

    async def receive():
        nonlocal delivered
        if delivered:
            return {"type": "http.disconnect"}
        delivered = True
        return {"type": "http.request", "body": body, "more_body": False}

    async def send(message):
        nonlocal status_code
        if message["type"] == "http.response.start":
            status_code = message["status"]
        elif message["type"] == "http.response.body":
            chunks.append(message.get("body", b""))

    try:
        await application(scope, receive, send)
    except BaseException as exc:
        raised = exc
    return status_code, b"".join(chunks).decode("utf-8"), raised

class _FakeClock:
    def __init__(self, start: float = 1_764_600_000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += seconds
        return self.now

class _StubDecisionClient:
    def __init__(self, handler) -> None:
        self._handler = handler

    def evaluate(self, *, state, questions):
        return self._handler(state, questions)

class _StubKnowledgeResponder:
    def __init__(self, result: Tier2Result) -> None:
        self._result = result

    def query(self, question: str, *, clarification_context: str = "", allow_clarify: bool = True) -> Tier2Result:
        return self._result

@dataclass
class _StubNode:
    text: str
    metadata: dict[str, str]

    def get_content(self) -> str:
        return self.text

@dataclass
class _StubRetrievedItem:
    node: _StubNode
    score: float

class _StubRetriever:
    def __init__(self, items: list[_StubRetrievedItem]) -> None:
        self._items = items

    def retrieve(self, query: str) -> list[_StubRetrievedItem]:
        return list(self._items)

def _dump_all_logs_text(items) -> str:
    parts: list[str] = []
    for item in items:
        parts.append(item.summary)
        parts.append(item.flow_stage)
        parts.append(item.event)
        parts.append(item.trace_id)
        parts.append(json.dumps(item.detail, ensure_ascii=False))
    return "\n".join(parts)

def _sample_catalog() -> PresetCatalog:
    return PresetCatalog(
        [
            PresetDocument(
                preset_id="opening_hours",
                title="图书馆开闭馆时间",
                aliases=("开馆时间", "几点开门"),
                applicability="查询图书馆日常开闭馆时间",
                body="桑浦山与东海岸校区图书馆每日 08:00-22:30 开放。",
                source_path=Path("1. 开闭馆时间.md"),
            )
        ]
    )

def _build_two_candidate_router(
    tmp_path: Path,
    *,
    chat_caller=None,
    systemone_caller=None,
) -> UnifiedModelRouter:
    cfg = ModelsConfig(
        providers=(
            ProviderConfig(
                id="p_chat",
                name="Chat Provider",
                protocol="openai_chat",
                base_url="https://api.example.com/v1",
                api_key="sk-secret-chat-key-9999",
            ),
            ProviderConfig(
                id="p_sys1",
                name="SystemOne Provider",
                protocol="systemone",
                base_url="https://decision.example.com/v1",
                api_key="sk-secret-decision-key-8888",
            ),
        ),
        models=(
            ModelConfig(id="m_chat_1", name="Chat Primary", provider_id="p_chat", model_name="gpt-a", capabilities=("chat",)),
            ModelConfig(id="m_chat_2", name="Chat Backup", provider_id="p_chat", model_name="gpt-b", capabilities=("chat",)),
            ModelConfig(id="m_sys_1", name="Dec Primary", provider_id="p_sys1", model_name="sys1-a", capabilities=("decision",)),
        ),
        slots={
            SLOT_TIER2_RAG_CHAT: SlotConfig(primary="m_chat_1", fallbacks=("m_chat_2",)),
            SLOT_TIER1_DECISION: SlotConfig(primary="m_sys_1", fallbacks=("m_chat_2",)),
        },
    )
    reg = ModelRegistry(tmp_path / "models.json")
    reg.save_config(cfg)
    return UnifiedModelRouter(
        reg,
        chat_caller=chat_caller,
        systemone_caller=systemone_caller,
    )

class _LogsInstrumentationFlowTestsSupport(unittest.TestCase):
    pass
