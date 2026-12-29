"""Fault tests for resuming an index rebuild after a corpus restore."""

from __future__ import annotations

import asyncio
from contextlib import closing
import io
import os
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from fastapi import FastAPI
import httpx
from llama_index.core import Settings
from llama_index.core.embeddings import MockEmbedding

import relay_receiver
from support_backend import knowledge, knowledge_config, rag_pipeline
from support_backend.asset_restore import stage_asset_restore
from support_backend.dashboard import create_dashboard_router
from support_backend.dashboard_backup import build_history_backup_zip
from support_backend.db import SupportStore
from support_backend.filters import FilterDecision
from support_backend.responder import SupportResponder
from tests.test_dashboard import _basic_auth
from tests.test_history_restore_transaction import _write_asset_manifest


_OLD_TEXT = "旧资料最多借阅二十册。"
_OLD_PHONE = "0754-00000000"
_FIRST_TEXT = "首份备份最多借阅三十册。"
_SECOND_TEXT = "次份备份最多借阅四十册。"
_NEW_FILE = "0. 备份借阅规则.md"
_ORIGIN = "https://dashboard.example"
_PASSWORD = "admin-test-password"


def _markdown(text: str) -> str:
    return f"## 借阅规则\n\n{text}\n"


class CorpusRestoreIndexResumeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db = self.root / "support.sqlite"
        self.archive_db = self.root / "archive.sqlite"
        self.static_corpus = self.root / "static-corpus"
        self.corpus = self.root / "corpus"
        self.index = self.root / "index_v2"
        self.static_corpus.mkdir()
        self.corpus.mkdir()
        (self.corpus / "0. 已移除借阅规则.md").write_text(
            f"{_markdown(_OLD_TEXT)}\n## 联系方式\n\n- 服务台(东海岸)电话：{_OLD_PHONE}\n",
            encoding="utf-8",
        )
        self.enterContext(patch.multiple(
            relay_receiver,
            _LOG_PATH=self.root / "relay.jsonl",
            _SUPPORT_DB_PATH_RAW=str(self.db),
            _SUPPORT_CORPUS_DIR_RAW=str(self.static_corpus),
            _SUPPORT_ARTICLES_DIR_RAW=str(self.root / "articles"),
            _SUPPORT_MEDIA_DIR_RAW=str(self.root / "media"),
            _SUPPORT_STAFF_FEEDBACK_MEDIA_DIR_RAW=str(self.root / "staff-media"),
            _SUPPORT_INDEX_DIR_RAW=str(self.root / "baseline-index"),
            _SUPPORT_TIER2_ENABLED=True,
            _SUPPORT_MONITOR_ENABLED=False,
            _SUPPORT_AUTO_REPLY_ENABLED=False,
            _INGEST_TOKEN="test-ingest",
            _APP_ID="",
            _APP_SECRET="",
        ))
        self.enterContext(patch.dict(os.environ, {"SUPPORT_SEED_ASSETS_DIR": str(self.root / "empty-seed")}, clear=True))
        self.enterContext(patch.object(knowledge_config, "_configure_nltk_if_present"))
        self.enterContext(patch.object(
            knowledge_config, "_resolve_knowledge_config", return_value=knowledge.KnowledgeApiConfig("", "", ""),
        ))
        self.enterContext(patch.object(knowledge_config, "_build_embed_model", return_value=MockEmbedding(embed_dim=3)))
        self.enterContext(patch.object(Settings, "_embed_model", None))
        with SupportStore(self.root / "archive-source.sqlite") as source:
            source.export_sqlite_backup(self.archive_db)
        knowledge.build_tier2_index(corpus_dir=self.static_corpus, dynamic_corpus_dir=self.corpus, index_dir=self.index)

    def _app(self) -> FastAPI:
        app = FastAPI()
        app.include_router(create_dashboard_router(admin_password=_PASSWORD, public_origin=_ORIGIN))
        return app

    async def _restore(self, app: FastAPI, text: str, *, expected_result: str = "history-restored") -> None:
        stream = io.BytesIO()
        with ZipFile(stream, "w") as archive:
            archive.write(self.archive_db, "support.sqlite")
            archive.writestr(f"assets/corpus/{_NEW_FILE}", _markdown(text))
            _write_asset_manifest(archive)
        await self._upload_restore(app, stream.getvalue(), expected_result=expected_result)

    async def _upload_restore(self, app: FastAPI, backup: bytes, *, expected_result: str = "history-restored") -> None:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=_ORIGIN) as client:
            response = await client.post(
                "/dashboard/admin/history/restore",
                headers={"authorization": _basic_auth("admin", _PASSWORD), "origin": _ORIGIN},
                data={"confirm": "yes", "restore_assets": "yes"},
                files={"backup_file": ("history.zip", backup, "application/zip")},
            )
        self.assertEqual(response.status_code, 303)
        self.assertIn(f"result={expected_result}", response.headers["location"])

    async def _wait_for_index(self, app: FastAPI) -> str:
        result = await asyncio.to_thread(app.state.rag_promotion_manager.wait_for_idle, 5.0)
        self.assertNotEqual(result.state, "running", "index worker did not finish")
        return result.state

    def _assert_live_index(self, app: FastAPI, expected: str, removed: str) -> None:
        responder = app.state.support_responder.knowledge_responder
        self.assertIsNotNone(responder, "Tier 2 did not load an index")
        entries = responder._index.docstore.docs.values()
        content = "\n".join(entry.get_content() for entry in entries)
        self.assertIn(expected, content)
        self.assertNotIn(removed, content)

    def _assert_no_pending_rebuild(self) -> None:
        request = self.db.with_name(f".{self.db.name}.corpus-index-request")
        self.assertFalse(request.exists(), f"unfinished index request: {request.read_text() if request.exists() else ''}")

    async def test_restore_explicitly_empty_corpus_clears_live_and_persisted_answers(self) -> None:
        with SupportStore(self.archive_db) as source:
            backup, *_ = build_history_backup_zip(
                source, relay_store=None, operator="admin", now_epoch=source.now(),
                include_assets=True, asset_dirs={"corpus": self.static_corpus},
            )
        question = "东海岸校区服务台电话是多少？"
        app = self._app()
        async with relay_receiver._lifespan(app):
            responder = app.state.support_responder
            self.assertIn(_OLD_PHONE, responder.knowledge_responder.query(question).reply_text)
            await self._upload_restore(app, backup)
            self.assertEqual(await self._wait_for_index(app), "succeeded")
            status = app.state.rag_promotion_manager.get_rebuild_status()
            self.assertEqual((status.doc_count, status.chunk_count), (0, 0))
            self._assert_no_pending_rebuild()
            self.assertEqual(responder.knowledge_responder.query(question).outcome, "unsupported")

        restarted = self._app()
        async with relay_receiver._lifespan(restarted):
            self.assertEqual(await self._wait_for_index(restarted), "idle")
            responder = restarted.state.support_responder
            self.assertEqual(responder.knowledge_responder.query(question).outcome, "unsupported")

    async def test_online_restore_is_retried_after_publication_failure(self) -> None:
        rename = Path.rename

        def fail_publish(source: Path, target: Path) -> Path:
            if target == self.index and source.name.startswith(".index-stage-"):
                raise OSError("index publication interrupted")
            return rename(source, target)

        app = self._app()
        async with relay_receiver._lifespan(app):
            with patch.object(Path, "rename", fail_publish):
                await self._restore(app, _FIRST_TEXT)
                self.assertEqual(await self._wait_for_index(app), "failed")
            self._assert_live_index(app, _OLD_TEXT, _FIRST_TEXT)
        self.assertEqual((self.corpus / _NEW_FILE).read_text(), _markdown(_FIRST_TEXT))

        app = self._app()
        async with relay_receiver._lifespan(app):
            await self._wait_for_index(app)
            self._assert_live_index(app, _FIRST_TEXT, _OLD_TEXT)
            self._assert_no_pending_rebuild()

    async def test_replayed_corpus_is_retried_if_startup_stops_before_scheduling(self) -> None:
        categories = {"corpus": {_NEW_FILE: _markdown(_FIRST_TEXT)}}
        targets = {"corpus": self.corpus}
        with SupportStore(self.db) as store:
            stage_asset_restore(
                self.db, store.maintenance_epoch + 1, categories, None, targets, max_bytes=1024, max_files=10,
            )
            store.restore_from_sqlite(self.archive_db)

        with (
            patch.object(relay_receiver, "migrate_runtime_assets", side_effect=SystemExit),
            self.assertRaises(SystemExit),
        ):
            async with relay_receiver._lifespan(self._app()):
                self.fail("startup continued past the interruption")
        self.assertEqual((self.corpus / _NEW_FILE).read_text(), _markdown(_FIRST_TEXT))

        app = self._app()
        async with relay_receiver._lifespan(app):
            await self._wait_for_index(app)
            self._assert_live_index(app, _FIRST_TEXT, _OLD_TEXT)
            self._assert_no_pending_rebuild()

    async def test_restart_reuses_index_published_before_worker_exit(self) -> None:
        reload_index = SupportResponder.reload_knowledge_index

        def exit_after_reload(responder: SupportResponder, index_dir: Path) -> bool:
            if reload_index(responder, index_dir):
                raise SystemExit
            return False

        app = self._app()
        with patch.object(SupportResponder, "reload_knowledge_index", exit_after_reload):
            async with relay_receiver._lifespan(app):
                await self._restore(app, _FIRST_TEXT)
                self.assertEqual(await self._wait_for_index(app), "failed")
                self._assert_live_index(app, _FIRST_TEXT, _OLD_TEXT)

        with patch.object(rag_pipeline, "build_tier2_index", side_effect=OSError("embedding service offline")) as build:
            for _ in range(2):
                app = self._app()
                async with relay_receiver._lifespan(app):
                    await self._wait_for_index(app)
                    self._assert_live_index(app, _FIRST_TEXT, _OLD_TEXT)
                    self._assert_no_pending_rebuild()
            build.assert_not_called()

    async def test_compensated_online_restore_rebuilds_index_from_rolled_back_corpus(self) -> None:
        app = self._app()

        async with relay_receiver._lifespan(app):
            def fail_restore_finish(_epoch: int) -> None:
                raise OSError("simulated post-commit restore failure")

            app.state.relay_store.finish_history_restore = fail_restore_finish
            await self._restore(app, _FIRST_TEXT, expected_result="history-restore-failed")
            status = await self._wait_for_index(app)
            self.assertEqual(
                status, "succeeded",
                f"pending={(self.root / '.support.sqlite.corpus-index-request').read_text() if (self.root / '.support.sqlite.corpus-index-request').exists() else None}",
            )
            self._assert_live_index(app, _OLD_TEXT, _FIRST_TEXT)
            self._assert_no_pending_rebuild()

    async def test_cancelled_restore_still_rebuilds_live_index(self) -> None:
        msg_id, content = "backup-message", "备份中的读者消息"
        with SupportStore(self.root / "archive-source.sqlite") as source:
            source.ingest_event(
                {"to_user": "library", "from_user": "reader", "msg_type": "text", "msg_id": msg_id, "content": content},
                FilterDecision(category="greeting", reason="test", normalized_text=content),
            )
            source.export_sqlite_backup(self.archive_db)

        loop = asyncio.get_running_loop()
        ready_to_finish = asyncio.Event()
        allow_finish = threading.Event()
        app = self._app()
        async with relay_receiver._lifespan(app):
            self._assert_live_index(app, _OLD_TEXT, _FIRST_TEXT)
            relay_store = app.state.relay_store
            finish_restore = relay_store.finish_history_restore

            def pause_before_finish(epoch: int) -> None:
                loop.call_soon_threadsafe(ready_to_finish.set)
                if not allow_finish.wait(5.0):
                    raise TimeoutError("test did not release the restore worker")
                finish_restore(epoch)

            with patch.object(relay_store, "finish_history_restore", pause_before_finish):
                restore = asyncio.create_task(self._restore(app, _FIRST_TEXT))
                try:
                    await asyncio.wait_for(ready_to_finish.wait(), timeout=5.0)
                    for _ in range(2):
                        restore.cancel()
                        # Let the request process each cancellation before sending another.
                        turn = asyncio.Event()
                        loop.call_soon(turn.set)
                        await asyncio.wait_for(turn.wait(), timeout=5.0)
                        self.assertFalse(restore.done(), "request stopped before the worker finished")
                finally:
                    allow_finish.set()
                    with self.assertRaises(asyncio.CancelledError):
                        await asyncio.wait_for(restore, timeout=5.0)

            rebuild_state = app.state.rag_promotion_manager.get_rebuild_status().state
            self.assertEqual((self.corpus / _NEW_FILE).read_text(encoding="utf-8"), _markdown(_FIRST_TEXT))
            with closing(sqlite3.connect(f"{self.db.as_uri()}?mode=ro", uri=True)) as restored:
                saved = restored.execute("SELECT content FROM inbound_events WHERE msg_id = ?", (msg_id,)).fetchone()
            self.assertEqual(saved, (content,))
            self.assertIn(rebuild_state, ("running", "succeeded"))
            self.assertEqual(await self._wait_for_index(app), "succeeded")
            self._assert_live_index(app, _FIRST_TEXT, _OLD_TEXT)
            self._assert_no_pending_rebuild()

    async def test_older_worker_cannot_acknowledge_newer_restore(self) -> None:
        rename = Path.rename
        first_publishing = threading.Event()
        finish_first = threading.Event()

        def interrupt_second_publish(source: Path, target: Path) -> Path:
            if target == self.index and source.name.startswith(".index-stage-"):
                if first_publishing.is_set():
                    raise OSError("newer index publication interrupted")
                first_publishing.set()
                if not finish_first.wait(5.0):
                    raise TimeoutError("second restore did not finish")
            return rename(source, target)

        app = self._app()
        async with relay_receiver._lifespan(app):
            with patch.object(Path, "rename", interrupt_second_publish):
                try:
                    await self._restore(app, _FIRST_TEXT)
                    self.assertTrue(await asyncio.to_thread(first_publishing.wait, 5.0))
                    await self._restore(app, _SECOND_TEXT)
                finally:
                    finish_first.set()
                    self.assertEqual(await self._wait_for_index(app), "failed")
            self._assert_live_index(app, _FIRST_TEXT, _SECOND_TEXT)
        self.assertEqual((self.corpus / _NEW_FILE).read_text(), _markdown(_SECOND_TEXT))

        app = self._app()
        async with relay_receiver._lifespan(app):
            await self._wait_for_index(app)
            self._assert_live_index(app, _SECOND_TEXT, _FIRST_TEXT)
            self._assert_no_pending_rebuild()
