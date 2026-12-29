from __future__ import annotations

import io
import json
import unittest
from types import SimpleNamespace
from urllib.parse import urlencode
import zipfile
from fastapi import FastAPI
from relay_receiver import RelayEventStore
from support_backend.assets_migration import is_category_seeded
from support_backend.dashboard import create_dashboard_router
from support_backend.filters import FilterDecision
from support_backend.templates import render_template_markdown
from tests.test_history_restore_transaction import _make_asset_backup

if __package__:
    from tests._dashboard_dynamic_assets_fixtures import (
        _DashboardDynamicAssetsTestsSupport,
        _HttpsASGIClient,
        _PUBLIC_ORIGIN,
        _multipart_body,
    )
else:
    from _dashboard_dynamic_assets_fixtures import (
        _DashboardDynamicAssetsTestsSupport,
        _HttpsASGIClient,
        _PUBLIC_ORIGIN,
        _multipart_body,
    )

class DashboardDynamicAssetsTestsRestoreSafety(_DashboardDynamicAssetsTestsSupport):
    def test_editor_csp_pending_dialogs_json_filter_test_and_scoped_export(self) -> None:
        # Template & Filter create/edit pages are strict CSP clean and embed draft tester.
        for path, query in (
            ("/dashboard/admin/rag/templates/edit", "mode=create&tab=templates"),
            ("/dashboard/admin/rag/templates/edit", "template_id=greeting&tab=templates"),
            ("/dashboard/admin/rag/filters/edit", "mode=create&tab=filters"),
            ("/dashboard/admin/rag/filters/edit", "rule_id=emergency_safety&tab=filters"),
            ("/dashboard/admin/rag/corpus/edit", "filename=0.%20%E5%B8%B8%E8%A7%81%E9%97%AE%E9%A2%98.md&tab=tier2"),
        ):
            r = self.client.https_request("GET", path, query=query, headers=self.admin_auth)
            self.assertEqual(r.status_code, 200, f"GET {path}?{query} failed")
            self._assert_csp_clean(r.text, r.headers)

        # Slow POST actions carry data-pending-immediate="1" for live progress dialog.
        rag_all = self.client.https_request("GET", "/dashboard/admin/rag", query="tab=all", headers=self.admin_auth)
        self.assertIn('action="/dashboard/admin/rag/upload"', rag_all.text)
        self.assertIn('action="/dashboard/admin/rag/presets/delete" data-pending-immediate="1"', rag_all.text)
        self.assertIn('action="/dashboard/admin/rag/dynamic/delete" data-pending-immediate="1"', rag_all.text)

        # JSON payload to POST /dashboard/admin/rag/filters/test works cleanly.
        r_json = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/filters/test",
            body=json.dumps({"sample_text": "好的，谢谢老师！"}).encode("utf-8"),
            headers={
                **self.admin_auth,
                "origin": _PUBLIC_ORIGIN,
                "content-type": "application/json",
            },
        )
        self.assertEqual(r_json.status_code, 200)
        parsed = json.loads(r_json.text)
        self.assertTrue(parsed["ok"])
        self.assertEqual(parsed["category"], "invalid")
        self.assertTrue(parsed["is_closing_ack"])

        # Scoped export & invalid scope handling.
        r_tpl_exp = self.client.https_request(
            "GET", "/dashboard/admin/rag/export", query="scope=templates", headers=self.admin_auth
        )
        self.assertEqual(r_tpl_exp.status_code, 200)
        with zipfile.ZipFile(io.BytesIO(r_tpl_exp.body), "r") as zf:
            names = set(zf.namelist())
        self.assertIn("templates/greeting.md", names)
        self.assertFalse(any(n.startswith("filters/") or n.startswith("corpus/") for n in names))

        r_bad_scope = self.client.https_request(
            "GET", "/dashboard/admin/rag/export", query="scope=unknown", headers=self.admin_auth
        )
        self.assertEqual(r_bad_scope.status_code, 400)

    def test_corrupt_backup_asset_preserves_live_state_and_rolls_back_post_commit_failure(self) -> None:
        relay_store = RelayEventStore(self.runtime_root / "relay-events.jsonl")
        relay_store.record_event({"msg_id": "pre-backup-relay-1", "content": "pre"}, client_ip="127.0.0.1")
        self.app.state.relay_store = relay_store

        self.store.ingest_event(
            {
                "to_user": "official-acct",
                "from_user": "reader-pre",
                "msg_type": "text",
                "msg_id": "pre-backup-msg-1",
                "content": "备份前的咨询",
            },
            FilterDecision(category="question", reason="normal", normalized_text="备份前的咨询"),
        )
        assert self.store.media_store is not None
        pre_png = b"\x89PNG\r\n\x1a\n" + b"A" * 64
        pre_stored = self.store.media_store.save_bytes(pre_png)
        self.store.create_outbound_image_attachment(
            account_id="official-acct",
            reader_id="reader-pre",
            mime_type=pre_stored.mime_type,
            byte_size=pre_stored.byte_size,
            storage_name=pre_stored.storage_name,
            sha256=pre_stored.sha256,
            fetch_status="ready",
        )

        backup_resp = self.client.https_request(
            "POST",
            "/dashboard/admin/history/backup",
            body=urlencode({"include_assets": "yes", "include_media": "yes"}).encode("utf-8"),
            headers=self.admin_post_headers,
        )
        self.assertEqual(backup_resp.status_code, 200)
        backup_zip_bytes = backup_resp.body

        # Seed distinct post-backup live DB, media, relay, and Markdown asset state.
        live_ingest = self.store.ingest_event(
            {
                "to_user": "official-acct",
                "from_user": "reader-live",
                "msg_type": "text",
                "msg_id": "post-backup-live-msg",
                "content": "备份后新增的在线读者问题",
            },
            FilterDecision(category="question", reason="normal", normalized_text="备份后新增的在线读者问题"),
        )
        self.assertGreater(live_ingest.seq, 0)
        live_png = b"\x89PNG\r\n\x1a\n" + b"Z" * 128
        live_stored = self.store.media_store.save_bytes(live_png)
        live_att_id = self.store.create_outbound_image_attachment(
            account_id="official-acct",
            reader_id="reader-live",
            mime_type=live_stored.mime_type,
            byte_size=live_stored.byte_size,
            storage_name=live_stored.storage_name,
            sha256=live_stored.sha256,
            fetch_status="ready",
        )
        relay_store.record_event({"msg_id": "post-backup-live-relay", "content": "live"}, client_ip="127.0.0.1")
        live_greeting = "备份后在线运行的问候文案。"
        (self.templates_dir / "greeting.md").write_text(
            render_template_markdown(
                template_id="greeting",
                title="读者问候",
                slot="greeting",
                required=True,
                enabled=True,
                body=live_greeting,
            ),
            encoding="utf-8",
        )
        self.responder.reload_templates()

        expected_counts = self.store.history_table_counts()
        expected_relay_snap = relay_store.snapshot_bytes()
        expected_media_files = self.store.media_store.list_existing_files()

        # 1) Corrupt Markdown asset inside valid ZIP category must fail pre-commit and leave live state untouched.
        with zipfile.ZipFile(io.BytesIO(backup_zip_bytes), "r") as orig:
            entries = {info.filename: orig.read(info.filename) for info in orig.infolist() if not info.is_dir()}
        entries["assets/templates/broken_tpl.md"] = b"---\nid: [unclosed\n---\nbad\n"
        bad_zip = _make_asset_backup(entries)
        mp_bad, ct_bad = _multipart_body(
            {"confirm": "yes", "restore_assets": "yes"},
            [("backup_file", "bad_assets.zip", bad_zip)],
        )
        r_bad = self.client.https_request(
            "POST",
            "/dashboard/admin/history/restore",
            body=mp_bad,
            headers={**self.admin_auth, "origin": _PUBLIC_ORIGIN, "content-type": ct_bad},
        )
        self.assertEqual(r_bad.status_code, 303)
        self.assertIn("result=history-restore-corrupt", r_bad.headers["location"])

        self.assertEqual(self.store.history_table_counts(), expected_counts)
        with self.store._lock:
            live_row = self.store._conn.execute(
                "SELECT content FROM inbound_events WHERE msg_id = ?", ("post-backup-live-msg",)
            ).fetchone()
            att_row = self.store._conn.execute(
                "SELECT fetch_status, storage_name FROM media_attachments WHERE attachment_id = ?",
                (live_att_id,),
            ).fetchone()
        self.assertIsNotNone(live_row)
        self.assertEqual(live_row["content"], "备份后新增的在线读者问题")
        self.assertIsNotNone(att_row)
        self.assertEqual(att_row["fetch_status"], "ready")
        self.assertEqual(att_row["storage_name"], live_stored.storage_name)
        self.assertEqual(self.store.media_store.list_existing_files(), expected_media_files)
        self.assertEqual(self.store.media_store.read_bytes(live_stored.storage_name), live_png)
        self.assertEqual(relay_store.snapshot_bytes(), expected_relay_snap)
        self.assertEqual(self.responder.template_catalog.get_reply("greeting"), live_greeting)

        # 2) Post-DB-commit failure (simulated reload failure after asset write) rolls back DB, media, relay, and assets.
        self.responder.fail_next_preset_reload = True
        mp_ok, ct_ok = _multipart_body(
            {"confirm": "yes", "restore_assets": "yes"},
            [("backup_file", "backup.zip", backup_zip_bytes)],
        )
        r_fail_post = self.client.https_request(
            "POST",
            "/dashboard/admin/history/restore",
            body=mp_ok,
            headers={**self.admin_auth, "origin": _PUBLIC_ORIGIN, "content-type": ct_ok},
        )
        self.assertEqual(r_fail_post.status_code, 303)
        self.assertIn("result=history-restore-corrupt", r_fail_post.headers["location"])

        self.assertEqual(self.store.history_table_counts(), expected_counts)
        with self.store._lock:
            live_row2 = self.store._conn.execute(
                "SELECT content FROM inbound_events WHERE msg_id = ?", ("post-backup-live-msg",)
            ).fetchone()
            att_row2 = self.store._conn.execute(
                "SELECT fetch_status, storage_name FROM media_attachments WHERE attachment_id = ?",
                (live_att_id,),
            ).fetchone()
        self.assertIsNotNone(live_row2)
        self.assertIsNotNone(att_row2)
        self.assertEqual(att_row2["fetch_status"], "ready")
        self.assertEqual(self.store.media_store.list_existing_files(), expected_media_files)
        self.assertEqual(self.store.media_store.read_bytes(live_stored.storage_name), live_png)
        self.assertEqual(relay_store.snapshot_bytes(), expected_relay_snap)
        self.assertEqual(self.responder.template_catalog.get_reply("greeting"), live_greeting)

    def test_preset_draft_publish_respects_deleted_seeded_static_preset_alias(self) -> None:
        self.assertTrue(is_category_seeded(self.runtime_root, "presets"))

        # Delete seeded static preset `opening-hours` (alias "几点开门") and create a new dynamic preset reusing it.
        r_del = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/presets/delete",
            body=urlencode({"preset_id": "opening-hours", "tab": "presets"}).encode("utf-8"),
            headers=self.admin_post_headers,
        )
        self.assertEqual(r_del.status_code, 303)
        self.assertIn("result=preset-deleted", r_del.headers["location"])

        new_preset_md = (
            "---\n"
            'id: "new_opening_hours"\n'
            'title: "新版开馆时间"\n'
            "aliases:\n"
            '  - "几点开门"\n'
            'applicability: "仅适用于读者询问图书馆开闭馆时间"\n'
            "---\n"
            "每天 8:00-22:00 开放。\n"
        )
        r_create = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/presets/edit",
            body=urlencode(
                {
                    "mode": "create",
                    "tab": "presets",
                    "action": "create",
                    "markdown_content": new_preset_md,
                }
            ).encode("utf-8"),
            headers=self.admin_post_headers,
        )
        self.assertEqual(r_create.status_code, 303)
        self.assertIn("result=preset-created", r_create.headers["location"])

        # Publish an unrelated preset draft (and one reusing the old alias/id space) with AI auditor enabled.
        draft = self.store.create_preset_draft(
            mode="create",
            preset_id="wifi_help",
            title="校园网连接",
            aliases=("校园网怎么连",),
            applicability="适用于读者询问图书馆无线网络接入方法",
            body="请连接 STU-WLAN 并使用校园账号认证。",
            created_by="admin",
        )
        draft_app = FastAPI()
        draft_app.state.support_pipeline = self.pipeline
        draft_app.state.support_responder = self.responder
        draft_app.state.article_store = SimpleNamespace(root_dir=self.staged_dir)
        draft_app.state.rag_promotion_manager = self.manager
        draft_app.include_router(
            create_dashboard_router(
                admin_password="admin-long-password",
                librarian_password="librarian-long-password",
                public_origin=_PUBLIC_ORIGIN,
                preset_auditor_llm_fn=lambda *_: {"passed": True, "reasons": [], "suggestion": ""},
            )
        )
        draft_client = _HttpsASGIClient(draft_app)

        r_pub = draft_client.https_request(
            "POST",
            f"/dashboard/presets/drafts/{draft['draft_id']}/save",
            body=urlencode(
                {
                    "intent": "publish",
                    "mode": "create",
                    "preset_id": "wifi_help",
                    "title": "校园网连接",
                    "aliases": "校园网怎么连",
                    "applicability": "适用于读者询问图书馆无线网络接入方法",
                    "body": "请连接 STU-WLAN 并使用校园账号认证。",
                }
            ).encode("utf-8"),
            headers=self.admin_post_headers,
        )
        self.assertEqual(r_pub.status_code, 303)
        self.assertIn("result=published", r_pub.headers["location"])
        self.assertIsNotNone(self.responder.preset_catalog.match_exact("校园网怎么连"))
        self.assertIsNotNone(self.responder.preset_catalog.match_exact("几点开门"))

if __name__ == "__main__":
    unittest.main()
