from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import time
from typing import Any
from urllib.error import HTTPError
from urllib.parse import urlsplit
from .model_config import ResolvedModel, SLOT_RAG_EMBEDDING, SLOT_TIER1_DECISION, SLOT_TIER2_RAG_CHAT
from .runtime_logs import (
    format_exception_detail,
    log_debug,
    log_error,
    log_warning,
)
from .shared import validate_http_base_url
from .monitor_support import (
    HttpProbeResponse,
    _LOGGER,
    _MAX_HTTP_RESPONSE_BYTES,
    _default_http_request,
    _normalize_http_response,
    _redact_text,
    _redact_value,
)

class MonitorRuntimeMixin:
    """MonitorRuntime responsibilities for ServiceMonitor."""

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
