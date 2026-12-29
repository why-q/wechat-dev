from __future__ import annotations

import argparse
import ipaddress
import os
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from urllib.parse import urlsplit

def check_model_transport(name: str, scheme: str, host: str, *, error_type) -> None:
    if scheme == "https":
        return
    if scheme != "http":
        raise error_type(f"{name} 仅支持 HTTPS 或环回 HTTP。")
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
    raise error_type(f"{name} 必须使用 HTTPS。只有环回地址可以使用 HTTP。")

def validate_api_base(name: str, value: str, *, error_type, check_model_transport) -> None:
    if any(char.isspace() or ord(char) < 0x20 or ord(char) == 0x7F for char in value):
        raise error_type(f"{name} 必须是有效的 http(s) OpenAI-compatible API base URL。")
    try:
        parts = urlsplit(value)
        # Accessing port forces urlsplit to reject malformed numeric ports.
        _ = parts.port
    except ValueError:
        raise error_type(
            f"{name} 必须是有效的 http(s) OpenAI-compatible API base URL。"
        ) from None
    host = parts.hostname
    if parts.scheme not in {"http", "https"} or not host:
        raise error_type(f"{name} 必须是有效的 http(s) OpenAI-compatible API base URL。")
    if (
        parts.username
        or parts.password
        or "@" in parts.netloc
        or "?" in value
        or "#" in value
    ):
        raise error_type(
            f"{name} 不可包含用户名、密码、query 或 fragment；凭据应放在对应 API_KEY 变量。"
        )
    check_model_transport(name, parts.scheme, host)

def supported_corpus_files(corpus_dir: Path, *, default_corpus_dir: Path, supported_suffixes, error_type) -> list[Path]:
    absolute = corpus_dir.absolute()
    if any(parent.is_symlink() for parent in reversed(absolute.parents)) or absolute.is_symlink():
        raise error_type(f"语料目录不能经过符号链接：{corpus_dir}")
    if not corpus_dir.is_dir():
        raise error_type(f"语料目录不存在或不是目录：{corpus_dir}")
    tier2_only = Path(os.path.abspath(corpus_dir)) == default_corpus_dir
    files: list[Path] = []
    has_regular_file = False
    for directory, _, names in os.walk(corpus_dir, followlinks=False):
        for name in names:
            path = Path(directory) / name
            if path.is_symlink() or not path.is_file():
                continue
            has_regular_file = True
            if path.suffix.lower() in supported_suffixes and (not tier2_only or name.startswith("0.")):
                files.append(path)
    if files:
        return sorted(files)
    if tier2_only:
        raise error_type(f"项目语料目录中没有受支持的 `0.` 开头文件：{corpus_dir}")
    if has_regular_file:
        raise error_type(
            f"语料目录没有受支持的文件；仅支持可抽取文本的 PDF、TXT、Markdown：{corpus_dir}"
        )
    raise error_type(
        f"语料目录为空：{corpus_dir}。请先添加公开 PDF、TXT 或 Markdown 文档。"
    )

def validate_chunk_settings(chunk_size: int, chunk_overlap: int, *, error_type) -> None:
    if chunk_size <= 0:
        raise error_type("--chunk-size 必须是正整数。")
    if chunk_overlap < 0 or chunk_overlap >= chunk_size:
        raise error_type("--chunk-overlap 必须大于等于 0 且小于 --chunk-size。")

def qualifying_sources(source_nodes: Sequence[object], min_score: float) -> list[object]:
    return [
        source
        for source in source_nodes
        if getattr(source, "score", None) is not None
        and float(source.score) >= min_score
    ]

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
    *,
    error_type,
    source_reference,
) -> list[str]:
    if not source_nodes:
        raise error_type(
            "CitationQueryEngine 未返回引用 source_nodes；拒绝输出无法核对的来源。"
        )

    from llama_index.core.schema import MetadataMode

    references = []
    for number, source_node in enumerate(source_nodes, start=1):
        node = getattr(source_node, "node", None)
        if node is None:
            raise error_type(
                "CitationQueryEngine 返回的 source_nodes 编号与提示来源不一致；"
                "拒绝输出未核对引用。"
            )
        content = node.get_content(metadata_mode=MetadataMode.NONE)
        prefix = f"Source {number}:\n"
        if not content.startswith(prefix):
            raise error_type(
                "CitationQueryEngine 返回的 source_nodes 编号与提示来源不一致；"
                "拒绝输出未核对引用。"
            )
        metadata = getattr(node, "metadata", None)
        if not isinstance(metadata, Mapping):
            raise error_type("CitationQueryEngine 返回的来源缺少可核对 metadata。")
        excerpt = re.sub(r"\s+", " ", content[len(prefix):]).strip()
        if not excerpt:
            raise error_type("CitationQueryEngine 返回的来源缺少可核对文本摘录。")
        if len(excerpt) > 40:
            excerpt = excerpt[:39].rstrip() + "…"
        references.append(f'{source_reference(number, metadata, corpus_dir)} — “{excerpt}”')
    return references

def replace_bare_url(match: re.Match[str], trailing_punct: frozenset[str]) -> str:
    url = match.group(0)
    trailing: list[str] = []
    while url:
        last = url[-1]
        if last in trailing_punct:
            trailing.append(last)
            url = url[:-1]
        elif last == ")" and url.count(")") > url.count("("):
            trailing.append(last)
            url = url[:-1]
        else:
            break
    suffix = "".join(reversed(trailing))
    return f"[外部链接已省略]{suffix}"

def strip_model_links(answer: str, *, bare_url_re, replace_bare_url) -> str:
    answer = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", answer)
    return bare_url_re.sub(replace_bare_url, answer)

def safe_summary_token(value: str | None, fallback: str) -> str:
    if not value:
        return fallback
    token = re.sub(r"[^A-Za-z0-9._:/@+-]", "_", value).strip("_")
    return token[:80] or fallback

def safe_provider_name(api_base: str | None, *, safe_summary_token) -> str:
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
    return safe_summary_token(hostname, "未知 provider")

def print_config_summary(config, *, safe_provider_name, safe_summary_token) -> None:
    print("通过：六项环境变量齐全，API base URL 格式有效。")
    print(
        "配置摘要："
        f" chat provider={safe_provider_name(config.llm_api_base)}"
        f" model={safe_summary_token(config.llm_model, '未命名模型')}；"
        f" embedding provider={safe_provider_name(config.embedding_api_base)}"
        f" model={safe_summary_token(config.embedding_model, '未命名模型')}"
    )

def probe_chat_endpoint(config, *, llm_model, timeout: float, chat_probe_text: str) -> None:
    from llama_index.core.base.llms.types import ChatMessage, MessageRole

    llm = llm_model(
        config,
        timeout=timeout,
        max_retries=0,
    )
    # This fixed synthetic message contains no reader content or identifiers.
    llm.chat([ChatMessage(role=MessageRole.USER, content=chat_probe_text)])

def probe_embedding_endpoint(config, *, embedding_model, timeout: float, embedding_probe_text: str) -> None:
    embedding = embedding_model(
        config,
        timeout=timeout,
        max_retries=0,
    )
    vector = embedding.get_text_embedding(embedding_probe_text)
    if vector is None or len(vector) == 0:
        raise ValueError("empty embedding")

def check_config(
    *, live: bool = False, load_api_config, print_config_summary, probe_chat_endpoint,
    probe_embedding_endpoint, error_type, environ,
) -> None:
    """Check all six settings, optionally sending fixed probes to both APIs."""
    config = load_api_config(environ, require_llm=True)
    print_config_summary(config)
    if not live:
        print("通过：仅完成本地配置格式检查，未发送网络请求。")
        return

    print(
        "远程探针：将向上述配置的 API 发送固定合成文本；会产生网络流量，可能产生费用。"
    )
    failures: list[str] = []
    try:
        probe_chat_endpoint(config)
    except Exception:
        failures.append(
            "chat endpoint 未通过；请检查 API base、model、key、网络和 provider 兼容性。"
        )
    else:
        print("通过：LLM chat endpoint 最小请求。")

    try:
        probe_embedding_endpoint(config)
    except Exception:
        failures.append(
            "embedding endpoint 未通过；请检查 API base、model、key、网络和 provider 兼容性。"
        )
    else:
        print("通过：embedding endpoint 最小请求。")

    if failures:
        raise error_type(
            "远程 API 探针未全部通过（未显示 SDK 异常、响应正文或请求凭据）：\n"
            + "\n".join(f"- {failure}" for failure in failures)
        )

def positive_int(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("请输入正整数。") from None
    if parsed <= 0:
        raise argparse.ArgumentTypeError("请输入正整数。")
    return parsed

def create_parser(
    *, default_corpus_dir: Path, default_index_dir: Path, default_chunk_size: int,
    default_chunk_overlap: int, default_top_k: int, default_min_score: float, positive_int,
) -> argparse.ArgumentParser:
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
        "--corpus", type=Path, default=default_corpus_dir,
        help="语料目录。项目 corpus/ 只收录 0.*，独立目录无需该前缀。",
    )
    index_parser.add_argument("--index-dir", type=Path, default=default_index_dir)
    index_parser.add_argument("--chunk-size", type=positive_int, default=default_chunk_size)
    index_parser.add_argument("--chunk-overlap", type=int, default=default_chunk_overlap)

    query_parser = subparsers.add_parser("query", help="检索本地索引并回答问题")
    query_parser.add_argument("question", help="合成问题；不要提供真实读者消息、OpenID 或个人信息")
    query_parser.add_argument("--index-dir", type=Path, default=default_index_dir)
    query_parser.add_argument("--corpus", type=Path, default=default_corpus_dir)
    query_parser.add_argument("--top-k", type=positive_int, default=default_top_k)
    query_parser.add_argument("--min-score", type=float, default=default_min_score)

    return parser

def query_index(
    question: str,
    index_dir: Path,
    corpus_dir: Path,
    *,
    top_k: int,
    min_score: float,
    responder_factory,
) -> None:
    responder = responder_factory(
        index_dir,
        corpus_dir,
        top_k=top_k,
        min_score=min_score,
    )
    print(responder.answer(question))
