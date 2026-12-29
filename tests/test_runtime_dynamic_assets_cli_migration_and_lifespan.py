from __future__ import annotations

import asyncio
import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import relay_receiver
import support_backend
from support_backend import __main__ as sb_main
from support_backend.assets_migration import SEED_STATE_FILENAME, is_category_seeded
from support_backend.db import SupportStore
from support_backend.templates import SYSTEM_TEMPLATE_SPECS

if __package__:
    from tests._runtime_dynamic_assets_fixtures import (
        _REPO_ROOT,
        _SEED_ASSETS_DIR,
        _STATIC_CORPUS_DIR,
    )
else:
    from _runtime_dynamic_assets_fixtures import (
        _REPO_ROOT,
        _SEED_ASSETS_DIR,
        _STATIC_CORPUS_DIR,
    )

class CLIMigrationAndLifespanTests(unittest.TestCase):
    """Tests for CLI `migrate-assets` / `export-assets`, lazy exports, systemd unit, and lifespan."""

    def test_cli_migrate_assets_dry_run_real_and_export_assets(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            runtime_root = root / "runtime"
            export_dir = root / "exported"

            # Seed SQLite DB with a legacy builtin override to verify inheritance via CLI
            db_path = runtime_root / "library-support.db"
            store = SupportStore(db_path)
            try:
                store.set_builtin_template_override(
                    "greeting", "CLI 迁移继承的问候文案", operator_username="admin"
                )
            finally:
                store.close()

            # 1) --dry-run --json writes nothing and leaves .seed-state.json absent
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = sb_main.main(
                    [
                        "migrate-assets",
                        "--runtime-root",
                        str(runtime_root),
                        "--static-corpus",
                        str(_STATIC_CORPUS_DIR),
                        "--seed-assets",
                        str(_SEED_ASSETS_DIR),
                        "--db",
                        str(db_path),
                        "--dry-run",
                        "--json",
                    ]
                )
            self.assertEqual(rc, 0)
            dry_report = json.loads(buf.getvalue())
            self.assertTrue(dry_report["dry_run"])
            self.assertFalse((runtime_root / SEED_STATE_FILENAME).exists())
            self.assertIn("greeting", dry_report["categories"]["templates"]["inherited_overrides"])
            self.assertEqual(len(dry_report["categories"]["templates"]["copied"]), len(SYSTEM_TEMPLATE_SPECS))
            self.assertEqual(len(dry_report["categories"]["filters"]["copied"]), 8)

            # 2) Real migrate-assets
            buf2 = io.StringIO()
            with contextlib.redirect_stdout(buf2):
                rc2 = sb_main.main(
                    [
                        "migrate-assets",
                        "--runtime-root",
                        str(runtime_root),
                        "--static-corpus",
                        str(_STATIC_CORPUS_DIR),
                        "--seed-assets",
                        str(_SEED_ASSETS_DIR),
                        "--db",
                        str(db_path),
                        "--json",
                    ]
                )
            self.assertEqual(rc2, 0)
            real_report = json.loads(buf2.getvalue())
            self.assertFalse(real_report["dry_run"])
            self.assertTrue((runtime_root / SEED_STATE_FILENAME).is_file())
            self.assertTrue(real_report["categories"]["templates"]["seeded_now"])
            self.assertTrue(real_report["categories"]["filters"]["seeded_now"])
            self.assertIn(
                "CLI 迁移继承的问候文案",
                (runtime_root / "templates" / "greeting.md").read_text(encoding="utf-8"),
            )

            # 3) export-assets --categories templates,filters --json
            buf3 = io.StringIO()
            with contextlib.redirect_stdout(buf3):
                rc3 = sb_main.main(
                    [
                        "export-assets",
                        "--runtime-root",
                        str(runtime_root),
                        "--to",
                        str(export_dir),
                        "--categories",
                        "templates,filters",
                        "--json",
                    ]
                )
            self.assertEqual(rc3, 0)
            exp_report = json.loads(buf3.getvalue())
            self.assertEqual(len(exp_report["categories"]["templates"]), len(SYSTEM_TEMPLATE_SPECS))
            self.assertEqual(len(exp_report["categories"]["filters"]), 8)
            self.assertEqual(exp_report["total_files"], len(SYSTEM_TEMPLATE_SPECS) + 8)
            self.assertTrue((export_dir / "templates" / "greeting.md").is_file())
            self.assertTrue((export_dir / "filters" / "emergency_safety.md").is_file())

    def test_lifespan_wires_dynamic_assets_and_clears_state_on_exit(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            db_path = root / "runtime" / "support.db"
            log_path = root / "runtime" / "relay.jsonl"
            captured: dict[str, object] = {}

            async def run_lifespan() -> None:
                with (
                    patch.object(relay_receiver, "_AUTH_TOKEN", "test-tok"),
                    patch.object(relay_receiver, "_INGEST_TOKEN", ""),
                    patch.object(relay_receiver, "_ADMIN_TOKEN", ""),
                    patch.object(relay_receiver, "_LOG_PATH", log_path),
                    patch.object(relay_receiver, "_SUPPORT_DB_PATH_RAW", str(db_path)),
                    patch.object(relay_receiver, "_SUPPORT_CORPUS_DIR_RAW", str(_STATIC_CORPUS_DIR)),
                    patch.object(relay_receiver, "_SUPPORT_TIER2_ENABLED", False),
                    patch.object(relay_receiver, "_SUPPORT_MONITOR_ENABLED", False),
                    patch.dict(
                        os.environ,
                        {"SUPPORT_SEED_ASSETS_DIR": str(_SEED_ASSETS_DIR)},
                        clear=False,
                    ),
                ):
                    async with relay_receiver._lifespan(relay_receiver.app):
                        resp = relay_receiver.app.state.support_responder
                        pipe = relay_receiver.app.state.support_pipeline
                        captured["templates_dir"] = relay_receiver.app.state.templates_dir
                        captured["filters_dir"] = relay_receiver.app.state.filters_dir
                        captured["seed_assets_dir"] = relay_receiver.app.state.seed_assets_dir
                        captured["template_count"] = len(resp.get_template_catalog().templates)
                        captured["filter_count"] = len(resp.get_filter_rule_catalog().rules)
                        captured["store_has_getter"] = pipe.store._get_filter_rule_catalog() is not None
                        captured["seeded_templates"] = is_category_seeded(db_path.parent, "templates")
                        captured["seeded_filters"] = is_category_seeded(db_path.parent, "filters")

            asyncio.run(run_lifespan())
            self.assertEqual(captured["templates_dir"], db_path.parent / "templates")
            self.assertEqual(captured["filters_dir"], db_path.parent / "filters")
            self.assertEqual(captured["seed_assets_dir"], _SEED_ASSETS_DIR)
            self.assertEqual(captured["template_count"], len(SYSTEM_TEMPLATE_SPECS))
            self.assertEqual(captured["filter_count"], 8)
            self.assertTrue(captured["store_has_getter"])
            self.assertTrue(captured["seeded_templates"])
            self.assertTrue(captured["seeded_filters"])
            self.assertIsNone(getattr(relay_receiver.app.state, "templates_dir", None))
            self.assertIsNone(getattr(relay_receiver.app.state, "filters_dir", None))
            self.assertIsNone(getattr(relay_receiver.app.state, "seed_assets_dir", None))

    def test_lazy_exports_and_systemd_unit_wiring(self) -> None:
        for sym in (
            "TemplateCatalog",
            "FilterRuleCatalog",
            "migrate_runtime_assets",
            "export_runtime_assets",
            "resolve_active_corpus_dirs",
            "resolve_active_presets_dirs",
            "run_filter_regression_check",
        ):
            self.assertIsNotNone(getattr(support_backend, sym))

        service_text = (_REPO_ROOT / "wechat-relay.service").read_text(encoding="utf-8")
        self.assertIn(
            "BindReadOnlyPaths=/root/Work/wechat_dev_test/data/seed-assets:/srv/wechat-relay/data/seed-assets",
            service_text,
        )
        self.assertIn(
            "Environment=SUPPORT_SEED_ASSETS_DIR=/srv/wechat-relay/data/seed-assets",
            service_text,
        )
        self.assertIn(
            "Environment=SUPPORT_TEMPLATES_DIR=/var/lib/private/wechat-relay/templates",
            service_text,
        )
        self.assertIn(
            "Environment=SUPPORT_FILTERS_DIR=/var/lib/private/wechat-relay/filters",
            service_text,
        )

if __name__ == "__main__":
    unittest.main()
