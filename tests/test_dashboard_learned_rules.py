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
    dynamic_presets_dir = tmp_path / "dynamic_presets"
    catalog = PresetCatalog.from_corpus_dir(corpus_dir)
    responder = SupportResponder(
        store=store,
        preset_catalog=catalog,
        corpus_dir=corpus_dir,
        dynamic_presets_dir=dynamic_presets_dir,
    )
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

            # Legacy /dashboard/admin/learned-rules redirects cleanly to unified /dashboard/presets.
            resp_legacy = await client.get("/dashboard/admin/learned-rules", headers=headers_get)
            assert resp_legacy.status_code == 303
            assert "/dashboard/presets?tab=active" in resp_legacy.headers["location"]

            # Unified /dashboard/presets renders merged sidebar item, single tab bar, segmented status pills, and candidate.
            resp = await client.get("/dashboard/presets?tab=learned", headers=headers_get)
            assert resp.status_code == 200
            assert "标准模板与词库" in resp.text
            assert 'href="/dashboard/presets" aria-current="page"><svg class="nav-icon"' in resp.text
            assert resp.text.count('<nav class="view-tabs"') == 1
            assert 'class="case-filter-toggle"' in resp.text
            assert 'class="learned-filter-form" data-soft-nav' in resp.text
            assert '<p class="metric-value">1<span class="metric-unit">条</span></p>' in resp.text
            assert 'style="' not in resp.text
            assert "早上好呀" in resp.text

            # Draft tab also includes learned lexicon CSS so soft-nav to active/learned never loses toolbar layout.
            resp_draft = await client.get("/dashboard/presets?tab=draft", headers=headers_get)
            assert resp_draft.status_code == 200
            assert ".learned-toolbar{" in resp_draft.text
            assert ".learned-filter-select{" in resp_draft.text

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

            # Template-bound UI: single tab bar, preset title, reply preview, baseline aliases, bottom add bar, and built-in templates.
            resp_tpl = await client.get("/dashboard/presets?tab=active", headers=headers_get)
            assert resp_tpl.status_code == 200
            assert resp_tpl.text.count('<nav class="view-tabs"') == 1
            assert "开馆时间" in resp_tpl.text
            assert "每天 8:00-22:00 开放。" in resp_tpl.text
            assert "读者问候" in resp_tpl.text
            assert "learned-add-bar" in resp_tpl.text
            assert 'style="' not in resp_tpl.text

            # Manual create bound to preset template -> hot-reloads immediately.
            resp_create = await client.post(
                "/dashboard/admin/learned-rules/create",
                headers=headers_post,
                content=urlencode(
                    {
                        "target_key": "preset:preset_opening_hours",
                        "match_type": "exact",
                        "pattern": "今天几点开门",
                        "return_query": "view=by_template&status=all",
                    }
                ),
            )
            assert resp_create.status_code == 303
            assert "result=created" in resp_create.headers["location"]
            hit_c, stage_c = responder.learned_rule_matcher.match_tier1("今天几点开门？")
            assert hit_c is not None and hit_c.target_id == "preset_opening_hours" and stage_c == "learned_exact"

            # Duplicate pattern on a different template -> conflict notice (never 500).
            resp_conf = await client.post(
                "/dashboard/admin/learned-rules/create",
                headers=headers_post,
                content=urlencode(
                    {
                        "target_key": "greeting:greeting",
                        "match_type": "exact",
                        "pattern": "今天几点开门",
                    }
                ),
            )
            assert resp_conf.status_code == 303
            assert "result=conflict" in resp_conf.headers["location"]

            # Missing preset -> missing-preset notice.
            resp_miss = await client.post(
                "/dashboard/admin/learned-rules/create",
                headers=headers_post,
                content=urlencode(
                    {
                        "target_key": "preset:nonexistent_preset",
                        "match_type": "exact",
                        "pattern": "随便问问",
                    }
                ),
            )
            assert resp_miss.status_code == 303
            assert "result=missing-preset" in resp_miss.headers["location"]

            # Rebind candidate from unknown -> preset_opening_hours on approve.
            r_rebind = store.record_learned_rule_candidate(
                target_kind="unknown",
                target_id="unknown",
                normalized_pattern="几时开馆",
                raw_example="几时开馆",
                reader_hash="h2",
                confidence=0.70,
                auto_eligible=False,
            )["rule"]
            resp_rebind = await client.post(
                f"/dashboard/admin/learned-rules/{r_rebind.rule_id}/approve",
                headers=headers_post,
                content=urlencode(
                    {
                        "target_key": "preset:preset_opening_hours",
                        "match_type": "exact",
                        "normalized_pattern": "几时开馆",
                    }
                ),
            )
            assert resp_rebind.status_code == 303
            assert "result=approved" in resp_rebind.headers["location"]
            rebound = store.get_learned_rule(r_rebind.rule_id)
            assert rebound is not None
            assert rebound.target_kind == "preset"
            assert rebound.target_id == "preset_opening_hours"
            hit_rb, _ = responder.learned_rule_matcher.match_tier1("几时开馆")
            assert hit_rb is not None and hit_rb.target_id == "preset_opening_hours"

            # Edit built-in greeting template -> persists & hot-reloads immediately.
            resp_edit_g = await client.post(
                "/dashboard/admin/learned-rules/templates/edit",
                headers=headers_post,
                content=urlencode(
                    {
                        "target_key": "greeting:greeting",
                        "body": "您好！欢迎来到汕头大学图书馆，请问有什么可以帮您？",
                    }
                ),
            )
            assert resp_edit_g.status_code == 303
            assert "result=tpl-saved" in resp_edit_g.headers["location"]
            assert responder.get_builtin_reply("greeting") == "您好！欢迎来到汕头大学图书馆，请问有什么可以帮您？"

            # Reset built-in greeting template -> restores default.
            resp_reset_g = await client.post(
                "/dashboard/admin/learned-rules/templates/reset",
                headers=headers_post,
                content=urlencode({"target_key": "greeting:greeting"}),
            )
            assert resp_reset_g.status_code == 303
            assert "result=tpl-reset" in resp_reset_g.headers["location"]
            assert "智能客服" in responder.get_builtin_reply("greeting")

            # Edit 1.* preset template -> writes dynamic overlay & hot-reloads catalog.
            resp_edit_p = await client.post(
                "/dashboard/admin/learned-rules/templates/edit",
                headers=headers_post,
                content=urlencode(
                    {
                        "target_key": "preset:preset_opening_hours",
                        "title": "开闭馆时间",
                        "applicability": "全馆开闭馆时间",
                        "aliases": "开馆时间\n闭馆时间",
                        "body": "每天 8:00-22:30 开放。",
                    }
                ),
            )
            assert resp_edit_p.status_code == 303
            assert "result=tpl-saved" in resp_edit_p.headers["location"]
            updated_p = responder.preset_catalog.get_by_id("preset_opening_hours")
            assert updated_p is not None
            assert updated_p.title == "开闭馆时间"
            assert updated_p.body == "每天 8:00-22:30 开放。"
            assert responder.preset_catalog.match_exact("闭馆时间") is not None

    try:
        asyncio.run(scenario())
    finally:
        store.close()
