from __future__ import annotations

import json
import re
import unittest
from urllib.parse import urlencode
from fastapi import FastAPI
from support_backend.dashboard import create_dashboard_router
from support_backend.filters import FilterDecision

if __package__:
    from tests._step5_routes_fixtures import (
        _CookieASGIClient,
        _Step5EndToEndRouteTestsSupport,
        _extract_cookie,
    )
else:
    from _step5_routes_fixtures import (
        _CookieASGIClient,
        _Step5EndToEndRouteTestsSupport,
        _extract_cookie,
    )

class Step5EndToEndRouteTestsPresetDraftEditing(_Step5EndToEndRouteTestsSupport):
    def test_reply_trigger_kind_draft_from_case_and_model_router_preset_wiring(self):
        import json as _json
        from support_backend.llm_client import UnifiedModelRouter
        from support_backend.model_config import SLOT_PRESET_WORKFLOW, ModelRegistry

        ev = self.store.ingest_event(
            {
                "to_user": "gh_lib",
                "from_user": "o_reader_tk_1",
                "msg_type": "text",
                "msg_id": "m_tk_1",
                "content": "自习室通宵区怎么进？",
            },
            FilterDecision(category="question", reason="q", normalized_text="自习室通宵区怎么进"),
        )
        case = self.store.create_staff_case(
            account_id="gh_lib",
            reader_id="o_reader_tk_1",
            summary="通宵自习室入口",
            latest_message="自习室通宵区怎么进？",
            source_event_seq=ev.seq,
        )

        # Build a separate router WITHOUT explicit preset_generator_llm_fn, wired via app.state.model_router
        reg = ModelRegistry(self.root / "preset_models.json", env={})
        reg.upsert_provider(
            provider_id="p_chat",
            name="Mock Chat",
            protocol="openai_chat",
            base_url="https://mock.example.com/v1",
            api_key="sk-mock-key-1234",
            enabled=True,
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
        router_calls: list[str] = []

        def fake_chat_caller(*args, **kwargs) -> str:
            router_calls.append("called")
            return _json.dumps(
                {
                    "should_create_draft": True,
                    "mode": "create",
                    "target_preset_id": "",
                    "preset_id": "preset_night_study",
                    "title": "通宵自习室入口",
                    "aliases": ["通宵自习室", "通宵区怎么进"],
                    "applicability": "适用于咨询图书馆通宵自习室入口位置与刷卡规则。",
                    "body": "通宵自习室位于一楼东侧，夜间凭校园卡刷卡进入。",
                    "note": "来自 model_router 自动生成",
                },
                ensure_ascii=False,
            )

        mr = UnifiedModelRouter(reg, chat_caller=fake_chat_caller)
        app2 = FastAPI()
        app2.include_router(
            create_dashboard_router(
                admin_password="admin-secret-password",
                public_origin="https://dashboard.example",
            )
        )
        app2.state.support_pipeline = self.pipeline
        app2.state.support_responder = self.responder
        app2.state.model_router = mr
        client2 = _CookieASGIClient(app2)

        login_resp = client2.request(
            "POST",
            "/dashboard/login",
            body=urlencode({"username": "admin", "password": "admin-secret-password"}).encode(),
            headers=self.same_origin,
        )
        cookie2 = _extract_cookie(login_resp.set_cookies, "library_dashboard_session")

        # 1) Case reply records trigger_kind="staff_case_reply" and invokes model_router in background
        case_reply = client2.request(
            "POST",
            f"/dashboard/librarian/cases/{case.case_id}/reply",
            body=urlencode({"reply_text": "通宵自习室从一楼东侧刷校园卡进入。", "reader_event_snapshot": ev.seq}).encode(),
            headers={**self.same_origin, "cookie": cookie2},
        )
        self.assertEqual(case_reply.status_code, 303)
        self.assertIn("result=replied", case_reply.headers["location"])

        # 2) Inbox reply records trigger_kind="staff_dashboard_reply"
        inbox_reply = client2.request(
            "POST",
            f"/dashboard/librarian/inbox/{ev.seq}/reply",
            body=urlencode({"reply_text": "私信补充：请随身携带校园卡。"}).encode(),
            headers={**self.same_origin, "cookie": cookie2},
        )
        self.assertEqual(inbox_reply.status_code, 303)
        self.assertIn("result=replied", inbox_reply.headers["location"])

        rows = self.store._conn.execute(
            "SELECT trigger_kind, trigger_ref_id FROM outbound_replies ORDER BY reply_id ASC"
        ).fetchall()
        self.assertEqual(
            [(r["trigger_kind"], r["trigger_ref_id"]) for r in rows],
            [("staff_case_reply", case.case_id), ("staff_dashboard_reply", ev.seq)],
        )
        self.assertGreaterEqual(len(router_calls), 1)
        self.assertTrue(
            any(d["preset_id"] == "preset_night_study" for d in self.store.list_preset_drafts(status="draft"))
        )

        # 3) Explicit POST /dashboard/librarian/cases/{case_id}/draft-preset works via model_router
        before_count = len(self.store.list_preset_drafts(status="draft"))
        draft_resp = client2.request(
            "POST",
            f"/dashboard/librarian/cases/{case.case_id}/draft-preset",
            body=urlencode({"view": "cases", "show": "all"}).encode(),
            headers={**self.same_origin, "cookie": cookie2},
        )
        self.assertEqual(draft_resp.status_code, 303)
        self.assertIn("result=draft-created", draft_resp.headers["location"])
        self.assertEqual(len(self.store.list_preset_drafts(status="draft")), before_count + 1)

    def test_preset_draft_form_version_prevents_stale_mutations(self):
        admin_cookie = self._login("admin", "admin-secret-password")
        draft = self.store.create_preset_draft(
            source_question="如何预约静音舱？",
            staff_reply="可提前一天在线预约。",
            mode="create",
            preset_id="preset_silent_pod",
            title="初稿标题",
            aliases=("静音舱", "静音舱怎么预约"),
            applicability="适用于读者咨询图书馆静音舱预约规则与使用时长，不适用于设备故障报修。",
            body="静音舱可通过图书馆预约系统提前 1 天预约，每次最长使用 2 小时。",
            created_by="admin",
        )
        draft_id = draft["draft_id"]

        def read_version() -> str:
            page = self.client.request(
                "GET", "/dashboard/presets?tab=draft", headers={"cookie": admin_cookie},
            )
            self.assertEqual(page.status_code, 200)
            match = re.search(r'name="expected_updated_at_epoch" value="([^"]+)"', page.text)
            self.assertIsNotNone(match)
            return match[1]

        def submit(intent: str, version: str, title: str) -> str:
            response = self.client.request(
                "POST",
                f"/dashboard/presets/drafts/{draft_id}/save",
                body=urlencode({
                    "intent": intent,
                    "expected_updated_at_epoch": version,
                    "mode": draft["mode"],
                    "preset_id": draft["preset_id"],
                    "title": title,
                    "aliases": "\n".join(draft["aliases"]),
                    "applicability": draft["applicability"],
                    "body": draft["body"],
                }).encode(),
                headers={**self.same_origin, "cookie": admin_cookie},
            )
            self.assertEqual(response.status_code, 303)
            return response.headers["location"]

        first_version, stale_version = read_version(), read_version()
        self.assertEqual(first_version, stale_version)
        self.assertIn("result=saved", submit("save", first_version, "静音舱预约"))
        saved = self.store.get_preset_draft(draft_id)
        self.assertEqual(saved["title"], "静音舱预约")

        for intent in ("save", "publish", "reject"):
            with self.subTest(intent=intent):
                self.assertIn("result=conflict", submit(intent, stale_version, "陈旧标题"))
                self.assertEqual(self.store.get_preset_draft(draft_id), saved)
                self.assertIsNone(self.responder.preset_catalog.match_exact("静音舱"))

        for version in ("", "invalid", "NaN", "Infinity"):
            with self.subTest(version=version):
                self.assertIn("result=invalid", submit("save", version, "无效版本标题"))
                self.assertEqual(self.store.get_preset_draft(draft_id), saved)

        self.assertIn("result=published", submit("publish", read_version(), saved["title"]))
        self.assertEqual(self.store.get_preset_draft(draft_id)["status"], "published")
        self.assertEqual(self.responder.preset_catalog.match_exact("静音舱").title, saved["title"])

    def test_mutate_preset_draft_save_reject_invalid_and_audit_races(self):
        admin_cookie = self._login("admin", "admin-secret-password")

        def _make_draft(pid: str, title: str) -> int:
            d = self.store.create_preset_draft(
                source_question="如何预约静音舱？",
                staff_reply="可提前一天在线预约。",
                mode="create",
                preset_id=pid,
                title=title,
                aliases=("静音舱",),
                applicability="适用于图书馆静音舱预约咨询。",
                body="静音舱可通过图书馆预约系统提前 1 天预约，每次最长 2 小时。",
                created_by="admin",
            )
            return int(d["draft_id"])

        # 1) intent=save updates fields without publishing
        d_save = _make_draft("preset_save_test", "原标题")
        save_resp = self.client.request(
            "POST",
            f"/dashboard/presets/drafts/{d_save}/save",
            body=urlencode(
                {
                    "intent": "save",
                    "mode": "create",
                    "preset_id": "preset_save_test",
                    "title": "修改后标题",
                    "aliases": "静音舱\n静音舱预约",
                    "applicability": "适用于预约咨询。",
                    "body": "可通过预约系统提前一天预约。",
                }
            ).encode(),
            headers={**self.same_origin, "cookie": admin_cookie},
        )
        self.assertEqual(save_resp.status_code, 303)
        self.assertIn("result=saved", save_resp.headers["location"])
        saved_row = self.store.get_preset_draft(d_save)
        self.assertEqual(saved_row["status"], "draft")
        self.assertEqual(saved_row["title"], "修改后标题")

        # 2) Invalid intent rejects BEFORE any DB write
        bad_intent = self.client.request(
            "POST",
            f"/dashboard/presets/drafts/{d_save}/save",
            body=urlencode(
                {
                    "intent": "drop_table",
                    "mode": "create",
                    "preset_id": "preset_hacked",
                    "title": "被篡改标题",
                    "body": "被篡改正文",
                }
            ).encode(),
            headers={**self.same_origin, "cookie": admin_cookie},
        )
        self.assertEqual(bad_intent.status_code, 303)
        self.assertIn("result=invalid", bad_intent.headers["location"])
        self.assertEqual(self.store.get_preset_draft(d_save)["title"], "修改后标题")

        # 3) intent=reject skips update_preset_draft (preserves existing fields even if form fields blank)
        rej_resp = self.client.request(
            "POST",
            f"/dashboard/presets/drafts/{d_save}/save",
            body=urlencode({"intent": "reject", "title": "", "preset_id": "", "body": ""}).encode(),
            headers={**self.same_origin, "cookie": admin_cookie},
        )
        self.assertEqual(rej_resp.status_code, 303)
        self.assertIn("tab=rejected&result=rejected", rej_resp.headers["location"])
        rej_row = self.store.get_preset_draft(d_save)
        self.assertEqual(rej_row["status"], "rejected")
        self.assertEqual(rej_row["title"], "修改后标题")
        self.assertEqual(rej_row["preset_id"], "preset_save_test")

        # 4) Race: draft rejected during slow LLM audit aborts publish without writing disk file
        d_race_rej = _make_draft("preset_race_rej", "并发驳回测试")
        d_race_edit = _make_draft("preset_race_edit", "并发编辑测试")
        race_action = {"mode": "none", "draft_id": 0}

        def racing_auditor(sys_p: str, user_p: str) -> dict[str, object]:
            if race_action["mode"] == "reject":
                self.now[0] += 5
                self.store.reject_preset_draft(race_action["draft_id"], reviewed_by="reviewer_2")
            elif race_action["mode"] == "edit":
                self.now[0] += 5
                self.store.update_preset_draft(
                    race_action["draft_id"],
                    title="并发修改后的新标题",
                    body="并发修改后的新正文。",
                )
            return {
                "passed": True,
                "reasons": [],
                "suggestion": "",
                "suggested_mode": "",
                "suggested_target_id": "",
            }

        race_app = FastAPI()
        race_app.include_router(
            create_dashboard_router(
                admin_password="admin-secret-password",
                public_origin="https://dashboard.example",
                preset_auditor_llm_fn=racing_auditor,
            )
        )
        race_app.state.support_pipeline = self.pipeline
        race_app.state.support_responder = self.responder
        race_client = _CookieASGIClient(race_app)

        race_action.update({"mode": "reject", "draft_id": d_race_rej})
        r_rej_race = race_client.request(
            "POST",
            f"/dashboard/presets/drafts/{d_race_rej}/save",
            body=urlencode(
                {
                    "intent": "publish",
                    "mode": "create",
                    "preset_id": "preset_race_rej",
                    "title": "并发驳回测试",
                    "aliases": "并发驳回触发词",
                    "applicability": "适用于并发驳回测试场景。",
                    "body": "静音舱可通过预约系统提前一天预约，每次两小时。",
                }
            ).encode(),
            headers={**self.same_origin, "cookie": admin_cookie},
        )
        self.assertEqual(r_rej_race.status_code, 303)
        self.assertIn("result=conflict", r_rej_race.headers["location"])
        self.assertEqual(self.store.get_preset_draft(d_race_rej)["status"], "rejected")
        self.assertIsNone(self.responder.preset_catalog.match_exact("并发驳回触发词"))
        self.assertFalse((self.dynamic_presets / "1. 并发驳回测试.md").exists())

        # 5) Race: draft edited during slow LLM audit also aborts publish without writing disk file
        race_action.update({"mode": "edit", "draft_id": d_race_edit})
        r_edit_race = race_client.request(
            "POST",
            f"/dashboard/presets/drafts/{d_race_edit}/save",
            body=urlencode(
                {
                    "intent": "publish",
                    "mode": "create",
                    "preset_id": "preset_race_edit",
                    "title": "并发编辑测试",
                    "aliases": "并发编辑触发词",
                    "applicability": "适用于并发编辑测试场景。",
                    "body": "静音舱可通过预约系统提前一天预约，每次两小时。",
                }
            ).encode(),
            headers={**self.same_origin, "cookie": admin_cookie},
        )
        self.assertEqual(r_edit_race.status_code, 303)
        self.assertIn("result=conflict", r_edit_race.headers["location"])
        edit_row = self.store.get_preset_draft(d_race_edit)
        self.assertEqual(edit_row["status"], "draft")
        self.assertEqual(edit_row["title"], "并发修改后的新标题")
        self.assertIsNone(self.responder.preset_catalog.match_exact("并发编辑触发词"))

    def test_preset_draft_revision_note_save_publish_audit_and_conflict(self):
        from support_backend.preset_workflow import MAX_REVISION_NOTE_CHARS

        admin_cookie = self._login("admin", "admin-secret-password")
        draft = self.store.create_preset_draft(
            source_question="新学期开馆时间改了吗？",
            staff_reply="新学期每日 07:30-23:00 开放。",
            mode="merge",
            target_preset_id="preset_hours",
            preset_id="preset_hours",
            title="开馆时间",
            aliases=("开馆时间", "闭馆时间"),
            applicability="仅适用于查询图书馆日常开闭馆时间，不适用于节假日临时投诉。",
            body="每日 07:30-23:00 开放。",
            created_by="admin",
        )
        did = int(draft["draft_id"])

        seen_payloads: list[dict[str, object]] = []
        race_flag = {"mutate_note": False}

        def fact_checking_auditor(sys_p: str, user_p: str) -> dict[str, object]:
            payload = json.loads(user_p)
            seen_payloads.append(payload)
            if race_flag["mutate_note"]:
                self.now[0] += 5
                self.store.update_preset_draft(did, revision_note="并发修改后的说明")
            note = str(payload.get("editor_revision_note") or "").strip()
            if not note:
                return {
                    "passed": False,
                    "reasons": ["新正文 07:30-23:00 与旧模板 08:00-22:30 事实不符，且未说明变更原因。"],
                    "suggestion": "如属政策更新，请在「修改补充说明」栏注明变更依据后重新提交。",
                    "suggested_mode": "",
                    "suggested_target_id": "",
                }
            return {
                "passed": True,
                "reasons": [],
                "suggestion": "已核对修改补充说明，可发布。",
                "suggested_mode": "",
                "suggested_target_id": "",
            }

        note_app = FastAPI()
        note_app.include_router(
            create_dashboard_router(
                admin_password="admin-secret-password",
                public_origin="https://dashboard.example",
                preset_auditor_llm_fn=fact_checking_auditor,
            )
        )
        note_app.state.support_pipeline = self.pipeline
        note_app.state.support_responder = self.responder
        note_client = _CookieASGIClient(note_app)

        base_fields = {
            "mode": "merge",
            "target_preset_id": "preset_hours",
            "preset_id": "preset_hours",
            "title": "开馆时间",
            "aliases": "开馆时间\n闭馆时间",
            "applicability": "仅适用于查询图书馆日常开闭馆时间，不适用于节假日临时投诉。",
            "body": "每日 07:30-23:00 开放。",
        }

        # 1) Save revision_note without publishing -> stored and prefilled in draft HTML.
        save_resp = note_client.request(
            "POST",
            f"/dashboard/presets/drafts/{did}/save",
            body=urlencode(
                {
                    **base_fields,
                    "intent": "save",
                    "revision_note": "2026春季起开馆时间调整为 07:30-23:00，原 08:00-22:30 废止。",
                }
            ).encode(),
            headers={**self.same_origin, "cookie": admin_cookie},
        )
        self.assertEqual(save_resp.status_code, 303)
        self.assertIn("result=saved", save_resp.headers["location"])
        self.assertEqual(
            self.store.get_preset_draft(did)["revision_note"],
            "2026春季起开馆时间调整为 07:30-23:00，原 08:00-22:30 废止。",
        )
        draft_page = note_client.request(
            "GET", "/dashboard/presets?tab=draft", headers={"cookie": admin_cookie}
        )
        self.assertEqual(draft_page.status_code, 200)
        self.assertIn('name="revision_note"', draft_page.text)
        self.assertIn("2026春季起开馆时间调整为 07:30-23:00，原 08:00-22:30 废止。", draft_page.text)

        # 2) Overlong revision_note (> MAX_REVISION_NOTE_CHARS) is rejected before DB mutation.
        too_long_resp = note_client.request(
            "POST",
            f"/dashboard/presets/drafts/{did}/save",
            body=urlencode(
                {
                    **base_fields,
                    "intent": "save",
                    "revision_note": "长" * (MAX_REVISION_NOTE_CHARS + 1),
                }
            ).encode(),
            headers={**self.same_origin, "cookie": admin_cookie},
        )
        self.assertEqual(too_long_resp.status_code, 303)
        self.assertIn("result=invalid", too_long_resp.headers["location"])
        self.assertEqual(
            self.store.get_preset_draft(did)["revision_note"],
            "2026春季起开馆时间调整为 07:30-23:00，原 08:00-22:30 废止。",
        )

        # 3) Publish without revision_note -> auditor rejects due to old vs new factual mismatch.
        rej_resp = note_client.request(
            "POST",
            f"/dashboard/presets/drafts/{did}/save",
            body=urlencode({**base_fields, "intent": "publish", "revision_note": ""}).encode(),
            headers={**self.same_origin, "cookie": admin_cookie},
        )
        self.assertEqual(rej_resp.status_code, 303)
        self.assertIn("result=ai-rejected", rej_resp.headers["location"])
        self.assertNotIn("editor_revision_note", seen_payloads[-1])
        self.assertIn("08:00-22:30", self.responder.preset_catalog.get_by_id("preset_hours").body)

        # 4) Concurrent revision_note change during in-flight AI audit aborts publish with conflict.
        race_flag["mutate_note"] = True
        conflict_resp = note_client.request(
            "POST",
            f"/dashboard/presets/drafts/{did}/save",
            body=urlencode(
                {
                    **base_fields,
                    "intent": "publish",
                    "revision_note": "初始审核说明",
                }
            ).encode(),
            headers={**self.same_origin, "cookie": admin_cookie},
        )
        race_flag["mutate_note"] = False
        self.assertEqual(conflict_resp.status_code, 303)
        self.assertIn("result=conflict", conflict_resp.headers["location"])
        self.assertEqual(self.store.get_preset_draft(did)["status"], "draft")
        self.assertEqual(self.store.get_preset_draft(did)["revision_note"], "并发修改后的说明")

        # 5) Publish WITH revision_note -> auditor receives editor_revision_note, passes,
        #    hot-reloads preset WITHOUT leaking revision_note into published 1.*.md file.
        final_note = "按馆务通知更新：2026春季起开馆时间调整为 07:30-23:00，旧时间作废。"
        pub_resp = note_client.request(
            "POST",
            f"/dashboard/presets/drafts/{did}/save",
            body=urlencode(
                {
                    **base_fields,
                    "intent": "publish",
                    "revision_note": final_note,
                }
            ).encode(),
            headers={**self.same_origin, "cookie": admin_cookie},
        )
        self.assertEqual(pub_resp.status_code, 303)
        self.assertIn("result=published", pub_resp.headers["location"])
        self.assertEqual(seen_payloads[-1]["editor_revision_note"], final_note)

        live_preset = self.responder.preset_catalog.get_by_id("preset_hours")
        self.assertIsNotNone(live_preset)
        self.assertEqual(live_preset.body, "每日 07:30-23:00 开放。")
        dynamic_files = list(self.dynamic_presets.glob("1.*.md"))
        self.assertEqual(len(dynamic_files), 1)
        written_text = dynamic_files[0].read_text(encoding="utf-8")
        self.assertIn("07:30-23:00", written_text)
        self.assertNotIn("按馆务通知更新", written_text)

        # Published tab keeps revision_note visible as read-only audit trail.
        pub_page = note_client.request(
            "GET", "/dashboard/presets?tab=published", headers={"cookie": admin_cookie}
        )
        self.assertEqual(pub_page.status_code, 200)
        self.assertIn('class="preset-revision-note"', pub_page.text)
        self.assertIn(final_note, pub_page.text)

if __name__ == "__main__":
    unittest.main()
