from __future__ import annotations

import time
from typing import Any

from .monitor_support import (
    _MONITOR_USER_AGENT,
    _is_timeout_error,
    _parse_json_body,
    sanitize_endpoint_url,
)

class MonitorCloudMixin:
    """MonitorCloud responsibilities for ServiceMonitor."""

    @staticmethod
    def _cloud_healthz_url(raw_url: str) -> str:
        stripped = raw_url.strip().rstrip("/")
        if stripped.endswith("/healthz"):
            return stripped
        return f"{stripped}/healthz"

    def _probe_cloud_hosting(self, mode: str) -> dict[str, Any]:
        public = self._probe_cloud_public()
        heartbeat, forwarded = self.store.cloud_activity_epochs()
        restricted = public["error_code"] == "gateway_route_disabled"
        if not heartbeat and not forwarded and not restricted:
            return public

        now = self.store.now()

        def age(epoch: float) -> str:
            return f"{int(now - epoch)} 秒前" if 0 < epoch <= now else "暂无记录"

        public_status = public["status"]
        public_summary = public["summary"] if public_status != "unconfigured" else "未配置探测地址"
        detail = public["detail"]
        detail.update(public_status=public_status, public_error_code=public["error_code"],
                      heartbeat_epoch=heartbeat, forwarded_epoch=forwarded)
        recent_heartbeat = 0 < heartbeat <= now and now - heartbeat <= 180
        recent_forward = 0 < forwarded <= now and now - forwarded <= 300
        if recent_heartbeat or recent_forward:
            if public_status == "ok" or restricted or public_status == "unconfigured":
                public.update(status="ok", error_code="")
            else:
                public["status"] = "degraded"
        elif heartbeat:
            public.update(status="down", error_code="heartbeat_stale")
        elif restricted:
            public.update(status="degraded", error_code="awaiting_cloud_activity")
        else:
            return public
        reason = {
            "heartbeat_stale": "心跳超时，近期未收到转发。",
            "awaiting_cloud_activity": "等待首次心跳或新转发。",
        }.get(public["error_code"], "")
        public["summary"] = (
            f"{reason}采样时心跳：{age(heartbeat)}；最近转发：{age(forwarded)}；公网：{public_summary}"
        )
        return public

    def _probe_cloud_public(self) -> dict[str, Any]:
        raw_url = self._env_str("WECHAT_CLOUD_HOSTING_URL")
        if not raw_url:
            return self._make_result(
                service_key="cloud_hosting",
                probe_mode="light",
                status="unconfigured",
                summary="未配置 WECHAT_CLOUD_HOSTING_URL",
            )

        try:
            validated = self._validate_probe_base_url(raw_url)
        except ValueError:
            return self._make_result(
                service_key="cloud_hosting",
                probe_mode="light",
                status="down",
                error_code="invalid_url",
                summary="WECHAT_CLOUD_HOSTING_URL 格式无效",
            )

        healthz_url = self._cloud_healthz_url(validated)
        safe_endpoint = sanitize_endpoint_url(healthz_url)
        started = time.monotonic()
        try:
            resp = self._perform_http(
                "GET",
                healthz_url,
                headers={"User-Agent": _MONITOR_USER_AGENT},
                timeout=self.probe_timeout_seconds,
            )
        except Exception as exc:
            latency_ms = round((time.monotonic() - started) * 1000)
            if _is_timeout_error(exc):
                return self._make_result(
                    service_key="cloud_hosting",
                    probe_mode="light",
                    status="down",
                    latency_ms=latency_ms,
                    error_code="timeout",
                    summary="微信云托管 /healthz 请求超时",
                    detail={"endpoint": safe_endpoint},
                )
            return self._make_result(
                service_key="cloud_hosting",
                probe_mode="light",
                status="down",
                latency_ms=latency_ms,
                error_code=f"transport_{type(exc).__name__}",
                summary=f"微信云托管连接失败（{type(exc).__name__}）",
                detail={"endpoint": safe_endpoint},
            )

        latency_ms = resp.latency_ms if resp.latency_ms is not None else round((time.monotonic() - started) * 1000)
        code = resp.status_code
        restricted = False
        if code == 423:
            try:
                payload = _parse_json_body(resp.body)
            except ValueError:
                payload = None
            restricted = isinstance(payload, dict) and payload.get("code") == "GATEWAY_ROUTE_DISABLED"
        if code != 200:
            return self._make_result(
                service_key="cloud_hosting",
                probe_mode="light",
                status="down",
                latency_ms=latency_ms,
                http_status=code,
                error_code="gateway_route_disabled" if restricted else f"http_{code}",
                summary="路由已禁用（HTTP 423）" if restricted else f"微信云托管 /healthz 返回 HTTP {code}",
                detail={"endpoint": safe_endpoint},
            )

        is_slow = latency_ms > 3000
        return self._make_result(
            service_key="cloud_hosting",
            probe_mode="light",
            status="degraded" if is_slow else "ok",
            latency_ms=latency_ms,
            http_status=code,
            error_code="high_latency" if is_slow else "",
            summary=(
                f"微信云托管可达但响应较慢（{latency_ms}ms）"
                if is_slow
                else "微信云托管 /healthz 响应正常"
            ),
            detail={"endpoint": safe_endpoint},
        )
