from __future__ import annotations

import time
from urllib.parse import urlencode
from typing import Any

from .monitor_support import (
    _WECHAT_DOMAIN_IP_URL,
    _WECHAT_ERRCODE_TOKEN_RE,
    _WECHAT_TOKEN_MARGIN_SECONDS,
    _WECHAT_TOKEN_URL,
    _is_timeout_error,
    _parse_json_body,
)

class MonitorWechatMixin:
    """MonitorWechat responsibilities for ServiceMonitor."""

    def _acquire_wechat_token(
        self,
        *,
        force_refresh: bool,
        app_id: str,
        app_secret: str,
        timeout: float,
    ) -> tuple[str | None, dict[str, Any] | None]:
        """Obtain a WeChat access_token or return `(None, error_info)` without exposing secrets."""
        if self._wechat_token_getter is not None:
            try:
                try:
                    token = self._wechat_token_getter(force_refresh=force_refresh)
                except TypeError:
                    token = self._wechat_token_getter(force_refresh)
            except Exception as exc:
                cls_name = type(exc).__name__
                if "CredentialsMissing" in cls_name:
                    return None, {"unconfigured": True}
                if _is_timeout_error(exc):
                    return None, {"error_code": "timeout", "summary": "获取微信 access_token 超时"}
                err_match = _WECHAT_ERRCODE_TOKEN_RE.search(str(exc))
                if err_match:
                    code = err_match.group(1)
                    return None, {
                        "error_code": f"wechat_errcode_{code}",
                        "summary": f"获取微信 access_token 失败（errcode={code}）",
                        "errcode": int(code),
                    }
                return None, {
                    "error_code": "token_fetch_failed",
                    "summary": f"获取微信 access_token 失败（{cls_name}）",
                }
            if not isinstance(token, str) or not token.strip():
                return None, {
                    "error_code": "token_incomplete",
                    "summary": "获取微信 access_token 返回空值",
                }
            return token.strip(), None

        with self._wechat_token_lock:
            if (
                not force_refresh
                and self._wechat_access_token
                and time.monotonic() < self._wechat_token_expires_at
            ):
                return self._wechat_access_token, None

        query = urlencode(
            {
                "grant_type": "client_credential",
                "appid": app_id,
                "secret": app_secret,
            }
        )
        token_url = f"{_WECHAT_TOKEN_URL}?{query}"
        try:
            resp = self._perform_http("GET", token_url, timeout=timeout)
        except Exception as exc:
            if _is_timeout_error(exc):
                return None, {"error_code": "timeout", "summary": "获取微信 access_token 超时"}
            return None, {
                "error_code": f"transport_{type(exc).__name__}",
                "summary": f"连接微信 token 接口失败（{type(exc).__name__}）",
            }

        if resp.status_code != 200:
            return None, {
                "http_status": resp.status_code,
                "error_code": f"http_{resp.status_code}",
                "summary": f"获取微信 access_token 返回 HTTP {resp.status_code}",
            }

        try:
            data = _parse_json_body(resp.body)
        except (UnicodeDecodeError, ValueError):
            return None, {
                "http_status": resp.status_code,
                "error_code": "invalid_json",
                "summary": "微信 token 接口返回非 JSON 响应",
            }
        if not isinstance(data, dict):
            return None, {
                "http_status": resp.status_code,
                "error_code": "invalid_json",
                "summary": "微信 token 接口返回非对象响应",
            }
        errcode = data.get("errcode", 0)
        if type(errcode) is not int:
            return None, {
                "http_status": resp.status_code,
                "error_code": "invalid_errcode",
                "summary": "微信 token 接口返回无效错误码",
            }
        if errcode != 0:
            return None, {
                "http_status": resp.status_code,
                "error_code": f"wechat_errcode_{errcode}",
                "summary": f"获取微信 access_token 失败（errcode={errcode}）",
                "errcode": errcode,
            }
        token = data.get("access_token")
        expires_in = data.get("expires_in", 7200)
        if not isinstance(token, str) or not token.strip():
            return None, {
                "http_status": resp.status_code,
                "error_code": "token_incomplete",
                "summary": "微信 token 接口未返回有效 access_token",
            }
        ttl = int(expires_in) if isinstance(expires_in, int) and expires_in > 0 else 7200
        with self._wechat_token_lock:
            self._wechat_access_token = token.strip()
            self._wechat_token_expires_at = time.monotonic() + max(ttl - _WECHAT_TOKEN_MARGIN_SECONDS, 1)
        return token.strip(), None

    def _probe_wechat_api(self, mode: str) -> dict[str, Any]:
        app_id = self._env_str("WECHAT_APP_ID")
        app_secret = self._env_str("WECHAT_APP_SECRET")
        if self._wechat_token_getter is None and (not app_id or not app_secret):
            return self._make_result(
                service_key="wechat_api",
                probe_mode=mode,
                status="unconfigured",
                summary="未配置 WECHAT_APP_ID / WECHAT_APP_SECRET",
                detail={"endpoint": _WECHAT_DOMAIN_IP_URL},
            )

        timeout = self.deep_timeout_seconds if mode == "deep" else self.probe_timeout_seconds
        started = time.monotonic()
        force_refresh = mode == "deep"
        retried = False
        used_tokens: list[str] = []

        for attempt in range(2):
            need_refresh = force_refresh or (attempt > 0)
            token, token_err = self._acquire_wechat_token(
                force_refresh=need_refresh,
                app_id=app_id,
                app_secret=app_secret,
                timeout=timeout,
            )
            if token_err is not None:
                if token_err.get("unconfigured"):
                    return self._make_result(
                        service_key="wechat_api",
                        probe_mode=mode,
                        status="unconfigured",
                        summary="未配置 WECHAT_APP_ID / WECHAT_APP_SECRET",
                        detail={"endpoint": _WECHAT_DOMAIN_IP_URL},
                    )
                latency_ms = round((time.monotonic() - started) * 1000)
                detail: dict[str, Any] = {"endpoint": _WECHAT_TOKEN_URL, "stage": "token"}
                if "errcode" in token_err:
                    detail["errcode"] = token_err["errcode"]
                return self._make_result(
                    service_key="wechat_api",
                    probe_mode=mode,
                    status="down",
                    latency_ms=latency_ms,
                    http_status=token_err.get("http_status"),
                    error_code=str(token_err.get("error_code", "token_fetch_failed")),
                    summary=str(token_err.get("summary", "获取微信 access_token 失败")),
                    detail=detail,
                    extra_secrets=used_tokens,
                )

            assert token is not None
            used_tokens.append(token)
            query = urlencode({"access_token": token})
            domain_url = f"{_WECHAT_DOMAIN_IP_URL}?{query}"
            try:
                resp = self._perform_http("GET", domain_url, timeout=timeout)
            except Exception as exc:
                latency_ms = round((time.monotonic() - started) * 1000)
                if _is_timeout_error(exc):
                    return self._make_result(
                        service_key="wechat_api",
                        probe_mode=mode,
                        status="down",
                        latency_ms=latency_ms,
                        error_code="timeout",
                        summary="微信公众平台 API 请求超时",
                        detail={"endpoint": _WECHAT_DOMAIN_IP_URL},
                        extra_secrets=used_tokens,
                    )
                return self._make_result(
                    service_key="wechat_api",
                    probe_mode=mode,
                    status="down",
                    latency_ms=latency_ms,
                    error_code=f"transport_{type(exc).__name__}",
                    summary=f"微信公众平台 API 连接失败（{type(exc).__name__}）",
                    detail={"endpoint": _WECHAT_DOMAIN_IP_URL},
                    extra_secrets=used_tokens,
                )

            latency_ms = (
                resp.latency_ms
                if resp.latency_ms is not None
                else round((time.monotonic() - started) * 1000)
            )
            if resp.status_code != 200:
                return self._make_result(
                    service_key="wechat_api",
                    probe_mode=mode,
                    status="down",
                    latency_ms=latency_ms,
                    http_status=resp.status_code,
                    error_code=f"http_{resp.status_code}",
                    summary=f"微信公众平台 API 返回 HTTP {resp.status_code}",
                    detail={"endpoint": _WECHAT_DOMAIN_IP_URL},
                    extra_secrets=used_tokens,
                )

            try:
                data = _parse_json_body(resp.body)
            except (UnicodeDecodeError, ValueError):
                return self._make_result(
                    service_key="wechat_api",
                    probe_mode=mode,
                    status="down",
                    latency_ms=latency_ms,
                    http_status=resp.status_code,
                    error_code="invalid_json",
                    summary="微信公众平台 API 返回非 JSON 响应",
                    detail={"endpoint": _WECHAT_DOMAIN_IP_URL},
                    extra_secrets=used_tokens,
                )
            if not isinstance(data, dict):
                return self._make_result(
                    service_key="wechat_api",
                    probe_mode=mode,
                    status="down",
                    latency_ms=latency_ms,
                    http_status=resp.status_code,
                    error_code="invalid_json",
                    summary="微信公众平台 API 返回非对象响应",
                    detail={"endpoint": _WECHAT_DOMAIN_IP_URL},
                    extra_secrets=used_tokens,
                )

            errcode = data.get("errcode", 0)
            if type(errcode) is not int:
                return self._make_result(
                    service_key="wechat_api",
                    probe_mode=mode,
                    status="down",
                    latency_ms=latency_ms,
                    http_status=resp.status_code,
                    error_code="invalid_errcode",
                    summary="微信公众平台 API 返回无效错误码",
                    detail={"endpoint": _WECHAT_DOMAIN_IP_URL},
                    extra_secrets=used_tokens,
                )
            if errcode == 40001 and attempt == 0 and not force_refresh:
                retried = True
                with self._wechat_token_lock:
                    self._wechat_access_token = None
                    self._wechat_token_expires_at = 0.0
                continue

            if errcode != 0:
                return self._make_result(
                    service_key="wechat_api",
                    probe_mode=mode,
                    status="down",
                    latency_ms=latency_ms,
                    http_status=resp.status_code,
                    error_code=f"wechat_errcode_{errcode}",
                    summary=f"微信 API 返回错误码 {errcode}",
                    detail={"endpoint": _WECHAT_DOMAIN_IP_URL, "errcode": errcode},
                    extra_secrets=used_tokens,
                )

            ip_list = data.get("ip_list")
            if not isinstance(ip_list, list) or len(ip_list) == 0:
                return self._make_result(
                    service_key="wechat_api",
                    probe_mode=mode,
                    status="down",
                    latency_ms=latency_ms,
                    http_status=resp.status_code,
                    error_code="empty_ip_list",
                    summary="微信 API 未返回有效接口域名 IP 列表",
                    detail={"endpoint": _WECHAT_DOMAIN_IP_URL},
                    extra_secrets=used_tokens,
                )

            is_slow = latency_ms > 3000
            status = "degraded" if is_slow else "ok"
            if is_slow:
                summary = f"微信 API 可达但响应较慢（{latency_ms}ms，返回 {len(ip_list)} 个 IP）"
            elif mode == "deep":
                summary = f"强制刷新 Token 并校验接口域名成功（{len(ip_list)} 个 IP）"
            elif retried:
                summary = f"Token 失效后自动刷新重试成功（{len(ip_list)} 个 IP）"
            else:
                summary = f"Token 有效，接口域名可达（{len(ip_list)} 个 IP）"

            return self._make_result(
                service_key="wechat_api",
                probe_mode=mode,
                status=status,
                latency_ms=latency_ms,
                http_status=resp.status_code,
                error_code="high_latency" if is_slow else "",
                summary=summary,
                detail={
                    "endpoint": _WECHAT_DOMAIN_IP_URL,
                    "ip_count": len(ip_list),
                    "token_refreshed": bool(force_refresh or retried),
                    "token_retried": retried,
                },
                extra_secrets=used_tokens,
            )

        return self._make_result(
            service_key="wechat_api",
            probe_mode=mode,
            status="down",
            error_code="wechat_retry_exhausted",
            summary="微信 API 探测重试耗尽",
            detail={"endpoint": _WECHAT_DOMAIN_IP_URL},
            extra_secrets=used_tokens,
        )
