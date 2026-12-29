"""Tier 2 vector index construction and crash-safe publication."""

from __future__ import annotations

from contextlib import contextmanager
import fcntl
import os
from pathlib import Path
import re
import shutil
import tempfile
import threading
from typing import Callable, Iterator, Mapping

from . import knowledge_config as _knowledge_config
from .asset_restore import fsync_asset_directory
from .knowledge_corpus import (
    DEFAULT_CHUNK_OVERLAP,
    DEFAULT_CHUNK_SIZE,
    DEFAULT_RAG_TIMEOUT_SECONDS,
    KnowledgeError,
    build_chunks_from_corpus,
)
from .llm_client import UnifiedModelRouter
from .shared import atomic_write_text

_INDEX_SWAP_LOCK = threading.RLock()
_INDEX_LOCK_STATE = threading.local()
_LEGACY_INDEX_BACKUP = re.compile(r"\.index-prev-\d+-\d+")
_INDEX_RESTORE_GENERATION_FILE = ".corpus-restore-generation"
@contextmanager
def _lock_index_parent(index_dir: Path) -> Iterator[bool]:
    # The parent inode survives both renames and can be locked on a read-only mount.
    with _INDEX_SWAP_LOCK:
        held = getattr(_INDEX_LOCK_STATE, "parents", None)
        if held is None:
            held = _INDEX_LOCK_STATE.parents = {}
        key = os.path.abspath(index_dir.parent)
        if key in held:
            held[key] += 1
            try:
                yield True
            finally:
                held[key] -= 1
            return

        try:
            fd = os.open(index_dir.parent, os.O_RDONLY | os.O_DIRECTORY)
        except FileNotFoundError:
            yield False
            return
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            held[key] = 1
            try:
                yield True
            finally:
                del held[key]
        finally:
            os.close(fd)
def _index_backup_dir(index_dir: Path) -> Path:
    return index_dir.with_name(f".{index_dir.name}.index-prev")
def _recover_tier2_index(index_dir: Path, *, allow_legacy_backup: bool = False) -> None:
    if index_dir.exists() or index_dir.is_symlink():
        return
    backup_dir = _index_backup_dir(index_dir)
    if backup_dir.is_dir() and not backup_dir.is_symlink():
        backup_dir.rename(index_dir)
    elif allow_legacy_backup:
        # Older backups omit the target name. Only the configured runtime index can claim them.
        candidates = (
            path for path in index_dir.parent.glob(".index-prev-*-*")
            if _LEGACY_INDEX_BACKUP.fullmatch(path.name)
            and not path.is_symlink()
            and (path / "docstore.json").is_file()
            and (path / "graph_store.json").is_file()
            and (path / "index_store.json").is_file()
            and (path / "default__vector_store.json").is_file()
        )
        legacy_backup = max(candidates, key=lambda path: path.stat().st_ctime_ns, default=None)
        if legacy_backup is not None:
            legacy_backup.rename(index_dir)
def recover_tier2_index(index_dir: Path, *, allow_legacy_backup: bool = False) -> None:
    """Restore the previous directory if publication stopped between renames."""
    with _lock_index_parent(index_dir) as locked:
        if locked:
            _recover_tier2_index(index_dir, allow_legacy_backup=allow_legacy_backup)
def tier2_index_restore_generation(index_dir: Path) -> int | None:
    try:
        generation = int((Path(index_dir) / _INDEX_RESTORE_GENERATION_FILE).read_text(encoding="ascii"))
    except (OSError, UnicodeError, ValueError):
        return None
    return generation if generation != 0 else None
@contextmanager
def _read_tier2_index(index_dir: Path) -> Iterator[None]:
    with _lock_index_parent(index_dir) as locked:
        if locked:
            _recover_tier2_index(index_dir)
        if not locked or not index_dir.is_dir() or not any(index_dir.iterdir()):
            raise KnowledgeError("index_missing", f"Tier 2 索引目录为空或不存在：{index_dir}")
        yield
def build_tier2_index(
    *,
    corpus_dir: Path,
    index_dir: Path,
    dynamic_corpus_dir: Path | None = None,
    env: Mapping[str, str] | None = None,
    model_router: UnifiedModelRouter | None = None,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
    chunk_overlap: int = DEFAULT_CHUNK_OVERLAP,
    reload_index_fn: Callable[[Path], bool] | None = None,
    restore_generation: int | None = None,
) -> tuple[int, int]:
    """Build and persist the `0.`-only vector index using section + paragraph chunks."""
    index_path = Path(index_dir)
    recover_tier2_index(index_path)
    env_map = os.environ if env is None else env
    config = _knowledge_config._resolve_knowledge_config(env_map, model_router=model_router, require_llm=False)
    _knowledge_config._configure_nltk_if_present()
    try:
        previews = build_chunks_from_corpus(
            corpus_dir,
            dynamic_corpus_dir=dynamic_corpus_dir,
            chunk_size=chunk_size,
            chunk_overlap=chunk_overlap,
            require_llamaindex=True,
        )
    except KnowledgeError as exc:
        if exc.code != "corpus_empty":
            raise
        # Publish an empty index when the last Tier 2 document is removed.
        previews = []
    else:
        if not previews:
            raise KnowledgeError("corpus_empty", "未从 `0.` 资料生成任何文本块")

    from llama_index.core import StorageContext, VectorStoreIndex
    from llama_index.core.schema import TextNode
    from llama_index.core.storage.docstore import SimpleDocumentStore
    from llama_index.core.vector_stores import SimpleVectorStore

    embed_model = _knowledge_config._build_embed_model(
        config,
        model_router=model_router,
        timeout_seconds=DEFAULT_RAG_TIMEOUT_SECONDS,
    )
    embed_http_client = _knowledge_config._extract_legacy_http_client(embed_model)
    nodes = [
        TextNode(
            text=item.text,
            metadata=item.metadata_dict(),
            excluded_embed_metadata_keys=["source", "header_path"],
            excluded_llm_metadata_keys=["source", "file_name"],
        )
        for item in previews
    ]
    index_path.parent.mkdir(parents=True, exist_ok=True)
    stage_dir = Path(tempfile.mkdtemp(prefix=".index-stage-", dir=str(index_path.parent)))
    backup_dir = _index_backup_dir(index_path)
    try:
        # Keep empty indexes distinguishable from a corrupt docstore in monitoring.
        docstore = SimpleDocumentStore.from_dict({"docstore/data": {}}) if not nodes else None
        storage_context = StorageContext.from_defaults(docstore=docstore, vector_store=SimpleVectorStore())
        index = VectorStoreIndex(
            nodes,
            storage_context=storage_context,
            embed_model=embed_model,
            show_progress=False,
        )
        index.storage_context.persist(persist_dir=str(stage_dir))
        if restore_generation is not None:
            if type(restore_generation) is not int or restore_generation == 0:
                raise ValueError("invalid_corpus_index_generation")
            atomic_write_text(stage_dir / _INDEX_RESTORE_GENERATION_FILE, f"{restore_generation}\n")
            fsync_asset_directory(stage_dir)
        with _lock_index_parent(index_path) as locked:
            if not locked:
                raise FileNotFoundError(index_path.parent)
            backed_up = False
            published = False
            try:
                _recover_tier2_index(index_path)
                if index_path.exists():
                    if backup_dir.exists():
                        shutil.rmtree(backup_dir)
                    index_path.rename(backup_dir)
                    backed_up = True
                stage_dir.rename(index_path)
                published = True
                if reload_index_fn is not None and reload_index_fn(index_path) is False:
                    raise KnowledgeError(
                        "index_reload_failed",
                        "向量索引已重建，但热加载到在线检索器失败，请检查索引目录与 Embedding 配置",
                    )
            except Exception:
                if backed_up:
                    try:
                        if published:
                            index_path.rename(stage_dir)
                        backup_dir.rename(index_path)
                    except OSError:
                        pass
                raise
            else:
                if backed_up:
                    shutil.rmtree(backup_dir, ignore_errors=True)
    finally:
        shutil.rmtree(stage_dir, ignore_errors=True)
        _knowledge_config._close_http_client_quietly(embed_http_client)

    doc_files = len({item.file_name for item in previews})
    return doc_files, len(nodes)
