from __future__ import annotations

import unittest
from types import SimpleNamespace
from urllib.parse import urlencode
from fastapi import FastAPI
from support_backend.dashboard import create_dashboard_router
from support_backend.filters import classify_message

if __package__:
    from tests._step5_routes_fixtures import (
        _CookieASGIClient,
        _Step5EndToEndRouteTestsSupport,
    )
else:
    from _step5_routes_fixtures import (
        _CookieASGIClient,
        _Step5EndToEndRouteTestsSupport,
    )

class Step5EndToEndRouteTestsLibrarianUiCopy(_Step5EndToEndRouteTestsSupport):
    def test_librarian_visible_pages_and_notices_contain_zero_developer_jargon(self):
        from html.parser import HTMLParser
        from support_backend.auth import (
            PERM_CLOSE_CASE,
            PERM_DRAFT_PRESET,
            PERM_REPLY_READER,
            PERM_REVIEW_PRESET,
            PERM_VIEW_WORKBENCH,
        )
        from support_backend.dashboard import create_dashboard_router

        class _VisibleTextExtractor(HTMLParser):
            def __init__(self) -> None:
                super().__init__()
                self._skip_depth = 0
                self.parts: list[str] = []

            def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
                if tag.lower() in ("script", "style"):
                    self._skip_depth += 1
                    return
                if self._skip_depth == 0:
                    for key, val in attrs:
                        if key.lower() in ("title", "placeholder", "aria-label", "label") and val:
                            self.parts.append(val)

            def handle_endtag(self, tag: str) -> None:
                if tag.lower() in ("script", "style") and self._skip_depth > 0:
                    self._skip_depth -= 1

            def handle_data(self, data: str) -> None:
                if self._skip_depth == 0 and data.strip():
                    self.parts.append(data)

        def _extract_visible(html_doc: str) -> str:
            parser = _VisibleTextExtractor()
            parser.feed(html_doc)
            return "\n".join(parser.parts)

        forbidden = (
            "字节",
            "UTF-8",
            "OpenID",
            "Markdown",
            "CSV",
            "影子",
            "灰度",
            "热重载",
            "热卸载",
            "环境变量",
            "SUPPORT_DASHBOARD_",
            "1. 标准模板",
            "preset_id",
            "登录会话",
            "(create)",
            "(merge)",
            "确定性护栏",
            "调用发送接口",
            "发送客户端",
            "白名单门控",
            "回退兜底",
            "探活",
            "上下文",
        )

        # Seed realistic librarian data: open case, inbox with shadow & gray_enroll, preset draft, learned rule
        self.store.create_staff_case(
            account_id="gh_lib",
            reader_id="o_jargon_case_reader",
            summary="读者借阅咨询",
            latest_message="请问可以续借几次？",
            now_epoch=self.now[0],
        )
        ev_normal = self.store.ingest_event(
            {
                "transport": "cloud",
                "msg_type": "text",
                "event": "",
                "msg_id": "jargon-msg-1",
                "from_user": "o_jargon_inbox_1",
                "to_user": "gh_lib",
                "content": "闭馆时间是几点？",
                "create_time": str(int(self.now[0])),
            },
            classify_message(msg_type="text", content="闭馆时间是几点？"),
            client_ip="",
        )
        assert ev_normal.batch is not None
        self.store.record_outbound_reply(
            account_id="gh_lib",
            reader_id="o_jargon_inbox_1",
            trigger_kind="preset_exact",
            trigger_ref_id=ev_normal.batch.batch_id,
            content="每日 22:00 闭馆。",
            delivery_mode="shadow",
            status="shadow",
            now_epoch=self.now[0] + 1,
        )
        self.store.ingest_event(
            {
                "transport": "cloud",
                "msg_type": "text",
                "event": "",
                "msg_id": "jargon-msg-gray",
                "from_user": "o_jargon_gray",
                "to_user": "gh_lib",
                "content": "SECRET_GRAY_PASS",
                "create_time": str(int(self.now[0])),
            },
            classify_message(msg_type="text", content="SECRET_GRAY_PASS", gray_enroll_keyword="SECRET_GRAY_PASS"),
            client_ip="",
        )
        self.store.create_preset_draft(
            source_question="周末几点开馆？",
            staff_reply="每天 8:00-22:00 开放。",
            mode="create",
            preset_id="preset_weekend_hours",
            title="周末开放时间",
            aliases=("周末开馆时间",),
            applicability="适用于周末开放时间查询。",
            body="每天 8:00-22:00 开放。",
            created_by="lib_jargon",
        )
        self.store.record_learned_rule_candidate(
            target_kind="preset",
            target_id="preset_hours",
            normalized_pattern="几点关门",
            raw_example="几点关门",
            reader_hash="h_jargon",
            confidence=0.8,
            auto_eligible=False,
        )

        # 1) DB librarian with full librarian permissions (including preset review)
        self.store.create_dashboard_user(
            username="lib_jargon",
            department="circulation",
            password="LibJargon#2026",
            display_name="王馆员",
            role="librarian",
            permissions=(
                PERM_VIEW_WORKBENCH,
                PERM_REPLY_READER,
                PERM_CLOSE_CASE,
                PERM_DRAFT_PRESET,
                PERM_REVIEW_PRESET,
            ),
        )
        lib_cookie = self._login("lib_jargon", "LibJargon#2026")

        db_lib_urls = [
            "/dashboard/librarian?show=all",
            "/dashboard/librarian?result=replied",
            "/dashboard/librarian?result=shadow-sent",
            "/dashboard/librarian?result=shadow-already-sent",
            "/dashboard/librarian?result=draft-created",
            "/dashboard/librarian?result=quota-blocked",
            "/dashboard/librarian?result=send-failed",
            "/dashboard/librarian?result=invalid",
            "/dashboard/account/password",
            "/dashboard/account/password?result=invalid",
            "/dashboard/account/password?result=env-managed",
            "/dashboard/presets?tab=draft",
            "/dashboard/presets?tab=active",
            "/dashboard/presets?tab=learned",
            "/dashboard/presets?tab=published&result=published",
            "/dashboard/presets?tab=draft&result=no-dir",
            "/dashboard/presets?tab=draft&result=write-error",
            "/dashboard/presets?tab=active&result=tpl-too-long",
            "/dashboard/presets?tab=active&result=tpl-no-dir",
            "/dashboard/presets?tab=active&result=missing-preset",
        ]
        for url in db_lib_urls:
            resp = self.client.request("GET", url, headers={"cookie": lib_cookie})
            self.assertEqual(resp.status_code, 200, msg=f"GET {url} failed")
            visible = _extract_visible(resp.text)
            for token in forbidden:
                self.assertNotIn(token, visible, msg=f"Found jargon {token!r} on {url}")

        # 2) DB librarian WITHOUT review permission (sees _render_active_presets_panel)
        self.store.create_dashboard_user(
            username="lib_drafter",
            password="LibDrafter#2026",
            department="circulation",
            display_name="李馆员",
            role="librarian",
            permissions=(PERM_VIEW_WORKBENCH, PERM_DRAFT_PRESET),
        )
        drafter_cookie = self._login("lib_drafter", "LibDrafter#2026")
        for url in ("/dashboard/presets?tab=draft", "/dashboard/presets?tab=active"):
            resp = self.client.request("GET", url, headers={"cookie": drafter_cookie})
            self.assertEqual(resp.status_code, 200, msg=f"GET {url} failed")
            visible = _extract_visible(resp.text)
            for token in forbidden:
                self.assertNotIn(token, visible, msg=f"Found jargon {token!r} on {url} (drafter)")

        # 3) Built-in env librarian on /dashboard/account/password and /dashboard/librarian
        env_lib_app = FastAPI()
        env_lib_app.include_router(
            create_dashboard_router(
                admin_password="admin-secret-password",
                librarian_password="librarian-secret-password",
                public_origin="https://dashboard.example",
            )
        )
        env_lib_app.state.support_pipeline = self.pipeline
        env_lib_app.state.support_responder = self.responder
        env_client = _CookieASGIClient(env_lib_app)
        env_login = env_client.request(
            "POST",
            "/dashboard/login",
            body=urlencode({"username": "librarian", "password": "librarian-secret-password"}).encode(),
            headers=self.same_origin,
        )
        self.assertEqual(env_login.status_code, 303)
        env_cookie = env_login.headers["set-cookie"].split(";", 1)[0]
        for url in ("/dashboard/librarian", "/dashboard/account/password"):
            resp = env_client.request("GET", url, headers={"cookie": env_cookie})
            self.assertEqual(resp.status_code, 200, msg=f"GET {url} (env librarian) failed")
            visible = _extract_visible(resp.text)
            for token in forbidden:
                self.assertNotIn(token, visible, msg=f"Found jargon {token!r} on {url} (env librarian)")

        # 4) All four _librarian_reply_mode branches and notification user-facing copy
        from types import SimpleNamespace
        from support_backend.dashboard import _librarian_reply_mode
        from support_backend.notifications import (
            NOTIFICATION_LEVELS,
            NOTIFICATION_SCRIPT,
            classify_inbound_notification,
            classify_notification_reason,
        )

        reply_modes = [
            _librarian_reply_mode(SimpleNamespace(auto_reply_enabled=False, send_text_fn=None)),
            _librarian_reply_mode(SimpleNamespace(auto_reply_enabled=True, send_text_fn=None)),
            _librarian_reply_mode(
                SimpleNamespace(
                    auto_reply_enabled=True,
                    send_text_fn=lambda *a, **kw: None,
                    auto_reply_allowlist=("r1",),
                    gray_enroll_keyword="",
                )
            ),
            _librarian_reply_mode(
                SimpleNamespace(
                    auto_reply_enabled=True,
                    send_text_fn=lambda *a, **kw: None,
                    auto_reply_allowlist=(),
                    gray_enroll_keyword="",
                )
            ),
        ]
        notif_texts = [
            *reply_modes,
            *(desc for _, _, _, desc in NOTIFICATION_LEVELS),
            *classify_notification_reason(case_kind="staff_todo", stage_path="tier2_fallback")[1:],
            *classify_inbound_notification(msg_type="text", filter_category="gray_enroll", content="secret")[1:],
            NOTIFICATION_SCRIPT,
        ]
        for text in notif_texts:
            for token in forbidden:
                self.assertNotIn(token, text, msg=f"Found jargon {token!r} in {text[:80]!r}")

if __name__ == "__main__":
    unittest.main()
