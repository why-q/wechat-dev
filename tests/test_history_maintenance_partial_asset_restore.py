from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch
import zipfile
from fastapi import FastAPI
import relay_receiver
from support_backend import SupportPipeline, SupportStore
from tests.test_history_restore_transaction import _write_asset_manifest

if __package__:
    from tests._history_maintenance_fixtures import (
        _HistoryMaintenanceRouteTestsSupport,
    )
else:
    from _history_maintenance_fixtures import (
        _HistoryMaintenanceRouteTestsSupport,
    )

class HistoryMaintenanceRouteTestsPartialAssetRestore(_HistoryMaintenanceRouteTestsSupport):
    def test_partial_template_restore_preserves_local_seed_state(self) -> None:
        self._assert_partial_template_restore_seed_state(interrupted=False)

    def test_partial_template_restore_replay_preserves_local_seed_state(self) -> None:
        self._assert_partial_template_restore_seed_state(interrupted=True)

    def test_zip_restore_recovers_assets_after_process_exit(self) -> None:
        from support_backend.templates import render_template_markdown

        def template(template_id: str, body: str) -> str:
            return render_template_markdown(
                template_id=template_id, title=template_id,
                slot="greeting" if template_id == "greeting" else "custom",
                required=template_id == "greeting", enabled=True, body=body,
            )

        live_greeting, archived_greeting = "在线问候文案", "备份问候文案"
        archive_path = self.root / "asset-history.zip"
        archive_db = self.root / "asset-archive.sqlite"
        with SupportStore(self.root / "asset-source.sqlite") as source:
            SupportPipeline(source).ingest_sync(
                {"msg_id": "archived", "msg_type": "text", "from_user": "archived-reader"}, client_ip="127.0.0.1",
            )
            source.export_sqlite_backup(archive_db)
        with zipfile.ZipFile(archive_path, "w") as backup:
            backup.write(archive_db, "support.sqlite")
            backup.writestr("assets/templates/greeting.md", template("greeting", archived_greeting))
            backup.writestr("assets/templates/zz_archive.md", template("zz_archive", "备份新增模板"))
            backup.writestr("assets/.seed-state.json", '{"snapshot":"archive"}')
            _write_asset_manifest(backup)

        for boundary, use_archive in (
            ("before_commit", False), ("after_commit", True), ("mid_assets", True),
            ("mid_rollback", True), ("after_rollback_commit", False), ("after_failed_asset_undo", False),
        ):
            with self.subTest(boundary=boundary):
                root = self.root / boundary
                templates = root / "external" / "templates"
                templates.mkdir(parents=True)
                db_path = root / "support.sqlite"
                greeting = templates / "greeting.md"
                retired = templates / "retired.md"
                new_template = templates / "zz_archive.md"
                seed_state = root / ".seed-state.json"
                greeting.write_text(template("greeting", live_greeting), encoding="utf-8")
                retired.write_text(template("retired", "旧模板"), encoding="utf-8")
                seed_state.write_text('{"snapshot":"live","seeded_categories":{"templates":{"seeded":true}}}', encoding="utf-8")
                with SupportStore(db_path) as store:
                    SupportPipeline(store).ingest_sync(
                        {"msg_id": "live", "msg_type": "text", "from_user": "live-reader"}, client_ip="127.0.0.1",
                    )

                crashed = subprocess.run(
                    [sys.executable, "-c", """
import os
from pathlib import Path
import sqlite3
import sys
from fastapi import FastAPI
from support_backend import SupportPipeline, SupportStore
from support_backend.dashboard import create_dashboard_router
from tests.test_dashboard import _ASGIClient, _basic_auth
from tests.test_history_maintenance import HistoryMaintenanceRouteTests

root, archive, boundary = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]
app = FastAPI()
app.include_router(create_dashboard_router(admin_password="admin-test-password",
                                           public_origin="https://dashboard.example"))
templates = root / "external" / "templates"
replace = os.replace
greeting_writes = 0

def intercept_rename(src, dst, *args, **kwargs):
    global greeting_writes
    is_greeting = Path(dst) == templates / "greeting.md"
    if is_greeting:
        greeting_writes += 1
        if boundary == "after_failed_asset_undo" and greeting_writes == 2:
            raise OSError("old asset could not be written back")
    replace(src, dst, *args, **kwargs)
    if is_greeting and (boundary == "mid_assets" or (boundary == "mid_rollback" and greeting_writes == 2)):
        os._exit(76)
    if Path(dst) == templates / "zz_archive.md" and boundary in {
        "mid_rollback", "after_rollback_commit", "after_failed_asset_undo",
    }:
        raise OSError("asset write failed")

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
        if boundary == "after_commit" or (boundary in {"after_rollback_commit", "after_failed_asset_undo"} and commits == 2):
            os._exit(76)
        return result

    store.restore_from_sqlite = intercept_restore
    os.environ["SUPPORT_TEMPLATES_DIR"] = str(templates)
    os.replace = intercept_rename
    body, content_type = HistoryMaintenanceRouteTests._multipart_body(
        {"confirm": "yes", "restore_assets": "yes"}, ("backup_file", "history.zip", archive.read_bytes())
    )
    response = _ASGIClient(app).request("POST", "/dashboard/admin/history/restore", headers={
        "authorization": _basic_auth("admin", "admin-test-password"),
        "origin": "https://dashboard.example", "sec-fetch-site": "same-origin",
        "content-type": content_type,
    }, body=body)
    raise AssertionError(response.headers)
""", str(root), str(archive_path), boundary], capture_output=True, text=True, timeout=10,
                )
                self.assertEqual(crashed.returncode, 76, crashed.stderr)

                async def check_restarts() -> None:
                    app = FastAPI()
                    if boundary == "mid_assets":
                        class Interrupted(BaseException):
                            pass

                        replace = os.replace

                        def interrupt_recovery(src, dst, *args, **kwargs):
                            replace(src, dst, *args, **kwargs)
                            if Path(dst) == greeting:
                                raise Interrupted

                        with patch.object(os, "replace", interrupt_recovery), self.assertRaises(Interrupted):
                            async with relay_receiver._lifespan(app):
                                self.fail("startup loaded assets before recovery completed")

                    expected_greeting = archived_greeting if use_archive else live_greeting
                    for attempt in range(2):
                        async with relay_receiver._lifespan(app):
                            rows = app.state.support_pipeline.store.list_events()
                            self.assertEqual([row["msg_id"] for row in rows], ["archived" if use_archive else "live"])
                            catalog = app.state.support_responder.get_template_catalog()
                            self.assertEqual(catalog.get_reply("greeting"), expected_greeting)
                            self.assertEqual(new_template.is_file(), use_archive)
                            self.assertEqual(retired.is_file(), not use_archive)
                            self.assertEqual(json.loads(seed_state.read_bytes())["snapshot"], "archive" if use_archive else "live")
                        if attempt == 0:
                            expected_greeting = "重启后修改的问候文案"
                            greeting.write_text(template("greeting", expected_greeting), encoding="utf-8")

                with (
                    patch.multiple(
                        relay_receiver, _LOG_PATH=root / "relay.jsonl", _SUPPORT_DB_PATH_RAW=str(db_path),
                        _SUPPORT_CORPUS_DIR_RAW=str(root / "corpus-static"),
                        _SUPPORT_ARTICLES_DIR_RAW=str(root / "articles"),
                        _SUPPORT_MEDIA_DIR_RAW=str(root / "media"),
                        _SUPPORT_STAFF_FEEDBACK_MEDIA_DIR_RAW=str(root / "staff-media"),
                        _SUPPORT_INDEX_DIR_RAW=str(root / "index-static"),
                        _SUPPORT_TIER2_ENABLED=False, _SUPPORT_MONITOR_ENABLED=False,
                        _SUPPORT_AUTO_REPLY_ENABLED=False, _INGEST_TOKEN="history-test-ingest",
                    ),
                    patch.dict(os.environ, {
                        "SUPPORT_TEMPLATES_DIR": str(templates),
                        "SUPPORT_SEED_ASSETS_DIR": str(root / "empty-seed"),
                    }),
                ):
                    asyncio.run(check_restarts())

    def test_sqlite_restore_leaves_relay_history_unchanged(self) -> None:
        backup = self.root / "history.sqlite"
        archived = {"msg_id": "sqlite-archived", "msg_type": "text", "from_user": "archived-reader"}
        with SupportStore(self.root / "sqlite-source" / "support.sqlite") as store:
            SupportPipeline(store).ingest_sync(archived, client_ip="127.0.0.1")
            store.export_sqlite_backup(backup)
        live = self.relay_store.log_path.read_bytes()
        body, content_type = self._multipart_body({"confirm": "yes"}, ("backup_file", backup.name, backup.read_bytes()))
        headers = {**self._admin_headers(same_origin=True), "content-type": content_type}
        response = self.client.request("POST", "/dashboard/admin/history/restore", body=body, headers=headers)
        self.assertIn("result=history-restored", response.headers["location"])
        self.assertEqual([row["msg_id"] for row in self.store.list_events()], ["sqlite-archived"])
        duplicate, seq, result, _ = self.relay_store.record_and_ingest(
            self.pipeline, {"msg_id": "relay-1"}, client_ip="127.0.0.1",
        )
        self.assertEqual((duplicate, seq, result), (True, 1, None))
        self.assertEqual(self.relay_store.log_path.read_bytes(), live)

if __name__ == "__main__":
    unittest.main()
