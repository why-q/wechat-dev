"""Tests for runtime asset migration, seed-state tracking, and unified corpus/preset CRUD."""

from __future__ import annotations

from contextlib import closing, redirect_stderr, redirect_stdout
import fcntl
from io import StringIO
import json
import multiprocessing
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from support_backend import assets_migration, knowledge
from support_backend.assets_migration import (
    ASSET_CATEGORIES,
    SEED_STATE_FILENAME,
    _read_sqlite_builtin_overrides,
    export_runtime_assets,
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
from support_backend.rag_pipeline import RagPromotionManager


def _migrate_with_seed_state_barrier(options, ready, resume, result) -> None:
    read_seed_state = assets_migration.read_seed_state
    flock = fcntl.flock

    def pause_once() -> None:
        if ready.is_set():
            return
        ready.set()
        if not resume.wait(10):
            raise TimeoutError("first migration did not resume")

    def read_state(runtime_root):
        state = read_seed_state(runtime_root)
        pause_once()
        return state

    def acquire_lock(fd, operation):
        pause_once()
        return flock(fd, operation)

    # Pause before taking the lock or after reading the old state if there is no lock.
    with (
        result,
        patch.object(assets_migration, "read_seed_state", read_state),
        patch.object(fcntl, "flock", acquire_lock),
    ):
        result.send(migrate_runtime_assets(**options)["categories"]["corpus"])


class AssetsMigrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmpdir.name)
        self.static_corpus = self.root / "static_corpus"
        self.seed_assets = self.root / "seed_assets"
        self.runtime_root = self.root / "runtime"
        self.static_corpus.mkdir(parents=True)

        # Static corpus: 0.*, 9.*, and 1.* files
        (self.static_corpus / "0. 常见问题.md").write_text(
            "---\ntitle: \"常见问题\"\nsource: \"https://www.lib.stu.edu.cn/faq\"\n---\n\n本科生最多可借 20 册。\n",
            encoding="utf-8",
        )
        (self.static_corpus / "0. 咨询台.md").write_text(
            "---\ntitle: \"咨询台\"\nsource: \"https://www.lib.stu.edu.cn/ref\"\n---\n\n咨询台电话 0754-86503247。\n",
            encoding="utf-8",
        )
        (self.static_corpus / "9. 本馆简介.md").write_text(
            "---\ntitle: \"本馆简介\"\n---\n\n汕头大学图书馆始建于 1983 年。\n",
            encoding="utf-8",
        )
        (self.static_corpus / "1. 图书续借.md").write_text(
            "---\n"
            "id: \"preset_book_renewal\"\n"
            "title: \"图书续借\"\n"
            "aliases:\n"
            "  - \"续借\"\n"
            "  - \"图书续借\"\n"
            "applicability: \"静态续借规则\"\n"
            "---\n"
            "静态版续借说明：续期 15 天。\n",
            encoding="utf-8",
        )
        (self.static_corpus / "1. 图书预约.md").write_text(
            "---\n"
            "id: \"preset_book_reservation\"\n"
            "title: \"图书预约\"\n"
            "aliases:\n"
            "  - \"预约\"\n"
            "applicability: \"常规预约\"\n"
            "---\n"
            "静态版预约说明。\n",
            encoding="utf-8",
        )
        (self.static_corpus / "1. 开馆时间.md").write_text(
            "---\n"
            "id: \"preset_opening_hours\"\n"
            "title: \"开馆时间\"\n"
            "aliases:\n"
            "  - \"几点开门\"\n"
            "applicability: \"常规开馆\"\n"
            "---\n"
            "静态版开馆时间 8:00-22:30。\n",
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def _create_seed_templates_and_filters(self) -> None:
        t_dir = self.seed_assets / "templates"
        f_dir = self.seed_assets / "filters"
        t_dir.mkdir(parents=True, exist_ok=True)
        f_dir.mkdir(parents=True, exist_ok=True)

        (t_dir / "greeting.md").write_text(
            "---\n"
            "# preserve comment\n"
            "id: \"greeting\"\n"
            "title: \"问候回复\"\n"
            "system_required: true\n"
            "---\n"
            "\n"
            "默认问候文案。\n",
            encoding="utf-8",
        )
        (t_dir / "fallback.md").write_text(
            "---\n"
            "id: \"fallback\"\n"
            "title: \"转人工兜底\"\n"
            "system_required: true\n"
            "---\n"
            "默认兜底文案。\n",
            encoding="utf-8",
        )
        (f_dir / "01-greetings.md").write_text(
            "---\n"
            "id: \"greetings\"\n"
            "enabled: true\n"
            "---\n"
            "- 你好\n- 您好\n",
            encoding="utf-8",
        )
        (f_dir / "02-emergency.md").write_text(
            "---\n"
            "id: \"emergency\"\n"
            "enabled: true\n"
            "---\n"
            "救命\n",
            encoding="utf-8",
        )
        p_dir = self.seed_assets / "prompts"
        pol_dir = self.seed_assets / "policies"
        e_dir = self.seed_assets / "eval"
        p_dir.mkdir(parents=True, exist_ok=True)
        pol_dir.mkdir(parents=True, exist_ok=True)
        e_dir.mkdir(parents=True, exist_ok=True)
        (p_dir / "clarify_question.md").write_text(
            "---\n"
            "id: \"clarify_question\"\n"
            "title: \"澄清提问\"\n"
            "slot: \"clarify_question\"\n"
            "required: true\n"
            "enabled: true\n"
            "---\n"
            "请简短追问读者细节。\n",
            encoding="utf-8",
        )
        (pol_dir / "site_branding.md").write_text(
            "---\n"
            "id: \"site_branding\"\n"
            "title: \"站点品牌\"\n"
            "slot: \"site_branding\"\n"
            "required: true\n"
            "enabled: true\n"
            "site_name: \"图书馆智能客服\"\n"
            "---\n"
            "站点品牌配置。\n",
            encoding="utf-8",
        )
        (e_dir / "cases.jsonl").write_text(
            json.dumps(
                {
                    "case_id": "seed_eval_001",
                    "split": "dev",
                    "category": "filter_guard",
                    "intent_group": "seed_emergency",
                    "question": "被困图书馆了",
                    "expected_action": "emergency",
                },
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )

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

    def test_build_index_cli_respects_corpus_seed_state(self) -> None:
        from llama_index.core.embeddings import MockEmbedding
        from nltk import data as nltk_data

        dynamic = self.runtime_root / "corpus"
        dynamic.mkdir(parents=True)
        added = "0. 新增指南.md"
        deleted = "0. 常见问题.md"
        other_seed = "0. 咨询台.md"
        (dynamic / added).write_text("# 新增指南\n\n开放时间以现场公告为准。\n", encoding="utf-8")
        index_dir = self.root / "index"
        env_file = self.root / "relay.env"
        env_file.write_text(
            f"SUPPORT_CORPUS_DIR={self.static_corpus}\nSUPPORT_DYNAMIC_CORPUS_DIR={dynamic}\n",
            encoding="utf-8",
        )
        command = ["build-index", "--index-dir", str(index_dir)]

        def indexed_files(*options: str) -> set[str]:
            self.assertEqual(knowledge.main([*command, *options]), 0)
            store = json.loads((index_dir / "docstore.json").read_text(encoding="utf-8"))
            return {node["__data__"]["metadata"]["file_name"] for node in store["docstore/data"].values()}

        with (
            patch.dict(os.environ, {"RAG_NLTK_DATA_DIR": str(self.root / "nltk_data")}, clear=True),
            patch.object(nltk_data, "path", nltk_data.path.copy()),
            patch.object(knowledge, "_configure_nltk_if_present"),
            patch.object(knowledge, "_resolve_knowledge_config", return_value=knowledge.KnowledgeApiConfig("", "", "")),
            patch.object(knowledge, "_build_embed_model", return_value=MockEmbedding(embed_dim=3)),
            redirect_stdout(StringIO()),
        ):
            self.assertEqual(indexed_files("--corpus", str(self.static_corpus)), {deleted, other_seed})
            self.assertEqual(
                indexed_files("--corpus", str(self.static_corpus), "--env-file", str(env_file)),
                {added, deleted, other_seed},
            )

            migrate_runtime_assets(
                runtime_root=self.runtime_root,
                static_corpus_dir=self.static_corpus,
                dynamic_corpus_dir=dynamic,
                categories=("corpus",),
            )
            (dynamic / deleted).unlink()
            self.assertEqual(indexed_files("--env-file", str(env_file)), {added, other_seed})
            env_file.write_text(
                f"SUPPORT_CORPUS_DIR={self.static_corpus}\nSUPPORT_DB_PATH={self.runtime_root / 'support.db'}\n",
                encoding="utf-8",
            )
            self.assertEqual(indexed_files("--env-file", str(env_file)), {added, other_seed})

            (dynamic / other_seed).unlink()
            (dynamic / added).unlink()
            self.assertEqual(indexed_files("--env-file", str(env_file)), set())
            self.assertEqual(
                indexed_files("--corpus", str(self.static_corpus), "--dynamic-corpus", str(dynamic)), set()
            )

    def test_write_create_corpus_document_and_seeded_rebuild_behavior(self) -> None:
        dyn_corpus = self.runtime_root / "corpus"
        runtime_index = self.runtime_root / "index_v2"
        staged_dir = self.runtime_root / "articles"
        staged_dir.mkdir(parents=True)

        build_calls: list[tuple[Path, Path | None, list[str]]] = []

        def fake_build_index(
            *,
            corpus_dir: Path,
            index_dir: Path,
            dynamic_corpus_dir: Path | None = None,
        ) -> tuple[int, int]:
            files = list_tier2_source_files(corpus_dir, dynamic_corpus_dir=dynamic_corpus_dir)
            names = [p.name for p in files]
            build_calls.append((Path(corpus_dir), Path(dynamic_corpus_dir) if dynamic_corpus_dir else None, names))
            index_dir.mkdir(parents=True, exist_ok=True)
            (index_dir / "docstore.json").write_text(json.dumps({"files": names}), encoding="utf-8")
            return len(files), len(files)

        mgr = RagPromotionManager(
            corpus_dir=self.static_corpus,
            dynamic_corpus_dir=dyn_corpus,
            runtime_index_dir=runtime_index,
            staged_dir=staged_dir,
            build_index_fn=fake_build_index,
            reload_index_fn=lambda _p: True,
        )

        # Before seeding: rebuild merges static + dynamic.
        status_pre = mgr.trigger_index_rebuild(reason="pre_seed", synchronous=True)
        self.assertEqual(status_pre.state, "succeeded")
        self.assertEqual(build_calls[-1][0], self.static_corpus)
        self.assertEqual(build_calls[-1][1], dyn_corpus)
        self.assertEqual(build_calls[-1][2], ["0. 咨询台.md", "0. 常见问题.md"])

        # Seed corpus into runtime_root/corpus.
        migrate_runtime_assets(
            runtime_root=self.runtime_root,
            static_corpus_dir=self.static_corpus,
            dynamic_corpus_dir=dyn_corpus,
            categories=("corpus",),
        )

        # Delete migrated former-static `0. 咨询台.md` -> rebuild MUST drop it from index!
        deleted, rebuilt = mgr.delete_dynamic_corpus_file(
            "0. 咨询台.md",
            actor="admin",
            synchronous_rebuild=True,
        )
        self.assertTrue(deleted)
        self.assertTrue(rebuilt)
        self.assertEqual(build_calls[-1][0], dyn_corpus)
        self.assertIsNone(build_calls[-1][1])
        self.assertEqual(build_calls[-1][2], ["0. 常见问题.md"])
        # Static file untouched on disk, yet no longer indexed!
        self.assertTrue((self.static_corpus / "0. 咨询台.md").is_file())

        # write_corpus_document on 0.*.md updates file, logs audit, triggers rebuild.
        written_path, wrote_rebuilt = mgr.write_corpus_document(
            "0. 常见问题.md",
            "---\ntitle: \"常见问题\"\n---\n\n更新后的借阅上限为 30 册。\n",
            actor="admin",
            synchronous_rebuild=True,
        )
        self.assertEqual(written_path, (dyn_corpus / "0. 常见问题.md").resolve())
        self.assertTrue(wrote_rebuilt)
        self.assertEqual(stat.S_IMODE(written_path.stat().st_mode), 0o600)
        self.assertIn("30 册", written_path.read_text(encoding="utf-8"))

        # write_corpus_document on 9.*.md writes cleanly without triggering rebuild.
        builds_before_bg = len(build_calls)
        bg_path, bg_rebuilt = mgr.write_corpus_document(
            "9. 本馆简介.md",
            "---\ntitle: \"本馆简介\"\n---\n\n更新后的简介。\n",
            actor="admin",
            synchronous_rebuild=True,
        )
        self.assertFalse(bg_rebuilt)
        self.assertEqual(len(build_calls), builds_before_bg)
        self.assertIn("更新后的简介", bg_path.read_text(encoding="utf-8"))

        # Validation rejects unsafe/bad filenames, symlinks, and bad markdown.
        for bad_name in ("../0. evil.md", "sub/0. evil.md", "1. 卡片.md", "0.md", "0. .md", ".0. hidden.md"):
            with self.assertRaises(ValueError):
                mgr.write_corpus_document(bad_name, "有效正文", actor="admin")
        with self.assertRaises(ValueError):
            mgr.write_corpus_document("0. 空正文.md", "---\ntitle: \"空\"\n---\n", actor="admin")
        with self.assertRaises(ValueError):
            mgr.write_corpus_document("0. 坏YAML.md", "---\ntitle: [unclosed\n---\n\n正文\n", actor="admin")

        outside_target = self.root / "outside_corpus.md"
        outside_target.write_text("original", encoding="utf-8")
        sym_doc = dyn_corpus / "0. 符号链接.md"
        sym_doc.symlink_to(outside_target)
        try:
            with self.assertRaises(ValueError):
                mgr.write_corpus_document("0. 符号链接.md", "覆盖尝试", actor="admin")
            self.assertEqual(outside_target.read_text(encoding="utf-8"), "original")
        finally:
            sym_doc.unlink()

        # create_corpus_document creates new 0.*.md (triggers rebuild) and refuses overwrite!
        created_t2, created_rebuilt = mgr.create_corpus_document(
            prefix="0.",
            title="暑期开馆安排",
            raw_markdown="---\ntitle: \"暑期开馆安排\"\n---\n\n暑期每日 9:00-17:00 开放。\n",
            actor="admin",
            synchronous_rebuild=True,
        )
        self.assertTrue(created_t2.is_file())
        self.assertEqual(created_t2.name, "0. 暑期开馆安排.md")
        self.assertTrue(created_rebuilt)
        self.assertIn("0. 暑期开馆安排.md", build_calls[-1][2])

        with self.assertRaises(FileExistsError):
            mgr.create_corpus_document(
                prefix="0.",
                title="暑期开馆安排",
                raw_markdown="---\ntitle: \"暑期开馆安排\"\n---\n\n重复内容。\n",
                actor="admin",
            )

        # create_corpus_document with explicit filename for 9.*.md -> no rebuild.
        builds_before_9 = len(build_calls)
        created_bg, bg_created_rebuilt = mgr.create_corpus_document(
            prefix="9",
            title="馆舍分布",
            filename="9. 馆舍楼层分布.md",
            raw_markdown="---\ntitle: \"馆舍分布\"\n---\n\n一楼大厅，二楼阅览室。\n",
            actor="admin",
            synchronous_rebuild=True,
        )
        self.assertEqual(created_bg.name, "9. 馆舍楼层分布.md")
        self.assertFalse(bg_created_rebuilt)
        self.assertEqual(len(build_calls), builds_before_9)

        # Prefix / filename mismatch rejected.
        with self.assertRaises(ValueError):
            mgr.create_corpus_document(
                prefix="0.",
                title="错配",
                filename="9. 错配.md",
                raw_markdown="正文内容",
                actor="admin",
            )

        # Verify promotion-log.jsonl recorded write & create events.
        audit_lines = [
            json.loads(line)
            for line in (dyn_corpus / "promotion-log.jsonl").read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        actions = [item["action"] for item in audit_lines]
        self.assertIn("delete_dynamic_corpus", actions)
        self.assertIn("write_corpus_doc", actions)
        self.assertIn("create_corpus_doc", actions)

    def test_export_runtime_assets_clean_layout_and_modes(self) -> None:
        self._create_seed_templates_and_filters()
        migrate_runtime_assets(
            runtime_root=self.runtime_root,
            static_corpus_dir=self.static_corpus,
            seed_assets_dir=self.seed_assets,
        )
        # Add non-asset runtime files that must NOT be exported.
        (self.runtime_root / "corpus" / "promotion-log.jsonl").write_text("{}\n", encoding="utf-8")
        (self.runtime_root / "corpus" / "README.txt").write_text("ignore", encoding="utf-8")

        export_dir = self.root / "exported_assets"
        exported = export_runtime_assets(
            runtime_root=self.runtime_root,
            target_dir=export_dir,
        )
        self.assertEqual(sorted(p.name for p in exported["corpus"]), ["0. 咨询台.md", "0. 常见问题.md", "9. 本馆简介.md"])
        self.assertEqual(sorted(p.name for p in exported["presets"]), ["1. 图书续借.md", "1. 图书预约.md", "1. 开馆时间.md"])
        self.assertEqual(sorted(p.name for p in exported["templates"]), ["fallback.md", "greeting.md"])
        self.assertEqual(sorted(p.name for p in exported["filters"]), ["01-greetings.md", "02-emergency.md"])
        self.assertEqual(sorted(p.name for p in exported["prompts"]), ["clarify_question.md"])
        self.assertEqual(sorted(p.name for p in exported["policies"]), ["site_branding.md"])
        self.assertEqual(sorted(p.name for p in exported["eval"]), ["cases.jsonl"])

        for cat, paths in exported.items():
            cat_dir = export_dir / cat
            self.assertEqual(stat.S_IMODE(cat_dir.stat().st_mode), 0o755)
            for path in paths:
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o644)
        self.assertFalse((export_dir / "corpus" / "promotion-log.jsonl").exists())
        self.assertFalse((export_dir / "corpus" / "README.txt").exists())

    def test_export_runtime_assets_rejects_previous_snapshot_after_source_removal(self) -> None:
        source = self.runtime_root / "corpus"
        source.mkdir(parents=True)
        removed = source / "0. Removed.md"
        removed.write_text("old document", encoding="utf-8")
        export_dir = self.root / "previous"
        export_dir.mkdir()
        export_runtime_assets(runtime_root=self.runtime_root, target_dir=export_dir)

        removed.unlink()
        current = source / "0. Current.md"
        current.write_text("current document", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "Export target is not empty"):
            export_runtime_assets(runtime_root=self.runtime_root, target_dir=export_dir)

        old_snapshot = export_dir / "corpus" / removed.name
        self.assertEqual(list((export_dir / "corpus").iterdir()), [old_snapshot])
        self.assertEqual(old_snapshot.read_text(encoding="utf-8"), "old document")
        exported = export_runtime_assets(runtime_root=self.runtime_root, target_dir=self.root / "fresh")
        self.assertEqual([path.name for path in exported["corpus"]], [current.name])
        self.assertEqual(exported["corpus"][0].read_text(encoding="utf-8"), "current document")

    def test_export_assets_cli_refuses_unsafe_targets_without_writing(self) -> None:
        from support_backend.__main__ import main

        source = self.runtime_root / "corpus"
        source.mkdir(parents=True)
        (source / "0. Current.md").write_text("current document", encoding="utf-8")
        occupied = self.root / "occupied"
        occupied.mkdir()
        user_file = occupied / ".notes"
        user_file.write_text("personal notes", encoding="utf-8")
        empty = self.root / "empty"
        empty.mkdir()
        linked = self.root / "link"
        linked.symlink_to(empty, target_is_directory=True)
        dangling = self.root / "dangling"
        missing = self.root / "missing"
        dangling.symlink_to(missing, target_is_directory=True)
        contains_link = self.root / "contains-link"
        contains_link.mkdir()
        child_link = contains_link / "corpus"
        child_link.symlink_to(empty, target_is_directory=True)

        for target, reason in (
            (occupied, "not empty"),
            (contains_link, "not empty"),
            (linked, "symlink"),
            (dangling, "symlink"),
            (user_file, "File exists"),
        ):
            with self.subTest(target=target):
                stdout, stderr = StringIO(), StringIO()
                with redirect_stdout(stdout), redirect_stderr(stderr), self.assertRaises(SystemExit) as raised:
                    main(["export-assets", "--runtime-root", str(self.runtime_root), "--to", str(target), "--json"])
                self.assertEqual(raised.exception.code, 2)
                self.assertEqual(stdout.getvalue(), "")
                self.assertIn(reason, stderr.getvalue())
                self.assertIn(str(target), stderr.getvalue())

        self.assertEqual(list(occupied.iterdir()), [user_file])
        self.assertEqual(user_file.read_text(encoding="utf-8"), "personal notes")
        self.assertTrue(linked.is_symlink())
        self.assertTrue(child_link.is_symlink())
        self.assertEqual(list(contains_link.iterdir()), [child_link])
        self.assertEqual(list(empty.iterdir()), [])
        self.assertTrue(dangling.is_symlink())
        self.assertFalse(missing.exists())

        stdout = StringIO()
        with redirect_stdout(stdout):
            self.assertEqual(main(["export-assets", "--runtime-root", str(self.runtime_root), "--to", str(empty), "--json"]), 0)
        report = json.loads(stdout.getvalue())
        self.assertEqual(report["total_files"], 1)
        self.assertEqual((empty / "corpus" / "0. Current.md").read_text(encoding="utf-8"), "current document")

    def test_legacy_export_commands_sync_into_existing_corpus(self) -> None:
        from support_backend.__main__ import main

        target = self.root / "git-corpus"
        target.mkdir()
        user_file = target / "README.txt"
        user_file.write_text("personal notes", encoding="utf-8")
        preset_header = "---\nid: current\n---\n\n"
        for category, filename, previous, content in (
            ("corpus", "0. Current.md", "old document", "current document"),
            ("presets", "1. Current.md", preset_header + "old preset", preset_header + "current preset"),
        ):
            source = self.runtime_root / category
            source.mkdir(parents=True)
            (source / filename).write_text(content, encoding="utf-8")
            (target / filename).write_text(previous, encoding="utf-8")
            with self.subTest(category=category), redirect_stdout(StringIO()):
                self.assertEqual(main([f"export-{category}", "--from", str(source), "--to", str(target)]), 0)
                self.assertEqual((target / filename).read_text(encoding="utf-8"), content)
        self.assertEqual(user_file.read_text(encoding="utf-8"), "personal notes")


if __name__ == "__main__":
    unittest.main()
