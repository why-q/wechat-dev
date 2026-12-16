"""Exercise optimistic Markdown saves through the dashboard forms."""

import asyncio
import base64
from html import unescape
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient

from support_backend import templates
from support_backend.dashboard import create_dashboard_router
from support_backend.dashboard_rag import (
    default_filter_rule_starter_markdown,
    default_policy_starter_markdown,
    default_preset_starter_markdown,
    default_prompt_starter_markdown,
    default_template_starter_markdown,
)
from support_backend.db import SupportStore
from support_backend.pipeline import SupportPipeline


_ORIGIN = "https://dashboard.example.test"
_ASSETS = (
    ("presets", "preset_id", "preset_custom_topic", "1. 示例业务咨询.md", default_preset_starter_markdown),
    ("templates", "template_id", "custom_notice", "custom_notice.md", default_template_starter_markdown),
    ("filters", "rule_id", "custom_filter_rule", "custom_filter_rule.md", default_filter_rule_starter_markdown),
    ("prompts", "prompt_id", "custom_prompt_helper", "custom_prompt_helper.md", default_prompt_starter_markdown),
    ("policies", "policy_id", "custom_policy_rule", "custom_policy_rule.md", default_policy_starter_markdown),
)


def _revision(page):
    match = re.search(r'name="revision" value="([^"]*)"', page.text)
    return match[1] if match else ""


def _retitle(markdown, title):
    return re.sub(r"^title: .+$", f'title: "{title}"', markdown, count=1, flags=re.M)


class DashboardAssetRevisionTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        store = SupportStore(self.root / "support.sqlite")
        self.addCleanup(store.close)
        app = FastAPI()
        app.state.support_pipeline = SupportPipeline(store)
        app.state.support_responder = SimpleNamespace(
            corpus_dir=self.root / "static",
            dynamic_presets_dir=self.root / "presets",
            templates_dir=self.root / "templates",
            filters_dir=self.root / "filters",
            prompts_dir=self.root / "prompts",
            policies_dir=self.root / "policies",
            seed_assets_dir=self.root / "seeds",
        )
        password = "asset-test-admin-password"
        app.include_router(create_dashboard_router(admin_password=password, public_origin=_ORIGIN))
        credentials = base64.b64encode(f"admin:{password}".encode()).decode()
        self.client = self.enterContext(TestClient(
            app, base_url=_ORIGIN, headers={"authorization": f"Basic {credentials}"}, follow_redirects=False
        ))

    def _seed(self, asset):
        tab, id_field, asset_id, filename, starter = asset
        target = self.root / tab / filename
        target.parent.mkdir()
        original = starter()
        target.write_text(original, encoding="utf-8")
        query = {id_field: asset_id, "tab": tab}
        return f"/dashboard/admin/rag/{tab}/edit", query, target, original

    def _draft(self, page):
        match = re.search(r'<textarea\b[^>]*name="markdown_content"[^>]*>(.*?)</textarea>', page.text, re.S)
        self.assertIsNotNone(match)
        return unescape(match[1])

    def _submit(self, path, query, revision, markdown, *, action="save"):
        return self.client.post(
            path, headers={"origin": _ORIGIN},
            data={**query, "action": action, "revision": revision, "markdown_content": markdown},
        )

    def test_stale_edits_keep_the_initial_revision_and_draft(self):
        for asset in _ASSETS:
            with self.subTest(tab=asset[0]):
                path, query, target, original = self._seed(asset)
                page_a = self.client.get(path, params=query)
                page_b = self.client.get(path, params=query)
                self.assertEqual(page_a.status_code, 200)
                self.assertEqual(self._draft(page_a), original)
                self.assertEqual(self._draft(page_b), original)
                initial = _revision(page_b)
                self.assertEqual(_revision(page_a), initial)

                bad_save = self._submit(path, query, initial, "")
                self.assertEqual(bad_save.status_code, 422)
                self.assertEqual(self._draft(bad_save), "")
                self.assertEqual(_revision(bad_save), initial)

                first = _retitle(original, "甲的有效修改")
                self.assertEqual(self._submit(path, query, initial, first).status_code, 303)
                persisted = {file.name: file.read_bytes() for file in target.parent.glob("*.md")}
                latest = self.client.get(path, params=query)
                self.assertIn("甲的有效修改", self._draft(latest))

                second = _retitle(original, "乙的待合并修改")
                preview = self._submit(path, query, _revision(bad_save), second, action="validate")
                self.assertEqual(preview.status_code, 200)
                self.assertEqual(self._draft(preview), second)
                self.assertEqual(_revision(preview), initial)
                for revision in (_revision(preview), ""):
                    conflict = self._submit(path, query, revision, second)
                    self.assertEqual(conflict.status_code, 409)
                    self.assertIn("保存冲突", conflict.text)
                    self.assertIn("在新标签页打开最新版本", conflict.text)
                    self.assertIn(f'href="{path}?{next(iter(query))}={asset[2]}&amp;tab={asset[0]}"', conflict.text)
                    self.assertEqual(self._draft(conflict), second)
                    self.assertEqual(_revision(conflict), revision)
                    self.assertEqual({file.name: file.read_bytes() for file in target.parent.glob("*.md")}, persisted)
                self.assertTrue(initial)
                self.assertNotEqual(_revision(latest), initial)
                self.assertEqual(self._submit(path, query, _revision(latest), second).status_code, 303)
                self.assertIn("乙的待合并修改", self._draft(self.client.get(path, params=query)))

    def test_deleted_assets_keep_the_draft_without_recreating_the_file(self):
        for asset in _ASSETS:
            with self.subTest(tab=asset[0]):
                path, query, target, original = self._seed(asset)
                revision = _revision(self.client.get(path, params=query))
                target.unlink()
                response = self._submit(path, query, revision, original)
                self.assertEqual(response.status_code, 409)
                self.assertEqual(self._draft(response), original)
                self.assertEqual(_revision(response), revision)
                self.assertFalse(target.exists())

    def test_waiting_save_checks_revision_after_first_write(self):
        path, query, target, original = self._seed(_ASSETS[1])
        revision = _revision(self.client.get(path, params=query))
        first_draft = _retitle(original, "甲的并发修改")
        second_draft = _retitle(original, "乙的并发修改")

        async def overlap():
            loop = asyncio.get_running_loop()
            writing = asyncio.Event()
            waiting = asyncio.Event()
            resume = Event()
            acquire = asyncio.Lock.acquire
            write = templates.atomic_write_text
            first = None
            writer_lock = None

            async def observe_acquire(lock):
                nonlocal writer_lock
                if asyncio.current_task() is first:
                    writer_lock = lock
                elif lock is writer_lock and lock.locked():
                    waiting.set()
                return await acquire(lock)

            def pause_first_write(destination, markdown, **kwargs):
                if destination == target and "甲的并发修改" in markdown:
                    loop.call_soon_threadsafe(writing.set)
                    if not resume.wait(5):
                        raise TimeoutError("first write did not resume")
                return write(destination, markdown, **kwargs)

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=self.client.app),
                base_url=_ORIGIN, headers={**dict(self.client.headers), "origin": _ORIGIN},
            ) as client:
                async def submit(markdown):
                    return await client.post(path, data={
                        **query, "action": "save", "revision": revision, "markdown_content": markdown,
                    })

                with patch.object(asyncio.Lock, "acquire", observe_acquire), patch.object(
                    templates, "atomic_write_text", pause_first_write
                ):
                    first = asyncio.create_task(submit(first_draft))
                    lock_attempt = asyncio.create_task(waiting.wait())
                    try:
                        await asyncio.wait_for(writing.wait(), 4)
                        second = asyncio.create_task(submit(second_draft))
                        done, _ = await asyncio.wait(
                            (lock_attempt, second), timeout=4, return_when=asyncio.FIRST_COMPLETED,
                        )
                        self.assertIn(lock_attempt, done, "the second save did not wait for the first write")
                    finally:
                        resume.set()
                        lock_attempt.cancel()
                    return await asyncio.gather(first, second)

        saved, conflict = asyncio.run(overlap())
        self.assertEqual(saved.status_code, 303)
        self.assertEqual(conflict.status_code, 409)
        self.assertEqual(self._draft(conflict), second_draft)
        self.assertIn("甲的并发修改", target.read_text(encoding="utf-8"))

    def test_disk_failure_keeps_draft_and_exact_revision(self):
        path, query, target, original = self._seed(_ASSETS[1])
        revision = _revision(self.client.get(path, params=query))
        modified = _retitle(original, "暂时写不进去的修改")
        with patch("support_backend.templates.atomic_write_text", side_effect=OSError("disk full")):
            failed = self._submit(path, query, revision, modified)
        self.assertEqual(failed.status_code, 500)
        self.assertIn("草稿已保留", failed.text)
        self.assertEqual(self._draft(failed), modified)
        self.assertEqual(_revision(failed), revision)
        self.assertEqual(target.read_text(encoding="utf-8"), original)
        self.assertEqual(self._submit(path, query, _revision(failed), modified).status_code, 303)
        self.assertIn("暂时写不进去的修改", target.read_text(encoding="utf-8"))
