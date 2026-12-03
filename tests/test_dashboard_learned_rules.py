"""Route & hot-reload tests for /dashboard/admin/learned-rules and triage feedback auto-revoke."""

from __future__ import annotations

import asyncio
import base64
from pathlib import Path
from urllib.parse import urlencode

from fastapi import FastAPI
import httpx

from support_backend.dashboard import create_dashboard_router
from support_backend.db import SupportStore
from support_backend.filters import classify_message
from support_backend.pipeline import SupportPipeline
from support_backend.presets import PresetCatalog, write_dynamic_preset
from support_backend.responder import SupportResponder


def _basic_auth(username: str, password: str) -> str:
    token = base64.b64encode(f"{username}:{password}".encode("utf-8")).decode("ascii")
    return f"Basic {token}"


def _build_app(tmp_path: Path):
    store = SupportStore(tmp_path / "support.db")
    corpus_dir = tmp_path / "corpus"
    corpus_dir.mkdir()
    write_dynamic_preset(
        corpus_dir,
        preset_id="preset_opening_hours",
        title="开馆时间",
        aliases=["开馆时间"],
        applicability="常规开馆时间",
        body="每天 8:00-22:00 开放。",
    )
    catalog = PresetCatalog.from_corpus_dir(corpus_dir)
    responder = SupportResponder(store=store, preset_catalog=catalog)
    app = FastAPI()
    app.state.support_pipeline = SupportPipeline(store=store, responder=responder)
    app.state.support_responder = responder
    app.include_router(
        create_dashboard_router(
            admin_password="secret-admin-password-123",
            public_origin="https://dashboard.example.test",
        )
    )
    return app, store, responder


def test_dashboard_learned_rules_approve_regex_revoke_and_triage_auto_revoke(tmp_path: Path) -> None:
    app, store, responder = _build_app(tmp_path)
    headers_get = {"Authorization": _basic_auth("admin", "secret-admin-password-123")}
    headers_post = {
        **headers_get,
        "Origin": "https://dashboard.example.test",
        "Content-Type": "application/x-www-form-urlencoded",
    }

    async def scenario():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport,
            base_url="https://dashboard.example.test",
            follow_redirects=False,
        ) as client:
            r_cand = store.record_learned_rule_candidate(
                target_kind="greeting",
                target_id="greeting",
                normalized_pattern="早上好呀",
                raw_example="早上好呀",
                reader_hash="h1",
                confidence=0.78,
                auto_eligible=False,
            )["rule"]

            # Page renders candidate.
            resp = await client.get("/dashboard/admin/learned-rules", headers=headers_get)
            assert resp.status_code == 200
            assert "自学习词库" in resp.text
            assert "早上好呀" in resp.text

            # Invalid regex rejected cleanly.
            resp_bad = await client.post(
                f"/dashboard/admin/learned-rules/{r_cand.rule_id}/approve",
                headers=headers_post,
                content=urlencode(
                    {
                        "return_status": "candidate",
                        "match_type": "regex",
                        "normalized_pattern": "^早上好.*$",
                    }
                ),
            )
            assert resp_bad.status_code == 303
            assert "result=invalid" in resp_bad.headers["location"]

            # Valid anchored regex approved & hot-reloaded into responder!
            resp_ok = await client.post(
                f"/dashboard/admin/learned-rules/{r_cand.rule_id}/approve",
                headers=headers_post,
                content=urlencode(
                    {
                        "return_status": "candidate",
                        "match_type": "regex",
                        "normalized_pattern": r"^(?:早上|中午|晚上)好[呀啊]?$",
                    }
                ),
            )
            assert resp_ok.status_code == 303
            assert "result=approved" in resp_ok.headers["location"]
            hit, stage = responder.learned_rule_matcher.match_tier1("晚上好呀")
            assert hit is not None and hit.rule_id == r_cand.rule_id and stage == "learned_regex"

            # Record a triage run referencing the learned rule, then submit misroute feedback -> auto-revokes & unloads!
            ingest = store.ingest_event(
                {
                    "to_user": "acc1",
                    "from_user": "r_fb",
                    "msg_id": "m_fb_1",
                    "msg_type": "text",
                    "content": "晚上好呀",
                },
                classify_message("text", "晚上好呀"),
            )
            assert ingest.batch is not None
            run_id = store.record_triage_run(
                batch_id=ingest.batch.batch_id,
                account_id="acc1",
                reader_id="r_fb",
                generation=1,
                clarified_already=False,
                stage_path="learned_regex",
                learned_rule_id=r_cand.rule_id,
            )
            resp_fb = await client.post(
                f"/dashboard/admin/triage/{run_id}/feedback",
                headers=headers_post,
                content=urlencode({"expected_route": "staff_action", "note": "误杀"}),
            )
            assert resp_fb.status_code == 303
            assert store.get_learned_rule(r_cand.rule_id).status == "revoked"
            # Immediately unloaded from live matcher!
            hit_after, _ = responder.learned_rule_matcher.match_tier1("晚上好呀")
            assert hit_after is None

            # Reject (denylist) flow works too.
            resp_rej = await client.post(
                f"/dashboard/admin/learned-rules/{r_cand.rule_id}/reject",
                headers=headers_post,
                content=urlencode({"return_status": "revoked"}),
            )
            assert resp_rej.status_code == 303
            assert "result=rejected" in resp_rej.headers["location"]
            assert store.get_learned_rule(r_cand.rule_id).status == "denylisted"

    try:
        asyncio.run(scenario())
    finally:
        store.close()
