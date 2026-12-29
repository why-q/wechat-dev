from __future__ import annotations

import time
from typing import Any

from .model_config import SLOT_RAG_EMBEDDING, SLOT_TIER2_RAG_CHAT, normalize_openai_base_url
from .monitor_support import (
    _is_timeout_error,
    _parse_json_body,
    sanitize_endpoint_url,
)

class MonitorRagMixin:
    """MonitorRag responsibilities for ServiceMonitor."""

    def _probe_rag_llm_api(self, mode: str) -> dict[str, Any]:
        primary = self._resolve_slot_primary(SLOT_TIER2_RAG_CHAT)
        if primary is not None:
            protocol = primary.protocol
            base_url = primary.provider.base_url
            api_key = primary.provider.api_key
            model = primary.model.model_name
        elif self._is_explicit_model_registry_active():
            return self._make_result(
                service_key="rag_llm_api",
                probe_mode=mode,
                status="unconfigured",
                summary="模型配置 (models.json) 中未绑定 tier2_rag_chat 槽位",
                detail={"slot": SLOT_TIER2_RAG_CHAT},
            )
        else:
            protocol = "openai_chat"
            base_url = self._env_str("RAG_LLM_API_BASE")
            api_key = self._env_str("RAG_LLM_API_KEY")
            model = self._env_str("RAG_LLM_MODEL")
        if not base_url or not api_key or not model:
            return self._make_result(
                service_key="rag_llm_api",
                probe_mode=mode,
                status="unconfigured",
                summary="未配置 RAG_LLM_API_BASE / RAG_LLM_API_KEY / RAG_LLM_MODEL",
                detail={"model": model},
            )

        try:
            validated_base = self._validate_probe_base_url(base_url)
        except ValueError:
            return self._make_result(
                service_key="rag_llm_api",
                probe_mode=mode,
                status="down",
                error_code="invalid_url",
                summary="RAG_LLM_API_BASE 格式无效",
                detail={"model": model},
            )

        if mode == "light":
            eff_base = normalize_openai_base_url(validated_base, protocol)
            return self._probe_models_endpoint(
                service_key="rag_llm_api",
                models_url=f"{eff_base}/models",
                api_key=api_key,
                model=model,
                timeout=self.probe_timeout_seconds,
                unsupported_summary="网关可达但未开放 /models，请用深度验证",
            )

        return self._probe_openai_chat_deep(
            service_key="rag_llm_api",
            service_label="RAG LLM",
            validated_base=validated_base,
            api_key=api_key,
            model=model,
            protocol=protocol,
            slow_threshold_ms=6000,
            extra_detail={"protocol": protocol},
        )

    def _probe_rag_embedding_api(self, mode: str) -> dict[str, Any]:
        primary = self._resolve_slot_primary(SLOT_RAG_EMBEDDING)
        if primary is not None:
            protocol = primary.protocol
            base_url = primary.provider.base_url
            api_key = primary.provider.api_key
            model = primary.model.model_name
        elif self._is_explicit_model_registry_active():
            return self._make_result(
                service_key="rag_embedding_api",
                probe_mode=mode,
                status="unconfigured",
                summary="模型配置 (models.json) 中未绑定 rag_embedding 槽位",
                detail={"slot": SLOT_RAG_EMBEDDING},
            )
        else:
            protocol = "openai_chat"
            base_url = self._env_str("RAG_EMBEDDING_API_BASE")
            api_key = self._env_str("RAG_EMBEDDING_API_KEY")
            model = self._env_str("RAG_EMBEDDING_MODEL")
        if not base_url or not api_key or not model:
            return self._make_result(
                service_key="rag_embedding_api",
                probe_mode=mode,
                status="unconfigured",
                summary="未配置 RAG_EMBEDDING_API_BASE / RAG_EMBEDDING_API_KEY / RAG_EMBEDDING_MODEL",
                detail={"model": model},
            )

        try:
            validated_base = self._validate_probe_base_url(base_url)
        except ValueError:
            return self._make_result(
                service_key="rag_embedding_api",
                probe_mode=mode,
                status="down",
                error_code="invalid_url",
                summary="RAG_EMBEDDING_API_BASE 格式无效",
                detail={"model": model},
            )

        eff_base = normalize_openai_base_url(validated_base, protocol)
        if mode == "light":
            return self._probe_models_endpoint(
                service_key="rag_embedding_api",
                models_url=f"{eff_base}/models",
                api_key=api_key,
                model=model,
                timeout=self.probe_timeout_seconds,
                unsupported_summary="网关可达但未开放 /models，请用深度验证",
            )

        embed_url = f"{eff_base}/embeddings"
        safe_endpoint = sanitize_endpoint_url(embed_url)
        started = time.monotonic()
        try:
            resp = self._perform_http(
                "POST",
                embed_url,
                headers={"Authorization": f"Bearer {api_key}"},
                json_body={"model": model, "input": "健康检查"},
                timeout=self.deep_timeout_seconds,
            )
        except Exception as exc:
            latency_ms = round((time.monotonic() - started) * 1000)
            if _is_timeout_error(exc):
                return self._make_result(
                    service_key="rag_embedding_api",
                    probe_mode="deep",
                    status="down",
                    latency_ms=latency_ms,
                    error_code="timeout",
                    summary="RAG Embedding 深度验证请求超时",
                    detail={"endpoint": safe_endpoint, "model": model},
                )
            return self._make_result(
                service_key="rag_embedding_api",
                probe_mode="deep",
                status="down",
                latency_ms=latency_ms,
                error_code=f"transport_{type(exc).__name__}",
                summary=f"RAG Embedding 连接失败（{type(exc).__name__}）",
                detail={"endpoint": safe_endpoint, "model": model},
            )

        latency_ms = resp.latency_ms if resp.latency_ms is not None else round((time.monotonic() - started) * 1000)
        code = resp.status_code
        if code in (401, 403):
            return self._make_result(
                service_key="rag_embedding_api",
                probe_mode="deep",
                status="down",
                latency_ms=latency_ms,
                http_status=code,
                error_code="auth_failed",
                summary=f"RAG Embedding 鉴权失败（HTTP {code}）",
                detail={"endpoint": safe_endpoint, "model": model},
            )
        if code != 200:
            return self._make_result(
                service_key="rag_embedding_api",
                probe_mode="deep",
                status="down",
                latency_ms=latency_ms,
                http_status=code,
                error_code=f"http_{code}",
                summary=f"RAG Embedding 深度验证返回 HTTP {code}",
                detail={"endpoint": safe_endpoint, "model": model},
            )

        try:
            data = _parse_json_body(resp.body)
        except (UnicodeDecodeError, ValueError):
            return self._make_result(
                service_key="rag_embedding_api",
                probe_mode="deep",
                status="down",
                latency_ms=latency_ms,
                http_status=code,
                error_code="invalid_json",
                summary="RAG Embedding 返回非 JSON 响应",
                detail={"endpoint": safe_endpoint, "model": model},
            )

        items = data.get("data") if isinstance(data, dict) else None
        first = items[0] if isinstance(items, list) and len(items) > 0 and isinstance(items[0], dict) else None
        embedding = first.get("embedding") if isinstance(first, dict) else None
        if not isinstance(embedding, list) or len(embedding) == 0:
            return self._make_result(
                service_key="rag_embedding_api",
                probe_mode="deep",
                status="down",
                latency_ms=latency_ms,
                http_status=code,
                error_code="invalid_embedding_response",
                summary="RAG Embedding 响应缺少有效向量数组",
                detail={"endpoint": safe_endpoint, "model": model},
            )

        dimensions = len(embedding)
        is_slow = latency_ms > 5000
        return self._make_result(
            service_key="rag_embedding_api",
            probe_mode="deep",
            status="degraded" if is_slow else "ok",
            latency_ms=latency_ms,
            http_status=code,
            error_code="high_latency" if is_slow else "",
            summary=(
                f"RAG Embedding 推理正常但延迟较高（{latency_ms}ms，维度 {dimensions}）"
                if is_slow
                else f"RAG Embedding 深度验证通过（维度 {dimensions}）"
            ),
            detail={
                "endpoint": safe_endpoint,
                "model": model,
                "dimensions": dimensions,
            },
        )
