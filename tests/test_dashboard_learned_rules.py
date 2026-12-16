"""Route & hot-reload tests for /dashboard/admin/learned-rules and triage feedback auto-revoke."""

from __future__ import annotations

import asyncio
import base64
from pathlib import Path
import tempfile
import threading
import unittest
from unittest import mock
from urllib.parse import urlencode

from fastapi import FastAPI
import httpx

import support_backend.dashboard as dashboard_module
from support_backend.dashboard import create_dashboard_router
from support_backend.db import SupportStore
from support_backend.filters import classify_message
from support_backend.pipeline import SupportPipeline
from support_backend.presets import PresetCatalog, write_dynamic_preset
from support_backend.responder import SupportResponder

try:
    from tests.test_dashboard_rag import _editor_revision
except ImportError:
    from test_dashboard_rag import _editor_revision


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


class DashboardLearnedRulesTests(unittest.TestCase):
    def test_manual_create_and_approval_reject_identity_without_echoing_it(self):
        async def scenario(app, store, responder):
            candidate = store.record_learned_rule_candidate(
                target_kind="preset", target_id="preset_opening_hours", normalized_pattern="何时开门",
                raw_example="何时开门？", reader_hash="sample", confidence=0.75, auto_eligible=False,
            )["rule"]
            origin = "https://dashboard.example.test"
            headers = {"Authorization": _basic_auth("admin", "secret-admin-password-123"), "Origin": origin}
            private = "学号２０２４１２３４"
            create = "/dashboard/admin/learned-rules/create"
            approve = f"/dashboard/admin/learned-rules/{candidate.rule_id}/approve"
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=origin, headers=headers) as client:
                for path, data in (
                    (create, {"target_key": "preset:preset_opening_hours", "pattern": private}),
                    (approve, {"normalized_pattern": private}),
                ):
                    response = await client.post(path, data=data)
                    assert response.status_code == 303 and "result=private-pattern" in response.headers["location"]
                    page = await client.get(response.headers["location"])
                    assert page.status_code == 200 and "私人身份信息" in page.text
                    assert private not in page.text and "20241234" not in page.text
                assert store.list_learned_rules() == [candidate]
                assert responder.learned_rule_matcher.match_tier1(private) == (None, "")

                created = await client.post(create, data={"target_key": "preset:preset_opening_hours", "pattern": "学号"})
                assert "result=created" in created.headers["location"]
                hit, stage = responder.learned_rule_matcher.match_tier1("学号")
                assert hit.target_id == "preset_opening_hours" and stage == "learned_exact"

        with tempfile.TemporaryDirectory() as directory:
            app, store, responder = _build_app(Path(directory))
            try:
                asyncio.run(scenario(app, store, responder))
            finally:
                store.close()

    def test_onsite_approval_rejects_regex_and_loads_only_the_whole_phrase(self):
        async def scenario(app, store, responder):
            candidate = store.record_learned_rule_candidate(
                target_kind="onsite", target_id="onsite", normalized_pattern="图书馆好热",
                raw_example="图书馆好热", reader_hash="test", confidence=0.99, auto_eligible=False,
            )["rule"]
            origin = "https://dashboard.example.test"
            headers = {"Authorization": _basic_auth("admin", "secret-admin-password-123"), "Origin": origin}
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=origin, headers=headers) as client:
                url = f"/dashboard/admin/learned-rules/{candidate.rule_id}/approve"
                refused = await client.post(url, data={"match_type": "regex", "normalized_pattern": "^图书馆好热$"})
                self.assertIn("result=invalid", refused.headers["location"])
                self.assertEqual(store.get_learned_rule(candidate.rule_id).status, "candidate")
                approved = await client.post(url, data={"match_type": "exact"})
                self.assertIn("result=approved", approved.headers["location"])
                self.assertEqual(responder.learned_rule_matcher.match_tier1("图书馆好热！")[0].rule_id, candidate.rule_id)
                self.assertIsNone(responder.learned_rule_matcher.match_tier1("图书馆好热，怎么办")[0])

        with tempfile.TemporaryDirectory() as directory:
            app, store, responder = _build_app(Path(directory))
            try:
                asyncio.run(scenario(app, store, responder))
            finally:
                store.close()
    def test_dashboard_learned_rules_approve_regex_revoke_and_triage_auto_revoke(self) -> None:
        tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(tmpdir.cleanup)
        tmp_path = Path(tmpdir.name)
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


class LearnedTemplatePresetEditRollbackTests(unittest.TestCase):
    """Regression tests for locking, rollback, and OSError handling in preset template edit."""

    def _make_two_preset_app(self, tmp_path: Path):
        app, store, responder = _build_app(tmp_path)
        assert responder.corpus_dir is not None
        assert responder.dynamic_presets_dir is not None
        write_dynamic_preset(
            responder.corpus_dir,
            preset_id="preset_book_renew",
            title="图书续借",
            aliases=["图书续借"],
            applicability="普通图书续借说明",
            body="可在微信公众号菜单自助续借一次。",
        )
        responder.reload_presets()
        headers_get = {"Authorization": _basic_auth("admin", "secret-admin-password-123")}
        headers_post = {
            **headers_get,
            "Origin": "https://dashboard.example.test",
            "Content-Type": "application/x-www-form-urlencoded",
        }
        return app, store, responder, headers_get, headers_post

    def test_alias_collision_rolls_back_fresh_and_existing_dynamic_files(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            app, store, responder, _, headers_post = self._make_two_preset_app(Path(td))
            corpus_dir = responder.corpus_dir
            dynamic_dir = responder.dynamic_presets_dir
            assert corpus_dir is not None and dynamic_dir is not None

            async def scenario() -> None:
                transport = httpx.ASGITransport(app=app)
                async with httpx.AsyncClient(
                    transport=transport,
                    base_url="https://dashboard.example.test",
                    follow_redirects=False,
                ) as client:
                    # 1) Fresh dynamic overlay with colliding alias -> conflict & no stray 1.*.md left on disk.
                    resp_conflict = await client.post(
                        "/dashboard/admin/learned-rules/templates/edit",
                        headers=headers_post,
                        content=urlencode(
                            {
                                "target_key": "preset:preset_book_renew",
                                "title": "图书续借",
                                "applicability": "普通图书续借说明",
                                "aliases": "图书续借\n开馆时间",
                                "body": "冲突内容不应落盘。",
                            }
                        ),
                    )
                    self.assertEqual(resp_conflict.status_code, 303)
                    self.assertIn("result=conflict", resp_conflict.headers["location"])
                    self.assertEqual(list(dynamic_dir.glob("1.*.md")) if dynamic_dir.is_dir() else [], [])
                    reloaded = PresetCatalog.from_corpus_dirs(corpus_dir, dynamic_dir)
                    self.assertEqual(reloaded.match_exact("开馆时间").preset_id, "preset_opening_hours")
                    self.assertEqual(reloaded.match_exact("图书续借").preset_id, "preset_book_renew")

                    # 2) Valid edit creates an existing dynamic overlay.
                    resp_ok = await client.post(
                        "/dashboard/admin/learned-rules/templates/edit",
                        headers=headers_post,
                        content=urlencode(
                            {
                                "target_key": "preset:preset_book_renew",
                                "title": "图书续借",
                                "applicability": "普通图书续借说明",
                                "aliases": "图书续借\n怎么续借",
                                "body": "初版动态续借说明。",
                            }
                        ),
                    )
                    self.assertEqual(resp_ok.status_code, 303)
                    self.assertIn("result=tpl-saved", resp_ok.headers["location"])
                    orig_file = dynamic_dir / "1. 图书续借.md"
                    self.assertTrue(orig_file.is_file())
                    orig_content = orig_file.read_text(encoding="utf-8")

                    # 3) Conflicting edit with title rename -> restores previous file & deletes renamed file.
                    resp_rename_conflict = await client.post(
                        "/dashboard/admin/learned-rules/templates/edit",
                        headers=headers_post,
                        content=urlencode(
                            {
                                "target_key": "preset:preset_book_renew",
                                "title": "续借新标题",
                                "applicability": "普通图书续借说明",
                                "aliases": "图书续借\n开馆时间",
                                "body": "改名且冲突的内容不应残留。",
                            }
                        ),
                    )
                    self.assertEqual(resp_rename_conflict.status_code, 303)
                    self.assertIn("result=conflict", resp_rename_conflict.headers["location"])
                    self.assertFalse((dynamic_dir / "1. 续借新标题.md").exists())
                    self.assertTrue(orig_file.is_file())
                    self.assertEqual(orig_file.read_text(encoding="utf-8"), orig_content)
                    reloaded_after = PresetCatalog.from_corpus_dirs(corpus_dir, dynamic_dir)
                    renew = reloaded_after.get_by_id("preset_book_renew")
                    self.assertIsNotNone(renew)
                    self.assertEqual(renew.body, "初版动态续借说明。")

            try:
                asyncio.run(scenario())
            finally:
                store.close()

    def test_oserror_redirects_to_write_error_and_rolls_back(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            app, store, responder, headers_get, headers_post = self._make_two_preset_app(Path(td))
            corpus_dir = responder.corpus_dir
            dynamic_dir = responder.dynamic_presets_dir
            assert corpus_dir is not None and dynamic_dir is not None

            async def scenario() -> None:
                transport = httpx.ASGITransport(app=app)
                async with httpx.AsyncClient(
                    transport=transport,
                    base_url="https://dashboard.example.test",
                    follow_redirects=False,
                ) as client:
                    # 1) OSError in write_dynamic_preset -> 303 result=write-error (never 500) + readable notice.
                    with mock.patch.object(
                        dashboard_module, "write_dynamic_preset", side_effect=OSError("disk full")
                    ):
                        resp_write_err = await client.post(
                            "/dashboard/admin/learned-rules/templates/edit",
                            headers=headers_post,
                            content=urlencode(
                                {
                                    "target_key": "preset:preset_book_renew",
                                    "title": "图书续借",
                                    "aliases": "图书续借",
                                    "body": "写入失败测试正文。",
                                }
                            ),
                        )
                    self.assertEqual(resp_write_err.status_code, 303)
                    self.assertIn("result=write-error", resp_write_err.headers["location"])
                    notice_page = await client.get(resp_write_err.headers["location"], headers=headers_get)
                    self.assertEqual(notice_page.status_code, 200)
                    self.assertIn("保存模板失败", notice_page.text)

                    # 2) OSError during reload_presets after write -> rolls back newly written file.
                    with mock.patch.object(
                        responder, "reload_presets", side_effect=OSError("io failure")
                    ):
                        resp_reload_err = await client.post(
                            "/dashboard/admin/learned-rules/templates/edit",
                            headers=headers_post,
                            content=urlencode(
                                {
                                    "target_key": "preset:preset_book_renew",
                                    "title": "图书续借",
                                    "aliases": "图书续借",
                                    "body": "重载失败后应回滚。",
                                }
                            ),
                        )
                    self.assertEqual(resp_reload_err.status_code, 303)
                    self.assertIn("result=write-error", resp_reload_err.headers["location"])
                    self.assertEqual(list(dynamic_dir.glob("1.*.md")) if dynamic_dir.is_dir() else [], [])
                    reloaded = PresetCatalog.from_corpus_dirs(corpus_dir, dynamic_dir)
                    self.assertEqual(
                        reloaded.get_by_id("preset_book_renew").body,
                        "可在微信公众号菜单自助续借一次。",
                    )

            try:
                asyncio.run(scenario())
            finally:
                store.close()

    def test_preset_template_edit_serializes_with_preset_publish_lock(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            app, store, _, headers_get, headers_post = self._make_two_preset_app(Path(td))
            learned_entered = threading.Event()
            release_learned = threading.Event()
            rag_edit_entered = threading.Event()
            real_write = dashboard_module.write_dynamic_preset
            real_rag_save = dashboard_module.save_edited_preset_markdown

            def blocking_write(*args, **kwargs):
                learned_entered.set()
                release_learned.wait(timeout=3.0)
                return real_write(*args, **kwargs)

            def tracked_rag_save(*args, **kwargs):
                rag_edit_entered.set()
                return real_rag_save(*args, **kwargs)

            async def scenario() -> None:
                transport = httpx.ASGITransport(app=app)
                async with httpx.AsyncClient(
                    transport=transport,
                    base_url="https://dashboard.example.test",
                    follow_redirects=False,
                ) as client:
                    with (
                        mock.patch.object(dashboard_module, "write_dynamic_preset", side_effect=blocking_write),
                        mock.patch.object(dashboard_module, "save_edited_preset_markdown", side_effect=tracked_rag_save),
                    ):
                        editor = await client.get(
                            "/dashboard/admin/rag/presets/edit",
                            params={"preset_id": "preset_opening_hours"},
                            headers=headers_get,
                        )
                        task1 = asyncio.create_task(
                            client.post(
                                "/dashboard/admin/learned-rules/templates/edit",
                                headers=headers_post,
                                content=urlencode(
                                    {
                                        "target_key": "preset:preset_book_renew",
                                        "title": "图书续借",
                                        "aliases": "图书续借",
                                        "body": "并发编辑测试续借正文。",
                                    }
                                ),
                            )
                        )
                        try:
                            for _ in range(200):
                                if learned_entered.is_set():
                                    break
                                await asyncio.sleep(0.01)
                            self.assertTrue(learned_entered.is_set())

                            task2 = asyncio.create_task(
                                client.post(
                                    "/dashboard/admin/rag/presets/edit",
                                    headers=headers_post,
                                    content=urlencode(
                                        {
                                            "preset_id": "preset_opening_hours",
                                            "tab": "presets",
                                            "action": "save",
                                            "revision": _editor_revision(editor.text),
                                            "markdown_content": (
                                                '---\n'
                                                'id: "preset_opening_hours"\n'
                                                'title: "开馆时间"\n'
                                                'aliases:\n'
                                                '  - "开馆时间"\n'
                                                'applicability: "常规开馆时间"\n'
                                                '---\n'
                                                '每天 8:00-22:30 开放。\n'
                                            ),
                                        }
                                    ),
                                )
                            )
                            await asyncio.sleep(0.08)
                            self.assertFalse(
                                rag_edit_entered.is_set(),
                                "admin_rag_edit_preset_submit entered critical section while learned preset edit held write",
                            )
                        finally:
                            release_learned.set()
                        resp1, resp2 = await asyncio.gather(task1, task2)

                    self.assertEqual(resp1.status_code, 303)
                    self.assertIn("result=tpl-saved", resp1.headers["location"])
                    self.assertEqual(resp2.status_code, 303)
                    self.assertIn("result=preset-saved", resp2.headers["location"])
                    self.assertTrue(rag_edit_entered.is_set())

            try:
                asyncio.run(scenario())
            finally:
                release_learned.set()
                store.close()

    def test_preset_inline_edit_blocks_pii_and_one_off_phrases(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            app, store, responder, headers_get, headers_post = self._make_two_preset_app(Path(td))
            dynamic_dir = responder.dynamic_presets_dir
            assert dynamic_dir is not None

            async def scenario() -> None:
                transport = httpx.ASGITransport(app=app)
                async with httpx.AsyncClient(
                    transport=transport,
                    base_url="https://dashboard.example.test",
                    follow_redirects=False,
                ) as client:
                    for label, bad_body in (
                        ("mobile", "请联系老师 13812345678 处理。"),
                        ("email", "请发邮件至 student@example.com 咨询。"),
                        ("long_digits", "请核对学号 2024123456 信息。"),
                        ("one_off", "已为您办理续借手续。"),
                    ):
                        resp = await client.post(
                            "/dashboard/admin/learned-rules/templates/edit",
                            headers=headers_post,
                            content=urlencode(
                                {
                                    "target_key": "preset:preset_book_renew",
                                    "title": "图书续借",
                                    "applicability": "普通图书续借说明",
                                    "aliases": "图书续借",
                                    "body": bad_body,
                                }
                            ),
                        )
                        self.assertEqual(resp.status_code, 303, f"expected 303 for {label}")
                        self.assertIn("result=tpl-guardrail", resp.headers["location"], f"missing notice for {label}")
                        notice_page = await client.get(resp.headers["location"], headers=headers_get)
                        self.assertEqual(notice_page.status_code, 200)
                        self.assertIn("个人隐私信息", notice_page.text)
                    self.assertEqual(list(dynamic_dir.glob("1.*.md")) if dynamic_dir.is_dir() else [], [])

            try:
                asyncio.run(scenario())
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
