from __future__ import annotations

import os
from pathlib import Path
import tempfile
import unittest
from support_backend import PresetCatalog, Tier2Result

os.environ.setdefault("WECHAT_TOKEN", "test-only-token")

async def _asgi_req(
    application,
    method: str,
    path: str,
    *,
    body: bytes = b"",
    headers: dict[str, str] | None = None,
) -> tuple[int, str]:
    raw_headers = [(k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in (headers or {}).items()]
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": b"",
        "headers": raw_headers,
        "client": ("127.0.0.1", 12345),
        "server": ("127.0.0.1", 80),
        "state": {},
    }
    sent_done = False
    code = 500
    chunks: list[bytes] = []

    async def receive():
        nonlocal sent_done
        if sent_done:
            return {"type": "http.disconnect"}
        sent_done = True
        return {"type": "http.request", "body": body, "more_body": False}

    async def send(msg):
        nonlocal code
        if msg["type"] == "http.response.start":
            code = msg["status"]
        elif msg["type"] == "http.response.body":
            chunks.append(msg.get("body", b""))

    await application(scope, receive, send)
    return code, b"".join(chunks).decode("utf-8")

def _commit_ready_for_triage(store, outcome):
    store.defer_case_routing_to_triage = True
    batch = store.get_batch(outcome.batch.batch_id)
    if batch is None:
        raise AssertionError("triage test batch disappeared")
    if batch.status == "processing":
        committed, _ = store.commit_batch_generation(
            batch.batch_id, batch.generation, route_stage="ready_for_triage",
        )
    elif batch.status == "open":
        committed = store.flush_batch(batch.batch_id)
    elif batch.status == "flushed":
        committed = outcome.__class__(
            batch=batch, event_seqs=outcome.event_seqs, route_stage=batch.route_stage,
            staff_case_id=batch.staff_case_id, same_case_reason=outcome.same_case_reason,
        )
    else:
        committed = None
    if committed is None or committed.route_stage != "ready_for_triage":
        raise AssertionError("triage test batch did not reach ready_for_triage")
    return committed

class FakeTier2Responder:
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

class _PipelineFiltersAndKnowledgeRegressionTestsSupport(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "regression.db"
        self.catalog = PresetCatalog.from_corpus_dir(Path("rag-poc/corpus"))

    def tearDown(self):
        self.tmpdir.cleanup()
