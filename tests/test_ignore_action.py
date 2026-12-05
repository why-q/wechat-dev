"""Unit and route tests for librarian ignore / restore actions (cases + inbox)."""

from __future__ import annotations

import asyncio
import base64
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from urllib.parse import urlencode, urlsplit

from fastapi import FastAPI

from support_backend import SupportPipeline, SupportStore
from support_backend.auth import PERM_VIEW_WORKBENCH
from support_backend.dashboard import create_dashboard_router
from support_backend.dashboard_inbox import format_inbox_history_payload, render_inbox
from support_backend.dashboard_librarian import render_librarian_workbench
from support_backend.eval_export import export_eval_candidates
from support_backend.filters import classify_message
from support_backend.schema import SCHEMA_VERSION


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
        for key, value in response_start.get("headers", []):
            response_headers[key.decode("latin-1").lower()] = value.decode("latin-1")
        return SimpleNamespace(
            status_code=response_start["status"],
            headers=response_headers,
            text=response_body.decode("utf-8", errors="replace"),
        )


def _basic_auth(username: str, password: str) -> dict[str, str]:
    token = base64.b64encode(f"{username}:{password}".encode("utf-8")).decode("ascii")
    return {"authorization": f"Basic {token}"}


class IgnoreStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name)
        self.now = 1_800_000_000.0
        self.store = SupportStore(self.root / "ignore.db", clock=lambda: self.now)

    def tearDown(self) -> None:
        self.store.close()
        self.tempdir.cleanup()

    def test_schema_v11_migration_adds_ignored_columns_to_v10_db(self) -> None:
        self.assertGreaterEqual(SCHEMA_VERSION, 11)
        legacy_db = self.root / "v10.db"
        conn = sqlite3.connect(str(legacy_db))
        conn.executescript(
            """
            CREATE TABLE schema_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            INSERT INTO schema_meta(key, value) VALUES('schema_version', '10');
            CREATE TABLE inbound_events (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                dedup_key TEXT UNIQUE,
                transport TEXT NOT NULL,
                received_at_epoch REAL NOT NULL,
                received_at_utc TEXT NOT NULL,
                create_time TEXT NOT NULL,
                account_id TEXT NOT NULL,
                reader_id TEXT NOT NULL,
                msg_type TEXT NOT NULL,
                event TEXT NOT NULL,
                msg_id TEXT,
                content TEXT NOT NULL,
                filter_category TEXT NOT NULL,
                filter_reason TEXT NOT NULL,
                batch_id INTEGER,
                staff_case_id INTEGER,
                feedback_id INTEGER,
                client_ip TEXT NOT NULL,
                wx_headers_json TEXT NOT NULL,
                raw_body TEXT NOT NULL,
                expires_at_epoch REAL,
                link_meta_json TEXT NOT NULL DEFAULT '',
                context_consumed_at_epoch REAL
            );
            """
        )
        conn.commit()
        conn.close()

        migrated = SupportStore(legacy_db, clock=lambda: self.now)
        try:
            self.assertEqual(migrated.overview_metrics()["schema_version"], SCHEMA_VERSION)
            with migrated._lock:
                cols = {
                    str(r["name"])
                    for r in migrated._conn.execute("PRAGMA table_info(inbound_events)").fetchall()
                }
            self.assertIn("ignored_at_epoch", cols)
            self.assertIn("ignored_by", cols)
        finally:
            migrated.close()

    def test_ignore_case_excludes_kpis_72h_reopen_notifications_and_eval_export(self) -> None:
        ing = self.store.ingest_event(
            {
                "transport": "cloud",
                "to_user": "gh_lib",
                "from_user": "reader_ad",
                "msg_type": "text",
                "msg_id": "m_ad_1",
                "content": "兼职刷单日结300加微信abc123",
            },
            classify_message("text", "兼职刷单日结300加微信abc123"),
        )
        case = self.store.create_staff_case(
            account_id="gh_lib",
            reader_id="reader_ad",
            summary="兼职刷单日结300加微信abc123",
            latest_message="兼职刷单日结300加微信abc123",
            source_event_seq=ing.seq,
            case_kind="staff_todo",
        )
        with self.store._lock, self.store._conn:
            self.store._conn.execute(
                "UPDATE inbound_events SET staff_case_id = ? WHERE seq = ?",
                (case.case_id, ing.seq),
            )

        self.now += 120.0
        ignored = self.store.ignore_staff_case(case.case_id, ignored_by="librarian_a")
        self.assertIsNotNone(ignored)
        assert ignored is not None
        self.assertEqual(ignored.status, "ignored")
        self.assertEqual(ignored.closed_by, "librarian_a")

        # 1) Excluded from open queues, today_stats, response_stats, recent_closed, notifications
        analytics_open = self.store.dashboard_librarian_analytics(include_closed=False)
        self.assertEqual(analytics_open["open_counts"]["total"], 0)
        self.assertEqual(analytics_open["today_stats"]["created"], 0)
        self.assertEqual(analytics_open["today_stats"]["closed"], 0)
        self.assertIsNone(analytics_open["response_stats"]["avg_minutes"])
        self.assertEqual(analytics_open["recent_closed"], [])
        self.assertEqual(self.store.poll_manual_reply_notifications()["open_count"], 0)

        # 2) Excluded from 72h follow-up & closed-case reopen
        self.assertIsNone(
            self.store.get_latest_active_staff_case("gh_lib", "reader_ad")
        )
        self.assertIsNone(
            self.store.find_recent_closed_matching_case(
                account_id="gh_lib",
                reader_id="reader_ad",
                merged_text="还是不行 兼职刷单日结300",
                reopen_window_seconds=72 * 3600.0,
            )
        )

        # 3) Linked inbox event marked ignored & hidden in unreplied view
        all_inbox = self.store.list_librarian_inbox(hide_auto_replied=False)
        self.assertEqual(len(all_inbox), 1)
        self.assertTrue(all_inbox[0]["ignored"])
        self.assertEqual(all_inbox[0]["ignored_by"], "librarian_a")
        self.assertEqual(self.store.count_librarian_inbox(hide_auto_replied=True), 0)
        self.assertEqual(self.store.list_librarian_inbox(hide_auto_replied=True), [])

        # 4) Visible in show=all (include_closed=True) with restore button and NO draft-preset button
        analytics_all = self.store.dashboard_librarian_analytics(include_closed=True)
        self.assertEqual(len(analytics_all["closed_cases"]), 1)
        self.assertEqual(analytics_all["closed_cases"][0]["status"], "ignored")
        wb_html = render_librarian_workbench(
            analytics_all,
            inbox_html="",
            active_view="cases",
            show_closed=True,
            can_reply=True,
            can_close=True,
            can_draft_preset=True,
        )
        self.assertIn("已忽略", wb_html)
        self.assertIn(f"/dashboard/librarian/cases/{case.case_id}/restore", wb_html)
        self.assertNotIn(f"/dashboard/librarian/cases/{case.case_id}/draft-preset", wb_html)

        # 5) Inbox history payload labels ignored case cleanly
        raw_hist = self.store.get_inbox_message_history(ing.seq)
        self.assertIsNotNone(raw_hist)
        assert raw_hist is not None
        formatted_hist = format_inbox_history_payload(raw_hist, can_reply=True)
        self.assertEqual(formatted_hist["case"]["status"], "ignored")
        self.assertEqual(formatted_hist["case"]["status_label"], "已忽略")

        # 6) Excluded from eval_export staff_cases candidates
        export_res = export_eval_candidates(
            db_path=self.root / "ignore.db",
            out_path=self.root / "candidates.jsonl",
            days=7,
            now_epoch=self.now,
        )
        self.assertEqual(export_res["exported_count"], 0)

        # 7) Restoring brings case back to open and clears event ignored flag
        restored = self.store.restore_ignored_staff_case(case.case_id)
        self.assertIsNotNone(restored)
        assert restored is not None
        self.assertEqual(restored.status, "open")
        self.assertEqual(self.store.dashboard_librarian_analytics()["open_counts"]["total"], 1)
        inbox_after = self.store.list_librarian_inbox(hide_auto_replied=True)
        self.assertEqual(len(inbox_after), 1)
        self.assertFalse(inbox_after[0]["ignored"])

    def test_ignore_inbox_event_syncs_linked_case_and_reply_unignores(self) -> None:
        ing = self.store.ingest_event(
            {
                "transport": "cloud",
                "to_user": "gh_lib",
                "from_user": "reader_fav",
                "msg_type": "text",
                "msg_id": "m_fav_1",
                "content": "收藏文章：周末做菜食谱合集 https://example.com/cook",
            },
            classify_message("text", "收藏文章：周末做菜食谱合集 https://example.com/cook"),
        )
        case = self.store.create_staff_case(
            account_id="gh_lib",
            reader_id="reader_fav",
            summary="收藏文章：周末做菜食谱合集",
            latest_message="收藏文章：周末做菜食谱合集 https://example.com/cook",
            source_event_seq=ing.seq,
            case_kind="staff_todo",
        )

        # Ignore from inbox -> linked open case also transitions to ignored
        res = self.store.ignore_inbox_event(ing.seq, ignored_by="librarian_b")
        self.assertIsNotNone(res)
        assert res is not None
        self.assertEqual(res["ignored_case_id"], case.case_id)
        self.assertEqual(self.store.get_staff_case_target(case.case_id)["status"], "ignored")

        # Inbox render shows 已忽略 + 撤销忽略
        html_all = render_inbox(self.store, can_reply=True, can_ignore=True, hide_auto_replied=False)
        self.assertIn("已忽略", html_all)
        self.assertIn(f"/dashboard/librarian/inbox/{ing.seq}/restore", html_all)

        # Replying to an ignored case clears ignored state on both case and inbox event
        ok = self.store.mark_staff_case_replied(case.case_id, "您好，有馆藏需要可随时咨询。", operator_username="librarian_b")
        self.assertTrue(ok)
        self.assertEqual(self.store.get_staff_case_target(case.case_id)["status"], "replied")
        inbox_now = self.store.list_librarian_inbox()
        self.assertFalse(inbox_now[0]["ignored"])


class IgnoreDashboardRouteTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name)
        self.now = 1_800_000_000.0
        self.store = SupportStore(self.root / "routes.db", clock=lambda: self.now)
        self.pipeline = SupportPipeline(self.store)
        self.app = FastAPI()
        self.app.state.support_pipeline = self.pipeline
        self.app.include_router(
            create_dashboard_router(
                admin_password="admin-test-password",
                librarian_password="librarian-test-password",
                public_origin="https://dashboard.example",
            )
        )
        self.client = _ASGIClient(self.app)
        self.csrf_headers = {
            "content-type": "application/x-www-form-urlencoded",
            "origin": "https://dashboard.example",
            "sec-fetch-site": "same-origin",
        }
        self.lib_headers = {**self.csrf_headers, **_basic_auth("librarian", "librarian-test-password")}

    def tearDown(self) -> None:
        self.store.close()
        self.tempdir.cleanup()

    def test_case_ignore_restore_and_emergency_confirm_gate(self) -> None:
        todo_case = self.store.create_staff_case(
            account_id="gh_lib",
            reader_id="r_todo",
            summary="校园代理日结兼职",
            latest_message="校园代理日结兼职",
            case_kind="staff_todo",
        )
        emg_case = self.store.create_staff_case(
            account_id="gh_lib",
            reader_id="r_emg",
            summary="我被反锁在三楼了",
            latest_message="我被反锁在三楼了",
            case_kind="emergency",
        )

        # Page renders 1-click ignore for todo and confirm drawer for emergency
        page = self.client.request(
            "GET",
            "/dashboard/librarian?view=cases",
            headers=_basic_auth("librarian", "librarian-test-password"),
        )
        self.assertEqual(page.status_code, 200)
        self.assertIn(f"/dashboard/librarian/cases/{todo_case.case_id}/ignore", page.text)
        self.assertIn("忽略（无需回复）", page.text)
        self.assertIn("忽略误报…", page.text)

        # Cross-origin blocked
        bad_origin = self.client.request(
            "POST",
            f"/dashboard/librarian/cases/{todo_case.case_id}/ignore",
            body=urlencode({"view": "cases"}).encode(),
            headers={**self.lib_headers, "origin": "https://evil.example"},
        )
        self.assertEqual(bad_origin.status_code, 403)

        # 1-click ignore succeeds for normal todo
        resp = self.client.request(
            "POST",
            f"/dashboard/librarian/cases/{todo_case.case_id}/ignore",
            body=urlencode({"view": "cases"}).encode(),
            headers=self.lib_headers,
        )
        self.assertEqual(resp.status_code, 303)
        self.assertEqual(resp.headers["location"], "/dashboard/librarian?view=cases&result=ignored")
        self.assertEqual(self.store.get_staff_case_target(todo_case.case_id)["status"], "ignored")

        # Emergency ignore requires confirm=yes
        emg_no_confirm = self.client.request(
            "POST",
            f"/dashboard/librarian/cases/{emg_case.case_id}/ignore",
            body=urlencode({"view": "cases"}).encode(),
            headers=self.lib_headers,
        )
        self.assertEqual(emg_no_confirm.status_code, 303)
        self.assertIn("result=invalid", emg_no_confirm.headers["location"])
        self.assertEqual(self.store.get_staff_case_target(emg_case.case_id)["status"], "open")

        emg_ok = self.client.request(
            "POST",
            f"/dashboard/librarian/cases/{emg_case.case_id}/ignore",
            body=urlencode({"view": "cases", "confirm": "yes"}).encode(),
            headers=self.lib_headers,
        )
        self.assertEqual(emg_ok.status_code, 303)
        self.assertIn("result=ignored", emg_ok.headers["location"])
        self.assertEqual(self.store.get_staff_case_target(emg_case.case_id)["status"], "ignored")

        # Restore works
        restored = self.client.request(
            "POST",
            f"/dashboard/librarian/cases/{todo_case.case_id}/restore",
            body=urlencode({"view": "cases", "show": "all"}).encode(),
            headers=self.lib_headers,
        )
        self.assertEqual(restored.status_code, 303)
        self.assertIn("result=restored", restored.headers["location"])
        self.assertEqual(self.store.get_staff_case_target(todo_case.case_id)["status"], "open")

    def test_inbox_ignore_restore_and_permission_enforcement(self) -> None:
        ing = self.store.ingest_event(
            {
                "transport": "cloud",
                "to_user": "gh_lib",
                "from_user": "r_inbox",
                "msg_type": "text",
                "msg_id": "m_ib_1",
                "content": "发错窗口啦 买菜清单：牛奶 鸡蛋",
            },
            classify_message("text", "发错窗口啦 买菜清单：牛奶 鸡蛋"),
        )

        # Read-only librarian without PERM_CLOSE_CASE gets 403
        self.store.create_dashboard_user(
            username="viewer_only",
            password="viewer-password",
            role="librarian",
            permissions=(PERM_VIEW_WORKBENCH,),
        )
        denied = self.client.request(
            "POST",
            f"/dashboard/librarian/inbox/{ing.seq}/ignore",
            body=urlencode({"view": "inbox"}).encode(),
            headers={**self.csrf_headers, **_basic_auth("viewer_only", "viewer-password")},
        )
        self.assertEqual(denied.status_code, 403)

        # Standard librarian ignores inbox event
        ignored = self.client.request(
            "POST",
            f"/dashboard/librarian/inbox/{ing.seq}/ignore",
            body=urlencode({"view": "inbox"}).encode(),
            headers=self.lib_headers,
        )
        self.assertEqual(ignored.status_code, 303)
        self.assertEqual(ignored.headers["location"], "/dashboard/librarian?view=inbox&result=inbox-ignored")
        self.assertTrue(self.store.list_librarian_inbox()[0]["ignored"])

        # Restore inbox event
        restored = self.client.request(
            "POST",
            f"/dashboard/librarian/inbox/{ing.seq}/restore",
            body=urlencode({"view": "inbox"}).encode(),
            headers=self.lib_headers,
        )
        self.assertEqual(restored.status_code, 303)
        self.assertEqual(restored.headers["location"], "/dashboard/librarian?view=inbox&result=inbox-restored")
        self.assertFalse(self.store.list_librarian_inbox()[0]["ignored"])


if __name__ == "__main__":
    unittest.main()
