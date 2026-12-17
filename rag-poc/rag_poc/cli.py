import argparse
import fcntl
import ipaddress
import logging
import os
import re
import shutil
import stat
import sys
import tempfile
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Sequence
from urllib.parse import urlsplit

from dotenv import load_dotenv


ROOT_DIR = Path(__file__).resolve().parents[1]
DEFAULT_CORPUS_DIR = ROOT_DIR / "corpus"
DEFAULT_NLTK_DATA_DIR = ROOT_DIR / ".cache" / "nltk_data"
DEFAULT_INDEX_DIR = ROOT_DIR / "index"
SUPPORTED_SUFFIXES = frozenset({".pdf", ".txt", ".md"})
DEFAULT_CHUNK_SIZE = 512
DEFAULT_CHUNK_OVERLAP = 80
DEFAULT_TOP_K = 4
DEFAULT_MIN_SCORE = 0.2
CONFIG_CHECK_TIMEOUT_SECONDS = 10.0
RAG_REQUEST_TIMEOUT_SECONDS = 30.0
CHAT_PROBE_TEXT = "Synthetic chat connectivity probe. Reply with one short word."
EMBEDDING_PROBE_TEXT = "Synthetic embedding connectivity probe."
ABSTENTION_TEXT = "馆藏资料中没有足够的可检索证据回答此问题。"


class PoCError(Exception):
    """Expected user-facing PoC errors, without provider details."""


class RagStageError(PoCError):
    """Safe operator-facing query failure with a stable stage code."""

    def __init__(
        self,
        code: str,
        public_message: str,
        *,
        cause: Exception | None = None,
    ) -> None:
        self.code = code
        self.public_message = public_message
        self.cause_type = type(cause).__name__ if cause is not None else None
        super().__init__(f"[{code}] {public_message}")


def _env_path(name: str, default: Path) -> Path:
    raw = (os.environ.get(name) or "").strip()
    return Path(raw) if raw else default


def configure_nltk_data_cache(cache_dir: Path | None = None) -> None:
    if cache_dir is None:
        cache_dir = _env_path("RAG_NLTK_DATA_DIR", DEFAULT_NLTK_DATA_DIR)
    from llama_index.core import utils as core_utils

    cache_dir = Path(cache_dir)
    cache_parent = cache_dir.parent
    package_cache = Path(core_utils.__file__).resolve().parent / "_static" / "nltk_cache"
    resources = (Path("corpora/stopwords"), Path("tokenizers/punkt_tab"))

    def secure_directory(path: Path) -> None:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = path.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid():
            raise PoCError("本地分词资源缓存目录不是当前用户拥有的普通目录。")
        path.chmod(0o700)

    def validate_tree(root: Path) -> list[Path]:
        missing = []
        for relative in resources:
            resource_root = root / relative
            directories = [root]
            directories.extend(
                root / Path(*relative.parts[:index])
                for index in range(1, len(relative.parts) + 1)
            )
            resource_missing = False
            for directory in directories:
                try:
                    info = directory.lstat()
                except FileNotFoundError:
                    resource_missing = True
                    continue
                if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid():
                    raise PoCError("本地分词资源缓存包含不安全的目录。")
                directory.chmod(0o700)
            if resource_missing:
                missing.append(relative)
                continue
            for item in resource_root.rglob("*"):
                info = item.lstat()
                if info.st_uid != os.geteuid():
                    raise PoCError("本地分词资源缓存包含非当前用户拥有的文件。")
                if stat.S_ISDIR(info.st_mode):
                    item.chmod(0o700)
                elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                    item.chmod(0o600)
                else:
                    raise PoCError("本地分词资源缓存包含不安全的文件。")
        return missing

    try:
        secure_directory(cache_parent)
        needs_populate = True
        missing_resources = list(resources)
        if cache_dir.exists() or cache_dir.is_symlink():
            secure_directory(cache_dir)
            if any(cache_dir.iterdir()):
                missing_resources = validate_tree(cache_dir)
                needs_populate = bool(missing_resources)
        if needs_populate:
            stage = Path(tempfile.mkdtemp(prefix=".nltk-data-", dir=cache_parent))
            try:
                for relative in missing_resources:
                    source = package_cache / relative
                    if not source.is_dir() or source.is_symlink():
                        raise PoCError("LlamaIndex 安装中缺少所需的本地分词资源。")
                    target = stage / relative
                    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                    shutil.copytree(
                        source, target, symlinks=True, copy_function=shutil.copyfile
                    )
                validate_tree(stage)
                if cache_dir.exists():
                    try:
                        cache_dir.rmdir()
                        stage.rename(cache_dir)
                    except OSError:
                        for relative in missing_resources:
                            target = cache_dir / relative
                            target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                            (stage / relative).rename(target)
                        validate_tree(cache_dir)
                else:
                    stage.rename(cache_dir)
            finally:
                if stage.exists():
                    shutil.rmtree(stage)

        cache_value = str(cache_dir.resolve())
        os.environ["NLTK_DATA"] = cache_value
        from nltk import data as nltk_data

        nltk_data.path[:] = [
            path
            for path in nltk_data.path
            if str(Path(path).resolve()) != cache_value
        ]
        nltk_data.path.insert(0, cache_value)
        for resource in ("corpora/stopwords", "tokenizers/punkt_tab"):
            nltk_data.find(resource, paths=[cache_value])

        from llama_index.core.utils import globals_helper

        globals_helper.wait_for_nltk_check()
    except PoCError:
        raise
    except Exception:
        raise PoCError(
            "无法准备安全的本地分词资源缓存；请检查 PoC 本地依赖和 "
            "rag-poc/.cache/nltk_data 权限。"
        ) from None

@dataclass(frozen=True)
class ApiConfig:
    llm_api_base: str | None = None
    llm_api_key: str | None = None
    llm_model: str | None = None
    embedding_api_base: str | None = None
    embedding_api_key: str | None = None
    embedding_model: str | None = None


def _check_model_transport(name: str, scheme: str, host: str) -> None:
    if scheme == "https":
        return
    if scheme != "http":
        raise PoCError(f"{name} 仅支持 HTTPS 或环回 HTTP。")
    if host.rstrip(".") == "localhost":
        return
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        if isinstance(addr, ipaddress.IPv6Address):
            addr = addr.ipv4_mapped or addr
        if addr.is_loopback:
            return
    raise PoCError(f"{name} 必须使用 HTTPS。只有环回地址可以使用 HTTP。")


def _validate_api_base(name: str, value: str) -> None:
    if any(char.isspace() or ord(char) < 0x20 or ord(char) == 0x7F for char in value):
        raise PoCError(f"{name} 必须是有效的 http(s) OpenAI-compatible API base URL。")
    try:
        parts = urlsplit(value)
        # Accessing port forces urlsplit to reject malformed numeric ports.
        _ = parts.port
    except ValueError:
        raise PoCError(
            f"{name} 必须是有效的 http(s) OpenAI-compatible API base URL。"
        ) from None
    host = parts.hostname
    if parts.scheme not in {"http", "https"} or not host:
        raise PoCError(f"{name} 必须是有效的 http(s) OpenAI-compatible API base URL。")
    if (
        parts.username
        or parts.password
        or "@" in parts.netloc
        or "?" in value
        or "#" in value
    ):
        raise PoCError(
            f"{name} 不可包含用户名、密码、query 或 fragment；凭据应放在对应 API_KEY 变量。"
        )
    _check_model_transport(name, parts.scheme, host)


def load_api_config(env: Mapping[str, str], *, require_llm: bool) -> ApiConfig:
    required = [
        "RAG_EMBEDDING_API_BASE",
        "RAG_EMBEDDING_API_KEY",
        "RAG_EMBEDDING_MODEL",
    ]
    if require_llm:
        required.extend(
            ["RAG_LLM_API_BASE", "RAG_LLM_API_KEY", "RAG_LLM_MODEL"]
        )
    missing = [name for name in required if not env.get(name, "").strip()]
    if missing:
        raise PoCError("缺少必填环境变量：" + ", ".join(missing))

    embedding_base = env["RAG_EMBEDDING_API_BASE"].strip()
    _validate_api_base("RAG_EMBEDDING_API_BASE", embedding_base)

    llm_base = env.get("RAG_LLM_API_BASE", "").strip() or None
    if require_llm and llm_base is not None:
        _validate_api_base("RAG_LLM_API_BASE", llm_base)

    return ApiConfig(
        llm_api_base=llm_base,
        llm_api_key=env.get("RAG_LLM_API_KEY", "").strip() or None,
        llm_model=env.get("RAG_LLM_MODEL", "").strip() or None,
        embedding_api_base=embedding_base,
        embedding_api_key=env["RAG_EMBEDDING_API_KEY"].strip(),
        embedding_model=env["RAG_EMBEDDING_MODEL"].strip(),
    )


def supported_corpus_files(corpus_dir: Path) -> list[Path]:
    absolute = corpus_dir.absolute()
    if any(parent.is_symlink() for parent in reversed(absolute.parents)) or absolute.is_symlink():
        raise PoCError(f"语料目录不能经过符号链接：{corpus_dir}")
    if not corpus_dir.is_dir():
        raise PoCError(f"语料目录不存在或不是目录：{corpus_dir}")
    tier2_only = Path(os.path.abspath(corpus_dir)) == DEFAULT_CORPUS_DIR
    files: list[Path] = []
    has_regular_file = False
    for directory, _, names in os.walk(corpus_dir, followlinks=False):
        for name in names:
            path = Path(directory) / name
            if path.is_symlink() or not path.is_file():
                continue
            has_regular_file = True
            if path.suffix.lower() in SUPPORTED_SUFFIXES and (not tier2_only or name.startswith("0.")):
                files.append(path)
    if files:
        return sorted(files)
    if tier2_only:
        raise PoCError(f"项目语料目录中没有受支持的 `0.` 开头文件：{corpus_dir}")
    if has_regular_file:
        raise PoCError(
            f"语料目录没有受支持的文件；仅支持可抽取文本的 PDF、TXT、Markdown：{corpus_dir}"
        )
    raise PoCError(
        f"语料目录为空：{corpus_dir}。请先添加公开 PDF、TXT 或 Markdown 文档。"
    )


def validate_chunk_settings(chunk_size: int, chunk_overlap: int) -> None:
    if chunk_size <= 0:
        raise PoCError("--chunk-size 必须是正整数。")
    if chunk_overlap < 0 or chunk_overlap >= chunk_size:
        raise PoCError("--chunk-overlap 必须大于等于 0 且小于 --chunk-size。")


def qualifying_sources(source_nodes: Sequence[object], min_score: float) -> list[object]:
    return [
        source
        for source in source_nodes
        if getattr(source, "score", None) is not None
        and float(source.score) >= min_score
    ]


def synthesize_if_supported(query_engine, query_bundle, min_score: float):
    try:
        retrieved = query_engine.retrieve(query_bundle)
    except Exception as exc:
        raise RagStageError(
            "embedding_retrieval_failed",
            "Embedding/向量检索阶段失败；检查 embedding API 与索引兼容性。",
            cause=exc,
        ) from None
    try:
        selected = qualifying_sources(retrieved, min_score)
    except Exception as exc:
        raise RagStageError(
            "retrieval_filter_failed",
            "检索结果筛选阶段失败；检查索引返回的相似度数据。",
            cause=exc,
        ) from None
    if not selected:
        return None
    try:
        return query_engine.synthesize(query_bundle, selected)
    except Exception as exc:
        raise RagStageError(
            "llm_synthesis_failed",
            "LLM 回答生成阶段失败；检查 chat API 配置、模型与服务状态。",
            cause=exc,
        ) from None


def source_reference(number: int, metadata: Mapping[str, object], corpus_dir: Path) -> str:
    file_path = metadata.get("file_path")
    file_name = metadata.get("file_name")
    if file_path:
        source_path = Path(str(file_path))
        try:
            display_path = source_path.resolve().relative_to(corpus_dir.resolve())
        except (OSError, ValueError):
            display_path = Path(str(file_name)) if file_name else Path(source_path.name)
    elif file_name:
        display_path = Path(str(file_name))
    else:
        display_path = Path("unknown source")

    label = display_path.as_posix()
    page = None
    for key in ("page_label", "page_number", "page"):
        candidate = metadata.get(key)
        if candidate is not None and not isinstance(candidate, bool) and str(candidate).strip():
            page = candidate
            break
    if page is not None:
        label += f" — 第 {page} 页"
    section = metadata.get("section") or metadata.get("heading") or metadata.get("header_path")
    if section is not None and str(section).strip():
        label += f" — {section}"
    return f"[{number}] {label}"


def citation_source_references(
    source_nodes: Sequence[object] | None,
    corpus_dir: Path,
) -> list[str]:
    if not source_nodes:
        raise PoCError(
            "CitationQueryEngine 未返回引用 source_nodes；拒绝输出无法核对的来源。"
        )

    from llama_index.core.schema import MetadataMode

    references = []
    for number, source_node in enumerate(source_nodes, start=1):
        node = getattr(source_node, "node", None)
        if node is None:
            raise PoCError(
                "CitationQueryEngine 返回的 source_nodes 编号与提示来源不一致；"
                "拒绝输出未核对引用。"
            )
        content = node.get_content(metadata_mode=MetadataMode.NONE)
        prefix = f"Source {number}:\n"
        if not content.startswith(prefix):
            raise PoCError(
                "CitationQueryEngine 返回的 source_nodes 编号与提示来源不一致；"
                "拒绝输出未核对引用。"
            )
        metadata = getattr(node, "metadata", None)
        if not isinstance(metadata, Mapping):
            raise PoCError("CitationQueryEngine 返回的来源缺少可核对 metadata。")
        excerpt = re.sub(r"\s+", " ", content[len(prefix):]).strip()
        if not excerpt:
            raise PoCError("CitationQueryEngine 返回的来源缺少可核对文本摘录。")
        if len(excerpt) > 40:
            excerpt = excerpt[:39].rstrip() + "…"
        references.append(f'{source_reference(number, metadata, corpus_dir)} — “{excerpt}”')
    return references


_BARE_URL_RE = re.compile(
    r"(?:https?://|www\.)[A-Za-z0-9\-._~:/?#@!$&'()*+,;=%]+",
    re.IGNORECASE,
)
_URL_TRAILING_PUNCT = frozenset(".,;:!?'")


def _replace_bare_url(match: re.Match[str]) -> str:
    url = match.group(0)
    trailing: list[str] = []
    while url:
        last = url[-1]
        if last in _URL_TRAILING_PUNCT:
            trailing.append(last)
            url = url[:-1]
        elif last == ")" and url.count(")") > url.count("("):
            trailing.append(last)
            url = url[:-1]
        else:
            break
    suffix = "".join(reversed(trailing))
    return f"[外部链接已省略]{suffix}"


def strip_model_links(answer: str) -> str:
    answer = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", answer)
    return _BARE_URL_RE.sub(_replace_bare_url, answer)


def _model_http_client():
    import httpcore2 as httpcore
    import httpx2 as httpx
    from openai import DefaultHttpxClient

    class _LoopbackBackend(httpcore.SyncBackend):
        def connect_tcp(self, host: str, port: int, **kwargs):
            if host.rstrip(".") == "localhost":
                # Pin the localhost exception even if system name resolution is overridden.
                try:
                    return super().connect_tcp("::1", port, **kwargs)
                except (httpcore.ConnectError, httpcore.ConnectTimeout):
                    host = "127.0.0.1"
            return super().connect_tcp(host, port, **kwargs)

    def check_request(request: httpx.Request) -> None:
        _check_model_transport("模型端点", request.url.scheme, request.url.host)

    transport = httpx.HTTPTransport(trust_env=False)
    transport._pool._network_backend = _LoopbackBackend()
    return DefaultHttpxClient(
        follow_redirects=False,
        trust_env=False,
        transport=transport,
        event_hooks={"request": [check_request]},
    )


def _embedding_model(
    config: ApiConfig,
    *,
    timeout: float | None = None,
    max_retries: int | None = None,
):
    from llama_index.embeddings.openai_like import OpenAILikeEmbedding

    kwargs = {}
    if timeout is not None:
        kwargs["timeout"] = timeout
    if max_retries is not None:
        kwargs["max_retries"] = max_retries
    return OpenAILikeEmbedding(
        model_name=config.embedding_model,
        api_base=config.embedding_api_base,
        api_key=config.embedding_api_key,
        http_client=_model_http_client(),
        **kwargs,
    )


def _llm_model(
    config: ApiConfig,
    *,
    timeout: float | None = None,
    max_retries: int | None = None,
):
    from llama_index.llms.openai_like import OpenAILike

    kwargs = {}
    if timeout is not None:
        kwargs["timeout"] = timeout
    if max_retries is not None:
        kwargs["max_retries"] = max_retries
    return OpenAILike(
        model=config.llm_model,
        api_base=config.llm_api_base,
        api_key=config.llm_api_key,
        is_chat_model=True,
        is_function_calling_model=False,
        http_client=_model_http_client(),
        **kwargs,
    )


def _safe_summary_token(value: str | None, fallback: str) -> str:
    if not value:
        return fallback
    token = re.sub(r"[^A-Za-z0-9._:/@+-]", "_", value).strip("_")
    return token[:80] or fallback


def _safe_provider_name(api_base: str | None) -> str:
    if not api_base:
        return "未配置"
    try:
        hostname = urlsplit(api_base).hostname
    except ValueError:
        return "未知 provider"
    if not hostname:
        return "未知 provider"
    try:
        hostname = hostname.encode("idna").decode("ascii")
    except UnicodeError:
        return "未知 provider"
    return _safe_summary_token(hostname, "未知 provider")


def _print_config_summary(config: ApiConfig) -> None:
    print("通过：六项环境变量齐全，API base URL 格式有效。")
    print(
        "配置摘要："
        f" chat provider={_safe_provider_name(config.llm_api_base)}"
        f" model={_safe_summary_token(config.llm_model, '未命名模型')}；"
        f" embedding provider={_safe_provider_name(config.embedding_api_base)}"
        f" model={_safe_summary_token(config.embedding_model, '未命名模型')}"
    )


def _probe_chat_endpoint(config: ApiConfig) -> None:
    from llama_index.core.base.llms.types import ChatMessage, MessageRole

    llm = _llm_model(
        config,
        timeout=CONFIG_CHECK_TIMEOUT_SECONDS,
        max_retries=0,
    )
    # This fixed synthetic message contains no reader content or identifiers.
    llm.chat([ChatMessage(role=MessageRole.USER, content=CHAT_PROBE_TEXT)])


def _probe_embedding_endpoint(config: ApiConfig) -> None:
    embedding = _embedding_model(
        config,
        timeout=CONFIG_CHECK_TIMEOUT_SECONDS,
        max_retries=0,
    )
    vector = embedding.get_text_embedding(EMBEDDING_PROBE_TEXT)
    if vector is None or len(vector) == 0:
        raise ValueError("empty embedding")


def check_config(*, live: bool = False) -> None:
    """Check all six settings, optionally sending fixed probes to both APIs."""
    config = load_api_config(os.environ, require_llm=True)
    _print_config_summary(config)
    if not live:
        print("通过：仅完成本地配置格式检查，未发送网络请求。")
        return

    print(
        "远程探针：将向上述配置的 API 发送固定合成文本；会产生网络流量，可能产生费用。"
    )
    failures: list[str] = []
    try:
        _probe_chat_endpoint(config)
    except Exception:
        failures.append(
            "chat endpoint 未通过；请检查 API base、model、key、网络和 provider 兼容性。"
        )
    else:
        print("通过：LLM chat endpoint 最小请求。")

    try:
        _probe_embedding_endpoint(config)
    except Exception:
        failures.append(
            "embedding endpoint 未通过；请检查 API base、model、key、网络和 provider 兼容性。"
        )
    else:
        print("通过：embedding endpoint 最小请求。")

    if failures:
        raise PoCError(
            "远程 API 探针未全部通过（未显示 SDK 异常、响应正文或请求凭据）：\n"
            + "\n".join(f"- {failure}" for failure in failures)
        )

@contextmanager
def _index_parent_lock(index_dir: Path):
    # A writer can exit between renames, but the parent inode stays available.
    try:
        fd = os.open(index_dir.parent, os.O_RDONLY | os.O_DIRECTORY)
    except FileNotFoundError:
        yield
        return
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _recover_index_backup(index_dir: Path):
    if index_dir.exists() or index_dir.is_symlink():
        return None

    # Rename updates directory ctime, while mtime describes its contents.
    prefix = f".{index_dir.name}-old-"
    try:
        with os.scandir(index_dir.parent) as entries:
            backups = [
                (entry.stat(follow_symlinks=False).st_ctime_ns, entry.name)
                for entry in entries
                if entry.name.startswith(prefix) and entry.is_dir(follow_symlinks=False)
            ]
    except FileNotFoundError:
        return None
    if not backups:
        return None

    from llama_index.core import StorageContext
    from llama_index.core.data_structs.data_structs import IndexDict

    for _, name in sorted(backups, reverse=True):
        backup = index_dir.parent / name
        try:
            if any(not stat.S_ISREG(item.lstat().st_mode) for item in backup.iterdir()):
                continue
            storage = StorageContext.from_defaults(persist_dir=str(backup))
            indexes = storage.index_store.index_structs()
            if len(indexes) != 1 or not isinstance(indexes[0], IndexDict):
                continue
            nodes = indexes[0].nodes_dict
            vectors = storage.vector_store.data.embedding_dict
            if not nodes or any(
                not vectors.get(vector_id) or not storage.docstore.document_exists(node_id)
                for vector_id, node_id in nodes.items()
            ):
                continue
        except (AttributeError, KeyError, OSError, TypeError, ValueError):
            continue
        os.replace(backup, index_dir)
        return storage
    return None


def build_index(
    corpus_dir: Path,
    index_dir: Path,
    *,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
    chunk_overlap: int = DEFAULT_CHUNK_OVERLAP,
) -> None:
    target_dir = Path(index_dir)
    try:
        with _index_parent_lock(target_dir):
            _recover_index_backup(target_dir)
        validate_chunk_settings(chunk_size, chunk_overlap)
        files = supported_corpus_files(corpus_dir)
        config = load_api_config(os.environ, require_llm=False)
        configure_nltk_data_cache()

        from llama_index.core import SimpleDirectoryReader, StorageContext, VectorStoreIndex
        from llama_index.core.node_parser import SentenceSplitter
        from llama_index.core.vector_stores import SimpleVectorStore

        documents = SimpleDirectoryReader(
            input_files=[str(path) for path in files],
            filename_as_id=True,
        ).load_data()
        if not documents:
            raise PoCError("文档读取器没有从语料文件中提取到文本。")

        nodes = SentenceSplitter(
            chunk_size=chunk_size,
            chunk_overlap=chunk_overlap,
        ).get_nodes_from_documents(documents, show_progress=False)
        if not nodes:
            raise PoCError("文档未生成可索引文本块；请检查是否含可抽取文本。")

        storage_context = StorageContext.from_defaults(vector_store=SimpleVectorStore())
        index = VectorStoreIndex(
            nodes,
            storage_context=storage_context,
            embed_model=_embedding_model(config),
            show_progress=False,
        )
        target_dir.parent.mkdir(parents=True, exist_ok=True)
        stage_dir = Path(
            tempfile.mkdtemp(prefix=f".{target_dir.name}-stage-", dir=target_dir.parent)
        )
        try:
            index.storage_context.persist(persist_dir=str(stage_dir))
            for item in stage_dir.rglob("*"):
                if item.is_symlink():
                    continue
                if item.is_dir():
                    os.chmod(item, 0o755)
                elif item.is_file():
                    os.chmod(item, 0o644)
            with _index_parent_lock(target_dir):
                _recover_index_backup(target_dir)
                target_mode = (
                    stat.S_IMODE(target_dir.stat().st_mode)
                    if target_dir.exists() and not target_dir.is_symlink()
                    else 0o755
                )
                os.chmod(stage_dir, target_mode)
                backup_dir: Path | None = None
                if target_dir.exists() or target_dir.is_symlink():
                    backup_dir = Path(
                        tempfile.mkdtemp(prefix=f".{target_dir.name}-old-", dir=target_dir.parent)
                    )
                    backup_dir.rmdir()
                    os.replace(target_dir, backup_dir)
                try:
                    os.replace(stage_dir, target_dir)
                except BaseException:
                    if (
                        backup_dir is not None
                        and (backup_dir.exists() or backup_dir.is_symlink())
                        and not (target_dir.exists() or target_dir.is_symlink())
                    ):
                        os.replace(backup_dir, target_dir)
                    raise
                if backup_dir is not None:
                    if backup_dir.is_symlink():
                        backup_dir.unlink()
                    elif backup_dir.exists():
                        shutil.rmtree(backup_dir)
        finally:
            if stage_dir.exists():
                shutil.rmtree(stage_dir)
    except PoCError:
        raise
    except Exception:
        raise PoCError(
            "索引生成失败（文档抽取或 embedding API 请求失败）。未显示底层异常或 endpoint；"
            "请检查文档、API base/model/key、网络及 provider 兼容性。"
        ) from None

    print(f"索引已保存：{len(files)} 份文档，{len(nodes)} 个文本块；目录 {index_dir}")


def load_index(index_dir: Path, embedding_model):
    try:
        with _index_parent_lock(index_dir):
            storage_context = _recover_index_backup(index_dir)
            if storage_context is None:
                if not index_dir.is_dir() or not any(index_dir.iterdir()):
                    raise RagStageError(
                        "index_missing",
                        f"索引不存在：{index_dir}。请先运行 index 命令生成本地索引。",
                    )
                from llama_index.core import StorageContext

                storage_context = StorageContext.from_defaults(persist_dir=str(index_dir))

        from llama_index.core import load_index_from_storage

        return load_index_from_storage(storage_context, embed_model=embedding_model)
    except RagStageError:
        raise
    except Exception as exc:
        raise RagStageError(
            "index_load_failed",
            f"索引无法读取或不完整：{index_dir}。请检查索引文件和 embedding 模型。",
            cause=exc,
        ) from None


class RagResponder:
    def __init__(
        self,
        index_dir: Path | None = None,
        corpus_dir: Path | None = None,
        *,
        top_k: int = DEFAULT_TOP_K,
        min_score: float = DEFAULT_MIN_SCORE,
    ) -> None:
        if top_k <= 0:
            raise PoCError("--top-k 必须是正整数。")
        if not 0 <= min_score <= 1:
            raise PoCError("--min-score 必须在 0 到 1 之间。")
        self.index_dir = (
            Path(index_dir)
            if index_dir is not None
            else _env_path("RAG_INDEX_DIR", DEFAULT_INDEX_DIR)
        )
        self.corpus_dir = (
            Path(corpus_dir)
            if corpus_dir is not None
            else _env_path("RAG_CORPUS_DIR", DEFAULT_CORPUS_DIR)
        )
        self.min_score = min_score
        self._query_lock = threading.Lock()
        try:
            config = load_api_config(os.environ, require_llm=True)
        except PoCError as exc:
            raise RagStageError(
                "rag_configuration_invalid",
                str(exc),
                cause=exc,
            ) from None
        try:
            configure_nltk_data_cache()
        except Exception as exc:
            raise RagStageError(
                "rag_local_setup_failed",
                "RAG 本地运行环境准备失败；检查分词资源缓存和文件权限。",
                cause=exc,
            ) from None
        try:
            from llama_index.core.prompts import PromptTemplate
            from llama_index.core.query_engine import CitationQueryEngine

            self._embed_model = _embedding_model(
                config, timeout=RAG_REQUEST_TIMEOUT_SECONDS, max_retries=0
            )
            self._llm = _llm_model(
                config, timeout=RAG_REQUEST_TIMEOUT_SECONDS, max_retries=0
            )
            index = load_index(self.index_dir, self._embed_model)
            self.query_engine = CitationQueryEngine.from_args(
                index,
                llm=self._llm,
                embed_model=self._embed_model,
                similarity_top_k=top_k,
                citation_chunk_size=DEFAULT_CHUNK_SIZE,
                citation_chunk_overlap=DEFAULT_CHUNK_OVERLAP,
                citation_qa_template=PromptTemplate(
                    "Answer only from the provided source text. Do not use prior knowledge. "
                    "If the sources do not contain enough evidence, say so plainly. "
                    "Cite supported claims with the provided source numbers in [n] form. "
                    "Never invent or output URLs or links.\n\n"
                    "Sources:\n{context_str}\n\nQuestion: {query_str}\nAnswer: "
                ),
                citation_refine_template=PromptTemplate(
                    "Answer only from the provided source text and do not use prior knowledge. "
                    "If the sources do not contain enough evidence, say so plainly. "
                    "Cite supported claims with the provided source numbers in [n] form. "
                    "Never invent or output URLs or links.\n"
                    "Question: {query_str}\nExisting answer: {existing_answer}\n"
                    "Additional numbered sources:\n{context_msg}\n"
                    "Refine only when the new sources support it; otherwise retain the answer.\n"
                    "Answer: "
                ),
            )
        except PoCError:
            raise
        except Exception as exc:
            raise RagStageError(
                "rag_initialization_failed",
                "RAG 初始化失败；检查依赖、索引和配置。",
                cause=exc,
            ) from None

    def answer(self, question: str) -> str:
        if not isinstance(question, str) or not question.strip():
            raise RagStageError("empty_question", "Question must not be empty")
        try:
            from llama_index.core.schema import QueryBundle
        except Exception as exc:
            raise RagStageError(
                "query_setup_failed",
                "查询运行时准备失败；检查 LlamaIndex 依赖。",
                cause=exc,
            ) from None

        try:
            query_bundle = QueryBundle(question)
        except Exception as exc:
            raise RagStageError(
                "query_setup_failed",
                "查询参数准备失败。",
                cause=exc,
            ) from None

        with self._query_lock:
            query_engine = self.query_engine
            min_score = self.min_score
            corpus_dir = self.corpus_dir
            response = synthesize_if_supported(
                query_engine, query_bundle, min_score
            )
        if response is None:
            return ABSTENTION_TEXT

        try:
            answer = strip_model_links(str(response).strip())
        except Exception as exc:
            raise RagStageError(
                "answer_formatting_failed",
                "回答格式化阶段失败。",
                cause=exc,
            ) from None
        if not answer:
            raise RagStageError(
                "empty_llm_response", "LLM 返回空回答；没有可显示的答案。"
            )

        if answer == ABSTENTION_TEXT:
            return answer
        try:
            references = citation_source_references(
                getattr(response, "source_nodes", None), corpus_dir
            )
            cited = False
            for citation in re.finditer(r"\[([0-9]+)\]", answer):
                number = citation.group(1)
                if number.startswith("0") or int(number) > len(references):
                    raise PoCError("回答引用了不存在的来源编号；拒绝输出未核对引用。")
                cited = True
            if not cited:
                raise PoCError("回答缺少来源编号，无法核对引用。")
        except PoCError as exc:
            raise RagStageError(
                "citation_validation_failed",
                str(exc),
                cause=exc,
            ) from None
        except Exception as exc:
            raise RagStageError(
                "citation_validation_failed",
                "引用校验阶段发生内部错误；拒绝输出无法核对的回答。",
                cause=exc,
            ) from None
        return answer + "\n\n可核对来源：\n" + "\n".join(references)


def query_index(
    question: str,
    index_dir: Path,
    corpus_dir: Path,
    *,
    top_k: int = DEFAULT_TOP_K,
    min_score: float = DEFAULT_MIN_SCORE,
) -> None:
    responder = RagResponder(
        index_dir,
        corpus_dir,
        top_k=top_k,
        min_score=min_score,
    )
    print(responder.answer(question))



def _positive_int(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("请输入正整数。") from None
    if parsed <= 0:
        raise argparse.ArgumentTypeError("请输入正整数。")
    return parsed


def create_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="rag-poc",
        description="使用本地馆藏文档与 OpenAI-compatible 远程 API 的离线 RAG PoC。",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    config_parser = subparsers.add_parser(
        "check-config", help="检查六项配置格式；使用 --live 才请求远程 API"
    )
    config_mode = config_parser.add_mutually_exclusive_group()
    config_mode.add_argument(
        "--live",
        action="store_true",
        help="发送固定合成 chat/embedding 探针到配置的远程 API",
    )
    config_mode.add_argument(
        "--only-config",
        action="store_true",
        help="仅做本地配置格式检查（默认行为）",
    )

    index_parser = subparsers.add_parser("index", help="读取 PDF/TXT/Markdown 并离线持久化向量索引")
    index_parser.add_argument(
        "--corpus", type=Path, default=DEFAULT_CORPUS_DIR,
        help="语料目录。项目 corpus/ 只收录 0.*，独立目录无需该前缀。",
    )
    index_parser.add_argument("--index-dir", type=Path, default=DEFAULT_INDEX_DIR)
    index_parser.add_argument("--chunk-size", type=_positive_int, default=DEFAULT_CHUNK_SIZE)
    index_parser.add_argument("--chunk-overlap", type=int, default=DEFAULT_CHUNK_OVERLAP)

    query_parser = subparsers.add_parser("query", help="检索本地索引并回答问题")
    query_parser.add_argument("question", help="合成问题；不要提供真实读者消息、OpenID 或个人信息")
    query_parser.add_argument("--index-dir", type=Path, default=DEFAULT_INDEX_DIR)
    query_parser.add_argument("--corpus", type=Path, default=DEFAULT_CORPUS_DIR)
    query_parser.add_argument("--top-k", type=_positive_int, default=DEFAULT_TOP_K)
    query_parser.add_argument("--min-score", type=float, default=DEFAULT_MIN_SCORE)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    prev_level = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    try:
        args = create_parser().parse_args(argv)
        load_dotenv(ROOT_DIR / ".env", override=False)
        if args.command == "check-config":
            check_config(live=args.live)
        elif args.command == "index":
            build_index(
                args.corpus,
                args.index_dir,
                chunk_size=args.chunk_size,
                chunk_overlap=args.chunk_overlap,
            )
        else:
            query_index(
                args.question,
                args.index_dir,
                args.corpus,
                top_k=args.top_k,
                min_score=args.min_score,
            )
    except PoCError as exc:
        print(f"rag-poc: {exc}", file=sys.stderr)
        return 1
    finally:
        logging.disable(prev_level)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
