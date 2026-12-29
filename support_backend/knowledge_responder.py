"""Citation-verified Tier 2 retrieval and answer orchestration."""

from __future__ import annotations

import logging
import os
from pathlib import Path
import threading
from typing import Any, Callable, Mapping

from . import knowledge_config as _knowledge_config
from . import knowledge_index as _knowledge_index
from .knowledge_corpus import (
    DEFAULT_LONG_ANSWER_CHARS,
    DEFAULT_MIN_SCORE,
    DEFAULT_RAG_TIMEOUT_SECONDS,
    DEFAULT_TOP_K,
    KnowledgeError,
    Tier2Result,
    _campus_contact_answer,
    _coerce_finite_score,
    _extract_json_object,
    _is_real_index,
    format_grounded_answer,
    is_campus_contact_question,
    strip_model_urls,
)
from .llm_client import ModelRouterError, UnifiedModelRouter, _safe_exc_code
from .model_config import SLOT_TIER2_RAG_CHAT
from .runtime_logs import log_debug, log_warning
from .shared import build_ssrf_safe_httpx_client

_LOGGER = logging.getLogger("uvicorn.error")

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
        config = _knowledge_config._resolve_knowledge_config(
            env_map,
            model_router=model_router,
            require_llm=(model_router is None),
        )
        _knowledge_config._configure_nltk_if_present()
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

        embed_model = _knowledge_config._build_embed_model(
            config,
            model_router=model_router,
            timeout_seconds=timeout_seconds,
        )
        legacy_http_clients: list[Any] = []
        embed_http_client = _knowledge_config._extract_legacy_http_client(embed_model)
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
            with _knowledge_index._read_tier2_index(self.index_dir):
                storage_context = StorageContext.from_defaults(persist_dir=str(self.index_dir))
                index = load_index_from_storage(storage_context, embed_model=embed_model)
            retriever = index.as_retriever(similarity_top_k=self.top_k)
        except Exception:
            for client in legacy_http_clients:
                _knowledge_config._close_http_client_quietly(client)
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
            _knowledge_config._close_http_client_quietly(client)

    def reload_from_dir(self, index_dir: Path | None = None) -> None:
        """Thread-safely reload the vector retriever and refresh embedding config if changed."""
        target = Path(index_dir) if index_dir is not None else self.index_dir
        new_embed_client: Any | None = None
        try:
            with _knowledge_index._read_tier2_index(target):
                from llama_index.core import Settings, StorageContext, load_index_from_storage

                router = getattr(self, "_model_router", None)
                env_map = os.environ if getattr(self, "_env", None) is None else self._env
                with self._lock:
                    embed_model = self._embed_model
                    new_sig = getattr(self, "_embed_signature", None)
                    new_version = getattr(self, "_router_version", None)

                try:
                    resolved_cfg = _knowledge_config._resolve_knowledge_config(env_map, model_router=router, require_llm=False)
                except KnowledgeError as exc:
                    if exc.code == "rag_config_invalid" or _knowledge_config._is_explicit_file_config_active(router):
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
                        embed_model = _knowledge_config._build_embed_model(
                            resolved_cfg,
                            model_router=router,
                            timeout_seconds=getattr(self, "_timeout_seconds", DEFAULT_RAG_TIMEOUT_SECONDS),
                        )
                        new_embed_client = _knowledge_config._extract_legacy_http_client(embed_model)
                        new_sig = candidate_sig
                        new_version = current_version

                if embed_model is None:
                    raise KnowledgeError("rag_config_missing", "Embedding 槽位未配置或已禁用")

                storage_context = StorageContext.from_defaults(persist_dir=str(target))
                index = load_index_from_storage(storage_context, embed_model=embed_model)
                new_retriever = index.as_retriever(similarity_top_k=self.top_k)
        except Exception:
            _knowledge_config._close_http_client_quietly(new_embed_client)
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
            resolved_cfg = _knowledge_config._resolve_knowledge_config(
                env_map,
                model_router=router,
                require_llm=False,
            )
        except KnowledgeError as exc:
            if exc.code == "rag_config_invalid" or _knowledge_config._is_explicit_file_config_active(router):
                self._clear_embed_model_locked()
                raise
            return

        candidate_sig = resolved_cfg.embed_signature
        if candidate_sig != getattr(self, "_embed_signature", None) or getattr(self, "_retriever", None) is None:
            new_embed = _knowledge_config._build_embed_model(
                resolved_cfg,
                model_router=router,
                timeout_seconds=getattr(self, "_timeout_seconds", DEFAULT_RAG_TIMEOUT_SECONDS),
            )
            new_embed_client = _knowledge_config._extract_legacy_http_client(new_embed)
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
