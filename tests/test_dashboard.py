"""Isolated route tests for the role-protected live dashboard."""

from __future__ import annotations

import asyncio
import base64
import tempfile
import unittest
from unittest import mock
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlencode, urlsplit

from fastapi import FastAPI

from support_backend import SupportPipeline, SupportStore
from support_backend import dashboard as dashboard_module
from support_backend.dashboard import create_dashboard_router
from support_backend.filters import FilterDecision, classify_message


class _ASGIClient:
    def __init__(self, app: FastAPI):
        self.app = app

    def request(
        self,
        method: str,
        target: str,
        *,
        body: bytes = b"",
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
                return {"type": "http.request", "body": body, "more_body": False}
            return {"type": "http.disconnect"}

        async def send(message):
            if message["type"] == "http.response.start":
                response_start.update(message)
            elif message["type"] == "http.response.body":
                response_body.extend(message.get("body", b""))

        asyncio.run(self.app(scope, receive, send))
        response_headers = {
            key.decode("latin-1").lower(): value.decode("latin-1")
            for key, value in response_start.get("headers", [])
        }
        return SimpleNamespace(
            status_code=response_start["status"],
            headers=response_headers,
            text=response_body.decode("utf-8", errors="replace"),
            content=bytes(response_body),
        )


def _basic_auth(username: str, password: str) -> str:
    encoded = base64.b64encode(f"{username}:{password}".encode("utf-8")).decode("ascii")
    return f"Basic {encoded}"


class DashboardRouteTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.store = SupportStore(Path(self.tempdir.name) / "support.sqlite")
        self.pipeline = SupportPipeline(self.store)
        self.app = FastAPI()
        self.app.include_router(
            create_dashboard_router(
                admin_password="admin-test-password",
                librarian_password="librarian-test-password",
                public_origin="https://dashboard.example",
            )
        )
        self.app.state.support_pipeline = self.pipeline
        self.client = _ASGIClient(self.app)
        for index in range(51):
            content = "Reader 50 <script>alert(1)</script>" if index == 50 else f"Reader {index} question"
            self.store.ingest_event(
                {
                    "to_user": "official-account",
                    "from_user": f"reader-{index}",
                    "msg_type": "text",
                    "msg_id": f"message-{index}",
                    "content": content,
                },
                FilterDecision(category="question", reason="test", normalized_text=content),
            )
        self.store.record_outbound_reply(
            account_id="official-account",
            reader_id="reader-0",
            trigger_kind="question",
            trigger_ref_id=1,
            content="sample shadow reply",
            delivery_mode="shadow",
            status="shadow",
        )
        self.store.record_outbound_reply(
            account_id="official-account",
            reader_id="reader-1",
            trigger_kind="question",
            trigger_ref_id=2,
            content="sample sent reply",
            delivery_mode="direct_https",
            status="sent",
        )

    def tearDown(self):
        self.store.close()
        self.tempdir.cleanup()

    def _request_headers(self, role: str, password: str) -> dict[str, str]:
        return {"authorization": _basic_auth(role, password)}

    def test_role_permissions_real_summary_and_cache_headers(self):
        librarian = self.client.request(
            "GET",
            "/dashboard/librarian",
            headers=self._request_headers("librarian", "librarian-test-password"),
        )
        self.assertEqual(librarian.status_code, 200)
        self.assertIn("Reader 50 &lt;script&gt;alert(1)&lt;/script&gt;", librarian.text)
        self.assertNotIn("<script>alert(1)</script>", librarian.text)
        self.assertEqual(librarian.text.count('class="case-state">未结案'), 50)
        self.assertNotIn('href="/dashboard/admin"', librarian.text)
        self.assertEqual(librarian.headers["cache-control"], "no-store")
        self.assertEqual(librarian.headers["referrer-policy"], "strict-origin")
        self.assertEqual(len(self.store.list_librarian_inbox(limit=200)), 51)

        denied = self.client.request(
            "GET",
            "/dashboard/admin",
            headers=self._request_headers("librarian", "librarian-test-password"),
        )
        self.assertEqual(denied.status_code, 403)

        self.store.enroll_allowlist(
            account_id="official-account",
            reader_id="openid-demo-1",
            source="admin",
        )
        admin = self.client.request(
            "GET",
            "/dashboard/admin",
            headers=self._request_headers("admin", "admin-test-password"),
        )
        self.assertEqual(admin.status_code, 200)
        self.assertIn("51", admin.text)
        self.assertIn("影子模式", admin.text)
        self.assertIn("自动回复已关闭", admin.text)
        self.assertIn('href="/dashboard/librarian"', admin.text)
        self.assertIn("实际发送", admin.text)

        insecure = self.client.request(
            "GET",
            "/dashboard/admin",
            headers=self._request_headers("admin", "admin-test-password"),
            scheme="http",
        )
        self.assertEqual(insecure.status_code, 404)

    def test_pagination_and_admin_allowlist_mutations_are_scoped_and_csrf_checked(self):
        older = self.client.request(
            "GET",
            "/dashboard/librarian?before=2",
            headers=self._request_headers("admin", "admin-test-password"),
        )
        self.assertEqual(older.status_code, 200)
        self.assertIn("Reader 0 question", older.text)
        self.assertNotIn("Reader 50", older.text)
        self.assertEqual(older.text.count('class="case-state">未结案'), 1)

        body = urlencode({"account_id": "account-a", "reader_id": "openid-a"}).encode()
        base_headers = {
            "content-type": "application/x-www-form-urlencoded",
            "origin": "https://dashboard.example",
            "sec-fetch-site": "same-origin",
        }
        librarian_add = self.client.request(
            "POST",
            "/dashboard/admin/allowlist/add",
            body=body,
            headers={**base_headers, **self._request_headers("librarian", "librarian-test-password")},
        )
        self.assertEqual(librarian_add.status_code, 403)
        self.assertFalse(self.store.is_allowlisted("account-a", "openid-a"))

        cross_origin = self.client.request(
            "POST",
            "/dashboard/admin/allowlist/add",
            body=body,
            headers={**base_headers, "origin": "https://attacker.example", **self._request_headers("admin", "admin-test-password")},
        )
        self.assertEqual(cross_origin.status_code, 403)
        self.assertFalse(self.store.is_allowlisted("account-a", "openid-a"))

        added = self.client.request(
            "POST",
            "/dashboard/admin/allowlist/add",
            body=body,
            headers={**base_headers, **self._request_headers("admin", "admin-test-password")},
        )
        self.assertEqual(added.status_code, 303)
        self.assertTrue(self.store.is_allowlisted("account-a", "openid-a"))
        entries = self.store.list_allowlist(limit=200)
        self.assertEqual(entries[0]["source"], "admin")

        self.store.enroll_allowlist(account_id="account-b", reader_id="openid-a", source="keyword")
        remove = self.client.request(
            "POST",
            "/dashboard/admin/allowlist/remove",
            body=urlencode({"account_id": "account-a", "reader_id": "openid-a", "confirm": "yes"}).encode(),
            headers={**base_headers, **self._request_headers("admin", "admin-test-password")},
        )
        self.assertEqual(remove.status_code, 303)
        self.assertFalse(self.store.is_allowlisted("account-a", "openid-a"))
        self.assertTrue(self.store.is_allowlisted("account-b", "openid-a"))

        self.store.enroll_allowlist(account_id="account-b", reader_id="openid-b", source="admin")
        self.store.enroll_allowlist(account_id="account-c", reader_id="openid-c", source="admin")
        batch_body = urlencode(
            [
                ("confirm", "yes"),
                ("item", "account-b\topenid-a"),
                ("item", "account-b\topenid-b"),
            ]
        ).encode()
        batch_denied = self.client.request(
            "POST",
            "/dashboard/admin/allowlist/remove-batch",
            body=batch_body,
            headers={**base_headers, **self._request_headers("librarian", "librarian-test-password")},
        )
        self.assertEqual(batch_denied.status_code, 403)
        batch_ok = self.client.request(
            "POST",
            "/dashboard/admin/allowlist/remove-batch",
            body=batch_body,
            headers={**base_headers, **self._request_headers("admin", "admin-test-password")},
        )
        self.assertEqual(batch_ok.status_code, 303)
        self.assertEqual(batch_ok.headers["location"], "/dashboard/admin?result=batch-removed")
        self.assertFalse(self.store.is_allowlisted("account-b", "openid-a"))
        self.assertFalse(self.store.is_allowlisted("account-b", "openid-b"))
        self.assertTrue(self.store.is_allowlisted("account-c", "openid-c"))

    def test_self_hosted_font_route_and_preload(self):
        font_name = "noto-serif-sc-600-subset.woff2"
        font_bytes = b"wOF2\x00\x01\x00\x00fake-font-bytes"
        font_dir = Path(self.tempdir.name) / "fonts"
        font_dir.mkdir()
        (font_dir / font_name).write_bytes(font_bytes)

        def fake_candidates(name: str) -> tuple[Path, ...]:
            return (font_dir / name,)

        with mock.patch.object(dashboard_module, "_font_candidates", fake_candidates):
            font = self.client.request("GET", f"/dashboard/static/fonts/{font_name}")
            self.assertEqual(font.status_code, 200)
            self.assertEqual(font.content, font_bytes)
            self.assertEqual(font.headers["content-type"], "font/woff2")
            self.assertEqual(font.headers["cache-control"], "public, max-age=2592000, immutable")
            self.assertEqual(font.headers["x-content-type-options"], "nosniff")

            # Plain HTTP / wrong origin stays gated like the stylesheet route.
            insecure = self.client.request("GET", f"/dashboard/static/fonts/{font_name}", scheme="http")
            self.assertEqual(insecure.status_code, 404)

            for bad in (
                "/dashboard/static/fonts/other.woff2",
                "/dashboard/static/fonts/..%2Fdashboard.css",
                "/dashboard/static/fonts/..%2F..%2Fsupport_backend%2Fdashboard.py",
                f"/dashboard/static/fonts/{font_name}.bak",
                "/dashboard/static/fonts/../dashboard.css",
            ):
                response = self.client.request("GET", bad)
                self.assertEqual(response.status_code, 404, bad)
                self.assertNotIn("immutable", response.headers.get("cache-control", ""), bad)

            preload = (
                f'<link rel="preload" href="/dashboard/static/fonts/{font_name}" '
                'as="font" type="font/woff2" crossorigin>'
            )
            login = self.client.request("GET", "/dashboard/login")
            self.assertEqual(login.status_code, 200)
            self.assertIn(preload, login.text)
            self.assertIn("default-src 'self'", login.headers["content-security-policy"])
            librarian = self.client.request(
                "GET",
                "/dashboard/librarian",
                headers=self._request_headers("librarian", "librarian-test-password"),
            )
            self.assertEqual(librarian.status_code, 200)
            self.assertIn(preload, librarian.text)
            head = librarian.text.split("</head>", 1)[0]
            self.assertIn(preload, head)

        missing_dir = Path(self.tempdir.name) / "no-fonts"
        with mock.patch.object(
            dashboard_module, "_font_candidates", lambda name: (missing_dir / name,)
        ):
            missing = self.client.request("GET", f"/dashboard/static/fonts/{font_name}")
            self.assertEqual(missing.status_code, 404)
            login = self.client.request("GET", "/dashboard/login")
            self.assertNotIn('rel="preload"', login.text)
            librarian = self.client.request(
                "GET",
                "/dashboard/librarian",
                headers=self._request_headers("librarian", "librarian-test-password"),
            )
            self.assertNotIn('rel="preload"', librarian.text)

    def test_missing_credentials_fail_closed(self):
        app = FastAPI()
        app.include_router(create_dashboard_router(public_origin="https://dashboard.example"))
        client = _ASGIClient(app)
        response = client.request("GET", "/dashboard/admin")
        self.assertEqual(response.status_code, 404)

    def test_live_charts_inline_css_and_librarian_case_closure_flow(self):
        case = self.store.create_staff_case(
            account_id="official-account",
            reader_id="openid-secret-case",
            summary="借阅证遗失补办",
            latest_message="请问借阅证丢了怎么挂失？",
            case_kind="staff_todo",
        )
        self.store.ingest_event(
            {
                "to_user": "official-account",
                "from_user": "openid-secret-fb",
                "msg_type": "text",
                "msg_id": "fb-msg-1",
                "content": "建议三楼增加电源插座",
            },
            FilterDecision(category="feedback", reason="suggestion", normalized_text="建议三楼增加电源插座"),
        )
        self.store.ingest_event(
            {
                "to_user": "official-account",
                "from_user": "openid-menu-click",
                "msg_type": "event",
                "event": "VIEW",
                "content": "",
            },
            FilterDecision(category="unsupported", reason="event", normalized_text=""),
        )
        self.store.record_triage_run(
            batch_id=1,
            account_id="official-account",
            reader_id="reader-0",
            generation=1,
            clarified_already=False,
            stage_path="tier2_short",
            decision_route="public_qa",
            decision_confidence=0.91,
            decision_duration_ms=1380,
            section_title="借阅规则 <测试>",
            reply_preview="短答",
        )

        self.store.enroll_allowlist(
            account_id="official-account",
            reader_id="openid-demo-1",
            source="admin",
        )
        admin = self.client.request(
            "GET",
            "/dashboard/admin",
            headers=self._request_headers("admin", "admin-test-password"),
        )
        self.assertEqual(admin.status_code, 200)
        self.assertIn("<style>", admin.text)
        self.assertIn("近 7 日入站趋势", admin.text)
        self.assertIn("问答分流路径", admin.text)
        self.assertIn("最近分诊路由审计", admin.text)
        self.assertIn("Tier 2 短答", admin.text)
        self.assertIn("借阅规则 &lt;测试&gt;", admin.text)
        self.assertIn("1380ms", admin.text)
        self.assertIn("已剔除菜单/事件推送 1 条", admin.text)
        self.assertIn("<svg", admin.text)
        self.assertIn("script-src 'sha256-", admin.headers["content-security-policy"])
        self.assertIn("allowlist-select-all", admin.text)
        self.assertIn("trash-confirm", admin.text)

        lib_csp = self.client.request(
            "GET",
            "/dashboard/librarian",
            headers=self._request_headers("librarian", "librarian-test-password"),
        )
        self.assertIn("script-src 'sha256-", lib_csp.headers["content-security-policy"])

        css = self.client.request("GET", "/dashboard/static/dashboard.css")
        self.assertEqual(css.status_code, 200)
        self.assertIn(".view-tabs", css.text)

        lib_cases = self.client.request(
            "GET",
            "/dashboard/librarian?view=cases",
            headers=self._request_headers("librarian", "librarian-test-password"),
        )
        self.assertEqual(lib_cases.status_code, 200)
        self.assertIn("借阅证遗失补办", lib_cases.text)
        self.assertIn(f"/dashboard/librarian/cases/{case.case_id}/close", lib_cases.text)
        self.assertNotIn("openid-secret-case", lib_cases.text)
        self.assertNotIn("Reader 50", lib_cases.text)

        lib_fb = self.client.request(
            "GET",
            "/dashboard/librarian?view=feedback",
            headers=self._request_headers("librarian", "librarian-test-password"),
        )
        self.assertEqual(lib_fb.status_code, 200)
        self.assertIn("建议三楼增加电源插座", lib_fb.text)
        self.assertNotIn("openid-secret-fb", lib_fb.text)

        base_headers = {
            "content-type": "application/x-www-form-urlencoded",
            "origin": "https://dashboard.example",
            "sec-fetch-site": "same-origin",
        }
        cross_origin = self.client.request(
            "POST",
            f"/dashboard/librarian/cases/{case.case_id}/close",
            body=urlencode({"confirm": "yes", "resolution_note": "已回复"}).encode(),
            headers={
                **base_headers,
                "origin": "https://evil.example",
                **self._request_headers("librarian", "librarian-test-password"),
            },
        )
        self.assertEqual(cross_origin.status_code, 403)

        missing_confirm = self.client.request(
            "POST",
            f"/dashboard/librarian/cases/{case.case_id}/close",
            body=urlencode({"resolution_note": "未勾选确认", "view": "cases"}).encode(),
            headers={**base_headers, **self._request_headers("librarian", "librarian-test-password")},
        )
        self.assertEqual(missing_confirm.status_code, 303)
        self.assertIn("result=invalid", missing_confirm.headers["location"])
        self.assertEqual(len(self.store.list_staff_cases(status="open")), 1)

        closed = self.client.request(
            "POST",
            f"/dashboard/librarian/cases/{case.case_id}/close",
            body=urlencode({"confirm": "yes", "resolution_note": "已在后台指引 <挂失>", "view": "cases"}).encode(),
            headers={**base_headers, **self._request_headers("librarian", "librarian-test-password")},
        )
        self.assertEqual(closed.status_code, 303)
        self.assertEqual(closed.headers["location"], "/dashboard/librarian?view=cases&result=closed")
        self.assertEqual(len(self.store.list_staff_cases(status="open")), 0)

        after = self.client.request(
            "GET",
            "/dashboard/librarian?view=cases&result=closed",
            headers=self._request_headers("librarian", "librarian-test-password"),
        )
        self.assertEqual(after.status_code, 200)
        self.assertIn("工单已标记结案", after.text)
        self.assertIn("已在后台指引 &lt;挂失&gt;", after.text)
        self.assertNotIn("<挂失>", after.text)

    def test_admin_triage_feedback_and_draft_preset_flow(self) -> None:
        ing = self.store.ingest_event(
            {
                "to_user": "official-account",
                "from_user": "reader_triage",
                "msg_type": "text",
                "msg_id": "m_triage_1",
                "content": "静音舱怎么预约",
            },
            FilterDecision(category="question", reason="question", normalized_text="静音舱怎么预约"),
        )
        assert ing.batch is not None
        run_id = self.store.record_triage_run(
            batch_id=ing.batch.batch_id,
            account_id="official-account",
            reader_id="reader_triage",
            generation=1,
            clarified_already=False,
            stage_path="tier2_error_fallback",
            decision_route="public_qa",
            decision_preset_id="",
            decision_confidence=0.81,
            decision_duration_ms=920,
            preset_id="",
            source_url="",
            section_title="",
            reply_preview="暂时无法解答，已转人工。",
            staff_case_id=None,
        )
        base_headers = {
            "content-type": "application/x-www-form-urlencoded",
            "origin": "https://dashboard.example",
            "sec-fetch-site": "same-origin",
        }
        save_fb = self.client.request(
            "POST",
            f"/dashboard/admin/triage/{run_id}/feedback",
            body=urlencode({"expected_route": "corpus_gap", "note": "需补充静音舱预约说明"}).encode(),
            headers={**base_headers, **self._request_headers("admin", "admin-test-password")},
        )
        self.assertEqual(save_fb.status_code, 303)
        self.assertEqual(save_fb.headers["location"], "/dashboard/admin?result=triage-saved")

        admin = self.client.request(
            "GET",
            "/dashboard/admin?result=triage-saved",
            headers=self._request_headers("admin", "admin-test-password"),
        )
        self.assertEqual(admin.status_code, 200)
        self.assertIn("静音舱怎么预约", admin.text)
        self.assertIn("需补充静音舱预约说明", admin.text)
        self.assertIn("已标注", admin.text)

        draft_res = self.client.request(
            "POST",
            f"/dashboard/admin/triage/{run_id}/draft-preset",
            headers={**base_headers, **self._request_headers("admin", "admin-test-password")},
        )
        self.assertEqual(draft_res.status_code, 303)
        self.assertIn("/dashboard/presets?tab=draft", draft_res.headers["location"])
        drafts = self.store.list_preset_drafts(status="draft")
        self.assertEqual(len(drafts), 1)
        self.assertEqual(drafts[0]["source_question"], "静音舱怎么预约")

    def test_collapsible_sidebar_and_mobile_drawer_markup(self) -> None:
        pages = [
            ("/dashboard/librarian", "馆员工作台", "script-src 'sha256-"),
            ("/dashboard/admin", "服务总览", "script-src 'sha256-"),
            ("/dashboard/presets", "标准模板", "script-src 'sha256-"),
            ("/dashboard/admin/users", "账号权限", "script-src 'sha256-"),
        ]
        for path, active_label, expected_csp in pages:
            resp = self.client.request(
                "GET",
                path,
                headers=self._request_headers("admin", "admin-test-password"),
            )
            self.assertEqual(resp.status_code, 200, msg=path)
            self.assertIn(
                '<input type="checkbox" id="sidebar-toggle" class="sidebar-toggle-input"',
                resp.text,
            )
            self.assertNotIn('id="sidebar-toggle" class="sidebar-toggle-input" checked', resp.text)
            self.assertIn('<label for="sidebar-toggle" class="sidebar-backdrop"', resp.text)
            self.assertIn('<label for="sidebar-toggle" class="sidebar-collapse-btn"', resp.text)
            self.assertIn('<label for="sidebar-toggle" class="sidebar-open-btn"', resp.text)
            self.assertIn(f'<span class="mobile-page-label">{active_label}</span>', resp.text)
            self.assertIn(".sidebar-toggle-input:checked~.sidebar", resp.text)
            if expected_csp is not None:
                self.assertIn(expected_csp, resp.headers["content-security-policy"])

    def test_stu_logo_assets_and_brand_markup(self) -> None:
        for asset_name in ("stu-logo-color.png", "stu-logo-white.png"):
            res = self.client.request(
                "GET",
                f"/dashboard/static/assets/{asset_name}",
                headers={"host": "dashboard.example"},
            )
            self.assertEqual(res.status_code, 200, msg=asset_name)
            self.assertEqual(res.headers["content-type"], "image/png")
            self.assertIn("immutable", res.headers["cache-control"])
            self.assertTrue(res.content.startswith(b"\x89PNG\r\n\x1a\n"))

        missing = self.client.request(
            "GET",
            "/dashboard/static/assets/unknown.png",
            headers={"host": "dashboard.example"},
        )
        self.assertEqual(missing.status_code, 404)

        for path in ("/dashboard/librarian", "/dashboard/admin", "/dashboard/login"):
            headers = (
                {"host": "dashboard.example"}
                if path == "/dashboard/login"
                else self._request_headers("admin", "admin-test-password")
            )
            page = self.client.request("GET", path, headers=headers)
            self.assertEqual(page.status_code, 200, msg=path)
            self.assertIn("/dashboard/static/assets/stu-logo-color.png", page.text)
            self.assertIn("/dashboard/static/assets/stu-logo-white.png", page.text)
            self.assertNotIn('<span class="brand-mark" aria-hidden="true">馆</span>', page.text)

    def test_theme_switcher_modes_cookie_and_csrf(self) -> None:
        bad_origin = self.client.request(
            "POST",
            "/dashboard/theme",
            body=urlencode({"theme": "dark", "next": "/dashboard/admin"}).encode(),
            headers={
                "host": "dashboard.example",
                "content-type": "application/x-www-form-urlencoded",
                "origin": "https://evil.example",
            },
        )
        self.assertEqual(bad_origin.status_code, 403)

        base_post_headers = {
            "host": "dashboard.example",
            "content-type": "application/x-www-form-urlencoded",
            "origin": "https://dashboard.example",
            "sec-fetch-site": "same-origin",
        }
        for mode, expected_scheme in (("dark", "dark"), ("light", "light"), ("system", "light dark")):
            res = self.client.request(
                "POST",
                "/dashboard/theme",
                body=urlencode({"theme": mode, "next": "/dashboard/admin/users"}).encode(),
                headers=base_post_headers,
            )
            self.assertEqual(res.status_code, 303)
            self.assertEqual(res.headers["location"], "/dashboard/admin/users")
            set_cookie = res.headers.get("set-cookie", "")
            self.assertIn(f"library_dashboard_theme={mode}", set_cookie)

            page = self.client.request(
                "GET",
                "/dashboard/admin/users",
                headers={
                    **self._request_headers("admin", "admin-test-password"),
                    "cookie": f"library_dashboard_theme={mode}",
                },
            )
            self.assertEqual(page.status_code, 200)
            self.assertIn(f'<html lang="zh-CN" data-theme="{mode}">', page.text)
            self.assertIn(f'<meta name="color-scheme" content="{expected_scheme}">', page.text)
            self.assertIn(f'name="theme" value="{mode}" aria-pressed="true"', page.text)
            self.assertIn("script-src 'sha256-", page.headers["content-security-policy"])
            self.assertIn("startViewTransition", page.text)

        # Fetch background persistence returns 204 No Content without page reload
        fetch_res = self.client.request(
            "POST",
            "/dashboard/theme",
            body=urlencode({"theme": "dark", "next": "/dashboard/admin/users"}).encode(),
            headers={**base_post_headers, "x-requested-with": "fetch"},
        )
        self.assertEqual(fetch_res.status_code, 204)
        self.assertIn("library_dashboard_theme=dark", fetch_res.headers.get("set-cookie", ""))

        # Invalid theme & unsafe next redirect clamp cleanly
        sanitized = self.client.request(
            "POST",
            "/dashboard/theme",
            body=urlencode({"theme": "neon", "next": "https://evil.example/pwn"}).encode(),
            headers=base_post_headers,
        )
        self.assertEqual(sanitized.status_code, 303)
        self.assertEqual(sanitized.headers["location"], "/dashboard/librarian")
        self.assertIn("library_dashboard_theme=system", sanitized.headers.get("set-cookie", ""))

    def test_root_and_dashboard_entry_redirect_to_login(self) -> None:
        for method, path in (
            ("GET", "/"),
            ("HEAD", "/"),
            ("GET", "/dashboard"),
            ("GET", "/dashboard/"),
        ):
            res = self.client.request(method, path)
            self.assertEqual(res.status_code, 303, f"{method} {path}")
            self.assertEqual(res.headers["location"], "/dashboard/login")
            self.assertEqual(res.headers["cache-control"], "no-store")

        login = self.client.request("GET", "/dashboard/login")
        self.assertEqual(login.status_code, 200)
        self.assertIn('action="/dashboard/login"', login.text)

        insecure = self.client.request("GET", "/", scheme="http")
        self.assertEqual(insecure.status_code, 404)

        wrong_host = self.client.request("GET", "/", headers={"host": "other.example"})
        self.assertEqual(wrong_host.status_code, 404)

        disabled_app = FastAPI()
        disabled_app.include_router(
            create_dashboard_router(
                admin_password="",
                librarian_password="",
                public_origin="https://dashboard.example",
            )
        )
        disabled_res = _ASGIClient(disabled_app).request("GET", "/")
        self.assertEqual(disabled_res.status_code, 404)

    def test_librarian_inbox_auto_reply_filter_query_param(self) -> None:
        res_ai = self.store.ingest_event(
            {
                "transport": "cloud",
                "msg_type": "text",
                "event": "",
                "msg_id": "route-ai-1",
                "from_user": "o_route_ai_reader",
                "to_user": "library",
                "content": "自习室几点开门？",
                "create_time": "1800000100",
            },
            classify_message(msg_type="text", content="自习室几点开门？"),
            client_ip="",
        )
        assert res_ai.batch is not None
        self.store.record_outbound_reply(
            account_id="library",
            reader_id="o_route_ai_reader",
            trigger_kind="tier2_short",
            trigger_ref_id=res_ai.batch.batch_id,
            content="自习室每天 8:00 开放。",
            delivery_mode="direct_https",
            status="sent",
        )
        self.store.ingest_event(
            {
                "transport": "cloud",
                "msg_type": "text",
                "event": "",
                "msg_id": "route-plain-1",
                "from_user": "o_route_plain_reader",
                "to_user": "library",
                "content": "需要人工查看的未自动回复私信",
                "create_time": "1800000101",
            },
            classify_message(msg_type="text", content="需要人工查看的未自动回复私信"),
            client_ip="",
        )

        all_res = self.client.request(
            "GET",
            "/dashboard/librarian?view=inbox",
            headers=self._request_headers("librarian", "librarian-test-password"),
        )
        self.assertEqual(all_res.status_code, 200)
        self.assertIn("智能客服已回复", all_res.text)
        self.assertIn("自习室每天 8:00 开放。", all_res.text)
        self.assertIn("inbox_filter=unreplied", all_res.text)

        filtered_res = self.client.request(
            "GET",
            "/dashboard/librarian?view=inbox&inbox_filter=unreplied",
            headers=self._request_headers("librarian", "librarian-test-password"),
        )
        self.assertEqual(filtered_res.status_code, 200)
        self.assertNotIn("自习室几点开门？", filtered_res.text)
        self.assertNotIn("自习室每天 8:00 开放。", filtered_res.text)
        self.assertIn("需要人工查看的未自动回复私信", filtered_res.text)
        self.assertNotIn("o_route_", filtered_res.text)

        # Smooth partial fragment endpoint for zero-reload filter switching
        self.assertIn("/dashboard/librarian/inbox-fragment", all_res.text)
        self.assertIn('data-inbox-filter="unreplied"', all_res.text)

        unauth_frag = self.client.request("GET", "/dashboard/librarian/inbox-fragment")
        self.assertIn(unauth_frag.status_code, (303, 401))

        frag_all = self.client.request(
            "GET",
            "/dashboard/librarian/inbox-fragment?view=inbox",
            headers=self._request_headers("librarian", "librarian-test-password"),
        )
        self.assertEqual(frag_all.status_code, 200)
        self.assertEqual(frag_all.headers.get("cache-control"), "no-store")
        self.assertNotIn("<!doctype html>", frag_all.text.lower())
        self.assertIn('data-inbox-count="50"', frag_all.text)
        self.assertIn('data-auto-replied="1"', frag_all.text)
        self.assertIn('data-auto-replied="0"', frag_all.text)
        self.assertIn("自习室几点开门？", frag_all.text)
        self.assertIn("需要人工查看的未自动回复私信", frag_all.text)

        frag_unreplied = self.client.request(
            "GET",
            "/dashboard/librarian/inbox-fragment?view=inbox&inbox_filter=unreplied",
            headers=self._request_headers("librarian", "librarian-test-password"),
        )
        self.assertEqual(frag_unreplied.status_code, 200)
        self.assertNotIn("<!doctype html>", frag_unreplied.text.lower())
        self.assertIn('data-inbox-count="50"', frag_unreplied.text)
        self.assertNotIn('data-auto-replied="1"', frag_unreplied.text)
        self.assertNotIn("自习室几点开门？", frag_unreplied.text)
        self.assertIn("需要人工查看的未自动回复私信", frag_unreplied.text)
        self.assertIn('data-inbox-filter="unreplied" aria-current="true"', frag_unreplied.text)
        self.assertNotIn("o_route_", frag_unreplied.text)

        bad_cursor = self.client.request(
            "GET",
            "/dashboard/librarian/inbox-fragment?before=notanint",
            headers=self._request_headers("librarian", "librarian-test-password"),
        )
        self.assertEqual(bad_cursor.status_code, 400)

    def test_librarian_workbench_custom_page_size_cookie_and_pagination(self) -> None:
        # Seed 15 open todo cases so page_size=10 splits across 2 pages in 全部视图
        for idx in range(15):
            self.store.create_staff_case(
                account_id="library",
                reader_id=f"o_case_reader_{idx}",
                summary=f"工单分页测试 #{idx + 1:02d}",
                latest_message=f"需要处理 #{idx + 1:02d}",
                case_kind="staff_todo",
            )

        # 1) Explicit page_size=20 sets cookie and paginates inbox (51 msgs -> 3 pages)
        res_20 = self.client.request(
            "GET",
            "/dashboard/librarian?page_size=20",
            headers=self._request_headers("admin", "admin-test-password"),
        )
        self.assertEqual(res_20.status_code, 200)
        self.assertIn("library_dashboard_page_size=20", res_20.headers.get("set-cookie", ""))
        self.assertEqual(res_20.text.count('class="case-state">未结案'), 20)
        self.assertIn("第 1 / 3 页（共 51 条）", res_20.text)
        self.assertIn("每页条数", res_20.text)

        # 2) Subsequent request without query param remembers cookie page_size=20
        res_cookie = self.client.request(
            "GET",
            "/dashboard/librarian",
            headers={
                **self._request_headers("admin", "admin-test-password"),
                "cookie": "library_dashboard_page_size=20",
            },
        )
        self.assertEqual(res_cookie.status_code, 200)
        self.assertEqual(res_cookie.text.count('class="case-state">未结案'), 20)
        self.assertIn('aria-current="true">20</a>', res_cookie.text)

        # 3) Custom page_size=30, inbox_page=2 shows remaining 21 messages
        res_30_p2 = self.client.request(
            "GET",
            "/dashboard/librarian?page_size=30&inbox_page=2",
            headers=self._request_headers("admin", "admin-test-password"),
        )
        self.assertEqual(res_30_p2.status_code, 200)
        self.assertEqual(res_30_p2.text.count('class="case-state">未结案'), 21)
        self.assertIn("第 2 / 2 页（共 51 条）", res_30_p2.text)

        # 4) Cases pagination works in 全部视图 alongside inbox pagination
        res_cases_p2 = self.client.request(
            "GET",
            "/dashboard/librarian?page_size=10&cases_page=2&inbox_page=2",
            headers=self._request_headers("admin", "admin-test-password"),
        )
        self.assertEqual(res_cases_p2.status_code, 200)
        self.assertIn("第 2 / 2 页（共 15 条）", res_cases_p2.text)
        self.assertIn("工单分页测试 #11", res_cases_p2.text)
        self.assertNotIn("工单分页测试 #02", res_cases_p2.text)
        self.assertIn("第 2 / 6 页（共 51 条）", res_cases_p2.text)

        # 5) Smooth inbox-fragment endpoint also honors page_size & inbox_page
        frag = self.client.request(
            "GET",
            "/dashboard/librarian/inbox-fragment?page_size=20&inbox_page=3",
            headers=self._request_headers("admin", "admin-test-password"),
        )
        self.assertEqual(frag.status_code, 200)
        self.assertIn('data-inbox-count="11"', frag.text)
        self.assertIn('data-inbox-total="51"', frag.text)
        self.assertIn("第 3 / 3 页（共 51 条）", frag.text)

        # 6) Smooth lists-fragment JSON endpoint updates both queue and inbox + persists cookie
        unauth_lists = self.client.request("GET", "/dashboard/librarian/lists-fragment")
        self.assertIn(unauth_lists.status_code, (303, 401))

        import json as _json

        lists_20 = self.client.request(
            "GET",
            "/dashboard/librarian/lists-fragment?page_size=20",
            headers=self._request_headers("admin", "admin-test-password"),
        )
        self.assertEqual(lists_20.status_code, 200)
        self.assertIn("library_dashboard_page_size=20", lists_20.headers.get("set-cookie", ""))
        self.assertEqual(lists_20.headers.get("cache-control"), "no-store")
        payload_20 = _json.loads(lists_20.text)
        self.assertEqual(payload_20["page_size"], 20)
        self.assertIn("普通未结案队列", payload_20["queue_html"])
        self.assertIn("工单分页测试 #01", payload_20["queue_html"])
        self.assertIn('data-inbox-count="20"', payload_20["inbox_html"])
        self.assertIn("第 1 / 3 页（共 51 条）", payload_20["inbox_html"])

        # 7) only=queue skips inbox rendering for fast cases pagination
        lists_q2 = self.client.request(
            "GET",
            "/dashboard/librarian/lists-fragment?only=queue&page_size=10&cases_page=2",
            headers=self._request_headers("admin", "admin-test-password"),
        )
        self.assertEqual(lists_q2.status_code, 200)
        payload_q2 = _json.loads(lists_q2.text)
        self.assertEqual(payload_q2["inbox_html"], "")
        self.assertIn("第 2 / 2 页（共 15 条）", payload_q2["queue_html"])
        self.assertIn("工单分页测试 #11", payload_q2["queue_html"])
        self.assertNotIn("工单分页测试 #02", payload_q2["queue_html"])
        self.assertIn('data-page-size="20"', res_20.text)
        self.assertIn("/dashboard/librarian/lists-fragment", res_20.text)

    def test_cjk_500_char_notes_and_sqlite_int_overflow_guards_and_next_encoding(self) -> None:
        base_headers = {
            "content-type": "application/x-www-form-urlencoded",
            "origin": "https://dashboard.example",
            "sec-fetch-site": "same-origin",
        }
        admin_post = {**base_headers, **self._request_headers("admin", "admin-test-password")}
        lib_post = {**base_headers, **self._request_headers("librarian", "librarian-test-password")}

        # 1) 500 CJK chars (~4500 URL-encoded bytes > 4096) succeed in close_case & triage feedback
        cjk_500 = "测" * 500
        case = self.store.create_staff_case(
            account_id="official-account",
            reader_id="openid-cjk-close",
            summary="超长备注结案测试",
            latest_message="请问借阅规则详情？",
        )
        close_resp = self.client.request(
            "POST",
            f"/dashboard/librarian/cases/{case.case_id}/close",
            body=urlencode({"confirm": "yes", "resolution_note": cjk_500, "view": "cases"}).encode(),
            headers=lib_post,
        )
        self.assertEqual(close_resp.status_code, 303)
        self.assertEqual(close_resp.headers["location"], "/dashboard/librarian?view=cases&result=closed")

        run_id = self.store.record_triage_run(
            batch_id=1,
            account_id="official-account",
            reader_id="reader-0",
            generation=1,
            clarified_already=False,
            stage_path="tier2_short",
            decision_route="public_qa",
            decision_confidence=0.9,
            decision_duration_ms=200,
            reply_preview="回复摘要",
        )
        fb_resp = self.client.request(
            "POST",
            f"/dashboard/admin/triage/{run_id}/feedback",
            body=urlencode({"expected_route": "ok", "note": cjk_500}).encode(),
            headers=admin_post,
        )
        self.assertEqual(fb_resp.status_code, 303)
        self.assertEqual(fb_resp.headers["location"], "/dashboard/admin?result=triage-saved")

        # 2) Oversized IDs (> 2**63 - 1) return clean 303 invalid instead of OverflowError 500
        huge_id = 2**63
        r1 = self.client.request(
            "POST",
            f"/dashboard/librarian/cases/{huge_id}/draft-preset",
            body=urlencode({"view": "cases"}).encode(),
            headers=lib_post,
        )
        self.assertEqual(r1.status_code, 303)
        self.assertIn("result=invalid", r1.headers["location"])

        r2 = self.client.request(
            "POST",
            f"/dashboard/admin/triage/{huge_id}/feedback",
            body=urlencode({"expected_route": "ok", "note": "x"}).encode(),
            headers=admin_post,
        )
        self.assertEqual(r2.status_code, 303)
        self.assertIn("result=invalid", r2.headers["location"])

        r3 = self.client.request(
            "POST",
            f"/dashboard/admin/triage/{huge_id}/draft-preset",
            headers=admin_post,
        )
        self.assertEqual(r3.status_code, 303)
        self.assertIn("result=invalid", r3.headers["location"])

        r4 = self.client.request(
            "POST",
            f"/dashboard/presets/drafts/{huge_id}/save",
            body=urlencode({"intent": "save", "title": "x"}).encode(),
            headers=admin_post,
        )
        self.assertEqual(r4.status_code, 303)
        self.assertIn("result=invalid", r4.headers["location"])

        # 3) Multi-param `next` redirect encodes `?`, `=`, `&` so login form retains all params
        redir = self.client.request(
            "GET",
            "/dashboard/librarian?view=cases&show=all",
            headers={"accept": "text/html"},
        )
        self.assertEqual(redir.status_code, 303)
        loc = redir.headers["location"]
        self.assertEqual(
            loc,
            "/dashboard/login?next=/dashboard/librarian%3Fview%3Dcases%26show%3Dall",
        )
        login_page = self.client.request("GET", loc)
        self.assertEqual(login_page.status_code, 200)
        self.assertIn(
            'name="next" value="/dashboard/librarian?view=cases&amp;show=all"',
            login_page.text,
        )


if __name__ == "__main__":
    unittest.main()
