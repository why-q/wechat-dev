from __future__ import annotations

import time
from collections.abc import Mapping
from typing import Any

from .model_config import PROTOCOL_OPENAI_RESPONSES, normalize_openai_base_url
from .monitor_support import (
    _extract_model_ids,
    _is_chat_deep_param_rejection,
    _is_timeout_error,
    _parse_json_body,
    sanitize_endpoint_url,
)

class MonitorModelsMixin:
    """MonitorModels responsibilities for ServiceMonitor."""

    def _probe_models_endpoint(
        self,
        *,
        service_key: str,
        models_url: str,
        api_key: str,
        model: str,
        timeout: float,
        unsupported_summary: str,
        require_model_listed: bool = True,
    ) -> dict[str, Any]:
        safe_endpoint = sanitize_endpoint_url(models_url)
        started = time.monotonic()
        try:
            resp = self._perform_http(
                "GET",
                models_url,
                headers={"Authorization": f"Bearer {api_key}"},
                timeout=timeout,
            )
        except Exception as exc:
            latency_ms = round((time.monotonic() - started) * 1000)
            if _is_timeout_error(exc):
                return self._make_result(
                    service_key=service_key,
                    probe_mode="light",
                    status="down",
                    latency_ms=latency_ms,
                    error_code="timeout",
                    summary="模型清单探测超时",
                    detail={"endpoint": safe_endpoint, "model": model},
                )
            return self._make_result(
                service_key=service_key,
                probe_mode="light",
                status="down",
                latency_ms=latency_ms,
                error_code=f"transport_{type(exc).__name__}",
                summary=f"网关连接失败（{type(exc).__name__}）",
                detail={"endpoint": safe_endpoint, "model": model},
            )

        latency_ms = resp.latency_ms if resp.latency_ms is not None else round((time.monotonic() - started) * 1000)
        code = resp.status_code

        if code in (401, 403):
            return self._make_result(
                service_key=service_key,
                probe_mode="light",
                status="down",
                latency_ms=latency_ms,
                http_status=code,
                error_code="auth_failed",
                summary=f"鉴权失败（HTTP {code}），请检查 API Key",
                detail={"endpoint": safe_endpoint, "model": model},
            )
        if code in (404, 405):
            return self._make_result(
                service_key=service_key,
                probe_mode="light",
                status="degraded",
                latency_ms=latency_ms,
                http_status=code,
                error_code="models_endpoint_unsupported",
                summary=unsupported_summary,
                detail={"endpoint": safe_endpoint, "model": model},
            )
        if code != 200:
            return self._make_result(
                service_key=service_key,
                probe_mode="light",
                status="down",
                latency_ms=latency_ms,
                http_status=code,
                error_code=f"http_{code}",
                summary=f"网关返回异常状态 HTTP {code}",
                detail={"endpoint": safe_endpoint, "model": model},
            )

        try:
            data = _parse_json_body(resp.body)
        except (UnicodeDecodeError, ValueError):
            return self._make_result(
                service_key=service_key,
                probe_mode="light",
                status="down",
                latency_ms=latency_ms,
                http_status=code,
                error_code="invalid_json",
                summary="网关 /models 返回非 JSON 响应",
                detail={"endpoint": safe_endpoint, "model": model},
            )

        model_ids = _extract_model_ids(data)
        detail: dict[str, Any] = {
            "endpoint": safe_endpoint,
            "model": model,
            "model_count": len(model_ids),
        }
        model_listed = bool(model_ids and model in model_ids)
        if model_ids and not model_listed and require_model_listed:
            detail["model_listed"] = False
            return self._make_result(
                service_key=service_key,
                probe_mode="light",
                status="degraded",
                latency_ms=latency_ms,
                http_status=code,
                error_code="model_not_listed",
                summary=f"网关可达，但模型列表未包含 {model}",
                detail=detail,
            )

        detail["model_listed"] = model_listed
        if latency_ms > 3000:
            return self._make_result(
                service_key=service_key,
                probe_mode="light",
                status="degraded",
                latency_ms=latency_ms,
                http_status=code,
                error_code="high_latency",
                summary=f"网关可达但延迟较高（{latency_ms}ms）",
                detail=detail,
            )

        if model_listed:
            summary = f"网关可达，已确认模型 {model}（共 {len(model_ids)} 个模型）"
        elif model_ids:
            summary = "网关与鉴权正常（/models 未列决策模型，可按需深度验证）"
        else:
            summary = f"网关可达（{safe_endpoint}）"
        return self._make_result(
            service_key=service_key,
            probe_mode="light",
            status="ok",
            latency_ms=latency_ms,
            http_status=code,
            summary=summary,
            detail=detail,
        )

    def _probe_openai_chat_deep(
        self,
        *,
        service_key: str,
        service_label: str,
        validated_base: str,
        api_key: str,
        model: str,
        protocol: str = "openai_chat",
        slow_threshold_ms: int = 6000,
        extra_detail: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        is_responses = protocol == PROTOCOL_OPENAI_RESPONSES
        eff_base = normalize_openai_base_url(validated_base, protocol)
        target_url = f"{eff_base}/responses" if is_responses else f"{eff_base}/chat/completions"
        request_body: dict[str, Any] = (
            {
                "model": model,
                "input": [{"role": "user", "content": "ping"}],
                "max_output_tokens": 16,
                "store": False,
            }
            if is_responses
            else {
                "model": model,
                "messages": [{"role": "user", "content": "ping"}],
                "max_tokens": 4,
                "temperature": 0,
            }
        )
        safe_endpoint = sanitize_endpoint_url(target_url)
        base_detail: dict[str, Any] = {"endpoint": safe_endpoint, "model": model}
        if extra_detail:
            base_detail.update(extra_detail)
        started = time.monotonic()
        try:
            resp = self._perform_http(
                "POST",
                target_url,
                headers={"Authorization": f"Bearer {api_key}"},
                json_body=request_body,
                timeout=self.deep_timeout_seconds,
            )
            if not is_responses and _is_chat_deep_param_rejection(resp):
                resp = self._perform_http(
                    "POST",
                    target_url,
                    headers={"Authorization": f"Bearer {api_key}"},
                    json_body={
                        "model": model,
                        "messages": [{"role": "user", "content": "ping"}],
                    },
                    timeout=self.deep_timeout_seconds,
                )
        except Exception as exc:
            latency_ms = round((time.monotonic() - started) * 1000)
            if _is_timeout_error(exc):
                return self._make_result(
                    service_key=service_key,
                    probe_mode="deep",
                    status="down",
                    latency_ms=latency_ms,
                    error_code="timeout",
                    summary=f"{service_label} 深度验证请求超时",
                    detail=base_detail,
                )
            return self._make_result(
                service_key=service_key,
                probe_mode="deep",
                status="down",
                latency_ms=latency_ms,
                error_code=f"transport_{type(exc).__name__}",
                summary=f"{service_label} 连接失败（{type(exc).__name__}）",
                detail=base_detail,
            )

        latency_ms = resp.latency_ms if resp.latency_ms is not None else round((time.monotonic() - started) * 1000)
        code = resp.status_code
        if code in (401, 403):
            return self._make_result(
                service_key=service_key,
                probe_mode="deep",
                status="down",
                latency_ms=latency_ms,
                http_status=code,
                error_code="auth_failed",
                summary=f"{service_label} 鉴权失败（HTTP {code}）",
                detail=base_detail,
            )
        if code != 200:
            return self._make_result(
                service_key=service_key,
                probe_mode="deep",
                status="down",
                latency_ms=latency_ms,
                http_status=code,
                error_code=f"http_{code}",
                summary=f"{service_label} 深度验证返回 HTTP {code}",
                detail=base_detail,
            )

        try:
            data = _parse_json_body(resp.body)
        except (UnicodeDecodeError, ValueError):
            return self._make_result(
                service_key=service_key,
                probe_mode="deep",
                status="down",
                latency_ms=latency_ms,
                http_status=code,
                error_code="invalid_json",
                summary=f"{service_label} 返回非 JSON 响应",
                detail=base_detail,
            )

        if is_responses:
            if not isinstance(data, dict) or data.get("error") or str(data.get("status") or "").strip().lower() == "failed":
                return self._make_result(
                    service_key=service_key,
                    probe_mode="deep",
                    status="down",
                    latency_ms=latency_ms,
                    http_status=code,
                    error_code="invalid_llm_response",
                    summary=f"{service_label} Responses 接口返回异常状态",
                    detail=base_detail,
                )
            output = data.get("output")
            out_text = data.get("output_text")
            has_output = (isinstance(output, list) and len(output) > 0) or (
                isinstance(out_text, str) and bool(out_text.strip())
            )
            if not has_output:
                return self._make_result(
                    service_key=service_key,
                    probe_mode="deep",
                    status="down",
                    latency_ms=latency_ms,
                    http_status=code,
                    error_code="invalid_llm_response",
                    summary=f"{service_label} 响应缺少有效 output",
                    detail=base_detail,
                )
            ok_detail = {
                **base_detail,
                "output_count": len(output) if isinstance(output, list) else 1,
            }
        else:
            choices = data.get("choices") if isinstance(data, dict) else None
            if not isinstance(choices, list) or len(choices) == 0:
                return self._make_result(
                    service_key=service_key,
                    probe_mode="deep",
                    status="down",
                    latency_ms=latency_ms,
                    http_status=code,
                    error_code="invalid_llm_response",
                    summary=f"{service_label} 响应缺少有效 choices",
                    detail=base_detail,
                )
            ok_detail = {
                **base_detail,
                "choice_count": len(choices),
            }

        is_slow = latency_ms > slow_threshold_ms
        return self._make_result(
            service_key=service_key,
            probe_mode="deep",
            status="degraded" if is_slow else "ok",
            latency_ms=latency_ms,
            http_status=code,
            error_code="high_latency" if is_slow else "",
            summary=(
                f"{service_label} 对话推理正常但延迟较高（{latency_ms}ms）"
                if is_slow
                else f"{service_label} 深度对话验证通过（{model}）"
            ),
            detail=ok_detail,
        )
