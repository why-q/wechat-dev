from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import stat
import unittest
from unittest.mock import patch
from support_backend import knowledge
from support_backend.assets_migration import export_runtime_assets, migrate_runtime_assets
from support_backend.knowledge import list_tier2_source_files
from support_backend.rag_pipeline import RagPromotionManager

if __package__:
    from tests._assets_migration_fixtures import (
        _AssetsMigrationTestsSupport,
    )
else:
    from _assets_migration_fixtures import (
        _AssetsMigrationTestsSupport,
    )

class AssetsMigrationTestsIndexAndExport(_AssetsMigrationTestsSupport):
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
