from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from fastapi import FastAPI
from support_backend import knowledge_config, knowledge_index, rag_pipeline, rag_pipeline_corpus
from support_backend.dashboard import create_dashboard_router
from support_backend.db import SupportStore
from support_backend.knowledge import list_tier2_source_files
from support_backend.pipeline import SupportPipeline
from support_backend.presets import PresetCatalog
from support_backend.rag_pipeline import RagPromotionManager

from tests._dashboard_rag_fixtures import _HttpsASGIClient, _PUBLIC_ORIGIN, _basic_header

def _tier2_index_process(mode, corpus_dir, index_dir, lock_attempted, ready, resume, done):
    from llama_index.core import Settings
    from llama_index.core.embeddings import MockEmbedding

    from support_backend import knowledge

    def build(**kwargs):
        return knowledge.build_tier2_index(
            corpus_dir=corpus_dir,
            index_dir=index_dir,
            **kwargs,
        )

    original_flock = knowledge_index.fcntl.flock

    def signal_flock(fd, operation):
        if lock_attempted is not None and operation == knowledge_index.fcntl.LOCK_EX:
            lock_attempted.set()
        return original_flock(fd, operation)

    try:
        with (
            patch.object(knowledge_config, "_configure_nltk_if_present"),
            patch.object(knowledge_config, "_resolve_knowledge_config", return_value=knowledge.KnowledgeApiConfig("", "", "")),
            patch.object(knowledge_config, "_build_embed_model", return_value=MockEmbedding(embed_dim=3)),
            patch.object(Settings, "_embed_model", None),
            patch.object(knowledge_index.fcntl, "flock", signal_flock),
        ):
            if mode == "rollback":
                def reject_reload(_index_dir):
                    ready.set()
                    if not resume.wait(15):
                        raise TimeoutError("reload rejection handshake")
                    return False

                try:
                    build(reload_index_fn=reject_reload)
                except knowledge.KnowledgeError as exc:
                    if exc.code != "index_reload_failed":
                        raise
                else:
                    raise AssertionError("reload rejection was ignored")
            elif mode == "publish":
                build()
            elif mode == "pause_publish":
                original_rename = Path.rename
                backup_dir = index_dir.with_name(f".{index_dir.name}.index-prev")

                def pause_after_backup(path, destination):
                    result = original_rename(path, destination)
                    if path == index_dir and destination == backup_dir:
                        ready.set()
                        if not resume.wait(15):
                            raise TimeoutError("publish pause handshake")
                    return result

                with patch.object(Path, "rename", pause_after_backup):
                    build()
            elif mode == "recover":
                ready.set()
                knowledge.recover_tier2_index(index_dir)
            else:
                raise AssertionError(f"unexpected process mode: {mode}")
    finally:
        if done is not None:
            done.set()

def _corpus_mutation_exit_before_schedule(manager, action):
    import os

    manager.trigger_index_rebuild = lambda **kwargs: os._exit(0)
    if action == "interrupt":
        with patch.object(rag_pipeline_corpus, "_atomic_create_new_text", side_effect=lambda *args, **kwargs: os._exit(0)):
            manager.create_corpus_document(
                prefix="0",
                title="崩溃后恢复规则",
                raw_markdown="---\ntitle: 崩溃后恢复规则\n---\n\n新规则内容。\n",
                actor="test",
                filename="0. 崩溃后恢复规则.md",
            )
    elif action == "create":
        manager.create_corpus_document(
            prefix="0",
            title="崩溃后恢复规则",
            raw_markdown="---\ntitle: 崩溃后恢复规则\n---\n\n新规则内容。\n",
            actor="test",
            filename="0. 崩溃后恢复规则.md",
        )
    else:
        manager.delete_dynamic_corpus_file("0. 崩溃后恢复规则.md", actor="test")

class _RagPromotionPipelineTestsSupport(unittest.TestCase):
    def _build_tier2_fixture(self, corpus_dir: Path, index_dir: Path) -> None:
        from llama_index.core import Settings
        from llama_index.core.embeddings import MockEmbedding

        from support_backend import knowledge

        with (
            patch.object(knowledge_config, "_configure_nltk_if_present"),
            patch.object(knowledge_config, "_resolve_knowledge_config", return_value=knowledge.KnowledgeApiConfig("", "", "")),
            patch.object(knowledge_config, "_build_embed_model", return_value=MockEmbedding(embed_dim=3)),
            patch.object(Settings, "_embed_model", None),
        ):
            knowledge.build_tier2_index(corpus_dir=corpus_dir, index_dir=index_dir)

    def _index_text(self, index_dir: Path) -> str:
        store = json.loads((index_dir / "docstore.json").read_text(encoding="utf-8"))
        return "\n".join(item["__data__"]["text"] for item in store["docstore/data"].values())

    def _write_generation_corpus(self, root: Path, name: str) -> Path:
        corpus_dir = root / name
        corpus_dir.mkdir(parents=True)
        (corpus_dir / "0. 进程竞态测试.md").write_text(
            f"## 借阅规则\n\n每人最多借阅 {name} 册。\n",
            encoding="utf-8",
        )
        return corpus_dir

    def _join_index_processes(self, *processes) -> None:
        started = [process for process in processes if process.pid is not None]
        for process in started:
            process.join(timeout=15)
        for process in started:
            if process.is_alive():
                process.terminate()
                process.join(timeout=5)
            self.assertEqual(process.exitcode, 0)

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        root = Path(self.tmpdir.name)
        self.corpus_dir = root / "corpus"
        self.dynamic_corpus_dir = root / "dynamic_corpus"
        self.dynamic_presets_dir = root / "presets"
        self.baseline_index_dir = root / "baseline_index"
        self.runtime_index_dir = root / "runtime_index"
        self.staged_dir = root / "articles"
        for d in (
            self.corpus_dir,
            self.dynamic_corpus_dir,
            self.dynamic_presets_dir,
            self.baseline_index_dir,
            self.staged_dir,
        ):
            d.mkdir(parents=True, exist_ok=True)

        (self.corpus_dir / "0. 常见问题.md").write_text(
            "---\ntitle: 常见问题\nsource: https://www.lib.stu.edu.cn/faq\n---\n\n## 借阅\n\n最多借 20 册。\n",
            encoding="utf-8",
        )
        (self.corpus_dir / "1. 开馆时间.md").write_text(
            "---\nid: opening-hours\ntitle: 开馆时间\naliases:\n  - 几点开门\n---\n\n8:00-22:30。\n",
            encoding="utf-8",
        )

        self.build_calls: list[tuple[Path, Path, Path | None]] = []
        self.reload_calls: list[Path] = []

        def fake_build_index(*, corpus_dir: Path, index_dir: Path, dynamic_corpus_dir: Path | None = None):
            self.build_calls.append((Path(corpus_dir), Path(index_dir), Path(dynamic_corpus_dir) if dynamic_corpus_dir else None))
            files = list_tier2_source_files(corpus_dir, dynamic_corpus_dir=dynamic_corpus_dir)
            index_dir.mkdir(parents=True, exist_ok=True)
            nodes = {}
            for idx, fpath in enumerate(files, start=1):
                nodes[f"n-{idx}"] = {
                    "__data__": {
                        "id_": f"n-{idx}",
                        "text": fpath.read_text(encoding="utf-8"),
                        "metadata": {
                            "doc_title": fpath.stem,
                            "file_name": fpath.name,
                            "source": "https://www.lib.stu.edu.cn/test",
                            "header_path": f"/{fpath.stem}/",
                            "section_title": fpath.stem,
                        },
                    }
                }
            (index_dir / "docstore.json").write_text(
                json.dumps({"docstore/data": nodes}, ensure_ascii=False),
                encoding="utf-8",
            )
            return len(files), len(nodes)

        def fake_reload_index(target_dir: Path) -> bool:
            self.reload_calls.append(Path(target_dir))
            return True

        self.store = SupportStore(root / "support.db")
        self.pipeline = SupportPipeline(self.store)
        self.manager = RagPromotionManager(
            corpus_dir=self.corpus_dir,
            dynamic_corpus_dir=self.dynamic_corpus_dir,
            runtime_index_dir=self.runtime_index_dir,
            staged_dir=self.staged_dir,
            build_index_fn=fake_build_index,
            reload_index_fn=fake_reload_index,
        )

        self.app = FastAPI()
        self.app.state.support_pipeline = self.pipeline
        self.app.state.support_responder = SimpleNamespace(
            corpus_dir=self.corpus_dir,
            dynamic_corpus_dir=self.dynamic_corpus_dir,
            dynamic_presets_dir=self.dynamic_presets_dir,
            runtime_index_dir=self.runtime_index_dir,
            preset_catalog=PresetCatalog.from_corpus_dirs(self.corpus_dir, self.dynamic_presets_dir),
            knowledge_responder=SimpleNamespace(index_dir=self.baseline_index_dir),
            reload_knowledge_index=fake_reload_index,
        )
        self.app.state.article_store = SimpleNamespace(root_dir=self.staged_dir)
        self.app.state.rag_promotion_manager = self.manager
        self.app.include_router(
            create_dashboard_router(
                admin_password="admin-long-password",
                librarian_password="librarian-long-password",
                public_origin=_PUBLIC_ORIGIN,
            )
        )
        self.client = _HttpsASGIClient(self.app)
        self.admin_headers = {
            "authorization": _basic_header("admin", "admin-long-password"),
            "origin": _PUBLIC_ORIGIN,
            "content-type": "application/x-www-form-urlencoded",
        }

    def tearDown(self):
        self.manager.wait_for_idle(timeout=5.0)
        self.store.close()
        self.tmpdir.cleanup()
