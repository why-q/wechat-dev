from __future__ import annotations

import asyncio
import contextvars
import inspect
import io
import json
import os
import sqlite3
import threading
import unittest
from contextlib import ExitStack, closing
from unittest.mock import patch
import zipfile
import httpx
from support_backend.asset_restore import pending_corpus_index_rebuild
from support_backend.assets_migration import EVAL_CASES_FILENAME, is_category_seeded
from support_backend.filters import FilterDecision
from support_backend.templates import render_template_markdown
from tests.test_history_restore_transaction import _make_asset_backup

if __package__:
    from tests._dashboard_dynamic_assets_fixtures import (
        _DashboardDynamicAssetsTestsSupport,
        _PUBLIC_ORIGIN,
        _make_zip_bytes,
    )
else:
    from _dashboard_dynamic_assets_fixtures import (
        _DashboardDynamicAssetsTestsSupport,
        _PUBLIC_ORIGIN,
        _make_zip_bytes,
    )

class DashboardDynamicAssetsTestsBackupRestore(_DashboardDynamicAssetsTestsSupport):
    def test_backup_keeps_template_version_from_before_compression(self) -> None:
        greeting = self.templates_dir / "greeting.md"
        original = greeting.read_bytes()
        write = zipfile.ZipFile.write

        def replace_after_snapshot(archive, *args, **kwargs):
            write(archive, *args, **kwargs)
            greeting.write_bytes(original + b"\nupdated during compression\n")

        with patch.object(zipfile.ZipFile, "write", replace_after_snapshot):
            response = self.client.https_request(
                "POST", "/dashboard/admin/history/backup", body=b"include_assets=yes",
                headers=self.admin_post_headers,
            )
        self.assertEqual(response.status_code, 200)
        self.assertNotEqual(greeting.read_bytes(), original)
        with zipfile.ZipFile(io.BytesIO(response.body)) as archive:
            self.assertEqual(archive.read("assets/templates/greeting.md"), original)

    def test_history_backup_keeps_database_and_assets_consistent_during_restore(self) -> None:
        greeting = self.templates_dir / "greeting.md"
        asset_before_restore = render_template_markdown(
            template_id="greeting", title="读者问候", slot="greeting",
            required=True, enabled=True, body="restore-version",
        ).encode("utf-8")
        greeting.write_bytes(asset_before_restore)
        self.store.ingest_event(
            {
                "to_user": "official-acct",
                "from_user": "reader-restore-version",
                "msg_type": "text",
                "msg_id": "restore-version-message",
                "content": "restore-version",
            },
            FilterDecision(category="question", reason="normal", normalized_text="restore-version"),
        )

        route = next(
            route
            for candidate in self.app.routes
            for route in getattr(getattr(candidate, "original_router", candidate), "routes", (candidate,))
            if getattr(route, "path", None) == "/dashboard/admin/history/backup"
        )
        closure = inspect.getclosurevars(route.endpoint).nonlocals
        shared_locks = tuple(
            closure[name]
            for name in ("preset_publish_lock", "templates_lock", "filters_lock", "prompts_lock", "policies_lock")
        )

        async def exercise_backup_and_restore() -> None:
            auth_headers = {**self.admin_auth, "origin": _PUBLIC_ORIGIN}
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=self.app), base_url=_PUBLIC_ORIGIN,
            ) as client:
                restore_source = await client.post(
                    "/dashboard/admin/history/backup",
                    content=b"include_assets=yes",
                    headers={**auth_headers, "content-type": "application/x-www-form-urlencoded"},
                )
                self.assertEqual(restore_source.status_code, 200)

                self.store.ingest_event(
                    {
                        "to_user": "official-acct",
                        "from_user": "reader-snapshot-version",
                        "msg_type": "text",
                        "msg_id": "snapshot-version-message",
                        "content": "snapshot-version",
                    },
                    FilterDecision(category="question", reason="normal", normalized_text="snapshot-version"),
                )
                asset_during_backup = render_template_markdown(
                    template_id="greeting", title="读者问候", slot="greeting",
                    required=True, enabled=True, body="snapshot-version",
                ).encode("utf-8")
                greeting.write_bytes(asset_during_backup)

                compression_started = threading.Event()
                resume_compression = threading.Event()
                restore_waiting_for_lock = asyncio.Event()
                request_role = contextvars.ContextVar("backup_restore_role", default="")
                original_write = zipfile.ZipFile.write
                original_acquire = asyncio.Lock.acquire

                def pause_compression(archive, *args, **kwargs):
                    if kwargs.get("arcname") == "support.sqlite":
                        compression_started.set()
                        if not resume_compression.wait(5):
                            raise TimeoutError("backup compression was not released")
                    return original_write(archive, *args, **kwargs)

                async def observe_lock_acquire(lock):
                    if (
                        lock in shared_locks and request_role.get() == "restore" and lock.locked()
                    ):
                        restore_waiting_for_lock.set()
                    return await original_acquire(lock)

                async def create_snapshot():
                    token = request_role.set("backup")
                    try:
                        return await client.post(
                            "/dashboard/admin/history/backup",
                            content=b"include_assets=yes",
                            headers={**auth_headers, "content-type": "application/x-www-form-urlencoded"},
                        )
                    finally:
                        request_role.reset(token)

                async def restore_snapshot():
                    token = request_role.set("restore")
                    try:
                        return await client.post(
                            "/dashboard/admin/history/restore",
                            data={"confirm": "yes", "restore_assets": "yes"},
                            files={"backup_file": ("restore.zip", restore_source.content, "application/zip")},
                            headers=auth_headers,
                        )
                    finally:
                        request_role.reset(token)

                backup_task = restore_task = None
                try:
                    with (
                        patch.object(zipfile.ZipFile, "write", pause_compression),
                        patch.object(asyncio.Lock, "acquire", observe_lock_acquire),
                    ):
                        backup_task = asyncio.create_task(create_snapshot(), name="history-backup")
                        self.assertTrue(
                            await asyncio.to_thread(compression_started.wait, 5),
                            "backup did not reach compression after taking its snapshot",
                        )
                        restore_task = asyncio.create_task(restore_snapshot(), name="history-restore")
                        await asyncio.wait_for(restore_waiting_for_lock.wait(), timeout=5)
                        self.assertFalse(restore_task.done(), "restore must wait for backup compression")
                finally:
                    resume_compression.set()
                    tasks = [task for task in (backup_task, restore_task) if task is not None]
                    if tasks:
                        await asyncio.gather(*tasks, return_exceptions=True)

                self.assertIsNotNone(backup_task)
                self.assertIsNotNone(restore_task)
                backup_response = backup_task.result()
                restore_response = restore_task.result()
                self.assertEqual(backup_response.status_code, 200)
                self.assertEqual(restore_response.status_code, 303)
                self.assertIn("result=history-restored", restore_response.headers["location"])

                snapshot_db = self.root / "snapshot.sqlite"
                with zipfile.ZipFile(io.BytesIO(backup_response.content)) as archive:
                    self.assertEqual(
                        archive.read("assets/templates/greeting.md"), asset_during_backup,
                    )
                    snapshot_db.write_bytes(archive.read("support.sqlite"))
                with closing(sqlite3.connect(snapshot_db)) as snapshot:
                    snapshot_message = snapshot.execute(
                        "SELECT content FROM inbound_events WHERE msg_id = ?",
                        ("snapshot-version-message",),
                    ).fetchone()
                self.assertEqual(snapshot_message[0], "snapshot-version")

        asyncio.run(exercise_backup_and_restore())
        with self.store._lock:
            restore_message = self.store._conn.execute(
                "SELECT content FROM inbound_events WHERE msg_id = ?",
                ("restore-version-message",),
            ).fetchone()
            snapshot_message = self.store._conn.execute(
                "SELECT content FROM inbound_events WHERE msg_id = ?",
                ("snapshot-version-message",),
            ).fetchone()
        self.assertEqual(restore_message[0], "restore-version")
        self.assertIsNone(snapshot_message)
        self.assertEqual(greeting.read_bytes(), asset_before_restore)

    def test_history_restore_rejects_symlinked_asset_directory(self) -> None:
        from support_backend.asset_restore import stage_asset_restore

        target = self.root / "asset-target"
        target.mkdir()
        keep = target / "0. keep.md"
        remove = target / "0. remove.md"
        keep.write_text("keep", encoding="utf-8")
        remove.write_text("remove", encoding="utf-8")
        linked = self.root / "asset-link"
        linked.symlink_to(target, target_is_directory=True)

        with self.assertRaisesRegex(OSError, "unsafe_asset_path"):
            stage_asset_restore(
                self.store.db_path, self.store.maintenance_epoch + 1, {"corpus": {}}, None,
                {"corpus": linked}, max_bytes=1024, max_files=10,
            )

        self.assertEqual(keep.read_text(encoding="utf-8"), "keep")
        self.assertEqual(remove.read_text(encoding="utf-8"), "remove")

    def test_backup_asset_count_includes_eval_and_seed_files(self) -> None:
        from support_backend import dashboard_backup

        asset_dirs = {"eval": self.runtime_root / "eval", "runtime_root": self.runtime_root}
        with (
            patch.object(dashboard_backup, "_MAX_BACKUP_ASSET_FILES", 1),
            self.assertRaisesRegex(ValueError, "backup_too_large"),
        ):
            dashboard_backup._collect_backup_asset_entries(asset_dirs)

    def test_history_backup_rejects_symlinked_asset_directories(self) -> None:
        message = "history remains available without assets"
        self.store.ingest_event(
            {
                "to_user": "official-acct",
                "from_user": "reader-symlink-backup",
                "msg_type": "text",
                "msg_id": "symlink-backup-message",
                "content": message,
            },
            FilterDecision(category="question", reason="normal", normalized_text=message),
        )
        history_db = self.root / "history-only.sqlite"
        for directory, dangling in (
            (self.templates_dir, False),
            (self.templates_dir, True),
            (self.dynamic_corpus_dir, False),
            (self.dynamic_corpus_dir, True),
        ):
            with self.subTest(category=directory.name, dangling=dangling), ExitStack() as cleanup:
                original = directory.rename(self.root / f"original-{directory.name}")
                cleanup.callback(original.rename, directory)
                contents = {path.name: path.read_bytes() for path in original.iterdir()}
                target = self.root / "missing-asset-directory" if dangling else original
                directory.symlink_to(target, target_is_directory=True)
                cleanup.callback(directory.unlink, missing_ok=True)

                rejected = self._backup_assets()
                self.assertEqual(rejected.status_code, 409)
                self.assertNotIn("content-disposition", rejected.headers)
                self.assertFalse(zipfile.is_zipfile(io.BytesIO(rejected.body)))

                history_only = self.client.https_request(
                    "POST", "/dashboard/admin/history/backup", body=b"", headers=self.admin_post_headers,
                )
                self.assertEqual(history_only.status_code, 200)
                with zipfile.ZipFile(io.BytesIO(history_only.body)) as archive:
                    self.assertFalse(any(name.startswith("assets/") for name in archive.namelist()))
                    history_db.write_bytes(archive.read("support.sqlite"))
                with closing(sqlite3.connect(history_db)) as snapshot:
                    row = snapshot.execute(
                        "SELECT content FROM inbound_events WHERE msg_id = ?", ("symlink-backup-message",),
                    ).fetchone()
                self.assertEqual(row, (message,))
                self.assertEqual(directory.readlink(), target)
                self.assertEqual({path.name: path.read_bytes() for path in original.iterdir()}, contents)
                if dangling:
                    self.assertFalse(os.path.lexists(target))

    def test_history_backup_assets_rejects_invalid_sources(self) -> None:
        private_text = b"private-backup-asset-content"
        self.assertTrue((self.dynamic_presets_dir / "1. 开馆时间.md").is_file())
        self.app.state.eval_dir = self.runtime_root / "eval"
        conflicts = {
            f"templates/duplicate-{suffix}.md": render_template_markdown(
                template_id="backup_conflict", title="临时问候", slot="custom",
                required=False, enabled=True, body=f"{private_text.decode()} {suffix}",
            ).encode()
            for suffix in ("a", "b")
        }
        for case, files in (
            ("legacy_blank_preset", {
                "presets/1. legacy-empty.md": b"---\nid: legacy-empty\ntitle: " + private_text + b"\n---\n \n",
            }),
            ("invalid_utf8", {"corpus/0. invalid-encoding.md": private_text + b"\xff\n"}),
            ("nul", {"corpus/0. nul.md": private_text + b"\x00\n"}),
            ("template", {"templates/broken.md": b"---\nid: [unclosed\n---\n" + private_text + b"\n"}),
            ("eval", {f"eval/{EVAL_CASES_FILENAME}": b'{"private":"' + private_text + b'"\n'}),
            ("seed_state", {".seed-state.json": b'{"private":"' + private_text + b'"\n'}),
            ("catalog_conflict", conflicts),
        ):
            with self.subTest(case=case), ExitStack() as restore_files:
                for relative_path, content in files.items():
                    path = self.runtime_root / relative_path
                    if path.exists():
                        restore_files.callback(path.write_bytes, path.read_bytes())
                    else:
                        restore_files.callback(path.unlink, missing_ok=True)
                    path.write_bytes(content)

                rejected = self._backup_assets()
                self.assertEqual(rejected.status_code, 409)
                self.assertNotIn("content-disposition", rejected.headers)
                self.assertFalse(zipfile.is_zipfile(io.BytesIO(rejected.body)))
                self.assertTrue(any(name in rejected.text for name in files), rejected.text)
                self.assertNotIn(private_text, rejected.body)
                self.assertNotIn(str(self.root), rejected.text)
                self.assertNotIn(str(self.root).encode(), rejected.body)

                history_only = self.client.https_request(
                    "POST", "/dashboard/admin/history/backup", body=b"", headers=self.admin_post_headers,
                )
                self.assertEqual(history_only.status_code, 200)
                with zipfile.ZipFile(io.BytesIO(history_only.body)) as archive:
                    names = archive.namelist()
                    self.assertIn("support.sqlite", names)
                    self.assertFalse(any(name.startswith("assets/") for name in names))

    def test_history_export_rejects_background_only_corpus(self) -> None:
        for path in self.dynamic_corpus_dir.iterdir():
            path.unlink()
        (self.dynamic_corpus_dir / "9. xxx.txt").write_bytes(b"Background notes\n")
        self.assertTrue(is_category_seeded(self.runtime_root, "corpus"))

        rejected = self._backup_assets()
        self.assertEqual(rejected.status_code, 409)
        self.assertNotIn("content-disposition", rejected.headers)
        self.assertFalse(zipfile.is_zipfile(io.BytesIO(rejected.body)))

    def test_history_backup_rejects_non_discoverable_markdown_assets(self) -> None:
        database = self.root / "backup.sqlite"
        self.store.export_sqlite_backup(database)
        sqlite = database.read_bytes()
        greeting = self.templates_dir / "greeting.md"
        preset = self.dynamic_presets_dir / "1. 开馆时间.md"
        for category, original, filename in (
            ("templates", greeting, "greeting.MD"),
            ("presets", preset, "1.md"),
            ("presets", preset, "1. 开馆时间.MD"),
        ):
            with self.subTest(category=category, filename=filename):
                content = original.read_bytes()
                invalid = original.with_name(filename)
                original.rename(invalid)
                try:
                    rejected = self._backup_assets()
                finally:
                    invalid.rename(original)
                self.assertEqual(rejected.status_code, 409)
                self.assertNotIn("content-disposition", rejected.headers)

                backup = _make_asset_backup({"support.sqlite": sqlite, f"assets/{category}/{filename}": content})
                with zipfile.ZipFile(io.BytesIO(backup)) as archive:
                    self.assertEqual(json.loads(archive.read("backup-manifest.json")), {
                        "includes_assets": True, "asset_file_count": 1, "asset_total_bytes": len(content),
                        "empty_asset_categories": [], "asset_truncated": False, "asset_omitted_count": 0,
                    })
                epoch = self.store.maintenance_epoch
                self.assertIn("result=history-restore-corrupt", self._restore_backup(backup))
                self.assertEqual(self.store.maintenance_epoch, epoch)
                self.assertEqual(original.read_bytes(), content)
                self.assertFalse(invalid.exists())

    def test_hidden_template_blocks_incomplete_backup_and_survives_older_restore(self) -> None:
        original = self._backup_assets()
        self.assertEqual(original.status_code, 200)
        hidden = self.templates_dir / ".custom-reply.md"
        content = render_template_markdown(
            template_id="custom_reply", title="临时通知", slot="custom", required=False,
            enabled=True, body="周五闭馆。",
        ).encode()
        hidden.write_bytes(content)
        self.assertEqual(self.responder.reload_templates().get_reply("custom_reply"), "周五闭馆。")
        rejected = self._backup_assets()
        self.assertEqual(rejected.status_code, 409)
        self.assertNotIn("content-disposition", rejected.headers)

        self.assertIn("result=history-restored", self._restore_backup(original.body))
        self.assertEqual(hidden.read_bytes(), content)
        self.assertEqual(self.responder.template_catalog.get_reply("custom_reply"), "周五闭馆。")

    def test_restore_does_not_replace_a_local_symlink(self) -> None:
        original = self._backup_assets()
        self.assertEqual(original.status_code, 200)
        template = self.templates_dir / "greeting.md"
        target = self.root / "local.md"
        template.rename(target)
        template.symlink_to(target)
        epoch = self.store.maintenance_epoch
        self.assertIn("result=history-restore-corrupt", self._restore_backup(original.body))
        self.assertEqual(self.store.maintenance_epoch, epoch)
        self.assertEqual(template.readlink(), target)

    def test_backup_rejects_unrestorable_runtime_asset_names_and_links(self) -> None:
        from support_backend.dashboard_backup import _collect_backup_asset_entries

        for name in ("0. guide.txt", "0. bad\\name.md", "9. line\nbreak.md", "0. link.md"):
            with self.subTest(name=name):
                path = self.dynamic_corpus_dir / name
                if name == "0. link.md":
                    path.symlink_to(self.dynamic_corpus_dir / "0. 常见问题.md")
                else:
                    path.write_text("内容", encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "unsafe_backup_asset"):
                    _collect_backup_asset_entries({"corpus": self.dynamic_corpus_dir})
                path.unlink()

    def test_history_backup_rejects_excess_asset_file_count(self) -> None:
        from support_backend import dashboard_backup

        with patch.object(dashboard_backup, "_MAX_BACKUP_ASSET_FILES", 1):
            (self.dynamic_corpus_dir / "0. backup-limit-a.md").write_text("a", encoding="utf-8")
            (self.dynamic_corpus_dir / "9. backup-limit-b.md").write_text("b", encoding="utf-8")
            response = self.client.https_request(
                "POST", "/dashboard/admin/history/backup", body=b"include_assets=yes",
                headers=self.admin_post_headers,
            )
        self.assertEqual(response.status_code, 413)

    def test_history_backup_rejects_unrestorable_sizes(self) -> None:
        for setting in ("MAX_BACKUP_SQLITE_BYTES", "MAX_BACKUP_UPLOAD_BYTES",
                        "MAX_UPLOAD_FILE_BYTES", "_MAX_BACKUP_ASSETS_TOTAL_BYTES"):
            with self.subTest(setting=setting), patch(f"support_backend.dashboard_backup.{setting}", 100):
                response = self.client.https_request(
                    "POST", "/dashboard/admin/history/backup", body=b"include_assets=yes",
                    headers=self.admin_post_headers,
                )
                self.assertEqual(response.status_code, 413)
                self.assertNotIn("content-disposition", response.headers)

    def test_history_restore_rejects_unmanaged_target_corpus(self) -> None:
        from support_backend.dashboard_backup import build_history_backup_zip, extract_backup_upload

        source = self.root / "backup-corpus"
        source.mkdir()
        incoming = source / "0. Archived.md"
        content = b"# Archived guide\n\nLibrary services.\n"
        live = {path: path.read_bytes() for path in self.dynamic_corpus_dir.iterdir() if path.is_file()}
        for empty in (True, False):
            if not empty:
                incoming.write_bytes(content)
            backup, *_ = build_history_backup_zip(
                self.store, relay_store=None, operator="admin", now_epoch=self.store.now(),
                include_assets=True, asset_dirs={"corpus": source},
            )
            extracted, empty_categories = {}, set()
            extract_backup_upload("backup.zip", backup, self.root,
                                  extracted_assets=extracted, empty_categories=empty_categories)
            self.assertEqual(extracted, {} if empty else {f"corpus/{incoming.name}": content})
            self.assertEqual(empty_categories, {"corpus"} if empty else set())

            for filename in ("0. Public.txt", "9. Background.TXT"):
                with self.subTest(empty=empty, filename=filename):
                    unsupported = self.dynamic_corpus_dir / filename
                    unsupported.write_bytes(b"Live text corpus\n")
                    epoch = self.store.maintenance_epoch
                    try:
                        self.assertIn("result=history-restore-corrupt", self._restore_backup(backup))
                        self.assertEqual(self.store.maintenance_epoch, epoch)
                        self.assertEqual({path: path.read_bytes() for path in live}, live)
                        self.assertEqual(unsupported.read_bytes(), b"Live text corpus\n")
                        self.assertFalse((self.dynamic_corpus_dir / incoming.name).exists())
                    finally:
                        unsupported.unlink(missing_ok=True)
        self.manager.wait_for_idle(timeout=5.0)
        self.assertFalse(self.rebuild_calls)
        self.assertIsNone(pending_corpus_index_rebuild(self.store.db_path))

    def test_history_restore_without_selected_corpus_preserves_unmanaged_files(self) -> None:
        for filename in ("0. Public.txt", "9. Background.TXT"):
            (self.dynamic_corpus_dir / filename).write_bytes(b"Live text corpus\n")
        live = {path: path.read_bytes() for path in self.dynamic_corpus_dir.iterdir() if path.is_file()}
        preset = self.dynamic_presets_dir / "1. 开馆时间.md"
        original = preset.read_bytes()
        archived = original + b"\nArchived opening hours.\n"
        database = self.root / "backup.sqlite"
        self.store.export_sqlite_backup(database)
        entries = {"support.sqlite": database.read_bytes(), f"assets/presets/{preset.name}": archived}
        for restore_assets in (False, True):
            with self.subTest(restore_assets=restore_assets):
                selected = entries if restore_assets else {**entries, "assets/corpus/0. Archived.md": b"Archive\n"}
                epoch = self.store.maintenance_epoch
                location = self._restore_backup(_make_asset_backup(selected), restore_assets=restore_assets)
                self.assertIn("result=history-restored", location)
                self.assertGreater(self.store.maintenance_epoch, epoch)
                self.assertEqual(
                    {path: path.read_bytes() for path in self.dynamic_corpus_dir.iterdir() if path.is_file()}, live,
                )
                self.assertEqual(preset.read_bytes(), archived if restore_assets else original)
        self.manager.wait_for_idle(timeout=5.0)
        self.assertFalse(self.rebuild_calls)
        self.assertIsNone(pending_corpus_index_rebuild(self.store.db_path))

    def test_restore_empty_corpus_and_presets_removes_new_files_and_refreshes_index(self) -> None:
        for directory in (self.dynamic_corpus_dir, self.dynamic_presets_dir):
            for path in directory.glob("*.md"):
                path.unlink()
        backup = self.client.https_request(
            "POST", "/dashboard/admin/history/backup", body=b"include_assets=yes",
            headers=self.admin_post_headers,
        )
        self.assertEqual(backup.status_code, 200)
        corpus = self.dynamic_corpus_dir / "0. 新资料.md"
        preset = self.dynamic_presets_dir / "1. 新模板.md"
        for path in (corpus, preset):
            path.write_text("新增内容", encoding="utf-8")
        self.assertIn("result=history-restored", self._restore_backup(backup.body))
        status = self.manager.wait_for_idle(timeout=5.0)
        self.assertEqual(status.state, "succeeded", status.error_message)
        self.assertEqual((status.doc_count, status.chunk_count), (0, 0))
        self.assertIsNone(pending_corpus_index_rebuild(self.store.db_path))
        self.assertFalse(corpus.exists())
        self.assertFalse(preset.exists())
        self.assertEqual(len(self.rebuild_calls), 1)
        self.assertIsNotNone(self.rebuild_calls[0]["restore_generation"])

    def test_only_explicitly_empty_categories_are_cleared_without_asset_files(self) -> None:
        from support_backend.dashboard_backup import build_history_backup_zip

        empty = self.root / "empty"
        empty.mkdir()
        backup, *_ = build_history_backup_zip(
            self.store, relay_store=None, operator="admin", now_epoch=self.store.now(),
            include_assets=True, asset_dirs={"corpus": empty},
        )
        with zipfile.ZipFile(io.BytesIO(backup)) as archive:
            entries = {name: archive.read(name) for name in archive.namelist()}
        manifest = json.loads(entries["backup-manifest.json"])
        manifest["includes_assets"] = False
        entries["backup-manifest.json"] = json.dumps(manifest).encode()
        self.assertIn("result=history-restore-corrupt", self._restore_backup(_make_zip_bytes(entries)))
        self.assertTrue((self.dynamic_corpus_dir / "0. 常见问题.md").exists())

        self.assertIn("result=history-restored", self._restore_backup(backup))
        status = self.manager.wait_for_idle(timeout=5.0)
        self.assertEqual(status.state, "succeeded", status.error_message)
        self.assertEqual((status.doc_count, status.chunk_count), (0, 0))
        self.assertIsNone(pending_corpus_index_rebuild(self.store.db_path))
        self.assertFalse(list(self.dynamic_corpus_dir.glob("*.md")))
        self.assertTrue((self.dynamic_presets_dir / "1. 开馆时间.md").exists())
        self.assertEqual(len(self.rebuild_calls), 1)
        self.assertIsNotNone(self.rebuild_calls[0]["restore_generation"])

    def test_restore_preserves_exact_asset_limits_for_next_backup(self) -> None:
        from support_backend.dashboard_backup import MAX_UPLOAD_FILE_BYTES, _MAX_BACKUP_ASSETS_TOTAL_BYTES

        def backup() -> bytes:
            response = self._backup_assets()
            self.assertEqual(response.status_code, 200)
            return response.body

        seed = self.runtime_root / ".seed-state.json"
        compact = json.dumps(json.loads(seed.read_bytes()), separators=(",", ":")).encode()
        seed.write_bytes(compact)
        with zipfile.ZipFile(io.BytesIO(backup())) as archive:
            used = json.loads(archive.read("backup-manifest.json"))["asset_total_bytes"]
        remaining = _MAX_BACKUP_ASSETS_TOTAL_BYTES - used
        block = b"a" * MAX_UPLOAD_FILE_BYTES
        for offset in range(0, remaining, len(block)):
            (self.dynamic_corpus_dir / f"9. {offset}.md").write_bytes(block[:remaining - offset])
        exact = backup()
        largest = self.dynamic_corpus_dir / "9. 0.md"
        largest.unlink()
        self.assertIn("result=history-restored", self._restore_backup(exact))
        self.assertEqual(largest.read_bytes(), block)
        self.assertEqual(seed.read_bytes(), compact)
        with zipfile.ZipFile(io.BytesIO(backup())) as archive:
            manifest = json.loads(archive.read("backup-manifest.json"))
            self.assertEqual(manifest["asset_total_bytes"], _MAX_BACKUP_ASSETS_TOTAL_BYTES)

if __name__ == "__main__":
    unittest.main()
