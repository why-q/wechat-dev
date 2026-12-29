from __future__ import annotations

import asyncio
import json
from pathlib import Path
import stat
import threading
from typing import Any
import unittest
from unittest.mock import patch
from urllib.parse import urlencode
import relay_receiver
from support_backend import SupportPipeline, SupportStore
from support_backend import dashboard as dashboard_module
from support_backend.dashboard import CLEAR_HISTORY_CONFIRM_PHRASE
from support_backend.filters import FilterDecision
from tests.test_dashboard import _ASGIClient

if __package__:
    from tests._history_maintenance_fixtures import (
        _HistoryMaintenanceRouteTestsSupport,
    )
else:
    from _history_maintenance_fixtures import (
        _HistoryMaintenanceRouteTestsSupport,
    )

class HistoryMaintenanceRouteTests(_HistoryMaintenanceRouteTestsSupport):
    def test_staff_send_history_rejects_request_started_before_maintenance_finishes(self) -> None:
        question = "三楼漏水，请协助处理"
        event = self.store.ingest_event(
            {"to_user": "library", "from_user": "reader", "msg_type": "text", "msg_id": "restore-case", "content": question},
            FilterDecision(category="emergency", reason="urgent", normalized_text=question),
        )
        assert event.staff_case_id is not None
        backup = self.root / "restore-case.sqlite"
        self.store.export_sqlite_backup(backup)
        sends: list[str] = []

        def send_text(_reader: str, content: str) -> dict[str, bool]:
            sends.append(content)
            return {"ok": True}

        self.pipeline.send_text_fn = send_text
        path = f"/dashboard/librarian/cases/{event.staff_case_id}/reply"
        headers = {**self._admin_headers(same_origin=True), "accept": "application/json"}
        parse = dashboard_module._parse_librarian_reply_submission

        async def run() -> None:
            loop = asyncio.get_running_loop()
            restored = asyncio.Event()
            finish_restore = threading.Event()
            parsed = asyncio.Event()
            resume_request = threading.Event()

            def restore() -> None:
                self.store.restore_from_sqlite(backup)
                loop.call_soon_threadsafe(restored.set)
                if not finish_restore.wait(3):
                    raise TimeoutError("test did not finish restore")

            async def pause_submission(*args: Any, **kwargs: Any) -> Any:
                result = await parse(*args, **kwargs)
                loop.call_soon_threadsafe(parsed.set)
                if not await asyncio.to_thread(resume_request.wait, 3):
                    raise TimeoutError("test did not resume reply request")
                return result

            with patch.object(dashboard_module, "_parse_librarian_reply_submission", side_effect=pause_submission):
                maintenance = asyncio.create_task(self.pipeline._run_history_maintenance(restore))
                request = None
                try:
                    await asyncio.wait_for(restored.wait(), 2)
                    request = asyncio.create_task(asyncio.to_thread(
                        self.client.request, "POST", path,
                        body=urlencode({"reply_text": "stale", "reader_event_snapshot": event.seq}).encode(),
                        headers=headers,
                    ))
                    await asyncio.wait_for(parsed.wait(), 2)
                    finish_restore.set()
                    await asyncio.wait_for(maintenance, 2)
                finally:
                    finish_restore.set()
                    resume_request.set()
                    if request is not None:
                        result = await asyncio.wait_for(request, 2)
                self.assertEqual(result.status_code, 404, result.text)
                self.assertEqual(sends, [])

            fresh = await asyncio.to_thread(
                self.client.request, "POST", path,
                body=urlencode({"reply_text": "fresh", "reader_event_snapshot": event.seq}).encode(),
                headers=headers,
            )
            self.assertEqual(fresh.status_code, 200, fresh.text)
            self.assertEqual(sends, ["fresh"])

        asyncio.run(run())

    def test_staff_send_history_rejects_all_dashboard_requests_started_before_restore(self) -> None:
        attrs = {"account_id": "library", "reader_id": "reader"}
        question = "请问周末开放时间"
        event = self.store.ingest_event(
            {"to_user": "library", "from_user": "reader", "msg_type": "text", "msg_id": "restore-target", "content": question},
            FilterDecision(category="question", reason="normal", normalized_text=question),
        )
        case = self.store.create_staff_case(**attrs, summary=question, source_event_seq=event.seq)
        assert event.batch is not None
        reply_id = self.store.record_outbound_reply(
            **attrs, trigger_kind="preset_exact", trigger_ref_id=event.batch.batch_id,
            content="周末 22:00 闭馆。", delivery_mode="shadow", status="shadow",
        )
        self.assertIsNotNone(self.store.get_inbox_shadow_reply_target(event.seq, reply_id))
        backup = self.root / "same-targets.sqlite"
        self.store.export_sqlite_backup(backup)
        sends: list[tuple[str, str]] = []

        def send_text(reader: str, content: str) -> dict[str, bool]:
            sends.append((reader, content))
            return {"ok": True}

        self.pipeline.send_text_fn = send_text
        routes = (
            (
                f"cases/{case.case_id}/reply",
                {"reply_text": "case reply", "reader_event_snapshot": event.seq},
                "_parse_librarian_reply_submission",
            ),
            (f"inbox/{event.seq}/reply", {"reply_text": "inbox reply"}, "_parse_librarian_reply_submission"),
            (f"inbox/{event.seq}/shadow/{reply_id}/send", {"confirm": "yes"}, "_read_form"),
            (f"inbox/{event.seq}/to-feedback", {"send_receipt": "yes"}, "_read_form"),
        )

        async def run() -> None:
            loop = asyncio.get_running_loop()
            headers = self._admin_headers(same_origin=True)
            headers["accept"] = "application/json"
            for path, fields, parser_name in routes:
                with self.subTest(path=path):
                    parsed = asyncio.Event()
                    resume = threading.Event()
                    parser = getattr(dashboard_module, parser_name)

                    async def pause(*args: Any, **kwargs: Any) -> Any:
                        result = await parser(*args, **kwargs)
                        loop.call_soon_threadsafe(parsed.set)
                        if not await asyncio.to_thread(resume.wait, 3):
                            raise TimeoutError("test did not resume request")
                        return result

                    with patch.object(dashboard_module, parser_name, side_effect=pause):
                        request = asyncio.create_task(asyncio.to_thread(
                            self.client.request, "POST", f"/dashboard/librarian/{path}",
                            body=urlencode(fields).encode(), headers=headers,
                        ))
                        try:
                            await asyncio.wait_for(parsed.wait(), 2)
                            await self.pipeline.restore_from_sqlite(backup)
                        finally:
                            resume.set()
                            result = await asyncio.wait_for(request, 2)
                    if path.endswith("/reply"):
                        self.assertEqual(result.status_code, 404, result.text)
                        self.assertEqual(json.loads(result.content)["result"], "not-found")
                    else:
                        self.assertEqual(result.status_code, 303)
                        self.assertIn("result=not-found", result.headers["location"])
                    self.assertEqual(sends, [])

            fresh = await asyncio.to_thread(
                self.client.request, "POST", f"/dashboard/librarian/cases/{case.case_id}/reply",
                body=urlencode({"reply_text": "fresh reply", "reader_event_snapshot": event.seq}).encode(),
                headers=headers,
            )
            self.assertEqual(fresh.status_code, 200, fresh.text)
            self.assertEqual(sends, [("reader", "fresh reply")])

        asyncio.run(run())

    def test_admin_page_renders_maintenance_panel_and_phrase(self) -> None:
        resp = self.client.request("GET", "/dashboard/admin", headers=self._admin_headers())
        self.assertEqual(resp.status_code, 200)
        self.assertIn('id="history-maintenance"', resp.text)
        self.assertIn("不含馆员反馈附件", resp.text)
        self.assertIn('name="include_media"', resp.text)
        self.assertIn("/dashboard/admin/history/backup", resp.text)
        self.assertIn("/dashboard/admin/history/restore", resp.text)
        self.assertIn('id="history-restore-details"', resp.text)
        self.assertIn("/dashboard/admin/history/clear", resp.text)
        self.assertIn("/dashboard/feedback/export?format=md", resp.text)
        self.assertIn(CLEAR_HISTORY_CONFIRM_PHRASE, resp.text)
        self.assertIn('id="history-clear-submit" type="submit" disabled', resp.text)

    def test_clear_history_rbac_csrf_phrase_validation_and_execution(self) -> None:
        valid_body = urlencode(
            {"confirm": "yes", "confirm_phrase": CLEAR_HISTORY_CONFIRM_PHRASE}
        ).encode("utf-8")

        # 1) Librarian strictly forbidden (403)
        lib_resp = self.client.request(
            "POST",
            "/dashboard/admin/history/clear",
            body=valid_body,
            headers=self._librarian_headers(same_origin=True),
        )
        self.assertEqual(lib_resp.status_code, 403)
        self.assertGreater(self.store.history_table_counts()["inbound_events"], 0)

        # 2) Cross-origin admin rejected (403)
        bad_origin_headers = self._admin_headers(same_origin=True)
        bad_origin_headers["origin"] = "https://evil.example"
        csrf_resp = self.client.request(
            "POST",
            "/dashboard/admin/history/clear",
            body=valid_body,
            headers=bad_origin_headers,
        )
        self.assertEqual(csrf_resp.status_code, 403)

        # 3) Missing confirm checkbox rejected
        no_chk = self.client.request(
            "POST",
            "/dashboard/admin/history/clear",
            body=urlencode({"confirm_phrase": CLEAR_HISTORY_CONFIRM_PHRASE}).encode("utf-8"),
            headers=self._admin_headers(same_origin=True),
        )
        self.assertEqual(no_chk.status_code, 303)
        self.assertIn("result=history-clear-invalid", no_chk.headers["location"])
        self.assertGreater(self.store.history_table_counts()["inbound_events"], 0)

        # 4) Wrong / partial phrase rejected
        bad_phrase = self.client.request(
            "POST",
            "/dashboard/admin/history/clear",
            body=urlencode({"confirm": "yes", "confirm_phrase": "我明白此操作不可逆"}).encode("utf-8"),
            headers=self._admin_headers(same_origin=True),
        )
        self.assertEqual(bad_phrase.status_code, 303)
        self.assertIn("result=history-clear-invalid", bad_phrase.headers["location"])
        self.assertGreater(self.store.history_table_counts()["inbound_events"], 0)

        # 5) Valid admin + same-origin + checkbox + exact phrase clears history & relay log
        ok_resp = self.client.request(
            "POST",
            "/dashboard/admin/history/clear",
            body=valid_body,
            headers=self._admin_headers(same_origin=True),
        )
        self.assertEqual(ok_resp.status_code, 303)
        loc = ok_resp.headers["location"]
        self.assertIn("result=history-cleared", loc)
        self.assertIn("relay=1", loc)

        # Operational history & relay log empty; config & audit logs preserved
        self.assertEqual(sum(self.store.history_table_counts().values()), 0)
        self.assertEqual(self.relay_store.recent_events(), [])
        self.assertEqual(len(self.store.list_allowlist()), 1)
        self.assertIsNotNone(self.store.get_dashboard_user("lib_keep"))
        logs = self.store.query_system_logs(q="清空全部历史记录")["items"]
        self.assertTrue(any(item.event == "history.cleared" for item in logs))

        # Redirect target renders success notice
        after_page = self.client.request("GET", loc, headers=self._admin_headers())
        self.assertEqual(after_page.status_code, 200)
        self.assertIn("已永久清空全部对话与分流历史记录", after_page.text)

    def test_clear_history_preserves_data_on_io_failure(self) -> None:
        media = self.store.media_store
        assert media is not None
        png = b"\x89PNG\r\n\x1a\n" + b"P" * 32
        saved = media.save_bytes(png)
        before = self.store.history_table_counts()
        epoch = self.store.maintenance_epoch
        relay_before = self.relay_store.snapshot_bytes()
        replace = Path.replace

        def fail_log_move(path: Path, target: Path) -> Path:
            if path == self.relay_store.log_path:
                raise OSError("injected relay rename failure")
            return replace(path, target)

        for attr in ("replace", "_fsync_log_parent"):
            with self.subTest(failure=attr):
                if attr == "replace":
                    with patch.object(Path, "replace", fail_log_move):
                        response = self._post_history_clear()
                else:
                    with patch.object(
                        self.relay_store, attr, side_effect=OSError("injected relay I/O failure")
                    ):
                        response = self._post_history_clear()
                self.assertIn("result=history-clear-failed", response.headers["location"])
                self.assertEqual(self.store.history_table_counts(), before)
                self.assertEqual(self.store.maintenance_epoch, epoch)
                self.assertEqual(media.read_bytes(saved.storage_name), png)
                self.assertEqual(self.relay_store.snapshot_bytes(), relay_before)
                self.assertEqual(self.relay_store.get_event(1)["msg_id"], "relay-1")
                self.assertEqual([event["msg_id"] for event in self.relay_store.recent_events()], ["relay-1"])

    def test_clear_history_preserves_data_on_database_commit_failure(self) -> None:
        media = self.store.media_store
        assert media is not None
        png = b"\x89PNG\r\n\x1a\n" + b"P" * 32
        saved = media.save_bytes(png)
        before = self.store.history_table_counts()
        epoch = self.store.maintenance_epoch
        relay_before = self.relay_store.snapshot_bytes()
        self.store._conn.executescript("""
            CREATE TABLE clear_guard_parent (id INTEGER PRIMARY KEY);
            CREATE TABLE clear_guard_child (
                id INTEGER REFERENCES clear_guard_parent(id) DEFERRABLE INITIALLY DEFERRED
            );
            CREATE TRIGGER deny_clear_at_commit AFTER DELETE ON inbound_events
            BEGIN INSERT INTO clear_guard_child VALUES (1); END;
        """)

        response = self._post_history_clear()

        self.assertIn("result=history-clear-failed", response.headers["location"])
        self.assertEqual(self.store.history_table_counts(), before)
        self.assertEqual(self.store.maintenance_epoch, epoch)
        self.assertEqual(media.read_bytes(saved.storage_name), png)
        self.assertEqual(self.relay_store.snapshot_bytes(), relay_before)
        self.assertEqual(self.relay_store.get_event(1)["msg_id"], "relay-1")
        _, seq = self.relay_store.record_event({"msg_id": "relay-after-failure"}, client_ip="127.0.0.1")
        self.assertGreater(seq, 1)

    def test_clear_history_preserves_data_on_partial_media_move_failure(self) -> None:
        media = self.store.media_store
        assert media is not None
        png = b"\x89PNG\r\n\x1a\n" + b"P" * 32
        names = [media.save_bytes(png).storage_name for _ in range(2)]
        before = self.store.history_table_counts()
        relay_before = self.relay_store.snapshot_bytes()
        replace = Path.replace
        moved = 0

        def fail_second_move(path: Path, target: Path) -> Path:
            nonlocal moved
            if path.parent == media.root_dir and path.name in names:
                moved += 1
                if moved == 2:
                    raise PermissionError("injected second media move failure")
            return replace(path, target)

        with patch.object(Path, "replace", fail_second_move):
            response = self._post_history_clear()

        self.assertIn("result=history-clear-failed", response.headers["location"])
        self.assertEqual(self.store.history_table_counts(), before)
        self.assertEqual(self.relay_store.snapshot_bytes(), relay_before)
        self.assertCountEqual(media.list_existing_files(), names)
        for name in names:
            self.assertEqual(media.read_bytes(name), png)

    def test_clear_history_cleanup_retry_keeps_new_messages(self) -> None:
        media = self.store.media_store
        assert media is not None
        png = b"\x89PNG\r\n\x1a\n" + b"P" * 32
        removable = media.save_bytes(png)
        blocked = media.save_bytes(png)
        epoch = str(self.store.maintenance_epoch + 1)
        unlink = Path.unlink
        remaining: list[Path] = []

        def fail_unlink(path: Path, missing_ok: bool = False) -> None:
            if path.name == blocked.storage_name:
                remaining.append(path)
                raise PermissionError("injected old image unlink failure")
            unlink(path, missing_ok=missing_ok)

        with patch.object(Path, "unlink", fail_unlink):
            response = self._post_history_clear(epoch=epoch)

        self.assertIn("result=history-clear-cleanup-pending", response.headers["location"])
        self.assertTrue(remaining and remaining[0].is_file())
        self.assertFalse(media.exists(blocked.storage_name))
        self.assertFalse(media.exists(removable.storage_name))
        self.assertEqual(self.relay_store.snapshot_bytes(), b"")
        self.assertEqual(self.relay_store.recent_events(), [])
        self.assertIsNone(self.relay_store.get_event(1))
        self.assertEqual(sum(self.store.history_table_counts().values()), 0)

        self.store.close()
        self.store = SupportStore(self.root / "support.sqlite")
        self.pipeline = SupportPipeline(self.store)
        self.relay_store = relay_receiver.RelayEventStore(self.root / "relay-events.jsonl")
        self.app.state.support_pipeline = self.pipeline
        self.app.state.relay_store = self.relay_store
        media = self.store.media_store
        assert media is not None
        page = self.client.request("GET", response.headers["location"], headers=self._admin_headers())
        self.assertIn("仅清理上次残留", page.text)
        new_png = png + b"new"
        media.save_bytes(new_png, storage_name=blocked.storage_name)
        payload = {"msg_id": "relay-1", "msg_type": "text", "from_user": "reader-new",
                   "to_user": "library", "content": "清空后新消息"}
        duplicate, seq, ingested, _ = self.relay_store.record_and_ingest(
            self.pipeline, payload, client_ip="127.0.0.1",
        )
        self.assertFalse(duplicate)
        self.assertGreater(seq, 1)
        self.assertIsNotNone(ingested)
        counts = self.store.history_table_counts()
        self.assertEqual(counts["inbound_events"], 1)
        new_log = self.relay_store.snapshot_bytes()

        for form, result in (
            ({"cleanup_epoch": epoch}, "history-clear-cleanup-done"),
            ({"cleanup_epoch": epoch}, "history-clear-stale"),
        ):
            retry = self._post_history_clear(**form)
            self.assertIn(f"result={result}", retry.headers["location"])
            self.assertEqual(self.store.history_table_counts(), counts)
            self.assertEqual(self.relay_store.snapshot_bytes(), new_log)
            self.assertEqual(media.read_bytes(blocked.storage_name), new_png)
        self.assertFalse(remaining[0].exists())

    def test_stale_cleanup_retry_does_not_cancel_live_reader_work(self) -> None:
        async def during_reply(scope, receive, send):
            finish = asyncio.Event()
            task = asyncio.create_task(finish.wait())
            self.pipeline._active_tasks[1] = (1, task)
            try:
                await self.app(scope, receive, send)
                finish.set()
                self.assertTrue(await task)
            finally:
                self.pipeline._active_tasks.pop(1, None)
                finish.set()

        response = _ASGIClient(during_reply).request(
            "POST", "/dashboard/admin/history/clear", body=b"cleanup_epoch=1",
            headers=self._admin_headers(same_origin=True),
        )
        self.assertIn("result=history-clear-stale", response.headers["location"])

    def test_clear_history_removes_old_data(self) -> None:
        media = self.store.media_store
        assert media is not None
        saved = media.save_bytes(b"\x89PNG\r\n\x1a\n" + b"P" * 32)
        temp_image = media.root_dir / (".tmp-" + "a" * 32)
        temp_image.write_bytes(b"interrupted image write")
        unrelated = media.root_dir / "keep.txt"
        unrelated.write_bytes(b"outside managed image names")

        response = self._post_history_clear()

        self.assertIn("result=history-cleared", response.headers["location"])
        self.assertEqual(sum(self.store.history_table_counts().values()), 0)
        self.assertEqual(self.relay_store.snapshot_bytes(), b"")
        self.assertEqual(stat.S_IMODE(self.relay_store.log_path.stat().st_mode), 0o600)
        self.assertIsNone(self.relay_store.get_event(1))
        self.assertFalse(media.exists(saved.storage_name))
        self.assertCountEqual(media.root_dir.iterdir(), [unrelated])
        self.assertEqual(unrelated.read_bytes(), b"outside managed image names")

if __name__ == "__main__":
    unittest.main()
