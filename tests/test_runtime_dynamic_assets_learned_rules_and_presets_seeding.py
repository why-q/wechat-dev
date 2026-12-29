from __future__ import annotations

from pathlib import Path
import tempfile
import unittest
from support_backend.assets_migration import is_category_seeded, migrate_runtime_assets
from support_backend.db import SupportStore
from support_backend.filter_rules import (
    FilterRuleCatalog,
    render_filter_rule_markdown,
    save_filter_rule_markdown,
)
from support_backend.learned_rules import (
    build_target_template_registry,
    validate_exact_candidate,
)
from support_backend.presets import PresetCatalog, write_dynamic_preset
from support_backend.responder import SupportResponder
from support_backend.templates import TemplateCatalog, write_template_file

if __package__:
    from tests._runtime_dynamic_assets_fixtures import (
        _SEED_ASSETS_DIR,
    )
else:
    from _runtime_dynamic_assets_fixtures import (
        _SEED_ASSETS_DIR,
    )

class LearnedRulesAndPresetsSeedingTests(unittest.TestCase):
    """Tests for learned_rules catalog integration and seeded preset isolation."""

    def test_learned_rules_validate_and_registry_reflect_live_catalogs(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            templates_dir = root / "templates"
            filters_dir = root / "filters"
            migrate_runtime_assets(
                runtime_root=root,
                seed_assets_dir=_SEED_ASSETS_DIR,
                categories=("templates", "filters"),
            )

            # Customize greeting template and add custom greeting/invalid exact tokens
            write_template_file(
                templates_dir,
                template_id="greeting",
                title="读者问候",
                body="自定义动态欢迎语（来自 templates/greeting.md）",
                slot="greeting",
                required=True,
                enabled=True,
            )
            save_filter_rule_markdown(
                filters_dir,
                render_filter_rule_markdown(
                    rule_id="extra_greet_tok",
                    title="扩展问候词",
                    category="greeting",
                    exact_tokens=("馆员早安",),
                ),
            )
            save_filter_rule_markdown(
                filters_dir,
                render_filter_rule_markdown(
                    rule_id="extra_invalid_tok",
                    title="扩展噪音词",
                    category="invalid",
                    exact_tokens=("收到啦啦",),
                ),
            )

            tpl_catalog = TemplateCatalog.from_dir(templates_dir)
            flt_catalog = FilterRuleCatalog.from_dir(filters_dir)

            ok_g, reason_g, _ = validate_exact_candidate(
                "馆员早安",
                target_kind="preset",
                target_id="opening_hours",
                filter_rule_catalog=flt_catalog,
            )
            self.assertFalse(ok_g)
            self.assertEqual(reason_g, "already_in_static_greetings")

            ok_i, reason_i, _ = validate_exact_candidate(
                "收到啦啦",
                target_kind="preset",
                target_id="opening_hours",
                filter_rule_catalog=flt_catalog,
            )
            self.assertFalse(ok_i)
            self.assertEqual(reason_i, "already_in_static_invalids")

            registry = build_target_template_registry(
                PresetCatalog(()),
                template_catalog=tpl_catalog,
                filter_rule_catalog=flt_catalog,
            )
            by_key = {item.target_key: item for item in registry}
            self.assertEqual(
                by_key["greeting:greeting"].reply_preview,
                "自定义动态欢迎语（来自 templates/greeting.md）",
            )
            self.assertTrue(by_key["greeting:greeting"].is_overridden)
            self.assertIn("馆员早安", by_key["greeting:greeting"].static_tokens)
            self.assertIn("收到啦啦", by_key["invalid:invalid"].static_tokens)

    def test_reload_presets_does_not_resurrect_deleted_static_preset_after_seeding(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            static_dir = root / "static"
            static_dir.mkdir()
            write_dynamic_preset(
                static_dir,
                preset_id="keep_me",
                title="保留预设",
                aliases=["保留问题"],
                applicability="适用",
                body="保留答案",
            )
            write_dynamic_preset(
                static_dir,
                preset_id="delete_me",
                title="待删除预设",
                aliases=["删除问题"],
                applicability="适用",
                body="删除答案",
            )
            runtime_root = root / "runtime"
            migrate_runtime_assets(
                runtime_root=runtime_root,
                static_corpus_dir=static_dir,
                categories=("presets",),
            )
            self.assertTrue(is_category_seeded(runtime_root, "presets"))

            dyn_presets = runtime_root / "presets"
            for md in list(dyn_presets.glob("*.md")):
                if "delete_me" in md.read_text(encoding="utf-8"):
                    md.unlink()

            store = SupportStore(runtime_root / "support.db")
            try:
                responder = SupportResponder(
                    store=store,
                    preset_catalog=PresetCatalog.from_corpus_dirs(static_dir, dyn_presets),
                    corpus_dir=static_dir,
                    dynamic_presets_dir=dyn_presets,
                )
                count = responder.reload_presets()
                self.assertEqual(count, 1)
                self.assertIsNotNone(responder.preset_catalog.get_by_id("keep_me"))
                self.assertIsNone(responder.preset_catalog.get_by_id("delete_me"))
            finally:
                store.close()

if __name__ == "__main__":
    unittest.main()
