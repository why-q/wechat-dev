"""End-to-end route tests for Step 5: Session/RBAC auth, direct staff replies, and dual-reviewed presets."""

from __future__ import annotations

import asyncio
import base64
import json
import re
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlencode, urlsplit

from fastapi import FastAPI

from support_backend import (
    PresetCatalog,
    SupportPipeline,
    SupportResponder,
    SupportStore,
)
from support_backend.dashboard import create_dashboard_router
from support_backend.filters import FilterDecision, classify_message

try:
    from tests.test_dashboard_rag import _editor_revision
except ImportError:
    from test_dashboard_rag import _editor_revision


class _CookieASGIClient:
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
        client_ip: str = "127.0.0.1",
    ) -> SimpleNamespace:
        parsed = urlsplit(target)
        path = parsed.path or "/"
        raw_headers = [(b"host", b"dashboard.example")]
        raw_headers.extend(
            (name.lower().encode("ascii"), value.encode("utf-8"))
            for name, value in (headers or {}).items()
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
            "client": (client_ip, 12345),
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
        raw_hdrs = response_start.get("headers", [])
        response_headers: dict[str, str] = {}
        set_cookies: list[str] = []
        for k, v in raw_hdrs:
            key = k.decode("latin-1").lower()
            val = v.decode("latin-1")
            if key == "set-cookie":
                set_cookies.append(val)
            response_headers[key] = val
        return SimpleNamespace(
            status_code=response_start["status"],
            headers=response_headers,
            set_cookies=set_cookies,
            text=response_body.decode("utf-8"),
        )


def _extract_cookie(set_cookies: list[str], name: str) -> str:
    prefix = f"{name}="
    for raw in set_cookies:
        if raw.startswith(prefix):
            return raw.split(";", 1)[0]
    return ""


class Step5EndToEndRouteTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name)
        self.static_corpus = self.root / "static_corpus"
        self.dynamic_presets = self.root / "dynamic_presets"
        self.static_corpus.mkdir()
        (self.static_corpus / "1. 开馆时间.md").write_text(
            '---\nid: "preset_hours"\ntitle: "开馆时间"\naliases:\n  - "开馆时间"\napplicability: "查询开馆时间。"\n---\n每日 08:00-22:30 开放。\n',
            encoding="utf-8",
        )

        self.now = [1_800_000_000.0]
        self.store = SupportStore(self.root / "support.db", clock=lambda: self.now[0])
        self.sent_messages: list[tuple[str, str]] = []
        self.send_should_fail = False

        def fake_send(to_user: str, content: str) -> dict[str, object]:
            if self.send_should_fail:
                return {"ok": False, "errcode": 45015, "errmsg": "response time out", "duration_ms": 12}
            self.sent_messages.append((to_user, content))
            return {"ok": True, "errcode": 0, "errmsg": "ok", "duration_ms": 15}

        self.catalog = PresetCatalog.from_corpus_dirs(self.static_corpus, self.dynamic_presets)
        self.responder = SupportResponder(
            store=self.store,
            preset_catalog=self.catalog,
            corpus_dir=self.static_corpus,
            dynamic_presets_dir=self.dynamic_presets,
        )
        self.pipeline = SupportPipeline(
            self.store,
            send_text_fn=fake_send,
            auto_reply_enabled=False,  # Ensure staff direct reply bypasses auto-reply flag
        )

        self.ai_audit_pass = True

        def fake_generator(sys_p: str, user_p: str) -> dict[str, object]:
            return {
                "should_create_draft": True,
                "mode": "create",
                "target_preset_id": "",
                "preset_id": "preset_silent_pod",
                "title": "静音舱预约",
                "aliases": ["静音舱", "静音舱怎么预约"],
                "applicability": "适用于读者咨询图书馆静音舱预约规则与使用时长，不适用于设备故障报修。",
                "body": "静音舱可通过图书馆预约系统提前 1 天预约，每次最长使用 2 小时。",
                "note": "已脱敏整理为通用静音舱预约规范。",
            }

        def fake_auditor(sys_p: str, user_p: str) -> dict[str, object]:
            if not self.ai_audit_pass:
                return {
                    "passed": False,
                    "reasons": ["该内容与已有模板范畴重合，建议并入。"],
                    "suggestion": "请将模式改为并入现有模板。",
                    "suggested_mode": "merge",
                    "suggested_target_id": "preset_hours",
                }
            return {
                "passed": True,
                "reasons": [],
                "suggestion": "",
                "suggested_mode": "",
                "suggested_target_id": "",
            }

        self.app = FastAPI()
        self.app.include_router(
            create_dashboard_router(
                admin_password="admin-secret-password",
                librarian_password="",
                public_origin="https://dashboard.example",
                preset_generator_llm_fn=fake_generator,
                preset_auditor_llm_fn=fake_auditor,
            )
        )
        self.app.state.support_pipeline = self.pipeline
        self.app.state.support_responder = self.responder
        self.client = _CookieASGIClient(self.app)
        self.same_origin = {
            "content-type": "application/x-www-form-urlencoded",
            "origin": "https://dashboard.example",
            "sec-fetch-site": "same-origin",
        }

    def tearDown(self):
        self.store.close()
        self.tempdir.cleanup()

    def _login(self, username: str, password: str) -> str:
        resp = self.client.request(
            "POST",
            "/dashboard/login",
            body=urlencode({"username": username, "password": password}).encode(),
            headers=self.same_origin,
        )
        self.assertEqual(resp.status_code, 303)
        cookie = _extract_cookie(resp.set_cookies, "library_dashboard_session")
        self.assertTrue(cookie)
        return cookie

    def test_workbench_chat_is_private_and_requires_view_permission_and_origin(self):
        path = "/dashboard/librarian/chat"
        body = urlencode({"question": "开馆时间"}).encode()
        self.assertEqual(self.client.request("POST", path, headers=self.same_origin, body=body).status_code, 401)
        for user, permission in (("draft_user", "draft_preset"), ("view_user", "view_workbench")):
            self.store.create_dashboard_user(username=user, password="test-password", permissions=[permission])
            headers = {**self.same_origin, "cookie": self._login(user, "test-password")}
            response = self.client.request("POST", path, headers=headers, body=body)
            if permission == "draft_preset":
                self.assertEqual(response.status_code, 403)
                continue
            self.assertEqual(response.status_code, 200)
            self.assertEqual(json.loads(response.text)["answer"], "每日 08:00-22:30 开放。")
            self.assertEqual(response.headers["cache-control"], "no-store")
            foreign = {**headers, "origin": "https://other.example"}
            self.assertEqual(self.client.request("POST", path, headers=foreign, body=body).status_code, 403)
            handoff = self.client.request("POST", path, headers=headers, body=urlencode({"question": "转人工"}).encode())
            self.assertEqual(handoff.status_code, 200)
        self.assertEqual(self.store.count_librarian_inbox(), 0)
        self.assertEqual(self.store.get_open_case_counts()["open_count"], 0)
        self.assertEqual(self.sent_messages, [])

    def test_workbench_chat_limits_history_and_hides_upstream_errors(self):
        headers = {**self.same_origin, "cookie": self._login("admin", "admin-secret-password")}

        def ask(**fields):
            return self.client.request(
                "POST", "/dashboard/librarian/chat", headers=headers, body=urlencode(fields, doseq=True).encode(),
            )

        for fields in (
            {"question": " \n"}, {"question": "问" * 1001}, {"question": ["问题一", "问题二"]},
            {"question": "追问", "history": ["单条"]}, {"question": "追问", "history": ["问", "答"] * 4},
            {"question": "追问", "history": ["问", "答" * 1001]}, {"question": "追问", "reader_id": "other"},
        ):
            with self.subTest(keys=fields.keys()):
                self.assertEqual(ask(**fields).status_code, 400)
        with patch.object(self.responder, "answer_staff_chat", side_effect=RuntimeError("private upstream detail")):
            failed = ask(question="追问", history=["问", "答"] * 3)
            self.assertEqual(failed.status_code, 503)
            self.assertNotIn("private upstream detail", failed.text)

    def test_cookie_login_rbac_user_management_and_immediate_revocation(self):
        # Browser GET without auth redirects to login page
        redir = self.client.request("GET", "/dashboard/librarian", headers={"accept": "text/html"})
        self.assertEqual(redir.status_code, 303)
        self.assertIn("/dashboard/login?next=", redir.headers["location"])

        # Login as env bootstrap admin
        admin_cookie = self._login("admin", "admin-secret-password")

        # Create a read-only librarian
        create_ro = self.client.request(
            "POST",
            "/dashboard/admin/users/create",
            body=urlencode(
                [
                    ("username", "alice_ro"),
                    ("display_name", "爱丽丝"),
                    ("password", "alice-pass-123"),
                    ("role", "librarian"),
                    ("perm", "view_workbench"),
                ]
            ).encode(),
            headers={**self.same_origin, "cookie": admin_cookie},
        )
        self.assertEqual(create_ro.status_code, 303)
        self.assertIn("result=created", create_ro.headers["location"])

        # Alice logs in via web form
        alice_cookie = self._login("alice_ro", "alice-pass-123")
        wb = self.client.request("GET", "/dashboard/librarian", headers={"cookie": alice_cookie})
        self.assertEqual(wb.status_code, 200)
        self.assertIn("爱丽丝", wb.text)
        # Cannot access admin or presets or reply
        self.assertEqual(
            self.client.request("GET", "/dashboard/admin", headers={"cookie": alice_cookie}).status_code,
            403,
        )
        self.assertEqual(
            self.client.request("GET", "/dashboard/presets", headers={"cookie": alice_cookie}).status_code,
            403,
        )
        self.assertEqual(
            self.client.request(
                "POST",
                "/dashboard/librarian/cases/1/reply",
                body=urlencode({"reply_text": "hello"}).encode(),
                headers={**self.same_origin, "cookie": alice_cookie},
            ).status_code,
            403,
        )

        # Admin disables Alice -> Alice's active session immediately becomes invalid
        disable = self.client.request(
            "POST",
            "/dashboard/admin/users/alice_ro/update",
            body=urlencode({"display_name": "爱丽丝", "role": "librarian", "is_active": "0"}).encode(),
            headers={**self.same_origin, "cookie": admin_cookie},
        )
        self.assertEqual(disable.status_code, 303)
        after_disable = self.client.request("GET", "/dashboard/librarian", headers={"cookie": alice_cookie})
        self.assertEqual(after_disable.status_code, 401)

    def test_delete_user_revokes_access_and_preserves_history(self):
        self.store.create_dashboard_user(username="alice", password="alice-password")
        alice_cookie = self._login("alice", "alice-password")
        admin_cookie = self._login("admin", "admin-secret-password")
        with self.store._conn:
            self.store._conn.execute(
                "INSERT INTO preset_drafts(created_by, created_at_epoch, created_at_utc, "
                "updated_at_epoch, updated_at_utc) VALUES ('alice', 1, 'then', 1, 'then')"
            )
        target = "/dashboard/admin/users/alice/delete"
        confirmed = urlencode({"confirm": "yes"}).encode()
        denied = self.client.request("POST", target, body=confirmed, headers={**self.same_origin, "cookie": alice_cookie})
        self.assertEqual(denied.status_code, 403)
        csrf = self.client.request("POST", target, body=confirmed, headers={"cookie": admin_cookie})
        self.assertEqual(csrf.status_code, 403)
        missing = self.client.request("POST", target, headers={**self.same_origin, "cookie": admin_cookie})
        self.assertIn("result=invalid", missing.headers["location"])
        self.assertIsNotNone(self.store.get_dashboard_user("alice"))

        deleted = self.client.request("POST", target, body=confirmed, headers={**self.same_origin, "cookie": admin_cookie})
        self.assertIn("result=deleted", deleted.headers["location"])
        self.assertIsNone(self.store.get_dashboard_user("alice"))
        self.assertNotIn("alice", [user["username"] for user in self.store.list_dashboard_users()])
        self.assertIsNone(self.store.verify_dashboard_user("alice", "alice-password"))
        self.assertEqual(self.client.request("GET", "/dashboard/librarian", headers={"cookie": alice_cookie}).status_code, 401)
        self.assertFalse(self.store.set_dashboard_user_password("alice", "new-password"))
        self.assertIsNone(self.store.update_dashboard_user("alice", is_active=True))
        self.assertEqual(self.store._conn.execute("SELECT created_by FROM preset_drafts").fetchone()[0], "alice")
        tombstone = self.store._conn.execute(
            "SELECT password_hash, deleted_at_utc, deleted_by FROM dashboard_users WHERE username = 'alice'"
        ).fetchone()
        self.assertEqual(tombstone["password_hash"], "")
        self.assertTrue(tombstone["deleted_at_utc"])
        self.assertEqual(tombstone["deleted_by"], "admin")
        repeated = self.client.request("POST", target, body=confirmed, headers={**self.same_origin, "cookie": admin_cookie})
        self.assertIn("result=not-found", repeated.headers["location"])
        recreated = self.client.request(
            "POST", "/dashboard/admin/users/create",
            body=urlencode({"username": "alice", "password": "new-password", "role": "librarian"}).encode(),
            headers={**self.same_origin, "cookie": admin_cookie},
        )
        self.assertIn("result=duplicate", recreated.headers["location"])

    def test_delete_self_and_last_admin_are_protected(self):
        self.store.create_dashboard_user(username="sole_admin", password="sole-password", role="admin")
        self.assertEqual(
            self.store.delete_dashboard_user("sole_admin", operator="sole_admin", has_bootstrap_admin=True),
            "self-protected",
        )
        self.assertEqual(
            self.store.delete_dashboard_user("sole_admin", operator="other", has_bootstrap_admin=False),
            "last-admin",
        )
        self.assertTrue(self.store.get_dashboard_user("sole_admin")["is_active"])
        self.store.create_dashboard_user(username="librarian", password="lib-password")
        admin_cookie = self._login("admin", "admin-secret-password")
        protected = self.client.request(
            "POST", "/dashboard/admin/users/librarian/delete",
            body=urlencode({"confirm": "yes"}).encode(),
            headers={**self.same_origin, "cookie": admin_cookie},
        )
        self.assertIn("result=reserved", protected.headers["location"])
        self.assertIsNotNone(self.store.get_dashboard_user("librarian"))

    def test_concurrent_admin_demotion_and_disable_preserve_last_admin(self):
        first, second = "first_admin", "second_admin"
        cookies = {}
        for username in (first, second):
            self.store.create_dashboard_user(
                username=username, password="test-admin-password", role="admin", display_name=username
            )
            token = self.store.create_dashboard_session(username, "admin", ttl_seconds=600)
            cookies[username] = f"library_dashboard_session={token}"

        barrier = threading.Barrier(2, timeout=5)

        def update(store, operator, target, role, active):
            app = FastAPI()
            app.include_router(create_dashboard_router(
                admin_password="",
                librarian_password="test-librarian-password",
                public_origin="https://dashboard.example",
            ))
            app.state.support_pipeline = SimpleNamespace(store=store)
            update_user = store.update_dashboard_user

            def sync_update(*args, **kwargs):
                # Both requests reach the write boundary before either can change the accounts.
                barrier.wait()
                return update_user(*args, **kwargs)

            with patch.object(store, "update_dashboard_user", side_effect=sync_update):
                response = _CookieASGIClient(app).request(
                    "POST",
                    f"/dashboard/admin/users/{target}/update",
                    body=urlencode({"role": role, "is_active": active, "display_name": "Changed"}).encode(),
                    headers={**self.same_origin, "cookie": cookies[operator]},
                )
                return response

        with SupportStore(self.store.db_path, clock=lambda: self.now[0]) as other:
            with ThreadPoolExecutor(max_workers=2) as executor:
                demote = executor.submit(update, self.store, first, second, "librarian", "1")
                disable = executor.submit(update, other, second, first, "admin", "0")
                responses = {second: demote.result(timeout=10), first: disable.result(timeout=10)}

        for response in responses.values():
            self.assertEqual(response.status_code, 303)
        results = {user: urlsplit(response.headers["location"]).query for user, response in responses.items()}
        self.assertCountEqual(results.values(), ["result=updated", "result=last-admin"])
        for username, result in results.items():
            user = self.store.get_dashboard_user(username)
            session = self.store.get_dashboard_session(cookies[username].split("=", 1)[1])
            if result == "result=last-admin":
                self.assertEqual((user["role"], user["is_active"], user["display_name"]), ("admin", True, username))
                self.assertIsNotNone(session)
            else:
                expected = ("librarian", True) if username == second else ("admin", False)
                self.assertEqual((user["role"], user["is_active"], user["display_name"]), (*expected, "Changed"))
                self.assertIsNone(session)

    def test_environment_admin_remains_available_when_database_admins_are_disabled(self):
        self.store.create_dashboard_user(
            username="admin", password="legacy-password", role="admin", is_active=False
        )
        self.store.create_dashboard_user(username="sole_admin", password="sole-password", role="admin")
        basic = base64.b64encode(b"admin:admin-secret-password").decode("ascii")
        headers = {**self.same_origin, "authorization": f"Basic {basic}"}
        disable = urlencode({"role": "admin", "is_active": "0"}).encode()
        response = self.client.request(
            "POST",
            "/dashboard/admin/users/sole_admin/update",
            body=disable,
            headers=headers,
        )
        self.assertEqual(response.status_code, 303)
        self.assertIn("result=updated", response.headers["location"])
        self.assertFalse(self.store.get_dashboard_user("sole_admin")["is_active"])
        cookie = self._login("admin", "admin-secret-password")
        self.assertEqual(
            self.client.request("GET", "/dashboard/admin/users", headers={"cookie": cookie}).status_code,
            200,
        )

    def test_direct_reply_open_closed_inbox_and_dual_review_preset_hot_reload(self):
        # Seed a reader inbound message (opens 48h window) and a staff case
        ev = self.store.ingest_event(
            {
                "to_user": "gh_lib",
                "from_user": "o_reader_live_1",
                "msg_type": "text",
                "msg_id": "m_live_1",
                "content": "静音舱怎么预约呀？",
            },
            FilterDecision(category="question", reason="q", normalized_text="静音舱怎么预约呀"),
        )
        case = self.store.create_staff_case(
            account_id="gh_lib",
            reader_id="o_reader_live_1",
            summary="静音舱预约咨询",
            latest_message="静音舱怎么预约呀？",
            source_event_seq=ev.seq,
        )

        admin_cookie = self._login("admin", "admin-secret-password")
        # Create a frontline librarian with reply + close + draft_preset (NO review_preset)
        self.store.create_dashboard_user(
            username="bob_staff",
            password="bob-password-123",
            display_name="鲍勃",
            department="circulation",
            role="librarian",
            permissions=("view_workbench", "reply_reader", "close_case", "draft_preset"),
        )
        bob_cookie = self._login("bob_staff", "bob-password-123")

        # 1) Send failure must NOT change case status
        self.send_should_fail = True
        fail_resp = self.client.request(
            "POST",
            f"/dashboard/librarian/cases/{case.case_id}/reply",
            body=urlencode({"reply_text": "先回复试试", "reader_event_snapshot": ev.seq}).encode(),
            headers={**self.same_origin, "cookie": bob_cookie},
        )
        self.assertEqual(fail_resp.status_code, 303)
        self.assertIn("result=send-failed", fail_resp.headers["location"])
        self.assertEqual(len(self.store.list_staff_cases(status="open")), 1)

        # 2) Successful single-button reply marks case as `replied` and auto-scans preset draft in background
        self.send_should_fail = False
        ok_resp = self.client.request(
            "POST",
            f"/dashboard/librarian/cases/{case.case_id}/reply",
            body=urlencode(
                {
                    "reply_text": "同学您好，静音舱可以通过预约系统提前一天预约，每次两小时。",
                    "reader_event_snapshot": ev.seq,
                }
            ).encode(),
            headers={**self.same_origin, "cookie": bob_cookie},
        )
        self.assertEqual(ok_resp.status_code, 303)
        self.assertIn("result=replied", ok_resp.headers["location"])
        self.assertEqual(len(self.sent_messages), 1)
        self.assertEqual(self.sent_messages[0][0], "o_reader_live_1")
        self.assertEqual(len(self.store.list_staff_cases(status="open")), 0)
        self.assertEqual(len(self.store.list_staff_cases(status="replied")), 1)

        # 3) Default librarian view hides replied/closed cases; ?show=all reveals it with 「已处理 · 等待读者」
        default_view = self.client.request("GET", "/dashboard/librarian?view=cases", headers={"cookie": bob_cookie})
        self.assertNotIn(f'id="case-{case.case_id}"', default_view.text)
        all_view = self.client.request("GET", "/dashboard/librarian?view=cases&show=all", headers={"cookie": bob_cookie})
        self.assertIn("静音舱预约咨询", all_view.text)
        self.assertIn("已处理 · 等待读者", all_view.text)
        self.assertIn(f'data-case-history="{ev.seq}"', all_view.text)
        self.assertIn(f'data-inbox-history-seq="{ev.seq}"', all_view.text)
        self.assertNotIn("o_reader_live_1", all_view.text)

        # Follow-up reply on a `replied` case also succeeds within 48h window without duplicating active draft
        followup = self.client.request(
            "POST",
            f"/dashboard/librarian/cases/{case.case_id}/reply",
            body=urlencode({"reply_text": "补充说明：请提前10分钟签到。", "show": "all", "reader_event_snapshot": ev.seq}).encode(),
            headers={**self.same_origin, "cookie": bob_cookie},
        )
        self.assertEqual(followup.status_code, 303)
        self.assertIn("result=replied", followup.headers["location"])
        self.assertEqual(len(self.sent_messages), 2)

        # Replying directly on 48h inbox event also works (and does not duplicate active case draft)
        inbox_reply = self.client.request(
            "POST",
            f"/dashboard/librarian/inbox/{ev.seq}/reply",
            body=urlencode({"reply_text": "私信直接补答测试"}).encode(),
            headers={**self.same_origin, "cookie": bob_cookie},
        )
        self.assertEqual(inbox_reply.status_code, 303)
        self.assertIn("result=replied", inbox_reply.headers["location"])
        self.assertEqual(len(self.sent_messages), 3)

        # 4) Preset draft workflow: Bob cannot publish (403); Admin AI-rejected first, then passes & hot-reloads!
        drafts = self.store.list_preset_drafts(status="draft")
        self.assertEqual(len(drafts), 1)
        draft = drafts[0]
        did = draft["draft_id"]

        publish_payload = urlencode(
            {
                "mode": "create",
                "target_preset_id": "",
                "preset_id": "preset_silent_pod",
                "title": "静音舱预约",
                "aliases": "静音舱\n静音舱怎么预约",
                "applicability": "适用于读者咨询图书馆静音舱预约规则与使用时长，不适用于设备故障报修。",
                "body": "静音舱可通过图书馆预约系统提前 1 天预约，每次最长使用 2 小时。",
                "intent": "publish",
            }
        ).encode()
        bob_pub = self.client.request(
            "POST",
            f"/dashboard/presets/drafts/{did}/save",
            body=publish_payload,
            headers={**self.same_origin, "cookie": bob_cookie},
        )
        self.assertEqual(bob_pub.status_code, 403)

        # Deterministic PII rejection blocks publish even for admin
        pii_payload = urlencode(
            {
                "mode": "create",
                "target_preset_id": "",
                "preset_id": "preset_silent_pod",
                "title": "静音舱预约",
                "aliases": "静音舱\n静音舱怎么预约",
                "applicability": "适用于静音舱预约咨询。",
                "body": "已帮您预约成功，请联系手机号 13800138000。",
                "intent": "publish",
            }
        ).encode()
        pii_rej = self.client.request(
            "POST",
            f"/dashboard/presets/drafts/{did}/save",
            body=pii_payload,
            headers={**self.same_origin, "cookie": admin_cookie},
        )
        self.assertEqual(pii_rej.status_code, 303)
        self.assertIn("result=ai-rejected", pii_rej.headers["location"])
        self.assertIsNone(self.responder.preset_catalog.match_exact("静音舱"))

        # Independent AI review rejection blocks publish too
        self.ai_audit_pass = False
        ai_rej = self.client.request(
            "POST",
            f"/dashboard/presets/drafts/{did}/save",
            body=publish_payload,
            headers={**self.same_origin, "cookie": admin_cookie},
        )
        self.assertEqual(ai_rej.status_code, 303)
        self.assertIn("result=ai-rejected", ai_rej.headers["location"])
        self.assertIsNone(self.responder.preset_catalog.match_exact("静音舱"))

        # AI review passes -> dynamic file written & PresetCatalog hot-reloaded!
        self.ai_audit_pass = True
        pub_ok = self.client.request(
            "POST",
            f"/dashboard/presets/drafts/{did}/save",
            body=publish_payload,
            headers={**self.same_origin, "cookie": admin_cookie},
        )
        self.assertEqual(pub_ok.status_code, 303)
        self.assertIn("result=published", pub_ok.headers["location"])

        hit = self.responder.preset_catalog.match_exact("静音舱怎么预约？")
        self.assertIsNotNone(hit)
        self.assertEqual(hit.preset_id, "preset_silent_pod")
        self.assertTrue(hit.is_dynamic)

        # 5) 49h later: old 12h session expired (401), and after re-login 48h window blocks replies
        self.now[0] += 49 * 3600
        self.assertEqual(
            self.client.request("GET", "/dashboard/librarian", headers={"cookie": bob_cookie}).status_code,
            401,
        )
        bob_cookie = self._login("bob_staff", "bob-password-123")
        expired = self.client.request(
            "POST",
            f"/dashboard/librarian/cases/{case.case_id}/reply",
            body=urlencode({"reply_text": "超时回复", "reader_event_snapshot": ev.seq}).encode(),
            headers={**self.same_origin, "cookie": bob_cookie},
        )
        self.assertEqual(expired.status_code, 303)
        self.assertIn("result=quota-blocked", expired.headers["location"])
        self.assertEqual(len(self.sent_messages), 3)

    def test_logout_password_reset_reserved_self_last_admin_and_redirect_clamps(self):
        admin_cookie = self._login("admin", "admin-secret-password")

        # 1) Reserved bootstrap usernames (admin, librarian) cannot be created via dashboard
        for reserved in ("admin", "librarian", "Admin"):
            r_res = self.client.request(
                "POST",
                "/dashboard/admin/users/create",
                body=urlencode(
                    {
                        "username": reserved,
                        "display_name": "保留名",
                        "password": "password-123",
                        "role": "librarian",
                    }
                ).encode(),
                headers={**self.same_origin, "cookie": admin_cookie},
            )
            self.assertEqual(r_res.status_code, 303, msg=reserved)
            self.assertIn("result=reserved", r_res.headers["location"], msg=reserved)

        # 2) Even if a legacy disabled DB `admin` row exists, env bootstrap admin does NOT loop
        self.store.create_dashboard_user(
            username="admin",
            password="legacy-db-password",
            display_name="Legacy Admin",
            role="admin",
            is_active=False,
        )
        env_admin_cookie = self._login("admin", "admin-secret-password")
        env_admin_page = self.client.request(
            "GET", "/dashboard/admin", headers={"cookie": env_admin_cookie}
        )
        self.assertEqual(env_admin_page.status_code, 200)

        # 3) Create librarian user, verify password reset invalidates active sessions
        self.store.create_dashboard_user(
            username="carol_lib",
            password="old-password-123",
            display_name="卡罗尔",
            role="librarian",
            permissions=("view_workbench",),
        )
        carol_cookie = self._login("carol_lib", "old-password-123")
        self.assertEqual(
            self.client.request("GET", "/dashboard/librarian", headers={"cookie": carol_cookie}).status_code,
            200,
        )
        pw_reset = self.client.request(
            "POST",
            "/dashboard/admin/users/carol_lib/password",
            body=urlencode({"new_password": "new-password-456"}).encode(),
            headers={**self.same_origin, "cookie": env_admin_cookie},
        )
        self.assertEqual(pw_reset.status_code, 303)
        self.assertIn("result=pw-updated", pw_reset.headers["location"])
        # Old cookie immediately invalidated, old password fails, new password works
        self.assertEqual(
            self.client.request("GET", "/dashboard/librarian", headers={"cookie": carol_cookie}).status_code,
            401,
        )
        bad_old = self.client.request(
            "POST",
            "/dashboard/login",
            body=urlencode({"username": "carol_lib", "password": "old-password-123"}).encode(),
            headers=self.same_origin,
        )
        self.assertEqual(bad_old.status_code, 401)
        carol_new_cookie = self._login("carol_lib", "new-password-456")

        monitor_page = "/dashboard/admin/monitor?filter=abnormal"
        monitor_login = self.client.request(
            "GET", "/dashboard/login?" + urlencode({"next": monitor_page}),
            headers={"cookie": carol_new_cookie},
        )
        self.assertEqual(monitor_login.status_code, 303)
        self.assertEqual(monitor_login.headers["location"], monitor_page)

        # 4) Non-admin next=/dashboard/eval is clamped to /dashboard/librarian on POST & GET login
        eval_login = self.client.request(
            "POST",
            "/dashboard/login",
            body=urlencode(
                {
                    "username": "carol_lib",
                    "password": "new-password-456",
                    "next": "/dashboard/eval?tab=cases",
                }
            ).encode(),
            headers=self.same_origin,
        )
        self.assertEqual(eval_login.status_code, 303)
        self.assertEqual(eval_login.headers["location"], "/dashboard/librarian")

        eval_get_login = self.client.request(
            "GET",
            "/dashboard/login?next=/dashboard/eval",
            headers={"cookie": carol_new_cookie},
        )
        self.assertEqual(eval_get_login.status_code, 303)
        self.assertEqual(eval_get_login.headers["location"], "/dashboard/librarian")

        # 5) POST /dashboard/logout enforces CSRF, revokes session, and clears cookie
        bad_logout = self.client.request(
            "POST",
            "/dashboard/logout",
            headers={"origin": "https://evil.example", "cookie": carol_new_cookie},
        )
        self.assertEqual(bad_logout.status_code, 403)

        ok_logout = self.client.request(
            "POST",
            "/dashboard/logout",
            headers={**self.same_origin, "cookie": carol_new_cookie},
        )
        self.assertEqual(ok_logout.status_code, 303)
        self.assertEqual(ok_logout.headers["location"], "/dashboard/login")
        self.assertTrue(
            any("library_dashboard_session=" in c and "Max-Age=0" in c for c in ok_logout.set_cookies)
            or any("library_dashboard_session=\"\"" in c for c in ok_logout.set_cookies)
        )
        self.assertEqual(
            self.client.request("GET", "/dashboard/librarian", headers={"cookie": carol_new_cookie}).status_code,
            401,
        )

        # 6) reviewer_only user lands on /dashboard/presets and brand home links to /dashboard/presets
        self.store.create_dashboard_user(
            username="rev_only",
            password="rev-password-123",
            display_name="审核员",
            role="librarian",
            permissions=("review_preset",),
        )
        rev_login = self.client.request(
            "POST",
            "/dashboard/login",
            body=urlencode(
                {
                    "username": "rev_only",
                    "password": "rev-password-123",
                    "next": "/dashboard/librarian",
                }
            ).encode(),
            headers=self.same_origin,
        )
        self.assertEqual(rev_login.status_code, 303)
        self.assertEqual(rev_login.headers["location"], "/dashboard/presets")
        rev_cookie = _extract_cookie(rev_login.set_cookies, "library_dashboard_session")
        rev_already = self.client.request("GET", "/dashboard/login", headers={"cookie": rev_cookie})
        self.assertEqual(rev_already.status_code, 303)
        self.assertEqual(rev_already.headers["location"], "/dashboard/presets")
        rev_page = self.client.request("GET", "/dashboard/presets", headers={"cookie": rev_cookie})
        self.assertEqual(rev_page.status_code, 200)
        self.assertIn('class="brand" href="/dashboard/presets"', rev_page.text)

        # 7) Self-disable / self-demote & last-active-admin protection when env admin_password is empty
        db_only_app = FastAPI()
        db_only_app.include_router(
            create_dashboard_router(
                admin_password="",
                librarian_password="lib-only-password",
                public_origin="https://dashboard.example",
            )
        )
        db_only_app.state.support_pipeline = self.pipeline
        db_only_app.state.support_responder = self.responder
        db_client = _CookieASGIClient(db_only_app)
        self.store.create_dashboard_user(
            username="sole_admin",
            password="sole-admin-pass",
            display_name="唯一管理员",
            role="admin",
        )
        sole_login = db_client.request(
            "POST",
            "/dashboard/login",
            body=urlencode({"username": "sole_admin", "password": "sole-admin-pass"}).encode(),
            headers=self.same_origin,
        )
        self.assertEqual(sole_login.status_code, 303)
        sole_cookie = _extract_cookie(sole_login.set_cookies, "library_dashboard_session")

        # Cannot disable or demote self
        self_disable = db_client.request(
            "POST",
            "/dashboard/admin/users/sole_admin/update",
            body=urlencode({"display_name": "唯一管理员", "role": "admin", "is_active": "0"}).encode(),
            headers={**self.same_origin, "cookie": sole_cookie},
        )
        self.assertEqual(self_disable.status_code, 303)
        self.assertIn("result=self-protected", self_disable.headers["location"])

        self_demote = db_client.request(
            "POST",
            "/dashboard/admin/users/sole_admin/update",
            body=urlencode({"display_name": "唯一管理员", "role": "librarian", "is_active": "1"}).encode(),
            headers={**self.same_origin, "cookie": sole_cookie},
        )
        self.assertEqual(self_demote.status_code, 303)
        self.assertIn("result=self-protected", self_demote.headers["location"])
        self.assertTrue(self.store.get_dashboard_user("sole_admin")["is_active"])
        self.assertEqual(self.store.get_dashboard_user("sole_admin")["role"], "admin")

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

    def test_login_rejects_stale_verified_credential(self):
        username = "race_user"
        old_password = "old-password"
        new_password = "new-password"
        self.store.create_dashboard_user(username=username, password=old_password)
        create_session = self.store.create_dashboard_session

        with SupportStore(self.root / "support.db", clock=lambda: self.now[0]) as writer:
            def reset_then_create(*args, **kwargs):
                self.assertTrue(writer.set_dashboard_user_password(username, new_password))
                return create_session(*args, **kwargs)

            with patch.object(self.store, "create_dashboard_session", side_effect=reset_then_create):
                response = self.client.request(
                    "POST", "/dashboard/login",
                    body=urlencode({"username": username, "password": old_password}).encode(),
                    headers=self.same_origin,
                )

        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.set_cookies, [])
        cookie = self._login(username, new_password)
        self.assertEqual(
            self.client.request("GET", "/dashboard/account/password", headers={"cookie": cookie}).status_code,
            200,
        )

    def test_auth_attempt_reserves_before_verify(self):
        username = "race_user"
        self.store.create_dashboard_user(username=username, password="current-password")
        cookie = self._login(username, "current-password")

        def request(
            kind: str, password: str, client_ip: str, *, new_password: str = "new-password"
        ) -> SimpleNamespace:
            if kind == "login":
                return self.client.request(
                    "POST", "/dashboard/login",
                    body=urlencode({"username": username, "password": password}).encode(),
                    headers=self.same_origin,
                    client_ip=client_ip,
                )
            if kind == "basic":
                credentials = base64.b64encode(f"{username}:{password}".encode()).decode("ascii")
                return self.client.request(
                    "GET", "/dashboard/account/password",
                    headers={"authorization": f"Basic {credentials}"},
                    client_ip=client_ip,
                )
            return self.client.request(
                "POST", "/dashboard/account/password",
                body=urlencode({
                    "current_password": password,
                    "new_password": new_password,
                    "confirm_password": new_password,
                }).encode(),
                headers={**self.same_origin, "cookie": cookie},
                client_ip=client_ip,
            )

        for index, (kind, blocked_kind, limit) in enumerate((
            ("login", "basic", 10), ("basic", "login", 10), ("change", "change", 5),
        )):
            with self.subTest(kind=kind):
                client_ip = f"198.51.100.{index + 1}"
                entered, resume = threading.Event(), threading.Event()

                def verify(password: str, _stored_hash: str) -> bool:
                    self.assertNotEqual(password, "blocked-password")
                    if password == "pending-password":
                        entered.set()
                        self.assertTrue(resume.wait(5))
                    return password == "current-password"

                def assert_failed(response: SimpleNamespace) -> None:
                    if kind == "change":
                        self.assertEqual(response.status_code, 303)
                        self.assertIn("result=wrong-current", response.headers["location"])
                    else:
                        self.assertEqual(response.status_code, 401)

                with (
                    patch("support_backend.db.verify_password", side_effect=verify),
                    ThreadPoolExecutor(max_workers=1) as pool,
                ):
                    for _ in range(limit - 2):
                        assert_failed(request(kind, "wrong-password", client_ip))

                    pending = pool.submit(request, kind, "pending-password", client_ip)
                    try:
                        self.assertTrue(entered.wait(5))
                        success = request(
                            blocked_kind, "current-password", client_ip, new_password="current-password"
                        )
                        self.assertEqual(success.status_code, 200 if blocked_kind == "basic" else 303)
                        if kind == "change":
                            self.assertIn("result=same", success.headers["location"])

                        assert_failed(request(kind, "wrong-password", client_ip))
                        blocked = request(blocked_kind, "blocked-password", client_ip)
                        if kind == "change":
                            self.assertEqual(blocked.status_code, 303)
                            self.assertIn("result=rate-limited", blocked.headers["location"])
                        else:
                            self.assertEqual(blocked.status_code, 429)
                            self.assertEqual(blocked.headers.get("retry-after"), "300")
                    finally:
                        resume.set()
                    assert_failed(pending.result(timeout=5))

    def test_success_releases_only_its_reservation(self):
        from support_backend.dashboard import _LoginRateLimiter

        limiter = _LoginRateLimiter(max_failures=3)
        key = {"client_ip": "", "username": "race_user"}
        limiter.record_failure(**key, now=10.0)
        successful = limiter.reserve_attempt(**key, now=10.0)
        concurrent = limiter.reserve_attempt(**key, now=10.0)
        self.assertIsNotNone(successful)
        self.assertIsNotNone(concurrent)
        self.assertIsNone(limiter.reserve_attempt(**key, now=10.0))

        limiter.record_success(**key, reservation=successful)
        self.assertIsNotNone(limiter.reserve_attempt(**key, now=10.0))
        self.assertIsNotNone(limiter.reserve_attempt(**key, now=10.0))
        self.assertIsNone(limiter.reserve_attempt(**key, now=10.0))
        self.assertIsNotNone(limiter.reserve_attempt(**key, now=310.0))

    def test_active_auth_reservations_survive_limiter_capacity_pressure(self):
        from support_backend.dashboard import _LoginRateLimiter

        limiter = _LoginRateLimiter(max_failures=1, max_keys=64)
        for index in range(32):
            self.assertIsNotNone(limiter.reserve_attempt(
                client_ip=f"198.51.100.{index + 1}", username="race_user", now=10.0
            ))
        self.assertIsNone(limiter.reserve_attempt(
            client_ip="198.51.100.33", username="race_user", now=10.0
        ))
        self.assertIsNone(limiter.reserve_attempt(
            client_ip="198.51.100.1", username="other_user", now=10.0
        ))
        self.assertIsNotNone(limiter.reserve_attempt(
            client_ip="198.51.100.33", username="race_user", now=310.0
        ))

    def test_login_and_basic_auth_rate_limiting_per_router(self):
        import base64
        from support_backend.dashboard import _LoginRateLimiter

        # 1) 10 failed form logins from IP A -> 11th returns 429 with Retry-After: 300
        for idx in range(10):
            r = self.client.request(
                "POST",
                "/dashboard/login",
                body=urlencode({"username": "admin", "password": f"wrong-{idx}"}).encode(),
                headers=self.same_origin,
                client_ip="198.51.100.10",
            )
            self.assertEqual(r.status_code, 401, msg=f"attempt {idx + 1}")

        blocked = self.client.request(
            "POST",
            "/dashboard/login",
            body=urlencode({"username": "admin", "password": "admin-secret-password"}).encode(),
            headers=self.same_origin,
            client_ip="198.51.100.10",
        )
        self.assertEqual(blocked.status_code, 429)
        self.assertEqual(blocked.headers.get("retry-after"), "300")
        self.assertIn("登录失败次数过多", blocked.text)

        # 1b) Cross-IP isolation: external IP A failing 10x as admin CANNOT DoS real admin from IP B
        real_admin_ok = self.client.request(
            "POST",
            "/dashboard/login",
            body=urlencode({"username": "admin", "password": "admin-secret-password"}).encode(),
            headers=self.same_origin,
            client_ip="203.0.113.20",
        )
        self.assertEqual(real_admin_ok.status_code, 303)

        # 2) Separate router instance has clean buckets; Basic Auth enforces 10-failure limit + Retry-After: 300
        fresh_app = FastAPI()
        fresh_app.include_router(
            create_dashboard_router(
                admin_password="admin-secret-password",
                librarian_password="lib-secret-password",
                public_origin="https://dashboard.example",
            )
        )
        fresh_app.state.support_pipeline = self.pipeline
        fresh_client = _CookieASGIClient(fresh_app)

        # record_success clears ip_user:<ip>:<user> ONLY, NEVER clearing ip:<ip> across users!
        for idx in range(9):
            r = fresh_client.request(
                "POST",
                "/dashboard/login",
                body=urlencode({"username": "admin", "password": f"bad-{idx}"}).encode(),
                headers=self.same_origin,
                client_ip="198.51.100.30",
            )
            self.assertEqual(r.status_code, 401)
        ok_lib = fresh_client.request(
            "POST",
            "/dashboard/login",
            body=urlencode({"username": "librarian", "password": "lib-secret-password"}).encode(),
            headers=self.same_origin,
            client_ip="198.51.100.30",
        )
        self.assertEqual(ok_lib.status_code, 303)
        # 1 more failure on IP 198.51.100.30 brings ip:198.51.100.30 to 10 -> next attempt gets 429
        tenth = fresh_client.request(
            "POST",
            "/dashboard/login",
            body=urlencode({"username": "admin", "password": "bad-10"}).encode(),
            headers=self.same_origin,
            client_ip="198.51.100.30",
        )
        self.assertEqual(tenth.status_code, 401)
        blocked_after_lib = fresh_client.request(
            "POST",
            "/dashboard/login",
            body=urlencode({"username": "admin", "password": "admin-secret-password"}).encode(),
            headers=self.same_origin,
            client_ip="198.51.100.30",
        )
        self.assertEqual(blocked_after_lib.status_code, 429)
        self.assertEqual(blocked_after_lib.headers.get("retry-after"), "300")

        # Basic Auth on a clean IP also enforces 10-failure rate limit -> 11th returns 429 + Retry-After: 300
        bad_basic = "Basic " + base64.b64encode(b"admin:wrong-pass").decode("ascii")
        for idx in range(10):
            rb = fresh_client.request(
                "GET",
                "/dashboard/admin",
                headers={"authorization": bad_basic},
                client_ip="198.51.100.40",
            )
            self.assertEqual(rb.status_code, 401, msg=f"basic attempt {idx + 1}")
        blocked_basic = fresh_client.request(
            "GET",
            "/dashboard/admin",
            headers={"authorization": bad_basic},
            client_ip="198.51.100.40",
        )
        self.assertEqual(blocked_basic.status_code, 429)
        self.assertEqual(blocked_basic.headers.get("retry-after"), "300")

        # 3) _LoginRateLimiter eviction preserves active bans instead of calling clear() at max_keys
        lim = _LoginRateLimiter(max_failures=3, window_seconds=300.0, max_keys=64)
        for step in range(3):
            lim.record_failure(client_ip="198.51.100.99", username="admin", now=100.0 + step)
        self.assertTrue(lim.is_limited(client_ip="198.51.100.99", username="admin", now=105.0))
        # Flood > max_keys distinct non-banned IPs; active ban MUST remain intact!
        for idx in range(80):
            lim.record_failure(client_ip=f"192.0.2.{idx}", username=f"u{idx}", now=110.0 + idx)
        self.assertTrue(lim.is_limited(client_ip="198.51.100.99", username="admin", now=200.0))
        self.assertFalse(lim.is_limited(client_ip="203.0.113.77", username="admin", now=200.0))
        self.assertLessEqual(len(lim._buckets), 64)
        # record_success clears ONLY ip_user bucket, never ip bucket
        lim2 = _LoginRateLimiter(max_failures=2, window_seconds=300.0)
        lim2.record_failure(client_ip="", username="admin", now=10.0)
        lim2.record_failure(client_ip="", username="admin", now=11.0)
        self.assertTrue(lim2.is_limited(client_ip="", username="admin", now=12.0))
        lim2.record_success(client_ip="", username="admin")
        self.assertFalse(lim2.is_limited(client_ip="", username="admin", now=13.0))

    def test_admin_password_validation_and_value_error_redirect_invalid_not_500(self):
        from unittest import mock

        admin_cookie = self._login("admin", "admin-secret-password")
        self.store.create_dashboard_user(
            username="pw_check_user",
            password="valid-initial-pw",
            display_name="密码校验测试",
            role="librarian",
            permissions=("view_workbench",),
        )

        # Whitespace-only (>=6 chars) and >256-byte passwords redirect to result=invalid on create & reset
        for bad_pw in ("      ", "\t  \n  ", "a" * 300, "中" * 90):
            with self.subTest(bad_pw_len=len(bad_pw)):
                r_create = self.client.request(
                    "POST",
                    "/dashboard/admin/users/create",
                    body=urlencode(
                        {
                            "username": "bad_pw_new_user",
                            "display_name": "测试",
                            "password": bad_pw,
                            "role": "librarian",
                        }
                    ).encode(),
                    headers={**self.same_origin, "cookie": admin_cookie},
                )
                self.assertEqual(r_create.status_code, 303)
                self.assertIn("result=invalid", r_create.headers["location"])
                self.assertIsNone(self.store.get_dashboard_user("bad_pw_new_user"))

                r_reset = self.client.request(
                    "POST",
                    "/dashboard/admin/users/pw_check_user/password",
                    body=urlencode({"new_password": bad_pw}).encode(),
                    headers={**self.same_origin, "cookie": admin_cookie},
                )
                self.assertEqual(r_reset.status_code, 303)
                self.assertIn("result=invalid", r_reset.headers["location"])

        # Even if store.set_dashboard_user_password raises ValueError directly, route redirects invalid (not 500)
        with mock.patch.object(
            self.store, "set_dashboard_user_password", side_effect=ValueError("bad password")
        ):
            r_val_err = self.client.request(
                "POST",
                "/dashboard/admin/users/pw_check_user/password",
                body=urlencode({"new_password": "normal-valid-pass"}).encode(),
                headers={**self.same_origin, "cookie": admin_cookie},
            )
        self.assertEqual(r_val_err.status_code, 303)
        self.assertIn("result=invalid", r_val_err.headers["location"])
        self.assertIsNotNone(self.store.verify_dashboard_user("pw_check_user", "valid-initial-pw"))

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

    def test_env_account_session_invalidated_on_password_rotation_and_logout(self):
        from support_backend.dashboard import _split_session_cookie

        def _make_client(admin_pw: str, lib_pw: str) -> _CookieASGIClient:
            app = FastAPI()
            app.include_router(
                create_dashboard_router(
                    admin_password=admin_pw,
                    librarian_password=lib_pw,
                    public_origin="https://dashboard.example",
                )
            )
            app.state.support_pipeline = self.pipeline
            app.state.support_responder = self.responder
            return _CookieASGIClient(app)

        def _login_on(client: _CookieASGIClient, username: str, password: str) -> str:
            resp = client.request(
                "POST",
                "/dashboard/login",
                body=urlencode({"username": username, "password": password}).encode(),
                headers=self.same_origin,
            )
            self.assertEqual(resp.status_code, 303)
            cookie = _extract_cookie(resp.set_cookies, "library_dashboard_session")
            self.assertTrue(cookie)
            return cookie

        client_v1 = _make_client("admin-pass-v1", "lib-pass-v1")

        # Create a DB-backed librarian to ensure DB sessions stay untagged and survive env rotation
        self.store.create_dashboard_user(
            username="db_librarian",
            password="db-user-pass-123",
            display_name="数据库馆员",
            role="librarian",
            permissions=("view_workbench",),
        )

        admin_cookie_v1 = _login_on(client_v1, "admin", "admin-pass-v1")
        lib_cookie_v1 = _login_on(client_v1, "librarian", "lib-pass-v1")
        db_cookie = _login_on(client_v1, "db_librarian", "db-user-pass-123")

        admin_val_v1 = admin_cookie_v1.split("=", 1)[1]
        lib_val_v1 = lib_cookie_v1.split("=", 1)[1]
        db_val = db_cookie.split("=", 1)[1]
        self.assertIn(".", admin_val_v1)
        self.assertIn(".", lib_val_v1)
        self.assertNotIn(".", db_val)

        # All cookies work before rotation
        self.assertEqual(
            client_v1.request("GET", "/dashboard/admin", headers={"cookie": admin_cookie_v1}).status_code,
            200,
        )
        self.assertEqual(
            client_v1.request("GET", "/dashboard/librarian", headers={"cookie": lib_cookie_v1}).status_code,
            200,
        )
        self.assertEqual(
            client_v1.request("GET", "/dashboard/librarian", headers={"cookie": db_cookie}).status_code,
            200,
        )

        # Logout with tagged env cookie deletes the raw_token row from SQLite
        lib_raw_logout, _ = _split_session_cookie(lib_val_v1)
        self.assertIsNotNone(self.store.get_dashboard_session(lib_raw_logout))
        logout_resp = client_v1.request(
            "POST",
            "/dashboard/logout",
            headers={**self.same_origin, "cookie": lib_cookie_v1},
        )
        self.assertEqual(logout_resp.status_code, 303)
        self.assertIsNone(self.store.get_dashboard_session(lib_raw_logout))
        self.assertEqual(
            client_v1.request("GET", "/dashboard/librarian", headers={"cookie": lib_cookie_v1}).status_code,
            401,
        )

        # Re-login as env librarian, then simulate server restart with rotated env passwords
        lib_cookie_v1_fresh = _login_on(client_v1, "librarian", "lib-pass-v1")
        admin_raw_v1, _ = _split_session_cookie(admin_val_v1)
        lib_raw_v1, _ = _split_session_cookie(lib_cookie_v1_fresh.split("=", 1)[1])

        client_v2 = _make_client("admin-pass-v2", "lib-pass-v2")

        # Old env admin & env librarian cookies immediately fail and purge their DB session rows
        self.assertEqual(
            client_v2.request("GET", "/dashboard/admin", headers={"cookie": admin_cookie_v1}).status_code,
            401,
        )
        self.assertIsNone(self.store.get_dashboard_session(admin_raw_v1))

        self.assertEqual(
            client_v2.request("GET", "/dashboard/librarian", headers={"cookie": lib_cookie_v1_fresh}).status_code,
            401,
        )
        self.assertIsNone(self.store.get_dashboard_session(lib_raw_v1))

        # Untagged raw token for env account is also rejected
        forged_raw = self.store.create_dashboard_session("admin", "admin", ttl_seconds=600)
        self.assertEqual(
            client_v2.request(
                "GET",
                "/dashboard/admin",
                headers={"cookie": f"library_dashboard_session={forged_raw}"},
            ).status_code,
            401,
        )
        self.assertIsNone(self.store.get_dashboard_session(forged_raw))

        # DB-backed user session continues working seamlessly across env password rotation
        self.assertEqual(
            client_v2.request("GET", "/dashboard/librarian", headers={"cookie": db_cookie}).status_code,
            200,
        )

        # Break-glass env_admin when DB 'admin' row is inactive:
        # 1) Old untagged DB admin cookie must NOT be upgraded to env_admin once DB admin is disabled
        self.store.create_dashboard_user(
            username="admin",
            password="db-admin-password-1",
            display_name="DB管理员",
            role="admin",
        )
        db_admin_cookie = _login_on(client_v2, "admin", "db-admin-password-1")
        self.assertNotIn(".", db_admin_cookie.split("=", 1)[1])
        self.store.update_dashboard_user("admin", is_active=False, has_bootstrap_admin=True)
        self.assertEqual(
            client_v2.request("GET", "/dashboard/admin", headers={"cookie": db_admin_cookie}).status_code,
            401,
        )

        # 2) Break-glass login with current env admin_password works, and invalidates when rotated again
        breakglass_cookie_v2 = _login_on(client_v2, "admin", "admin-pass-v2")
        self.assertIn(".", breakglass_cookie_v2.split("=", 1)[1])
        self.assertEqual(
            client_v2.request("GET", "/dashboard/admin", headers={"cookie": breakglass_cookie_v2}).status_code,
            200,
        )
        client_v3 = _make_client("admin-pass-v3", "lib-pass-v2")
        bg_raw_v2, _ = _split_session_cookie(breakglass_cookie_v2.split("=", 1)[1])
        self.assertEqual(
            client_v3.request("GET", "/dashboard/admin", headers={"cookie": breakglass_cookie_v2}).status_code,
            401,
        )
        self.assertIsNone(self.store.get_dashboard_session(bg_raw_v2))

    def test_concurrent_staff_replies_serialized_per_reader_against_quota(self):
        import threading
        from support_backend.pipeline import _ReaderReplyLockPool

        # Seed reader A with an inbox message, an open staff case, and 4 prior sent replies (1 slot left of 5)
        ev_a = self.store.ingest_event(
            {
                "to_user": "gh_lib",
                "from_user": "o_reader_race_a",
                "msg_type": "text",
                "msg_id": "m_race_a",
                "content": "请问静音舱怎么预约？",
            },
            FilterDecision(category="question", reason="q", normalized_text="请问静音舱怎么预约"),
        )
        case_a = self.store.create_staff_case(
            account_id="gh_lib",
            reader_id="o_reader_race_a",
            summary="静音舱咨询",
            latest_message="请问静音舱怎么预约？",
            source_event_seq=ev_a.seq,
        )
        for i in range(4):
            self.store.record_outbound_reply(
                account_id="gh_lib",
                reader_id="o_reader_race_a",
                trigger_kind="staff_case_reply",
                trigger_ref_id=case_a.case_id,
                content=f"历史回复 {i}",
                delivery_mode="direct_https",
                status="sent",
            )
        self.assertEqual(
            self.store.get_reader_reply_quota("gh_lib", "o_reader_race_a")["quota_remaining"],
            1,
        )

        # Seed reader B to verify different readers are NOT blocked by reader A's lock
        ev_b = self.store.ingest_event(
            {
                "to_user": "gh_lib",
                "from_user": "o_reader_race_b",
                "msg_type": "text",
                "msg_id": "m_race_b",
                "content": "请问借书证怎么补办？",
            },
            FilterDecision(category="question", reason="q", normalized_text="请问借书证怎么补办"),
        )
        case_b = self.store.create_staff_case(
            account_id="gh_lib",
            reader_id="o_reader_race_b",
            summary="借书证补办",
            latest_message="请问借书证怎么补办？",
            source_event_seq=ev_b.seq,
        )

        sent_calls: list[tuple[str, str]] = []
        sent_lock = threading.Lock()
        reader_a_entered = threading.Event()
        allow_reader_a_finish = threading.Event()

        def gated_send(to_user: str, content: str) -> dict[str, object]:
            with sent_lock:
                sent_calls.append((to_user, content))
            if to_user == "o_reader_race_a":
                reader_a_entered.set()
                allow_reader_a_finish.wait(timeout=3.0)
            return {"ok": True, "errcode": 0, "errmsg": "ok", "duration_ms": 10}

        race_pipeline = SupportPipeline(
            self.store,
            send_text_fn=gated_send,
            auto_reply_enabled=False,
        )
        race_app = FastAPI()
        race_app.include_router(
            create_dashboard_router(
                admin_password="admin-secret-password",
                public_origin="https://dashboard.example",
            )
        )
        race_app.state.support_pipeline = race_pipeline
        race_app.state.support_responder = self.responder

        race_client = _CookieASGIClient(race_app)
        login_resp = race_client.request(
            "POST",
            "/dashboard/login",
            body=urlencode({"username": "admin", "password": "admin-secret-password"}).encode(),
            headers=self.same_origin,
        )
        admin_cookie = _extract_cookie(login_resp.set_cookies, "library_dashboard_session")

        async def _post_async(path: str, reply_text: str, seq: int) -> tuple[int, dict[str, str]]:
            body = urlencode({"reply_text": reply_text, "reader_event_snapshot": seq}).encode()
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
            delivered = False
            resp_start: dict[str, object] = {}

            async def receive():
                nonlocal delivered
                if not delivered:
                    delivered = True
                    return {"type": "http.request", "body": body, "more_body": False}
                return {"type": "http.disconnect"}

            async def send(message):
                if message["type"] == "http.response.start":
                    resp_start.update(message)

            await race_app(scope, receive, send)
            hdrs = {
                k.decode("latin-1").lower(): v.decode("latin-1")
                for k, v in resp_start.get("headers", [])
            }
            return int(resp_start["status"]), hdrs

        async def _scenario():
            # Launch first reply to reader A (case route) and wait until it enters send_text_fn
            t_a1 = asyncio.create_task(
                _post_async(f"/dashboard/librarian/cases/{case_a.case_id}/reply", "回复A-1", ev_a.seq)
            )
            entered = await asyncio.to_thread(reader_a_entered.wait, 3.0)
            self.assertTrue(entered)

            # Concurrently launch inbox reply + second case reply for the SAME reader A
            t_a2 = asyncio.create_task(
                _post_async(f"/dashboard/librarian/inbox/{ev_a.seq}/reply", "回复A-2", ev_a.seq)
            )
            t_a3 = asyncio.create_task(
                _post_async(f"/dashboard/librarian/cases/{case_a.case_id}/reply", "回复A-3", ev_a.seq)
            )

            # Reply to reader B MUST complete immediately even while reader A's lock is held
            status_b, hdrs_b = await _post_async(
                f"/dashboard/librarian/cases/{case_b.case_id}/reply",
                "回复B-1",
                ev_b.seq,
            )
            self.assertEqual(status_b, 303)
            self.assertIn("result=replied", hdrs_b.get("location", ""))

            # Give t_a2 and t_a3 several ticks to confirm neither bypassed reader A's lock
            for _ in range(5):
                await asyncio.sleep(0.01)
            with sent_lock:
                a_calls_while_locked = [c for c in sent_calls if c[0] == "o_reader_race_a"]
            self.assertEqual(len(a_calls_while_locked), 1)

            allow_reader_a_finish.set()
            r1, r2, r3 = await asyncio.gather(t_a1, t_a2, t_a3)
            return r1, r2, r3

        (s1, h1), (s2, h2), (s3, h3) = asyncio.run(_scenario())
        self.assertEqual((s1, s2, s3), (303, 303, 303))
        self.assertIn("result=replied", h1.get("location", ""))
        self.assertIn("result=quota-blocked", h2.get("location", ""))
        self.assertIn("result=quota-blocked", h3.get("location", ""))

        # Strictly 1 outbound send for reader A (quota never exceeded) and 1 for reader B
        a_sent = [c for c in sent_calls if c[0] == "o_reader_race_a"]
        b_sent = [c for c in sent_calls if c[0] == "o_reader_race_b"]
        self.assertEqual(len(a_sent), 1)
        self.assertEqual(len(b_sent), 1)
        self.assertEqual(
            self.store.get_reader_reply_quota("gh_lib", "o_reader_race_a")["quota_remaining"],
            0,
        )

        # Verify _ReaderReplyLockPool drops entries back to 0 when no coroutines hold/wait on them
        async def _verify_pool_cleanup():
            pool = _ReaderReplyLockPool()
            async with pool.acquire("gh_lib", "r1"):
                self.assertEqual(len(pool._entries), 1)
            self.assertEqual(len(pool._entries), 0)

        asyncio.run(_verify_pool_cleanup())

    def test_send_shadow_reply_route_rbac_csrf_idempotency_quota_and_failure(self):
        # Create a view-only librarian (no reply_reader) and a replying librarian
        self.store.create_dashboard_user(
            username="shadow_viewer",
            display_name="只读馆员",
            password="ViewerPassword#123",
            role="librarian",
            department="circulation",
            permissions=["view_workbench"],
        )
        self.store.create_dashboard_user(
            username="shadow_sender",
            display_name="发信馆员",
            password="SenderPassword#123",
            role="librarian",
            department="circulation",
            permissions=["view_workbench", "reply_reader"],
        )
        viewer_cookie = self._login("shadow_viewer", "ViewerPassword#123")
        sender_cookie = self._login("shadow_sender", "SenderPassword#123")

        # Keep auto_reply_enabled=False to prove shadow release bypasses auto-reply gating
        self.pipeline.auto_reply_enabled = False

        ev_a = self.store.ingest_event(
            {
                "transport": "cloud",
                "msg_type": "text",
                "event": "",
                "msg_id": "sh-route-a",
                "from_user": "o_reader_shadow_a",
                "to_user": "gh_lib",
                "content": "请问图书馆几点闭馆？",
                "create_time": str(int(self.now[0])),
            },
            classify_message(msg_type="text", content="请问图书馆几点闭馆？"),
            client_ip="",
        )
        assert ev_a.batch is not None
        shadow_id = self.store.record_outbound_reply(
            account_id="gh_lib",
            reader_id="o_reader_shadow_a",
            trigger_kind="preset_exact",
            trigger_ref_id=ev_a.batch.batch_id,
            content="图书馆每日 22:00 闭馆。",
            delivery_mode="shadow",
            status="shadow",
            now_epoch=self.now[0] + 1,
        )

        ev_b = self.store.ingest_event(
            {
                "transport": "cloud",
                "msg_type": "text",
                "event": "",
                "msg_id": "sh-route-b",
                "from_user": "o_reader_shadow_b",
                "to_user": "gh_lib",
                "content": "另一个读者的问题",
                "create_time": str(int(self.now[0])),
            },
            classify_message(msg_type="text", content="另一个读者的问题"),
            client_ip="",
        )

        send_url = f"/dashboard/librarian/inbox/{ev_a.seq}/shadow/{shadow_id}/send"
        unconfirmed_body = urlencode({"view": "inbox", "show": "open", "inbox_filter": "all"}).encode()
        form_body = urlencode(
            {"view": "inbox", "show": "open", "inbox_filter": "all", "confirm": "yes"}
        ).encode()

        # 1) Librarian page shows shadow buttons & fill-shadow JS handler for sender, hides for viewer
        sender_page = self.client.request(
            "GET", "/dashboard/librarian?view=inbox", headers={"cookie": sender_cookie}
        )
        self.assertEqual(sender_page.status_code, 200)
        self.assertIn(send_url, sender_page.text)
        self.assertIn('class="shadow-send-details"', sender_page.text)
        self.assertIn("采用并发送", sender_page.text)
        self.assertIn("确认发送", sender_page.text)
        self.assertIn('data-fill-shadow="1"', sender_page.text)
        self.assertIn("button[data-fill-shadow]", sender_page.text)

        # 1b) Missing confirm=yes is rejected as invalid without sending
        missing_confirm = self.client.request(
            "POST", send_url, body=unconfirmed_body, headers={**self.same_origin, "cookie": sender_cookie}
        )
        self.assertEqual(missing_confirm.status_code, 303)
        self.assertIn("result=invalid", missing_confirm.headers["location"])
        self.assertEqual(len(self.sent_messages), 0)

        viewer_page = self.client.request(
            "GET", "/dashboard/librarian?view=inbox", headers={"cookie": viewer_cookie}
        )
        self.assertEqual(viewer_page.status_code, 200)
        self.assertNotIn(send_url, viewer_page.text)
        self.assertNotIn("采用并发送", viewer_page.text)

        # 2) RBAC: viewer without reply_reader is denied (403)
        denied = self.client.request(
            "POST", send_url, body=form_body, headers={**self.same_origin, "cookie": viewer_cookie}
        )
        self.assertEqual(denied.status_code, 403)

        # 3) CSRF: cross-origin request is rejected (403)
        csrf_bad = self.client.request(
            "POST",
            send_url,
            body=form_body,
            headers={
                "origin": "https://evil.example",
                "content-type": "application/x-www-form-urlencoded",
                "cookie": sender_cookie,
            },
        )
        self.assertEqual(csrf_bad.status_code, 403)

        # 4) Cross-event tampering (ev_b.seq + ev_a's shadow_id) returns not-found without sending
        mismatch = self.client.request(
            "POST",
            f"/dashboard/librarian/inbox/{ev_b.seq}/shadow/{shadow_id}/send",
            body=form_body,
            headers={**self.same_origin, "cookie": sender_cookie},
        )
        self.assertEqual(mismatch.status_code, 303)
        self.assertIn("result=not-found", mismatch.headers["location"])
        self.assertEqual(len(self.sent_messages), 0)

        # 5) Failed WeChat send leaves DB row in 'shadow' so librarian can retry
        orig_send_fn = self.pipeline.send_text_fn
        self.pipeline.send_text_fn = lambda to_user, text: {
            "ok": False,
            "errcode": 45015,
            "errmsg": "response out of time limit",
            "duration_ms": 15,
            "mode": "direct_https",
        }
        try:
            failed = self.client.request(
                "POST", send_url, body=form_body, headers={**self.same_origin, "cookie": sender_cookie}
            )
            self.assertEqual(failed.status_code, 303)
            self.assertIn("result=send-failed", failed.headers["location"])
            target_after_fail = self.store.get_inbox_shadow_reply_target(ev_a.seq, shadow_id)
            assert target_after_fail is not None
            self.assertEqual(target_after_fail["status"], "shadow")
        finally:
            self.pipeline.send_text_fn = orig_send_fn

        # 6) Successful send delivers text, promotes row to sent, records operator, and consumes 1 quota
        self.now[0] += 60
        ok_resp = self.client.request(
            "POST", send_url, body=form_body, headers={**self.same_origin, "cookie": sender_cookie}
        )
        self.assertEqual(ok_resp.status_code, 303)
        self.assertIn("result=shadow-sent", ok_resp.headers["location"])
        self.assertEqual(len(self.sent_messages), 1)
        self.assertEqual(self.sent_messages[0], ("o_reader_shadow_a", "图书馆每日 22:00 闭馆。"))
        self.assertEqual(
            self.store.get_reader_reply_quota("gh_lib", "o_reader_shadow_a")["sent_in_window"],
            1,
        )
        target_after_send = self.store.get_inbox_shadow_reply_target(ev_a.seq, shadow_id)
        assert target_after_send is not None
        self.assertEqual(target_after_send["status"], "sent")

        # Librarian inbox now shows operator confirmation and hides shadow send controls
        after_page = self.client.request(
            "GET", "/dashboard/librarian?view=inbox&result=shadow-sent", headers={"cookie": sender_cookie}
        )
        self.assertEqual(after_page.status_code, 200)
        self.assertIn("已将智能客服的参考回复通过微信发送给读者", after_page.text)
        self.assertIn("智能客服（发信馆员（shadow_sender） · 流通部 确认发送）", after_page.text)
        self.assertNotIn(send_url, after_page.text)

        # 7) Re-posting same shadow URL is idempotent and does NOT double-send
        dup_resp = self.client.request(
            "POST", send_url, body=form_body, headers={**self.same_origin, "cookie": sender_cookie}
        )
        self.assertEqual(dup_resp.status_code, 303)
        self.assertIn("result=shadow-already-sent", dup_resp.headers["location"])
        self.assertEqual(len(self.sent_messages), 1)

        # 8) Exhausted 5/5 quota blocks sending another shadow reply
        ev_c = self.store.ingest_event(
            {
                "transport": "cloud",
                "msg_type": "text",
                "event": "",
                "msg_id": "sh-route-c",
                "from_user": "o_reader_shadow_quota",
                "to_user": "gh_lib",
                "content": "额度用尽测试",
                "create_time": str(int(self.now[0])),
            },
            classify_message(msg_type="text", content="额度用尽测试"),
            client_ip="",
        )
        assert ev_c.batch is not None
        for idx in range(5):
            self.store.record_outbound_reply(
                account_id="gh_lib",
                reader_id="o_reader_shadow_quota",
                trigger_kind="staff_dashboard_reply",
                trigger_ref_id=ev_c.seq,
                content=f"已发 {idx}",
                delivery_mode="direct_https",
                status="sent",
                now_epoch=self.now[0] + idx + 1,
            )
        shadow_quota_id = self.store.record_outbound_reply(
            account_id="gh_lib",
            reader_id="o_reader_shadow_quota",
            trigger_kind="preset_exact",
            trigger_ref_id=ev_c.batch.batch_id,
            content="额度已满时的影子草稿。",
            delivery_mode="shadow",
            status="shadow",
            now_epoch=self.now[0] + 10,
        )
        quota_resp = self.client.request(
            "POST",
            f"/dashboard/librarian/inbox/{ev_c.seq}/shadow/{shadow_quota_id}/send",
            body=form_body,
            headers={**self.same_origin, "cookie": sender_cookie},
        )
        self.assertEqual(quota_resp.status_code, 303)
        self.assertIn("result=quota-blocked", quota_resp.headers["location"])
        self.assertEqual(len(self.sent_messages), 1)

        # 9) Ignored messages retain the collapsed draft; confirming shadow-send un-ignores them
        self.now[0] += 10
        ev_d = self.store.ingest_event(
            {
                "transport": "cloud",
                "msg_type": "text",
                "event": "",
                "msg_id": "sh-route-d",
                "from_user": "o_reader_shadow_ignore",
                "to_user": "gh_lib",
                "content": "忽略后隐藏草稿测试",
                "create_time": str(int(self.now[0])),
            },
            classify_message(msg_type="text", content="忽略后隐藏草稿测试"),
            client_ip="",
        )
        assert ev_d.batch is not None
        shadow_d_id = self.store.record_outbound_reply(
            account_id="gh_lib",
            reader_id="o_reader_shadow_ignore",
            trigger_kind="preset_exact",
            trigger_ref_id=ev_d.batch.batch_id,
            content="忽略消息对应的参考草稿。",
            delivery_mode="shadow",
            status="shadow",
            now_epoch=self.now[0] + 1,
        )
        self.assertIsNotNone(self.store.ignore_inbox_event(ev_d.seq, ignored_by="shadow_sender"))
        ignored_page = self.client.request(
            "GET", "/dashboard/librarian?view=inbox", headers={"cookie": sender_cookie}
        )
        self.assertEqual(ignored_page.status_code, 200)
        self.assertIn(f'data-inbox-toggle-key="auto-{ev_d.seq}"', ignored_page.text)
        self.assertIn('inbox-reply-toggle">智能客服参考草稿</summary>', ignored_page.text)

        send_d_resp = self.client.request(
            "POST",
            f"/dashboard/librarian/inbox/{ev_d.seq}/shadow/{shadow_d_id}/send",
            body=form_body,
            headers={**self.same_origin, "cookie": sender_cookie},
        )
        self.assertEqual(send_d_resp.status_code, 303)
        self.assertIn("result=shadow-sent", send_d_resp.headers["location"])
        inbox_after_d = {row["seq"]: row for row in self.store.list_librarian_inbox(limit=20)}
        self.assertFalse(inbox_after_d[ev_d.seq]["ignored"])

    def test_self_service_password_change_librarian_admin_and_guards(self):
        # 1) Unauthenticated access: HTML redirects to login with next, non-HTML returns 401
        unauth_html = self.client.request(
            "GET", "/dashboard/account/password", headers={"accept": "text/html"}
        )
        self.assertEqual(unauth_html.status_code, 303)
        self.assertEqual(
            unauth_html.headers["location"],
            "/dashboard/login?next=/dashboard/account/password",
        )
        unauth_api = self.client.request("GET", "/dashboard/account/password")
        self.assertEqual(unauth_api.status_code, 401)

        # Seed DB librarian (zero permissions), DB admin, and a bystander DB user
        self.store.create_dashboard_user(
            username="lib_self",
            password="LibOldPassword#1",
            display_name="自助馆员",
            role="librarian",
            permissions=(),
        )
        self.store.create_dashboard_user(
            username="admin_self",
            password="AdmOldPassword#1",
            display_name="自助管理员",
            role="admin",
        )
        self.store.create_dashboard_user(
            username="bystander_u",
            password="KeepBystander#1",
            display_name="旁观馆员",
            role="librarian",
            permissions=("view_workbench",),
        )

        # 2) DB librarian (even with zero permissions) sees page + sidebar link and can change own password
        lib_cookie_a = self._login("lib_self", "LibOldPassword#1")
        lib_cookie_b = self._login("lib_self", "LibOldPassword#1")
        lib_page = self.client.request(
            "GET", "/dashboard/account/password", headers={"cookie": lib_cookie_a}
        )
        self.assertEqual(lib_page.status_code, 200)
        self.assertIn('action="/dashboard/account/password"', lib_page.text)
        self.assertIn('href="/dashboard/account/password" aria-current="page"', lib_page.text)

        # Cross-origin CSRF blocked
        csrf_bad = self.client.request(
            "POST",
            "/dashboard/account/password",
            body=urlencode(
                {
                    "current_password": "LibOldPassword#1",
                    "new_password": "LibNewPassword#2",
                    "confirm_password": "LibNewPassword#2",
                }
            ).encode(),
            headers={"origin": "https://evil.example.com", "cookie": lib_cookie_a},
        )
        self.assertEqual(csrf_bad.status_code, 403)

        # Validation guards: mismatch, invalid policy, wrong current, same password
        mismatch = self.client.request(
            "POST",
            "/dashboard/account/password",
            body=urlencode(
                {
                    "current_password": "LibOldPassword#1",
                    "new_password": "LibNewPassword#2",
                    "confirm_password": "DifferentPass#2",
                }
            ).encode(),
            headers={**self.same_origin, "cookie": lib_cookie_a},
        )
        self.assertEqual(mismatch.status_code, 303)
        self.assertIn("result=mismatch", mismatch.headers["location"])

        short_pw = self.client.request(
            "POST",
            "/dashboard/account/password",
            body=urlencode(
                {
                    "current_password": "LibOldPassword#1",
                    "new_password": "12345",
                    "confirm_password": "12345",
                }
            ).encode(),
            headers={**self.same_origin, "cookie": lib_cookie_a},
        )
        self.assertEqual(short_pw.status_code, 303)
        self.assertIn("result=invalid", short_pw.headers["location"])

        wrong_cur = self.client.request(
            "POST",
            "/dashboard/account/password",
            body=urlencode(
                {
                    "current_password": "WrongOldPassword",
                    "new_password": "LibNewPassword#2",
                    "confirm_password": "LibNewPassword#2",
                }
            ).encode(),
            headers={**self.same_origin, "cookie": lib_cookie_a},
        )
        self.assertEqual(wrong_cur.status_code, 303)
        self.assertIn("result=wrong-current", wrong_cur.headers["location"])

        same_pw = self.client.request(
            "POST",
            "/dashboard/account/password",
            body=urlencode(
                {
                    "current_password": "LibOldPassword#1",
                    "new_password": "LibOldPassword#1",
                    "confirm_password": "LibOldPassword#1",
                }
            ).encode(),
            headers={**self.same_origin, "cookie": lib_cookie_a},
        )
        self.assertEqual(same_pw.status_code, 303)
        self.assertIn("result=same", same_pw.headers["location"])

        # Successful change ignores spoofed `username` field, revokes all sessions, clears cookie, redirects to login notice
        ok_lib = self.client.request(
            "POST",
            "/dashboard/account/password",
            body=urlencode(
                {
                    "username": "bystander_u",
                    "current_password": "LibOldPassword#1",
                    "new_password": "LibNewPassword#2",
                    "confirm_password": "LibNewPassword#2",
                }
            ).encode(),
            headers={**self.same_origin, "cookie": lib_cookie_a},
        )
        self.assertEqual(ok_lib.status_code, 303)
        self.assertEqual(ok_lib.headers["location"], "/dashboard/login?notice=pw-changed")
        self.assertIn("Max-Age=0", ok_lib.headers.get("set-cookie", ""))

        # Both old librarian sessions immediately fail
        self.assertEqual(
            self.client.request("GET", "/dashboard/account/password", headers={"cookie": lib_cookie_a}).status_code,
            401,
        )
        self.assertEqual(
            self.client.request("GET", "/dashboard/account/password", headers={"cookie": lib_cookie_b}).status_code,
            401,
        )
        # Login page shows friendly confirmation banner
        login_notice_page = self.client.request("GET", "/dashboard/login?notice=pw-changed")
        self.assertEqual(login_notice_page.status_code, 200)
        self.assertIn("密码已修改，请使用新密码重新登录。", login_notice_page.text)
        # Old password rejected, new password works, bystander unaffected
        self.assertEqual(
            self.client.request(
                "POST",
                "/dashboard/login",
                body=urlencode({"username": "lib_self", "password": "LibOldPassword#1"}).encode(),
                headers=self.same_origin,
            ).status_code,
            401,
        )
        self._login("lib_self", "LibNewPassword#2")
        self._login("bystander_u", "KeepBystander#1")

        # 3) DB admin also sees sidebar link and can self-service change own password
        admin_cookie_a = self._login("admin_self", "AdmOldPassword#1")
        admin_cookie_b = self._login("admin_self", "AdmOldPassword#1")
        admin_overview = self.client.request(
            "GET", "/dashboard/admin", headers={"cookie": admin_cookie_a}
        )
        self.assertEqual(admin_overview.status_code, 200)
        self.assertIn('href="/dashboard/account/password"', admin_overview.text)

        ok_admin = self.client.request(
            "POST",
            "/dashboard/account/password",
            body=urlencode(
                {
                    "current_password": "AdmOldPassword#1",
                    "new_password": "AdmNewPassword#2",
                    "confirm_password": "AdmNewPassword#2",
                }
            ).encode(),
            headers={**self.same_origin, "cookie": admin_cookie_a},
        )
        self.assertEqual(ok_admin.status_code, 303)
        self.assertEqual(ok_admin.headers["location"], "/dashboard/login?notice=pw-changed")
        self.assertEqual(
            self.client.request("GET", "/dashboard/admin", headers={"cookie": admin_cookie_a}).status_code,
            401,
        )
        self.assertEqual(
            self.client.request("GET", "/dashboard/admin", headers={"cookie": admin_cookie_b}).status_code,
            401,
        )
        new_admin_cookie = self._login("admin_self", "AdmNewPassword#2")
        self.assertEqual(
            self.client.request("GET", "/dashboard/admin", headers={"cookie": new_admin_cookie}).status_code,
            200,
        )

        # 4) Rate limiting after repeated wrong current password attempts (5 per 5m per IP/account; 1 already recorded for lib_self on this IP)
        for _ in range(4):
            r_fail = self.client.request(
                "POST",
                "/dashboard/account/password",
                body=urlencode(
                    {
                        "current_password": "WrongAgain#123",
                        "new_password": "AdmNewPassword#3",
                        "confirm_password": "AdmNewPassword#3",
                    }
                ).encode(),
                headers={**self.same_origin, "cookie": new_admin_cookie},
            )
            self.assertEqual(r_fail.status_code, 303)
            self.assertIn("result=wrong-current", r_fail.headers["location"])
        r_limited = self.client.request(
            "POST",
            "/dashboard/account/password",
            body=urlencode(
                {
                    "current_password": "AdmNewPassword#2",
                    "new_password": "AdmNewPassword#3",
                    "confirm_password": "AdmNewPassword#3",
                }
            ).encode(),
            headers={**self.same_origin, "cookie": new_admin_cookie},
        )
        self.assertEqual(r_limited.status_code, 303)
        self.assertIn("result=rate-limited", r_limited.headers["location"])

        # 5) Env bootstrap admin & librarian see read-only guidance and POST returns env-managed without creating DB rows
        env_admin_cookie = self._login("admin", "admin-secret-password")
        env_admin_get = self.client.request(
            "GET", "/dashboard/account/password", headers={"cookie": env_admin_cookie}
        )
        self.assertEqual(env_admin_get.status_code, 200)
        self.assertNotIn('action="/dashboard/account/password"', env_admin_get.text)
        self.assertIn("SUPPORT_DASHBOARD_ADMIN_PASSWORD", env_admin_get.text)
        env_admin_post = self.client.request(
            "POST",
            "/dashboard/account/password",
            body=urlencode(
                {
                    "current_password": "admin-secret-password",
                    "new_password": "TryOverride#123",
                    "confirm_password": "TryOverride#123",
                }
            ).encode(),
            headers={**self.same_origin, "cookie": env_admin_cookie},
        )
        self.assertEqual(env_admin_post.status_code, 303)
        self.assertIn("result=env-managed", env_admin_post.headers["location"])
        self.assertIsNone(self.store.get_dashboard_user("admin"))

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
        env_lib_client = _CookieASGIClient(env_lib_app)
        env_lib_login = env_lib_client.request(
            "POST",
            "/dashboard/login",
            body=urlencode(
                {"username": "librarian", "password": "librarian-secret-password"}
            ).encode(),
            headers=self.same_origin,
        )
        self.assertEqual(env_lib_login.status_code, 303)
        env_lib_cookie = env_lib_login.headers["set-cookie"].split(";", 1)[0]
        env_lib_get = env_lib_client.request(
            "GET", "/dashboard/account/password", headers={"cookie": env_lib_cookie}
        )
        self.assertEqual(env_lib_get.status_code, 200)
        self.assertNotIn('action="/dashboard/account/password"', env_lib_get.text)
        self.assertIn("系统内置的公共馆员账号", env_lib_get.text)
        self.assertNotIn("SUPPORT_DASHBOARD_LIBRARIAN_PASSWORD", env_lib_get.text)
        self.assertNotIn("环境变量", env_lib_get.text)
        env_lib_post = env_lib_client.request(
            "POST",
            "/dashboard/account/password",
            body=urlencode(
                {
                    "current_password": "librarian-secret-password",
                    "new_password": "TryOverride#123",
                    "confirm_password": "TryOverride#123",
                }
            ).encode(),
            headers={**self.same_origin, "cookie": env_lib_cookie},
        )
        self.assertEqual(env_lib_post.status_code, 303)
        self.assertIn("result=env-managed", env_lib_post.headers["location"])
        self.assertIsNone(self.store.get_dashboard_user("librarian"))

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
