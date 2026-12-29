from __future__ import annotations

import asyncio
import logging
import os
import traceback
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from fastapi import FastAPI

from support_backend import (
    ArticleArchiveStore,
    PresetCatalog,
    ServiceMonitor,
    SupportPipeline,
    SupportResponder,
    SupportStore,
)
from support_backend.asset_restore import recover_asset_restore
from support_backend.assets_migration import resolve_active_presets_dirs
from support_backend.filter_rules import FilterRuleCatalog
from support_backend.knowledge import Tier2KnowledgeResponder
from support_backend.knowledge_index import recover_tier2_index
from support_backend.llm_client import UnifiedModelRouter
from support_backend.media import MediaStore, StaffFeedbackMediaStore, recover_pending_uploads
from support_backend.model_config import ModelRegistry
from support_backend.policies import PolicyCatalog
from support_backend.prompts import PromptCatalog
from support_backend.rag_pipeline import RagPromotionManager
from support_backend.relay_client import WeChatDirectClient
from support_backend.relay_event_store import RelayEventStoreCore
from support_backend.runtime_logs import (
    attach_log_store,
    detach_log_store,
    format_exception_detail,
    install_stdlib_log_handler,
    log_info,
    log_warning,
    uninstall_stdlib_log_handler,
)
from support_backend.templates import TemplateCatalog


LOGGER = logging.getLogger("uvicorn.error")


@dataclass(frozen=True)
class RelayPathSettings:
    module_file: str
    log_path: Path
    support_db_path_raw: str
    corpus_dir_raw: str
    index_dir_raw: str


@dataclass(frozen=True)
class RelaySupportSettings:
    auto_learn_enabled: bool
    auto_reply_enabled: bool
    case_relation_min_confidence: float
    closed_reopen_window_seconds: float
    gray_enroll_keyword: str
    immediate_max_preempts: int | None
    learn_auto_min_confidence: float
    learn_auto_min_readers: int
    log_debug_retention_days: int
    log_max_rows: int
    log_retention_days: int
    long_answer_chars: int
    max_wait_seconds: float
    merge_enabled: bool
    monitor_enabled: bool
    monitor_interval_seconds: float
    monitor_retention_days: int
    preset_min_confidence: float
    quiet_seconds: float
    rag_preset_scan_enabled: bool
    replied_continuity_window_seconds: float
    route_clarify_min_confidence: float
    route_direct_min_confidence: float
    route_emergency_min_confidence: float
    route_feedback_min_confidence: float
    route_preset_min_confidence: float
    tier2_enabled: bool
    tier2_min_score: float
    tier2_top_k: int


@dataclass(frozen=True)
class RelayLifecycleFlags:
    auth_configured: bool
    direct_credentials_configured: bool
    cloud_header_checks: bool
    direct_echo_enabled: bool
    cloud_echo_enabled: bool


@dataclass(frozen=True)
class RelayLifecycleSettings:
    paths: RelayPathSettings
    support: RelaySupportSettings
    flags: RelayLifecycleFlags


@dataclass(frozen=True)
class RelayLifecycleHooks:
    relay_event_store_cls: type[RelayEventStoreCore]
    support_store_cls: Callable[..., SupportStore]
    migrate_runtime_assets: Callable[..., dict[str, Any]]
    direct_client: WeChatDirectClient = field(repr=False)
    build_support_pipeline_kwargs: Callable[..., dict[str, Any]]
    build_support_store_kwargs: Callable[..., dict[str, Any]]
    resolve_articles_dir: Callable[[Path | None], Path]
    resolve_media_dir: Callable[[Path | None], Path]
    resolve_staff_feedback_media_dir: Callable[[Path | None], Path]


def clear_application_state(application: FastAPI) -> None:
    application.state.service_monitor = None
    application.state.support_responder = None
    application.state.support_pipeline = None
    application.state.model_router = None
    application.state.model_registry = None
    application.state.article_store = None
    application.state.media_store = None
    application.state.relay_store = None
    application.state.rag_promotion_manager = None
    application.state.eval_workspace = None
    application.state.eval_dir = None
    application.state.templates_dir = None
    application.state.filters_dir = None
    application.state.prompts_dir = None
    application.state.policies_dir = None
    application.state.seed_assets_dir = None


@asynccontextmanager
async def lifespan(
    application: FastAPI,
    settings: RelayLifecycleSettings,
    hooks: RelayLifecycleHooks,
):
    if not settings.flags.auth_configured:
        raise RuntimeError(
            "RELAY_AUTH_TOKEN (or RELAY_INGEST_TOKEN / RELAY_ADMIN_TOKEN) must be set before starting the relay receiver"
        )
    support_store: SupportStore | None = None
    pipeline: SupportPipeline | None = None
    service_monitor: ServiceMonitor | None = None
    try:
        db_path = (
            Path(settings.paths.support_db_path_raw)
            if settings.paths.support_db_path_raw
            else (settings.paths.log_path.parent / "library-support.db")
        )
        media_store = MediaStore(hooks.resolve_media_dir(db_path))
        application.state.media_store = media_store
        staff_feedback_media_store = StaffFeedbackMediaStore(
            hooks.resolve_staff_feedback_media_dir(db_path)
        )
        application.state.staff_feedback_media_store = staff_feedback_media_store
        max_wait_seconds = max(settings.support.max_wait_seconds, settings.support.quiet_seconds)
        support_store = hooks.support_store_cls(
            db_path,
            **hooks.build_support_store_kwargs(
                max_wait_seconds=max_wait_seconds,
                media_store=media_store,
                staff_feedback_media_store=staff_feedback_media_store,
            ),
        )
        # Only the next generation can have been staged without a committed SQLite clear.
        recover_epoch = support_store.maintenance_epoch + 1
        await asyncio.to_thread(media_store.restore_history_clear, recover_epoch)
        reader_root = media_store.root_dir
        feedback_root = staff_feedback_media_store.root_dir
        reader_names = support_store.list_retained_media_storage_names
        feedback_names = support_store.list_staff_feedback_media_storage_names
        shared_root = os.path.realpath(reader_root) == os.path.realpath(feedback_root)

        def shared_names() -> list[str]:
            return reader_names() + feedback_names()

        for root, load_names in ((reader_root, reader_names), (feedback_root, feedback_names)):
            try:
                await asyncio.to_thread(recover_pending_uploads, root, shared_names if shared_root else load_names)
            except OSError as exc:
                log_warning(
                    "storage", "media.upload_recovery_failed",
                    "未完成的附件上传清理失败，将在下次启动重试",
                    detail={"errno": exc.errno}, store=support_store,
                )
        relay_store = await asyncio.to_thread(
            hooks.relay_event_store_cls, settings.paths.log_path, recover_epoch=recover_epoch,
            restore_epoch=support_store.maintenance_epoch,
        )
        application.state.relay_store = relay_store
        attach_log_store(support_store)
        install_stdlib_log_handler()
        corpus_dir = Path(settings.paths.corpus_dir_raw)
        dynamic_corpus_raw = os.environ.get("SUPPORT_DYNAMIC_CORPUS_DIR", "").strip()
        dynamic_corpus_dir = (
            Path(dynamic_corpus_raw)
            if dynamic_corpus_raw
            else (db_path.parent / "corpus")
        )
        dynamic_presets_raw = os.environ.get("SUPPORT_DYNAMIC_PRESETS_DIR", "").strip()
        dynamic_presets_dir = (
            Path(dynamic_presets_raw)
            if dynamic_presets_raw
            else (db_path.parent / "presets")
        )
        runtime_index_raw = os.environ.get("SUPPORT_RUNTIME_INDEX_DIR", "").strip()
        runtime_index_dir = (
            Path(runtime_index_raw)
            if runtime_index_raw
            else (db_path.parent / "index_v2")
        )
        templates_dir_raw = os.environ.get("SUPPORT_TEMPLATES_DIR", "").strip()
        templates_dir = (
            Path(templates_dir_raw)
            if templates_dir_raw
            else (db_path.parent / "templates")
        )
        filters_dir_raw = os.environ.get("SUPPORT_FILTERS_DIR", "").strip()
        filters_dir = (
            Path(filters_dir_raw)
            if filters_dir_raw
            else (db_path.parent / "filters")
        )
        prompts_dir_raw = os.environ.get("SUPPORT_PROMPTS_DIR", "").strip()
        prompts_dir = (
            Path(prompts_dir_raw)
            if prompts_dir_raw
            else (db_path.parent / "prompts")
        )
        policies_dir_raw = os.environ.get("SUPPORT_POLICIES_DIR", "").strip()
        policies_dir = (
            Path(policies_dir_raw)
            if policies_dir_raw
            else (db_path.parent / "policies")
        )
        seed_assets_raw = os.environ.get("SUPPORT_SEED_ASSETS_DIR", "").strip()
        seed_assets_dir = (
            Path(seed_assets_raw)
            if seed_assets_raw
            else (Path(settings.paths.module_file).resolve().parent / "data" / "seed-assets")
        )
        eval_dir_raw = os.environ.get("SUPPORT_EVAL_DIR", "").strip()
        eval_dir = (
            Path(eval_dir_raw)
            if eval_dir_raw
            else (db_path.parent / "eval")
        )
        await asyncio.to_thread(
            recover_asset_restore, db_path, support_store.maintenance_epoch, {
                "corpus": dynamic_corpus_dir,
                "presets": dynamic_presets_dir,
                "templates": templates_dir,
                "filters": filters_dir,
                "prompts": prompts_dir,
                "policies": policies_dir,
                "eval": eval_dir,
            },
        )

        try:
            migration_report = hooks.migrate_runtime_assets(
                runtime_root=db_path.parent,
                static_corpus_dir=corpus_dir,
                dynamic_corpus_dir=dynamic_corpus_dir,
                dynamic_presets_dir=dynamic_presets_dir,
                templates_dir=templates_dir,
                filters_dir=filters_dir,
                prompts_dir=prompts_dir,
                policies_dir=policies_dir,
                eval_dir=eval_dir,
                seed_assets_dir=seed_assets_dir if seed_assets_dir.is_dir() else None,
                db_path=db_path,
            )
            seeded_now = []
            for category, info in migration_report["categories"].items():
                errors = info["errors"]
                if errors:
                    log_warning(
                        "system",
                        "assets.migration_failed",
                        f"运行时资产迁移不完整（{category}，{len(errors)} 个文件失败）",
                        flow_stage="系统启动 → 动态资产迁移异常",
                        detail={
                            "category": category,
                            "failed_count": len(errors),
                            "files": [error.partition(": ")[0] for error in errors[:10]],
                        },
                        store=support_store,
                    )
                elif info["seeded_now"]:
                    seeded_now.append(category)
            if seeded_now:
                log_info(
                    "system",
                    "assets.migrated",
                    f"运行时动态资产初始化完成（seeded={','.join(seeded_now)}）",
                    flow_stage="系统启动 → 动态资产初始化",
                    detail={"seeded_categories": seeded_now, "runtime_root": str(db_path.parent)},
                    store=support_store,
                    also_stdlib=False,
                )
        except Exception as exc:
            log_warning(
                "system",
                "assets.migration_failed",
                f"运行时动态资产迁移跳过（{type(exc).__name__}）",
                flow_stage="系统启动 → 动态资产迁移异常",
                detail=format_exception_detail(exc),
                store=support_store,
                also_stdlib=False,
            )
            LOGGER.warning(
                "Runtime asset migration skipped: reason=%s",
                type(exc).__name__,
                extra={"_runtime_log_recorded": True},
            )

        active_static_presets, active_dynamic_presets = resolve_active_presets_dirs(
            corpus_dir, dynamic_presets_dir
        )
        preset_catalog = PresetCatalog.from_corpus_dirs(
            active_static_presets, active_dynamic_presets
        )
        try:
            fallback_template_overrides = support_store.get_builtin_template_overrides()
        except Exception:
            fallback_template_overrides = {}
        template_catalog = TemplateCatalog.from_dir(
            templates_dir,
            fallback_overrides=fallback_template_overrides,
        )
        filter_rule_catalog = FilterRuleCatalog.from_dir(filters_dir)
        prompt_catalog = PromptCatalog.from_dir(prompts_dir)
        policy_catalog = PolicyCatalog.from_dir(policies_dir)

        models_config_raw = os.environ.get("SUPPORT_MODELS_CONFIG_PATH", "").strip()
        models_config_path = (
            Path(models_config_raw)
            if models_config_raw
            else (db_path.parent / "models.json")
        )
        model_registry = ModelRegistry(models_config_path)
        model_router = UnifiedModelRouter(model_registry)
        application.state.model_registry = model_registry
        application.state.model_router = model_router

        knowledge_responder: Tier2KnowledgeResponder | None = None
        baseline_index_dir = Path(settings.paths.index_dir_raw)
        try:
            recover_tier2_index(runtime_index_dir, allow_legacy_backup=True)
            recover_tier2_index(baseline_index_dir)
        except OSError as exc:
            LOGGER.warning("Tier 2 index recovery failed: reason=%s", type(exc).__name__)
        index_dir = (
            runtime_index_dir
            if (runtime_index_dir / "docstore.json").is_file()
            else baseline_index_dir
        )
        if settings.support.tier2_enabled and index_dir.is_dir() and any(index_dir.iterdir()):
            try:
                knowledge_responder = Tier2KnowledgeResponder(
                    index_dir=index_dir,
                    top_k=settings.support.tier2_top_k,
                    min_score=settings.support.tier2_min_score,
                    long_threshold=settings.support.long_answer_chars,
                    model_router=model_router,
                    prompt_catalog_getter=lambda: prompt_catalog,
                    policy_catalog_getter=lambda: policy_catalog,
                )
            except Exception as exc:
                frames = traceback.extract_tb(exc.__traceback__)
                loc = f"{Path(frames[-1].filename).name}:{frames[-1].lineno}" if frames else "-"
                reason = getattr(exc, "code", type(exc).__name__)
                log_warning(
                    "tier2",
                    "tier2.init_skipped",
                    f"Tier 2 知识库初始化跳过（reason={reason}）",
                    flow_stage="系统启动 → Tier 2 初始化跳过",
                    detail={"reason": reason, "loc": loc},
                    store=support_store,
                    also_stdlib=False,
                )
                LOGGER.warning(
                    "Tier 2 knowledge initialization skipped: reason=%s loc=%s",
                    reason,
                    loc,
                    extra={"_runtime_log_recorded": True},
                )

        responder = SupportResponder(
            store=support_store,
            preset_catalog=preset_catalog,
            decision_client=None,
            model_router=model_router,
            knowledge_responder=knowledge_responder,
            clarify_generator=knowledge_responder.generate_clarify_question if knowledge_responder is not None else None,
            preset_min_confidence=settings.support.preset_min_confidence,
            case_relation_min_confidence=settings.support.case_relation_min_confidence,
            route_direct_min_confidence=settings.support.route_direct_min_confidence,
            route_feedback_min_confidence=settings.support.route_feedback_min_confidence,
            route_preset_min_confidence=settings.support.route_preset_min_confidence,
            route_clarify_min_confidence=settings.support.route_clarify_min_confidence,
            route_emergency_min_confidence=settings.support.route_emergency_min_confidence,
            replied_continuity_window_seconds=settings.support.replied_continuity_window_seconds,
            closed_reopen_window_seconds=settings.support.closed_reopen_window_seconds,
            tier2_top_k=settings.support.tier2_top_k,
            tier2_min_score=settings.support.tier2_min_score,
            tier2_long_threshold=settings.support.long_answer_chars,
            corpus_dir=corpus_dir,
            dynamic_corpus_dir=dynamic_corpus_dir,
            dynamic_presets_dir=dynamic_presets_dir,
            templates_dir=templates_dir,
            filters_dir=filters_dir,
            prompts_dir=prompts_dir,
            policies_dir=policies_dir,
            seed_assets_dir=seed_assets_dir,
            template_catalog=template_catalog,
            filter_rule_catalog=filter_rule_catalog,
            prompt_catalog=prompt_catalog,
            policy_catalog=policy_catalog,
            runtime_index_dir=runtime_index_dir,
            baseline_index_dir=baseline_index_dir if settings.paths.index_dir_raw else None,
            tier2_enabled=settings.support.tier2_enabled,
            auto_learn_enabled=settings.support.auto_learn_enabled,
            learn_auto_min_confidence=settings.support.learn_auto_min_confidence,
            learn_auto_min_readers=settings.support.learn_auto_min_readers,
            gray_enroll_keyword=settings.support.gray_enroll_keyword,
            rag_preset_scan_enabled=settings.support.rag_preset_scan_enabled,
        )

        support_store.set_filter_rules_getter(responder.get_filter_rule_catalog)
        application.state.templates_dir = templates_dir
        application.state.filters_dir = filters_dir
        application.state.prompts_dir = prompts_dir
        application.state.policies_dir = policies_dir
        application.state.seed_assets_dir = seed_assets_dir

        async def _compact_relay_log() -> None:
            try:
                purged_relay = await asyncio.to_thread(
                    relay_store.purge_expired, now_epoch=support_store.now(),
                )
                if purged_relay > 0:
                    LOGGER.info("Relay event log compacted: purged_events=%d", purged_relay)
            except Exception as exc:
                LOGGER.warning("Relay event log compaction failed: reason=%s", type(exc).__name__)

        pipeline = SupportPipeline(
            support_store,
            **hooks.build_support_pipeline_kwargs(
                triage_fn=responder.triage,
                on_purge=_compact_relay_log,
            ),
        )
        pipeline.commit_handler = lambda outcome, plan: responder.apply_committed_plan(
            outcome, plan, deliver_reply_fn=pipeline.deliver_reply
        )
        application.state.support_responder = responder
        application.state.support_pipeline = pipeline
        articles_dir = hooks.resolve_articles_dir(db_path)
        application.state.article_store = ArticleArchiveStore(
            articles_dir,
            policy_catalog_getter=responder.get_policy_catalog,
        )
        application.state.rag_promotion_manager = RagPromotionManager(
            corpus_dir=corpus_dir,
            dynamic_corpus_dir=dynamic_corpus_dir,
            runtime_index_dir=runtime_index_dir,
            staged_dir=articles_dir,
            reload_index_fn=responder.reload_knowledge_index,
            db_path=db_path,
        )
        if settings.support.tier2_enabled:
            application.state.rag_promotion_manager.resume_pending_index_rebuild()
        application.state.eval_dir = eval_dir
        service_monitor = ServiceMonitor(
            support_store,
            pipeline=pipeline,
            responder=responder,
            model_registry=model_registry,
            index_dir=index_dir,
            relay_log_path=settings.paths.log_path,
            wechat_token_getter=(
                (lambda force_refresh=False: hooks.direct_client._get_access_token(force_refresh=force_refresh))
                if (settings.flags.direct_credentials_configured)
                else None
            ),
            interval_seconds=settings.support.monitor_interval_seconds,
            retention_days=settings.support.monitor_retention_days,
            enabled=settings.support.monitor_enabled,
        )
        application.state.service_monitor = service_monitor
        await asyncio.to_thread(relay_store.recover_pending, pipeline)
        await pipeline.start(wait_for_recovery=False)
        await service_monitor.start()
        effective_allowlist_count = len(
            support_store.active_static_readers(pipeline.auto_reply_allowlist) | support_store.allowlist_reader_ids()
        )
        log_info(
            "system",
            "system.ready",
            f"中继与客服后端服务就绪（presets={len(preset_catalog.presets)}，decision={responder.has_decision_router}，tier2={knowledge_responder is not None}）",
            flow_stage="系统启动 → 服务就绪",
            detail={
                "merge_enabled": settings.support.merge_enabled,
                "max_preempts": settings.support.immediate_max_preempts,
                "presets": len(preset_catalog.presets),
                "decision_ready": responder.has_decision_router,
                "tier2_ready": knowledge_responder is not None,
                "has_direct_creds": bool(settings.flags.direct_credentials_configured),
                "auto_reply": settings.support.auto_reply_enabled,
                "allowlist_count": effective_allowlist_count,
                "gray_enroll": bool(pipeline.gray_enroll_keyword),
                "monitor_enabled": settings.support.monitor_enabled,
                "monitor_interval_s": settings.support.monitor_interval_seconds,
                "cloud_header_checks": bool(settings.flags.cloud_header_checks),
                "log_retention_days": settings.support.log_retention_days,
                "log_debug_retention_days": settings.support.log_debug_retention_days,
                "log_max_rows": settings.support.log_max_rows,
            },
            store=support_store,
            also_stdlib=False,
        )
        LOGGER.info(
            "Relay receiver ready: log_path=%s db_path=%s articles_dir=%s merge_enabled=%s max_preempts=%s presets=%d decision_ready=%s tier2_ready=%s has_direct_creds=%s auto_reply=%s allowlist_count=%d gray_enroll=%s monitor_enabled=%s monitor_interval=%.0fs cloud_header_checks=%s direct_echo=%s cloud_echo=%s",
            settings.paths.log_path,
            db_path,
            articles_dir,
            str(settings.support.merge_enabled).lower(),
            settings.support.immediate_max_preempts,
            len(preset_catalog.presets),
            str(responder.has_decision_router).lower(),
            str(knowledge_responder is not None).lower(),
            str(bool(settings.flags.direct_credentials_configured)).lower(),
            str(settings.support.auto_reply_enabled).lower(),
            effective_allowlist_count,
            str(bool(pipeline.gray_enroll_keyword)).lower(),
            str(settings.support.monitor_enabled).lower(),
            settings.support.monitor_interval_seconds,
            str(bool(settings.flags.cloud_header_checks)).lower(),
            str(bool(settings.flags.direct_echo_enabled)).lower(),
            str(bool(settings.flags.cloud_echo_enabled)).lower(),
            extra={"_runtime_log_recorded": True},
        )
        yield
    finally:
        async with AsyncExitStack() as cleanup:
            cleanup.callback(clear_application_state, application)
            if support_store is not None:
                cleanup.callback(support_store.close)
                cleanup.callback(detach_log_store, support_store)
                cleanup.callback(uninstall_stdlib_log_handler)
            if pipeline is not None:
                cleanup.push_async_callback(pipeline.stop)
            if service_monitor is not None:
                cleanup.push_async_callback(service_monitor.stop)
            if support_store is not None:
                log_info(
                    "system",
                    "system.shutdown",
                    "中继与客服后端服务正在停止",
                    flow_stage="系统关闭 → 优雅停机",
                    store=support_store,
                    also_stdlib=False,
                )
