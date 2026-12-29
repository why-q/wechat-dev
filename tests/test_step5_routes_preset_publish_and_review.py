from __future__ import annotations

import asyncio
import threading
import unittest
from urllib.parse import urlencode
from fastapi import FastAPI
from support_backend import PresetCatalog
from support_backend.dashboard import create_dashboard_router
from support_backend.filters import FilterDecision

if __package__:
    from tests._step5_routes_fixtures import (
        _CookieASGIClient,
        _Step5EndToEndRouteTestsSupport,
        _editor_revision,
        _extract_cookie,
    )
else:
    from _step5_routes_fixtures import (
        _CookieASGIClient,
        _Step5EndToEndRouteTestsSupport,
        _editor_revision,
        _extract_cookie,
    )

class Step5EndToEndRouteTestsPresetPublishAndReview(_Step5EndToEndRouteTestsSupport):
    def test_preset_publish_write_error_and_concurrent_lock_safety(self):
        from unittest import mock
        from support_backend import dashboard as dashboard_module

        admin_cookie = self._login("admin", "admin-secret-password")
        draft = self.store.create_preset_draft(
            source_question="写入失败测试问题",
            staff_reply="静音舱可通过预约系统提前一天预约，每次两小时。",
            mode="create",
            preset_id="preset_write_err",
            title="写入失败测试模板",
            aliases=("写入失败触发词",),
            applicability="适用于写入失败测试场景。",
            body="静音舱可通过预约系统提前一天预约，每次两小时。",
            created_by="admin",
        )
        did = int(draft["draft_id"])

        # 1) OSError in write_dynamic_preset redirects to result=write-error instead of HTTP 500
        with mock.patch.object(
            dashboard_module, "write_dynamic_preset", side_effect=OSError("disk full")
        ):
            r_err = self.client.request(
                "POST",
                f"/dashboard/presets/drafts/{did}/save",
                body=urlencode(
                    {
                        "intent": "publish",
                        "mode": "create",
                        "preset_id": "preset_write_err",
                        "title": "写入失败测试模板",
                        "aliases": "写入失败触发词",
                        "applicability": "适用于写入失败测试场景。",
                        "body": "静音舱可通过预约系统提前一天预约，每次两小时。",
                    }
                ).encode(),
                headers={**self.same_origin, "cookie": admin_cookie},
            )
        self.assertEqual(r_err.status_code, 303)
        self.assertIn("result=write-error", r_err.headers["location"])
        self.assertEqual(self.store.get_preset_draft(did)["status"], "draft")

        err_page = self.client.request(
            "GET",
            "/dashboard/presets?tab=draft&result=write-error",
            headers={"cookie": admin_cookie},
        )
        self.assertEqual(err_page.status_code, 200)
        self.assertIn("保存模板失败", err_page.text)

        # 2) Concurrent publish + reject while slow LLM audit runs OUTSIDE preset_publish_lock:
        # reject completes during audit without deadlocking, and publish aborts with conflict!
        import threading

        d2 = self.store.create_preset_draft(
            source_question="并发锁测试问题",
            staff_reply="静音舱可通过预约系统提前一天预约，每次两小时。",
            mode="create",
            preset_id="preset_lock_race",
            title="并发锁测试模板",
            aliases=("并发锁触发词",),
            applicability="适用于并发锁测试场景。",
            body="静音舱可通过预约系统提前一天预约，每次两小时。",
            created_by="admin",
        )
        d2_id = int(d2["draft_id"])
        audit_entered = threading.Event()
        allow_audit_finish = threading.Event()

        def slow_auditor(sys_p: str, user_p: str) -> dict[str, object]:
            audit_entered.set()
            allow_audit_finish.wait(timeout=3.0)
            return {
                "passed": True,
                "reasons": [],
                "suggestion": "",
                "suggested_mode": "",
                "suggested_target_id": "",
            }

        lock_app = FastAPI()
        lock_app.include_router(
            create_dashboard_router(
                admin_password="admin-secret-password",
                public_origin="https://dashboard.example",
                preset_auditor_llm_fn=slow_auditor,
            )
        )
        lock_app.state.support_pipeline = self.pipeline
        lock_app.state.support_responder = self.responder

        async def _send_async(path: str, form_body: bytes) -> tuple[int, dict[str, str]]:
            raw_headers = [
                (b"host", b"dashboard.example"),
                *[(k.lower().encode("ascii"), v.encode("utf-8")) for k, v in {**self.same_origin, "cookie": admin_cookie}.items()],
            ]
            scope = {
                "type": "http",
                "asgi": {"version": "3.0", "spec_version": "2.3"},
                "http_version": "1.1",
                "method": "POST",
                "scheme": "https",
                "path": path,
                "raw_path": path.encode("ascii"),
                "query_string": b"",
                "root_path": "",
                "headers": raw_headers,
                "client": ("127.0.0.1", 12345),
                "server": ("dashboard.example", 443),
                "state": {},
            }
            sent_req = False
            resp_start: dict[str, object] = {}

            async def receive():
                nonlocal sent_req
                if not sent_req:
                    sent_req = True
                    return {"type": "http.request", "body": form_body, "more_body": False}
                return {"type": "http.disconnect"}

            async def send(msg):
                if msg["type"] == "http.response.start":
                    resp_start.update(msg)

            await lock_app(scope, receive, send)
            hdrs = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in resp_start.get("headers", [])}
            return int(resp_start["status"]), hdrs

        async def _run_concurrent_race() -> tuple[tuple[int, dict[str, str]], tuple[int, dict[str, str]]]:
            pub_body = urlencode(
                {
                    "intent": "publish",
                    "mode": "create",
                    "preset_id": "preset_lock_race",
                    "title": "并发锁测试模板",
                    "aliases": "并发锁触发词",
                    "applicability": "适用于并发锁测试场景。",
                    "body": "静音舱可通过预约系统提前一天预约，每次两小时。",
                }
            ).encode()
            rej_body = urlencode({"intent": "reject"}).encode()
            pub_task = asyncio.create_task(_send_async(f"/dashboard/presets/drafts/{d2_id}/save", pub_body))
            await asyncio.to_thread(audit_entered.wait, 3.0)
            self.now[0] += 5
            rej_res = await _send_async(f"/dashboard/presets/drafts/{d2_id}/save", rej_body)
            allow_audit_finish.set()
            pub_res = await pub_task
            return pub_res, rej_res

        pub_res, rej_res = asyncio.run(_run_concurrent_race())
        self.assertEqual(rej_res[0], 303)
        self.assertIn("result=rejected", rej_res[1]["location"])
        self.assertEqual(pub_res[0], 303)
        self.assertIn("result=conflict", pub_res[1]["location"])
        self.assertEqual(self.store.get_preset_draft(d2_id)["status"], "rejected")
        self.assertFalse((self.dynamic_presets / "1. 并发锁测试模板.md").exists())

    def test_presets_review_page_with_over_100_published_drafts_still_shows_pending_drafts(self):
        # Seed 2 older pending drafts first, then 105 newer published + 5 rejected drafts
        # so global LIMIT 100 across all statuses would have hidden both pending drafts!
        pending_ids: list[int] = []
        for idx in range(2):
            d = self.store.create_preset_draft(
                source_question=f"待审问题 #{idx}",
                staff_reply=f"标准答复 #{idx}",
                mode="create",
                preset_id=f"preset_pending_{idx}",
                title=f"待审核草稿-{idx}",
                aliases=(f"待审别名{idx}",),
                applicability="通用规则",
                body=f"这是待审核草稿正文 {idx}。",
                created_by="admin",
                now_epoch=self.now[0] + idx,
            )
            pending_ids.append(int(d["draft_id"]))

        for idx in range(105):
            d = self.store.create_preset_draft(
                source_question=f"已发布问题 #{idx}",
                staff_reply=f"已发布答复 #{idx}",
                mode="create",
                preset_id=f"preset_pub_{idx}",
                title=f"已发布模板-{idx}",
                aliases=(f"已发布别名{idx}",),
                applicability="通用规则",
                body=f"已发布正文 {idx}。",
                created_by="admin",
                now_epoch=self.now[0] + 100 + idx,
            )
            self.store.mark_preset_draft_published(
                int(d["draft_id"]),
                reviewed_by="admin",
                now_epoch=self.now[0] + 100 + idx,
            )

        for idx in range(5):
            d = self.store.create_preset_draft(
                source_question=f"驳回问题 #{idx}",
                staff_reply=f"驳回答复 #{idx}",
                mode="create",
                preset_id=f"preset_rej_{idx}",
                title=f"已驳回模板-{idx}",
                aliases=(f"已驳回别名{idx}",),
                applicability="个案",
                body=f"已驳回正文 {idx}。",
                created_by="admin",
                now_epoch=self.now[0] + 300 + idx,
            )
            self.store.reject_preset_draft(
                int(d["draft_id"]),
                reviewed_by="admin",
                now_epoch=self.now[0] + 300 + idx,
            )

        admin_cookie = self._login("admin", "admin-secret-password")
        draft_page = self.client.request(
            "GET",
            "/dashboard/presets?tab=draft",
            headers={"cookie": admin_cookie},
        )
        self.assertEqual(draft_page.status_code, 200)
        self.assertIn("待审核草稿-0", draft_page.text)
        self.assertIn("待审核草稿-1", draft_page.text)
        self.assertIn('待审核草稿 <span class="view-tab-count">2</span>', draft_page.text)
        self.assertIn('已发布 <span class="view-tab-count">105</span>', draft_page.text)
        self.assertIn('已驳回 <span class="view-tab-count">5</span>', draft_page.text)

        active_page = self.client.request(
            "GET",
            "/dashboard/presets?tab=active",
            headers={"cookie": admin_cookie},
        )
        self.assertEqual(active_page.status_code, 200)
        self.assertIn('待审核草稿 <span class="view-tab-count">2</span>', active_page.text)
        self.assertIn('已发布 <span class="view-tab-count">105</span>', active_page.text)

    def test_reply_auto_scan_gated_by_perm_draft_preset(self):
        ev = self.store.ingest_event(
            {
                "to_user": "gh_lib",
                "from_user": "o_reader_no_draft_1",
                "msg_type": "text",
                "msg_id": "m_nodraft_1",
                "content": "自习室怎么预约？",
            },
            FilterDecision(category="question", reason="q", normalized_text="自习室怎么预约"),
        )
        case = self.store.create_staff_case(
            account_id="gh_lib",
            reader_id="o_reader_no_draft_1",
            summary="自习室预约咨询",
            latest_message="自习室怎么预约？",
            source_event_seq=ev.seq,
        )
        self.store.create_dashboard_user(
            username="reply_only_staff",
            department="circulation",
            password="reply-only-password",
            display_name="仅回复馆员",
            role="librarian",
            permissions=("view_workbench", "reply_reader"),
        )
        staff_cookie = self._login("reply_only_staff", "reply-only-password")

        # Workbench hides auto-scan hint in both case reply and inbox reply forms
        wb = self.client.request("GET", "/dashboard/librarian", headers={"cookie": staff_cookie})
        self.assertEqual(wb.status_code, 200)
        self.assertNotIn("后台自动扫描是否可沉淀为 1. 标准模板", wb.text)

        # Case reply & inbox reply without PERM_DRAFT_PRESET MUST NOT create preset drafts
        r_case = self.client.request(
            "POST",
            f"/dashboard/librarian/cases/{case.case_id}/reply",
            body=urlencode({"reply_text": "自习室可通过公众号预约系统提前预约。", "reader_event_snapshot": ev.seq}).encode(),
            headers={**self.same_origin, "cookie": staff_cookie},
        )
        self.assertEqual(r_case.status_code, 303)
        self.assertIn("result=replied", r_case.headers["location"])

        r_inbox = self.client.request(
            "POST",
            f"/dashboard/librarian/inbox/{ev.seq}/reply",
            body=urlencode({"reply_text": "补充说明：每日 7:00 开放当日预约。"}).encode(),
            headers={**self.same_origin, "cookie": staff_cookie},
        )
        self.assertEqual(r_inbox.status_code, 303)
        self.assertIn("result=replied", r_inbox.headers["location"])
        self.assertEqual(self.store.list_preset_drafts(limit=50), [])

    def test_concurrent_cross_draft_publish_and_direct_edit_collision_never_corrupts_catalog(self):
        import threading
        from unittest import mock

        admin_cookie = self._login("admin", "admin-secret-password")

        d_a = self.store.create_preset_draft(
            source_question="静音舱预约A",
            staff_reply="静音舱可通过图书馆预约系统提前 1 天预约，每次 2 小时。",
            mode="create",
            preset_id="preset_pod_a",
            title="静音舱预约甲",
            aliases=("静音舱预约",),
            applicability="适用于读者咨询图书馆静音舱预约规则与时长。",
            body="静音舱可通过图书馆预约系统提前 1 天预约，每次 2 小时。",
            created_by="admin",
        )
        d_b = self.store.create_preset_draft(
            source_question="静音舱预约B",
            staff_reply="静音舱需提前在公众号预约，凭校园卡扫码入座。",
            mode="create",
            preset_id="preset_pod_b",
            title="静音舱预约乙",
            aliases=("静音舱预约",),
            applicability="适用于读者咨询图书馆静音舱预约方式与扫码规则。",
            body="静音舱需提前在公众号预约，凭校园卡扫码入座。",
            created_by="admin",
        )
        da_id, db_id = int(d_a["draft_id"]), int(d_b["draft_id"])

        barrier = threading.Barrier(2, timeout=3.0)

        def synced_auditor(sys_p: str, user_p: str) -> dict[str, object]:
            barrier.wait()
            return {"passed": True, "reasons": [], "suggestion": "", "suggested_mode": "", "suggested_target_id": ""}

        race_app = FastAPI()
        race_app.include_router(
            create_dashboard_router(
                admin_password="admin-secret-password",
                public_origin="https://dashboard.example",
                preset_auditor_llm_fn=synced_auditor,
            )
        )
        race_app.state.support_pipeline = self.pipeline
        race_app.state.support_responder = self.responder

        async def _post_async(app_obj: FastAPI, path: str, form_body: bytes) -> tuple[int, dict[str, str], str]:
            raw_headers = [
                (b"host", b"dashboard.example"),
                *[
                    (k.lower().encode("ascii"), v.encode("utf-8"))
                    for k, v in {**self.same_origin, "cookie": admin_cookie}.items()
                ],
            ]
            scope = {
                "type": "http",
                "asgi": {"version": "3.0", "spec_version": "2.3"},
                "http_version": "1.1",
                "method": "POST",
                "scheme": "https",
                "path": path,
                "raw_path": path.encode("ascii"),
                "query_string": b"",
                "root_path": "",
                "headers": raw_headers,
                "client": ("127.0.0.1", 12345),
                "server": ("dashboard.example", 443),
                "state": {},
            }
            sent_req = False
            resp_start: dict[str, object] = {}
            chunks: list[bytes] = []

            async def receive():
                nonlocal sent_req
                if not sent_req:
                    sent_req = True
                    return {"type": "http.request", "body": form_body, "more_body": False}
                return {"type": "http.disconnect"}

            async def send(msg):
                if msg["type"] == "http.response.start":
                    resp_start.update(msg)
                elif msg["type"] == "http.response.body":
                    chunks.append(msg.get("body", b""))

            await app_obj(scope, receive, send)
            hdrs = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in resp_start.get("headers", [])}
            return int(resp_start["status"]), hdrs, b"".join(chunks).decode("utf-8", errors="replace")

        async def _run_cross_draft_race():
            body_a = urlencode(
                {
                    "intent": "publish",
                    "mode": "create",
                    "preset_id": "preset_pod_a",
                    "title": "静音舱预约甲",
                    "aliases": "静音舱预约",
                    "applicability": "适用于读者咨询图书馆静音舱预约规则与时长。",
                    "body": "静音舱可通过图书馆预约系统提前 1 天预约，每次 2 小时。",
                }
            ).encode()
            body_b = urlencode(
                {
                    "intent": "publish",
                    "mode": "create",
                    "preset_id": "preset_pod_b",
                    "title": "静音舱预约乙",
                    "aliases": "静音舱预约",
                    "applicability": "适用于读者咨询图书馆静音舱预约方式与扫码规则。",
                    "body": "静音舱需提前在公众号预约，凭校园卡扫码入座。",
                }
            ).encode()
            return await asyncio.gather(
                _post_async(race_app, f"/dashboard/presets/drafts/{da_id}/save", body_a),
                _post_async(race_app, f"/dashboard/presets/drafts/{db_id}/save", body_b),
            )

        res_a, res_b = asyncio.run(_run_cross_draft_race())
        self.assertEqual(res_a[0], 303)
        self.assertEqual(res_b[0], 303)
        locs = sorted([res_a[1]["location"], res_b[1]["location"]])
        self.assertTrue(any("result=published" in loc for loc in locs), locs)
        self.assertTrue(any("result=ai-rejected" in loc for loc in locs), locs)

        # Catalog on disk and responder hot-reload must remain completely loadable!
        reloaded = PresetCatalog.from_corpus_dirs(self.static_corpus, self.dynamic_presets)
        self.assertEqual(self.responder.reload_presets(), len(reloaded.presets))
        self.assertIsNotNone(reloaded.match_exact("静音舱预约"))
        statuses = sorted([self.store.get_preset_draft(da_id)["status"], self.store.get_preset_draft(db_id)["status"]])
        self.assertEqual(statuses, ["draft", "published"])
        rejected_draft = (
            self.store.get_preset_draft(da_id)
            if self.store.get_preset_draft(da_id)["status"] == "draft"
            else self.store.get_preset_draft(db_id)
        )
        self.assertEqual(rejected_draft["ai_review_status"], "rejected")
        self.assertTrue(any("冲突" in r for r in rejected_draft["ai_review_reasons"]))

        # 2) Concurrent publish vs direct admin preset edit adding the same alias
        editor_url = "/dashboard/admin/rag/presets/edit?preset_id=preset_hours&tab=presets"
        initial_editor = self.client.request("GET", editor_url, headers={"cookie": admin_cookie})
        d_c = self.store.create_preset_draft(
            source_question="朗读亭预约",
            staff_reply="朗读亭在一楼大厅，刷校园卡免费使用，每次 30 分钟。",
            mode="create",
            preset_id="preset_reading_booth",
            title="朗读亭使用说明",
            aliases=("朗读亭预约",),
            applicability="适用于读者咨询图书馆朗读亭位置与预约使用方式。",
            body="朗读亭在一楼大厅，刷校园卡免费使用，每次 30 分钟。",
            created_by="admin",
        )
        dc_id = int(d_c["draft_id"])
        entered = threading.Event()
        release = threading.Event()

        def gated_auditor(sys_p: str, user_p: str) -> dict[str, object]:
            entered.set()
            release.wait(timeout=3.0)
            return {"passed": True, "reasons": [], "suggestion": "", "suggested_mode": "", "suggested_target_id": ""}

        race_app2 = FastAPI()
        race_app2.include_router(
            create_dashboard_router(
                admin_password="admin-secret-password",
                public_origin="https://dashboard.example",
                preset_auditor_llm_fn=gated_auditor,
            )
        )
        race_app2.state.support_pipeline = self.pipeline
        race_app2.state.support_responder = self.responder

        async def _run_publish_vs_edit_race():
            pub_body = urlencode(
                {
                    "intent": "publish",
                    "mode": "create",
                    "preset_id": "preset_reading_booth",
                    "title": "朗读亭使用说明",
                    "aliases": "朗读亭预约",
                    "applicability": "适用于读者咨询图书馆朗读亭位置与预约使用方式。",
                    "body": "朗读亭在一楼大厅，刷校园卡免费使用，每次 30 分钟。",
                }
            ).encode()
            edit_md = (
                '---\n'
                'id: "preset_hours"\n'
                'title: "开馆时间"\n'
                'aliases:\n'
                '  - "开馆时间"\n'
                '  - "朗读亭预约"\n'
                'applicability: "查询开馆时间。"\n'
                '---\n'
                '每日 08:00-22:30 开放。\n'
            )
            edit_body = urlencode(
                {
                    "preset_id": "preset_hours",
                    "tab": "presets",
                    "action": "save",
                    "revision": _editor_revision(initial_editor.text),
                    "markdown_content": edit_md,
                }
            ).encode()
            pub_task = asyncio.create_task(
                _post_async(race_app2, f"/dashboard/presets/drafts/{dc_id}/save", pub_body)
            )
            await asyncio.to_thread(entered.wait, 3.0)
            edit_res = await _post_async(race_app2, "/dashboard/admin/rag/presets/edit", edit_body)
            release.set()
            pub_res = await pub_task
            return edit_res, pub_res

        edit_res, pub_res = asyncio.run(_run_publish_vs_edit_race())
        self.assertEqual(edit_res[0], 303)
        self.assertIn("result=preset-saved", edit_res[1]["location"])
        self.assertEqual(pub_res[0], 303)
        self.assertIn("result=ai-rejected", pub_res[1]["location"])
        self.assertEqual(self.store.get_preset_draft(dc_id)["status"], "draft")
        self.assertFalse((self.dynamic_presets / "1. 朗读亭使用说明.md").exists())
        reloaded2 = PresetCatalog.from_corpus_dirs(self.static_corpus, self.dynamic_presets)
        self.assertEqual(reloaded2.match_exact("朗读亭预约").preset_id, "preset_hours")

        # 3) Rollback when responder.reload_presets() raises ValueError on both publish and direct edit
        d_rb = self.store.create_preset_draft(
            source_question="回滚测试",
            staff_reply="图书馆提供免费饮水机，分布在各楼层洗手间旁。",
            mode="create",
            preset_id="preset_rollback_test",
            title="饮水机位置",
            aliases=("饮水机在哪里",),
            applicability="适用于读者咨询图书馆饮水机分布位置。",
            body="图书馆提供免费饮水机，分布在各楼层洗手间旁。",
            created_by="admin",
        )
        drb_id = int(d_rb["draft_id"])
        before_hours_md = (self.dynamic_presets / "1. 开馆时间.md").read_text(encoding="utf-8")
        updated_editor = self.client.request("GET", editor_url, headers={"cookie": admin_cookie})

        with mock.patch.object(self.responder, "reload_presets", side_effect=ValueError("simulated collision")):
            rb_pub = self.client.request(
                "POST",
                f"/dashboard/presets/drafts/{drb_id}/save",
                body=urlencode(
                    {
                        "intent": "publish",
                        "mode": "create",
                        "preset_id": "preset_rollback_test",
                        "title": "饮水机位置",
                        "aliases": "饮水机在哪里",
                        "applicability": "适用于读者咨询图书馆饮水机分布位置。",
                        "body": "图书馆提供免费饮水机，分布在各楼层洗手间旁。",
                    }
                ).encode(),
                headers={**self.same_origin, "cookie": admin_cookie},
            )
            rb_edit = self.client.request(
                "POST",
                "/dashboard/admin/rag/presets/edit",
                body=urlencode(
                    {
                        "preset_id": "preset_hours",
                        "tab": "presets",
                        "action": "save",
                        "revision": _editor_revision(updated_editor.text),
                        "markdown_content": (
                            '---\n'
                            'id: "preset_hours"\n'
                            'title: "开馆时间"\n'
                            'aliases:\n'
                            '  - "开馆时间"\n'
                            'applicability: "查询开馆时间。"\n'
                            '---\n'
                            '临时修改内容不应残留。\n'
                        ),
                    }
                ).encode(),
                headers={**self.same_origin, "cookie": admin_cookie},
            )
        self.assertEqual(rb_pub.status_code, 303)
        self.assertIn("result=conflict", rb_pub.headers["location"])
        self.assertFalse((self.dynamic_presets / "1. 饮水机位置.md").exists())
        self.assertEqual(self.store.get_preset_draft(drb_id)["status"], "draft")
        self.assertEqual(rb_edit.status_code, 422)
        self.assertIn("已自动回滚", rb_edit.text)
        self.assertEqual((self.dynamic_presets / "1. 开馆时间.md").read_text(encoding="utf-8"), before_hours_md)
        PresetCatalog.from_corpus_dirs(self.static_corpus, self.dynamic_presets)

    def test_disabled_models_json_preset_workflow_slot_blocks_env_fallback(self):
        import os
        from unittest import mock
        from support_backend.llm_client import UnifiedModelRouter
        from support_backend.model_config import SLOT_PRESET_WORKFLOW, ModelRegistry

        reg = ModelRegistry(self.root / "disabled_preset_models.json", env={})
        reg.upsert_provider(
            provider_id="p_chat",
            name="Chat",
            protocol="openai_chat",
            base_url="https://mock.example.com/v1",
            api_key="sk-mock-key-disabled",
            enabled=False,
        )
        reg.upsert_model(
            {
                "id": "m_preset",
                "name": "Preset Model",
                "provider_id": "p_chat",
                "model_name": "mock-preset-llm",
                "capabilities": ["chat"],
                "enabled": True,
            }
        )
        reg.update_slots({SLOT_PRESET_WORKFLOW: {"primary": "m_preset", "fallbacks": []}})
        mr = UnifiedModelRouter(reg)

        app_disabled = FastAPI()
        app_disabled.include_router(
            create_dashboard_router(
                admin_password="admin-secret-password",
                public_origin="https://dashboard.example",
            )
        )
        app_disabled.state.support_pipeline = self.pipeline
        app_disabled.state.support_responder = self.responder
        app_disabled.state.model_router = mr
        client_disabled = _CookieASGIClient(app_disabled)

        login_resp = client_disabled.request(
            "POST",
            "/dashboard/login",
            body=urlencode({"username": "admin", "password": "admin-secret-password"}).encode(),
            headers=self.same_origin,
        )
        cookie = _extract_cookie(login_resp.set_cookies, "library_dashboard_session")

        case = self.store.create_staff_case(
            account_id="gh_lib",
            reader_id="o_reader_disabled_1",
            summary="存包柜咨询",
            latest_message="存包柜怎么用？",
        )
        self.store.append_staff_case_reply(case.case_id, "一楼存包柜可刷校园卡当日免费寄存。")
        self.store.record_outbound_reply(
            account_id="gh_lib", reader_id="o_reader_disabled_1", trigger_kind="staff_case_reply",
            trigger_ref_id=case.case_id, content="一楼存包柜可刷校园卡当日免费寄存。", status="sent", delivery_mode="live",
        )

        draft = self.store.create_preset_draft(
            source_question="存包柜怎么用？",
            staff_reply="一楼存包柜可刷校园卡当日免费寄存。",
            mode="create",
            preset_id="preset_locker_disabled_test",
            title="存包柜使用指南",
            aliases=("存包柜怎么用",),
            applicability="适用于读者咨询一楼存包柜日常免费寄存规则。",
            body="一楼存包柜可刷校园卡当日免费寄存，闭馆前请及时取走物品。",
            created_by="admin",
        )
        did = int(draft["draft_id"])

        legacy_env = {
            "RAG_LLM_API_BASE": "https://legacy-env.example.com/v1",
            "RAG_LLM_API_KEY": "sk-legacy-env-secret",
            "RAG_LLM_MODEL": "legacy-model",
        }
        with (
            mock.patch.dict(os.environ, legacy_env, clear=False),
            mock.patch(
                "support_backend.preset_workflow.OpenAICompatiblePresetLLM",
                side_effect=AssertionError("Must not fall back to .env OpenAICompatiblePresetLLM"),
            ),
        ):
            r_draft = client_disabled.request(
                "POST",
                f"/dashboard/librarian/cases/{case.case_id}/draft-preset",
                body=b"",
                headers={**self.same_origin, "cookie": cookie},
            )
            self.assertEqual(r_draft.status_code, 303)
            self.assertIn("result=draft-created", r_draft.headers["location"])

            r_pub = client_disabled.request(
                "POST",
                f"/dashboard/presets/drafts/{did}/save",
                body=urlencode(
                    {
                        "intent": "publish",
                        "mode": "create",
                        "preset_id": "preset_locker_disabled_test",
                        "title": "存包柜使用指南",
                        "aliases": "存包柜怎么用",
                        "applicability": "适用于读者咨询一楼存包柜日常免费寄存规则。",
                        "body": "一楼存包柜可刷校园卡当日免费寄存，闭馆前请及时取走物品。",
                    }
                ).encode(),
                headers={**self.same_origin, "cookie": cookie},
            )
            self.assertEqual(r_pub.status_code, 303)
            self.assertIn("result=ai-rejected", r_pub.headers["location"])
            self.assertEqual(self.store.get_preset_draft(did)["status"], "draft")

if __name__ == "__main__":
    unittest.main()
