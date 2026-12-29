from __future__ import annotations

from collections.abc import Mapping
import time
from typing import Any

from .decision_client import (
    DEFAULT_DECISION_MODEL,
    DecisionAnswer,
    DecisionClientError,
    SystemOneClient,
    build_systemone_url,
)
from .model_config import CHAT_COMPATIBLE_PROTOCOLS, PROTOCOL_OPENAI_RESPONSES, SLOT_TIER1_DECISION, normalize_openai_base_url
from .monitor_support import (
    _is_timeout_error,
    sanitize_endpoint_url,
)

class MonitorDecisionMixin:
    """MonitorDecision responsibilities for ServiceMonitor."""

    def _probe_decision_api(self, mode: str) -> dict[str, Any]:
        primary = self._resolve_slot_primary(SLOT_TIER1_DECISION)
        if primary is not None:
            protocol = primary.protocol
            base_url = primary.provider.base_url
            api_key = primary.provider.api_key
            model = primary.model.model_name
        elif self._is_explicit_model_registry_active():
            return self._make_result(
                service_key="decision_api",
                probe_mode=mode,
                status="unconfigured",
                summary="模型配置 (models.json) 中未绑定 tier1_decision 槽位",
                detail={"slot": SLOT_TIER1_DECISION},
            )
        else:
            protocol = "systemone"
            base_url = self._env_str("SUPPORT_DECISION_BASE_URL")
            api_key = self._env_str("SUPPORT_DECISION_API_KEY")
            model = self._env_str("SUPPORT_DECISION_MODEL") or DEFAULT_DECISION_MODEL

        if not base_url or not api_key:
            return self._make_result(
                service_key="decision_api",
                probe_mode=mode,
                status="unconfigured",
                summary="未配置 SUPPORT_DECISION_BASE_URL / SUPPORT_DECISION_API_KEY",
                detail={"model": model},
            )

        if protocol in CHAT_COMPATIBLE_PROTOCOLS:
            proto_label = "OpenAI Responses" if protocol == PROTOCOL_OPENAI_RESPONSES else "OpenAI Chat"
            try:
                validated_base = self._validate_probe_base_url(base_url)
            except ValueError:
                return self._make_result(
                    service_key="decision_api",
                    probe_mode=mode,
                    status="down",
                    error_code="invalid_url",
                    summary=f"决策模型 {proto_label} Base URL 格式无效",
                    detail={"model": model, "protocol": protocol},
                )
            if mode == "light":
                eff_base = normalize_openai_base_url(validated_base, protocol)
                return self._probe_models_endpoint(
                    service_key="decision_api",
                    models_url=f"{eff_base}/models",
                    api_key=api_key,
                    model=model,
                    timeout=self.probe_timeout_seconds,
                    unsupported_summary="网关可达但未开放 /models，请用深度验证",
                )
            return self._probe_openai_chat_deep(
                service_key="decision_api",
                service_label=f"决策 API ({proto_label})",
                validated_base=validated_base,
                api_key=api_key,
                model=model,
                protocol=protocol,
                slow_threshold_ms=4000,
                extra_detail={"protocol": protocol},
            )

        try:
            validated_base = self._validate_probe_base_url(base_url)
            systemone_url = build_systemone_url(
                validated_base, allow_private=self._allow_private_urls()
            )
        except ValueError:
            return self._make_result(
                service_key="decision_api",
                probe_mode=mode,
                status="down",
                error_code="invalid_url",
                summary="SUPPORT_DECISION_BASE_URL 格式无效",
                detail={"model": model},
            )

        safe_systemone = sanitize_endpoint_url(systemone_url)
        if mode == "light":
            models_url = systemone_url.removesuffix("/systemone") + "/models"
            return self._probe_models_endpoint(
                service_key="decision_api",
                models_url=models_url,
                api_key=api_key,
                model=model,
                timeout=self.probe_timeout_seconds,
                unsupported_summary="网关可达但未开放 /v1/models，请用深度验证",
                require_model_listed=False,
            )

        # Deep mode: invoke SystemOneClient.evaluate (or injected decision_probe_fn)
        timeout = self.deep_timeout_seconds
        questions = {
            "route": {
                "type": "choice",
                "instructions": "健康检查，任选 ok 或 other。",
                "criteria": {"ok": "正常健康检查", "other": "其他"},
            }
        }
        started = time.monotonic()
        try:
            if self._decision_probe_fn is not None:
                raw_out = self._decision_probe_fn(
                    base_url=base_url,
                    api_key=api_key,
                    model=model,
                    state="开馆时间",
                    questions=questions,
                    timeout_seconds=timeout,
                )
                if isinstance(raw_out, tuple) and len(raw_out) == 2:
                    answers, duration_ms = raw_out
                else:
                    answers = raw_out
                    duration_ms = round((time.monotonic() - started) * 1000)
            else:
                client = SystemOneClient(
                    base_url=base_url,
                    api_key=api_key,
                    model=model,
                    timeout_seconds=timeout,
                    allow_private=self._allow_private_urls(),
                )
                answers, duration_ms = client.evaluate(
                    state="开馆时间",
                    questions=questions,
                    timeout_seconds=timeout,
                )
        except DecisionClientError as exc:
            latency_ms = round((time.monotonic() - started) * 1000)
            if exc.status_code in (401, 403):
                err_code = "auth_failed"
                summary = f"决策 API 鉴权失败（HTTP {exc.status_code}）"
            elif exc.reason_code == "timeout":
                err_code = "timeout"
                summary = "决策 API 深度验证超时"
            else:
                err_code = exc.reason_code or "decision_error"
                summary = f"决策 API 深度验证失败（{err_code}）"
            return self._make_result(
                service_key="decision_api",
                probe_mode="deep",
                status="down",
                latency_ms=latency_ms,
                http_status=exc.status_code,
                error_code=err_code,
                summary=summary,
                detail={"endpoint": safe_systemone, "model": model},
            )
        except Exception as exc:
            latency_ms = round((time.monotonic() - started) * 1000)
            if _is_timeout_error(exc):
                return self._make_result(
                    service_key="decision_api",
                    probe_mode="deep",
                    status="down",
                    latency_ms=latency_ms,
                    error_code="timeout",
                    summary="决策 API 深度验证超时",
                    detail={"endpoint": safe_systemone, "model": model},
                )
            return self._make_result(
                service_key="decision_api",
                probe_mode="deep",
                status="down",
                latency_ms=latency_ms,
                error_code=f"transport_{type(exc).__name__}",
                summary=f"决策 API 深度验证失败（{type(exc).__name__}）",
                detail={"endpoint": safe_systemone, "model": model},
            )

        latency_ms = max(0, int(duration_ms)) if duration_ms is not None else round((time.monotonic() - started) * 1000)
        route_answer = answers.get("route") if isinstance(answers, Mapping) else None
        if isinstance(route_answer, DecisionAnswer):
            choice = route_answer.choice
        elif isinstance(route_answer, Mapping):
            choice = route_answer.get("choice")
        elif isinstance(route_answer, str):
            choice = route_answer
        else:
            choice = None
        if isinstance(choice, str):
            choice = choice.strip()

        if choice not in {"ok", "other"}:
            return self._make_result(
                service_key="decision_api",
                probe_mode="deep",
                status="down",
                latency_ms=latency_ms,
                http_status=200,
                error_code="invalid_decision_response",
                summary="决策模型未返回合法 choice 选项",
                detail={"endpoint": safe_systemone, "model": model},
            )

        is_slow = latency_ms > 4000
        return self._make_result(
            service_key="decision_api",
            probe_mode="deep",
            status="degraded" if is_slow else "ok",
            latency_ms=latency_ms,
            http_status=200,
            error_code="high_latency" if is_slow else "",
            summary=(
                f"决策模型推理正常但响应较慢（{latency_ms}ms，choice={choice}）"
                if is_slow
                else f"决策模型深度验证通过（choice={choice}）"
            ),
            detail={"endpoint": safe_systemone, "model": model, "choice": choice},
        )
