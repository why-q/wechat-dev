"""Built-in service health probing engine and background polling scheduler."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import shutil
import socket
import threading
import time
from typing import Any
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit, urlunsplit
from urllib.request import Request as URLRequest

from .db import SupportStore
from .decision_client import (
    DEFAULT_DECISION_MODEL,
    DecisionAnswer,
    DecisionClientError,
    SystemOneClient,
    build_systemone_url,
)
from .model_config import (
    CHAT_COMPATIBLE_PROTOCOLS,
    PROTOCOL_OPENAI_RESPONSES,
    SLOT_RAG_EMBEDDING,
    SLOT_TIER1_DECISION,
    SLOT_TIER2_RAG_CHAT,
    ModelRegistry,
    ResolvedModel,
    normalize_openai_base_url,
)
from .runtime_logs import (
    format_exception_detail,
    log_debug,
    log_error,
    log_warning,
)
from .schema import utc_iso
from .shared import build_ssrf_safe_opener, validate_http_base_url

_LOGGER = logging.getLogger("uvicorn.error")

DEFAULT_MONITOR_INTERVAL_SECONDS = 300.0
DEFAULT_MONITOR_RETENTION_DAYS = 14
DEFAULT_PROBE_TIMEOUT_SECONDS = 6.0
DEFAULT_DEEP_PROBE_TIMEOUT_SECONDS = 12.0
MAX_BACKUP_SQLITE_BYTES = 256 * 1024 * 1024
MAX_BACKUP_RELAY_BYTES = 64 * 1024 * 1024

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


class ServiceMonitor:
    """Executes built-in service health probes, persists results, and manages periodic polling."""

    def __init__(
        self,
        store: SupportStore,
        *,
        env: Mapping[str, str] | None = None,
        pipeline: Any | None = None,
        responder: Any | None = None,
        model_registry: ModelRegistry | None = None,
        index_dir: Path | str | None = None,
        relay_log_path: Path | str | None = None,
        wechat_token_getter: WeChatTokenGetterFn | None = None,
        interval_seconds: float = DEFAULT_MONITOR_INTERVAL_SECONDS,
        retention_days: int = DEFAULT_MONITOR_RETENTION_DAYS,
        enabled: bool = True,
        probe_timeout_seconds: float = DEFAULT_PROBE_TIMEOUT_SECONDS,
        deep_timeout_seconds: float = DEFAULT_DEEP_PROBE_TIMEOUT_SECONDS,
        initial_delay_seconds: float = 2.0,
        http_request_fn: HttpRequestFn | None = None,
        decision_probe_fn: DecisionProbeFn | None = None,
    ) -> None:
        if float(interval_seconds) <= 0:
            raise ValueError("interval_seconds must be positive")
        if int(retention_days) <= 0:
            raise ValueError("retention_days must be positive")
        if float(probe_timeout_seconds) <= 0:
            raise ValueError("probe_timeout_seconds must be positive")
        if float(deep_timeout_seconds) <= 0:
            raise ValueError("deep_timeout_seconds must be positive")
        if float(initial_delay_seconds) < 0:
            raise ValueError("initial_delay_seconds must be non-negative")

        self.store = store
        self._env = dict(env) if env is not None else None
        self.pipeline = pipeline
        self.responder = responder
        self.model_registry = model_registry
        self.index_dir = Path(index_dir) if index_dir is not None else None
        self._docstore_counts_cache: tuple[bytes, tuple[int, int]] | None = None
        self.relay_log_path = Path(relay_log_path) if relay_log_path is not None else None
        self._wechat_token_getter = wechat_token_getter
        self.interval_seconds = float(interval_seconds)
        self.retention_days = int(retention_days)
        self.enabled = bool(enabled)
        self.probe_timeout_seconds = float(probe_timeout_seconds)
        self.deep_timeout_seconds = float(deep_timeout_seconds)
        self.initial_delay_seconds = float(initial_delay_seconds)
        self._http_request_fn = http_request_fn or _default_http_request
        self._decision_probe_fn = decision_probe_fn

        self._probe_lock: asyncio.Lock | None = None
        self._probe_lock_loop: asyncio.AbstractEventLoop | None = None
        self._probe_in_progress = False
        self._last_cycle_at_epoch: float | None = None
        self._last_cycle_at_utc: str | None = None
        self._task: asyncio.Task[None] | None = None
        self._stop_event: asyncio.Event | None = None

        self._wechat_token_lock = threading.Lock()
        self._wechat_access_token: str | None = None
        self._wechat_token_expires_at: float = 0.0

        self._executor_lock = threading.Lock()
        self._executor: ThreadPoolExecutor | None = None
        self._purge_lock = threading.Lock()
        self._last_purge_at_epoch: float = 0.0

    def _get_executor(self) -> ThreadPoolExecutor:
        with self._executor_lock:
            if self._executor is None:
                self._executor = ThreadPoolExecutor(
                    max_workers=4,
                    thread_name_prefix="monitor-probe",
                )
            return self._executor

    def _allow_private_urls(self) -> bool | None:
        if self._env is None:
            return None
        return self._env_str("SUPPORT_ALLOW_PRIVATE_MODEL_URLS").lower() in {"1", "true", "yes", "on"}

    def _validate_probe_base_url(self, url: str) -> str:
        cleaned = validate_http_base_url(url, allow_private=self._allow_private_urls())
        parsed = urlsplit(cleaned)
        if parsed.query or parsed.fragment:
            raise ValueError("URL must not contain query or fragment")
        return cleaned

    def _is_explicit_model_registry_active(self) -> bool:
        if self.model_registry is None:
            return False
        cfg_path = getattr(self.model_registry, "config_path", None)
        return bool(cfg_path and Path(cfg_path).is_file())

    @property
    def scheduler_running(self) -> bool:
        return bool(self._task is not None and not self._task.done())

    @property
    def probe_in_progress(self) -> bool:
        return self._probe_in_progress

    @property
    def last_cycle_at_utc(self) -> str | None:
        return self._last_cycle_at_utc

    def _current_env(self) -> Mapping[str, str]:
        return os.environ if self._env is None else self._env

    def _env_str(self, key: str, default: str = "") -> str:
        raw = self._current_env().get(key)
        return raw.strip() if isinstance(raw, str) else default

    def _resolve_slot_primary(self, slot_name: str) -> ResolvedModel | None:
        if self.model_registry is None:
            return None
        try:
            candidates = self.model_registry.resolve_slot(slot_name)
        except Exception:
            return None
        return candidates[0] if candidates else None

    def _slot_has_fallback(self, slot_name: str) -> bool:
        if self.model_registry is None:
            return False
        try:
            candidates = self.model_registry.resolve_slot(slot_name)
        except Exception:
            return False
        return len(candidates) > 1

    def _annotate_fallback(self, raw: dict[str, Any]) -> dict[str, Any]:
        slot_map = {
            "decision_api": SLOT_TIER1_DECISION,
            "rag_llm_api": SLOT_TIER2_RAG_CHAT,
            "rag_embedding_api": SLOT_RAG_EMBEDDING,
        }
        slot_name = slot_map.get(str(raw.get("service_key") or "").strip())
        if not slot_name or not self._slot_has_fallback(slot_name):
            return raw
        enriched = dict(raw)
        detail = dict(raw.get("detail") or {}) if isinstance(raw.get("detail"), Mapping) else {}
        detail["has_fallback"] = True
        enriched["detail"] = detail
        return enriched

    def _known_secrets(self, extra: Sequence[str] = ()) -> list[str]:
        secrets: list[str] = []
        for env_key in (
            "WECHAT_APP_SECRET",
            "SUPPORT_DECISION_API_KEY",
            "RAG_LLM_API_KEY",
            "RAG_EMBEDDING_API_KEY",
        ):
            val = self._env_str(env_key)
            if val:
                secrets.append(val)
        if self.model_registry is not None:
            try:
                for prov in self.model_registry.get_config().providers:
                    if prov.api_key and prov.api_key.strip():
                        secrets.append(prov.api_key.strip())
            except Exception:
                pass
        with self._wechat_token_lock:
            if self._wechat_access_token:
                secrets.append(self._wechat_access_token)
        for item in extra:
            if isinstance(item, str) and item.strip():
                secrets.append(item.strip())
        return secrets

    def _get_probe_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if self._probe_lock is None or self._probe_lock_loop is not loop:
            self._probe_lock = asyncio.Lock()
            self._probe_lock_loop = loop
        return self._probe_lock

    def _make_result(
        self,
        *,
        service_key: str,
        probe_mode: str,
        status: str,
        latency_ms: int | None = None,
        http_status: int | None = None,
        error_code: str = "",
        summary: str = "",
        detail: dict[str, Any] | None = None,
        checked_at_epoch: float | None = None,
        extra_secrets: Sequence[str] = (),
    ) -> dict[str, Any]:
        secrets = self._known_secrets(extra_secrets)
        clean_detail = _redact_value(detail if isinstance(detail, dict) else {}, secrets)
        return {
            "service_key": service_key,
            "probe_mode": probe_mode,
            "status": status,
            "latency_ms": max(0, int(latency_ms)) if latency_ms is not None else None,
            "http_status": int(http_status) if http_status is not None else None,
            "error_code": _redact_text(error_code, secrets)[:120],
            "summary": _redact_text(summary, secrets)[:500],
            "detail": clean_detail,
            "checked_at_epoch": float(self.store.now() if checked_at_epoch is None else checked_at_epoch),
        }

    def _perform_http(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        json_body: Any | None = None,
        timeout: float,
    ) -> HttpProbeResponse:
        started = time.monotonic()
        try:
            if self._http_request_fn is _default_http_request:
                raw = _default_http_request(
                    method,
                    url,
                    headers=headers,
                    json_body=json_body,
                    timeout=timeout,
                    allow_private=self._allow_private_urls(),
                )
            else:
                raw = self._http_request_fn(
                    method,
                    url,
                    headers=headers,
                    json_body=json_body,
                    timeout=timeout,
                )
        except HTTPError as exc:
            try:
                try:
                    body = exc.read(_MAX_HTTP_RESPONSE_BYTES)
                except Exception:
                    body = b""
                resp_headers = dict(exc.headers.items()) if exc.headers else {}
                err_status = int(exc.code)
            finally:
                try:
                    exc.close()
                except Exception:
                    pass
            return HttpProbeResponse(
                status_code=err_status,
                body=body,
                headers=resp_headers,
                latency_ms=round((time.monotonic() - started) * 1000),
            )
        elapsed_ms = round((time.monotonic() - started) * 1000)
        return _normalize_http_response(raw, elapsed_ms)

    # ------------------------------------------------------------------
    # Lifecycle & scheduling
    # ------------------------------------------------------------------

    async def start(self, *, initial_delay_seconds: float | None = None) -> None:
        """Start the background health polling loop if monitoring is enabled."""
        if not self.enabled or self.scheduler_running:
            return
        delay = self.initial_delay_seconds if initial_delay_seconds is None else max(0.0, float(initial_delay_seconds))
        self._stop_event = asyncio.Event()
        loop = asyncio.get_running_loop()
        self._task = loop.create_task(
            self._scheduler_loop(delay),
            name="support-service-monitor",
        )
        _LOGGER.info(
            "ServiceMonitor started: interval=%.1fs retention_days=%d initial_delay=%.1fs",
            self.interval_seconds,
            self.retention_days,
            delay,
        )

    async def stop(self) -> None:
        """Stop the background health polling loop and bounded probe executor cleanly."""
        if self._stop_event is not None:
            self._stop_event.set()
        task = self._task
        self._task = None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        with self._executor_lock:
            executor = self._executor
            self._executor = None
        if executor is not None:
            executor.shutdown(wait=False, cancel_futures=True)

    async def _wait_or_stop(self, timeout_seconds: float) -> bool:
        """Wait up to `timeout_seconds`; returns True if stop was requested."""
        if self._stop_event is None:
            return True
        if timeout_seconds <= 0:
            return self._stop_event.is_set()
        try:
            await asyncio.wait_for(self._stop_event.wait(), timeout=timeout_seconds)
            return True
        except asyncio.TimeoutError:
            return self._stop_event.is_set()

    async def _scheduler_loop(self, initial_delay: float) -> None:
        try:
            if await self._wait_or_stop(initial_delay):
                return
            while self._stop_event is not None and not self._stop_event.is_set():
                try:
                    await self.probe_all(mode="light")
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    log_error(
                        "monitor",
                        "monitor.cycle_failed",
                        f"服务监控巡检异常：{type(exc).__name__}",
                        flow_stage="服务监控 → 巡检异常",
                        detail=format_exception_detail(exc),
                        store=self.store,
                        also_stdlib=False,
                    )
                    _LOGGER.warning(
                        "ServiceMonitor cycle failed: reason=%s",
                        type(exc).__name__,
                        extra={"_runtime_log_recorded": True},
                    )
                if await self._wait_or_stop(self.interval_seconds):
                    break
        except asyncio.CancelledError:
            raise

    def _emit_probe_logs(self, results: Sequence[Mapping[str, Any]], *, mode: str) -> None:
        has_issue = False
        for item in results:
            status = str(item.get("status") or "").strip().lower()
            service_key = str(item.get("service_key") or "")
            latency_ms = item.get("latency_ms") if isinstance(item.get("latency_ms"), int) else None
            http_status = item.get("http_status") if isinstance(item.get("http_status"), int) else None
            error_code = str(item.get("error_code") or "")
            summary = str(item.get("summary") or "")
            if status == "down":
                has_issue = True
                log_error(
                    "monitor",
                    "monitor.service_down",
                    f"服务监控检测到依赖不可用：{service_key}（{error_code or 'down'}）",
                    flow_stage="服务监控 → 依赖不可用",
                    duration_ms=latency_ms,
                    detail={
                        "service_key": service_key,
                        "mode": mode,
                        "latency_ms": latency_ms,
                        "http_status": http_status,
                        "error_code": error_code,
                        "summary": summary,
                    },
                    store=self.store,
                )
            elif status == "degraded":
                has_issue = True
                log_warning(
                    "monitor",
                    "monitor.service_degraded",
                    f"服务监控检测到依赖降级：{service_key}（{error_code or 'degraded'}）",
                    flow_stage="服务监控 → 依赖降级",
                    duration_ms=latency_ms,
                    detail={
                        "service_key": service_key,
                        "mode": mode,
                        "latency_ms": latency_ms,
                        "error_code": error_code,
                        "summary": summary,
                    },
                    store=self.store,
                )
        if not has_issue:
            latencies = [
                int(item["latency_ms"])
                for item in results
                if isinstance(item.get("latency_ms"), int)
            ]
            avg_latency_ms = round(sum(latencies) / len(latencies)) if latencies else None
            ok_count = sum(1 for item in results if str(item.get("status") or "").lower() == "ok")
            log_debug(
                "monitor",
                "monitor.cycle_ok",
                f"服务健康巡检正常（mode={mode}，检测 {len(results)} 项，正常 {ok_count} 项）",
                duration_ms=avg_latency_ms,
                detail={
                    "mode": mode,
                    "checked_count": len(results),
                    "ok_count": ok_count,
                    "avg_latency_ms": avg_latency_ms,
                },
                store=self.store,
            )

    # ------------------------------------------------------------------
    # Public probe entry points
    # ------------------------------------------------------------------

    def _maybe_purge_expired_health_checks(self, *, force: bool = False) -> None:
        """Purge expired health checks on full cycles or at most once per hour on partial/single probes."""
        with self._purge_lock:
            now = float(self.store.now())
            if (
                not force
                and self._last_purge_at_epoch > 0.0
                and (now - self._last_purge_at_epoch) < 3600.0
            ):
                return
            self.store.purge_expired_health_checks(
                retention_seconds=self.retention_days * 86400.0,
                now_epoch=now,
            )
            self._last_purge_at_epoch = now

    async def probe_all(
        self,
        *,
        mode: str = "light",
        service_keys: Sequence[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Run probes concurrently for all (or selected) built-in services and persist results."""
        clean_mode = mode.strip().lower()
        if clean_mode not in {"light", "deep"}:
            raise ValueError(f"unsupported probe mode: {mode!r}")

        if service_keys is None:
            targets = list(BUILTIN_SERVICE_KEYS)
            is_full_cycle = True
        else:
            targets = []
            seen: set[str] = set()
            for raw_key in service_keys:
                key = str(raw_key).strip()
                if key not in SERVICE_SPECS_BY_KEY:
                    raise ValueError(f"unknown service_key: {raw_key!r}")
                if key not in seen:
                    seen.add(key)
                    targets.append(key)
            is_full_cycle = len(targets) == len(BUILTIN_SERVICE_KEYS)

        if not targets:
            return []

        lock = self._get_probe_lock()
        async with lock:
            self._probe_in_progress = True
            try:
                loop = asyncio.get_running_loop()
                executor = self._get_executor()
                raw_results = [
                    self._annotate_fallback(r)
                    for r in await asyncio.gather(
                        *(
                            loop.run_in_executor(executor, self._run_single_probe, key, clean_mode)
                            for key in targets
                        )
                    )
                ]
                saved = await asyncio.to_thread(
                    self.store.record_service_health_checks, list(raw_results)
                )
                result_dicts = [item.to_dict() for item in saved]
                self._emit_probe_logs(result_dicts, mode=clean_mode)
                if is_full_cycle:
                    now_epoch = self.store.now()
                    self._last_cycle_at_epoch = now_epoch
                    self._last_cycle_at_utc = utc_iso(now_epoch)
                await asyncio.to_thread(
                    self._maybe_purge_expired_health_checks,
                    force=is_full_cycle,
                )
                return result_dicts
            finally:
                self._probe_in_progress = False

    async def probe_one(self, service_key: str, *, mode: str = "light") -> dict[str, Any]:
        """Run and persist a single built-in service probe."""
        clean_key = service_key.strip()
        if clean_key not in SERVICE_SPECS_BY_KEY:
            raise ValueError(f"unknown service_key: {service_key!r}")
        clean_mode = mode.strip().lower()
        if clean_mode not in {"light", "deep"}:
            raise ValueError(f"unsupported probe mode: {mode!r}")

        lock = self._get_probe_lock()
        async with lock:
            self._probe_in_progress = True
            try:
                loop = asyncio.get_running_loop()
                executor = self._get_executor()
                raw_result = self._annotate_fallback(
                    await loop.run_in_executor(
                        executor, self._run_single_probe, clean_key, clean_mode
                    )
                )
                saved = await asyncio.to_thread(
                    self.store.record_service_health_checks, [raw_result]
                )
                result_dict = saved[0].to_dict()
                self._emit_probe_logs([result_dict], mode=clean_mode)
                await asyncio.to_thread(
                    self._maybe_purge_expired_health_checks,
                    force=False,
                )
                return result_dict
            finally:
                self._probe_in_progress = False

    # ------------------------------------------------------------------
    # Dashboard snapshot aggregation
    # ------------------------------------------------------------------

    def _resolve_index_dir(self) -> Path | None:
        if self.responder is not None:
            kr = getattr(self.responder, "knowledge_responder", None)
            kr_dir = getattr(kr, "index_dir", None)
            if kr_dir is not None:
                return Path(kr_dir)
            rt_dir = getattr(self.responder, "runtime_index_dir", None)
            if rt_dir is not None:
                rt_path = Path(rt_dir)
                if (rt_path / "docstore.json").is_file():
                    return rt_path
        return self.index_dir

    def _service_metadata(self, spec: ServiceSpec, latest: dict[str, Any] | None) -> tuple[str, str, bool]:
        """Return `(sanitized_endpoint, model_name, configured)` for a built-in service."""
        key = spec.key
        if key == "wechat_api":
            app_id = self._env_str("WECHAT_APP_ID")
            app_secret = self._env_str("WECHAT_APP_SECRET")
            configured = bool(app_id and app_secret)
            if not configured and self._wechat_token_getter is not None:
                configured = latest is None or latest.get("status") != "unconfigured"
            return _WECHAT_DOMAIN_IP_URL, "", configured

        explicit_registry = self._is_explicit_model_registry_active()

        if key == "decision_api":
            primary = self._resolve_slot_primary(SLOT_TIER1_DECISION)
            if primary is not None:
                base_url = primary.provider.base_url
                model = primary.model.model_name
                if primary.protocol == "systemone":
                    try:
                        endpoint = sanitize_endpoint_url(
                            build_systemone_url(base_url, allow_private=self._allow_private_urls())
                        )
                    except ValueError:
                        endpoint = sanitize_endpoint_url(base_url)
                elif primary.protocol == PROTOCOL_OPENAI_RESPONSES:
                    endpoint = sanitize_endpoint_url(
                        f"{normalize_openai_base_url(base_url, primary.protocol)}/responses"
                    )
                else:
                    endpoint = sanitize_endpoint_url(f"{base_url.rstrip('/')}/chat/completions")
                return endpoint, model, True
            if explicit_registry:
                return "", "", False
            base_url = self._env_str("SUPPORT_DECISION_BASE_URL")
            api_key = self._env_str("SUPPORT_DECISION_API_KEY")
            model = self._env_str("SUPPORT_DECISION_MODEL") or DEFAULT_DECISION_MODEL
            configured = bool(base_url and api_key)
            endpoint = ""
            if base_url:
                try:
                    endpoint = sanitize_endpoint_url(
                        build_systemone_url(base_url, allow_private=self._allow_private_urls())
                    )
                except ValueError:
                    endpoint = sanitize_endpoint_url(base_url)
            return endpoint, (model if configured else ""), configured

        if key == "rag_llm_api":
            primary = self._resolve_slot_primary(SLOT_TIER2_RAG_CHAT)
            if primary is not None:
                return sanitize_endpoint_url(primary.provider.base_url), primary.model.model_name, True
            if explicit_registry:
                return "", "", False
            base_url = self._env_str("RAG_LLM_API_BASE")
            api_key = self._env_str("RAG_LLM_API_KEY")
            model = self._env_str("RAG_LLM_MODEL")
            configured = bool(base_url and api_key and model)
            endpoint = sanitize_endpoint_url(base_url) if base_url else ""
            return endpoint, model, configured

        if key == "rag_embedding_api":
            primary = self._resolve_slot_primary(SLOT_RAG_EMBEDDING)
            if primary is not None:
                return sanitize_endpoint_url(primary.provider.base_url), primary.model.model_name, True
            if explicit_registry:
                return "", "", False
            base_url = self._env_str("RAG_EMBEDDING_API_BASE")
            api_key = self._env_str("RAG_EMBEDDING_API_KEY")
            model = self._env_str("RAG_EMBEDDING_MODEL")
            configured = bool(base_url and api_key and model)
            endpoint = sanitize_endpoint_url(base_url) if base_url else ""
            return endpoint, model, configured

        if key == "cloud_hosting":
            raw_url = self._env_str("WECHAT_CLOUD_HOSTING_URL")
            configured = bool(raw_url or (latest and latest.get("status") != "unconfigured"))
            endpoint = sanitize_endpoint_url(self._cloud_healthz_url(raw_url)) if raw_url else ""
            return endpoint, "", configured

        if key == "sqlite_store":
            return f"sqlite:///{self.store.db_path.name}", "", True

        if key == "rag_index":
            resolved = self._resolve_index_dir()
            endpoint = f"local://{resolved.name}" if resolved is not None else ""
            return endpoint, "", True

        if key == "relay_pipeline":
            return "local://relay-pipeline", "", True

        return "", "", False

    def get_dashboard_payload(
        self,
        *,
        history_limit: int = 36,
        recent_limit: int = 40,
    ) -> dict[str, Any]:
        """Build the full admin monitor dashboard payload from SQLite + live config metadata."""
        snap = self.store.dashboard_service_monitor_snapshot(
            BUILTIN_SERVICE_KEYS,
            history_limit=history_limit,
            recent_limit=recent_limit,
        )
        latest_by_service = snap["latest_by_service"]
        history_by_service = snap["history_by_service"]
        stats_24h_by_service = snap["stats_24h_by_service"]

        services: list[dict[str, Any]] = []
        configured_count = 0
        ok_count = 0
        degraded_count = 0
        down_count = 0
        unconfigured_count = 0
        unknown_count = 0

        weighted_up = 0
        weighted_active = 0
        ext_latencies: list[int] = []

        for spec in BUILTIN_SERVICE_SPECS:
            latest = latest_by_service.get(spec.key)
            history = history_by_service.get(spec.key, [])
            stats_24h = stats_24h_by_service.get(spec.key, {})
            endpoint, model, configured = self._service_metadata(spec, latest)

            services.append(
                {
                    "key": spec.key,
                    "name": spec.name,
                    "group": spec.group,
                    "description": spec.description,
                    "endpoint": endpoint,
                    "model": model,
                    "configured": configured,
                    "supports_deep": spec.supports_deep,
                    "latest": latest,
                    "history": history,
                    "stats_24h": stats_24h,
                }
            )

            if not configured:
                unconfigured_count += 1
                continue

            configured_count += 1
            latest_status = latest.get("status") if isinstance(latest, dict) else None
            if latest_status == "ok":
                ok_count += 1
            elif latest_status == "degraded":
                degraded_count += 1
            elif latest_status == "down":
                down_count += 1
            else:
                unknown_count += 1

            active_total = int(stats_24h.get("active_total", 0) or 0)
            if active_total > 0:
                weighted_active += active_total
                weighted_up += int(stats_24h.get("ok", 0) or 0) + int(stats_24h.get("degraded", 0) or 0)

            if spec.group == "external_api":
                lat = None
                if isinstance(latest, dict) and latest.get("status") != "unconfigured":
                    lat = latest.get("latency_ms")
                if lat is None:
                    lat = stats_24h.get("avg_latency_ms")
                if lat is not None:
                    ext_latencies.append(int(lat))

        if down_count > 0:
            overall_status = "down"
        elif degraded_count > 0:
            overall_status = "degraded"
        elif ok_count > 0 and unknown_count == 0:
            overall_status = "ok"
        else:
            overall_status = "unknown"

        overall_uptime_24h_pct = (
            round(weighted_up * 100.0 / weighted_active, 2) if weighted_active > 0 else None
        )
        external_avg_latency_ms = (
            round(sum(ext_latencies) / len(ext_latencies)) if ext_latencies else None
        )

        last_cycle_at_utc = self._last_cycle_at_utc
        if last_cycle_at_utc is None:
            latest_checks = [latest_by_service.get(key) for key in BUILTIN_SERVICE_KEYS]
            if all(
                isinstance(item, dict)
                and isinstance(item.get("checked_at_utc"), str)
                and bool(item.get("checked_at_utc"))
                for item in latest_checks
            ):
                oldest_latest = min(
                    latest_checks,
                    key=lambda item: float(item.get("checked_at_epoch") or 0.0),  # type: ignore[union-attr]
                )
                last_cycle_at_utc = str(oldest_latest["checked_at_utc"])  # type: ignore[index]

        return {
            "generated_at_epoch": snap["generated_at_epoch"],
            "generated_at_utc": snap["generated_at_utc"],
            "poll_interval_seconds": self.interval_seconds,
            "retention_days": self.retention_days,
            "scheduler_running": self.scheduler_running,
            "probe_in_progress": self.probe_in_progress,
            "last_cycle_at_utc": last_cycle_at_utc,
            "overall_status": overall_status,
            "summary_counts": {
                "total": len(services),
                "configured": configured_count,
                "ok": ok_count,
                "degraded": degraded_count,
                "down": down_count,
                "unconfigured": unconfigured_count,
                "unknown": unknown_count,
            },
            "overall_uptime_24h_pct": overall_uptime_24h_pct,
            "external_avg_latency_ms": external_avg_latency_ms,
            "runtime_errors_24h": snap["runtime_errors_24h"],
            "services": services,
            "recent_checks": snap["recent_checks"],
            "recent_incidents": snap["recent_incidents"],
        }

    # ------------------------------------------------------------------
    # Probe dispatcher & individual probes
    # ------------------------------------------------------------------

    def _run_single_probe(self, service_key: str, mode: str) -> dict[str, Any]:
        spec = SERVICE_SPECS_BY_KEY[service_key]
        effective_mode = mode if spec.supports_deep else "light"
        dispatch = {
            "wechat_api": self._probe_wechat_api,
            "decision_api": self._probe_decision_api,
            "rag_llm_api": self._probe_rag_llm_api,
            "rag_embedding_api": self._probe_rag_embedding_api,
            "cloud_hosting": self._probe_cloud_hosting,
            "sqlite_store": self._probe_sqlite_store,
            "rag_index": self._probe_rag_index,
            "relay_pipeline": self._probe_relay_pipeline,
        }
        try:
            return dispatch[service_key](effective_mode)
        except Exception as exc:
            _LOGGER.warning(
                "Unexpected probe exception: service=%s mode=%s exc=%s",
                service_key,
                effective_mode,
                type(exc).__name__,
            )
            return self._make_result(
                service_key=service_key,
                probe_mode=effective_mode,
                status="down",
                error_code=f"probe_exception_{type(exc).__name__}",
                summary=f"探活执行异常（{type(exc).__name__}）",
            )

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

    def _storage_warning(
        self, key: str, mode: str, path: Path, size: int, limit: int,
        detail: dict[str, Any], latency_ms: int | None,
    ) -> dict[str, Any] | None:
        try:
            free = shutil.disk_usage(path.parent).free
        except OSError:
            code, summary = "disk_usage_unavailable", "无法读取存储目录的可用空间"
        else:
            detail["disk_free_bytes"] = free
            if free < 512 * 1024 * 1024:
                code, summary = "disk_space_low", f"磁盘仅剩 {free // (1024 * 1024)} MiB，请及时扩容或离线归档"
            elif size * 10 >= limit * 9:
                name = "数据库" if key == "sqlite_store" else "中继日志"
                code = "backup_capacity_low"
                summary = f"{name}已达在线备份上限的 {size * 100 // limit}%，请安排离线归档"
            else:
                return None
        return self._make_result(
            service_key=key, probe_mode=mode, status="degraded", latency_ms=latency_ms,
            error_code=code, summary=summary, detail=detail,
        )

    def _probe_sqlite_store(self, mode: str) -> dict[str, Any]:
        deep = mode == "deep"
        started = time.monotonic()
        try:
            hc = self.store.quick_health_check(deep=deep)
        except Exception as exc:
            return self._make_result(
                service_key="sqlite_store",
                probe_mode=mode,
                status="down",
                latency_ms=round((time.monotonic() - started) * 1000),
                error_code=f"sqlite_{type(exc).__name__}",
                summary=f"SQLite 健康检查异常（{type(exc).__name__}）",
            )

        ok = bool(hc.get("ok"))
        latency_ms = hc.get("latency_ms")
        detail = {
            "journal_mode": str(hc.get("journal_mode", "")),
            "integrity": str(hc.get("integrity", "")),
            "schema_version": str(hc.get("schema_version", "")),
            "db_size_bytes": int(hc.get("db_size_bytes", 0)),
            "wal_size_bytes": int(hc.get("wal_size_bytes", 0)),
        }
        if not ok:
            return self._make_result(
                service_key="sqlite_store",
                probe_mode=mode,
                status="down",
                latency_ms=latency_ms,
                error_code="sqlite_integrity_failed" if deep else "sqlite_check_failed",
                summary=f"SQLite 自检失败（integrity={detail['integrity']}）",
                detail=detail,
            )

        warning = self._storage_warning(
            "sqlite_store", mode, self.store.db_path, detail["db_size_bytes"],
            MAX_BACKUP_SQLITE_BYTES, detail, latency_ms,
        )
        if warning:
            return warning

        summary = (
            f"SQLite WAL 读写正常，quick_check 通过（schema v{detail['schema_version']}）"
            if deep
            else f"SQLite WAL 读写正常（schema v{detail['schema_version']}）"
        )
        return self._make_result(
            service_key="sqlite_store",
            probe_mode=mode,
            status="ok",
            latency_ms=latency_ms,
            summary=summary,
            detail=detail,
        )

    @staticmethod
    def _docstore_signature(
        path: Path, metadata: os.stat_result
    ) -> tuple[Path, int, int, int, int, int]:
        return (
            path,
            metadata.st_dev,
            metadata.st_ino,
            metadata.st_size,
            metadata.st_mtime_ns,
            metadata.st_ctime_ns,
        )

    def _read_docstore_counts(self, path: Path) -> tuple[int, int] | None:
        # In-place updates can preserve both size and timestamps within one filesystem tick.
        with path.open("rb") as docstore:
            signature = self._docstore_signature(path, os.fstat(docstore.fileno()))
            digest = hashlib.file_digest(docstore, "sha256").digest()
            if self._docstore_signature(path, path.stat()) != signature:
                raise OSError("docstore.json changed while opening")
            cached = self._docstore_counts_cache
            if cached is not None and cached[0] == digest:
                return cached[1]
            docstore.seek(0)
            raw_docstore = json.load(docstore)
            if self._docstore_signature(path, path.stat()) != signature:
                raise OSError("docstore.json changed while reading")

        nodes_map = raw_docstore.get("docstore/data") if isinstance(raw_docstore, dict) else None
        if not isinstance(nodes_map, dict):
            return None

        chunk_count = 0
        doc_names: set[str] = set()
        for entry in nodes_map.values():
            if not isinstance(entry, dict):
                continue
            chunk_count += 1
            inner = entry.get("__data__")
            if isinstance(inner, dict):
                meta = inner.get("metadata")
                if isinstance(meta, dict):
                    fname = str(meta.get("file_name") or meta.get("doc_title") or "").strip()
                    if fname:
                        doc_names.add(fname)

        ref_info = raw_docstore.get("docstore/ref_doc_info")
        doc_count = len(doc_names) if doc_names else (len(ref_info) if isinstance(ref_info, dict) else 0)
        counts = (doc_count, chunk_count)
        self._docstore_counts_cache = (digest, counts)
        return counts

    def _probe_rag_index(self, mode: str) -> dict[str, Any]:
        started = time.monotonic()
        resolved_dir = self._resolve_index_dir()

        tier2_ready: bool | None = None
        preset_count: int | None = None
        asset_load_errors: list[dict[str, str]] = []
        template_count: int | None = None
        filter_rule_count: int | None = None
        prompt_count: int | None = None
        policy_count: int | None = None
        if self.responder is not None:
            tier2_ready = getattr(self.responder, "knowledge_responder", None) is not None
            catalog = getattr(self.responder, "preset_catalog", None)
            presets = getattr(catalog, "presets", None) if catalog is not None else None
            preset_count = len(presets) if presets is not None else 0
            get_errors = getattr(self.responder, "get_asset_load_errors", None)
            if callable(get_errors):
                try:
                    raw_errors = get_errors()
                    if isinstance(raw_errors, Sequence):
                        asset_load_errors = [
                            {
                                "category": str(item.get("category") or ""),
                                "filename": str(item.get("filename") or ""),
                                "error": str(item.get("error") or ""),
                            }
                            for item in raw_errors
                            if isinstance(item, Mapping)
                        ]
                except Exception:
                    asset_load_errors = []
            get_tpl_catalog = getattr(self.responder, "get_template_catalog", None)
            if callable(get_tpl_catalog):
                try:
                    tpl_catalog = get_tpl_catalog()
                    tpls = getattr(tpl_catalog, "templates", None)
                    if tpls is not None:
                        template_count = len(tpls)
                except Exception:
                    pass
            get_flt_catalog = getattr(self.responder, "get_filter_rule_catalog", None)
            if callable(get_flt_catalog):
                try:
                    flt_catalog = get_flt_catalog()
                    rules = getattr(flt_catalog, "rules", None)
                    if rules is not None:
                        filter_rule_count = len(rules)
                except Exception:
                    pass
            get_prompt_catalog = getattr(self.responder, "get_prompt_catalog", None)
            if callable(get_prompt_catalog):
                try:
                    prompt_catalog = get_prompt_catalog()
                    prompts = getattr(prompt_catalog, "prompts", None)
                    if prompts is not None:
                        prompt_count = len(prompts)
                except Exception:
                    pass
            get_policy_catalog = getattr(self.responder, "get_policy_catalog", None)
            if callable(get_policy_catalog):
                try:
                    policy_catalog = get_policy_catalog()
                    policies = getattr(policy_catalog, "policies", None)
                    if policies is not None:
                        policy_count = len(policies)
                except Exception:
                    pass

        if resolved_dir is None or not resolved_dir.is_dir():
            self._docstore_counts_cache = None
            return self._make_result(
                service_key="rag_index",
                probe_mode="light",
                status="down",
                latency_ms=round((time.monotonic() - started) * 1000),
                error_code="index_missing",
                summary="Tier 2 向量索引目录不存在",
                detail={
                    "index_dir_exists": False,
                    "docstore_exists": False,
                    "vector_store_exists": False,
                    "doc_count": 0,
                    "chunk_count": 0,
                    "tier2_ready": tier2_ready,
                    "preset_count": preset_count,
                },
            )

        docstore_path = resolved_dir / "docstore.json"
        vector_path = resolved_dir / "default__vector_store.json"
        vector_exists = vector_path.is_file()

        error_code = ""
        summary = ""
        doc_count = chunk_count = 0
        try:
            counts = self._read_docstore_counts(docstore_path)
        except (FileNotFoundError, IsADirectoryError, NotADirectoryError):
            error_code = "docstore_missing"
            summary = "索引目录缺少 docstore.json"
        except (OSError, ValueError):
            error_code = "docstore_corrupt"
            summary = "docstore.json 解析失败或文件损坏"
        else:
            if counts is None:
                error_code = "docstore_corrupt"
                summary = "docstore.json 缺少有效的 docstore/data 结构"
            else:
                doc_count, chunk_count = counts

        latency_ms = round((time.monotonic() - started) * 1000)
        if error_code:
            self._docstore_counts_cache = None
            return self._make_result(
                service_key="rag_index",
                probe_mode="light",
                status="down",
                latency_ms=latency_ms,
                error_code=error_code,
                summary=summary,
                detail={
                    "index_dir_exists": True,
                    "docstore_exists": error_code != "docstore_missing",
                    "vector_store_exists": vector_exists,
                    "doc_count": 0,
                    "chunk_count": 0,
                    "tier2_ready": tier2_ready,
                    "preset_count": preset_count,
                },
            )

        vector_size_bytes = vector_path.stat().st_size if vector_exists else 0
        detail: dict[str, Any] = {
            "index_dir_exists": True,
            "docstore_exists": True,
            "vector_store_exists": vector_exists,
            "vector_store_size_bytes": vector_size_bytes,
            "doc_count": doc_count,
            "chunk_count": chunk_count,
            "tier2_ready": tier2_ready,
            "preset_count": preset_count,
            "template_count": template_count,
            "filter_rule_count": filter_rule_count,
            "prompt_count": prompt_count,
            "policy_count": policy_count,
            "asset_load_error_count": len(asset_load_errors),
            "asset_load_errors": asset_load_errors[:10],
        }

        if chunk_count == 0:
            return self._make_result(
                service_key="rag_index",
                probe_mode="light",
                status="down",
                latency_ms=latency_ms,
                error_code="index_empty",
                summary="docstore.json 中文本块数量为 0",
                detail=detail,
            )

        if not vector_exists or vector_size_bytes == 0:
            return self._make_result(
                service_key="rag_index",
                probe_mode="light",
                status="down",
                latency_ms=latency_ms,
                error_code="vector_store_missing",
                summary=(
                    "索引目录缺少 default__vector_store.json"
                    if not vector_exists
                    else "default__vector_store.json 文件为空"
                ),
                detail=detail,
            )

        if self.responder is not None and not tier2_ready:
            return self._make_result(
                service_key="rag_index",
                probe_mode="light",
                status="degraded",
                latency_ms=latency_ms,
                error_code="tier2_not_loaded",
                summary=f"磁盘索引存在（{chunk_count} 块），但 Tier 2 响应器未就绪",
                detail=detail,
            )

        if asset_load_errors:
            bad_files = "、".join(
                (
                    f"{item['category']}/{item['filename']}"
                    if item.get("category")
                    else item.get("filename", "")
                )
                for item in asset_load_errors[:5]
                if item.get("filename")
            )
            extra_suffix = (
                f" 等 {len(asset_load_errors)} 个文件"
                if len(asset_load_errors) > 5
                else f"（共 {len(asset_load_errors)} 个）"
            )
            return self._make_result(
                service_key="rag_index",
                probe_mode="light",
                status="degraded",
                latency_ms=latency_ms,
                error_code="asset_load_errors",
                summary=f"索引就绪，但存在损坏的动态资产文件：{bad_files}{extra_suffix}",
                detail=detail,
            )

        preset_suffix = f"，已加载 {preset_count} 条预设" if preset_count is not None else ""
        return self._make_result(
            service_key="rag_index",
            probe_mode="light",
            status="ok",
            latency_ms=latency_ms,
            summary=f"索引就绪（{doc_count} 篇文档 / {chunk_count} 个文本块{preset_suffix}）",
            detail=detail,
        )

    def _probe_relay_pipeline(self, mode: str) -> dict[str, Any]:
        started = time.monotonic()
        try:
            metrics = self.store.overview_metrics()
        except Exception as exc:
            return self._make_result(
                service_key="relay_pipeline",
                probe_mode="light",
                status="down",
                latency_ms=round((time.monotonic() - started) * 1000),
                error_code=f"metrics_{type(exc).__name__}",
                summary=f"读取管道运行指标失败（{type(exc).__name__}）",
            )

        open_batches = int(metrics.get("open_batches", 0) or 0)
        processing_batches = int(metrics.get("processing_batches", 0) or 0)
        queued_batches = int(metrics.get("queued_batches", 0) or 0)
        backlog = open_batches + queued_batches

        scheduler_running: bool | None = None
        auto_reply_enabled: bool | None = None
        if self.pipeline is not None:
            task = getattr(self.pipeline, "_scheduler_task", None)
            scheduler_running = bool(task is not None and not task.done())
            auto_reply_enabled = bool(getattr(self.pipeline, "auto_reply_enabled", False))

        relay_log_accessible: bool | None = None
        if self.relay_log_path is not None:
            if self.relay_log_path.exists():
                relay_log_accessible = os.access(self.relay_log_path, os.R_OK | os.W_OK)
            else:
                parent = self.relay_log_path.parent
                relay_log_accessible = parent.is_dir() and os.access(parent, os.R_OK | os.W_OK)

        latency_ms = round((time.monotonic() - started) * 1000)
        detail: dict[str, Any] = {
            "scheduler_running": scheduler_running,
            "auto_reply_enabled": auto_reply_enabled,
            "merge_enabled": bool(metrics.get("merge_enabled", False)),
            "open_batches": open_batches,
            "processing_batches": processing_batches,
            "queued_batches": queued_batches,
            "backlog_batches": backlog,
            "open_staff_cases": int(metrics.get("open_staff_cases", 0) or 0),
            "relay_log_accessible": relay_log_accessible,
        }

        if self.pipeline is not None and not scheduler_running:
            return self._make_result(
                service_key="relay_pipeline",
                probe_mode="light",
                status="down",
                latency_ms=latency_ms,
                error_code="scheduler_stopped",
                summary="消息合批调度协程未运行",
                detail=detail,
            )

        if relay_log_accessible is False:
            return self._make_result(
                service_key="relay_pipeline",
                probe_mode="light",
                status="degraded",
                latency_ms=latency_ms,
                error_code="relay_log_unwritable",
                summary="中继日志文件或目录不可读写",
                detail=detail,
            )

        if self.relay_log_path is not None:
            try:
                size = self.relay_log_path.stat().st_size
            except FileNotFoundError:
                size = 0
            detail["relay_log_bytes"] = size
            warning = self._storage_warning(
                "relay_pipeline", "light", self.relay_log_path, size, MAX_BACKUP_RELAY_BYTES, detail, latency_ms,
            )
            if warning:
                return warning

        if backlog > 20:
            return self._make_result(
                service_key="relay_pipeline",
                probe_mode="light",
                status="degraded",
                latency_ms=latency_ms,
                error_code="batch_backlog_high",
                summary=f"合批待处理队列积压偏高（{backlog} 批）",
                detail=detail,
            )

        return self._make_result(
            service_key="relay_pipeline",
            probe_mode="light",
            status="ok",
            latency_ms=latency_ms,
            summary=f"合批与调度管道正常（待处理 {backlog} 批，处理中 {processing_batches} 批）",
            detail=detail,
        )
