from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
import json
import logging
import re
import socket
import time
from typing import Any
from urllib.error import HTTPError
from urllib.parse import urlsplit, urlunsplit
from urllib.request import Request as URLRequest
from .shared import build_ssrf_safe_opener

_LOGGER = logging.getLogger("uvicorn.error")

DEFAULT_MONITOR_INTERVAL_SECONDS = 300.0
DEFAULT_MONITOR_RETENTION_DAYS = 14
DEFAULT_PROBE_TIMEOUT_SECONDS = 6.0
DEFAULT_DEEP_PROBE_TIMEOUT_SECONDS = 12.0

BUILTIN_SERVICE_KEYS: tuple[str, ...] = (
    "wechat_api",
    "decision_api",
    "rag_llm_api",
    "rag_embedding_api",
    "cloud_hosting",
    "sqlite_store",
    "rag_index",
    "relay_pipeline",
)

AI_DEEP_SERVICE_KEYS: tuple[str, ...] = (
    "decision_api",
    "rag_llm_api",
    "rag_embedding_api",
)

_WECHAT_TOKEN_URL = "https://api.weixin.qq.com/cgi-bin/token"
_WECHAT_DOMAIN_IP_URL = "https://api.weixin.qq.com/cgi-bin/get_api_domain_ip"
_MONITOR_USER_AGENT = "WeChatSupportMonitor/1.0"
_MAX_HTTP_RESPONSE_BYTES = 2 * 1024 * 1024
_WECHAT_TOKEN_MARGIN_SECONDS = 60

_BEARER_SECRET_RE = re.compile(r"(Bearer\s+)[^\s\"',;]+", re.IGNORECASE)
_QUERY_SECRET_RE = re.compile(
    r"((?:access_token|secret|api_key|apikey|token|key|password)=)[^&\s\"']+",
    re.IGNORECASE,
)
_WECHAT_ERRCODE_TOKEN_RE = re.compile(r"token_errcode_(-?\d+)")


@dataclass(frozen=True, slots=True)
class ServiceSpec:
    """Metadata describing one built-in monitored dependency or runtime component."""

    key: str
    name: str
    group: str
    description: str
    supports_deep: bool


BUILTIN_SERVICE_SPECS: tuple[ServiceSpec, ...] = (
    ServiceSpec(
        key="wechat_api",
        name="微信公众平台 API",
        group="external_api",
        description="公众号直连 access_token 鉴权与接口域名 IP 可达性检测",
        supports_deep=True,
    ),
    ServiceSpec(
        key="decision_api",
        name="决策路由 API (Tier 1b)",
        group="external_api",
        description="SystemOne 决策路由网关连通性、模型清单与最小推理验证",
        supports_deep=True,
    ),
    ServiceSpec(
        key="rag_llm_api",
        name="RAG 问答 LLM API (Tier 2)",
        group="external_api",
        description="公开知识库问答大语言模型网关连通性与最小对话验证",
        supports_deep=True,
    ),
    ServiceSpec(
        key="rag_embedding_api",
        name="RAG Embedding API (Tier 2)",
        group="external_api",
        description="向量检索 Embedding 网关连通性与向量维度验证",
        supports_deep=True,
    ),
    ServiceSpec(
        key="cloud_hosting",
        name="微信云托管转发服务",
        group="external_api",
        description="云端心跳、最近转发和公网 /healthz 探测",
        supports_deep=False,
    ),
    ServiceSpec(
        key="sqlite_store",
        name="SQLite WAL 存储",
        group="local_runtime",
        description="本地 SQLite WAL 数据库连通性、体积与 PRAGMA quick_check 自检",
        supports_deep=True,
    ),
    ServiceSpec(
        key="rag_index",
        name="Tier 2 向量索引与预设",
        group="local_runtime",
        description="本地 docstore / 向量索引完整性、Tier 2 响应器与 1. 预设就绪度",
        supports_deep=False,
    ),
    ServiceSpec(
        key="relay_pipeline",
        name="消息合批与调度管道",
        group="local_runtime",
        description="合批调度协程存活、积压批次数、自动回复与中继日志状态",
        supports_deep=False,
    ),
)

SERVICE_SPECS_BY_KEY: dict[str, ServiceSpec] = {spec.key: spec for spec in BUILTIN_SERVICE_SPECS}


@dataclass(frozen=True, slots=True)
class HttpProbeResponse:
    """Normalized HTTP response returned by built-in or mocked probe transport."""

    status_code: int
    body: bytes = b""
    headers: Mapping[str, str] = field(default_factory=dict)
    latency_ms: int | None = None


HttpRequestFn = Callable[..., Any]
DecisionProbeFn = Callable[..., Any]
WeChatTokenGetterFn = Callable[..., str]


def sanitize_endpoint_url(url: str) -> str:
    """Return only `scheme://host[:port]/path`, stripping userinfo, query, and fragment."""
    if not isinstance(url, str):
        return ""
    cleaned = url.strip()
    if not cleaned:
        return ""
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in cleaned):
        return ""
    try:
        parsed = urlsplit(cleaned)
        port = parsed.port
    except ValueError:
        return ""
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"} or not parsed.hostname:
        return ""
    host = parsed.hostname
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    netloc = f"{host}:{port}" if port is not None else host
    return urlunsplit((scheme, netloc, parsed.path, "", ""))


_NO_REDIRECT_OPENER = build_ssrf_safe_opener(no_redirect=True, http_loopback_only=True)

_CHAT_DEEP_PARAM_COMPAT_KEYWORDS: tuple[str, ...] = (
    "temperature",
    "max_tokens",
    "max_completion_tokens",
    "unsupported_parameter",
    "unsupported_value",
    "not supported",
    "does not support",
    "unknown parameter",
    "不支持",
)


def _is_chat_deep_param_rejection(resp: HttpProbeResponse) -> bool:
    """Return True when HTTP 400/422 explicitly rejects optional chat completion parameters."""
    if resp.status_code not in (400, 422):
        return False
    body_text = resp.body.decode("utf-8", errors="ignore").lower()
    return any(tok in body_text for tok in _CHAT_DEEP_PARAM_COMPAT_KEYWORDS)


def _redact_text(text: str, secrets: Sequence[str] = ()) -> str:
    """Strip any known secret values, Bearer tokens, or sensitive query parameters."""
    if not isinstance(text, str) or not text:
        return ""
    redacted = text
    for secret in secrets:
        if isinstance(secret, str):
            trimmed = secret.strip()
            if len(trimmed) >= 4 and trimmed in redacted:
                redacted = redacted.replace(trimmed, "[REDACTED]")
    redacted = _BEARER_SECRET_RE.sub(r"\1[REDACTED]", redacted)
    redacted = _QUERY_SECRET_RE.sub(r"\1[REDACTED]", redacted)
    return redacted


def _redact_value(value: Any, secrets: Sequence[str] = ()) -> Any:
    if isinstance(value, str):
        return _redact_text(value, secrets)
    if isinstance(value, dict):
        return {
            _redact_text(str(k), secrets): _redact_value(v, secrets)
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_redact_value(item, secrets) for item in value]
    if isinstance(value, tuple):
        return [_redact_value(item, secrets) for item in value]
    return value


def _is_timeout_error(exc: BaseException) -> bool:
    if isinstance(exc, (TimeoutError, socket.timeout)):
        return True
    reason = getattr(exc, "reason", None)
    if isinstance(reason, (TimeoutError, socket.timeout)):
        return True
    return "timed out" in str(exc).lower() or "timeout" in type(exc).__name__.lower()


def _default_http_request(
    method: str,
    url: str,
    *,
    headers: Mapping[str, str] | None = None,
    json_body: Any | None = None,
    timeout: float = DEFAULT_PROBE_TIMEOUT_SECONDS,
    allow_private: bool | None = None,
) -> HttpProbeResponse:
    req_headers: dict[str, str] = {
        "Accept": "application/json",
        "User-Agent": _MONITOR_USER_AGENT,
    }
    if headers:
        for k, v in headers.items():
            req_headers[str(k)] = str(v)

    data: bytes | None = None
    if json_body is not None:
        data = json.dumps(json_body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/json; charset=utf-8")

    req = URLRequest(url, data=data, headers=req_headers, method=method.upper())
    if allow_private is not None:
        setattr(req, "_ssrf_allow_private", allow_private)
    started = time.monotonic()
    try:
        with _NO_REDIRECT_OPENER.open(req, timeout=float(timeout)) as resp:
            raw = resp.read(_MAX_HTTP_RESPONSE_BYTES)
            status_code = int(getattr(resp, "status", resp.getcode()))
            resp_headers = dict(resp.headers.items()) if resp.headers else {}
    except HTTPError as exc:
        try:
            try:
                raw = exc.read(_MAX_HTTP_RESPONSE_BYTES)
            except Exception:
                raw = b""
            resp_headers = dict(exc.headers.items()) if exc.headers else {}
            err_status = int(exc.code)
        finally:
            try:
                exc.close()
            except Exception:
                pass
        return HttpProbeResponse(
            status_code=err_status,
            body=raw,
            headers=resp_headers,
            latency_ms=round((time.monotonic() - started) * 1000),
        )
    return HttpProbeResponse(
        status_code=status_code,
        body=raw,
        headers=resp_headers,
        latency_ms=round((time.monotonic() - started) * 1000),
    )


def _normalize_http_response(raw: Any, fallback_latency_ms: int) -> HttpProbeResponse:
    if isinstance(raw, HttpProbeResponse):
        latency = fallback_latency_ms if raw.latency_ms is None else max(0, int(raw.latency_ms))
        return HttpProbeResponse(
            status_code=int(raw.status_code),
            body=raw.body if isinstance(raw.body, bytes) else str(raw.body).encode("utf-8"),
            headers=raw.headers,
            latency_ms=latency,
        )
    if isinstance(raw, dict):
        status_code = int(raw.get("status_code", raw.get("status", 200)))
        if "body" in raw:
            body_val = raw["body"]
            if isinstance(body_val, bytes):
                body_bytes = body_val
            elif isinstance(body_val, str):
                body_bytes = body_val.encode("utf-8")
            else:
                body_bytes = json.dumps(body_val, ensure_ascii=False).encode("utf-8")
        elif "json" in raw:
            body_bytes = json.dumps(raw["json"], ensure_ascii=False).encode("utf-8")
        else:
            body_bytes = b""
        headers = raw.get("headers") if isinstance(raw.get("headers"), Mapping) else {}
        raw_lat = raw.get("latency_ms")
        latency = fallback_latency_ms if raw_lat is None else max(0, int(raw_lat))
        return HttpProbeResponse(
            status_code=status_code,
            body=body_bytes,
            headers=headers,
            latency_ms=latency,
        )
    if isinstance(raw, tuple) and len(raw) >= 2:
        status_code = int(raw[0])
        body_val = raw[1]
        if isinstance(body_val, bytes):
            body_bytes = body_val
        elif isinstance(body_val, str):
            body_bytes = body_val.encode("utf-8")
        else:
            body_bytes = json.dumps(body_val, ensure_ascii=False).encode("utf-8")
        headers = raw[2] if len(raw) >= 3 and isinstance(raw[2], Mapping) else {}
        return HttpProbeResponse(
            status_code=status_code,
            body=body_bytes,
            headers=headers,
            latency_ms=fallback_latency_ms,
        )
    raise ValueError(f"Unsupported HTTP probe response type: {type(raw).__name__}")


def _parse_json_body(body: bytes) -> Any:
    return json.loads(body.decode("utf-8"))


def _extract_model_ids(payload: Any) -> list[str]:
    """Extract model identifiers from OpenAI-compatible `/models` JSON payloads."""
    items: list[Any] = []
    if isinstance(payload, dict):
        if isinstance(payload.get("data"), list):
            items = payload["data"]
        elif isinstance(payload.get("models"), list):
            items = payload["models"]
    elif isinstance(payload, list):
        items = payload

    model_ids: list[str] = []
    for entry in items:
        if isinstance(entry, str) and entry.strip():
            model_ids.append(entry.strip())
        elif isinstance(entry, dict):
            candidate = entry.get("id") or entry.get("model") or entry.get("name")
            if isinstance(candidate, str) and candidate.strip():
                model_ids.append(candidate.strip())
    return model_ids
