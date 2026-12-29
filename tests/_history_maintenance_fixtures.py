from __future__ import annotations

import asyncio
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from typing import Any
import unittest
from unittest.mock import patch
from urllib.parse import urlencode
import zipfile
from fastapi import FastAPI
import relay_receiver
from support_backend import SupportPipeline, SupportStore
from support_backend import dashboard as dashboard_module
from support_backend.auth import PERM_VIEW_WORKBENCH
from support_backend.dashboard import CLEAR_HISTORY_CONFIRM_PHRASE, create_dashboard_router
from support_backend.filters import FilterDecision
from tests.test_dashboard import _ASGIClient, _basic_auth
from tests.test_history_restore_transaction import _write_asset_manifest

def _seed_full_store(store: SupportStore) -> dict[str, int]:
    """Populate every operational history table plus every preserved config/auth/log table."""
    # 1. Operational history tables
    q_res = store.ingest_event(
        {
            "to_user": "official-acct",
            "from_user": "openid-secret-reader-1",
            "msg_type": "text",
            "msg_id": "msg-q-1",
            "content": "请问图书馆几点闭馆？",
        },
        FilterDecision(category="question", reason="normal", normalized_text="请问图书馆几点闭馆"),
    )
    assert q_res.batch is not None
    batch_id = q_res.batch.batch_id

    em_res = store.ingest_event(
        {
            "to_user": "official-acct",
            "from_user": "openid-secret-reader-2",
            "msg_type": "text",
            "msg_id": "msg-em-1",
            "content": "三楼漏水了非常紧急",
        },
        FilterDecision(category="emergency", reason="urgent", normalized_text="三楼漏水了非常紧急"),
    )
    assert em_res.staff_case_id is not None
    case_id = em_res.staff_case_id

    fb_res = store.ingest_event(
        {
            "to_user": "official-acct",
            "from_user": "openid-secret-reader-3",
            "msg_type": "text",
            "msg_id": "msg-fb-1",
            "content": "建议增加东海岸馆自习区插座\n另外空调温度偏低",
        },
        FilterDecision(
            category="feedback",
            reason="suggestion",
            normalized_text="建议增加东海岸馆自习区插座\n另外空调温度偏低",
        ),
    )
    assert fb_res.feedback_id is not None

    run_id = store.record_triage_run(
        batch_id=batch_id,
        account_id="official-acct",
        reader_id="openid-secret-reader-1",
        generation=1,
        clarified_already=False,
        stage_path="tier2_short",
        decision_route="tier2",
        decision_confidence=0.91,
        reply_preview="主馆闭馆时间为 22:30。",
        staff_case_id=case_id,
    )
    store.upsert_triage_feedback(
        run_id=run_id,
        expected_route="tier1_preset",
        note="应命中开馆时间模板",
        operator_username="admin",
    )
    reply_id = store.record_outbound_reply(
        account_id="official-acct",
        reader_id="openid-secret-reader-1",
        trigger_kind="tier2_short",
        trigger_ref_id=batch_id,
        content="主馆每日开放至 22:30。",
        delivery_mode="direct_https",
        status="sent",
    )
    store.create_outbound_image_attachment(
        account_id="official-acct",
        reader_id="openid-secret-reader-1",
        mime_type="image/png",
        byte_size=64,
        storage_name="a" * 32 + ".png",
        sha256="b" * 64,
        case_id=case_id,
        reply_id=reply_id,
    )

    # 2. Preserved tables (must survive history clear)
    store.enroll_allowlist(account_id="official-acct", reader_id="openid-allow-1", source="admin")
    store.create_dashboard_user(
        username="lib_keep",
        password="keep-pass-123",
        display_name="保留馆员",
        role="librarian",
        permissions=[PERM_VIEW_WORKBENCH],
    )
    store.create_dashboard_session("lib_keep", "librarian")
    store.create_preset_draft(
        source_case_id=case_id,
        source_event_seq=q_res.seq,
        source_question="续借怎么操作",
        staff_reply="登录微信菜单续借",
        preset_id="keep_preset",
        title="保留草稿",
        body="正文",
        created_by="admin",
    )
    store.create_manual_learned_rule(
        target_kind="greeting",
        target_id="greeting",
        match_type="exact",
        pattern="早安呀",
        operator_username="admin",
    )
    store.set_builtin_template_override("greeting", "您好，图书馆智能客服为您服务！", operator_username="admin")
    store.record_service_health_checks(
        [
            {
                "service_key": "sqlite",
                "probe_mode": "light",
                "status": "ok",
                "latency_ms": 2,
                "summary": "SQLite 正常",
            }
        ]
    )
    store.record_system_log(
        level="info",
        component="system",
        event="seed.ready",
        summary="测试保留日志",
    )
    return {
        "max_seq": fb_res.seq,
        "max_run_id": run_id,
        "case_id": case_id,
    }

class _HistoryMaintenanceStoreTestsSupport(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name)
        self.store = SupportStore(self.root / "support.sqlite")

    def tearDown(self) -> None:
        self.store.close()
        self.tempdir.cleanup()

    def _exit_during_media_restore(
        self, backup_path: Path, media_files: dict[str, bytes], when: str,
    ) -> None:
        crashed = subprocess.run(
            [sys.executable, "-c", """
import json
import os
import sqlite3
import sys
from support_backend.db import SupportStore

def exit_before_commit(action, operation, *_):
    if action == sqlite3.SQLITE_TRANSACTION and operation == 'COMMIT':
        os._exit(76)
    return sqlite3.SQLITE_OK
def exit_after_commit(*_args, **_kwargs):
    os._exit(77)

with SupportStore(sys.argv[1]) as store:
    if sys.argv[4] == 'before':
        store._conn.set_authorizer(exit_before_commit)
    else:
        store.media_store.publish_staged_restore_files = exit_after_commit
    files = {name: bytes.fromhex(payload) for name, payload in json.loads(sys.argv[3]).items()}
    store.restore_from_sqlite(sys.argv[2], media_files=files)
""", str(self.store.db_path), str(backup_path),
             json.dumps({name: payload.hex() for name, payload in media_files.items()}), when],
            capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(crashed.returncode, 76 if when == "before" else 77, crashed.stderr)

class _HistoryMaintenanceRouteTestsSupport(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name)
        self.store = SupportStore(self.root / "support.sqlite")
        self.pipeline = SupportPipeline(self.store)
        self.relay_store = relay_receiver.RelayEventStore(self.root / "relay-events.jsonl")
        self.relay_store.record_event(
            {"msg_id": "relay-1", "msg_type": "text", "from_user": "openid-r1", "content": "hello"},
            client_ip="127.0.0.1",
        )
        _seed_full_store(self.store)

        self.app = FastAPI()
        self.app.include_router(
            create_dashboard_router(
                admin_password="admin-test-password",
                librarian_password="librarian-test-password",
                public_origin="https://dashboard.example",
            )
        )
        self.app.state.support_pipeline = self.pipeline
        self.app.state.relay_store = self.relay_store
        self.client = _ASGIClient(self.app)

    def tearDown(self) -> None:
        self.store.close()
        self.tempdir.cleanup()

    def _admin_headers(self, *, same_origin: bool = False) -> dict[str, str]:
        headers = {"authorization": _basic_auth("admin", "admin-test-password")}
        if same_origin:
            headers["origin"] = "https://dashboard.example"
            headers["sec-fetch-site"] = "same-origin"
            headers["content-type"] = "application/x-www-form-urlencoded"
        return headers

    def _librarian_headers(self, *, same_origin: bool = False) -> dict[str, str]:
        headers = {"authorization": _basic_auth("librarian", "librarian-test-password")}
        if same_origin:
            headers["origin"] = "https://dashboard.example"
            headers["sec-fetch-site"] = "same-origin"
            headers["content-type"] = "application/x-www-form-urlencoded"
        return headers

    def _post_history_clear(self, **overrides: str) -> Any:
        form = {"confirm": "yes", "confirm_phrase": CLEAR_HISTORY_CONFIRM_PHRASE, **overrides}
        return self.client.request(
            "POST", "/dashboard/admin/history/clear",
            body=urlencode(form).encode("utf-8"), headers=self._admin_headers(same_origin=True),
        )

    @staticmethod
    def _multipart_body(
        fields: dict[str, str],
        file_field: tuple[str, str, bytes] | None = None,
    ) -> tuple[bytes, str]:
        boundary = "----WechatBackupTestBoundary7788"
        parts: list[bytes] = []
        for k, v in fields.items():
            parts.append(
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{k}"\r\n\r\n'
                f"{v}\r\n".encode("utf-8")
            )
        if file_field is not None:
            fname_key, filename, data = file_field
            parts.append(
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{fname_key}"; filename="{filename}"\r\n'
                "Content-Type: application/octet-stream\r\n\r\n".encode("utf-8")
                + data
                + b"\r\n"
            )
        parts.append(f"--{boundary}--\r\n".encode("utf-8"))
        return b"".join(parts), f"multipart/form-data; boundary={boundary}"

    def _assert_partial_template_restore_seed_state(self, *, interrupted: bool) -> None:
        from support_backend import assets_migration
        from support_backend.templates import render_template_markdown

        root = self.root / "runtime"
        db_path = root / "support.sqlite"
        static_corpus = root / "static-corpus"
        static_corpus.mkdir(parents=True)
        source_document = static_corpus / "0.retired.md"
        source_document.write_text("# 已删除的语料\n", encoding="utf-8")
        assets_migration.migrate_runtime_assets(runtime_root=root, static_corpus_dir=static_corpus, categories=("corpus",))
        retired_document = root / "corpus" / source_document.name
        retired_document.unlink()
        seed_path = root / ".seed-state.json"
        local_state = json.loads(seed_path.read_bytes())
        local_corpus = local_state["seeded_categories"]["corpus"]

        archive_db = self.root / "partial-assets-archive.sqlite"
        with SupportStore(self.root / "partial-assets-source.sqlite") as source:
            source.export_sqlite_backup(archive_db)
        greeting = "备份问候文案"
        template = render_template_markdown(
            template_id="greeting", title="问候", slot="greeting", required=True, enabled=True, body=greeting,
        )
        archived_template = {"seeded": True, "source": "archive"}
        backup_state = {
            "snapshot": "备份",
            "seeded_categories": {"templates": archived_template, "eval": {"seeded": True}},
        }
        expected_categories = {"templates": archived_template, "corpus": local_corpus}
        restored_at = "2000-01-01T00:00:00+08:00"
        app = FastAPI()
        app.include_router(create_dashboard_router(
            admin_password="admin-test-password", public_origin="https://dashboard.example",
        ))
        client = _ASGIClient(app)

        def restore(seed_text: str):
            archive = io.BytesIO()
            with zipfile.ZipFile(archive, "w") as backup:
                backup.write(archive_db, "support.sqlite")
                backup.writestr("assets/templates/greeting.md", template)
                backup.writestr("assets/.seed-state.json", seed_text)
                _write_asset_manifest(backup)
            body, content_type = self._multipart_body(
                {"confirm": "yes", "restore_assets": "yes"}, ("backup_file", "history.zip", archive.getvalue()),
            )
            return client.request("POST", "/dashboard/admin/history/restore", body=body, headers={
                **self._admin_headers(same_origin=True), "content-type": content_type,
            })

        async def check_restart() -> None:
            restarted = FastAPI()
            async with relay_receiver._lifespan(restarted):
                catalog = restarted.state.support_responder.get_template_catalog()
                self.assertEqual(catalog.get_reply("greeting"), greeting)
                self.assertFalse(retired_document.exists())
                state = json.loads(seed_path.read_bytes())
                self.assertEqual(state["snapshot"], backup_state["snapshot"])
                self.assertEqual(state["seeded_categories"]["corpus"], local_corpus)
                template_seed = state["seeded_categories"]["templates"]
                if interrupted:
                    self.assertIs(template_seed["seeded"], True)
                    self.assertEqual(template_seed["seeded_at"], restored_at)
                else:
                    self.assertEqual(template_seed, archived_template)
                self.assertNotIn("eval", state["seeded_categories"])

        with (
            patch.dict(os.environ, {"SUPPORT_SEED_ASSETS_DIR": str(root / "empty-seed")}, clear=True),
            patch.object(assets_migration, "_now_iso", return_value=restored_at) as clock,
        ):
            with SupportStore(db_path) as store:
                app.state.support_pipeline = SupportPipeline(store)
                if interrupted:
                    class Interrupted(BaseException):
                        pass

                    del backup_state["seeded_categories"]["templates"]
                    with (
                        patch.object(dashboard_module, "_write_validated_backup_assets", side_effect=Interrupted),
                        self.assertRaises(Interrupted),
                    ):
                        restore(json.dumps(backup_state))
                    self.assertEqual(store.maintenance_epoch, 1)
                    self.assertFalse((root / "templates" / "greeting.md").exists())
                    self.assertEqual(json.loads(seed_path.read_bytes()), local_state)
                    local_state["seeded_categories"]["corpus"] = {**local_corpus, "changed_after_interrupt": True}
                    seed_path.write_text(json.dumps(local_state), encoding="utf-8")
                    clock.return_value = "2000-01-02T00:00:00+08:00"
                else:
                    response = restore(json.dumps(backup_state))
                    self.assertIn("result=history-restored", response.headers["location"])
                    self.assertEqual(json.loads(seed_path.read_bytes()), {
                        **backup_state, "seeded_categories": expected_categories,
                    })
                    unchanged_text = "  " + json.dumps({
                        **backup_state, "seeded_categories": expected_categories,
                    }, ensure_ascii=False) + " \n"
                    response = restore(unchanged_text)
                    self.assertIn("result=history-restored", response.headers["location"])
                    self.assertEqual(seed_path.read_bytes(), unchanged_text.encode("utf-8"))

            with patch.multiple(
                relay_receiver, _LOG_PATH=root / "relay.jsonl", _SUPPORT_DB_PATH_RAW=str(db_path),
                _SUPPORT_CORPUS_DIR_RAW=str(static_corpus), _SUPPORT_ARTICLES_DIR_RAW=str(root / "articles"),
                _SUPPORT_MEDIA_DIR_RAW=str(root / "media"), _SUPPORT_STAFF_FEEDBACK_MEDIA_DIR_RAW=str(root / "staff-media"),
                _SUPPORT_INDEX_DIR_RAW=str(root / "index-static"), _SUPPORT_TIER2_ENABLED=False,
                _SUPPORT_MONITOR_ENABLED=False, _SUPPORT_AUTO_REPLY_ENABLED=False, _INGEST_TOKEN="history-test-ingest",
                _APP_ID="", _APP_SECRET="",
            ):
                asyncio.run(check_restart())
