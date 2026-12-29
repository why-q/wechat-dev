from __future__ import annotations

import asyncio
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from .decision_client import DEFAULT_DECISION_MODEL, build_systemone_url
from .model_config import PROTOCOL_OPENAI_RESPONSES, SLOT_RAG_EMBEDDING, SLOT_TIER1_DECISION, SLOT_TIER2_RAG_CHAT, normalize_openai_base_url
from .schema import utc_iso
from .monitor_support import (
    BUILTIN_SERVICE_KEYS,
    BUILTIN_SERVICE_SPECS,
    SERVICE_SPECS_BY_KEY,
    ServiceSpec,
    _LOGGER,
    _WECHAT_DOMAIN_IP_URL,
    sanitize_endpoint_url,
)

class MonitorOverviewMixin:
    """MonitorOverview responsibilities for ServiceMonitor."""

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
