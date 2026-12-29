from __future__ import annotations

from pathlib import Path
import tempfile
import unittest
from support_backend.assets_migration import migrate_runtime_assets
from support_backend.db import SupportStore
from support_backend.monitor import BUILTIN_SERVICE_KEYS, ServiceMonitor
from support_backend.presets import PresetCatalog
from support_backend.responder import SupportResponder

if __package__:
    from tests._runtime_dynamic_assets_fixtures import (
        _SEED_ASSETS_DIR,
        _write_minimal_index,
    )
else:
    from _runtime_dynamic_assets_fixtures import (
        _SEED_ASSETS_DIR,
        _write_minimal_index,
    )

class ServiceMonitorAssetErrorsTests(unittest.IsolatedAsyncioTestCase):
    """Tests for ServiceMonitor surfacing corrupt template/filter .md load errors."""

    async def test_monitor_surfaces_corrupt_template_and_filter_errors_without_changing_service_count(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            templates_dir = root / "templates"
            filters_dir = root / "filters"
            index_dir = root / "index_v2"
            _write_minimal_index(index_dir)

            migrate_runtime_assets(
                runtime_root=root,
                seed_assets_dir=_SEED_ASSETS_DIR,
                categories=("templates", "filters"),
            )

            # Inject one corrupt template file and one corrupt filter file
            (templates_dir / "broken_tpl.md").write_text("not valid frontmatter at all", encoding="utf-8")
            (filters_dir / "broken_flt.md").write_text(
                "---\nid: bad_rule\ncategory: invalid\npatterns:\n  - \"(.*)+\"\n---\n",
                encoding="utf-8",
            )

            store = SupportStore(root / "support.db")
            try:
                responder = SupportResponder(
                    store=store,
                    preset_catalog=PresetCatalog(()),
                    knowledge_responder=object(),  # type: ignore[arg-type]
                    templates_dir=templates_dir,
                    filters_dir=filters_dir,
                )
                errors = responder.get_asset_load_errors()
                self.assertEqual(len(errors), 2)
                self.assertEqual({e["category"] for e in errors}, {"templates", "filters"})
                self.assertEqual({e["filename"] for e in errors}, {"broken_tpl.md", "broken_flt.md"})

                monitor = ServiceMonitor(
                    store,
                    env={},
                    responder=responder,
                    index_dir=index_dir,
                )
                self.assertEqual(len(BUILTIN_SERVICE_KEYS), 8)
                res = await monitor.probe_one("rag_index")
                self.assertEqual(res["status"], "degraded")
                self.assertEqual(res["error_code"], "asset_load_errors")
                self.assertIn("broken_tpl.md", res["summary"])
                self.assertIn("broken_flt.md", res["summary"])
                self.assertEqual(res["detail"]["asset_load_error_count"], 2)

                # Removing corrupt files and reloading restores status to "ok"
                (templates_dir / "broken_tpl.md").unlink()
                (filters_dir / "broken_flt.md").unlink()
                responder.reload_templates()
                responder.reload_filter_rules()
                res_ok = await monitor.probe_one("rag_index")
                self.assertEqual(res_ok["status"], "ok")
                self.assertEqual(res_ok["detail"]["asset_load_error_count"], 0)
            finally:
                store.close()

if __name__ == "__main__":
    unittest.main()
