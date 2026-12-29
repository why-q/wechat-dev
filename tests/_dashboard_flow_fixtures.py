from __future__ import annotations

import asyncio
import base64
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from urllib.parse import urlsplit
from fastapi import FastAPI
from support_backend import SupportPipeline, SupportStore
from support_backend.dashboard import create_dashboard_router
from support_backend.dashboard_flow import FLOW_EDGE_BY_ID, FLOW_GATE_BY_ID, FLOW_HUB_BY_ID

class _ASGIClient:
    def __init__(self, app: FastAPI):
        self.app = app

    def request(
        self,
        method: str,
        target: str,
        *,
        headers: dict[str, str] | None = None,
        scheme: str = "https",
    ) -> SimpleNamespace:
        parsed = urlsplit(target)
        path = parsed.path or "/"
        provided = {name.lower(): value for name, value in (headers or {}).items()}
        raw_headers = []
        if "host" not in provided:
            raw_headers.append((b"host", b"dashboard.example"))
        raw_headers.extend(
            (name.encode("ascii"), value.encode("utf-8"))
            for name, value in provided.items()
        )
        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "method": method,
            "scheme": scheme,
            "path": path,
            "raw_path": path.encode("ascii"),
            "query_string": parsed.query.encode("ascii"),
            "root_path": "",
            "headers": raw_headers,
            "client": ("127.0.0.1", 12345),
            "server": ("dashboard.example", 443 if scheme == "https" else 80),
            "state": {},
        }
        response_start: dict[str, object] = {}
        response_body = bytearray()
        delivered = False

        async def receive():
            nonlocal delivered
            if not delivered:
                delivered = True
                return {"type": "http.request", "body": b"", "more_body": False}
            return {"type": "http.disconnect"}

        async def send(message):
            if message["type"] == "http.response.start":
                response_start.update(message)
            elif message["type"] == "http.response.body":
                response_body.extend(message.get("body", b""))

        asyncio.run(self.app(scope, receive, send))
        response_headers = {
            k.decode("latin-1").lower(): v.decode("latin-1")
            for k, v in response_start.get("headers", [])
        }
        return SimpleNamespace(
            status_code=response_start["status"],
            headers=response_headers,
            text=response_body.decode("utf-8", errors="replace"),
        )

def _basic_auth(username: str, password: str) -> str:
    encoded = base64.b64encode(f"{username}:{password}".encode("utf-8")).decode("ascii")
    return f"Basic {encoded}"

class _DashboardFlowUnitTestsSupport(unittest.TestCase):
    def _assert_contiguous_plan(self, plan: dict[str, object]) -> None:
        all_nodes = set(FLOW_HUB_BY_ID) | set(FLOW_GATE_BY_ID)
        waypoints = plan["waypoints"]
        edges = plan["edges"]
        assert isinstance(waypoints, list) and isinstance(edges, list)
        self.assertGreaterEqual(len(waypoints), 2)
        self.assertEqual(len(edges), len(waypoints) - 1)
        for nid in waypoints:
            self.assertIn(nid, all_nodes)
        for idx, eid in enumerate(edges):
            self.assertIn(eid, FLOW_EDGE_BY_ID)
            edge = FLOW_EDGE_BY_ID[eid]
            self.assertEqual(edge["from"], waypoints[idx])
            self.assertEqual(edge["to"], waypoints[idx + 1])

class _DashboardFlowStoreAndRouteTestsSupport(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = SupportStore(Path(self._tmp.name) / "flow.sqlite")
        self.addCleanup(self.store.close)
        self.pipeline = SupportPipeline(self.store)
        self.app = FastAPI()
        self.app.include_router(
            create_dashboard_router(
                admin_password="admin-secret-pw",
                librarian_password="lib-secret-pw",
                public_origin="https://dashboard.example",
            )
        )
        self.app.state.support_pipeline = self.pipeline
        # A database-backed librarian needs an explicit department for reader-data routes.
        self.store.create_dashboard_user(
            username="circulation_librarian",
            display_name="流通馆员",
            password="lib-secret-pw",
            role="librarian",
            department="circulation",
        )
        self.client = _ASGIClient(self.app)
        self.admin_hdr = {"authorization": _basic_auth("admin", "admin-secret-pw")}
        self.lib_hdr = {"authorization": _basic_auth("circulation_librarian", "lib-secret-pw")}
