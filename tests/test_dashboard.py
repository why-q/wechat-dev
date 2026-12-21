"""Isolated route tests for the role-protected live dashboard."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import tempfile
import threading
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
        response_headers: dict[str, str] = {}
        set_cookies: list[str] = []
        for key, value in response_start.get("headers", []):
            k = key.decode("latin-1").lower()
            v = value.decode("latin-1")
            if k == "set-cookie":
                set_cookies.append(v)
            response_headers[k] = v
        return SimpleNamespace(
            status_code=response_start["status"],
            headers=response_headers,
            set_cookies=set_cookies,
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
        self.store.create_dashboard_user(
            username="librarian", password="librarian-test-password", department="circulation"
        )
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

    def test_other_requests_can_progress_during_dashboard_analytics(self):
        for role in ("admin", "librarian"):
            method = f"dashboard_{role}_analytics"
            analytics = getattr(self.store, method)
            progressed = threading.Event()

            async def serve(scope, receive, send):
                loop = asyncio.get_running_loop()

                def slow_analytics(*args, **kwargs):
                    loop.call_soon_threadsafe(progressed.set)
                    self.assertTrue(progressed.wait(2), "analytics blocked the request loop")
                    return analytics(*args, **kwargs)

                with mock.patch.object(self.store, method, slow_analytics):
                    await self.app(scope, receive, send)

            with self.subTest(role=role):
                response = _ASGIClient(serve).request(
                    "GET", f"/dashboard/{role}", headers=self._request_headers(role, f"{role}-test-password"),
                )
                self.assertEqual(response.status_code, 200)
                self.assertTrue(progressed.is_set())

    def test_account_management_audits_successful_mutations(self):
        operator = "audit_admin"
        username = "audit_staff"
        operator_password = "audit-admin-password"
        initial_password = "initial-staff-password"
        new_password = "replacement-staff-password"
        self.store.create_dashboard_user(username=operator, password=operator_password, role="admin")
        headers = {
            **self._request_headers(operator, operator_password),
            "content-type": "application/x-www-form-urlencoded",
            "origin": "https://dashboard.example",
        }
        mutations = (
            ("create", {
                "username": username, "password": initial_password, "department": "circulation",
                "perm": "view_workbench",
            }, "created"),
            (f"{username}/update", {"department": "subject", "perm": "reply_reader"}, "updated"),
            (f"{username}/password", {"new_password": new_password}, "pw-updated"),
        )
        for path, form, result in mutations:
            with self.subTest(path=path):
                response = self.client.request(
                    "POST", f"/dashboard/admin/users/{path}", body=urlencode(form).encode(), headers=headers,
                )
                self.assertEqual(response.status_code, 303)
                self.assertEqual(response.headers["location"], f"/dashboard/admin/users?result={result}")

        logs = self.store.query_system_logs(component="dashboard", q="user.", order="asc")["items"]
        identity = {"operator": operator, "username": username}
        self.assertEqual([(log.event, log.detail) for log in logs], [
            ("user.created", {
                **identity, "role": "librarian", "permissions": ["view_workbench"], "department": "circulation",
            }),
            ("user.updated", {
                **identity, "role": "librarian", "permissions": ["reply_reader"], "department": "subject",
                "is_active": True,
            }),
            ("user.password_reset", identity),
        ])
        for password in (operator_password, initial_password, new_password):
            self.assertNotIn(password, repr(logs))

    def test_account_management_does_not_audit_failed_mutations(self):
        headers = {
            **self._request_headers("admin", "admin-test-password"),
            "content-type": "application/x-www-form-urlencoded",
            "origin": "https://dashboard.example",
        }
        self.store.create_dashboard_user(username="existing_staff", password="staff-password")
        self.store.create_dashboard_user(username="deleted_staff", password="staff-password")
        self.store.delete_dashboard_user("deleted_staff", operator="admin", has_bootstrap_admin=True)
        baseline = self.store.query_system_logs(component="dashboard", q="user.")["total"]
        mutations = (
            ("create", {"username": "existing_staff", "password": "staff-password"}, "duplicate"),
            ("create", {"username": "deleted_staff", "password": "staff-password"}, "duplicate"),
            ("missing_staff/update", {"department": "subject"}, "not-found"),
            ("existing_staff/update", {"department": "invalid"}, "invalid"),
            ("missing_staff/password", {"new_password": "replacement-staff-password"}, "not-found"),
            ("existing_staff/password", {"new_password": "x"}, "invalid"),
        )
        for path, form, result in mutations:
            with self.subTest(path=path):
                response = self.client.request(
                    "POST", f"/dashboard/admin/users/{path}", body=urlencode(form).encode(), headers=headers,
                )
                self.assertEqual(response.status_code, 303)
                self.assertEqual(response.headers["location"], f"/dashboard/admin/users?result={result}")
                self.assertEqual(self.store.query_system_logs(component="dashboard", q="user.")["total"], baseline)

    def test_role_permissions_real_summary_and_cache_headers(self):
        librarian = self.client.request(
            "GET",
            "/dashboard/librarian",
            headers=self._request_headers("librarian", "librarian-test-password"),
        )
        self.assertEqual(librarian.status_code, 200)
        self.assertIn("Reader 50 &lt;script&gt;alert(1)&lt;/script&gt;", librarian.text)
        self.assertNotIn("<script>alert(1)</script>", librarian.text)
        self.assertEqual(librarian.text.count('class="badge teal case-state">未回复'), 50)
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
        self.assertEqual(older.text.count('class="badge teal case-state">未回复'), 1)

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

    def test_fixed_font_url_revalidates_after_rebuild(self):
        font_name = "noto-serif-sc-600-subset.woff2"
        first_bytes = b"wOF2-v1"
        rebuilt_bytes = b"wOF2-v2"
        font_path = Path(self.tempdir.name) / font_name
        font_path.write_bytes(first_bytes)

        with mock.patch.object(
            dashboard_module, "_font_candidates", lambda name: (font_path,)
        ):
            first = self.client.request("GET", f"/dashboard/static/fonts/{font_name}")
            self.assertEqual(first.status_code, 200)
            self.assertEqual(first.headers["cache-control"], "public, no-cache")

            first_stat = font_path.stat()
            font_path.write_bytes(rebuilt_bytes)
            os.utime(
                font_path,
                ns=(first_stat.st_atime_ns, first_stat.st_mtime_ns + 1_000_000_000),
            )
            rebuilt = self.client.request("GET", f"/dashboard/static/fonts/{font_name}")
            self.assertEqual(rebuilt.content, rebuilt_bytes)

    def test_self_hosted_font_route_and_preload(self):
        font_name = "noto-serif-sc-600-subset.woff2"
        font_bytes = b"wOF2\x00\x01\x00\x00fake-font-bytes"
        versioned_name = (
            f"noto-serif-sc-600-subset-{hashlib.sha256(font_bytes).hexdigest()}.woff2"
        )
        font_dir = Path(self.tempdir.name) / "fonts"
        font_dir.mkdir()
        (font_dir / font_name).write_bytes(font_bytes)
        (font_dir / versioned_name).write_bytes(font_bytes)
        stylesheet = Path(self.tempdir.name) / "dashboard.css"
        stylesheet.write_text(
            f'@font-face{{src:url("/dashboard/static/fonts/{versioned_name}")}}',
            encoding="utf-8",
        )

        def fake_candidates(name: str) -> tuple[Path, ...]:
            return (font_dir / name,)

        with (
            mock.patch.object(dashboard_module, "_font_candidates", fake_candidates),
            mock.patch.object(dashboard_module, "_find_stylesheet_path", return_value=stylesheet),
        ):
            font = self.client.request("GET", f"/dashboard/static/fonts/{versioned_name}")
            self.assertEqual(font.status_code, 200)
            self.assertEqual(font.content, font_bytes)
            self.assertEqual(font.headers["content-type"], "font/woff2")
            self.assertEqual(font.headers["cache-control"], "public, max-age=2592000, immutable")
            self.assertEqual(font.headers["x-content-type-options"], "nosniff")
            legacy = self.client.request("GET", f"/dashboard/static/fonts/{font_name}")
            self.assertEqual(legacy.headers["cache-control"], "public, no-cache")

            # Plain HTTP / wrong origin stays gated like the stylesheet route.
            insecure = self.client.request(
                "GET", f"/dashboard/static/fonts/{versioned_name}", scheme="http"
            )
            self.assertEqual(insecure.status_code, 404)

            for bad in (
                "/dashboard/static/fonts/other.woff2",
                "/dashboard/static/fonts/..%2Fdashboard.css",
                "/dashboard/static/fonts/..%2F..%2Fsupport_backend%2Fdashboard.py",
                f"/dashboard/static/fonts/{versioned_name}.bak",
                "/dashboard/static/fonts/../dashboard.css",
            ):
                response = self.client.request("GET", bad)
                self.assertEqual(response.status_code, 404, bad)
                self.assertNotIn("immutable", response.headers.get("cache-control", ""), bad)

            preload = (
                f'<link rel="preload" href="/dashboard/static/fonts/{versioned_name}" '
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
        with (
            mock.patch.object(
                dashboard_module, "_font_candidates", lambda name: (missing_dir / name,)
            ),
            mock.patch.object(
                dashboard_module, "_find_stylesheet_path", return_value=stylesheet
            ),
        ):
            missing = self.client.request("GET", f"/dashboard/static/fonts/{versioned_name}")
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

    def test_admin_triage_reply_shows_full_text_and_recovers_only_unambiguous_history(self):
        prefix = "图书馆开馆时间。" * 20
        self.assertEqual(len(prefix), 160)
        run = dict(batch_id=1, account_id="official-account", reader_id="reader-0",
                   generation=1, clarified_already=False, stage_path="tier2_long")
        self.store.record_triage_run(**run, reply_preview=prefix + "\n新回复 <末段>")
        self.store.record_triage_run(**run, reply_preview=prefix)
        outbound = dict(account_id="official-account", reader_id="reader-0", trigger_kind="tier2_long",
                        trigger_ref_id=1, delivery_mode="shadow", status="shadow")
        for change in ({"reader_id": "reader-1"}, {"account_id": "other"}, {"trigger_ref_id": 2},
                       {"trigger_kind": "staff_dashboard_reply"}, {"now_epoch": 1}):
            self.store.record_outbound_reply(**(outbound | change), content=prefix + "无关回复")
        self.store.record_outbound_reply(**outbound, content=prefix + "历史末段")
        page = self.client.request(
            "GET", "/dashboard/admin", headers=self._request_headers("admin", "admin-test-password")
        )
        self.assertIn(prefix + "\n新回复 &lt;末段&gt;", page.text)
        self.assertIn(prefix + "历史末段", page.text)
        self.assertNotIn("无关回复", page.text)
        self.assertNotIn("reply_preview", self.store.dashboard_admin_analytics()["recent_triage_runs"][0])

        self.store.record_outbound_reply(**outbound, content=prefix + "另一条回复")
        runs = self.store.dashboard_admin_analytics(include_triage_content=True)["recent_triage_runs"]
        self.assertEqual(runs[0]["reply_preview"], prefix)
        self.assertEqual(runs[1]["reply_preview"], prefix + "\n新回复 <末段>")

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
            ("/dashboard/presets", "模板与词库", "script-src 'sha256-"),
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

        # Third filter option: hide_replied hides BOTH auto-replied and manual staff-replied messages
        staff_msg = self.store.ingest_event(
            {
                "transport": "cloud",
                "msg_type": "text",
                "event": "",
                "msg_id": "route-staff-replied",
                "from_user": "o_route_staff_reader",
                "to_user": "library",
                "content": "馆员人工已回复的私信",
                "create_time": "1800000102",
            },
            classify_message(msg_type="text", content="馆员人工已回复的私信"),
            client_ip="",
        )
        self.store.record_outbound_reply(
            account_id="library",
            reader_id="o_route_staff_reader",
            trigger_kind="staff_dashboard_reply",
            trigger_ref_id=staff_msg.seq,
            content="人工回复正文。",
            delivery_mode="direct_https",
            status="sent",
            operator_username="alice",
            now_epoch=1_800_000_120.0,
        )

        # unreplied keeps manual staff-replied message
        frag_still_has_staff = self.client.request(
            "GET",
            "/dashboard/librarian/inbox-fragment?view=inbox&inbox_filter=unreplied",
            headers=self._request_headers("librarian", "librarian-test-password"),
        )
        self.assertEqual(frag_still_has_staff.status_code, 200)
        self.assertIn("馆员人工已回复的私信", frag_still_has_staff.text)

        # hide_replied hides both auto-replied and manual staff-replied messages
        page_hide_replied = self.client.request(
            "GET",
            "/dashboard/librarian?view=inbox&inbox_filter=hide_replied",
            headers=self._request_headers("librarian", "librarian-test-password"),
        )
        self.assertEqual(page_hide_replied.status_code, 200)
        self.assertNotIn("自习室几点开门？", page_hide_replied.text)
        self.assertNotIn("馆员人工已回复的私信", page_hide_replied.text)
        self.assertIn("需要人工查看的未自动回复私信", page_hide_replied.text)
        self.assertIn('data-inbox-filter="hide_replied" aria-current="true"', page_hide_replied.text)
        self.assertNotIn("o_route_", page_hide_replied.text)

        frag_hide_replied = self.client.request(
            "GET",
            "/dashboard/librarian/inbox-fragment?view=inbox&inbox_filter=hide_replied",
            headers=self._request_headers("librarian", "librarian-test-password"),
        )
        self.assertEqual(frag_hide_replied.status_code, 200)
        self.assertNotIn("自习室几点开门？", frag_hide_replied.text)
        self.assertNotIn("馆员人工已回复的私信", frag_hide_replied.text)
        self.assertIn("需要人工查看的未自动回复私信", frag_hide_replied.text)
        self.assertIn('data-inbox-filter="hide_replied" aria-current="true"', frag_hide_replied.text)

        lists_hide_replied = self.client.request(
            "GET",
            "/dashboard/librarian/lists-fragment?view=inbox&only=inbox&inbox_filter=hide_replied",
            headers=self._request_headers("librarian", "librarian-test-password"),
        )
        self.assertEqual(lists_hide_replied.status_code, 200)
        lists_payload = json.loads(lists_hide_replied.text)
        self.assertNotIn("馆员人工已回复的私信", lists_payload["inbox_html"])
        self.assertIn("需要人工查看的未自动回复私信", lists_payload["inbox_html"])

        # Invalid inbox_filter falls back safely to all
        invalid_filter_res = self.client.request(
            "GET",
            "/dashboard/librarian/inbox-fragment?view=inbox&inbox_filter=bogus",
            headers=self._request_headers("librarian", "librarian-test-password"),
        )
        self.assertEqual(invalid_filter_res.status_code, 200)
        self.assertIn('data-inbox-filter="all" aria-current="true"', invalid_filter_res.text)
        self.assertIn("馆员人工已回复的私信", invalid_filter_res.text)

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
        self.assertEqual(res_20.text.count('class="badge teal case-state">未回复'), 20)
        self.assertIn("第 1 / 3 页（共 51 个会话）", res_20.text)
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
        self.assertEqual(res_cookie.text.count('class="badge teal case-state">未回复'), 20)
        self.assertIn('aria-current="true">20</a>', res_cookie.text)

        # 3) Custom page_size=30, inbox_page=2 shows remaining 21 messages
        res_30_p2 = self.client.request(
            "GET",
            "/dashboard/librarian?page_size=30&inbox_page=2",
            headers=self._request_headers("admin", "admin-test-password"),
        )
        self.assertEqual(res_30_p2.status_code, 200)
        self.assertEqual(res_30_p2.text.count('class="badge teal case-state">未回复'), 21)
        self.assertIn("第 2 / 2 页（共 51 个会话）", res_30_p2.text)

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
        self.assertIn("第 2 / 6 页（共 51 个会话）", res_cases_p2.text)

        # 5) Smooth inbox-fragment endpoint also honors page_size & inbox_page
        frag = self.client.request(
            "GET",
            "/dashboard/librarian/inbox-fragment?page_size=20&inbox_page=3",
            headers=self._request_headers("admin", "admin-test-password"),
        )
        self.assertEqual(frag.status_code, 200)
        self.assertIn('data-inbox-count="11"', frag.text)
        self.assertIn('data-inbox-total="51"', frag.text)
        self.assertIn("第 3 / 3 页（共 51 个会话）", frag.text)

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
        self.assertIn("第 1 / 3 页（共 51 个会话）", payload_20["inbox_html"])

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

    def test_focus_case_uses_displayed_department_queue_order(self) -> None:
        self.store.create_dashboard_user(
            username="technology_staff", password="technology-test-password", department="technology"
        )
        cases = []
        for idx in range(7):
            case = self.store.create_staff_case(
                account_id="library",
                reader_id=f"focus-reader-{idx}",
                summary=f"部门定位工单 {idx}",
                case_kind="emergency" if idx < 6 else "staff_todo",
                now_epoch=1_796_100_000.0,
            )
            self.store.transfer_staff_case(
                case.case_id,
                expected_department="circulation",
                target_department="technology",
                actor="librarian",
            )
            cases.append(case)

        headers = self._request_headers("technology_staff", "technology-test-password")
        for case in cases[-2:]:
            with self.subTest(case_kind=case.case_kind):
                response = self.client.request(
                    "GET",
                    f"/dashboard/librarian?view=cases&page_size=5&focus_case={case.case_id}",
                    headers=headers,
                )
                self.assertEqual(response.status_code, 200)
                self.assertIn(f'id="case-{case.case_id}"', response.text)
                self.assertIn("第 2 / 2 页（共 7 条）", response.text)
                self.assertNotIn(f'id="case-{cases[0].case_id}"', response.text)

    def test_repeated_feedback_conversion_sends_only_one_receipt(self) -> None:
        content = "建议周末增加自习座位"
        event = self.store.ingest_event(
            {
                "to_user": "library",
                "from_user": "feedback-reader",
                "msg_type": "text",
                "msg_id": "feedback-conversion-receipt",
                "content": content,
            },
            FilterDecision(category="question", reason="test", normalized_text=content),
        )
        headers = {
            **self._request_headers("librarian", "librarian-test-password"),
            "content-type": "application/x-www-form-urlencoded",
            "origin": "https://dashboard.example",
            "sec-fetch-site": "same-origin",
        }
        path = f"/dashboard/librarian/inbox/{event.seq}/to-feedback"
        with mock.patch.object(self.pipeline, "send_text_fn", return_value={"ok": True}) as send_text:
            first = self.client.request("POST", path, headers=headers, body=b"send_receipt=yes")
            repeated = self.client.request("POST", path, headers=headers, body=b"send_receipt=yes")

        self.assertEqual(first.status_code, 303)
        self.assertIn("result=inbox-to-feedback-sent", first.headers["location"])
        self.assertEqual(repeated.status_code, 303)
        self.assertIn("result=inbox-already-feedback", repeated.headers["location"])
        self.assertEqual(send_text.call_count, 1)
        self.assertEqual([row["content"] for row in self.store.list_feedbacks()], [content])

    def test_replying_to_closed_case_reports_that_it_stays_closed(self) -> None:
        self.store.create_dashboard_user(
            username="case_replier", password="reply-test-password", department="circulation",
            permissions=["view_workbench", "reply_reader"],
        )
        event = self.store.list_librarian_inbox(limit=1)[0]
        case = self.store.create_staff_case(
            account_id="official-account", reader_id="reader-50", summary="已结案工单补充说明",
            source_event_seq=event["seq"],
        )
        self.store.close_staff_case(case.case_id, closed_by="librarian")
        headers = {
            **self._request_headers("case_replier", "reply-test-password"),
            "content-type": "application/x-www-form-urlencoded",
            "origin": "https://dashboard.example",
            "sec-fetch-site": "same-origin",
        }
        with mock.patch.object(self.pipeline, "send_text_fn", return_value={"ok": True}) as send_text:
            case_reply = self.client.request(
                "POST", f"/dashboard/librarian/cases/{case.case_id}/reply",
                headers={**headers, "accept": "application/json"},
                body=urlencode({"reply_text": "case followup", "reader_event_snapshot": event["seq"]}).encode(),
            )
            closed_before_inbox_reply = self.store.get_staff_case_with_messages(case.case_id)
            inbox_reply = self.client.request(
                "POST", f"/dashboard/librarian/inbox/{event['seq']}/reply",
                headers=headers, body=b"reply_text=inbox+followup&view=cases&show=all",
            )

        self.assertEqual(case_reply.status_code, 200)
        self.assertTrue(json.loads(case_reply.text)["ok"])
        self.assertIn("工单仍为「已结案」", json.loads(case_reply.text)["message"])
        self.assertEqual(inbox_reply.status_code, 303)
        page = self.client.request("GET", inbox_reply.headers["location"], headers=headers)
        self.assertEqual(page.status_code, 200)
        self.assertIn("微信回复已发送。", page.text)
        self.assertNotIn("工单仍为「已结案」", page.text)
        self.assertEqual(self.store.get_staff_case_with_messages(case.case_id), closed_before_inbox_reply)
        self.assertEqual(self.store.get_staff_case_target(case.case_id)["status"], "closed")
        self.assertEqual(send_text.call_count, 2)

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

    def test_pass2_focus_case_only_inbox_cookie_path_redirects_batch_cap_lazy_loads_and_js(self) -> None:
        import json as _json
        import re as _re
        import shutil
        import subprocess
        from unittest import mock

        from support_backend.dashboard import (
            _ADMIN_ALLOWLIST_SCRIPT,
            _EVAL_PROGRESS_SCRIPT,
            _LIBRARIAN_RESULT_NOTICES,
            _LIBRARIAN_TABS_SCRIPT,
            _THEME_SWITCH_SCRIPT,
        )
        from support_backend.notifications import NOTIFICATION_SCRIPT
        from support_backend.decision_client import DecisionAnswer
        from support_backend.eval_workspace import EvalWorkspace
        from support_backend.llm_client import UnifiedModelRouter
        from support_backend.model_config import ModelRegistry

        admin_auth = self._request_headers("admin", "admin-test-password")
        lib_auth = self._request_headers("librarian", "librarian-test-password")
        base_post = {
            "content-type": "application/x-www-form-urlencoded",
            "origin": "https://dashboard.example",
            "sec-fetch-site": "same-origin",
        }

        # 1) Unused legacy notice keys removed
        for obsolete in ("replied-closed", "replied-draft", "replied-closed-draft"):
            self.assertNotIn(obsolete, _LIBRARIAN_RESULT_NOTICES)

        # 2) Seed 15 open todo cases -> ?focus_case= for case #12 jumps to page 2 (page_size=10)
        seeded_cases = []
        for idx in range(15):
            seeded_cases.append(
                self.store.create_staff_case(
                    account_id="library",
                    reader_id=f"o_focus_reader_{idx}",
                    summary=f"聚焦翻页工单 #{idx + 1:02d}",
                    latest_message=f"需要定位到第2页 #{idx + 1:02d}",
                    case_kind="staff_todo",
                )
            )
        target_case = seeded_cases[11]  # index 11 -> page 2 when page_size=10
        focus_resp = self.client.request(
            "GET",
            f"/dashboard/librarian?view=cases&page_size=10&focus_case={target_case.case_id}",
            headers=admin_auth,
        )
        self.assertEqual(focus_resp.status_code, 200)
        self.assertIn(f'id="case-{target_case.case_id}"', focus_resp.text)
        self.assertIn("第 2 / 2 页（共 15 条）", focus_resp.text)
        self.assertIn("Path=/dashboard/", focus_resp.headers.get("set-cookie", ""))

        # Explicit cases_page=1 overrides focus_case auto-paging
        explicit_p1 = self.client.request(
            "GET",
            f"/dashboard/librarian?view=cases&page_size=10&cases_page=1&focus_case={target_case.case_id}",
            headers=admin_auth,
        )
        self.assertEqual(explicit_p1.status_code, 200)
        self.assertIn("第 1 / 2 页（共 15 条）", explicit_p1.text)
        self.assertNotIn(f'id="case-{target_case.case_id}"', explicit_p1.text)

        # 3) only=inbox lists-fragment fast path skips queue analytics and sets Path=/dashboard/
        with mock.patch.object(
            self.store,
            "dashboard_librarian_analytics",
            side_effect=AssertionError("queue analytics should not be queried for only=inbox"),
        ):
            only_inbox = self.client.request(
                "GET",
                "/dashboard/librarian/lists-fragment?view=inbox&only=inbox&page_size=20",
                headers=admin_auth,
            )
        self.assertEqual(only_inbox.status_code, 200)
        self.assertIn("Path=/dashboard/", only_inbox.headers.get("set-cookie", ""))
        inbox_payload = _json.loads(only_inbox.text)
        self.assertEqual(inbox_payload["queue_html"], "")
        self.assertIn('data-inbox-count="20"', inbox_payload["inbox_html"])

        # 4) _librarian_dashboard and _admin_dashboard reuse analytics counts without calling get_open_case_counts()
        with mock.patch.object(
            self.store,
            "get_open_case_counts",
            side_effect=AssertionError("duplicate get_open_case_counts query should be avoided"),
        ):
            r_lib = self.client.request("GET", "/dashboard/librarian", headers=admin_auth)
            self.assertEqual(r_lib.status_code, 200)
            self.assertIn('data-initial-open="15"', r_lib.text)
            r_adm = self.client.request("GET", "/dashboard/admin", headers=admin_auth)
            self.assertEqual(r_adm.status_code, 200)
            self.assertIn('data-initial-open="15"', r_adm.text)

        # 5) Case reply & close redirects preserve inbox_filter, cases_page, closed_page, page_size
        close_res = self.client.request(
            "POST",
            f"/dashboard/librarian/cases/{seeded_cases[0].case_id}/close",
            body=urlencode(
                {
                    "confirm": "yes",
                    "resolution_note": "已电话回复",
                    "view": "cases",
                    "show": "all",
                    "inbox_filter": "unreplied",
                    "page_size": "20",
                    "cases_page": "2",
                    "closed_page": "3",
                }
            ).encode(),
            headers={**base_post, **lib_auth},
        )
        self.assertEqual(close_res.status_code, 303)
        close_loc = close_res.headers["location"]
        self.assertIn("view=cases", close_loc)
        self.assertIn("show=all", close_loc)
        self.assertIn("inbox_filter=unreplied", close_loc)
        self.assertIn("page_size=20", close_loc)
        self.assertIn("cases_page=2", close_loc)
        self.assertIn("closed_page=3", close_loc)
        self.assertIn("result=closed", close_loc)

        # Also preserves query params on case reply redirect (quota-blocked path)
        reply_res = self.client.request(
            "POST",
            f"/dashboard/librarian/cases/{seeded_cases[1].case_id}/reply?inbox_filter=unreplied&cases_page=2&closed_page=2",
            body=urlencode({"reply_text": "你好", "view": "all", "reader_event_snapshot": 0}).encode(),
            headers={**base_post, **lib_auth},
        )
        self.assertEqual(reply_res.status_code, 303)
        reply_loc = reply_res.headers["location"]
        self.assertIn("inbox_filter=unreplied", reply_loc)
        self.assertIn("cases_page=2", reply_loc)
        self.assertIn("closed_page=2", reply_loc)

        # POST redirect also preserves inbox_filter=hide_replied
        hide_replied_close_res = self.client.request(
            "POST",
            f"/dashboard/librarian/cases/{seeded_cases[2].case_id}/close",
            body=urlencode(
                {
                    "confirm": "yes",
                    "resolution_note": "已电话回复",
                    "view": "inbox",
                    "inbox_filter": "hide_replied",
                    "page_size": "20",
                }
            ).encode(),
            headers={**base_post, **lib_auth},
        )
        self.assertEqual(hide_replied_close_res.status_code, 303)
        self.assertIn("inbox_filter=hide_replied", hide_replied_close_res.headers["location"])

        # 6) Batch promote staged form accepts >32 KiB payload (up to 128 KiB cap)
        staged_dir = Path(self.tempdir.name) / "articles"
        staged_dir.mkdir(parents=True, exist_ok=True)
        (staged_dir / "valid_doc.md").write_text("---\ntitle: 测试文档\n---\n这里是有效的正文内容。\n", encoding="utf-8")
        self.app.state.article_store = SimpleNamespace(root_dir=staged_dir)
        big_pairs = [("target", "background"), ("tab", "staged")]
        for i in range(180):
            big_pairs.append(("filename", f"staged_doc_{i:03d}_{'中' * 25}.md"))
        big_body = urlencode(big_pairs).encode("utf-8")
        self.assertGreater(len(big_body), 32768)
        self.assertLess(len(big_body), 131072)
        batch_res = self.client.request(
            "POST",
            "/dashboard/admin/rag/staged/promote-batch",
            body=big_body,
            headers={**base_post, **admin_auth},
        )
        self.assertEqual(batch_res.status_code, 303)

        # 7) POST HTML routes emit GET-able current_path in theme switcher hidden next input
        root_dir = Path(__file__).resolve().parents[1]
        ws = EvalWorkspace(
            static_cases_path=root_dir / "data" / "seed-assets" / "eval" / "cases.jsonl",
            runtime_dir=Path(self.tempdir.name) / "eval_rt",
            corpus_dir=root_dir / "rag-poc" / "corpus",
            index_dir=Path(self.tempdir.name) / "no_idx",
            db_path=self.store.db_path,
            env_map={},
        )
        self.app.state.eval_workspace = ws
        reg = ModelRegistry(Path(self.tempdir.name) / "models.json", env={})
        reg.upsert_provider(
            provider_id="p1",
            name="P1",
            protocol="openai_chat",
            base_url="https://api.example.com/v1",
            api_key="sk-test-1234",
            default_timeout_seconds=10.0,
            enabled=True,
        )
        reg.upsert_model(
            {
                "id": "m1",
                "name": "M1",
                "provider_id": "p1",
                "model_name": "gpt-test",
                "capabilities": ["chat"],
                "enabled": True,
            }
        )
        self.app.state.model_registry = reg
        self.app.state.model_router = UnifiedModelRouter(
            reg,
            chat_caller=lambda *a, **kw: "ok",
            systemone_caller=lambda *a, **kw: ({"route": DecisionAnswer(choice="public_qa", confidence=0.9)}, 10),
        )
        dyn_presets = Path(self.tempdir.name) / "presets"
        dyn_presets.mkdir(parents=True, exist_ok=True)
        static_corpus = Path(self.tempdir.name) / "corpus"
        static_corpus.mkdir(parents=True, exist_ok=True)
        (static_corpus / "1. 开放时间.md").write_text(
            '---\nid: "preset_hours"\ntitle: "开放时间"\naliases:\n  - "开馆时间"\napplicability: "查询开馆时间"\n---\n每日 8:00-22:00 开放。\n',
            encoding="utf-8",
        )
        self.app.state.support_responder = SimpleNamespace(
            corpus_dir=static_corpus,
            dynamic_corpus_dir=Path(self.tempdir.name) / "dyn_corpus",
            dynamic_presets_dir=dyn_presets,
            runtime_index_dir=Path(self.tempdir.name) / "rt_idx",
            knowledge_responder=None,
            preset_catalog=None,
        )

        def _extract_theme_next(html_text: str) -> str:
            m = _re.search(
                r'action="/dashboard/theme"[^>]*><input type="hidden" name="next" value="([^"]+)"',
                html_text,
            )
            self.assertIsNotNone(m, "theme switcher next input missing")
            assert m is not None
            return m.group(1).replace("&amp;", "&")

        sb_post = self.client.request(
            "POST",
            "/dashboard/eval/sandbox",
            body=urlencode({"question": "图书续借", "msg_type": "text", "fixture_kind": "none"}).encode(),
            headers={**base_post, **admin_auth},
        )
        self.assertEqual(sb_post.status_code, 200)
        sb_next = _extract_theme_next(sb_post.text)
        self.assertEqual(sb_next, "/dashboard/eval?tab=sandbox")
        self.assertEqual(self.client.request("GET", sb_next, headers=admin_auth).status_code, 200)

        probe_post = self.client.request(
            "POST",
            "/dashboard/admin/models/probe",
            body=urlencode({"model_id": "m1"}).encode(),
            headers={**base_post, **admin_auth},
        )
        self.assertEqual(probe_post.status_code, 200)
        probe_next = _extract_theme_next(probe_post.text)
        self.assertEqual(probe_next, "/dashboard/admin/models")
        self.assertEqual(self.client.request("GET", probe_next, headers=admin_auth).status_code, 200)

        staged_edit_post = self.client.request(
            "POST",
            "/dashboard/admin/rag/staged/edit",
            body=urlencode(
                {
                    "filename": "valid_doc.md",
                    "tab": "staged",
                    "action": "validate",
                    "markdown_content": "---\ntitle: 测试文档\n---\n这里是有效的正文内容。\n",
                }
            ).encode(),
            headers={**base_post, **admin_auth},
        )
        self.assertEqual(staged_edit_post.status_code, 200)
        staged_next = _extract_theme_next(staged_edit_post.text)
        self.assertIn("/dashboard/admin/rag/staged/edit?filename=valid_doc.md", staged_next)
        self.assertEqual(self.client.request("GET", staged_next, headers=admin_auth).status_code, 200)

        preset_edit_post = self.client.request(
            "POST",
            "/dashboard/admin/rag/presets/edit",
            body=urlencode(
                {
                    "preset_id": "preset_hours",
                    "tab": "presets",
                    "action": "validate",
                    "markdown_content": '---\nid: "preset_hours"\ntitle: "开放时间"\naliases:\n  - "开馆时间"\napplicability: "查询开馆时间"\n---\n每日 8:00-22:00 开放。\n',
                }
            ).encode(),
            headers={**base_post, **admin_auth},
        )
        self.assertEqual(preset_edit_post.status_code, 200)
        preset_next = _extract_theme_next(preset_edit_post.text)
        self.assertIn("/dashboard/admin/rag/presets/edit?preset_id=preset_hours", preset_next)
        self.assertEqual(self.client.request("GET", preset_next, headers=admin_auth).status_code, 200)

        # 8) eval_workbench_page lazy-loads active_report on runs only & candidates on candidates only
        ws.reports_dir.mkdir(parents=True, exist_ok=True)
        (ws.reports_dir / "20261201-100000-all-deterministic.json").write_text(
            _json.dumps({"layer": "deterministic", "split": "all", "passed": True, "summary": {}, "results": []}),
            encoding="utf-8",
        )
        ws.candidates_path.parent.mkdir(parents=True, exist_ok=True)
        ws.candidates_path.write_text(
            _json.dumps({"question": "候选测试1"}) + "\n" + _json.dumps({"question": "候选测试2"}) + "\n",
            encoding="utf-8",
        )
        with (
            mock.patch.object(ws, "load_report", side_effect=AssertionError("load_report must not run off runs tab")),
            mock.patch.object(
                ws,
                "load_cached_candidates",
                side_effect=AssertionError("load_cached_candidates must not run off candidates tab"),
            ),
        ):
            r_cases = self.client.request("GET", "/dashboard/eval?tab=cases", headers=admin_auth)
            self.assertEqual(r_cases.status_code, 200)
            self.assertIn('评测报告 <span class="view-tab-count">1</span>', r_cases.text)
            self.assertIn('异常样本 <span class="view-tab-count">2</span>', r_cases.text)
            r_sb = self.client.request("GET", "/dashboard/eval?tab=sandbox", headers=admin_auth)
            self.assertEqual(r_sb.status_code, 200)

        # 9) JS syntax check (node --check) + behavioral Node tests for updated scripts
        import shutil
        import subprocess

        node_bin = shutil.which("node")
        self.assertIsNotNone(node_bin, "node is required to validate inline dashboard JS")
        for label, src in (
            ("_ADMIN_ALLOWLIST_SCRIPT", _ADMIN_ALLOWLIST_SCRIPT),
            ("_LIBRARIAN_TABS_SCRIPT", _LIBRARIAN_TABS_SCRIPT),
            ("_EVAL_PROGRESS_SCRIPT", _EVAL_PROGRESS_SCRIPT),
            ("_THEME_SWITCH_SCRIPT", _THEME_SWITCH_SCRIPT),
            ("NOTIFICATION_SCRIPT", NOTIFICATION_SCRIPT),
        ):
            chk = subprocess.run([node_bin, "--check"], input=src, text=True, capture_output=True)
            self.assertEqual(chk.returncode, 0, msg=f"{label}: {chk.stderr}")

        # Behavioral test: _EVAL_PROGRESS_SCRIPT stops on 401/403/404 and aligns badge tones
        eval_js_harness = r"""
const fs = require('fs');
const src = fs.readFileSync(0, 'utf8');
function runEval(statusCode, payload) {
  let scheduled = 0;
  const feedItems = [];
  function mkEl(tag, attrs) {
    return {
      tag: tag || 'div',
      attributes: Object.assign({}, attrs || {}),
      children: [],
      className: '',
      textContent: '',
      style: { setProperty() {} },
      get firstChild() { return this.children[0] || null; },
      getAttribute(k) { return k in this.attributes ? this.attributes[k] : null; },
      appendChild(c) { this.children.push(c); return c; },
      removeChild(c) { const i = this.children.indexOf(c); if (i >= 0) this.children.splice(i, 1); },
    };
  }
  const feed = mkEl('ul');
  const els = {
    'eval-live-progress': mkEl('div', { 'data-running': '1' }),
    'eval-prog-bar': mkEl('span'),
    'eval-prog-label': mkEl('strong'),
    'eval-prog-time': mkEl('span'),
    'eval-prog-pass': mkEl('span'),
    'eval-prog-fail': mkEl('span'),
    'eval-prog-infra': mkEl('span'),
    'eval-prog-last': mkEl('span'),
    'eval-prog-feed': feed,
  };
  global.document = {
    getElementById(id) { return els[id] || null; },
    createElement(tag) { return mkEl(tag); },
  };
  global.location = { href: '' };
  global.setTimeout = () => { scheduled += 1; return scheduled; };
  global.clearTimeout = () => {};
  global.fetch = () => Promise.resolve({
    ok: statusCode >= 200 && statusCode < 300,
    status: statusCode,
    json: () => Promise.resolve(payload),
  });
  eval(src);
  return (async () => {
    for (let i = 0; i < 10; i++) await Promise.resolve();
    feed.children.forEach((li) => {
      const disclosure = li.firstChild;
      if (disclosure.tag !== 'details' || disclosure.open) throw Error('expected collapsed progress row');
      const badge = disclosure.firstChild.firstChild.firstChild;
      feedItems.push({ cls: badge.className, txt: badge.textContent });
    });
    return { scheduled, feedItems };
  })();
}
(async () => {
  const s401 = await runEval(401, null);
  const s403 = await runEval(403, null);
  const s404 = await runEval(404, null);
  const s200 = await runEval(200, {
    running: true,
    job: {
      completed: 3, total_cases: 10, pct: 30, passed: 1, failed: 1, infra_errors: 1,
      recent_events: [
        { status: 'pass', case_id: 'c1', question: 'q1' },
        { status: 'fail', case_id: 'c2', question: 'q2' },
        { status: 'infra_error', case_id: 'c3', question: 'q3' },
      ],
    },
  });
  console.log(JSON.stringify({ s401, s403, s404, s200 }));
})();
"""
        ev_out = _json.loads(
            subprocess.run(
                [node_bin, "-e", eval_js_harness],
                input=_EVAL_PROGRESS_SCRIPT,
                text=True,
                capture_output=True,
                check=True,
                timeout=10,
            ).stdout
        )
        self.assertEqual(ev_out["s401"]["scheduled"], 0)
        self.assertEqual(ev_out["s403"]["scheduled"], 0)
        self.assertEqual(ev_out["s404"]["scheduled"], 0)
        self.assertEqual(ev_out["s200"]["scheduled"], 1)
        self.assertEqual(
            ev_out["s200"]["feedItems"],
            [
                {"cls": "badge good", "txt": "PASS"},
                {"cls": "badge urgent", "txt": "FAIL"},
                {"cls": "badge ochre", "txt": "INFRA"},
            ],
        )

        # Behavioral test: _THEME_SWITCH_SCRIPT updates theme-color starting from system
        theme_js_harness = r"""
const fs = require('fs');
const src = fs.readFileSync(0, 'utf8');
function mkMeta(attrs) {
  return {
    attributes: Object.assign({}, attrs || {}),
    parentNode: null,
    getAttribute(k) { return k in this.attributes ? this.attributes[k] : null; },
    setAttribute(k, v) { this.attributes[k] = String(v); },
  };
}
const headChildren = [];
const head = {
  appendChild(c) { c.parentNode = head; headChildren.push(c); return c; },
  removeChild(c) { const i = headChildren.indexOf(c); if (i >= 0) headChildren.splice(i, 1); c.parentNode = null; },
};
const csMeta = mkMeta({ name: 'color-scheme', content: 'light dark' });
head.appendChild(csMeta);
head.appendChild(mkMeta({ name: 'theme-color', content: '#f1ede3', media: '(prefers-color-scheme: light)' }));
head.appendChild(mkMeta({ name: 'theme-color', content: '#1a1917', media: '(prefers-color-scheme: dark)' }));
const rootAttrs = { 'data-theme': 'system' };
const formListeners = {};
const btns = ['light', 'dark', 'system'].map((val) => ({
  value: val,
  attrs: { 'aria-pressed': val === 'system' ? 'true' : 'false' },
  addEventListener() {},
  setAttribute(k, v) { this.attrs[k] = String(v); },
}));
const form = {
  action: '/dashboard/theme',
  querySelectorAll() { return btns; },
  querySelector() { return null; },
  addEventListener(ev, fn) { formListeners[ev] = fn; },
};
global.window = { matchMedia: () => ({ matches: false }), fetch: null };
global.document = {
  head,
  documentElement: {
    classList: { add() {}, remove() {} },
    getAttribute(k) { return rootAttrs[k] || null; },
    setAttribute(k, v) { rootAttrs[k] = String(v); },
  },
  querySelector(sel) {
    if (sel === '.theme-switcher') return form;
    if (sel === 'meta[name="color-scheme"]') return csMeta;
    return null;
  },
  querySelectorAll(sel) {
    if (sel === 'meta[name="theme-color"]') {
      return headChildren.filter((m) => m.getAttribute('name') === 'theme-color');
    }
    return [];
  },
  createElement() { return mkMeta(); },
};
global.setTimeout = () => 1;
global.clearTimeout = () => {};
eval(src);
function snapshot() {
  return {
    theme: rootAttrs['data-theme'],
    colorScheme: csMeta.getAttribute('content'),
    themeColors: headChildren
      .filter((m) => m.getAttribute('name') === 'theme-color')
      .map((m) => ({ content: m.getAttribute('content'), media: m.getAttribute('media') })),
  };
}
formListeners.submit({ submitter: { value: 'dark' }, preventDefault() {} });
const afterDark = snapshot();
formListeners.submit({ submitter: { value: 'light' }, preventDefault() {} });
const afterLight = snapshot();
formListeners.submit({ submitter: { value: 'system' }, preventDefault() {} });
const afterSystem = snapshot();
console.log(JSON.stringify({ afterDark, afterLight, afterSystem }));
"""
        th_out = _json.loads(
            subprocess.run(
                [node_bin, "-e", theme_js_harness],
                input=_THEME_SWITCH_SCRIPT,
                text=True,
                capture_output=True,
                check=True,
                timeout=10,
            ).stdout
        )
        self.assertEqual(th_out["afterDark"]["themeColors"], [{"content": "#1a1917", "media": None}])
        self.assertEqual(th_out["afterLight"]["themeColors"], [{"content": "#f1ede3", "media": None}])
        self.assertEqual(len(th_out["afterSystem"]["themeColors"]), 2)

        # Verify _LIBRARIAN_TABS_SCRIPT toggles .urgent-banner and passes only=inbox when view=inbox
        self.assertIn("document.querySelectorAll('.urgent-banner')", _LIBRARIAN_TABS_SCRIPT)
        self.assertIn("fp.set('only','inbox')", _LIBRARIAN_TABS_SCRIPT)

        # Behavioral test: changing page_size on view=inbox marks queueDirty and refreshes queue on tab switch
        queue_dirty_harness = r"""
const fs = require('fs');
const src = fs.readFileSync(0, 'utf8');
const fetched = [];
const replacedUrls = [];
const assignedUrls = [];
const loc = {
  href: 'https://dashboard.example/dashboard/librarian?view=inbox',
  search: '?view=inbox',
  assign(url) { assignedUrls.push(url); },
};
global.location = loc;
global.history = {
  replaceState(_s, _t, url) {
    replacedUrls.push(url);
    const u = new URL(url, loc.href);
    loc.href = u.href;
    loc.search = u.search;
  },
};
function mkEl(attrs) {
  const listeners = {};
  const attrsMap = Object.assign({}, attrs || {});
  const el = {
    hidden: false,
    value: attrsMap.value || '',
    className: '',
    innerHTML: '',
    parentNode: null,
    children: [],
    firstChild: null,
    classList: { toggle() {}, add() {}, remove() {}, contains() { return false; } },
    getAttribute(k) { return k in attrsMap ? attrsMap[k] : null; },
    setAttribute(k, v) { attrsMap[k] = String(v); if (k === 'href') el.href = String(v); },
    removeAttribute(k) { delete attrsMap[k]; },
    hasAttribute(k) { return k in attrsMap; },
    addEventListener(ev, fn) { listeners[ev] = fn; },
    trigger(ev, e) { if (listeners[ev]) listeners[ev](e); },
    appendChild(c) {
      if (c.parentNode) c.parentNode.removeChild(c);
      c.parentNode = el;
      el.children.push(c);
      el.firstChild = el.children[0] || null;
      return c;
    },
    removeChild(c) {
      const i = el.children.indexOf(c);
      if (i >= 0) el.children.splice(i, 1);
      c.parentNode = null;
      el.firstChild = el.children[0] || null;
    },
    contains() { return false; },
    querySelector() { return null; },
    querySelectorAll() { return []; },
  };
  if (attrsMap.href) el.href = attrsMap.href;
  return el;
}
const linkAll = mkEl({ href: '/dashboard/librarian' });
const linkCases = mkEl({ href: '/dashboard/librarian?view=cases' });
const linkInbox = mkEl({ href: '/dashboard/librarian?view=inbox' });
const ps20 = mkEl({ href: '/dashboard/librarian?view=inbox&page_size=20', 'data-page-size': '20' });
ps20.closest = (sel) => (sel === 'a[data-page-size]' ? ps20 : null);
const psInput = mkEl({ value: '50' });
const nav = mkEl();
nav.querySelectorAll = (sel) => (sel === 'a[href]' ? [linkAll, linkCases, linkInbox] : []);
const q = mkEl();
const cl = mkEl();
const fb = mkEl();
const ib = mkEl();
const grid = mkEl();
grid.querySelector = (sel) => {
  if (sel === '.panel--queue-main') return q;
  if (sel === '.panel--recent-closed') return cl;
  return null;
};
const psCtrl = mkEl();
psCtrl.querySelector = () => null;
global.window = {
  fetch(url) {
    fetched.push(url);
    return Promise.resolve({
      ok: true,
      status: 200,
      json: () => Promise.resolve({
        page_size: 20,
        queue_html: '<section class="panel--queue-main"><div>updated-queue-20</div></section>',
        inbox_html: '<section data-inbox-count="20" data-inbox-total="51"><div>updated-inbox-20</div></section>',
      }),
    });
  },
  DOMParser: function() {
    this.parseFromString = (html) => {
      const child = mkEl();
      child.className = 'panel--queue-main';
      child.innerHTML = html;
      child.appendChild(mkEl());
      return { body: { firstElementChild: child } };
    };
  },
};
global.fetch = global.window.fetch;
global.DOMParser = global.window.DOMParser;
global.document = {
  getElementById(id) {
    if (id === 'inbox') return ib;
    if (id === 'feedback') return fb;
    return null;
  },
  querySelector(sel) {
    if (sel === '.view-tabs') return nav;
    if (sel === '.dashboard-grid') return grid;
    if (sel === '.page-size-control') return psCtrl;
    if (sel === '.page-size-input') return psInput;
    return null;
  },
  querySelectorAll(sel) {
    if (sel.indexOf('.view-tabs a[href]') >= 0) return [linkAll, linkCases, linkInbox];
    if (sel.indexOf('.page-size-presets') >= 0) return [ps20];
    return [];
  },
};
global.setTimeout = () => 1;
global.clearTimeout = () => {};
eval(src);
(async () => {
  // 1) Change page_size to 20 while on view=inbox -> fetches only=inbox and marks queueDirty=true
  psCtrl.trigger('click', { target: ps20, button: 0, preventDefault() {} });
  for (let i = 0; i < 8; i++) await Promise.resolve();
  // 2) Switch to view=cases -> clears queueDirty and fetches only=queue with page_size=20
  linkCases.trigger('click', { button: 0, preventDefault() {} });
  for (let i = 0; i < 8; i++) await Promise.resolve();
  // 3) Switch to view=all -> queueDirty is now false, so NO third fetch is issued
  linkAll.trigger('click', { button: 0, preventDefault() {} });
  for (let i = 0; i < 8; i++) await Promise.resolve();
  console.log(JSON.stringify({ fetched, replacedUrls, assignedUrls, qHidden: q.hidden }));
})();
"""
        qd_out = _json.loads(
            subprocess.run(
                [node_bin, "-e", queue_dirty_harness],
                input=_LIBRARIAN_TABS_SCRIPT,
                text=True,
                capture_output=True,
                check=True,
                timeout=10,
            ).stdout
        )
        self.assertEqual(qd_out["assignedUrls"], [])
        self.assertEqual(len(qd_out["fetched"]), 2)
        self.assertIn("only=inbox", qd_out["fetched"][0])
        self.assertIn("page_size=20", qd_out["fetched"][0])
        self.assertIn("only=queue", qd_out["fetched"][1])
        self.assertIn("page_size=20", qd_out["fetched"][1])
        self.assertIn("view=cases", qd_out["fetched"][1])

    def test_explicit_page_size_clears_legacy_dashboard_cookie_path_in_both_routes(self) -> None:
        for path in (
            "/dashboard/librarian?page_size=20",
            "/dashboard/librarian/lists-fragment?page_size=20",
        ):
            with self.subTest(path=path):
                res = self.client.request(
                    "GET",
                    path,
                    headers=self._request_headers("admin", "admin-test-password"),
                )
                self.assertEqual(res.status_code, 200)
                cookies = res.set_cookies
                self.assertTrue(
                    any(
                        c.startswith("library_dashboard_page_size=")
                        and "Path=/dashboard;" in c
                        and ("Max-Age=0" in c or "max-age=0" in c.lower())
                        for c in cookies
                    ),
                    msg=f"expected legacy Path=/dashboard deletion cookie, got {cookies}",
                )
                self.assertTrue(
                    any(
                        c.startswith("library_dashboard_page_size=20;")
                        and "Path=/dashboard/;" in c
                        for c in cookies
                    ),
                    msg=f"expected scoped Path=/dashboard/ cookie, got {cookies}",
                )

    def test_rag_notice_from_params_handles_unicode_digits_and_oversized_ints(self):
        # Superscript "²" has str.isdigit() == True but int("²") raises ValueError;
        # 5000 ASCII digits exceed Python's 4300-digit int conversion limit.
        huge = "9" * 5000
        text_u, kind_u = dashboard_module._rag_notice_from_params(
            {"result": "uploaded", "saved": "²", "skipped": "²"}
        )
        self.assertEqual(kind_u, "success")
        self.assertIn("0 篇", text_u)
        self.assertNotIn("²", text_u)

        text_big, kind_big = dashboard_module._rag_notice_from_params(
            {"result": "uploaded", "saved": huge, "skipped": huge}
        )
        self.assertEqual(kind_big, "success")
        self.assertIn("0 篇", text_big)
        self.assertNotIn("999999", text_big)

        text_warn, kind_warn = dashboard_module._rag_notice_from_params(
            {"result": "uploaded", "saved": "3", "skipped": "2"}
        )
        self.assertEqual(kind_warn, "warn")
        self.assertIn("3 篇", text_warn)
        self.assertIn("跳过 2 个", text_warn)

        for bad in ("²", huge, "1234567890123", "-5", "abc"):
            del_txt, del_kind = dashboard_module._rag_notice_from_params(
                {"result": "batch-deleted", "deleted": bad}
            )
            self.assertEqual(del_kind, "success")
            self.assertIn("0 篇", del_txt)

            for res_key in ("promoted-tier2", "promoted-preset", "promoted-background"):
                p_txt, p_kind = dashboard_module._rag_notice_from_params(
                    {"result": res_key, "promoted": bad}
                )
                self.assertEqual(p_kind, "success")
                self.assertIn("1 篇", p_txt)

        # End-to-end route check: /dashboard/admin/rag does not 500 on superscript or oversized query ints
        resp_unicode = self.client.request(
            "GET",
            "/dashboard/admin/rag?result=uploaded&saved=%C2%B2&skipped=%C2%B2",
            headers=self._request_headers("admin", "admin-test-password"),
        )
        self.assertEqual(resp_unicode.status_code, 200)
        resp_huge = self.client.request(
            "GET",
            f"/dashboard/admin/rag?result=uploaded&saved={huge}&skipped={huge}",
            headers=self._request_headers("admin", "admin-test-password"),
        )
        self.assertEqual(resp_huge.status_code, 200)

    def test_nginx_config_pins_redirect_host_and_rejects_unknown_hosts(self):
        conf_path = Path(__file__).resolve().parents[1] / "deploy" / "nginx-wechat-dev-test.conf"
        text = conf_path.read_text(encoding="utf-8")
        self.assertNotIn("https://$host", text)
        self.assertIn("return 308 https://wechat-dev.997881.xyz$request_uri;", text)
        self.assertIn("return 308 https://wechat-dev.997881.xyz/demo/;", text)
        self.assertIn("listen 80 default_server;", text)
        self.assertIn("listen 443 ssl default_server;", text)
        self.assertIn("server_name _;", text)
        self.assertIn("ssl_reject_handshake on;", text)
        self.assertIn("return 444;", text)

    def test_librarian_workbench_auto_refresh_payload_and_js_runtime(self):
        import json
        import shutil
        import subprocess

        # 1) /dashboard/librarian renders #urgent-banners container and lists-fragment returns urgent_html + open_total
        emg = self.store.create_staff_case(
            account_id="gh_test",
            reader_id="u_emg_auto",
            case_kind="emergency",
            summary="漏水紧急处理",
            latest_message="三楼阅览室漏水了！",
        )
        self.assertGreater(emg.case_id, 0)
        self.store.create_dashboard_user(
            username="circulation_librarian",
            password="librarian-test-password",
            display_name="流通馆员",
            role="librarian",
            department="circulation",
        )
        librarian_headers = self._request_headers("circulation_librarian", "librarian-test-password")
        page_res = self.client.request(
            "GET",
            "/dashboard/librarian",
            headers=librarian_headers,
        )
        self.assertEqual(page_res.status_code, 200)
        self.assertIn('<div id="urgent-banners">', page_res.text)
        self.assertIn("漏水紧急处理", page_res.text)

        frag_res = self.client.request(
            "GET",
            "/dashboard/librarian/lists-fragment",
            headers=librarian_headers,
        )
        self.assertEqual(frag_res.status_code, 200)
        payload = json.loads(frag_res.text)
        self.assertIn("urgent_html", payload)
        self.assertIn("漏水紧急处理", payload["urgent_html"])
        self.assertIsInstance(payload.get("open_total"), int)
        self.assertGreaterEqual(payload["open_total"], 1)

        # 2) Node.js runtime verification of _LIBRARIAN_TABS_SCRIPT auto-refresh behavior
        import shutil
        import subprocess

        node_bin = shutil.which("node")
        if not node_bin:
            self.skipTest("node not available")
        harness = r"""
const fs = require('fs');
const src = fs.readFileSync(0, 'utf8');
const fetched = [];
const timers = [];
let pollIdx = 0;
let queueSwaps = 0;
let inboxSwaps = 0;
let urgentSwaps = 0;
const loc = { href: 'https://dashboard.example/dashboard/librarian', search: '', assign() {} };
global.location = loc;
global.history = { replaceState() {} };
function mkEl(attrs) {
  const listeners = {};
  const attrsMap = Object.assign({}, attrs || {});
  const el = {
    hidden: false,
    value: attrsMap.value || '',
    className: '',
    innerHTML: '',
    textContent: '',
    tagName: (attrsMap.tagName || 'DIV').toUpperCase(),
    parentNode: null,
    children: [],
    firstChild: null,
    classList: { toggle() {}, add() {}, remove() {}, contains() { return false; } },
    getAttribute(k) { return k in attrsMap ? attrsMap[k] : null; },
    setAttribute(k, v) { attrsMap[k] = String(v); if (k === 'href') el.href = String(v); },
    removeAttribute(k) { delete attrsMap[k]; },
    hasAttribute(k) { return k in attrsMap; },
    addEventListener(ev, fn) { (listeners[ev] = listeners[ev] || []).push(fn); },
    trigger(ev, e) { (listeners[ev] || []).forEach(fn => fn(e)); },
    appendChild(c) {
      if (c.parentNode) c.parentNode.removeChild(c);
      c.parentNode = el;
      el.children.push(c);
      el.firstChild = el.children[0] || null;
      return c;
    },
    removeChild(c) {
      const i = el.children.indexOf(c);
      if (i >= 0) el.children.splice(i, 1);
      c.parentNode = null;
      el.firstChild = el.children[0] || null;
    },
    contains() { return false; },
    querySelector() { return null; },
    querySelectorAll() { return []; },
  };
  if (attrsMap.href) el.href = attrsMap.href;
  return el;
}
const casesTabCount = mkEl();
const linkAll = mkEl({ href: '/dashboard/librarian' });
const linkCases = mkEl({ href: '/dashboard/librarian?view=cases' });
const linkInbox = mkEl({ href: '/dashboard/librarian?view=inbox' });
const nav = mkEl();
nav.querySelectorAll = (sel) => (sel === 'a[href]' ? [linkAll, linkCases, linkInbox] : []);
nav.querySelector = (sel) => (sel.indexOf('view=cases') >= 0 ? casesTabCount : null);
const q = mkEl();
let transferOpen = false;
q.querySelector = (sel) => sel === 'details.inbox-action-details[open] form[action$="/transfer"]' && transferOpen ? {} : null;
const origQAppend = q.appendChild.bind(q);
q.appendChild = (c) => { queueSwaps += 1; return origQAppend(c); };
const ib = mkEl();
let inboxModalOpen = false;
ib.querySelector = (sel) => sel === 'dialog.inbox-operation-dialog[open]' && inboxModalOpen ? {} : null;
function disclosures(open) {
  return ['operations-1', 'auto-1'].map(key => {
    const d = mkEl({ 'data-inbox-toggle-key': key });
    d.open = open;
    return d;
  });
}
let inboxDisclosures = disclosures(true);
ib.querySelectorAll = (sel) => {
  if (sel === 'details[data-inbox-toggle-key][open]') return inboxDisclosures.filter(d => d.open);
  if (sel === 'details[data-inbox-toggle-key]') return inboxDisclosures;
  return [];
};
const origIbAppend = ib.appendChild.bind(ib);
ib.appendChild = (c) => { inboxSwaps += 1; inboxDisclosures = disclosures(false); return origIbAppend(c); };
const ubWrap = mkEl();
const origUbAppend = ubWrap.appendChild.bind(ubWrap);
ubWrap.appendChild = (c) => { urgentSwaps += 1; return origUbAppend(c); };
const cl = mkEl();
const fb = mkEl();
const grid = mkEl();
grid.querySelector = (sel) => (sel === '.panel--queue-main' ? q : (sel === '.panel--recent-closed' ? cl : null));
const winListeners = {};
const docListeners = {};
const responses = [
  { open_total: 3, urgent_html: '<section class="urgent-banner">emg-1</section>', queue_html: '<section class="panel--queue-main"><div>q-v1</div></section>', inbox_html: '<section data-inbox-count="1" data-inbox-total="1"><div>i-v1</div></section>' },
  { open_total: 3, urgent_html: '<section class="urgent-banner">emg-1</section>', queue_html: '<section class="panel--queue-main"><div>q-v1</div></section>', inbox_html: '<section data-inbox-count="1" data-inbox-total="1"><div>i-v1</div></section>' },
  { open_total: 4, urgent_html: '<section class="urgent-banner">emg-2</section>', queue_html: '<section class="panel--queue-main"><div>q-v2</div></section>', inbox_html: '<section data-inbox-count="2" data-inbox-total="2"><div>i-v2</div></section>' },
  { open_total: 4, urgent_html: '<section class="urgent-banner">emg-2</section>', queue_html: '<section class="panel--queue-main"><div>q-v3</div></section>', inbox_html: '<section data-inbox-count="3" data-inbox-total="3"><div>i-v3</div></section>' },
  { open_total: 4, urgent_html: '<section class="urgent-banner">emg-2</section>', queue_html: '<section class="panel--queue-main"><div>q-v4</div></section>', inbox_html: '<section data-inbox-count="4" data-inbox-total="4"><div>i-v4</div></section>' },
  { open_total: 4, urgent_html: '<section class="urgent-banner">emg-2</section>', queue_html: '<section class="panel--queue-main"><div>q-v5</div></section>', inbox_html: '<section data-inbox-count="5" data-inbox-total="5"><div>i-v5</div></section>' },
];
global.window = {
  addEventListener(ev, fn) { (winListeners[ev] = winListeners[ev] || []).push(fn); },
  dispatchEvent(ev) { (winListeners[ev.type] || []).forEach(fn => fn(ev)); },
  fetch(url) {
    fetched.push(url);
    const body = responses[Math.min(pollIdx++, responses.length - 1)];
    return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve(body) });
  },
  DOMParser: function() {
    this.parseFromString = (html) => {
      const child = mkEl();
      child.className = 'panel--queue-main';
      child.innerHTML = html;
      child.appendChild(mkEl());
      const body = mkEl();
      body.appendChild(child);
      body.firstElementChild = child;
      return { body };
    };
  },
};
global.fetch = global.window.fetch;
global.DOMParser = global.window.DOMParser;
global.document = {
  hidden: false,
  activeElement: null,
  addEventListener(ev, fn) { (docListeners[ev] = docListeners[ev] || []).push(fn); },
  getElementById(id) {
    if (id === 'inbox') return ib;
    if (id === 'feedback') return fb;
    if (id === 'urgent-banners') return ubWrap;
    return null;
  },
  querySelector(sel) {
    if (sel === '.view-tabs') return nav;
    if (sel === '.dashboard-grid') return grid;
    return null;
  },
  querySelectorAll() { return []; },
};
global.setTimeout = (fn, ms) => { timers.push({ fn, ms }); return timers.length; };
global.clearTimeout = () => {};
eval(src);
(async () => {
  const firstTimer = timers.shift();
  // 1) First 10s tick populates queue, inbox, urgent, and open_total=3
  firstTimer.fn();
  for (let i = 0; i < 8; i++) await Promise.resolve();
  const afterTick1 = { queueSwaps, inboxSwaps, urgentSwaps, openTab: casesTabCount.textContent };

  // 2) Second tick returns identical HTML -> zero extra DOM swaps
  timers.shift().fn();
  for (let i = 0; i < 8; i++) await Promise.resolve();
  const afterTick2 = { queueSwaps, inboxSwaps, urgentSwaps };

  // 3) User starts typing a draft in queue -> queue is busy, inbox is idle; trigger immediate dashboard:new-messages
  const draft = mkEl({ tagName: 'textarea', value: '正在输入回复草稿' });
  q.querySelectorAll = (sel) => (sel.indexOf('textarea') >= 0 ? [draft] : []);
  global.window.dispatchEvent({ type: 'dashboard:new-messages' });
  for (let i = 0; i < 8; i++) await Promise.resolve();
  const afterEvent = { queueSwaps, inboxSwaps, urgentSwaps, openTab: casesTabCount.textContent, disclosuresOpen: inboxDisclosures.every(d => d.open) };

  // An open, untouched transfer form must survive refresh; closing it resumes updates.
  q.querySelectorAll = () => [];
  transferOpen = true;
  global.window.dispatchEvent({ type: 'dashboard:new-messages' });
  for (let i = 0; i < 8; i++) await Promise.resolve();
  const afterOpen = { queueSwaps, inboxSwaps };
  transferOpen = false;
  global.window.dispatchEvent({ type: 'dashboard:new-messages' });
  for (let i = 0; i < 8; i++) await Promise.resolve();
  const afterClose = { queueSwaps, inboxSwaps };
  // A modal opened after the fetch started must also keep its untouched form.
  global.window.dispatchEvent({ type: 'dashboard:new-messages' });
  inboxModalOpen = true;
  for (let i = 0; i < 8; i++) await Promise.resolve();
  const whileInboxOpen = { queueSwaps, inboxSwaps };
  inboxModalOpen = false;
  global.window.dispatchEvent({ type: 'dashboard:new-messages' });
  for (let i = 0; i < 8; i++) await Promise.resolve();
  const afterInboxClose = { queueSwaps, inboxSwaps };
  console.log(JSON.stringify({ delay: firstTimer.ms, afterTick1, afterTick2, afterEvent, afterOpen, afterClose, whileInboxOpen, afterInboxClose }));
})();
"""
        raw = subprocess.run(
            [node_bin, "-e", harness],
            input=dashboard_module._LIBRARIAN_TABS_SCRIPT,
            text=True,
            capture_output=True,
            check=True,
            timeout=10,
        ).stdout
        res_js = json.loads(raw)
        self.assertEqual(res_js["delay"], 10000)
        self.assertEqual(res_js["afterTick1"]["openTab"], "3")
        self.assertGreater(res_js["afterTick1"]["queueSwaps"], 0)
        self.assertGreater(res_js["afterTick1"]["inboxSwaps"], 0)
        self.assertGreater(res_js["afterTick1"]["urgentSwaps"], 0)
        # Identical HTML produced zero DOM swaps on tick 2
        self.assertEqual(res_js["afterTick2"], {
            "queueSwaps": res_js["afterTick1"]["queueSwaps"],
            "inboxSwaps": res_js["afterTick1"]["inboxSwaps"],
            "urgentSwaps": res_js["afterTick1"]["urgentSwaps"],
        })
        # On tick 3 (via dashboard:new-messages), queue was busy (unsaved draft) so queueSwaps stayed unchanged,
        # while inbox and urgent banners updated and open_total refreshed to 4!
        self.assertEqual(res_js["afterEvent"]["queueSwaps"], res_js["afterTick2"]["queueSwaps"])
        self.assertGreater(res_js["afterEvent"]["inboxSwaps"], res_js["afterTick2"]["inboxSwaps"])
        self.assertGreater(res_js["afterEvent"]["urgentSwaps"], res_js["afterTick2"]["urgentSwaps"])
        self.assertEqual(res_js["afterEvent"]["openTab"], "4")
        self.assertTrue(res_js["afterEvent"]["disclosuresOpen"])
        self.assertEqual(res_js["afterOpen"]["queueSwaps"], res_js["afterEvent"]["queueSwaps"])
        self.assertGreater(res_js["afterOpen"]["inboxSwaps"], res_js["afterEvent"]["inboxSwaps"])
        self.assertGreater(res_js["afterClose"]["queueSwaps"], res_js["afterOpen"]["queueSwaps"])
        self.assertGreater(res_js["whileInboxOpen"]["queueSwaps"], res_js["afterClose"]["queueSwaps"])
        self.assertEqual(res_js["whileInboxOpen"]["inboxSwaps"], res_js["afterClose"]["inboxSwaps"])
        self.assertGreater(res_js["afterInboxClose"]["inboxSwaps"], res_js["whileInboxOpen"]["inboxSwaps"])

    def test_unified_soft_nav_csp_rag_tabs_and_swap_behavior(self) -> None:
        headers = self._request_headers("admin", "admin-test-password")
        expected_sha = f"'sha256-{dashboard_module._SOFT_NAV_SCRIPT_SHA256}'"
        for path in (
            "/dashboard/librarian",
            "/dashboard/admin",
            "/dashboard/presets",
            "/dashboard/admin/logs",
            "/dashboard/eval",
            "/dashboard/admin/rag",
            "/dashboard/admin/monitor",
        ):
            with self.subTest(path=path):
                res = self.client.request("GET", path, headers=headers)
                self.assertEqual(res.status_code, 200)
                self.assertIn(expected_sha, res.headers.get("content-security-policy", ""))
                self.assertIn("dashboard:content-swapped", res.text)
                if path == "/dashboard/admin/rag":
                    self.assertIn('class="view-tabs rag-tabs"', res.text)
                    self.assertIn("view-tab-count", res.text)
                if path == "/dashboard/librarian":
                    self.assertIn('<h1 id="page-title" tabindex="-1">待办咨询</h1>', res.text)
                    self.assertIn(".panel--queue-main .case-filter-toggle a[href]", res.text)

        css_res = self.client.request("GET", "/dashboard/static/dashboard.css", headers=headers)
        self.assertEqual(css_res.status_code, 200)
        self.assertIn(".view-swap-loading", css_res.text)
        self.assertIn(".view-swap-enter", css_res.text)

        import json
        import shutil
        import subprocess

        node_bin = shutil.which("node")
        if not node_bin:
            return

        harness = r"""
const fs = require('fs');
const src = fs.readFileSync(0, 'utf8');

function mkClassList(initial) {
  const set = new Set(initial || []);
  return {
    add(...xs) { xs.forEach((x) => set.add(x)); },
    remove(...xs) { xs.forEach((x) => set.delete(x)); },
    toggle(x, force) {
      const on = force === undefined ? !set.has(x) : !!force;
      if (on) set.add(x); else set.delete(x);
      return on;
    },
    contains(x) { return set.has(x); },
  };
}

function mkNode(tag, opts) {
  const o = opts || {};
  const attrs = Object.assign({}, o.attrs || {});
  const node = {
    nodeType: 1,
    tagName: String(tag || 'DIV').toUpperCase(),
    id: o.id || '',
    classList: mkClassList(o.classes),
    children: [],
    parentNode: null,
    innerHTML: o.innerHTML || '',
    href: o.href || '',
    target: '',
    value: o.value || '',
    get firstChild() { return this.children[0] || null; },
    get firstElementChild() { return this.children[0] || null; },
    get nextSibling() {
      if (!this.parentNode) return null;
      const idx = this.parentNode.children.indexOf(this);
      return idx >= 0 && idx + 1 < this.parentNode.children.length ? this.parentNode.children[idx + 1] : null;
    },
    appendChild(c) {
      if (c.parentNode) c.parentNode.removeChild(c);
      c.parentNode = this;
      this.children.push(c);
      return c;
    },
    removeChild(c) {
      const idx = this.children.indexOf(c);
      if (idx >= 0) this.children.splice(idx, 1);
      c.parentNode = null;
      return c;
    },
    getAttribute(k) { return k in attrs ? attrs[k] : null; },
    setAttribute(k, v) { attrs[k] = String(v); },
    removeAttribute(k) { delete attrs[k]; },
    hasAttribute(k) { return k in attrs; },
    matches(sel) {
      if (sel.indexOf('.dashboard-grid') >= 0 && this.classList.contains('dashboard-grid')) return true;
      if (sel.indexOf('form.logs-filter-form') >= 0 && this.classList.contains('logs-filter-form')) return true;
      return false;
    },
    closest(sel) {
      let cur = this;
      while (cur) {
        if (sel.indexOf('.view-tabs a[href]') >= 0 && cur.tagName === 'A' && cur.href && cur.parentNode && cur.parentNode.classList.contains('view-tabs')) return cur;
        if (sel === '.view-tabs,.rag-tabs' && cur.classList.contains('view-tabs')) return cur;
        cur = cur.parentNode;
      }
      return null;
    },
    querySelector(sel) {
      if (sel === '.page-meta') return this.children.find((c) => c.classList.contains('page-meta')) || null;
      return null;
    },
    querySelectorAll(sel) {
      if (sel === 'a[href]') return this.children.filter((c) => c.tagName === 'A' && c.href);
      return [];
    },
  };
  return node;
}

const main = mkNode('main', { id: 'main-content' });
const head = mkNode('section', { classes: ['page-head'] });
const headMeta = mkNode('div', { classes: ['page-meta'], innerHTML: 'snap-1' });
head.appendChild(headMeta);
const nav = mkNode('nav', { classes: ['view-tabs'] });
const tabRuns = mkNode('a', { href: 'https://example.test/dashboard/eval?tab=runs', attrs: { 'aria-current': 'page' } });
const tabCases = mkNode('a', { href: 'https://example.test/dashboard/eval?tab=cases' });
nav.appendChild(tabRuns);
nav.appendChild(tabCases);
const grid = mkNode('div', { classes: ['dashboard-grid'], innerHTML: 'runs-body' });
main.appendChild(head);
main.appendChild(nav);
main.appendChild(grid);

const docListeners = {};
const winListeners = {};
const swappedEvents = [];
const pushedUrls = [];
const fetched = [];

global.location = {
  href: 'https://example.test/dashboard/eval?tab=runs',
  origin: 'https://example.test',
  pathname: '/dashboard/eval',
  search: '?tab=runs',
  hash: '',
  assign(u) { pushedUrls.push('ASSIGN:' + u); },
};
global.history = {
  pushState(_s, _t, u) {
    pushedUrls.push(u);
    const parsed = new URL(u, 'https://example.test');
    global.location.href = parsed.href;
    global.location.pathname = parsed.pathname;
    global.location.search = parsed.search;
  },
};
global.CustomEvent = function CustomEvent(type, init) {
  this.type = type;
  this.detail = init && init.detail;
};
global.AbortController = function AbortController() {
  this.signal = {};
  this.abort = () => {};
};
global.DOMParser = function DOMParser() {
  this.parseFromString = (html) => {
    const nextMain = mkNode('main', { id: 'main-content' });
    const nextHead = mkNode('section', { classes: ['page-head'] });
    nextHead.appendChild(mkNode('div', { classes: ['page-meta'], innerHTML: html.indexOf('cases') >= 0 ? 'snap-2' : 'snap-1' }));
    const nextNav = mkNode('nav', { classes: ['view-tabs'] });
    const nextGrid = mkNode('div', { classes: ['dashboard-grid'], innerHTML: html });
    nextMain.appendChild(nextHead);
    nextMain.appendChild(nextNav);
    nextMain.appendChild(nextGrid);
    return {
      title: html.indexOf('cases') >= 0 ? '评测工作台 · 题库' : '评测工作台',
      getElementById(id) { return id === 'main-content' ? nextMain : null; },
    };
  };
};
global.fetch = (url, opts) => {
  fetched.push({ url, xrw: opts && opts.headers && opts.headers['X-Requested-With'] });
  return Promise.resolve({
    ok: true,
    status: 200,
    url: 'https://example.test' + url,
    text: () => Promise.resolve('BODY:' + url),
  });
};
global.window = {
  fetch: global.fetch,
  DOMParser: global.DOMParser,
  AbortController: global.AbortController,
  addEventListener(ev, fn) { (winListeners[ev] = winListeners[ev] || []).push(fn); },
  dispatchEvent(ev) {
    if (ev && ev.type === 'dashboard:content-swapped') swappedEvents.push(ev.detail.url);
    (winListeners[ev.type] || []).forEach((fn) => fn(ev));
  },
};
global.document = {
  title: '评测工作台',
  getElementById(id) { return id === 'main-content' ? main : null; },
  querySelector() { return null; },
  querySelectorAll() { return []; },
  addEventListener(ev, fn) { (docListeners[ev] = docListeners[ev] || []).push(fn); },
};

eval(src);

(async () => {
  // 1) Click tabCases -> soft swap, optimistic aria-current, page-head preserved
  let prevented = false;
  docListeners.click.forEach((fn) => fn({
    defaultPrevented: false,
    button: 0,
    target: tabCases,
    preventDefault() { prevented = true; },
  }));
  const optimisticCurrent = tabCases.getAttribute('aria-current');
  for (let i = 0; i < 8; i++) await Promise.resolve();
  const headPreserved = main.firstElementChild === head;
  const metaUpdated = headMeta.innerHTML;

  // 2) Navigate back to runs, then click cases again -> served from cache without 3rd fetch
  const runsLink = mkNode('a', { href: 'https://example.test/dashboard/eval?tab=runs' });
  const nav2 = mkNode('nav', { classes: ['view-tabs'] });
  nav2.appendChild(runsLink);
  docListeners.click.forEach((fn) => fn({
    defaultPrevented: false, button: 0, target: runsLink, preventDefault() {},
  }));
  for (let i = 0; i < 8; i++) await Promise.resolve();
  const casesLink2 = mkNode('a', { href: 'https://example.test/dashboard/eval?tab=cases' });
  nav2.appendChild(casesLink2);
  docListeners.click.forEach((fn) => fn({
    defaultPrevented: false, button: 0, target: casesLink2, preventDefault() {},
  }));
  for (let i = 0; i < 8; i++) await Promise.resolve();

  console.log(JSON.stringify({
    prevented,
    optimisticCurrent,
    headPreserved,
    metaUpdated,
    fetched,
    pushedUrls,
    swappedEvents,
    title: global.document.title,
  }));
})();
"""
        raw = subprocess.run(
            [node_bin, "-e", harness],
            input=dashboard_module._SOFT_NAV_SCRIPT,
            text=True,
            capture_output=True,
            check=True,
            timeout=10,
        ).stdout
        out = json.loads(raw)
        self.assertTrue(out["prevented"])
        self.assertEqual(out["optimisticCurrent"], "page")
        self.assertTrue(out["headPreserved"])
        self.assertEqual(out["metaUpdated"], "snap-2")
        self.assertEqual(len(out["fetched"]), 2)
        self.assertEqual(out["fetched"][0]["url"], "/dashboard/eval?tab=cases")
        self.assertEqual(out["fetched"][0]["xrw"], "fetch")
        self.assertEqual(len(out["swappedEvents"]), 3)
        self.assertEqual(out["swappedEvents"][2], "/dashboard/eval?tab=cases")
        self.assertEqual(out["title"], "评测工作台 · 题库")

        feedback_harness = (
            harness.replace("/dashboard/eval", "/dashboard/staff-feedback")
            .replace("?tab=runs", "?status=resolved")
            .replace("?tab=cases", "?status=resolved&page=2")
        )
        feedback = json.loads(subprocess.run(
            [node_bin, "-e", feedback_harness],
            input=dashboard_module._SOFT_NAV_SCRIPT,
            text=True,
            capture_output=True,
            check=True,
            timeout=10,
        ).stdout)
        page_one = "/dashboard/staff-feedback?status=resolved"
        page_two = f"{page_one}&page=2"
        self.assertEqual([r["url"] for r in feedback["fetched"]], [page_two, page_one, page_two])
        self.assertEqual(feedback["swappedEvents"], [page_two, page_one, page_two])

    def test_librarian_script_rebinds_after_soft_nav_from_filtered_views(self) -> None:
        import json
        import shutil
        import subprocess

        node_bin = shutil.which("node")
        if not node_bin:
            self.skipTest("node not available")

        harness = r"""
const fs = require('fs');
const payload = JSON.parse(fs.readFileSync(0, 'utf8'));
const softNavSrc = payload.softNav;
const libSrc = payload.librarian;

function runScenario(startView, preserveFocus) {
  function mkClassList(initial) {
    const set = new Set(initial || []);
    return {
      add(...xs) { xs.forEach((x) => set.add(x)); },
      remove(...xs) { xs.forEach((x) => set.delete(x)); },
      toggle(x, force) {
        const on = force === undefined ? !set.has(x) : !!force;
        if (on) set.add(x); else set.delete(x);
        return on;
      },
      contains(x) { return set.has(x); },
      toArray() { return Array.from(set); },
    };
  }

  function matchesOne(el, rawSel) {
    const s = rawSel.trim();
    if (!s || !el || el.nodeType !== 1) return false;
    if (s.includes(' ')) {
      const parts = s.split(/\s+/);
      if (!matchesOne(el, parts[parts.length - 1])) return false;
      let cur = el.parentNode;
      let idx = parts.length - 2;
      while (cur && idx >= 0) {
        if (matchesOne(cur, parts[idx])) idx -= 1;
        cur = cur.parentNode;
      }
      return idx < 0;
    }
    const attrRe = /\[([^\]=^$*]+)(?:([*^$]?=)"?([^"\]]*)"?)?\]/g;
    let m;
    while ((m = attrRe.exec(s)) !== null) {
      const k = m[1];
      const op = m[2];
      const expected = m[3];
      const val = el.getAttribute(k);
      if (op === undefined) {
        if (!el.hasAttribute(k) && !(k === 'href' && el.href)) return false;
      } else if (op === '=') {
        if (val !== expected) return false;
      } else if (op === '*=') {
        if (!String(val || el.href || '').includes(expected)) return false;
      } else if (op === '^=') {
        if (!String(val || el.id || '').startsWith(expected)) return false;
      }
    }
    const base = s.replace(/\[[^\]]*\]/g, '');
    const idMatch = base.match(/#([a-zA-Z0-9_-]+)/);
    if (idMatch && el.id !== idMatch[1]) return false;
    const classes = [];
    const clsRe = /\.([a-zA-Z0-9_-]+)/g;
    while ((m = clsRe.exec(base)) !== null) classes.push(m[1]);
    for (const c of classes) {
      if (!el.classList.contains(c)) return false;
    }
    const tagMatch = base.match(/^([a-zA-Z0-9_-]+)/);
    if (tagMatch && el.tagName !== tagMatch[1].toUpperCase()) return false;
    return true;
  }

  function matchesSel(el, sel) {
    return String(sel || '').split(',').some((part) => matchesOne(el, part));
  }

  function mkNode(tag, opts) {
    const o = opts || {};
    const attrs = Object.assign({}, o.attrs || {});
    const listeners = {};
    const cl = mkClassList(o.classes || (o.className ? String(o.className).split(/\s+/).filter(Boolean) : []));
    const node = {
      nodeType: 1,
      tagName: String(tag || 'DIV').toUpperCase(),
      id: o.id || '',
      classList: cl,
      get className() { return cl.toArray().join(' '); },
      set className(v) {
        cl.toArray().forEach((x) => cl.remove(x));
        String(v || '').split(/\s+/).filter(Boolean).forEach((x) => cl.add(x));
      },
      children: [],
      parentNode: null,
      innerHTML: o.innerHTML || '',
      textContent: o.textContent || '',
      href: o.href || attrs.href || '',
      target: '',
      value: o.value || '',
      hidden: !!o.hidden,
      open: !!o.open,
      focused: false,
      offsetWidth: 1,
      get firstChild() { return this.children[0] || null; },
      get firstElementChild() { return this.children[0] || null; },
      get nextSibling() {
        if (!this.parentNode) return null;
        const idx = this.parentNode.children.indexOf(this);
        return idx >= 0 && idx + 1 < this.parentNode.children.length ? this.parentNode.children[idx + 1] : null;
      },
      appendChild(c) {
        if (c.parentNode) c.parentNode.removeChild(c);
        c.parentNode = this;
        this.children.push(c);
        return c;
      },
      removeChild(c) {
        const idx = this.children.indexOf(c);
        if (idx >= 0) this.children.splice(idx, 1);
        c.parentNode = null;
        if (c.contains(document.activeElement)) document.activeElement = document.body;
        return c;
      },
      getAttribute(k) {
        if (k === 'href' && this.href && !(k in attrs)) return this.href;
        if (k === 'id' && this.id && !(k in attrs)) return this.id;
        return k in attrs ? attrs[k] : null;
      },
      setAttribute(k, v) {
        attrs[k] = String(v);
        if (k === 'href') this.href = String(v);
        if (k === 'id') this.id = String(v);
      },
      removeAttribute(k) { delete attrs[k]; },
      hasAttribute(k) { return k in attrs || (k === 'href' && !!this.href); },
      addEventListener(ev, fn) { (listeners[ev] = listeners[ev] || []).push(fn); },
      _fire(ev, e) { (listeners[ev] || []).forEach((fn) => fn(e)); },
      contains(target) {
        if (target === this) return true;
        return this.children.some((c) => c.contains(target));
      },
      matches(sel) { return matchesSel(this, sel); },
      closest(sel) {
        let cur = this;
        while (cur) {
          if (matchesSel(cur, sel)) return cur;
          cur = cur.parentNode;
        }
        return null;
      },
      querySelector(sel) {
        for (const c of this.children) {
          if (matchesSel(c, sel)) return c;
          const hit = c.querySelector(sel);
          if (hit) return hit;
        }
        return null;
      },
      querySelectorAll(sel) {
        const out = [];
        (function walk(n) {
          for (const c of n.children) {
            if (matchesSel(c, sel)) out.push(c);
            walk(c);
          }
        })(this);
        return out;
      },
      focus() {
        this.focused = true;
        document.activeElement = this;
        (docListeners.focusin || []).forEach((fn) => fn({ type: 'focusin', target: this }));
      },
      showModal() { this.open = true; },
      close() { this.open = false; this._fire('close', {}); },
      scrollIntoView() {},
    };
    if (o.href) attrs.href = o.href;
    return node;
  }

  function buildWorkbenchMain(view, marker) {
    const main = mkNode('main', { id: 'main-content' });
    const head = mkNode('section', { classes: ['page-head'] });
    head.appendChild(mkNode('h1', { id: 'page-title', attrs: { tabindex: '-1' } }));
    head.appendChild(mkNode('div', { classes: ['page-meta'], innerHTML: 'meta-' + view }));
    main.appendChild(head);

    const ubWrap = mkNode('div', { id: 'urgent-banners', hidden: !(view === 'all' || view === 'cases') });
    main.appendChild(ubWrap);

    const bar = mkNode('div', { classes: ['workbench-bar'] });
    const nav = mkNode('nav', { classes: ['view-tabs'] });
    const aAll = mkNode('a', { href: 'https://example.test/dashboard/librarian', attrs: view === 'all' ? { 'aria-current': 'page' } : {} });
    const aCases = mkNode('a', { href: 'https://example.test/dashboard/librarian?view=cases', attrs: view === 'cases' ? { 'aria-current': 'page' } : {} });
    aCases.appendChild(mkNode('span', { classes: ['view-tab-count'], textContent: '1' }));
    const aInbox = mkNode('a', { href: 'https://example.test/dashboard/librarian?view=inbox', attrs: view === 'inbox' ? { 'aria-current': 'page' } : {} });
    aInbox.appendChild(mkNode('span', { classes: ['view-tab-count'], textContent: '2' }));
    const aFb = mkNode('a', { href: 'https://example.test/dashboard/librarian?view=feedback', attrs: view === 'feedback' ? { 'aria-current': 'page' } : {} });
    nav.appendChild(aAll);
    nav.appendChild(aCases);
    nav.appendChild(aInbox);
    nav.appendChild(aFb);
    bar.appendChild(nav);

    const psCtrl = mkNode('div', { classes: ['page-size-control'] });
    const psPresets = mkNode('div', { classes: ['page-size-presets'] });
    const ps20 = mkNode('a', { href: 'https://example.test/dashboard/librarian?view=' + view + '&page_size=20', attrs: { 'data-page-size': '20' } });
    psPresets.appendChild(ps20);
    psCtrl.appendChild(psPresets);
    const psInput = mkNode('input', { classes: ['page-size-input'], value: '50' });
    psCtrl.appendChild(psInput);
    bar.appendChild(psCtrl);
    main.appendChild(bar);

    const grid = mkNode('div', { classes: view === 'all' ? ['dashboard-grid', 'dashboard-grid--workbench'] : ['dashboard-grid'] });
    if (view === 'all' || view === 'cases') {
      const q = mkNode('section', { classes: ['panel', 'panel--queue-main'] });
      const togWrap = mkNode('div', { classes: ['case-filter-toggle'] });
      togWrap.appendChild(mkNode('a', { href: 'https://example.test/dashboard/librarian?view=' + view + '&show=all', textContent: '显示全部' }));
      q.appendChild(togWrap);
      q.appendChild(mkNode('div', { classes: ['queue-marker'], textContent: marker || ('q-' + view) }));
      grid.appendChild(q);
    }
    if (view === 'all' || view === 'inbox') {
      const ib = mkNode('div', { id: 'inbox', innerHTML: '<section data-inbox-count="2" data-inbox-total="2">init</section>' });
      const sec = mkNode('section', { attrs: { 'data-inbox-count': '2', 'data-inbox-total': '2' } });
      const li = mkNode('li', { classes: ['case-row', 'case-row--compact'], attrs: { 'data-inbox-seq': '42' } });
      const histBtn = mkNode('button', { attrs: { 'data-inbox-history-seq': '42' }, textContent: '查看历史' });
      const autoCard = mkNode('div', { classes: ['inbox-auto-reply'] });
      autoCard.appendChild(mkNode('div', { classes: ['inbox-auto-reply-body'], textContent: '影子回复草稿内容' }));
      autoCard.appendChild(mkNode('button', { attrs: { 'data-fill-shadow': '1' }, textContent: '填入回复框' }));
      li.appendChild(histBtn);
      li.appendChild(autoCard);
      sec.appendChild(li);
      ib.appendChild(sec);
      grid.appendChild(ib);
    }
    if (view === 'all' || view === 'feedback') {
      grid.appendChild(mkNode('section', { id: 'feedback' }));
    }
    if (view === 'all' || view === 'cases') {
      grid.appendChild(mkNode('section', { classes: ['panel--recent-closed'] }));
    }
    main.appendChild(grid);
    return main;
  }

  const body = mkNode('body');
  const rootMain = buildWorkbenchMain(startView, 'initial-' + startView);
  body.appendChild(rootMain);

  const docListeners = {};
  const winListeners = {};
  const fetched = [];
  const swappedUrls = [];
  let abortedCount = 0;

  function dispatchBubbleClick(target, detail = 1) {
    const ev = {
      type: 'click',
      target,
      button: 0,
      detail,
      metaKey: false,
      ctrlKey: false,
      shiftKey: false,
      altKey: false,
      defaultPrevented: false,
      preventDefault() { this.defaultPrevented = true; },
      stopPropagation() { this._stopped = true; },
    };
    let cur = target;
    while (cur && !ev._stopped) {
      cur._fire('click', ev);
      cur = cur.parentNode;
    }
    if (!ev._stopped) {
      (docListeners.click || []).forEach((fn) => fn(ev));
    }
    return ev;
  }

  const startUrl = startView === 'all'
    ? 'https://example.test/dashboard/librarian'
    : 'https://example.test/dashboard/librarian?view=' + startView;
  global.location = {
    href: startUrl,
    origin: 'https://example.test',
    pathname: '/dashboard/librarian',
    search: startView === 'all' ? '' : '?view=' + startView,
    hash: '',
    assign(u) { fetched.push('ASSIGN:' + u); },
  };
  global.history = {
    pushState(_s, _t, u) {
      const parsed = new URL(u, 'https://example.test');
      global.location.href = parsed.href;
      global.location.pathname = parsed.pathname;
      global.location.search = parsed.search;
    },
    replaceState(_s, _t, u) {
      const parsed = new URL(u, 'https://example.test');
      global.location.href = parsed.href;
      global.location.pathname = parsed.pathname;
      global.location.search = parsed.search;
    },
  };
  global.CustomEvent = function CustomEvent(type, init) {
    this.type = type;
    this.detail = init && init.detail;
  };
  global.AbortController = function AbortController() {
    this.signal = { aborted: false };
    this.abort = () => {
      if (!this.signal.aborted) {
        this.signal.aborted = true;
        abortedCount += 1;
      }
    };
  };
  global.DOMParser = function DOMParser() {
    this.parseFromString = (html) => {
      if (html.startsWith('PAGE:')) {
        const v = html.slice(5);
        const nextMain = buildWorkbenchMain(v, 'swapped-' + v);
        return {
          title: '待办咨询 · ' + v,
          getElementById(id) { return id === 'main-content' ? nextMain : null; },
        };
      }
      const fragBody = mkNode('body');
      const child = mkNode('section', {
        classes: html.includes('panel--queue-main') ? ['panel', 'panel--queue-main'] : [],
        attrs: html.includes('data-inbox-count') ? { 'data-inbox-count': '5', 'data-inbox-total': '5' } : {},
      });
      child.appendChild(mkNode('div', { classes: ['live-updated'], textContent: html }));
      fragBody.appendChild(child);
      return { body: fragBody };
    };
  };

  let holdPendingAutoResolve = null;
  let fragSeq = 0;
  global.fetch = (url, opts) => {
    fetched.push(url);
    if (url.startsWith('/dashboard/librarian/inbox/42/history')) {
      return Promise.resolve({
        ok: true,
        status: 200,
        json: () => Promise.resolve({
          seq: 42,
          topic_kind: 'single',
          topic_label: '新话题',
          is_new_topic: true,
          summary_text: '共 1 条',
          case: null,
          items: [{ role: 'reader', role_label: '读者', content: 'Swapped inbox history ok', time_short: '12-05 21:00', is_current: true }],
          reply: { permitted: true, can_reply: true, remaining_quota: 5, action: '/dashboard/librarian/inbox/42/reply' },
        }),
      });
    }
    if (url.startsWith('/dashboard/librarian/lists-fragment')) {
      fragSeq += 1;
      const myFragSeq = fragSeq;
      const makeResp = () => ({
        ok: true,
        status: 200,
        json: () => Promise.resolve({
          open_total: 7,
          urgent_html: '<section class="urgent-banner">urgent-live-' + myFragSeq + '</section>',
          queue_html: '<section class="panel--queue-main">queue-live-' + myFragSeq + ':' + url + '</section>',
          inbox_html: '<section data-inbox-count="5" data-inbox-total="5">inbox-live-' + myFragSeq + ':' + url + '</section>',
        }),
      });
      if (holdPendingAutoResolve === 'ARMED') {
        return new Promise((resolve) => {
          holdPendingAutoResolve = () => resolve(makeResp());
        });
      }
      return Promise.resolve(makeResp());
    }
    const parsed = new URL(url, 'https://example.test');
    const v = parsed.searchParams.get('view') || 'all';
    return Promise.resolve({
      ok: true,
      status: 200,
      url: parsed.href,
      text: () => Promise.resolve('PAGE:' + v),
    });
  };

  global.window = {
    fetch: global.fetch,
    DOMParser: global.DOMParser,
    AbortController: global.AbortController,
    addEventListener(ev, fn) { (winListeners[ev] = winListeners[ev] || []).push(fn); },
    dispatchEvent(ev) {
      if (ev && ev.type === 'dashboard:content-swapped') swappedUrls.push(ev.detail.url);
      (winListeners[ev.type] || []).forEach((fn) => fn(ev));
    },
  };
  global.document = {
    title: '待办咨询',
    hidden: false,
    activeElement: null,
    body,
    contains(n) { return body.contains(n); },
    createElement(tag) { return mkNode(tag); },
    getElementById(id) {
      if (id === 'main-content') return rootMain;
      return body.querySelector('#' + id);
    },
    querySelector(sel) { return body.querySelector(sel); },
    querySelectorAll(sel) { return body.querySelectorAll(sel); },
    addEventListener(ev, fn) { (docListeners[ev] = docListeners[ev] || []).push(fn); },
  };
  global.setTimeout = () => 1;
  global.clearTimeout = () => {};

  // Load in exact HTML page order: _SOFT_NAV_SCRIPT then _LIBRARIAN_TABS_SCRIPT
  eval(softNavSrc);
  eval(libSrc);

  async function flush() {
    for (let i = 0; i < 12; i++) await Promise.resolve();
  }

  return (async () => {
    if (startView === 'cases') {
      // Arm an in-flight autoRefresh on view=cases before switching tabs
      holdPendingAutoResolve = 'ARMED';
      global.window.dispatchEvent({ type: 'dashboard:new-messages' });
      const resolveStaleAuto = typeof holdPendingAutoResolve === 'function' ? holdPendingAutoResolve : null;
      holdPendingAutoResolve = null;

      // 1) Activate "读者私信" with the keyboard and switch to view=inbox.
      const inboxTab = rootMain.querySelector('.view-tabs a[href*="view=inbox"]');
      inboxTab.focus();
      dispatchBubbleClick(inboxTab, 0);
      const focusDuringNav = preserveFocus ? mkNode('button') : null;
      if (focusDuringNav) { body.appendChild(focusDuringNav); focusDuringNav.focus(); }
      await flush();
      const headingFocused = document.activeElement === rootMain.querySelector('#page-title');
      const asyncFocusPreserved = !!focusDuringNav && document.activeElement === focusDuringNav;

      // Resolve stale pre-swap autoRefresh response; it must NOT clobber new view or leave autoInFlight stuck
      if (resolveStaleAuto) {
        resolveStaleAuto();
        await flush();
      }

      // 2) Click button[data-inbox-history-seq="42"] on newly swapped #inbox
      const histBtn = rootMain.querySelector('#inbox button[data-inbox-history-seq="42"]');
      dispatchBubbleClick(histBtn);
      await flush();
      const histDlg = body.querySelector('#inbox-history-dialog');
      const histBody = histDlg ? histDlg.querySelector('.inbox-history-item-body') : null;
      const historyDlgOpen = !!(histDlg && histDlg.open);
      const historyText = histBody ? histBody.textContent : '';

      // 3) Filling a shadow draft reopens the same conversation after soft navigation.
      histDlg.close();
      const fillBtn = rootMain.querySelector('#inbox button[data-fill-shadow]');
      dispatchBubbleClick(fillBtn);
      await flush();
      const replyTa = histDlg.querySelector('textarea[name="reply_text"]');
      const shadowVal = replyTa.value;
      const shadowOpen = histDlg.open;
      const shadowFocused = replyTa.focused;
      histDlg.close();
      // A dismissed shadow draft must not block later inbox refresh.
      global.window.dispatchEvent({ type: 'dashboard:new-messages' });
      await flush();
      const liveInboxMarker = rootMain.querySelector('#inbox .live-updated');

      // 4) Switch to "全部视图" -> soft-nav swaps all panels, closes open history dialog, then instant tab toggle requires 0 fetches
      const allTab = rootMain.querySelector('.view-tabs a[href]');
      dispatchBubbleClick(allTab);
      await flush();
      const historyDlgClosedOnSwap = !!(histDlg && !histDlg.open);
      const fetchesBeforeInstantToggle = fetched.length;
      const casesTabOnAll = rootMain.querySelector('.view-tabs a[href*="view=cases"]');
      dispatchBubbleClick(casesTabOnAll);
      await flush();
      const instantToggleNoFetch = fetched.length === fetchesBeforeInstantToggle;
      const ibAfterInstant = rootMain.querySelector('#inbox');
      const inboxHiddenAfterInstantToggle = !!(ibAfterInstant && ibAfterInstant.hidden);

      return {
        swappedUrls,
        abortedCount,
        headingFocused,
        asyncFocusPreserved,
        historyFetchTriggered: fetched.some((u) => u === '/dashboard/librarian/inbox/42/history?scope=session'),
        historyDlgOpen,
        historyDlgClosedOnSwap,
        historyText,
        shadowVal,
        shadowOpen,
        shadowFocused,
        liveInboxUpdated: !!(liveInboxMarker && liveInboxMarker.textContent.includes('only=inbox')),
        instantToggleNoFetch,
        inboxHiddenAfterInstantToggle,
      };
    }

    // Symmetrical scenario: start on view=inbox -> click "待办工单" (view=cases)
    const casesTab = rootMain.querySelector('.view-tabs a[href*="view=cases"]');
    dispatchBubbleClick(casesTab);
    await flush();

    // Clicking .case-filter-toggle on swapped view=cases triggers lists-fragment with show=all&only=queue
    const showAllLink = rootMain.querySelector('.panel--queue-main .case-filter-toggle a[href]');
    dispatchBubbleClick(showAllLink);
    await flush();

    // autoRefresh on swapped view=cases updates queue, urgent banners, and open cases tab count
    const autoBefore = fetched.length;
    global.window.dispatchEvent({ type: 'dashboard:new-messages' });
    await flush();
    const autoUrls = fetched.slice(autoBefore);
    const liveQueueMarker = rootMain.querySelector('.panel--queue-main .live-updated');
    const liveUrgentMarker = rootMain.querySelector('#urgent-banners .live-updated');
    const openCountAfterAuto = rootMain.querySelector('.view-tabs a[href*="view=cases"] .view-tab-count').textContent;

    // Clicking page-size=20 on swapped view=cases triggers lists-fragment with page_size=20
    const ps20 = rootMain.querySelector('.page-size-control a[data-page-size="20"]');
    dispatchBubbleClick(ps20);
    await flush();

    return {
      swappedUrls,
      liveQueueUpdated: !!(liveQueueMarker && liveQueueMarker.textContent.includes('only=queue')),
      liveUrgentUpdated: !!(liveUrgentMarker && liveUrgentMarker.textContent.includes('urgent-live')),
      openCountAfterAuto,
      caseFilterFetched: fetched.some((u) => u.includes('/dashboard/librarian/lists-fragment') && u.includes('show=all') && u.includes('only=queue')),
      pageSizeFetched: fetched.some((u) => u.includes('/dashboard/librarian/lists-fragment') && u.includes('page_size=20')),
      autoRefreshCount: autoUrls.filter((u) => u.includes('/dashboard/librarian/lists-fragment') && u.includes('only=queue')).length,
    };
  })();
}

(async () => {
  const fromCases = await runScenario('cases');
  const focusPreserved = await runScenario('cases', true);
  const fromInbox = await runScenario('inbox');
  console.log(JSON.stringify({ fromCases, focusPreserved, fromInbox }));
})();
"""
        raw = subprocess.run(
            [node_bin, "-e", harness],
            input=json.dumps(
                {
                    "softNav": dashboard_module._SOFT_NAV_SCRIPT,
                    "librarian": dashboard_module._LIBRARIAN_TABS_SCRIPT,
                }
            ),
            text=True,
            capture_output=True,
            check=True,
            timeout=10,
        ).stdout
        out = json.loads(raw)

        from_cases = out["fromCases"]
        self.assertEqual(
            from_cases["swappedUrls"],
            ["/dashboard/librarian?view=inbox", "/dashboard/librarian"],
        )
        self.assertGreaterEqual(from_cases["abortedCount"], 1)
        self.assertTrue(from_cases["headingFocused"])
        self.assertTrue(out["focusPreserved"]["asyncFocusPreserved"])
        self.assertTrue(from_cases["historyFetchTriggered"])
        self.assertTrue(from_cases["historyDlgOpen"])
        self.assertTrue(from_cases["historyDlgClosedOnSwap"])
        self.assertEqual(from_cases["historyText"], "Swapped inbox history ok")
        self.assertEqual(from_cases["shadowVal"], "影子回复草稿内容")
        self.assertTrue(from_cases["shadowOpen"])
        self.assertTrue(from_cases["shadowFocused"])
        self.assertTrue(from_cases["liveInboxUpdated"])
        self.assertTrue(from_cases["instantToggleNoFetch"])
        self.assertTrue(from_cases["inboxHiddenAfterInstantToggle"])

        from_inbox = out["fromInbox"]
        self.assertEqual(from_inbox["swappedUrls"], ["/dashboard/librarian?view=cases"])
        self.assertTrue(from_inbox["liveQueueUpdated"])
        self.assertTrue(from_inbox["liveUrgentUpdated"])
        self.assertEqual(from_inbox["openCountAfterAuto"], "7")
        self.assertTrue(from_inbox["caseFilterFetched"])
        self.assertTrue(from_inbox["pageSizeFetched"])
        self.assertEqual(from_inbox["autoRefreshCount"], 1)


if __name__ == "__main__":
    unittest.main()
