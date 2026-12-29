from __future__ import annotations

import fcntl
import io
import json
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch
from urllib.parse import urlencode
import zipfile
from support_backend import dashboard as dashboard_module
from support_backend.assets_migration import is_category_seeded
from support_backend.templates import render_template_markdown
from tests.test_history_restore_transaction import _make_asset_backup

if __package__:
    from tests._dashboard_dynamic_assets_fixtures import (
        _DashboardDynamicAssetsTestsSupport,
        _PUBLIC_ORIGIN,
        _make_zip_bytes,
        _multipart_body,
    )
else:
    from _dashboard_dynamic_assets_fixtures import (
        _DashboardDynamicAssetsTestsSupport,
        _PUBLIC_ORIGIN,
        _make_zip_bytes,
        _multipart_body,
    )

class DashboardDynamicAssetsTestsRestoreTransactions(_DashboardDynamicAssetsTestsSupport):
    def test_corpus_edits_wait_for_restore_snapshot_and_publish_or_rollback(self) -> None:
        archived = "9. Archived.md"
        markdown = "# Handbook\n\nA guide to library services.\n"
        database = self.root / "restore-corpus.sqlite"
        self.store.export_sqlite_backup(database)
        archive = _make_asset_backup({
            "support.sqlite": database.read_bytes(), f"assets/corpus/{archived}": markdown.encode(),
        })
        body, content_type = _multipart_body(
            {"confirm": "yes", "restore_assets": "yes"}, [("backup_file", "backup.zip", archive)],
        )
        flock = fcntl.flock
        stage = dashboard_module.stage_asset_restore
        publish = dashboard_module._write_validated_backup_assets
        undo = dashboard_module._restore_backup_asset_targets

        for final_phase in ("publish", "rollback"):
            with self.subTest(final_phase=final_phase):
                corpus = self.runtime_root / f"initially-missing-{final_phase}"
                self.responder.dynamic_corpus_dir = self.manager.dynamic_corpus_dir = corpus
                phases = ("snapshot", final_phase)
                paused = {phase: threading.Event() for phase in phases}
                resume = {phase: threading.Event() for phase in phases}
                attempted = {phase: threading.Event() for phase in phases}
                blocked = {phase: threading.Event() for phase in phases}
                editor = threading.local()

                def pause(phase: str) -> None:
                    paused[phase].set()
                    self.assertTrue(resume[phase].wait(5), f"restore did not resume at {phase}")

                def pause_before_snapshot(*args, **kwargs):
                    pause("snapshot")
                    return stage(*args, **kwargs)

                def publish_backup(*args, **kwargs):
                    if final_phase == "publish":
                        pause("publish")
                    result = publish(*args, **kwargs)
                    if final_phase == "rollback":
                        raise OSError("asset publish interrupted")
                    return result

                def rollback_backup(*args, **kwargs):
                    pause("rollback")
                    return undo(*args, **kwargs)

                def observe_editor_lock(fd, operation):
                    phase = getattr(editor, "phase", None)
                    if phase is None or operation != fcntl.LOCK_EX:
                        return flock(fd, operation)
                    editor.phase = None
                    try:
                        flock(fd, operation | fcntl.LOCK_NB)
                    except BlockingIOError:
                        blocked[phase].set()
                        attempted[phase].set()
                        return flock(fd, operation)
                    attempted[phase].set()

                def edit_corpus(phase: str):
                    editor.phase = phase
                    return self.manager.write_corpus_document(f"9. Edit {phase}.md", markdown, actor="test")

                with (
                    patch.object(fcntl, "flock", observe_editor_lock),
                    patch.object(dashboard_module, "stage_asset_restore", side_effect=pause_before_snapshot),
                    patch.object(dashboard_module, "_write_validated_backup_assets", side_effect=publish_backup),
                    patch.object(dashboard_module, "_restore_backup_asset_targets", side_effect=rollback_backup),
                    ThreadPoolExecutor(max_workers=3) as workers,
                ):
                    restored = workers.submit(
                        self.client.https_request, "POST", "/dashboard/admin/history/restore", body=body,
                        headers={**self.admin_post_headers, "content-type": content_type},
                    )
                    editors = []
                    try:
                        for phase in phases:
                            self.assertTrue(paused[phase].wait(5), f"restore did not reach {phase}")
                            editors.append(workers.submit(edit_corpus, phase))
                            self.assertTrue(attempted[phase].wait(5), f"editor did not reach the lock at {phase}")
                            self.assertTrue(blocked[phase].is_set(), f"editor acquired the lock during {phase}")
                            if phase == "snapshot":
                                self.assertFalse(corpus.exists())
                            resume[phase].set()
                    finally:
                        for signal in resume.values():
                            signal.set()
                    response = restored.result(timeout=5)
                    for edit in editors:
                        path, _ = edit.result(timeout=5)
                        self.assertEqual(path.read_text(), markdown)
                outcome = "history-restored" if final_phase == "publish" else "history-restore-failed"
                self.assertIn(f"result={outcome}", response.headers["location"])
                self.assertEqual((corpus / archived).exists(), final_phase == "publish")
                self.manager.wait_for_idle(timeout=5.0)

    def test_incomplete_legacy_assets_allow_only_history_restore(self) -> None:
        database = self.root / "backup.sqlite"
        self.store.export_sqlite_backup(database)
        entries = {"support.sqlite": database.read_bytes(), "assets/corpus/9. 本馆简介.md": b"background"}
        live = {path: path.read_bytes() for path in self.dynamic_corpus_dir.glob("*.md")}
        for manifest in (None, b'{"asset_truncated":true,"asset_omitted_count":1}'):
            with self.subTest(manifest=manifest):
                if manifest is not None:
                    entries["backup-manifest.json"] = manifest
                archive = _make_zip_bytes(entries)
                epoch = self.store.maintenance_epoch
                self.assertIn("result=history-restore-corrupt", self._restore_backup(archive))
                self.assertEqual(self.store.maintenance_epoch, epoch)
                self.assertEqual({path: path.read_bytes() for path in live}, live)
                self.assertIn("result=history-restored", self._restore_backup(archive, restore_assets=False))
                self.assertGreater(self.store.maintenance_epoch, epoch)
                self.assertEqual({path: path.read_bytes() for path in live}, live)
        self.assertFalse(self.rebuild_calls)

    def test_ambiguous_or_inconsistent_asset_manifest_rejects_entire_restore(self) -> None:
        database = self.root / "backup.sqlite"
        self.store.export_sqlite_backup(database)
        entries = {"support.sqlite": database.read_bytes(), "assets/corpus/9. 本馆简介.md": b"background"}
        with zipfile.ZipFile(io.BytesIO(_make_asset_backup(entries))) as archive:
            raw = archive.read("backup-manifest.json")
        manifest = json.loads(raw)
        epoch = self.store.maintenance_epoch

        def reject(data: bytes) -> None:
            entries["backup-manifest.json"] = data
            self.assertIn("result=history-restore-corrupt", self._restore_backup(_make_zip_bytes(entries)))
            self.assertEqual(self.store.maintenance_epoch, epoch)

        reject(b"{invalid")
        reject(b'{"asset_truncated":true,' + raw[1:])
        for field in manifest:
            with self.subTest(missing=field):
                reject(json.dumps({k: v for k, v in manifest.items() if k != field}).encode())
        for field, value in (
            ("includes_assets", False), ("asset_truncated", True), ("asset_omitted_count", 1),
            ("asset_file_count", 2), ("asset_total_bytes", 0), ("asset_file_count", True),
            ("asset_omitted_count", False), ("asset_truncated", 0), ("asset_total_bytes", 10.0),
            ("empty_asset_categories", None), ("empty_asset_categories", ["corpus"]),
            ("empty_asset_categories", ["presets", "presets"]), ("empty_asset_categories", ["eval"]),
            ("empty_asset_categories", ["unknown"]),
        ):
            with self.subTest(field=field, value=value):
                reject(json.dumps({**manifest, field: value}).encode())

        entries["backup-manifest.json"] = raw
        duplicate = io.BytesIO(_make_zip_bytes(entries))
        with zipfile.ZipFile(duplicate, "a") as archive, self.assertWarns(UserWarning):
            archive.writestr("backup-manifest.json", raw)
        self.assertIn("result=history-restore-corrupt", self._restore_backup(duplicate.getvalue()))
        self.assertEqual(self.store.maintenance_epoch, epoch)
        self.assertTrue((self.dynamic_corpus_dir / "0. 常见问题.md").exists())
        self.assertTrue((self.dynamic_presets_dir / "1. 开馆时间.md").exists())

    def test_history_backup_and_restore_assets_round_trip(self) -> None:
        # 1) Customize a template and verify admin panel exposes both asset checkboxes.
        admin_page = self.client.https_request("GET", "/dashboard/admin", headers=self.admin_auth)
        self.assertEqual(admin_page.status_code, 200)
        self.assertIn('name="include_assets"', admin_page.text)
        self.assertIn('name="restore_assets"', admin_page.text)

        custom_greeting = "您好！这是备份前的专属问候文案。"
        (self.templates_dir / "greeting.md").write_text(
            render_template_markdown(
                template_id="greeting",
                title="读者问候",
                slot="greeting",
                required=True,
                enabled=True,
                body=custom_greeting,
            ),
            encoding="utf-8",
        )
        self.responder.reload_templates()

        # 2) Backup with include_assets=yes
        corpus = self.dynamic_corpus_dir / "0. 常见问题.MD"
        corpus.with_suffix(".md").rename(corpus)
        corpus_content = corpus.read_bytes()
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
            self.assertEqual(zf.read(f"assets/corpus/{corpus.name}"), corpus_content)
        self.assertTrue(manifest["includes_assets"])
        self.assertGreater(manifest["asset_file_count"], 10)
        self.assertIn("assets/presets/1. 开馆时间.md", names)
        self.assertIn("assets/templates/greeting.md", names)
        self.assertIn("assets/filters/emergency_safety.md", names)
        self.assertIn("assets/.seed-state.json", names)

        # 3) Mutate/delete runtime assets on disk after backup!
        corpus.unlink()
        (self.templates_dir / "greeting.md").write_text(
            render_template_markdown(
                template_id="greeting",
                title="读者问候",
                slot="greeting",
                required=True,
                enabled=True,
                body="被覆盖的临时问候文案",
            ),
            encoding="utf-8",
        )
        self.responder.reload_templates()
        self.assertEqual(self.responder.template_catalog.get_reply("greeting"), "被覆盖的临时问候文案")

        # 4) Restore with restore_assets=yes -> restores all assets, hot-reloads, and rebuilds index!
        mp_restore, ct_restore = _multipart_body(
            {"confirm": "yes", "restore_assets": "yes"},
            [("backup_file", "backup.zip", backup_zip_bytes)],
        )
        reloads_p_before = self.responder.preset_reloads
        reloads_t_before = self.responder.template_reloads
        reloads_f_before = self.responder.filter_reloads
        r_restore = self.client.https_request(
            "POST",
            "/dashboard/admin/history/restore",
            body=mp_restore,
            headers={**self.admin_auth, "origin": _PUBLIC_ORIGIN, "content-type": ct_restore},
        )
        self.assertEqual(r_restore.status_code, 303)
        self.assertIn("result=history-restored", r_restore.headers["location"])
        self.assertIn("assets=", r_restore.headers["location"])
        self.manager.wait_for_idle(timeout=5.0)
        self.assertEqual(corpus.read_bytes(), corpus_content)
        self.assertEqual(self.responder.template_catalog.get_reply("greeting"), custom_greeting)
        self.assertGreater(self.responder.preset_reloads, reloads_p_before)
        self.assertGreater(self.responder.template_reloads, reloads_t_before)
        self.assertGreater(self.responder.filter_reloads, reloads_f_before)
        self.assertEqual(len(self.rebuild_calls), 1)
        self.assertTrue(is_category_seeded(self.runtime_root, "corpus"))

        # 5) Malicious backup ZIP with invalid assets category path rejected as corrupt!
        with zipfile.ZipFile(io.BytesIO(backup_zip_bytes), "r") as orig:
            entries = {info.filename: orig.read(info.filename) for info in orig.infolist() if not info.is_dir()}
        entries["assets/evil_cat/hack.md"] = b"---\ntitle: x\n---\nbody\n"
        bad_zip = _make_zip_bytes(entries)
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

if __name__ == "__main__":
    unittest.main()
