from __future__ import annotations

import asyncio
import contextlib
import importlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import app as wechat_app
import relay_receiver
import support_backend
from support_backend import __main__ as sb_main
from support_backend.assets_migration import (
    ASSET_CATEGORIES,
    export_runtime_assets,
    is_category_seeded,
    migrate_runtime_assets,
    resolve_runtime_root,
)
from support_backend.db import SupportStore
from support_backend.eval_workspace import EvalWorkspace
from support_backend.monitor import BUILTIN_SERVICE_KEYS, ServiceMonitor
from support_backend.pipeline import SupportPipeline
from support_backend.policies import write_policy_file
from support_backend.presets import PresetCatalog
from support_backend.prompts import write_prompt_file
from support_backend.responder import SupportResponder

if __package__:
    from tests._runtime_prompts_policies_fixtures import (
        _REPO_ROOT,
        _SEED_ASSETS_DIR,
        _STATIC_CORPUS_DIR,
        _write_minimal_index,
    )
else:
    from _runtime_prompts_policies_fixtures import (
        _REPO_ROOT,
        _SEED_ASSETS_DIR,
        _STATIC_CORPUS_DIR,
        _write_minimal_index,
    )

class AssetsMigrationMonitorRestoreCLILifespanTests(unittest.IsolatedAsyncioTestCase):
    """Verify 6-category migration, monitor degradation, pipeline restore, CLI, app.py, and lifespan."""

    def test_six_category_migration_preserves_already_seeded_four(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            static_c = root / "static"
            static_c.mkdir()
            (static_c / "0.doc.md").write_text("---\ntitle: Doc\n---\nBody\n", encoding="utf-8")
            (static_c / "1.pre.md").write_text(
                '---\nid: "p1"\ntitle: "Pre"\naliases:\n  - "a"\n---\nBody\n',
                encoding="utf-8",
            )
            runtime_root = root / "runtime"

            # First seed ONLY the original 4 categories
            first = migrate_runtime_assets(
                runtime_root=runtime_root,
                static_corpus_dir=static_c,
                seed_assets_dir=_SEED_ASSETS_DIR,
                categories=("corpus", "presets", "templates", "filters"),
            )
            for cat in ("corpus", "presets", "templates", "filters"):
                self.assertTrue(first["categories"][cat]["seeded_now"])

            # Delete one seeded template to verify it won't be resurrected
            (runtime_root / "templates" / "fallback.md").unlink()

            # Now run full 6-category migration
            second = migrate_runtime_assets(
                runtime_root=runtime_root,
                static_corpus_dir=static_c,
                seed_assets_dir=_SEED_ASSETS_DIR,
            )
            for cat in ("corpus", "presets", "templates", "filters"):
                self.assertTrue(second["categories"][cat]["already_seeded"])
                self.assertEqual(second["categories"][cat]["copied"], [])
            self.assertFalse((runtime_root / "templates" / "fallback.md").exists())

            for cat in ("prompts", "policies"):
                self.assertFalse(second["categories"][cat]["already_seeded"])
                self.assertTrue(second["categories"][cat]["seeded_now"])
                self.assertTrue(is_category_seeded(runtime_root, cat))
            self.assertIn("BASE.md", second["categories"]["prompts"]["copied"])
            self.assertEqual(len(second["categories"]["policies"]["copied"]), 4)

            # resolve_runtime_root supports prompts_dir & policies_dir
            self.assertEqual(
                resolve_runtime_root(prompts_dir=runtime_root / "prompts"),
                runtime_root,
            )
            self.assertEqual(
                resolve_runtime_root(policies_dir=runtime_root / "policies"),
                runtime_root,
            )

            # Deleted prompt/policy is not resurrected on subsequent runs
            (runtime_root / "prompts" / "clarify_question.md").unlink()
            (runtime_root / "policies" / "site_branding.md").unlink()
            third = migrate_runtime_assets(
                runtime_root=runtime_root,
                static_corpus_dir=static_c,
                seed_assets_dir=_SEED_ASSETS_DIR,
            )
            for cat in ASSET_CATEGORIES:
                self.assertTrue(third["categories"][cat]["already_seeded"])
                self.assertEqual(third["categories"][cat]["copied"], [])
            self.assertFalse((runtime_root / "prompts" / "clarify_question.md").exists())
            self.assertFalse((runtime_root / "policies" / "site_branding.md").exists())

            # Export all 6 categories cleanly
            export_dir = root / "export6"
            exported = export_runtime_assets(runtime_root=runtime_root, target_dir=export_dir)
            self.assertEqual(set(exported.keys()), set(ASSET_CATEGORIES))
            self.assertIn(export_dir / "prompts" / "BASE.md", exported["prompts"])
            self.assertNotIn(export_dir / "prompts" / "clarify_question.md", exported["prompts"])
            self.assertEqual(len(exported["policies"]), 3)

    async def test_monitor_surfaces_prompt_policy_errors_and_pipeline_restore_reloads(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            prompts_dir = root / "prompts"
            policies_dir = root / "policies"
            index_dir = root / "index_v2"
            _write_minimal_index(index_dir)

            migrate_runtime_assets(
                runtime_root=root,
                seed_assets_dir=_SEED_ASSETS_DIR,
                categories=("templates", "filters", "prompts", "policies"),
            )

            # Inject 1 corrupt prompt and 1 corrupt policy
            (prompts_dir / "broken_prompt.md").write_text("bad prompt", encoding="utf-8")
            (policies_dir / "broken_policy.md").write_text("bad policy", encoding="utf-8")

            store = SupportStore(root / "support.db")
            try:
                backup_path = root / "backup.sqlite"
                store.export_sqlite_backup(backup_path)
                responder = SupportResponder(
                    store=store,
                    preset_catalog=PresetCatalog(()),
                    knowledge_responder=object(),  # type: ignore[arg-type]
                    templates_dir=root / "templates",
                    filters_dir=root / "filters",
                    prompts_dir=prompts_dir,
                    policies_dir=policies_dir,
                )
                errs = responder.get_asset_load_errors()
                self.assertEqual({e["category"] for e in errs}, {"prompts", "policies"})
                self.assertEqual(
                    {e["filename"] for e in errs},
                    {"broken_prompt.md", "broken_policy.md"},
                )

                monitor = ServiceMonitor(store, env={}, responder=responder, index_dir=index_dir)
                self.assertEqual(len(BUILTIN_SERVICE_KEYS), 8)
                res_deg = await monitor.probe_one("rag_index")
                self.assertEqual(res_deg["status"], "degraded")
                self.assertEqual(res_deg["error_code"], "asset_load_errors")
                self.assertEqual(res_deg["detail"]["prompt_count"], 8)
                self.assertEqual(res_deg["detail"]["policy_count"], 4)
                self.assertEqual(res_deg["detail"]["asset_load_error_count"], 2)
                self.assertIn("broken_prompt.md", res_deg["summary"])
                self.assertIn("broken_policy.md", res_deg["summary"])

                # Remove broken files and modify valid prompt/policy, then test restore_from_sqlite reload!
                (prompts_dir / "broken_prompt.md").unlink()
                (policies_dir / "broken_policy.md").unlink()
                write_prompt_file(
                    prompts_dir,
                    prompt_id="clarify_question",
                    title="恢复后澄清",
                    body="POST_RESTORE_CLARIFY",
                )
                write_policy_file(
                    policies_dir,
                    policy_id="site_branding",
                    title="恢复后品牌",
                    config={
                        "site_name": "恢复后站点名",
                        "organization_name": "机构",
                        "footer_brand": "页脚",
                        "login_title": "登录",
                        "default_source_url": "https://www.lib.stu.edu.cn/",
                        "long_citation_with_section": "详见 {source_url} [{section_title}]",
                        "long_citation_url_only": "详见 {source_url}",
                    },
                )
                pipeline = SupportPipeline(store, responder=responder)
                await pipeline.restore_from_sqlite(backup_path, include_config=True)

                self.assertEqual(
                    responder.get_prompt_catalog().get_prompt_text("clarify_question"),
                    "POST_RESTORE_CLARIFY",
                )
                self.assertEqual(
                    responder.get_policy_catalog().site_branding.site_name,
                    "恢复后站点名",
                )
                res_ok = await monitor.probe_one("rag_index")
                self.assertEqual(res_ok["status"], "ok")
                self.assertEqual(res_ok["detail"]["asset_load_error_count"], 0)
            finally:
                store.close()

    def test_cli_migrate_export_eval_workspace_app_env_and_lifespan(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            runtime_root = root / "runtime"
            export_dir = root / "exported"
            db_path = runtime_root / "library-support.db"
            SupportStore(db_path).close()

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
                        "--json",
                    ]
                )
            self.assertEqual(rc, 0)
            rep = json.loads(buf.getvalue())
            self.assertEqual(len(rep["categories"]), len(ASSET_CATEGORIES))
            self.assertTrue(rep["categories"]["prompts"]["seeded_now"])
            self.assertTrue(rep["categories"]["policies"]["seeded_now"])
            self.assertTrue(rep["categories"]["eval"]["seeded_now"])

            buf2 = io.StringIO()
            with contextlib.redirect_stdout(buf2):
                rc2 = sb_main.main(
                    [
                        "export-assets",
                        "--runtime-root",
                        str(runtime_root),
                        "--to",
                        str(export_dir),
                        "--categories",
                        "prompts,policies",
                        "--json",
                    ]
                )
            self.assertEqual(rc2, 0)
            exp = json.loads(buf2.getvalue())
            self.assertTrue((export_dir / "prompts" / "BASE.md").is_file())
            self.assertEqual(len(exp["categories"]["policies"]), 4)

            # EvalWorkspace accepts prompts_dir / policies_dir
            cases_path = root / "cases.jsonl"
            cases_path.write_text(
                json.dumps(
                    {
                        "case_id": "ws_p1",
                        "split": "dev",
                        "category": "answer",
                        "intent_group": "g_ws",
                        "question": "你好",
                        "expected_action": "greeting",
                        "expected_filter_category": "greeting",
                    },
                    ensure_ascii=False,
                )
                + "\n",
                encoding="utf-8",
            )
            ws = EvalWorkspace(
                static_cases_path=cases_path,
                runtime_dir=root / "eval_rt",
                corpus_dir=_STATIC_CORPUS_DIR,
                index_dir=root / "empty_idx",
                prompts_dir=runtime_root / "prompts",
                policies_dir=runtime_root / "policies",
            )
            probe = ws.run_sandbox_probe(question="你好")
            self.assertEqual(probe["filter_category"], "greeting")

            # Lazy exports & systemd unit
            for sym in ("PromptCatalog", "PolicyCatalog", "render_prompt_placeholders"):
                self.assertIsNotNone(getattr(support_backend, sym))
            svc = (_REPO_ROOT / "wechat-relay.service").read_text(encoding="utf-8")
            self.assertIn(
                "Environment=SUPPORT_PROMPTS_DIR=/var/lib/private/wechat-relay/prompts",
                svc,
            )
            self.assertIn(
                "Environment=SUPPORT_POLICIES_DIR=/var/lib/private/wechat-relay/policies",
                svc,
            )

            # Lifespan wires prompts_dir and policies_dir and cleans up on exit
            log_path = runtime_root / "relay.jsonl"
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
                        captured["prompts_dir"] = relay_receiver.app.state.prompts_dir
                        captured["policies_dir"] = relay_receiver.app.state.policies_dir
                        captured["prompt_count"] = len(resp.get_prompt_catalog().prompts)
                        captured["policy_count"] = len(resp.get_policy_catalog().policies)
                        captured["has_article_getter"] = (
                            relay_receiver.app.state.article_store._policy_catalog_getter is not None
                        )

            asyncio.run(run_lifespan())
            self.assertEqual(captured["prompts_dir"], db_path.parent / "prompts")
            self.assertEqual(captured["policies_dir"], db_path.parent / "policies")
            self.assertEqual(captured["prompt_count"], 8)
            self.assertEqual(captured["policy_count"], 4)
            self.assertTrue(captured["has_article_getter"])
            self.assertIsNone(getattr(relay_receiver.app.state, "prompts_dir", None))
            self.assertIsNone(getattr(relay_receiver.app.state, "policies_dir", None))

            # app.py WECHAT_MAINTENANCE_FALLBACK_REPLY env override & default
            default_reply = wechat_app._DEFAULT_FORWARD_MAINTENANCE_FALLBACK_REPLY
            self.assertIn("0754-8650 3247", default_reply)
            with patch.dict(
                os.environ,
                {"WECHAT_MAINTENANCE_FALLBACK_REPLY": "系统维护中，请稍候"},
                clear=False,
            ):
                reloaded = importlib.reload(wechat_app)
                self.assertEqual(
                    reloaded._FORWARD_MAINTENANCE_FALLBACK_REPLY,
                    "系统维护中，请稍候",
                )
            reloaded_default = importlib.reload(wechat_app)
            self.assertEqual(reloaded_default._FORWARD_MAINTENANCE_FALLBACK_REPLY, default_reply)

if __name__ == "__main__":
    unittest.main()
