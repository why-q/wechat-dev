"""Tier 2 model configuration and embedding runtime setup."""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import shutil
import tempfile
import threading
from typing import Any, Mapping, Sequence

from .knowledge_corpus import DEFAULT_RAG_TIMEOUT_SECONDS, KnowledgeError
from .llm_client import UnifiedModelRouter
from .model_config import CHAT_COMPATIBLE_PROTOCOLS, ModelRegistry, SLOT_RAG_EMBEDDING
from .shared import build_ssrf_safe_httpx_client, validate_http_base_url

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
