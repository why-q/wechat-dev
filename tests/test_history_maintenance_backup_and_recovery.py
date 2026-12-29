from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import io
import json
import os
import sqlite3
import subprocess
import sys
import threading
from typing import Any
import unittest
from unittest.mock import patch
from urllib.parse import urlencode
import zipfile
from fastapi import FastAPI
import relay_receiver
from support_backend import SupportPipeline, SupportStore
from support_backend.dashboard import CLEAR_HISTORY_CONFIRM_PHRASE

if __package__:
    from tests._history_maintenance_fixtures import (
        _HistoryMaintenanceRouteTestsSupport,
    )
else:
    from _history_maintenance_fixtures import (
        _HistoryMaintenanceRouteTestsSupport,
    )

class HistoryMaintenanceRouteTestsBackupAndRecovery(_HistoryMaintenanceRouteTestsSupport):
    def test_admin_one_click_backup_zip_contents_and_rbac(self) -> None:
        # Librarian forbidden
        lib_resp = self.client.request(
            "POST",
            "/dashboard/admin/history/backup",
            headers=self._librarian_headers(same_origin=True),
        )
        self.assertEqual(lib_resp.status_code, 403)

        # Cross-origin forbidden
        bad_headers = self._admin_headers(same_origin=True)
        bad_headers["origin"] = "https://evil.example"
        self.assertEqual(
            self.client.request("POST", "/dashboard/admin/history/backup", headers=bad_headers).status_code,
            403,
        )

        # Admin backup succeeds with valid zip containing sqlite, manifest, and relay log
        with self.store._conn as live:
            live.execute("INSERT INTO dashboard_sessions VALUES ('private-session-hash', 'admin', 'admin', 1, 4102444800, 1)")
            live.execute("INSERT INTO schema_meta VALUES ('private_key', 'private-meta-value')")
        resp = self.client.request(
            "POST",
            "/dashboard/admin/history/backup",
            headers=self._admin_headers(same_origin=True),
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.headers["content-type"], "application/zip")
        self.assertEqual(resp.headers["cache-control"], "no-store")
        self.assertIn("attachment; filename=\"wechat-support-backup-", resp.headers["content-disposition"])

        with zipfile.ZipFile(io.BytesIO(resp.content), "r") as zf:
            names = set(zf.namelist())
            self.assertEqual(names, {"support.sqlite", "backup-manifest.json", "relay-events.jsonl"})
            manifest = json.loads(zf.read("backup-manifest.json").decode("utf-8"))
            self.assertEqual(manifest["operator"], "admin")
            self.assertTrue(manifest["includes_relay_log"])
            self.assertFalse(manifest["includes_media"])
            self.assertEqual(manifest["media_file_count"], 0)
            self.assertGreater(manifest["history_total_rows"], 0)

            extracted_db = self.root / "restored.sqlite"
            snapshot = zf.read("support.sqlite")
            self.assertNotIn(b"private-session-hash", snapshot)
            self.assertNotIn(b"private-meta-value", snapshot)
            extracted_db.write_bytes(snapshot)
            conn = sqlite3.connect(str(extracted_db))
            try:
                tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                self.assertTrue({"dashboard_users", "dashboard_sessions"}.isdisjoint(tables))
                self.assertIn("announcements", tables)
                self.assertIsNotNone(conn.execute("SELECT value FROM schema_meta WHERE key='schema_version'").fetchone())
                fb_cnt = int(conn.execute("SELECT COUNT(*) FROM feedback_records").fetchone()[0])
            finally:
                conn.close()
            self.assertEqual(fb_cnt, 1)

        logs = self.store.query_system_logs(q="一键备份")["items"]
        self.assertTrue(any(item.event == "history.backed_up" for item in logs))

    def test_history_maintenance_and_callback_use_one_storage_boundary(self) -> None:
        self.app.add_api_route("/relay/wechat", relay_receiver.receive_forwarded_wechat, methods=["POST"])
        headers = self._admin_headers(same_origin=True)
        backup = self.client.request("POST", "/dashboard/admin/history/backup", headers=headers)
        self.assertEqual(backup.status_code, 200)
        restore_body, restore_type = self._multipart_body(
            {"confirm": "yes"}, ("backup_file", "history.zip", backup.content)
        )
        clear_body = urlencode({"confirm": "yes", "confirm_phrase": CLEAR_HISTORY_CONFIRM_PHRASE}).encode()
        hook_names = {
            "backup": "snapshot_bytes", "clear": "stage_history_clear", "restore": "publish_history_restore",
        }
        record = self.relay_store.record_and_ingest
        retained = {"msg_id": "live-before-rollback", "msg_type": "text", "from_user": "live-reader"}

        for action in ("backup", "clear", "restore", "rollback"):
            with self.subTest(action=action):
                route = "restore" if action == "rollback" else action
                if action == "rollback":
                    record(self.pipeline, retained, client_ip="127.0.0.1")
                hook_name = hook_names[route]
                original = getattr(self.relay_store, hook_name)
                at_boundary = threading.Event()
                release_maintenance = threading.Event()
                callback_at_gate = threading.Event()
                payload = {"msg_id": f"during-{action}", "msg_type": "text", "from_user": "new-reader"}

                def pause_between_stores(*args: Any, **kwargs: Any) -> Any:
                    if at_boundary.is_set():
                        return original(*args, **kwargs)
                    if action == "backup":
                        snapshot = original(*args, **kwargs)
                    at_boundary.set()
                    self.assertTrue(release_maintenance.wait(5))
                    if action == "backup":
                        return snapshot
                    result = original(*args, **kwargs)
                    if action == "rollback":
                        raise OSError("interrupted after replacing the relay log")
                    return result

                def observe_callback(*args: Any, **kwargs: Any) -> Any:
                    # Let maintenance proceed once the callback either contends or has committed.
                    lock = self.relay_store._lock
                    if lock.acquire(blocking=False):
                        lock.release()
                    else:
                        callback_at_gate.set()
                    try:
                        return record(*args, **kwargs)
                    finally:
                        callback_at_gate.set()

                with (
                    patch.object(self.relay_store, hook_name, side_effect=pause_between_stores),
                    patch.object(self.relay_store, "record_and_ingest", side_effect=observe_callback),
                    patch.multiple(
                        relay_receiver, _INGEST_TOKEN="history-test-ingest", _DIRECT_ECHO_TEXT="",
                        _CLOUD_EXPECTED_SOURCE="", _CLOUD_EXPECTED_ENV="", _CLOUD_EXPECTED_APPID="",
                    ),
                    ThreadPoolExecutor(max_workers=2) as workers,
                ):
                    form_headers = {**headers, "content-type": restore_type} if route == "restore" else headers
                    body = {"backup": b"", "clear": clear_body, "restore": restore_body}[route]
                    maintenance = workers.submit(
                        self.client.request, "POST", f"/dashboard/admin/history/{route}",
                        headers=form_headers, body=body,
                    )
                    try:
                        self.assertTrue(at_boundary.wait(5))
                        callback = workers.submit(
                            self.client.request, "POST", "/relay/wechat", body=json.dumps(payload).encode(),
                            headers={"authorization": "Bearer history-test-ingest", "content-type": "application/json"},
                        )
                        self.assertTrue(callback_at_gate.wait(5))
                    finally:
                        release_maintenance.set()
                    response = maintenance.result(timeout=5)
                    accepted = callback.result(timeout=5)

                self.assertEqual(accepted.status_code, 200, accepted.text)
                self.assertTrue(json.loads(accepted.content)["accepted"])
                if action == "backup":
                    self.assertEqual(response.status_code, 200)
                    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
                        archived_db = self.root / "concurrent-backup.sqlite"
                        archived_db.write_bytes(archive.read("support.sqlite"))
                        archived_ids = {
                            json.loads(line)["msg_id"] for line in archive.read("relay-events.jsonl").splitlines()
                        }
                    with closing(sqlite3.connect(archived_db)) as conn:
                        self.assertIsNone(conn.execute(
                            "SELECT 1 FROM inbound_events WHERE msg_id = ?", (payload["msg_id"],)
                        ).fetchone())
                    self.assertNotIn(payload["msg_id"], archived_ids)
                else:
                    self.assertEqual(response.status_code, 303)
                    expected = {"clear": "cleared", "restore": "restored", "rollback": "restore-failed"}[action]
                    self.assertIn(f"result=history-{expected}", response.headers["location"])

                live_ids = {
                    json.loads(line)["msg_id"] for line in self.relay_store.log_path.read_bytes().splitlines()
                }
                self.assertIn(payload["msg_id"], live_ids)
                self.assertIsNotNone(self.store.find_inbound_message(payload))
                if action == "rollback":
                    self.assertIn(retained["msg_id"], live_ids)
                    self.assertIsNotNone(self.store.find_inbound_message(retained))

    def test_zip_restore_recovers_relay_logs_after_process_exit(self) -> None:
        archived = {
            "msg_id": "archived", "msg_type": "text", "from_user": "archived-reader",
            "content": "第一行\u2028第二行\u2029第三行\u0085结束",
        }
        archived_only = {**archived, "msg_id": "archived-log-only", "content": "only in relay"}
        live = {"msg_id": "live", "msg_type": "text", "from_user": "live-reader"}
        pending = {**live, "msg_id": "live-pending"}
        archive_root = self.root / "archive"
        archive_path = self.root / "history.zip"
        archive_relay = relay_receiver.RelayEventStore(archive_root / "relay.jsonl")
        archive_db = archive_root / "snapshot.sqlite"
        with SupportStore(archive_root / "support.sqlite") as source:
            archive_relay.record_and_ingest(SupportPipeline(source), archived, client_ip="127.0.0.1")
            archive_relay.record_event(archived_only, client_ip="127.0.0.1")
            source.export_sqlite_backup(archive_db)
        archived_log = archive_relay.log_path.read_bytes()
        with zipfile.ZipFile(archive_path, "w") as backup:
            backup.write(archive_db, "support.sqlite")
            backup.writestr("relay-events.jsonl", archived_log)

        for boundary in ("before_commit", "after_commit", "after_rename", "after_rollback_commit", "after_rollback_rename"):
            with self.subTest(boundary=boundary):
                root = self.root / boundary
                db_path = root / "support.sqlite"
                relay = relay_receiver.RelayEventStore(root / "relay.jsonl")
                with SupportStore(db_path) as store:
                    pipeline = SupportPipeline(store)
                    relay.record_and_ingest(pipeline, live, client_ip="127.0.0.1")
                    with patch.object(pipeline, "ingest_sync", side_effect=sqlite3.OperationalError("busy")):
                        with self.assertRaises(sqlite3.OperationalError):
                            relay.record_and_ingest(pipeline, pending, client_ip="127.0.0.1")
                live_log = relay.log_path.read_bytes()

                crashed = subprocess.run(
                    [sys.executable, "-c", """
import os
from pathlib import Path
import sqlite3
import sys
from fastapi import FastAPI
import relay_receiver
from support_backend import SupportPipeline, SupportStore
from support_backend.dashboard import create_dashboard_router
from tests.test_dashboard import _ASGIClient, _basic_auth
from tests.test_history_maintenance import HistoryMaintenanceRouteTests

root, archive, boundary = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]
app = FastAPI()
app.include_router(create_dashboard_router(admin_password="admin-test-password",
                                           public_origin="https://dashboard.example"))
relay = relay_receiver.RelayEventStore(root / "relay.jsonl")
app.state.relay_store = relay
replace = os.replace
renames = 0

def intercept_rename(src, dst, *args, **kwargs):
    global renames
    replace(src, dst, *args, **kwargs)
    if Path(dst) != relay.log_path:
        return
    renames += 1
    if (renames == 1 and boundary == "after_rename") or (renames == 2 and boundary == "after_rollback_rename"):
        os._exit(76)

publish = relay.publish_history_restore

def intercept_publish(epoch):
    count = publish(epoch)
    if boundary in {"after_rollback_commit", "after_rollback_rename"}:
        raise OSError("restore interrupted after publication")
    return count

with SupportStore(root / "support.sqlite") as store:
    app.state.support_pipeline = SupportPipeline(store)
    restore = store.restore_from_sqlite
    commits = 0

    def intercept_restore(*args, **kwargs):
        global commits
        if boundary == "before_commit":
            def on_transaction(action, operation, *_):
                if action == sqlite3.SQLITE_TRANSACTION and operation == "COMMIT":
                    os._exit(76)
                return sqlite3.SQLITE_OK
            store._conn.set_authorizer(on_transaction)
        result = restore(*args, **kwargs)
        commits += 1
        if boundary == "after_commit" or (boundary == "after_rollback_commit" and commits == 2):
            os._exit(76)
        return result

    store.restore_from_sqlite = intercept_restore
    relay.publish_history_restore = intercept_publish
    os.replace = intercept_rename
    body, content_type = HistoryMaintenanceRouteTests._multipart_body(
        {"confirm": "yes"}, ("backup_file", "history.zip", archive.read_bytes())
    )
    response = _ASGIClient(app).request("POST", "/dashboard/admin/history/restore", headers={
        "authorization": _basic_auth("admin", "admin-test-password"),
        "origin": "https://dashboard.example", "sec-fetch-site": "same-origin",
        "content-type": content_type,
    }, body=body)
    raise AssertionError(response.headers)
""", str(root), str(archive_path), boundary],
                    capture_output=True, text=True, timeout=10,
                )
                self.assertEqual(crashed.returncode, 76, crashed.stderr)
                restored_archive = boundary in {"after_commit", "after_rename"}
                expected_log = archived_log if restored_archive else live_log
                messages = (archived, archived_only) if restored_archive else (live, pending)
                expected_ids = ["archived"] if restored_archive else ["live", "live-pending"]
                epoch = 1 if restored_archive else (0 if boundary == "before_commit" else 2)

                async def check_restarts() -> None:
                    app = FastAPI()
                    for _ in range(2):
                        async with relay_receiver._lifespan(app):
                            pipeline = app.state.support_pipeline
                            relay_store = app.state.relay_store
                            self.assertEqual(pipeline.store.maintenance_epoch, epoch)
                            self.assertCountEqual([row["msg_id"] for row in pipeline.store.list_events()], expected_ids)
                            self.assertEqual(relay_store.log_path.read_bytes(), expected_log)
                            if restored_archive:
                                events = relay_store.recent_events()
                                self.assertEqual(
                                    [(event["msg_id"], event["content"]) for event in events],
                                    [("archived-log-only", "only in relay"), ("archived", archived["content"])],
                                )
                            for restore_stage in relay_store._history_restore_paths():
                                self.assertFalse(restore_stage.exists())
                            for seq, payload in enumerate(messages, 1):
                                duplicate, recovered_seq, result, _ = relay_store.record_and_ingest(
                                    pipeline, payload, client_ip="127.0.0.1",
                                )
                                self.assertEqual((duplicate, recovered_seq, result), (True, seq, None))
                            self.assertEqual(relay_store.log_path.read_bytes(), expected_log)

                with (
                    patch.multiple(
                        relay_receiver, _LOG_PATH=relay.log_path, _SUPPORT_DB_PATH_RAW=str(db_path),
                        _SUPPORT_CORPUS_DIR_RAW=str(root / "corpus-static"),
                        _SUPPORT_ARTICLES_DIR_RAW=str(root / "articles"),
                        _SUPPORT_MEDIA_DIR_RAW=str(root / "media"),
                        _SUPPORT_STAFF_FEEDBACK_MEDIA_DIR_RAW=str(root / "staff-media"),
                        _SUPPORT_INDEX_DIR_RAW=str(root / "index-static"),
                        _SUPPORT_TIER2_ENABLED=False, _SUPPORT_MONITOR_ENABLED=False,
                        _SUPPORT_AUTO_REPLY_ENABLED=False, _INGEST_TOKEN="history-test-ingest",
                    ),
                    patch.dict(os.environ, {"SUPPORT_SEED_ASSETS_DIR": str(root / "empty-seed")}),
                ):
                    asyncio.run(check_restarts())

if __name__ == "__main__":
    unittest.main()
