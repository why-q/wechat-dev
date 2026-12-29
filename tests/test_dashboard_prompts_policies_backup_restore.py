from __future__ import annotations

import io
import json
import unittest
from urllib.parse import urlencode
import zipfile
from relay_receiver import RelayEventStore
from support_backend.filters import FilterDecision
from support_backend.policies import SYSTEM_POLICY_MAP, render_policy_markdown
from support_backend.prompts import render_prompt_markdown
from tests.test_history_restore_transaction import _make_asset_backup

if __package__:
    from tests._dashboard_prompts_policies_fixtures import (
        _DashboardPromptsPoliciesTestsSupport,
        _PUBLIC_ORIGIN,
        _make_zip_bytes,
        _multipart_body,
    )
else:
    from _dashboard_prompts_policies_fixtures import (
        _DashboardPromptsPoliciesTestsSupport,
        _PUBLIC_ORIGIN,
        _make_zip_bytes,
        _multipart_body,
    )

class DashboardPromptsPoliciesTestsBackupRestore(_DashboardPromptsPoliciesTestsSupport):
    def test_direct_upload_zip_auto_import_and_scoped_export_prompts_policies(self) -> None:
        # 1) Direct upload with target_layer=prompts and target_layer=policies
        good_prompt_md = render_prompt_markdown(
            prompt_id="uploaded_prompt_one",
            title="直接上传提示词",
            slot="custom",
            required=False,
            enabled=True,
            body="直接上传测试提示词正文。",
        ).encode("utf-8")
        bad_prompt_md = "---\nid: \"bad\"\ntitle: \"缺失正文\"\n---\n".encode("utf-8")
        mp_p, ct_p = _multipart_body(
            {"target_layer": "prompts", "tab": "prompts"},
            [
                ("files", "uploaded_prompt_one.md", good_prompt_md),
                ("files", "bad_prompt.md", bad_prompt_md),
            ],
        )
        r_up_p = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/upload",
            body=mp_p,
            headers={**self.admin_auth, "origin": _PUBLIC_ORIGIN, "content-type": ct_p},
        )
        self.assertEqual(r_up_p.status_code, 303)
        self.assertIn("result=imported", r_up_p.headers["location"])
        self.assertIn("saved=1", r_up_p.headers["location"])
        self.assertIn("skipped=1", r_up_p.headers["location"])
        self.assertIsNotNone(self.responder.prompt_catalog.get("uploaded_prompt_one"))

        good_policy_md = render_policy_markdown(
            policy_id="uploaded_policy_one",
            title="直接上传策略",
            slot="custom",
            required=False,
            enabled=True,
            config={"patterns": [r"^直接上传策略词$"]},
        ).encode("utf-8")
        bad_policy_md = render_policy_markdown(
            policy_id="bad_redos_upload",
            title="危险正则上传",
            slot="custom",
            required=False,
            enabled=True,
            config={"patterns": [r"(a+)+$"]},
        ).encode("utf-8")
        mp_pol, ct_pol = _multipart_body(
            {"target_layer": "policies", "tab": "policies"},
            [
                ("files", "uploaded_policy_one.md", good_policy_md),
                ("files", "bad_policy.md", bad_policy_md),
            ],
        )
        r_up_pol = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/upload",
            body=mp_pol,
            headers={**self.admin_auth, "origin": _PUBLIC_ORIGIN, "content-type": ct_pol},
        )
        self.assertEqual(r_up_pol.status_code, 303)
        self.assertIn("result=imported", r_up_pol.headers["location"])
        self.assertIn("saved=1", r_up_pol.headers["location"])
        self.assertIn("skipped=1", r_up_pol.headers["location"])
        self.assertIsNotNone(self.responder.policy_catalog.get("uploaded_policy_one"))
        self.assertIsNone(self.responder.policy_catalog.get("bad_redos_upload"))

        # 2) ZIP auto-import using both directory path (`prompts/`, `policies/`) and YAML key auto-detection!
        zip_bundle = _make_zip_bytes(
            {
                "prompts/zip_dir_prompt.md": render_prompt_markdown(
                    prompt_id="zip_dir_prompt",
                    title="ZIP目录提示词",
                    slot="custom",
                    required=False,
                    enabled=True,
                    body="来自 ZIP prompts/ 目录的提示词。",
                ).encode("utf-8"),
                "policies/zip_dir_policy.md": render_policy_markdown(
                    policy_id="zip_dir_policy",
                    title="ZIP目录策略",
                    slot="custom",
                    required=False,
                    enabled=True,
                    config={"patterns": [r"^目录策略$"]},
                ).encode("utf-8"),
                # No directory prefix: auto-detect via YAML keys!
                "clarify_question.md": render_prompt_markdown(
                    prompt_id="clarify_question",
                    title="模糊咨询澄清提问提示词",
                    slot="clarify_question",
                    required=True,
                    enabled=True,
                    body="请通过一句话补充校区或问题详情（ZIP自动更新）。",
                ).encode("utf-8"),
                "yaml_detected_policy.md": render_policy_markdown(
                    policy_id="yaml_detected_policy",
                    title="YAML识别策略",
                    slot="custom",
                    required=False,
                    enabled=True,
                    config={"patterns": [r"^自动识别正则$"]},
                ).encode("utf-8"),
            }
        )
        mp_zip, ct_zip = _multipart_body(
            {"target_layer": "auto", "tab": "all"},
            [("files", "prompts-policies.zip", zip_bundle)],
        )
        r_zip = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/upload",
            body=mp_zip,
            headers={**self.admin_auth, "origin": _PUBLIC_ORIGIN, "content-type": ct_zip},
        )
        self.assertEqual(r_zip.status_code, 303)
        self.assertIn("result=imported", r_zip.headers["location"])
        self.assertIn("saved=4", r_zip.headers["location"])
        self.assertIsNotNone(self.responder.prompt_catalog.get("zip_dir_prompt"))
        self.assertIsNotNone(self.responder.policy_catalog.get("zip_dir_policy"))
        self.assertIsNotNone(self.responder.policy_catalog.get("yaml_detected_policy"))
        self.assertEqual(
            self.responder.prompt_catalog.get_prompt_text("clarify_question"),
            "请通过一句话补充校区或问题详情（ZIP自动更新）。",
        )

        # 3) Scoped export for prompts, policies, and all!
        for scope, expected_prefix, expected_member, forbidden_prefix in (
            ("prompts", "prompts/", "prompts/tier1_decision.md", "policies/"),
            ("policies", "policies/", "policies/site_branding.md", "prompts/"),
        ):
            r_exp = self.client.https_request(
                "GET", "/dashboard/admin/rag/export", query=f"scope={scope}", headers=self.admin_auth
            )
            self.assertEqual(r_exp.status_code, 200)
            self.assertEqual(r_exp.headers.get("cache-control"), "no-store")
            with zipfile.ZipFile(io.BytesIO(r_exp.body), "r") as zf:
                names = set(zf.namelist())
            self.assertIn(expected_member, names)
            self.assertTrue(all(n.startswith(expected_prefix) for n in names))
            self.assertFalse(any(n.startswith(forbidden_prefix) for n in names))

        r_all = self.client.https_request(
            "GET", "/dashboard/admin/rag/export", query="scope=all", headers=self.admin_auth
        )
        self.assertEqual(r_all.status_code, 200)
        with zipfile.ZipFile(io.BytesIO(r_all.body), "r") as zf:
            all_names = set(zf.namelist())
        self.assertIn("prompts/zip_dir_prompt.md", all_names)
        self.assertIn("policies/zip_dir_policy.md", all_names)
        self.assertIn("templates/greeting.md", all_names)
        self.assertIn("filters/emergency_safety.md", all_names)

    def test_history_backup_and_restore_preserves_prompts_and_policies(self) -> None:
        # Customize one prompt and one policy (site_branding) before backup.
        custom_clarify = "备份前自定义的澄清提问提示词。"
        (self.prompts_dir / "clarify_question.md").write_text(
            render_prompt_markdown(
                prompt_id="clarify_question",
                title="模糊咨询澄清提问提示词",
                slot="clarify_question",
                required=True,
                enabled=True,
                body=custom_clarify,
            ),
            encoding="utf-8",
        )
        custom_brand_cfg = dict(SYSTEM_POLICY_MAP["site_branding"].default_config)
        custom_brand_cfg["site_name"] = "备份前定制品牌名"
        (self.policies_dir / "site_branding.md").write_text(
            render_policy_markdown(
                policy_id="site_branding",
                title="站点品牌与引用模板",
                slot="site_branding",
                required=True,
                enabled=True,
                config=custom_brand_cfg,
            ),
            encoding="utf-8",
        )
        self.responder.reload_prompts()
        self.responder.reload_policies()

        backup_resp = self.client.https_request(
            "POST",
            "/dashboard/admin/history/backup",
            body=urlencode({"include_assets": "yes"}).encode("utf-8"),
            headers=self.admin_post_headers,
        )
        self.assertEqual(backup_resp.status_code, 200)
        self.assertEqual(backup_resp.headers.get("cache-control"), "no-store")
        backup_zip_bytes = backup_resp.body
        with zipfile.ZipFile(io.BytesIO(backup_zip_bytes), "r") as zf:
            names = set(zf.namelist())
            manifest = json.loads(zf.read("backup-manifest.json").decode("utf-8"))
        self.assertTrue(manifest["includes_assets"])
        self.assertIn("assets/prompts/clarify_question.md", names)
        self.assertIn("assets/prompts/BASE.md", names)
        self.assertIn("assets/policies/site_branding.md", names)

        # Overwrite prompt & policy on disk after backup.
        (self.prompts_dir / "clarify_question.md").write_text(
            render_prompt_markdown(
                prompt_id="clarify_question",
                title="模糊咨询澄清提问提示词",
                slot="clarify_question",
                required=True,
                enabled=True,
                body="被临时覆盖的澄清词",
            ),
            encoding="utf-8",
        )
        tmp_brand_cfg = dict(SYSTEM_POLICY_MAP["site_branding"].default_config)
        tmp_brand_cfg["site_name"] = "临时被覆盖品牌"
        (self.policies_dir / "site_branding.md").write_text(
            render_policy_markdown(
                policy_id="site_branding",
                title="站点品牌与引用模板",
                slot="site_branding",
                required=True,
                enabled=True,
                config=tmp_brand_cfg,
            ),
            encoding="utf-8",
        )
        self.responder.reload_prompts()
        self.responder.reload_policies()

        mp_restore, ct_restore = _multipart_body(
            {"confirm": "yes", "restore_assets": "yes"},
            [("backup_file", "backup.zip", backup_zip_bytes)],
        )
        reloads_prm_before = self.responder.prompt_reloads
        reloads_pol_before = self.responder.policy_reloads
        r_restore = self.client.https_request(
            "POST",
            "/dashboard/admin/history/restore",
            body=mp_restore,
            headers={**self.admin_auth, "origin": _PUBLIC_ORIGIN, "content-type": ct_restore},
        )
        self.assertEqual(r_restore.status_code, 303)
        self.assertIn("result=history-restored", r_restore.headers["location"])
        self.manager.wait_for_idle(timeout=5.0)
        self.assertEqual(self.responder.prompt_catalog.get_prompt_text("clarify_question"), custom_clarify)
        self.assertEqual(self.responder.policy_catalog.site_branding.site_name, "备份前定制品牌名")
        self.assertGreater(self.responder.prompt_reloads, reloads_prm_before)
        self.assertGreater(self.responder.policy_reloads, reloads_pol_before)

        # Seed distinct post-restore live DB, media, relay, and prompt/policy state before rejecting corrupt asset ZIP!
        relay_store = RelayEventStore(self.runtime_root / "relay-events.jsonl")
        relay_store.record_event({"msg_id": "live-relay-after-restore", "content": "live"}, client_ip="127.0.0.1")
        self.app.state.relay_store = relay_store
        self.store.ingest_event(
            {
                "to_user": "official-acct",
                "from_user": "reader-live-policy",
                "msg_type": "text",
                "msg_id": "live-msg-after-restore",
                "content": "恢复后的新增读者咨询",
            },
            FilterDecision(category="question", reason="normal", normalized_text="恢复后的新增读者咨询"),
        )
        assert self.store.media_store is not None
        live_png = b"\x89PNG\r\n\x1a\n" + b"P" * 48
        live_stored = self.store.media_store.save_bytes(live_png)
        self.store.create_outbound_image_attachment(
            account_id="official-acct",
            reader_id="reader-live-policy",
            mime_type=live_stored.mime_type,
            byte_size=live_stored.byte_size,
            storage_name=live_stored.storage_name,
            sha256=live_stored.sha256,
            fetch_status="ready",
        )
        live_brand_cfg = dict(SYSTEM_POLICY_MAP["site_branding"].default_config)
        live_brand_cfg["site_name"] = "当前线上品牌名"
        (self.policies_dir / "site_branding.md").write_text(
            render_policy_markdown(
                policy_id="site_branding",
                title="站点品牌与引用模板",
                slot="site_branding",
                required=True,
                enabled=True,
                config=live_brand_cfg,
            ),
            encoding="utf-8",
        )
        self.responder.reload_policies()
        expected_counts = self.store.history_table_counts()
        expected_relay_snap = relay_store.snapshot_bytes()
        expected_media_files = self.store.media_store.list_existing_files()

        # Reject corrupt prompt/policy asset in backup ZIP without touching live DB/media/relay/assets!
        with zipfile.ZipFile(io.BytesIO(backup_zip_bytes), "r") as orig:
            entries = {info.filename: orig.read(info.filename) for info in orig.infolist() if not info.is_dir()}
        entries["assets/policies/evil_redos.md"] = render_policy_markdown(
            policy_id="evil_redos",
            title="恶意正则",
            slot="custom",
            required=False,
            enabled=True,
            config={"patterns": [r"(a+)+$"]},
        ).encode("utf-8")
        bad_zip = _make_asset_backup(entries)
        mp_bad, ct_bad = _multipart_body(
            {"confirm": "yes", "restore_assets": "yes"},
            [("backup_file", "bad.zip", bad_zip)],
        )
        r_bad_restore = self.client.https_request(
            "POST",
            "/dashboard/admin/history/restore",
            body=mp_bad,
            headers={**self.admin_auth, "origin": _PUBLIC_ORIGIN, "content-type": ct_bad},
        )
        self.assertEqual(r_bad_restore.status_code, 303)
        self.assertIn("result=history-restore-corrupt", r_bad_restore.headers["location"])
        self.assertEqual(self.store.history_table_counts(), expected_counts)
        with self.store._lock:
            live_row = self.store._conn.execute(
                "SELECT content FROM inbound_events WHERE msg_id = ?", ("live-msg-after-restore",)
            ).fetchone()
        self.assertIsNotNone(live_row)
        self.assertEqual(live_row["content"], "恢复后的新增读者咨询")
        self.assertEqual(self.store.media_store.list_existing_files(), expected_media_files)
        self.assertEqual(self.store.media_store.read_bytes(live_stored.storage_name), live_png)
        self.assertEqual(relay_store.snapshot_bytes(), expected_relay_snap)
        self.assertEqual(self.responder.policy_catalog.site_branding.site_name, "当前线上品牌名")

if __name__ == "__main__":
    unittest.main()
