"""Tier 2 knowledge base builder and citation-verified RAG responder for `0.` corpus docs."""

from __future__ import annotations

import argparse
from contextlib import contextmanager
from dataclasses import dataclass
import errno
import fcntl
import json
import logging
import math
import os
from pathlib import Path
import re
import shutil
import stat
import tempfile
import threading
import unicodedata
from typing import Any, Callable, Iterator, Mapping, Sequence

from .asset_restore import fsync_asset_directory
from .assets_migration import resolve_active_corpus_dirs
from .campus import campus_from_text
from .llm_client import ModelRouterError, UnifiedModelRouter, _safe_exc_code
from .model_config import CHAT_COMPATIBLE_PROTOCOLS, ModelRegistry, SLOT_RAG_EMBEDDING, SLOT_TIER2_RAG_CHAT
from .presets import split_frontmatter
from .runtime_logs import log_debug, log_warning
from .shared import atomic_write_text, build_ssrf_safe_httpx_client, extract_json_object, load_env_map, validate_http_base_url

_LOGGER = logging.getLogger("uvicorn.error")

DEFAULT_CHUNK_SIZE = 512
DEFAULT_CHUNK_OVERLAP = 80
DEFAULT_TOP_K = 4
DEFAULT_MIN_SCORE = 0.2
DEFAULT_LONG_ANSWER_CHARS = 220
DEFAULT_RAG_TIMEOUT_SECONDS = 25.0

_HEADING_LINE_RE = re.compile(r"^#{1,6}[ \t]+(.+?)[ \t]*$")
_MARKDOWN_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]*\)")
_RAW_URL_RE = re.compile(r"(?:https?://|www\.)[A-Za-z0-9._~:/?#\[\]@!$&'+,;=%-]+", re.IGNORECASE)


class KnowledgeError(RuntimeError):
    """Safe domain error for Tier 2 indexing or RAG querying without leaking credentials."""

    def __init__(self, code: str, message: str, *, detail_code: str = "") -> None:
        self.code = code
        self.message = message
        self.detail_code = (detail_code or "").strip()
        super().__init__(f"[{self.full_code}] {message}")

    @property
    def full_code(self) -> str:
        if self.detail_code and self.detail_code != self.code:
            return f"{self.code}:{self.detail_code}"
        return self.code


@dataclass(frozen=True, slots=True)
class KnowledgeApiConfig:
    embedding_api_base: str
    embedding_api_key: str
    embedding_model: str
    llm_api_base: str | None = None
    llm_api_key: str | None = None
    llm_model: str | None = None
    use_router_embedding: bool = False
    embed_signature: tuple[tuple[str, str, str, str], ...] = ()
    allow_private: bool | None = None


@dataclass(frozen=True, slots=True)
class ChunkPreview:
    """Plain-Python representation of a `0.` corpus chunk with citation metadata."""

    text: str
    doc_title: str
    file_name: str
    source_url: str
    header_path: str
    section_title: str

    def metadata_dict(self) -> dict[str, str]:
        return {
            "doc_title": self.doc_title,
            "file_name": self.file_name,
            "source": self.source_url,
            "header_path": self.header_path,
            "section_title": self.section_title,
        }


@dataclass(frozen=True, slots=True)
class Tier2Result:
    """Structured result emitted by Tier 2 public-source search."""

    outcome: str  # answered | need_clarify | staff_action | unsupported
    reply_text: str = ""
    short_conclusion: str = ""
    is_long_formatted: bool = False
    source_url: str = ""
    section_title: str = ""
    header_path: str = ""
    clarify_question: str = ""
    staff_reason: str = ""
    source_file_name: str | None = None


_CONTACT_QUESTION_RE = re.compile(
    r"^(?:请问|想问|想知道)?(?:图书馆)?"
    r"(?:(?:桑浦山|东海岸)(?:校区|馆区)?|(?:两|两个)校区)?(?:图书馆)?(?:的)?"
    r"服务台(?:的)?(?:电话|联系电话|联系方式|联系号码|号码)"
    r"(?:分别)?(?:是多少|是什么|有吗|多少|怎么查)?[？?。！!]*$"
)
_CONTACT_LINE_RE = re.compile(
    r"^\s*[-*]?\s*服务台\((桑浦山|东海岸)(?:校区|馆区)?\)电话\s*[:：]\s*"
    r"(\+?\d[\d \-]{5,}\d)\s*$"
)


def is_campus_contact_question(text: str) -> bool:
    normalized = re.sub(r"\s+", "", unicodedata.normalize("NFKC", text))
    return bool(_CONTACT_QUESTION_RE.fullmatch(normalized))


def _campus_contact_answer(question: str, selected: Sequence[Any]) -> Tier2Result:
    requested = campus_from_text(question)
    needed = ("桑浦山",) if requested == "sangpushan" else ("东海岸",) if requested == "east_coast" else ("桑浦山", "东海岸")
    numbers: dict[str, dict[str, str]] = {campus: {} for campus in needed}
    for item in selected:
        node = getattr(item, "node", item)
        for line in unicodedata.normalize("NFKC", node.get_content()).splitlines():
            match = _CONTACT_LINE_RE.fullmatch(line)
            if match and match.group(1) in numbers:
                number = match.group(2).strip()
                key = re.sub(r"[ -]", "", number)
                numbers[match.group(1)][key] = number
    if any(len(numbers[campus]) != 1 for campus in needed):
        return Tier2Result(outcome="unsupported")
    answer = "\n".join(f"{campus}校区服务台：{next(iter(numbers[campus].values()))}" for campus in needed)
    return Tier2Result(outcome="answered", reply_text=answer, short_conclusion=answer)


def strip_model_urls(text: str) -> str:
    cleaned = _MARKDOWN_LINK_RE.sub(r"\1", text)
    return _RAW_URL_RE.sub("[链接已核对省略]", cleaned).strip()


@contextmanager
def _open_corpus_directory(path: Path, *, create: bool = False) -> Iterator[int]:
    """Pin a directory without following symlinks in any path component."""
    root, *parts = path.absolute().parts
    directory_flags = os.O_DIRECTORY | os.O_NOFOLLOW
    traverse_flags = directory_flags | getattr(os, "O_PATH", os.O_RDONLY)
    fd = os.open(root, traverse_flags if parts else directory_flags)
    try:
        for index, part in enumerate(parts):
            flags = traverse_flags if index < len(parts) - 1 else directory_flags
            try:
                child_fd = os.open(part, flags, dir_fd=fd)
            except FileNotFoundError:
                if not create:
                    raise
                try:
                    os.mkdir(part, dir_fd=fd)
                except FileExistsError:
                    pass
                child_fd = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child_fd
        yield fd
    finally:
        os.close(fd)


def _open_corpus_file(
    directory_fd: int, name: str, flags: int = os.O_RDONLY, mode: int = 0o644,
) -> int | None:
    # Nonblocking open avoids hanging if a regular file was replaced with a FIFO.
    try:
        fd = os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK, mode, dir_fd=directory_fd)
    except OSError as exc:
        if exc.errno in {errno.ENOENT, errno.ELOOP}:
            return None
        raise
    if stat.S_ISREG(os.fstat(fd).st_mode):
        return fd
    os.close(fd)
    return None


def list_tier2_source_files(
    corpus_dir: Path,
    dynamic_corpus_dir: Path | None = None,
) -> list[Path]:
    """Return strictly `0.`-prefixed Markdown/text files across static + optional dynamic corpus dirs."""
    corpus_path = Path(corpus_dir)
    dyn_path = Path(dynamic_corpus_dir) if dynamic_corpus_dir is not None else None
    by_name: dict[str, Path] = {}
    seen_dirs: set[tuple[int, int]] = set()
    for directory in (corpus_path, dyn_path):
        if directory is None:
            continue
        try:
            with _open_corpus_directory(directory) as directory_fd:
                info = os.fstat(directory_fd)
                identity = (info.st_dev, info.st_ino)
                if identity in seen_dirs:
                    continue
                seen_dirs.add(identity)
                with os.scandir(directory_fd) as entries:
                    for entry in entries:
                        path = directory / entry.name
                        if (
                            not path.name.startswith("0.")
                            or path.suffix.lower() not in {".md", ".txt"}
                        ):
                            continue
                        if entry.is_symlink():
                            raise KnowledgeError(
                                "corpus_symlink", f"Tier 2 语料不能是符号链接：{path}"
                            )
                        if entry.is_file(follow_symlinks=False):
                            by_name[path.name] = path
        except (FileNotFoundError, NotADirectoryError):
            continue
    if not by_name:
        if not seen_dirs:
            raise KnowledgeError("corpus_missing", f"语料目录不存在：{corpus_path}")
        raise KnowledgeError("corpus_empty", f"语料目录中没有 `0.` 开头的公开资料：{corpus_path}")
    return [by_name[name] for name in sorted(by_name)]


def _complete_header_path(ancestor_path: str, current_heading: str) -> str:
    base = ancestor_path.strip() or "/"
    if not base.startswith("/"):
        base = "/" + base
    if not base.endswith("/"):
        base = base + "/"
    if not current_heading:
        return base
    return f"{base}{current_heading}/"


def _extract_heading_and_path(section_text: str, ancestor_path: str, fallback_title: str) -> tuple[str, str]:
    first_line = section_text.lstrip().splitlines()[0] if section_text.strip() else ""
    match = _HEADING_LINE_RE.match(first_line)
    if match is not None:
        current = match.group(1).strip()
        return current, _complete_header_path(ancestor_path, current)
    clean_fallback = fallback_title.strip() or "正文"
    return clean_fallback, _complete_header_path(ancestor_path, "")


def _split_paragraphs_bounded(text: str, max_chars: int = 1200, overlap_chars: int = 150) -> list[str]:
    """Fallback paragraph splitter matching `\n\n` boundaries when LlamaIndex is unavailable."""
    paragraphs = [p.strip() for p in re.split(r"\n[ \t]*\n+", text.strip()) if p.strip()]
    if not paragraphs:
        return []
    chunks: list[str] = []
    current = ""
    for para in paragraphs:
        candidate = f"{current}\n\n{para}" if current else para
        if len(candidate) <= max_chars:
            current = candidate
            continue
        if current:
            chunks.append(current)
            tail = current[-overlap_chars:].strip() if overlap_chars > 0 and len(current) > overlap_chars else ""
            current = f"{tail}\n\n{para}".strip() if tail and len(para) < max_chars else para
        else:
            current = para
        while len(current) > max_chars:
            chunks.append(current[:max_chars])
            step = max(1, max_chars - overlap_chars)
            current = current[step:].strip()
    if current:
        chunks.append(current)
    return chunks


def _chunk_sections_pure_python(body: str, *, doc_title: str, file_name: str, source_url: str) -> list[ChunkPreview]:
    """Fallback Markdown heading + paragraph chunker matching design semantics without LlamaIndex."""
    sections: list[tuple[str, str]] = []
    stack: list[tuple[int, str]] = []
    current_ancestor = "/"
    buffer: list[str] = []

    def flush() -> None:
        joined = "\n".join(buffer).strip()
        if joined:
            sections.append((current_ancestor, joined))

    for line in body.splitlines():
        m = re.match(r"^(#{1,6})[ \t]+(.+?)[ \t]*$", line)
        if m is not None:
            flush()
            buffer.clear()
            level = len(m.group(1))
            title = m.group(2).strip()
            while stack and stack[-1][0] >= level:
                stack.pop()
            current_ancestor = "/" + "/".join(t for _, t in stack) + ("/" if stack else "")
            stack.append((level, title))
            buffer.append(line)
        else:
            buffer.append(line)
    flush()

    previews: list[ChunkPreview] = []
    for ancestor, section_text in sections:
        sec_title, full_path = _extract_heading_and_path(section_text, ancestor, doc_title)
        for piece in _split_paragraphs_bounded(section_text):
            previews.append(
                ChunkPreview(
                    text=piece,
                    doc_title=doc_title,
                    file_name=file_name,
                    source_url=source_url,
                    header_path=full_path,
                    section_title=sec_title,
                )
            )
    return previews


def build_chunks_from_corpus(
    corpus_dir: Path,
    *,
    dynamic_corpus_dir: Path | None = None,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
    chunk_overlap: int = DEFAULT_CHUNK_OVERLAP,
    require_llamaindex: bool = False,
) -> list[ChunkPreview]:
    """Parse ONLY `0.` corpus docs: extract YAML `source`, strip frontmatter, split by section & `\n\n`."""
    files = list_tier2_source_files(corpus_dir, dynamic_corpus_dir=dynamic_corpus_dir)

    try:
        from llama_index.core import Document
        from llama_index.core.node_parser import MarkdownNodeParser, SentenceSplitter

        _prepare_nltk_data_cache()
        md_parser = MarkdownNodeParser()
        para_splitter = SentenceSplitter(
            paragraph_separator="\n\n",
            chunk_size=chunk_size,
            chunk_overlap=chunk_overlap,
        )
        has_llamaindex = True
    except ModuleNotFoundError:
        if require_llamaindex:
            raise KnowledgeError(
                "llamaindex_missing",
                "缺少 llama_index 依赖；请使用 rag-poc/.venv 环境运行 Tier 2 RAG。",
            ) from None
        has_llamaindex = False

    all_chunks: list[ChunkPreview] = []
    for file_path in files:
        try:
            with _open_corpus_directory(file_path.parent) as directory_fd:
                fd = _open_corpus_file(directory_fd, file_path.name)
                if fd is None:
                    continue
                with os.fdopen(fd, encoding="utf-8") as source:
                    raw = source.read()
        except (FileNotFoundError, NotADirectoryError):
            continue
        meta, body = split_frontmatter(raw)
        if not body:
            continue
        source_url = str(meta.get("source") or "").strip()
        raw_title = str(meta.get("title") or "").strip()
        doc_title = raw_title or file_path.stem.removeprefix("0.").strip() or file_path.stem

        if not has_llamaindex:
            all_chunks.extend(
                _chunk_sections_pure_python(
                    body, doc_title=doc_title, file_name=file_path.name, source_url=source_url
                )
            )
            continue

        doc = Document(text=body, metadata={"file_name": file_path.name, "doc_title": doc_title})
        section_nodes = md_parser.get_nodes_from_documents([doc])
        for section_node in section_nodes:
            section_text = section_node.get_content().strip()
            if not section_text:
                continue
            ancestor = str(section_node.metadata.get("header_path") or "/")
            sec_title, full_path = _extract_heading_and_path(section_text, ancestor, doc_title)
            sub_docs = [
                Document(
                    text=section_text,
                    metadata={
                        "doc_title": doc_title,
                        "file_name": file_path.name,
                        "source": source_url,
                        "header_path": full_path,
                        "section_title": sec_title,
                    },
                )
            ]
            split_nodes = para_splitter.get_nodes_from_documents(sub_docs, show_progress=False)
            for piece_node in split_nodes:
                piece_text = piece_node.get_content().strip()
                if not piece_text:
                    continue
                all_chunks.append(
                    ChunkPreview(
                        text=piece_text,
                        doc_title=doc_title,
                        file_name=file_path.name,
                        source_url=source_url,
                        header_path=full_path,
                        section_title=sec_title,
                    )
                )
    return all_chunks


def _validate_api_base(name: str, value: str, *, allow_private: bool | None = None) -> str:
    try:
        return validate_http_base_url(value, field_name=name, allow_private=allow_private)
    except ValueError as exc:
        raise KnowledgeError("rag_config_invalid", f"{name} URL 格式无效：{exc}") from None


def _allow_private_from_env(env: Mapping[str, str]) -> bool | None:
    if "SUPPORT_ALLOW_PRIVATE_MODEL_URLS" not in env:
        return None
    return env["SUPPORT_ALLOW_PRIVATE_MODEL_URLS"].strip().lower() in {"1", "true", "yes", "on"}


def load_knowledge_api_config(env: Mapping[str, str], *, require_llm: bool) -> KnowledgeApiConfig:
    required = ["RAG_EMBEDDING_API_BASE", "RAG_EMBEDDING_API_KEY", "RAG_EMBEDDING_MODEL"]
    if require_llm:
        required.extend(["RAG_LLM_API_BASE", "RAG_LLM_API_KEY", "RAG_LLM_MODEL"])
    missing = [name for name in required if not env.get(name, "").strip()]
    if missing:
        raise KnowledgeError("rag_config_missing", "缺少 Tier 2 配置项：" + ", ".join(missing))

    allow_private = _allow_private_from_env(env)
    embed_base = _validate_api_base(
        "RAG_EMBEDDING_API_BASE", env["RAG_EMBEDDING_API_BASE"], allow_private=allow_private
    )
    llm_base = (
        _validate_api_base("RAG_LLM_API_BASE", env["RAG_LLM_API_BASE"], allow_private=allow_private)
        if require_llm and env.get("RAG_LLM_API_BASE", "").strip()
        else None
    )
    api_key = env["RAG_EMBEDDING_API_KEY"].strip()
    model_name = env["RAG_EMBEDDING_MODEL"].strip()
    return KnowledgeApiConfig(
        embedding_api_base=embed_base,
        embedding_api_key=api_key,
        embedding_model=model_name,
        llm_api_base=llm_base,
        llm_api_key=env.get("RAG_LLM_API_KEY", "").strip() or None,
        llm_model=env.get("RAG_LLM_MODEL", "").strip() or None,
        use_router_embedding=False,
        embed_signature=(("env", embed_base, api_key, model_name),),
        allow_private=allow_private,
    )


def _is_explicit_file_config_active(model_router: UnifiedModelRouter | None) -> bool:
    """Return True when `model_router` is governed by an explicit `models.json` file."""
    if model_router is None:
        return False
    registry = getattr(model_router, "registry", None)
    if registry is None:
        return False
    cfg = registry.get_config() if hasattr(registry, "get_config") else None
    if getattr(cfg, "source", None) == "file":
        return True
    cfg_path = getattr(registry, "config_path", None)
    return bool(cfg_path and Path(cfg_path).is_file())


def _resolve_knowledge_config(
    env: Mapping[str, str],
    *,
    model_router: UnifiedModelRouter | None = None,
    require_llm: bool = False,
) -> KnowledgeApiConfig:
    if model_router is not None:
        emb_candidates = [
            rm
            for rm in model_router.registry.resolve_slot(SLOT_RAG_EMBEDDING)
            if rm.protocol in CHAT_COMPATIBLE_PROTOCOLS and "embedding" in rm.model.capabilities
        ]
        if emb_candidates:
            allow_private = _allow_private_from_env(env)
            if allow_private is None and hasattr(model_router.registry, "allow_private_urls"):
                allow_private = model_router.registry.allow_private_urls()
            validated_sig: list[tuple[str, str, str, str]] = []
            for candidate in emb_candidates:
                embed_base = _validate_api_base(
                    "RAG_EMBEDDING_API_BASE",
                    candidate.provider.base_url,
                    allow_private=allow_private,
                )
                api_key = candidate.provider.api_key.strip()
                model_name = candidate.model.model_name.strip()
                if not api_key or not model_name:
                    raise KnowledgeError("rag_config_missing", "Embedding 槽位配置缺少 API Key 或模型名称")
                validated_sig.append((candidate.id, embed_base, api_key, model_name))
            _, primary_base, primary_key, primary_model = validated_sig[0]
            return KnowledgeApiConfig(
                embedding_api_base=primary_base,
                embedding_api_key=primary_key,
                embedding_model=primary_model,
                use_router_embedding=True,
                embed_signature=tuple(validated_sig),
                allow_private=allow_private,
            )
        if _is_explicit_file_config_active(model_router):
            raise KnowledgeError("rag_config_missing", "Embedding 槽位未配置或已禁用")
        return load_knowledge_api_config(env, require_llm=False)
    return load_knowledge_api_config(env, require_llm=require_llm)


_EMBED_CLASS_LOCK = threading.Lock()
_ROUTER_EMBEDDING_CLASS: type[Any] | None = None


def _get_router_embedding_class() -> type[Any]:
    """Lazily define the LlamaIndex BaseEmbedding adapter backed by UnifiedModelRouter."""
    global _ROUTER_EMBEDDING_CLASS
    if _ROUTER_EMBEDDING_CLASS is not None:
        return _ROUTER_EMBEDDING_CLASS
    with _EMBED_CLASS_LOCK:
        if _ROUTER_EMBEDDING_CLASS is not None:
            return _ROUTER_EMBEDDING_CLASS

        import asyncio
        from llama_index.core.base.embeddings.base import BaseEmbedding
        from llama_index.core.bridge.pydantic import PrivateAttr

        class _ModelRouterEmbedding(BaseEmbedding):
            """LlamaIndex BaseEmbedding adapter delegating to UnifiedModelRouter.embed_texts()."""

            _router: UnifiedModelRouter = PrivateAttr()
            _slot_name: str = PrivateAttr(default=SLOT_RAG_EMBEDDING)

            def __init__(
                self,
                *,
                model_router: UnifiedModelRouter,
                model_name: str,
                slot_name: str = SLOT_RAG_EMBEDDING,
                **kwargs: Any,
            ) -> None:
                super().__init__(model_name=model_name, **kwargs)
                self._router = model_router
                self._slot_name = slot_name

            @classmethod
            def class_name(cls) -> str:
                return "ModelRouterEmbedding"

            def _embed_batch(self, texts: Sequence[str]) -> list[list[float]]:
                cleaned = [str(text).replace("\n", " ") for text in texts]
                return self._router.embed_texts(self._slot_name, cleaned)

            def _get_query_embedding(self, query: str) -> list[float]:
                return self._embed_batch([query])[0]

            async def _aget_query_embedding(self, query: str) -> list[float]:
                return await asyncio.to_thread(self._get_query_embedding, query)

            def _get_text_embedding(self, text: str) -> list[float]:
                return self._embed_batch([text])[0]

            async def _aget_text_embedding(self, text: str) -> list[float]:
                return await asyncio.to_thread(self._get_text_embedding, text)

            def _get_text_embeddings(self, texts: list[str]) -> list[list[float]]:
                return self._embed_batch(texts)

            async def _aget_text_embeddings(self, texts: list[str]) -> list[list[float]]:
                return await asyncio.to_thread(self._get_text_embeddings, texts)

        _ROUTER_EMBEDDING_CLASS = _ModelRouterEmbedding
        return _ROUTER_EMBEDDING_CLASS


def _extract_legacy_http_client(obj: Any) -> Any | None:
    """Return the underlying real httpx.Client attached to a legacy LlamaIndex client, if any."""
    client = getattr(obj, "_http_client", None)
    if client is None:
        return None
    try:
        import httpx
    except ModuleNotFoundError:
        return None
    return client if isinstance(client, httpx.Client) else None


def _close_http_client_quietly(client: Any | None) -> None:
    if client is None:
        return
    try:
        client.close()
    except Exception:
        pass


def _build_embed_model(
    config: KnowledgeApiConfig,
    *,
    model_router: UnifiedModelRouter | None = None,
    timeout_seconds: float = DEFAULT_RAG_TIMEOUT_SECONDS,
) -> Any:
    """Build either a failover-capable router BaseEmbedding or legacy single-endpoint OpenAILikeEmbedding."""
    if config.use_router_embedding and model_router is not None:
        try:
            cls = _get_router_embedding_class()
        except ModuleNotFoundError:
            raise KnowledgeError("llamaindex_missing", "缺少 llama_index 依赖") from None
        return cls(
            model_router=model_router,
            model_name=config.embedding_model,
            slot_name=SLOT_RAG_EMBEDDING,
        )

    try:
        from llama_index.embeddings.openai_like import OpenAILikeEmbedding
    except ModuleNotFoundError:
        raise KnowledgeError("llamaindex_missing", "缺少 llama_index 依赖") from None

    http_client = build_ssrf_safe_httpx_client(
        timeout=timeout_seconds,
        allow_private=config.allow_private,
    )
    try:
        return OpenAILikeEmbedding(
            model_name=config.embedding_model,
            api_base=config.embedding_api_base,
            api_key=config.embedding_api_key,
            timeout=timeout_seconds,
            max_retries=0,
            http_client=http_client,
        )
    except Exception:
        _close_http_client_quietly(http_client)
        raise


def _check_owned_non_symlink(path: Path) -> None:
    if path.is_symlink():
        raise KnowledgeError("nltk_cache_unowned", "NLTK 本地缓存目录属主与当前进程不一致")
    info = path.lstat()
    if info.st_uid != os.geteuid():
        raise KnowledgeError("nltk_cache_unowned", "NLTK 本地缓存目录属主与当前进程不一致")


def _prepare_nltk_data_cache(cache_dir: Path | None = None) -> None:
    """Ensure NLTK punkt/stopwords cache has single-link files owned by current euid."""
    from llama_index.core import utils as core_utils
    from nltk import data as nltk_data

    target_raw = os.environ.get("RAG_NLTK_DATA_DIR", "").strip()
    if cache_dir is not None:
        resolved_dir = Path(cache_dir)
    elif target_raw:
        resolved_dir = Path(target_raw)
    else:
        default_cache = Path(__file__).resolve().parents[1] / "rag-poc" / ".cache" / "nltk_data"
        resolved_dir = (
            default_cache
            if default_cache.exists()
            and not default_cache.is_symlink()
            and default_cache.lstat().st_uid == os.geteuid()
            else Path(tempfile.gettempdir()) / f"wechat-support-nltk-{os.geteuid()}"
        )

    package_cache = Path(core_utils.__file__).resolve().parent / "_static" / "nltk_cache"
    resources: tuple[tuple[Path, Path, bool], ...] = (
        (Path("corpora/stopwords"), Path("corpora/stopwords/english"), False),
        (Path("tokenizers/punkt_tab"), Path("tokenizers/punkt_tab/english"), True),
    )

    def _resource_ready(base: Path, sentinel: Path, expect_dir: bool) -> bool:
        target = base / sentinel
        return target.is_dir() if expect_dir else target.is_file()

    if resolved_dir.is_symlink():
        raise KnowledgeError("nltk_cache_unowned", "NLTK 本地缓存目录属主与当前进程不一致")

    needs_copy = any(
        not _resource_ready(resolved_dir, sentinel, expect_dir)
        for _, sentinel, expect_dir in resources
    )
    if not needs_copy:
        _check_owned_non_symlink(resolved_dir)
    else:
        if resolved_dir.exists():
            _check_owned_non_symlink(resolved_dir)
            if not resolved_dir.is_dir():
                raise KnowledgeError("nltk_cache_unowned", "NLTK 本地缓存目录属主与当前进程不一致")
        resolved_dir.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        stage = Path(tempfile.mkdtemp(prefix=".nltk-data-", dir=resolved_dir.parent))
        try:
            for rel, _, _ in resources:
                src = package_cache / rel
                dst = stage / rel
                dst.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                shutil.copytree(src, dst, symlinks=False, copy_function=shutil.copyfile)
            for item in stage.rglob("*"):
                item.chmod(0o700 if item.is_dir() else 0o600)
            stage.chmod(0o700)
            if not resolved_dir.exists():
                try:
                    stage.rename(resolved_dir)
                except OSError:
                    pass
            if stage.exists():
                _check_owned_non_symlink(resolved_dir)
                try:
                    resolved_dir.rmdir()
                except OSError:
                    pass
                if not resolved_dir.exists():
                    stage.rename(resolved_dir)
                else:
                    for rel, sentinel, expect_dir in resources:
                        if _resource_ready(resolved_dir, sentinel, expect_dir):
                            continue
                        stage_rel = stage / rel
                        target_rel = resolved_dir / rel
                        cur = resolved_dir
                        for part in rel.parent.parts:
                            cur = cur / part
                            if cur.is_symlink():
                                raise KnowledgeError("nltk_cache_unowned", "NLTK 本地缓存目录属主与当前进程不一致")
                            if cur.exists():
                                _check_owned_non_symlink(cur)
                                if not cur.is_dir():
                                    raise KnowledgeError("nltk_cache_unowned", "NLTK 本地缓存目录属主与当前进程不一致")
                            else:
                                cur.mkdir(mode=0o700)
                                cur.chmod(0o700)
                        if target_rel.is_symlink():
                            raise KnowledgeError("nltk_cache_unowned", "NLTK 本地缓存目录属主与当前进程不一致")
                        if target_rel.exists():
                            _check_owned_non_symlink(target_rel)
                            if not target_rel.is_dir():
                                raise KnowledgeError("nltk_cache_unowned", "NLTK 本地缓存目录属主与当前进程不一致")
                            shutil.copytree(
                                stage_rel,
                                target_rel,
                                symlinks=False,
                                copy_function=shutil.copyfile,
                                dirs_exist_ok=True,
                            )
                            for item in target_rel.rglob("*"):
                                item.chmod(0o700 if item.is_dir() else 0o600)
                            target_rel.chmod(0o700)
                        else:
                            stage_rel.rename(target_rel)
        finally:
            if stage.exists():
                shutil.rmtree(stage)

    cache_value = str(resolved_dir.resolve())
    os.environ["NLTK_DATA"] = cache_value
    nltk_data.path[:] = [p for p in nltk_data.path if str(Path(p).resolve()) != cache_value]
    nltk_data.path.insert(0, cache_value)


def _configure_nltk_if_present() -> None:
    try:
        _prepare_nltk_data_cache()
    except KnowledgeError:
        raise
    except Exception:
        pass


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
    config = _resolve_knowledge_config(env_map, model_router=model_router, require_llm=False)
    _configure_nltk_if_present()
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

    embed_model = _build_embed_model(
        config,
        model_router=model_router,
        timeout_seconds=DEFAULT_RAG_TIMEOUT_SECONDS,
    )
    embed_http_client = _extract_legacy_http_client(embed_model)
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
        _close_http_client_quietly(embed_http_client)

    doc_files = len({item.file_name for item in previews})
    return doc_files, len(nodes)


_CITATION_PLACEHOLDER_RE = re.compile(r"\{source_url\}|\{section_title\}")


def format_grounded_answer(
    *,
    answer: str,
    short_conclusion: str,
    source_url: str,
    section_title: str,
    long_threshold: int = DEFAULT_LONG_ANSWER_CHARS,
    site_branding: Any = None,
    long_citation_with_section: str = "",
    long_citation_url_only: str = "",
) -> tuple[str, bool]:
    """Apply short/long length rule with exact citation footer from metadata."""
    clean_answer = strip_model_urls(answer)
    clean_short = strip_model_urls(short_conclusion) or clean_answer
    if len(clean_answer) <= long_threshold:
        return clean_answer, False

    clean_url = str(source_url or "").strip()
    clean_section = str(section_title or "").strip()
    if not clean_url:
        return clean_short, True

    if site_branding is not None and callable(getattr(site_branding, "format_long_citation", None)):
        footer = str(site_branding.format_long_citation(clean_url, clean_section) or "").strip()
        if footer:
            return f"{clean_short}\n\n{footer}", True
        return clean_short, True

    if clean_section:
        if isinstance(long_citation_with_section, str) and long_citation_with_section.strip():
            replacements = {
                "{source_url}": clean_url,
                "{section_title}": clean_section,
            }
            footer = _CITATION_PLACEHOLDER_RE.sub(
                lambda m: replacements[m.group(0)],
                long_citation_with_section.strip(),
            )
            return f"{clean_short}\n\n{footer}", True
        footer = f"具体请参考 {clean_url} 下的「{clean_section}」节。"
        return f"{clean_short}\n\n{footer}", True

    if isinstance(long_citation_url_only, str) and long_citation_url_only.strip():
        footer = long_citation_url_only.strip().replace("{source_url}", clean_url)
        return f"{clean_short}\n\n{footer}", True
    return f"{clean_short}\n\n具体请参考 {clean_url} 。", True


def _extract_json_object(raw_text: str) -> dict[str, Any]:
    return extract_json_object(raw_text)


def _coerce_finite_score(raw_score: object) -> float | None:
    if raw_score is None or isinstance(raw_score, bool):
        return None
    try:
        val = float(raw_score)
    except (TypeError, ValueError):
        return None
    return val if math.isfinite(val) else None


def _is_real_index(obj: Any) -> bool:
    """Return True only for a real LlamaIndex BaseIndex (never MagicMock or test stubs)."""
    if obj is None:
        return False
    try:
        from llama_index.core.indices.base import BaseIndex
    except ModuleNotFoundError:
        return False
    return isinstance(obj, BaseIndex)


class Tier2KnowledgeResponder:
    """Retrieves from `0.`-only index and generates verified citation-grounded answers."""

    def __init__(
        self,
        *,
        index_dir: Path,
        env: Mapping[str, str] | None = None,
        top_k: int = DEFAULT_TOP_K,
        min_score: float = DEFAULT_MIN_SCORE,
        long_threshold: int = DEFAULT_LONG_ANSWER_CHARS,
        timeout_seconds: float = DEFAULT_RAG_TIMEOUT_SECONDS,
        model_router: UnifiedModelRouter | None = None,
        prompt_catalog_getter: Callable[[], Any] | None = None,
        policy_catalog_getter: Callable[[], Any] | None = None,
    ) -> None:
        env_map = os.environ if env is None else env
        self._env: dict[str, str] | None = dict(env) if env is not None else None
        self._timeout_seconds = float(timeout_seconds)
        self._model_router = model_router
        self._prompt_catalog_getter = prompt_catalog_getter
        self._policy_catalog_getter = policy_catalog_getter
        config = _resolve_knowledge_config(
            env_map,
            model_router=model_router,
            require_llm=(model_router is None),
        )
        _configure_nltk_if_present()
        self.index_dir = Path(index_dir)
        self.top_k = top_k
        self.min_score = float(min_score)
        self.long_threshold = int(long_threshold)
        self._lock = threading.Lock()

        try:
            from llama_index.core import Settings, StorageContext, load_index_from_storage
            if model_router is None:
                from llama_index.llms.openai_like import OpenAILike
        except ModuleNotFoundError:
            raise KnowledgeError("llamaindex_missing", "缺少 llama_index 依赖") from None

        embed_model = _build_embed_model(
            config,
            model_router=model_router,
            timeout_seconds=timeout_seconds,
        )
        legacy_http_clients: list[Any] = []
        embed_http_client = _extract_legacy_http_client(embed_model)
        if embed_http_client is not None:
            legacy_http_clients.append(embed_http_client)
        try:
            if model_router is None:
                llm_http_client = build_ssrf_safe_httpx_client(
                    timeout=timeout_seconds,
                    allow_private=config.allow_private,
                )
                legacy_http_clients.append(llm_http_client)
                llm: Any = OpenAILike(
                    model=config.llm_model or "",
                    api_base=config.llm_api_base,
                    api_key=config.llm_api_key,
                    is_chat_model=True,
                    is_function_calling_model=False,
                    timeout=timeout_seconds,
                    max_retries=0,
                    http_client=llm_http_client,
                )
                Settings.llm = llm
            else:
                llm = None
            Settings.embed_model = embed_model
            with _read_tier2_index(self.index_dir):
                storage_context = StorageContext.from_defaults(persist_dir=str(self.index_dir))
                index = load_index_from_storage(storage_context, embed_model=embed_model)
            retriever = index.as_retriever(similarity_top_k=self.top_k)
        except Exception:
            for client in legacy_http_clients:
                _close_http_client_quietly(client)
            raise
        self._legacy_http_clients: list[Any] = legacy_http_clients
        self._embed_model = embed_model
        self._embed_signature: tuple[tuple[str, str, str, str], ...] | None = config.embed_signature
        self._router_version: int | None = (
            model_router.registry.version
            if model_router is not None and hasattr(model_router, "registry")
            else None
        )
        self._index: Any = index if _is_real_index(index) else None
        self._retriever = retriever
        self._llm = llm

    def set_asset_getters(
        self,
        *,
        prompt_catalog_getter: Callable[[], Any] | None = None,
        policy_catalog_getter: Callable[[], Any] | None = None,
    ) -> None:
        """Attach or refresh dynamic PromptCatalog / PolicyCatalog getters."""
        with self._lock:
            if prompt_catalog_getter is not None:
                self._prompt_catalog_getter = prompt_catalog_getter
            if policy_catalog_getter is not None:
                self._policy_catalog_getter = policy_catalog_getter

    def close(self) -> None:
        """Close any legacy httpx.Client instances created for non-router OpenAILike clients."""
        with self._lock:
            clients = list(getattr(self, "_legacy_http_clients", ()))
            if hasattr(self, "_legacy_http_clients"):
                self._legacy_http_clients.clear()
        for client in clients:
            _close_http_client_quietly(client)

    def reload_from_dir(self, index_dir: Path | None = None) -> None:
        """Thread-safely reload the vector retriever and refresh embedding config if changed."""
        target = Path(index_dir) if index_dir is not None else self.index_dir
        new_embed_client: Any | None = None
        try:
            with _read_tier2_index(target):
                from llama_index.core import Settings, StorageContext, load_index_from_storage

                router = getattr(self, "_model_router", None)
                env_map = os.environ if getattr(self, "_env", None) is None else self._env
                with self._lock:
                    embed_model = self._embed_model
                    new_sig = getattr(self, "_embed_signature", None)
                    new_version = getattr(self, "_router_version", None)

                try:
                    resolved_cfg = _resolve_knowledge_config(env_map, model_router=router, require_llm=False)
                except KnowledgeError as exc:
                    if exc.code == "rag_config_invalid" or _is_explicit_file_config_active(router):
                        with self._lock:
                            self._clear_embed_model_locked()
                        raise
                    resolved_cfg = None

                if resolved_cfg is not None:
                    candidate_sig = resolved_cfg.embed_signature
                    current_version = (
                        router.registry.version
                        if router is not None and hasattr(router, "registry")
                        else None
                    )
                    if embed_model is None or candidate_sig != new_sig or (
                        current_version is not None and current_version != new_version
                    ):
                        embed_model = _build_embed_model(
                            resolved_cfg,
                            model_router=router,
                            timeout_seconds=getattr(self, "_timeout_seconds", DEFAULT_RAG_TIMEOUT_SECONDS),
                        )
                        new_embed_client = _extract_legacy_http_client(embed_model)
                        new_sig = candidate_sig
                        new_version = current_version

                if embed_model is None:
                    raise KnowledgeError("rag_config_missing", "Embedding 槽位未配置或已禁用")

                storage_context = StorageContext.from_defaults(persist_dir=str(target))
                index = load_index_from_storage(storage_context, embed_model=embed_model)
                new_retriever = index.as_retriever(similarity_top_k=self.top_k)
        except Exception:
            _close_http_client_quietly(new_embed_client)
            raise
        with self._lock:
            if new_embed_client is not None:
                if not hasattr(self, "_legacy_http_clients"):
                    self._legacy_http_clients = []
                self._legacy_http_clients.append(new_embed_client)
            Settings.embed_model = embed_model
            self._embed_model = embed_model
            self._embed_signature = new_sig
            self._router_version = new_version
            self.index_dir = target
            self._index = index if _is_real_index(index) else None
            self._retriever = new_retriever

    def generate_clarify_question(self, question: str, system_prompt: str) -> str:
        """Ask the configured chat model to phrase one concise clarifying question."""
        router = getattr(self, "_model_router", None)
        if router is not None:
            res = router.chat_text(
                SLOT_TIER2_RAG_CHAT,
                [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": question},
                ],
            )
            return res.content

        from llama_index.core.base.llms.types import ChatMessage, MessageRole

        with self._lock:
            llm = self._llm
        resp = llm.chat(
            [
                ChatMessage(role=MessageRole.SYSTEM, content=system_prompt),
                ChatMessage(role=MessageRole.USER, content=question),
            ]
        )
        return str(getattr(resp.message, "content", None) or resp)

    def _resolve_real_index_locked(self) -> Any | None:
        real_index = getattr(self, "_index", None)
        if _is_real_index(real_index):
            return real_index
        retriever = getattr(self, "_retriever", None)
        cand_index = getattr(retriever, "_index", None) if retriever is not None else None
        if _is_real_index(cand_index):
            self._index = cand_index
            return cand_index
        return None

    def _clear_embed_model_locked(self) -> None:
        self._embed_model = None
        self._embed_signature = None
        self._router_version = None
        real_index = self._resolve_real_index_locked()
        if real_index is not None:
            self._retriever = None
            return
        retriever = getattr(self, "_retriever", None)
        if retriever is not None and hasattr(retriever, "_embed_model"):
            retriever._embed_model = None
        retriever_index = getattr(retriever, "_index", None) if retriever is not None else None
        if retriever_index is not None and hasattr(retriever_index, "_embed_model"):
            retriever_index._embed_model = None

    def _refresh_embed_model_if_needed_locked(self, router: UnifiedModelRouter | None) -> None:
        """Hot-refresh embedding client when the live ModelRegistry version advances (e.g. API key rotation)."""
        if router is None or not hasattr(router, "registry"):
            return
        if hasattr(router.registry, "get_config"):
            router.registry.get_config()
        current_version = router.registry.version
        if current_version == getattr(self, "_router_version", None):
            return
        env_map = os.environ if getattr(self, "_env", None) is None else self._env
        try:
            resolved_cfg = _resolve_knowledge_config(
                env_map,
                model_router=router,
                require_llm=False,
            )
        except KnowledgeError as exc:
            if exc.code == "rag_config_invalid" or _is_explicit_file_config_active(router):
                self._clear_embed_model_locked()
                raise
            return

        candidate_sig = resolved_cfg.embed_signature
        if candidate_sig != getattr(self, "_embed_signature", None) or getattr(self, "_retriever", None) is None:
            new_embed = _build_embed_model(
                resolved_cfg,
                model_router=router,
                timeout_seconds=getattr(self, "_timeout_seconds", DEFAULT_RAG_TIMEOUT_SECONDS),
            )
            new_embed_client = _extract_legacy_http_client(new_embed)
            if new_embed_client is not None:
                if not hasattr(self, "_legacy_http_clients"):
                    self._legacy_http_clients = []
                self._legacy_http_clients.append(new_embed_client)
            try:
                from llama_index.core import Settings

                Settings.embed_model = new_embed
            except ModuleNotFoundError:
                pass
            self._embed_model = new_embed
            self._embed_signature = candidate_sig
            real_index = self._resolve_real_index_locked()
            if real_index is not None:
                self._retriever = real_index.as_retriever(
                    similarity_top_k=self.top_k,
                    embed_model=new_embed,
                )
            else:
                retriever = getattr(self, "_retriever", None)
                if retriever is not None and hasattr(retriever, "_embed_model"):
                    retriever._embed_model = new_embed
                retriever_index = getattr(retriever, "_index", None) if retriever is not None else None
                if retriever_index is not None and hasattr(retriever_index, "_embed_model"):
                    retriever_index._embed_model = new_embed
        self._router_version = current_version

    def query(
        self,
        question: str,
        *,
        clarification_context: str = "",
        allow_clarify: bool = True,
    ) -> Tier2Result:
        """Retrieve `0.` sources, judge sufficiency, and format short or long cited reply."""
        if not question.strip():
            return Tier2Result(outcome="unsupported")

        search_query = f"{clarification_context}\n{question}".strip() if clarification_context else question.strip()
        router = getattr(self, "_model_router", None)
        with self._lock:
            index = getattr(self, "_index", None)
            if index is not None and not index.index_struct.nodes_dict:
                return Tier2Result(outcome="unsupported")
            self._refresh_embed_model_if_needed_locked(router)
            retriever = self._retriever
            llm = self._llm
            if retriever is None:
                raise KnowledgeError("rag_config_missing", "Embedding 槽位未配置或已禁用")

        try:
            retrieved = retriever.retrieve(search_query)
        except ModelRouterError as exc:
            if exc.code == "slot_unconfigured":
                with self._lock:
                    if self._retriever is retriever:
                        self._clear_embed_model_locked()
                raise KnowledgeError("rag_config_missing", "Embedding 槽位未配置或已禁用") from None
            raise KnowledgeError(
                "embedding_retrieval_failed",
                "向量检索阶段失败",
                detail_code=exc.code,
            ) from None
        except Exception as exc:
            raise KnowledgeError(
                "embedding_retrieval_failed",
                "向量检索阶段失败",
                detail_code=_safe_exc_code(exc),
            ) from None

        selected: list[Any] = []
        candidates_meta: list[dict[str, Any]] = []
        for item in retrieved:
            node = getattr(item, "node", item)
            meta = getattr(node, "metadata", {}) or {}
            finite_score = _coerce_finite_score(getattr(item, "score", None))
            passed = finite_score is not None and finite_score >= self.min_score
            if passed:
                selected.append(item)
            score_val = round(finite_score, 4) if finite_score is not None else None
            candidates_meta.append(
                {
                    "doc_title": str(meta.get("doc_title") or meta.get("file_name") or "公开资料"),
                    "section_title": str(meta.get("section_title") or meta.get("header_path") or "正文"),
                    "score": score_val,
                    "passed": passed,
                }
            )
        log_debug(
            "tier2",
            "tier2.retrieved",
            f"Tier 2 向量检索完成：召回 {len(retrieved)} 条，过阈 {len(selected)} 条",
            detail={
                "retrieved_count": len(retrieved),
                "passed_count": len(selected),
                "top_k": self.top_k,
                "min_score": self.min_score,
                "candidates": candidates_meta,
            },
        )
        if not selected:
            return Tier2Result(outcome="unsupported")

        if is_campus_contact_question(question):
            return _campus_contact_answer(question, selected)

        context_blocks: list[str] = []
        for idx, item in enumerate(selected, start=1):
            node = getattr(item, "node", item)
            meta = getattr(node, "metadata", {}) or {}
            doc_title = str(meta.get("doc_title") or meta.get("file_name") or "公开资料")
            section = str(meta.get("section_title") or meta.get("header_path") or "正文")
            body = node.get_content().strip()
            context_blocks.append(f"Source [{idx}] ({doc_title} / {section}):\n{body}")

        prompt_getter = getattr(self, "_prompt_catalog_getter", None)
        prompt_cat = prompt_getter() if callable(prompt_getter) else None
        if prompt_cat is not None and callable(getattr(prompt_cat, "render_tier2_synthesis", None)):
            prompt = prompt_cat.render_tier2_synthesis(
                question=question.strip(),
                clarification_context=clarification_context.strip(),
                context_text="\n\n".join(context_blocks),
                source_count=len(selected),
                allow_clarify=allow_clarify,
            )
        else:
            prompt = self._build_synthesis_prompt(
                question=question.strip(),
                clarification_context=clarification_context.strip(),
                context_text="\n\n".join(context_blocks),
                source_count=len(selected),
                allow_clarify=allow_clarify,
            )
        raw_content: Any = ""
        if router is None:
            try:
                from llama_index.core.base.llms.types import ChatMessage, MessageRole

                messages = [ChatMessage(role=MessageRole.USER, content=prompt)]
                try:
                    llm_response = llm.chat(
                        messages,
                        response_format={"type": "json_object"},
                    )
                except Exception as exc:
                    err_text = str(exc).lower()
                    if isinstance(exc, TypeError) or any(
                        tok in err_text for tok in ("response_format", "json_object", "400", "422", "unsupported")
                    ):
                        llm_response = llm.chat(messages)
                    else:
                        raise
                raw_content = getattr(llm_response.message, "content", None) or str(llm_response)
            except Exception as exc:
                raise KnowledgeError(
                    "llm_synthesis_failed",
                    "公开资料归纳生成阶段失败",
                    detail_code=_safe_exc_code(exc),
                ) from None

        if router is not None:
            try:
                parsed, _ = router.chat_json(
                    SLOT_TIER2_RAG_CHAT,
                    system_prompt="",
                    user_prompt=prompt,
                )
            except ModelRouterError as exc:
                if exc.code == "llm_invalid_json":
                    log_warning(
                        "tier2",
                        "tier2.invalid_json",
                        "Tier 2 生成结果不符合 JSON 结构（via router）",
                        flow_stage="Tier 2 RAG → 非法 JSON 输出",
                        detail={"code": exc.code, "via_router": True},
                    )
                    raise KnowledgeError("llm_invalid_json", "生成结果不符合 JSON 结构") from None
                raise KnowledgeError(
                    "llm_synthesis_failed",
                    "公开资料归纳生成阶段失败",
                    detail_code=exc.code,
                ) from None
            except Exception as exc:
                raise KnowledgeError(
                    "llm_synthesis_failed",
                    "公开资料归纳生成阶段失败",
                    detail_code=_safe_exc_code(exc),
                ) from None
        else:
            try:
                parsed = _extract_json_object(str(raw_content))
            except Exception:
                raw_str = str(raw_content or "")
                log_warning(
                    "tier2",
                    "tier2.invalid_json",
                    f"Tier 2 LLM 返回非 JSON 结果（len={len(raw_str)}）",
                    flow_stage="Tier 2 RAG → 非法 JSON 输出",
                    detail={
                        "raw_len": len(raw_str),
                        "has_open": "{" in raw_str,
                        "has_close": "}" in raw_str,
                        "via_router": False,
                    },
                    also_stdlib=False,
                )
                _LOGGER.warning(
                    "Tier 2 LLM returned non-JSON: len=%d has_open=%s has_close=%s",
                    len(raw_str),
                    str("{" in raw_str).lower(),
                    str("}" in raw_str).lower(),
                    extra={"_runtime_log_recorded": True},
                )
                raise KnowledgeError("llm_invalid_json", "生成结果不符合 JSON 结构") from None

        def _finish_synthesized(res: Tier2Result) -> Tier2Result:
            log_debug(
                "tier2",
                "tier2.synthesized",
                f"Tier 2 答案合成完成（outcome={res.outcome}）",
                detail={
                    "outcome": res.outcome,
                    "is_long_formatted": res.is_long_formatted,
                    "section_title": res.section_title,
                    "reply_len": len(res.reply_text or res.clarify_question),
                },
            )
            return res

        outcome = str(parsed.get("outcome") or "").strip().lower()
        if outcome not in {"answered", "need_clarify", "staff_action", "emergency", "unsupported"}:
            return _finish_synthesized(Tier2Result(outcome="unsupported"))

        if outcome == "emergency":
            reason = strip_model_urls(str(parsed.get("staff_reason") or "突发紧急求助"))
            return _finish_synthesized(Tier2Result(outcome="emergency", staff_reason=reason))

        if outcome == "unsupported":
            return _finish_synthesized(Tier2Result(outcome="unsupported"))

        if outcome == "staff_action":
            reason = strip_model_urls(str(parsed.get("staff_reason") or "需馆员核实处理"))
            return _finish_synthesized(Tier2Result(outcome="staff_action", staff_reason=reason))

        if outcome == "need_clarify":
            clarify_q = strip_model_urls(str(parsed.get("clarify_question") or ""))
            if not allow_clarify or not clarify_q:
                return _finish_synthesized(
                    Tier2Result(
                        outcome="staff_action",
                        staff_reason="澄清机会已用完或需人工确认" if not allow_clarify else "缺关键检索细节",
                    )
                )
            return _finish_synthesized(Tier2Result(outcome="need_clarify", clarify_question=clarify_q))

        # `answered`: verify source_index points strictly to a retrieved node.
        idx_raw = parsed.get("source_index")
        if type(idx_raw) is not int or not (1 <= idx_raw <= len(selected)):
            return _finish_synthesized(Tier2Result(outcome="unsupported"))

        chosen_node = getattr(selected[idx_raw - 1], "node", selected[idx_raw - 1])
        chosen_meta = getattr(chosen_node, "metadata", {}) or {}
        source_url = str(chosen_meta.get("source") or "").strip()
        section_title = str(chosen_meta.get("section_title") or "").strip()
        header_path = str(chosen_meta.get("header_path") or "").strip()

        answer_text = str(parsed.get("answer") or "").strip()
        short_conclusion = str(parsed.get("short_conclusion") or "").strip()
        if not answer_text and not short_conclusion:
            return _finish_synthesized(Tier2Result(outcome="unsupported"))

        policy_getter = getattr(self, "_policy_catalog_getter", None)
        policy_cat = policy_getter() if callable(policy_getter) else None
        site_branding = getattr(policy_cat, "site_branding", None) if policy_cat is not None else None
        formatted, is_long = format_grounded_answer(
            answer=answer_text or short_conclusion,
            short_conclusion=short_conclusion or answer_text,
            source_url=source_url,
            section_title=section_title,
            long_threshold=self.long_threshold,
            site_branding=site_branding,
        )
        if not formatted.strip():
            return _finish_synthesized(Tier2Result(outcome="unsupported"))
        return _finish_synthesized(
            Tier2Result(
                outcome="answered",
                reply_text=formatted,
                short_conclusion=strip_model_urls(short_conclusion or answer_text),
                is_long_formatted=is_long,
                source_url=source_url,
                section_title=section_title,
                header_path=header_path,
                source_file_name=str(chosen_meta.get("file_name") or "").strip(),
            )
        )

    @staticmethod
    def _build_synthesis_prompt(
        *,
        question: str,
        clarification_context: str,
        context_text: str,
        source_count: int,
        allow_clarify: bool,
    ) -> str:
        clarify_rule = (
            "- For campus-specific facts, if both campuses are supported by the Sources and the answer is compact, answer both side by side with campus labels. If the reader asks about one campus, answer only that campus. Never infer one campus from the other. Ask one short clarifying question only when choosing is essential and the supported answers cannot be presented clearly together. Otherwise, when sources differ by role, clarify if necessary."
            if allow_clarify
            else "- Clarification was ALREADY attempted once. Do NOT choose 'need_clarify'. If one campus is requested, answer only that campus when supported. Otherwise, give a compact answer for both campuses with labels when both are supported. Never infer one campus from the other; choose 'staff_action'/'unsupported' when necessary."
        )
        extra_ctx = f"\nPrior clarification context:\n{clarification_context}\n" if clarification_context else ""
        return (
            "You are the Shantou University Library assistant. Rely STRICTLY on the provided Source texts below. "
            "Never invent library rules, phone numbers, URLs, or Markdown links.\n\n"
            f"Sources (valid indices 1..{source_count}):\n{context_text}\n\n"
            f"Reader Question:\n{question}\n{extra_ctx}\n"
            "Return ONE valid JSON object with fields:\n"
            "{\n"
            '  "outcome": "answered" | "need_clarify" | "staff_action" | "emergency" | "unsupported",\n'
            '  "source_index": integer (1..' + str(source_count) + ', required when outcome is "answered"),\n'
            '  "short_conclusion": "1-2 concise sentences directly stating the core conclusion in Chinese",\n'
            '  "answer": "clear complete grounded answer in Chinese without raw URLs or citations",\n'
            '  "clarify_question": "one concise Chinese clarifying question when outcome is need_clarify",\n'
            '  "staff_reason": "short Chinese reason when outcome is staff_action or emergency"\n'
            "}\n"
            "Rules:\n"
            "- If the reader is experiencing or witnessing an active on-site safety, fire, medical, security, or physical entrapment emergency (NOT looking up safety/first-aid books or locked lockers/cards), choose outcome='emergency'.\n"
            "- Only choose outcome='answered' when the Sources explicitly support the complete answer.\n"
            f"{clarify_rule}\n"
            "- If the question requires checking personal borrowing status, waiving fines, handling active complaints, or fixing broken hardware/accounts, choose outcome='staff_action'.\n"
            "- If Sources do not support answering, choose outcome='unsupported'."
        )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="support-knowledge", description="Tier 2 0.-only corpus tools")
    sub = parser.add_subparsers(dest="cmd", required=True)

    inspect_p = sub.add_parser("inspect-chunks", help="Preview 0.-only chunks and citation metadata without API calls")
    inspect_p.add_argument("--corpus", type=Path, default=Path("rag-poc/corpus"))

    build_p = sub.add_parser("build-index", help="Build Tier 2 0.-only vector index")
    build_p.add_argument(
        "--corpus", type=Path, help="Static corpus directory (default: SUPPORT_CORPUS_DIR or rag-poc/corpus)"
    )
    build_p.add_argument(
        "--dynamic-corpus",
        type=Path,
        help="Runtime corpus directory (default: SUPPORT_DYNAMIC_CORPUS_DIR or corpus beside the configured DB/log)",
    )
    build_p.add_argument("--index-dir", type=Path, default=Path("rag-poc/index_v2"))
    build_p.add_argument("--env-file", type=Path, help="Optional .env file for model and corpus settings")
    build_p.add_argument(
        "--models-config",
        type=Path,
        default=None,
        help="Optional models.json path for UnifiedModelRouter (preferred over --env-file; auto-uses SUPPORT_MODELS_CONFIG_PATH when neither is set)",
    )

    args = parser.parse_args(list(argv) if argv is not None else None)
    if args.cmd == "inspect-chunks":
        chunks = build_chunks_from_corpus(args.corpus)
        by_file: dict[str, int] = {}
        missing_source: list[str] = []
        for c in chunks:
            by_file[c.file_name] = by_file.get(c.file_name, 0) + 1
            if not c.source_url:
                missing_source.append(c.file_name)
        print(
            json.dumps(
                {
                    "chunk_count": len(chunks),
                    "files": by_file,
                    "missing_source_files": sorted(set(missing_source)),
                    "sample": [
                        {
                            "file_name": c.file_name,
                            "source_url": c.source_url,
                            "header_path": c.header_path,
                            "section_title": c.section_title,
                            "chars": len(c.text),
                        }
                        for c in chunks[:8]
                    ],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    if args.cmd == "build-index":
        if args.models_config is not None and not args.models_config.is_file():
            parser.error(f"--models-config file not found: {args.models_config}")
        if args.env_file is not None and not args.env_file.is_file():
            parser.error(f"--env-file not found: {args.env_file}")
        env_map = load_env_map(args.env_file)
        models_cfg_path: Path | None = args.models_config
        if models_cfg_path is None and args.env_file is None:
            env_models_raw = str(env_map.get("SUPPORT_MODELS_CONFIG_PATH") or "").strip()
            if env_models_raw and Path(env_models_raw).is_file():
                models_cfg_path = Path(env_models_raw)
        model_router = (
            UnifiedModelRouter(ModelRegistry(models_cfg_path, env=env_map))
            if models_cfg_path is not None
            else None
        )
        corpus_dir = args.corpus or Path(env_map.get("SUPPORT_CORPUS_DIR", "").strip() or "rag-poc/corpus")
        dynamic_corpus_dir = args.dynamic_corpus
        if dynamic_corpus_dir is None:
            dynamic_raw = env_map.get("SUPPORT_DYNAMIC_CORPUS_DIR", "").strip()
            runtime_file = env_map.get("SUPPORT_DB_PATH", "").strip() or env_map.get("RELAY_LOG_PATH", "").strip()
            if dynamic_raw:
                dynamic_corpus_dir = Path(dynamic_raw)
            elif runtime_file:
                dynamic_corpus_dir = Path(runtime_file).parent / "corpus"
        corpus_dir, dynamic_corpus_dir = resolve_active_corpus_dirs(corpus_dir, dynamic_corpus_dir)
        files_n, chunks_n = build_tier2_index(
            corpus_dir=corpus_dir,
            index_dir=args.index_dir,
            dynamic_corpus_dir=dynamic_corpus_dir,
            env=env_map,
            model_router=model_router,
        )
        for item in Path(args.index_dir).rglob("*"):
            if item.is_file():
                item.chmod(0o644)
            elif item.is_dir():
                item.chmod(0o755)
        Path(args.index_dir).chmod(0o755)
        print(f"Built Tier 2 index: files={files_n} chunks={chunks_n} dir={args.index_dir}")
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
