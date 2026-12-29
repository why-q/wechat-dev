"""Tests for runtime asset migration, seed-state tracking, and unified corpus/preset CRUD."""

from __future__ import annotations

from contextlib import closing
import multiprocessing
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import unittest
from unittest.mock import patch
from support_backend import assets_migration
from support_backend.assets_migration import (
    ASSET_CATEGORIES,
    SEED_STATE_FILENAME,
    _read_sqlite_builtin_overrides,
    is_category_seeded,
    mark_category_seeded,
    migrate_runtime_assets,
    read_seed_state,
    resolve_active_corpus_dirs,
    resolve_active_eval_cases_path,
    resolve_active_presets_dirs,
    resolve_runtime_root,
)
from support_backend.db import SupportStore
from support_backend.knowledge import KnowledgeError, list_tier2_source_files
from support_backend.presets import PresetCatalog, delete_dynamic_preset, split_frontmatter

if __package__:
    from tests._assets_migration_fixtures import (
        _AssetsMigrationTestsSupport,
        _migrate_with_seed_state_barrier,
    )
else:
    from _assets_migration_fixtures import (
        _AssetsMigrationTestsSupport,
        _migrate_with_seed_state_barrier,
    )

class AssetsMigrationTests(_AssetsMigrationTestsSupport):
    def test_seed_state_helpers_and_directory_resolvers(self) -> None:
        self.assertEqual(read_seed_state(self.runtime_root), {})
        self.assertFalse(is_category_seeded(None, "corpus"))
        self.assertFalse(is_category_seeded(self.runtime_root, "corpus"))

        # Corrupt seed state fails closed.
        self.runtime_root.mkdir(parents=True, exist_ok=True)
        (self.runtime_root / SEED_STATE_FILENAME).write_text("{broken json", encoding="utf-8")
        with self.assertRaises(ValueError):
            read_seed_state(self.runtime_root)
        with self.assertRaises(ValueError):
            is_category_seeded(self.runtime_root, "corpus")

        (self.runtime_root / SEED_STATE_FILENAME).unlink()

        # Runtime root resolver prioritizes db_path.parent then runtime subdirs.
        db_file = self.runtime_root / "support.db"
        self.assertEqual(
            resolve_runtime_root(
                dynamic_corpus_dir=self.root / "other" / "corpus",
                db_path=db_file,
            ),
            self.runtime_root,
        )
        self.assertEqual(
            resolve_runtime_root(dynamic_presets_dir=self.runtime_root / "presets"),
            self.runtime_root,
        )
        self.assertIsNone(resolve_runtime_root())

        # Unseeded -> backward compatible dual directories.
        dyn_corpus = self.runtime_root / "corpus"
        dyn_presets = self.runtime_root / "presets"
        self.assertEqual(
            resolve_active_corpus_dirs(self.static_corpus, dyn_corpus),
            (self.static_corpus, dyn_corpus),
        )
        self.assertEqual(
            resolve_active_presets_dirs(self.static_corpus, dyn_presets),
            (self.static_corpus, dyn_presets),
        )

        # Mark seeded -> switches to unified runtime directory only.
        state = mark_category_seeded(self.runtime_root, "corpus", details={"copied_count": 3})
        self.assertTrue(state["seeded_categories"]["corpus"]["seeded"])
        self.assertEqual(state["seeded_categories"]["corpus"]["copied_count"], 3)
        self.assertTrue(is_category_seeded(self.runtime_root, "corpus"))
        self.assertFalse(is_category_seeded(self.runtime_root, "presets"))
        self.assertEqual(
            resolve_active_corpus_dirs(self.static_corpus, dyn_corpus),
            (dyn_corpus, None),
        )

        mark_category_seeded(self.runtime_root, "presets", details={"copied_count": 1})
        self.assertTrue(is_category_seeded(self.runtime_root, "presets"))
        self.assertEqual(
            resolve_active_presets_dirs(self.static_corpus, dyn_presets),
            (None, dyn_presets),
        )

    def test_idempotent_corpus_and_presets_seed_with_cross_filename_preset_dedup(self) -> None:
        dyn_corpus = self.runtime_root / "corpus"
        dyn_presets = self.runtime_root / "presets"
        dyn_corpus.mkdir(parents=True)
        dyn_presets.mkdir(parents=True)

        # Pre-existing dynamic corpus file with same name as static must be preserved.
        (dyn_corpus / "0. 常见问题.md").write_text(
            "---\ntitle: \"常见问题\"\n---\n\n线上动态版常见问题内容。\n",
            encoding="utf-8",
        )
        (dyn_corpus / "0. 线上新增.md").write_text(
            "---\ntitle: \"线上新增\"\n---\n\n线上动态新增文档。\n",
            encoding="utf-8",
        )

        # Simulate live production case:
        # Dynamic `1. 图书借阅期限与续借规则.md` overrides static `1. 图书续借.md` via shared `id: preset_book_renewal`!
        (dyn_presets / "1. 图书借阅期限与续借规则.md").write_text(
            "---\n"
            "id: \"preset_book_renewal\"\n"
            "title: \"图书借阅期限与续借规则\"\n"
            "aliases:\n"
            "  - \"续借\"\n"
            "  - \"借阅期限\"\n"
            "applicability: \"线上动态续借规则\"\n"
            "---\n"
            "线上动态版续借与借阅期限说明。\n",
            encoding="utf-8",
        )
        (dyn_presets / "1. 开馆时间.md").write_text(
            "---\n"
            "id: \"preset_opening_hours\"\n"
            "title: \"开馆时间\"\n"
            "aliases:\n"
            "  - \"几点开门\"\n"
            "applicability: \"线上动态开馆\"\n"
            "---\n"
            "线上动态版开馆时间 7:30-22:30。\n",
            encoding="utf-8",
        )

        # Run migration without seed_assets_dir: corpus & presets seed, templates & filters MUST NOT be falsely marked seeded.
        summary = migrate_runtime_assets(
            runtime_root=self.runtime_root,
            static_corpus_dir=self.static_corpus,
            dynamic_corpus_dir=dyn_corpus,
            dynamic_presets_dir=dyn_presets,
        )

        corpus_res = summary["categories"]["corpus"]
        self.assertFalse(corpus_res["already_seeded"])
        self.assertTrue(corpus_res["seeded_now"])
        self.assertEqual(sorted(corpus_res["copied"]), ["0. 咨询台.md", "9. 本馆简介.md"])
        self.assertEqual(corpus_res["skipped_existing"], ["0. 常见问题.md"])
        self.assertEqual(corpus_res["final_count"], 4)
        self.assertEqual(corpus_res["errors"], [])
        self.assertIn("线上动态版常见问题内容", (dyn_corpus / "0. 常见问题.md").read_text(encoding="utf-8"))
        self.assertFalse((dyn_corpus / "1. 图书预约.md").exists())

        presets_res = summary["categories"]["presets"]
        self.assertFalse(presets_res["already_seeded"])
        self.assertTrue(presets_res["seeded_now"])
        self.assertEqual(presets_res["copied"], ["1. 图书预约.md"])
        self.assertEqual(sorted(presets_res["skipped_existing"]), ["1. 图书续借.md", "1. 开馆时间.md"])
        self.assertEqual(presets_res["final_count"], 3)
        self.assertEqual(presets_res["errors"], [])
        # Static `1. 图书续借.md` MUST NOT be copied alongside dynamic `1. 图书借阅期限与续借规则.md`!
        self.assertFalse((dyn_presets / "1. 图书续借.md").exists())
        self.assertTrue((dyn_presets / "1. 图书借阅期限与续借规则.md").is_file())
        self.assertTrue((dyn_presets / "1. 图书预约.md").is_file())

        # PresetCatalog.from_dir loads cleanly without duplicate-id ValueError!
        catalog = PresetCatalog.from_dir(dyn_presets)
        self.assertEqual(len(catalog.presets), 3)
        renewal = catalog.get_by_id("preset_book_renewal")
        self.assertIsNotNone(renewal)
        assert renewal is not None
        self.assertEqual(renewal.title, "图书借阅期限与续借规则")
        self.assertIn("线上动态版续借与借阅期限说明", renewal.body)
        self.assertTrue(renewal.is_dynamic)
        self.assertIsNotNone(catalog.get_by_id("preset_book_reservation"))

        # Missing seed_assets_dir -> templates & filters are NOT falsely marked seeded.
        self.assertFalse(summary["categories"]["templates"]["seeded_now"])
        self.assertFalse(summary["categories"]["filters"]["seeded_now"])
        self.assertFalse(is_category_seeded(self.runtime_root, "templates"))
        self.assertFalse(is_category_seeded(self.runtime_root, "filters"))

    def test_empty_dynamic_presets_keep_seed_answers_and_original_bytes(self) -> None:
        for same_filename in (False, True):
            with self.subTest(same_filename=same_filename):
                runtime = self.root / f"empty_preset_{same_filename}"
                presets = runtime / "presets"
                presets.mkdir(parents=True)
                name = "1. 图书续借.md" if same_filename else "1. 未完成的续借覆写.md"
                invalid_path = presets / name
                invalid_raw = b'\xef\xbb\xbf---\r\nid: "preset_book_renewal"\r\n---\r\n \t\r\n'
                invalid_path.write_bytes(invalid_raw)
                options = dict(
                    runtime_root=runtime,
                    static_corpus_dir=self.static_corpus,
                    dynamic_presets_dir=presets,
                    categories=("presets",),
                )

                dry_run = migrate_runtime_assets(**options, dry_run=True)["categories"]["presets"]
                self.assertEqual(len(dry_run["copied"]), 3)
                self.assertEqual(dry_run["errors"], [])
                self.assertEqual(invalid_path.read_bytes(), invalid_raw)
                self.assertEqual(list(presets.iterdir()), [invalid_path])
                self.assertFalse(is_category_seeded(runtime, "presets"))

                result = migrate_runtime_assets(**options)["categories"]["presets"]
                self.assertEqual(len(result["copied"]), 3)
                self.assertEqual(result["errors"], [])
                self.assertTrue(result["seeded_now"])
                self.assertEqual(invalid_path.read_bytes(), invalid_raw)
                static, dynamic = resolve_active_presets_dirs(self.static_corpus, presets)
                self.assertIsNone(static)
                catalog = PresetCatalog.from_corpus_dirs(static, dynamic)
                self.assertEqual(len(catalog.presets), 3)
                renewal = catalog.match_exact("续借")
                self.assertIsNotNone(renewal)
                self.assertEqual(renewal.preset_id, "preset_book_renewal")
                self.assertEqual(renewal.body, "静态版续借说明：续期 15 天。")
                self.assertEqual(
                    renewal.source_path.read_bytes(),
                    (self.static_corpus / "1. 图书续借.md").read_bytes(),
                )
                before = {path.name: path.read_bytes() for path in presets.iterdir()}
                second = migrate_runtime_assets(**options)["categories"]["presets"]
                self.assertTrue(second["already_seeded"])
                self.assertEqual(second["copied"], [])
                self.assertEqual(before, {path.name: path.read_bytes() for path in presets.iterdir()})

    def test_empty_override_keeps_legacy_seed_identity_after_migration_retry(self) -> None:
        name = "1. 旧版预设.md"
        (self.static_corpus / name).write_text(
            "---\naliases:\n  - 旧版预设\n---\n旧版预设正文。\n", encoding="utf-8"
        )
        expected = PresetCatalog.from_dir(self.static_corpus).match_exact("旧版预设")
        presets = self.runtime_root / "presets"
        presets.mkdir(parents=True)
        invalid_path = presets / name
        invalid_raw = b" \t\r\n"
        invalid_path.write_bytes(invalid_raw)
        options = dict(
            runtime_root=self.runtime_root,
            static_corpus_dir=self.static_corpus,
            dynamic_presets_dir=presets,
            categories=("presets",),
        )

        first = migrate_runtime_assets(**options)["categories"]["presets"]
        self.assertTrue(first["seeded_now"])
        (self.runtime_root / SEED_STATE_FILENAME).unlink()
        retry = migrate_runtime_assets(**options)["categories"]["presets"]
        self.assertTrue(retry["seeded_now"])
        self.assertEqual(retry["copied"], [])
        actual = PresetCatalog.from_dir(presets).match_exact("旧版预设")
        self.assertIsNotNone(actual)
        self.assertEqual(actual.preset_id, expected.preset_id)
        self.assertEqual(actual.title, expected.title)
        self.assertEqual(actual.body, expected.body)
        self.assertEqual(invalid_path.read_bytes(), invalid_raw)

    def test_seed_migration_preserves_concurrently_created_assets(self) -> None:
        self._create_seed_templates_and_filters()
        filenames = {
            "corpus": "0. 咨询台.md",
            "presets": "1. 图书预约.md",
            "templates": "greeting.md",
            "filters": "02-emergency.md",
            "prompts": "clarify_question.md",
            "policies": "site_branding.md",
            "eval": "cases.jsonl",
        }
        targets = {self.runtime_root / category / name for category, name in filenames.items()}
        admin_content = "管理员内容\n"

        def race_at_commit(publish):
            def publish_with_race(src, dst, *args, **kwargs):
                if Path(dst) in targets:
                    subprocess.run(
                        [sys.executable, "-c", "import sys\n"
                         "with open(sys.argv[1], 'x', encoding='utf-8') as file:\n"
                         "    file.write(sys.argv[2])",
                         str(dst), admin_content],
                        check=True,
                        timeout=5,
                    )
                return publish(src, dst, *args, **kwargs)

            return publish_with_race

        db_path = self.root / "overrides.db"
        with closing(sqlite3.connect(db_path)) as conn:
            conn.execute("CREATE TABLE builtin_template_overrides (template_id TEXT, body TEXT)")
            conn.execute("INSERT INTO builtin_template_overrides VALUES ('greeting', '旧问候文案')")
            conn.commit()

        with (
            patch.object(os, "replace", race_at_commit(os.replace)),
            patch.object(os, "link", race_at_commit(os.link)),
        ):
            results = migrate_runtime_assets(
                runtime_root=self.runtime_root,
                static_corpus_dir=self.static_corpus,
                seed_assets_dir=self.seed_assets,
                db_path=db_path,
            )["categories"]

        for category, name in filenames.items():
            with self.subTest(category=category):
                self.assertEqual(
                    (self.runtime_root / category / name).read_text(encoding="utf-8"),
                    admin_content,
                )
                result = results[category]
                self.assertEqual(result["skipped_existing"], [name])
                self.assertNotIn(name, result["copied"])
                self.assertEqual(result["inherited_overrides"], [])
                self.assertEqual(result["errors"], [])
                self.assertTrue(is_category_seeded(self.runtime_root, category))
        fallback = self.runtime_root / "templates" / "fallback.md"
        self.assertEqual(results["templates"]["copied"], [fallback.name])
        self.assertEqual(fallback.read_bytes(), (self.seed_assets / "templates" / fallback.name).read_bytes())

    def test_overlapping_seed_migrations_share_committed_seed_state(self) -> None:
        options = {
            "runtime_root": self.runtime_root,
            "static_corpus_dir": self.static_corpus,
            "categories": ("corpus",),
        }
        ctx = multiprocessing.get_context("spawn")
        ready, resume = ctx.Event(), ctx.Event()
        receive, send = ctx.Pipe(duplex=False)
        process = ctx.Process(target=_migrate_with_seed_state_barrier, args=(options, ready, resume, send))
        atomic_write_text = assets_migration.atomic_write_text

        def publish(path, content, **kwargs):
            if path.name == SEED_STATE_FILENAME:
                process.start()
                send.close()
                self.assertTrue(ready.wait(10), "second migration never reached the seed state")
                resume.set()
            return atomic_write_text(path, content, **kwargs)

        with receive, send:
            try:
                with patch.object(assets_migration, "atomic_write_text", publish):
                    first = migrate_runtime_assets(**options)["categories"]["corpus"]
                self.assertTrue(first["seeded_now"])
                self.assertTrue(receive.poll(10), "second migration did not finish")
                second = receive.recv()
                self.assertTrue(second["already_seeded"])
                self.assertEqual(second["copied"], [])
            finally:
                if process.pid is not None:
                    resume.set()
                    process.join(1)
                    if process.is_alive():
                        process.kill()
                        process.join(1)
                process.close()

    def test_deleted_files_never_resurrect_after_seed(self) -> None:
        self._create_seed_templates_and_filters()
        first = migrate_runtime_assets(
            runtime_root=self.runtime_root,
            static_corpus_dir=self.static_corpus,
            seed_assets_dir=self.seed_assets,
        )
        for cat in ASSET_CATEGORIES:
            self.assertTrue(first["categories"][cat]["seeded_now"])
            self.assertTrue(is_category_seeded(self.runtime_root, cat))

        # Delete one seeded file from each category.
        (self.runtime_root / "corpus" / "0. 咨询台.md").unlink()
        (self.runtime_root / "presets" / "1. 图书预约.md").unlink()
        (self.runtime_root / "templates" / "fallback.md").unlink()
        (self.runtime_root / "filters" / "02-emergency.md").unlink()
        (self.runtime_root / "prompts" / "clarify_question.md").unlink()
        (self.runtime_root / "policies" / "site_branding.md").unlink()
        (self.runtime_root / "eval" / "cases.jsonl").unlink()

        # Re-running migration MUST skip all already-seeded categories and never resurrect deleted files!
        second = migrate_runtime_assets(
            runtime_root=self.runtime_root,
            static_corpus_dir=self.static_corpus,
            seed_assets_dir=self.seed_assets,
        )
        for cat in ASSET_CATEGORIES:
            res = second["categories"][cat]
            self.assertTrue(res["already_seeded"])
            self.assertFalse(res["seeded_now"])
            self.assertEqual(res["copied"], [])

        self.assertFalse((self.runtime_root / "corpus" / "0. 咨询台.md").exists())
        self.assertFalse((self.runtime_root / "presets" / "1. 图书预约.md").exists())
        self.assertFalse((self.runtime_root / "templates" / "fallback.md").exists())
        self.assertFalse((self.runtime_root / "filters" / "02-emergency.md").exists())
        self.assertFalse((self.runtime_root / "prompts" / "clarify_question.md").exists())
        self.assertFalse((self.runtime_root / "policies" / "site_branding.md").exists())
        self.assertFalse((self.runtime_root / "eval" / "cases.jsonl").exists())

    def test_corrupt_seed_state_does_not_resurrect_deleted_files(self) -> None:
        options = {
            "runtime_root": self.runtime_root,
            "static_corpus_dir": self.static_corpus,
            "categories": ("corpus",),
        }
        first = migrate_runtime_assets(**options)["categories"]["corpus"]
        self.assertTrue(first["seeded_now"])

        deleted_seed = self.runtime_root / "corpus" / "0. 咨询台.md"
        deleted_seed.unlink()
        (self.runtime_root / SEED_STATE_FILENAME).write_text("{broken json", encoding="utf-8")

        with self.assertRaises(ValueError):
            migrate_runtime_assets(**options)
        self.assertFalse(deleted_seed.exists())

    def test_templates_seed_inherits_sqlite_overrides_preserving_frontmatter(self) -> None:
        self._create_seed_templates_and_filters()

        # Missing DB / table -> safe empty dict.
        self.assertEqual(_read_sqlite_builtin_overrides(self.root / "nonexistent.db"), {})
        plain_db = self.root / "no_table.db"
        sqlite3.connect(plain_db).close()
        self.assertEqual(_read_sqlite_builtin_overrides(plain_db), {})

        # Create real SupportStore DB with builtin_template_overrides.
        db_path = self.runtime_root / "support.db"
        self.runtime_root.mkdir(parents=True, exist_ok=True)
        store = SupportStore(db_path)
        try:
            with closing(sqlite3.connect(db_path)) as conn:
                conn.execute(
                    "INSERT INTO builtin_template_overrides "
                    "(template_id, body, updated_at_epoch, updated_at_utc, updated_by) "
                    "VALUES (?, ?, ?, ?, ?)",
                    ("greeting", "您好！这是线上 SQLite 定制问候语。", 1700000000.0, "2026-12-08T00:00:00Z", "admin"),
                )
                conn.execute(
                    "INSERT INTO builtin_template_overrides "
                    "(template_id, body, updated_at_epoch, updated_at_utc, updated_by) "
                    "VALUES (?, ?, ?, ?, ?)",
                    ("fallback", "   ", 1700000000.0, "2026-12-08T00:00:00Z", "admin"),
                )
                conn.commit()
        finally:
            store.close()

        overrides = _read_sqlite_builtin_overrides(db_path)
        self.assertEqual(overrides, {"greeting": "您好！这是线上 SQLite 定制问候语。"})

        summary = migrate_runtime_assets(
            runtime_root=self.runtime_root,
            seed_assets_dir=self.seed_assets,
            db_path=db_path,
            categories=("templates",),
        )
        t_res = summary["categories"]["templates"]
        self.assertTrue(t_res["seeded_now"])
        self.assertEqual(t_res["inherited_overrides"], ["greeting"])
        self.assertEqual(sorted(t_res["copied"]), ["fallback.md", "greeting.md"])

        greeting_raw = (self.runtime_root / "templates" / "greeting.md").read_text(encoding="utf-8")
        # Frontmatter bytes (including comment and fields) preserved verbatim!
        self.assertIn("# preserve comment", greeting_raw)
        meta, body = split_frontmatter(greeting_raw)
        self.assertEqual(meta["id"], "greeting")
        self.assertEqual(meta["title"], "问候回复")
        self.assertTrue(meta["system_required"])
        self.assertEqual(body, "您好！这是线上 SQLite 定制问候语。")

        # Whitespace-only SQLite override was ignored -> default seed body retained.
        _, fallback_body = split_frontmatter(
            (self.runtime_root / "templates" / "fallback.md").read_text(encoding="utf-8")
        )
        self.assertEqual(fallback_body, "默认兜底文案。")

        # Pre-existing template file on disk MUST NOT be overwritten even if SQLite has an override.
        second_runtime = self.root / "runtime_preexisting_tpl"
        tpl_dir = second_runtime / "templates"
        tpl_dir.mkdir(parents=True)
        (tpl_dir / "greeting.md").write_text(
            "---\nid: \"greeting\"\ntitle: \"手工定制\"\n---\n磁盘已有定制问候。\n",
            encoding="utf-8",
        )
        res2 = migrate_runtime_assets(
            runtime_root=second_runtime,
            seed_assets_dir=self.seed_assets,
            db_path=db_path,
            categories=("templates",),
        )["categories"]["templates"]
        self.assertEqual(res2["skipped_existing"], ["greeting.md"])
        self.assertEqual(res2["copied"], ["fallback.md"])
        self.assertEqual(res2["inherited_overrides"], [])
        self.assertIn("磁盘已有定制问候", (tpl_dir / "greeting.md").read_text(encoding="utf-8"))

    def test_custom_directories_keep_deleted_assets_out_of_static_fallback(self) -> None:
        self._create_seed_templates_and_filters()
        external = self.root / "external"
        corpus, presets, bank = external / "docs", external / "cards", external / "questions"
        options = dict(runtime_root=self.runtime_root, static_corpus_dir=self.static_corpus,
                       seed_assets_dir=self.seed_assets, dynamic_corpus_dir=corpus,
                       dynamic_presets_dir=presets, eval_dir=bank, categories=("corpus", "presets", "eval"))
        migrate_runtime_assets(**options)
        for path in (corpus / "0. 咨询台.md", presets / "1. 图书预约.md", bank / "cases.jsonl"):
            path.unlink()
        # An older installation has only the central marker when it restarts.
        for directory in (corpus, presets, bank):
            (directory / SEED_STATE_FILENAME).unlink(missing_ok=True)
        migrate_runtime_assets(**options)
        self.assertEqual(resolve_active_corpus_dirs(self.static_corpus, corpus), (corpus, None))
        static, dynamic = resolve_active_presets_dirs(self.static_corpus, presets)
        catalog = PresetCatalog.from_corpus_dirs(static, dynamic)
        self.assertIsNone(catalog.match_exact("预约"))
        self.assertIsNotNone(catalog.match_exact("续借"))
        cases = resolve_active_eval_cases_path(self.seed_assets / "eval" / "cases.jsonl", bank)
        self.assertFalse(cases.exists())

    def test_dry_run_writes_nothing_and_does_not_create_seed_state(self) -> None:
        self._create_seed_templates_and_filters()
        fresh_runtime = self.root / "dry_runtime"
        self.assertFalse(fresh_runtime.exists())

        summary = migrate_runtime_assets(
            runtime_root=fresh_runtime,
            static_corpus_dir=self.static_corpus,
            seed_assets_dir=self.seed_assets,
            dry_run=True,
        )
        self.assertTrue(summary["dry_run"])
        self.assertFalse(fresh_runtime.exists())
        self.assertFalse((fresh_runtime / SEED_STATE_FILENAME).exists())
        self.assertFalse(is_category_seeded(fresh_runtime, "corpus"))

        self.assertEqual(summary["categories"]["corpus"]["final_count"], 3)
        self.assertEqual(len(summary["categories"]["corpus"]["copied"]), 3)
        self.assertFalse(summary["categories"]["corpus"]["seeded_now"])
        self.assertEqual(summary["categories"]["presets"]["final_count"], 3)
        self.assertEqual(summary["categories"]["templates"]["final_count"], 2)
        self.assertEqual(summary["categories"]["filters"]["final_count"], 2)

    def test_delete_dynamic_preset_and_catalog_helpers(self) -> None:
        presets_dir = self.runtime_root / "presets"
        presets_dir.mkdir(parents=True)
        (presets_dir / "1. 图书续借.md").write_text(
            "---\nid: \"preset_book_renewal\"\ntitle: \"图书续借\"\naliases:\n  - \"续借\"\n---\n正文1\n",
            encoding="utf-8",
        )
        (presets_dir / "1. 图书续借-旧版.md").write_text(
            "---\nid: \"preset_book_renewal\"\ntitle: \"旧版\"\naliases:\n  - \"旧续借\"\n---\n正文旧\n",
            encoding="utf-8",
        )
        (presets_dir / "1. 开馆时间.md").write_text(
            "---\nid: \"preset_opening_hours\"\ntitle: \"开馆时间\"\naliases:\n  - \"几点开门\"\n---\n正文2\n",
            encoding="utf-8",
        )
        # Symlink pointing outside presets_dir must NEVER be deleted or followed.
        outside_file = self.root / "outside_secret.md"
        outside_file.write_text(
            "---\nid: \"preset_evil\"\ntitle: \"Evil\"\naliases: []\n---\nsecret\n",
            encoding="utf-8",
        )
        symlink_path = presets_dir / "1. evil.md"
        symlink_path.symlink_to(outside_file)

        self.assertEqual(delete_dynamic_preset(presets_dir, "preset_evil"), [])
        self.assertTrue(outside_file.is_file())
        self.assertTrue(symlink_path.is_symlink())

        deleted = delete_dynamic_preset(presets_dir, "preset_book_renewal")
        self.assertEqual(len(deleted), 2)
        self.assertFalse((presets_dir / "1. 图书续借.md").exists())
        self.assertFalse((presets_dir / "1. 图书续借-旧版.md").exists())
        self.assertTrue((presets_dir / "1. 开馆时间.md").is_file())

        # Remove symlink before loading catalog.
        symlink_path.unlink()
        cat_from_dir = PresetCatalog.from_dir(presets_dir)
        self.assertEqual([p.preset_id for p in cat_from_dir.presets], ["preset_opening_hours"])
        self.assertTrue(cat_from_dir.presets[0].is_dynamic)

        # Backward compatibility: from_corpus_dirs with static_dir=None or same dir.
        cat_none_static = PresetCatalog.from_corpus_dirs(None, presets_dir)
        self.assertEqual([p.preset_id for p in cat_none_static.presets], ["preset_opening_hours"])
        cat_same = PresetCatalog.from_corpus_dirs(presets_dir, presets_dir)
        self.assertEqual([p.preset_id for p in cat_same.presets], ["preset_opening_hours"])
        self.assertTrue(cat_same.presets[0].is_dynamic)

    def test_list_tier2_source_files_unified_and_deduplicated(self) -> None:
        unified = self.runtime_root / "corpus"
        unified.mkdir(parents=True)
        (unified / "0. A.md").write_text("A", encoding="utf-8")
        (unified / "0. B.txt").write_text("B", encoding="utf-8")
        (unified / "1. 卡片.md").write_text("preset", encoding="utf-8")
        (unified / "9. 背景.md").write_text("bg", encoding="utf-8")

        files_none = list_tier2_source_files(unified, None)
        files_same = list_tier2_source_files(unified, unified)
        self.assertEqual([p.name for p in files_none], ["0. A.md", "0. B.txt"])
        self.assertEqual([p.name for p in files_same], ["0. A.md", "0. B.txt"])

        with self.assertRaises(KnowledgeError) as ctx:
            list_tier2_source_files(self.root / "missing_dir", None)
        self.assertEqual(ctx.exception.code, "corpus_missing")

if __name__ == "__main__":
    from test_assets_migration_index_and_export import AssetsMigrationTestsIndexAndExport as _AssetsMigrationTestsIndexAndExport
    unittest.main()
