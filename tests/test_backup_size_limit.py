"""Reject oversized history downloads before copying the SQLite database."""

from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock, patch

from support_backend import SupportStore
from support_backend import dashboard_backup
from support_backend.asset_restore import (
    MAX_SEED_STATE_BYTES,
    finish_asset_restore,
    mark_asset_restore_rollback,
    restore_backup_asset_targets,
    stage_asset_restore,
    write_validated_backup_assets,
)


class BackupSizeLimitTests(unittest.TestCase):
    def test_download_rejects_oversized_database_before_copy(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = SupportStore(Path(directory) / "history.sqlite")
            connection = store._conn
            proxy = Mock(wraps=connection)
            proxy.backup.side_effect = AssertionError("oversized database was copied")
            try:
                with patch.object(store, "_conn", proxy), patch.object(dashboard_backup, "MAX_BACKUP_SQLITE_BYTES", 1):
                    with self.assertRaisesRegex(ValueError, "backup_too_large"):
                        dashboard_backup.build_history_backup_zip(
                            store, relay_store=None, operator="admin", now_epoch=0,
                        )
                proxy.backup.assert_not_called()
            finally:
                store.close()

    def test_empty_case_bank_can_follow_assets_at_total_byte_limit(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "0. guide.md").write_bytes(b"guide")
            (root / "cases.jsonl").write_bytes(b"")
            seed = b'{"seeded_categories":{"corpus":{"seeded":true},"eval":{"seeded":true}}}'
            dirs = {"corpus": root, "eval": root, "runtime_root": root}
            with (
                SupportStore(root / "history.sqlite") as store,
                patch.object(dashboard_backup, "_MAX_BACKUP_ASSETS_TOTAL_BYTES", 5 + len(seed)),
            ):
                with self.assertRaisesRegex(ValueError, "backup_too_large"):
                    dashboard_backup.build_history_backup_zip(
                        store, relay_store=None, operator="admin", now_epoch=0,
                        include_assets=True, asset_dirs=dirs,
                    )
                (root / ".seed-state.json").write_bytes(seed)
                payload, *_ = dashboard_backup.build_history_backup_zip(
                    store, relay_store=None, operator="admin", now_epoch=0,
                    include_assets=True, asset_dirs=dirs,
                )
                extracted = {}
                dashboard_backup.extract_backup_upload("backup.zip", payload, root, extracted_assets=extracted)
            self.assertEqual(extracted, {
                "corpus/0. guide.md": b"guide", "eval/cases.jsonl": b"", ".seed-state.json": seed,
            })

    def test_exact_limit_backup_restores_and_rolls_back_external_markers(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            root, shared, presets = (base / name for name in ("runtime", "shared", "presets"))
            for path in (root, shared, presets):
                path.mkdir()
            dirs = {
                "corpus": shared, "eval": shared, "presets": presets, "templates": root, "runtime_root": root,
            }
            root_seed, shared_seed, preset_seed = (path / ".seed-state.json" for path in (root, shared, presets))
            guide = shared / "0. guide.md"
            assets = {
                guide: b"# Backup\n",
                shared / "cases.jsonl": b"",
                presets / "1. hours.md": b"# Opening hours\n\nWeekdays\n",
                root_seed: (b'{"source":"backup","seeded_categories":{"corpus":{"seeded":true},'
                            b'"eval":{"seeded":true},"presets":{"seeded":true},"templates":{"seeded":true}}}'),
            }
            markers = {
                shared_seed: b'{ "source": "local" }\n',
                preset_seed: b'{"seeded_categories":{"presets":{"seeded":true}}}'.ljust(MAX_SEED_STATE_BYTES),
            }
            for path, content in (assets | markers).items():
                path.write_bytes(content)
            max_bytes, max_files = sum(map(len, assets.values())), len(assets)
            with (
                SupportStore(root / "history.sqlite") as store,
                patch.object(dashboard_backup, "_MAX_BACKUP_ASSETS_TOTAL_BYTES", max_bytes),
                patch.object(dashboard_backup, "_MAX_BACKUP_ASSET_FILES", max_files),
            ):
                payload, *_ = dashboard_backup.build_history_backup_zip(
                    store, relay_store=None, operator="admin", now_epoch=0,
                    include_assets=True, asset_dirs=dirs,
                )
                extracted = {}
                empty_categories = set()
                dashboard_backup.extract_backup_upload(
                    "backup.zip", payload, base, extracted_assets=extracted, empty_categories=empty_categories,
                )
                self.assertEqual((sum(map(len, extracted.values())), len(extracted)), (max_bytes, max_files))
                self.assertEqual(empty_categories, {"templates"})
                categories, seed = dashboard_backup.validate_backup_assets(
                    extracted, target_dirs=dirs, empty_categories=empty_categories,
                )
                live = assets | markers | {
                    guide: b"# Before\n",
                    root_seed: assets[root_seed].replace(b'"backup"', b'"before"'),
                }
                for path in (guide, root_seed):
                    path.write_bytes(live[path])
                epoch = store.maintenance_epoch + 1
                stage, targets = stage_asset_restore(
                    store.db_path, epoch, categories, seed, dirs, max_bytes=max_bytes, max_files=max_files,
                )
                write_validated_backup_assets(categories, targets, target_dirs=dirs, runtime_root=root)
                self.assertEqual({path: path.read_bytes() for path in assets}, assets)
                self.assertEqual(set(json.loads(shared_seed.read_bytes())["seeded_categories"]), {"corpus", "eval"})
                rollback = mark_asset_restore_rollback(stage)
                restore_backup_asset_targets(rollback, dirs)
                finish_asset_restore(rollback)
                self.assertEqual({path: path.read_bytes() for path in live}, live)

                for path, oversized in (
                    (preset_seed, markers[preset_seed] + b" "),
                    (guide, live[guide] + b" "),
                    (root_seed, live[root_seed] + b" "),
                    (shared / "9. extra.md", b""),
                ):
                    with self.subTest(path=path.name):
                        path.write_bytes(oversized)
                        with self.assertRaisesRegex(ValueError, "backup_too_large"):
                            stage_asset_restore(
                                store.db_path, epoch, categories, seed, dirs, max_bytes=max_bytes, max_files=max_files,
                            )
                        unchanged = live | {path: oversized}
                        self.assertEqual({file: file.read_bytes() for file in unchanged}, unchanged)
                        if path in live:
                            path.write_bytes(live[path])
                        else:
                            path.unlink()

    def test_export_accepts_exact_limit_and_keeps_unlimited_internal_backup(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = SupportStore(root / "history.sqlite")
            try:
                pages = store._conn.execute("PRAGMA page_count").fetchone()[0]
                page_size = store._conn.execute("PRAGMA page_size").fetchone()[0]
                size = pages * page_size
                expected = store.history_table_counts()
                bounded = root / "bounded.sqlite"
                self.assertEqual(store.export_sqlite_backup(bounded, max_bytes=size), expected)
                with closing(sqlite3.connect(bounded)) as backup:
                    self.assertEqual(backup.execute("PRAGMA quick_check").fetchone()[0], "ok")
                rejected = root / "rejected.sqlite"
                with self.assertRaisesRegex(ValueError, "backup_too_large"):
                    store.export_sqlite_backup(rejected, max_bytes=size - 1)
                self.assertFalse(rejected.exists())
                unlimited = root / "internal.sqlite"
                self.assertEqual(store.export_sqlite_backup(unlimited), expected)
                self.assertEqual(unlimited.stat().st_size, size)
            finally:
                store.close()
