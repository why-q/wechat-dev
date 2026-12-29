from __future__ import annotations

import asyncio
import os
import traceback
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fastapi import FastAPI


@dataclass(frozen=True)
class RelayLifecycleDependencies:
    module_file: str
    ArticleArchiveStore: Any
    FilterRuleCatalog: Any
    MediaStore: Any
    ModelRegistry: Any
    PolicyCatalog: Any
    PresetCatalog: Any
    PromptCatalog: Any
    RagPromotionManager: Any
    RelayEventStore: Any
    ServiceMonitor: Any
    StaffFeedbackMediaStore: Any
    SupportPipeline: Any
    SupportResponder: Any
    SupportStore: Any
    TemplateCatalog: Any
    Tier2KnowledgeResponder: Any
    UnifiedModelRouter: Any
    _APP_ID: Any
    _APP_SECRET: Any
    _CLOUD_ECHO_TEXT: Any
    _CLOUD_EXPECTED_APPID: Any
    _CLOUD_EXPECTED_ENV: Any
    _CLOUD_EXPECTED_SOURCE: Any
    _DIRECT_CLIENT: Any
    _DIRECT_ECHO_TEXT: Any
    _LOGGER: Any
    _LOG_PATH: Any
    _SUPPORT_AUTO_LEARN_ENABLED: Any
    _SUPPORT_AUTO_REPLY_ENABLED: Any
    _SUPPORT_CASE_RELATION_MIN_CONFIDENCE: Any
    _SUPPORT_CLOSED_REOPEN_WINDOW_SECONDS: Any
    _SUPPORT_CORPUS_DIR_RAW: Any
    _SUPPORT_DB_PATH_RAW: Any
    _SUPPORT_GRAY_ENROLL_KEYWORD: Any
    _SUPPORT_IMMEDIATE_MAX_PREEMPTS: Any
    _SUPPORT_INDEX_DIR_RAW: Any
    _SUPPORT_LEARN_AUTO_MIN_CONFIDENCE: Any
    _SUPPORT_LEARN_AUTO_MIN_READERS: Any
    _SUPPORT_LOG_DEBUG_RETENTION_DAYS: Any
    _SUPPORT_LOG_MAX_ROWS: Any
    _SUPPORT_LOG_RETENTION_DAYS: Any
    _SUPPORT_LONG_ANSWER_CHARS: Any
    _SUPPORT_MAX_WAIT_SECONDS: Any
    _SUPPORT_MERGE_ENABLED: Any
    _SUPPORT_MONITOR_ENABLED: Any
    _SUPPORT_MONITOR_INTERVAL_SECONDS: Any
    _SUPPORT_MONITOR_RETENTION_DAYS: Any
    _SUPPORT_PRESET_MIN_CONFIDENCE: Any
    _SUPPORT_QUIET_SECONDS: Any
    _SUPPORT_RAG_PRESET_SCAN_ENABLED: Any
    _SUPPORT_REPLIED_CONTINUITY_WINDOW_SECONDS: Any
    _SUPPORT_ROUTE_CLARIFY_MIN_CONFIDENCE: Any
    _SUPPORT_ROUTE_DIRECT_MIN_CONFIDENCE: Any
    _SUPPORT_ROUTE_EMERGENCY_MIN_CONFIDENCE: Any
    _SUPPORT_ROUTE_FEEDBACK_MIN_CONFIDENCE: Any
    _SUPPORT_ROUTE_PRESET_MIN_CONFIDENCE: Any
    _SUPPORT_TIER2_ENABLED: Any
    _SUPPORT_TIER2_MIN_SCORE: Any
    _SUPPORT_TIER2_TOP_K: Any
    _build_support_pipeline_kwargs: Any
    _build_support_store_kwargs: Any
    _clear_application_state: Any
    _effective_admin_token: Any
    _effective_ingest_token: Any
    _resolve_articles_dir: Any
    _resolve_media_dir: Any
    _resolve_staff_feedback_media_dir: Any
    attach_log_store: Any
    detach_log_store: Any
    format_exception_detail: Any
    install_stdlib_log_handler: Any
    log_info: Any
    log_warning: Any
    migrate_runtime_assets: Any
    recover_asset_restore: Any
    recover_pending_uploads: Any
    recover_tier2_index: Any
    resolve_active_presets_dirs: Any
    uninstall_stdlib_log_handler: Any



@asynccontextmanager
async def lifespan(application: FastAPI, deps: RelayLifecycleDependencies):
    if not deps._effective_ingest_token() and not deps._effective_admin_token():
        raise RuntimeError(
            "RELAY_AUTH_TOKEN (or RELAY_INGEST_TOKEN / RELAY_ADMIN_TOKEN) must be set before starting the relay receiver"
        )
    support_store: deps.SupportStore | None = None
    pipeline: deps.SupportPipeline | None = None
    service_monitor: deps.ServiceMonitor | None = None
    try:
        db_path = (
            Path(deps._SUPPORT_DB_PATH_RAW)
            if deps._SUPPORT_DB_PATH_RAW
            else (deps._LOG_PATH.parent / "library-support.db")
        )
        media_store = deps.MediaStore(deps._resolve_media_dir(db_path))
        application.state.media_store = media_store
        staff_feedback_media_store = deps.StaffFeedbackMediaStore(
            deps._resolve_staff_feedback_media_dir(db_path)
        )
        application.state.staff_feedback_media_store = staff_feedback_media_store
        max_wait_seconds = max(deps._SUPPORT_MAX_WAIT_SECONDS, deps._SUPPORT_QUIET_SECONDS)
        support_store = deps.SupportStore(
            db_path,
            **deps._build_support_store_kwargs(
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
                await asyncio.to_thread(deps.recover_pending_uploads, root, shared_names if shared_root else load_names)
            except OSError as exc:
                deps.log_warning(
                    "storage", "media.upload_recovery_failed",
                    "未完成的附件上传清理失败，将在下次启动重试",
                    detail={"errno": exc.errno}, store=support_store,
                )
        relay_store = await asyncio.to_thread(
            deps.RelayEventStore, deps._LOG_PATH, recover_epoch=recover_epoch,
            restore_epoch=support_store.maintenance_epoch,
        )
        application.state.relay_store = relay_store
        deps.attach_log_store(support_store)
        deps.install_stdlib_log_handler()
        corpus_dir = Path(deps._SUPPORT_CORPUS_DIR_RAW)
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
            else (Path(deps.module_file).resolve().parent / "data" / "seed-assets")
        )
        eval_dir_raw = os.environ.get("SUPPORT_EVAL_DIR", "").strip()
        eval_dir = (
            Path(eval_dir_raw)
            if eval_dir_raw
            else (db_path.parent / "eval")
        )
        await asyncio.to_thread(
            deps.recover_asset_restore, db_path, support_store.maintenance_epoch, {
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
            migration_report = deps.migrate_runtime_assets(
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
                    deps.log_warning(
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
                deps.log_info(
                    "system",
                    "assets.migrated",
                    f"运行时动态资产初始化完成（seeded={','.join(seeded_now)}）",
                    flow_stage="系统启动 → 动态资产初始化",
                    detail={"seeded_categories": seeded_now, "runtime_root": str(db_path.parent)},
                    store=support_store,
                    also_stdlib=False,
                )
        except Exception as exc:
            deps.log_warning(
                "system",
                "assets.migration_failed",
                f"运行时动态资产迁移跳过（{type(exc).__name__}）",
                flow_stage="系统启动 → 动态资产迁移异常",
                detail=deps.format_exception_detail(exc),
                store=support_store,
                also_stdlib=False,
            )
            deps._LOGGER.warning(
                "Runtime asset migration skipped: reason=%s",
                type(exc).__name__,
                extra={"_runtime_log_recorded": True},
            )

        active_static_presets, active_dynamic_presets = deps.resolve_active_presets_dirs(
            corpus_dir, dynamic_presets_dir
        )
        preset_catalog = deps.PresetCatalog.from_corpus_dirs(
            active_static_presets, active_dynamic_presets
        )
        try:
            fallback_template_overrides = support_store.get_builtin_template_overrides()
        except Exception:
            fallback_template_overrides = {}
        template_catalog = deps.TemplateCatalog.from_dir(
            templates_dir,
            fallback_overrides=fallback_template_overrides,
        )
        filter_rule_catalog = deps.FilterRuleCatalog.from_dir(filters_dir)
        prompt_catalog = deps.PromptCatalog.from_dir(prompts_dir)
        policy_catalog = deps.PolicyCatalog.from_dir(policies_dir)

        models_config_raw = os.environ.get("SUPPORT_MODELS_CONFIG_PATH", "").strip()
        models_config_path = (
            Path(models_config_raw)
            if models_config_raw
            else (db_path.parent / "models.json")
        )
        model_registry = deps.ModelRegistry(models_config_path)
        model_router = deps.UnifiedModelRouter(model_registry)
        application.state.model_registry = model_registry
        application.state.model_router = model_router

        knowledge_responder: deps.Tier2KnowledgeResponder | None = None
        baseline_index_dir = Path(deps._SUPPORT_INDEX_DIR_RAW)
        try:
            deps.recover_tier2_index(runtime_index_dir, allow_legacy_backup=True)
            deps.recover_tier2_index(baseline_index_dir)
        except OSError as exc:
            deps._LOGGER.warning("Tier 2 index recovery failed: reason=%s", type(exc).__name__)
        index_dir = (
            runtime_index_dir
            if (runtime_index_dir / "docstore.json").is_file()
            else baseline_index_dir
        )
        if deps._SUPPORT_TIER2_ENABLED and index_dir.is_dir() and any(index_dir.iterdir()):
            try:
                knowledge_responder = deps.Tier2KnowledgeResponder(
                    index_dir=index_dir,
                    top_k=deps._SUPPORT_TIER2_TOP_K,
                    min_score=deps._SUPPORT_TIER2_MIN_SCORE,
                    long_threshold=deps._SUPPORT_LONG_ANSWER_CHARS,
                    model_router=model_router,
                    prompt_catalog_getter=lambda: prompt_catalog,
                    policy_catalog_getter=lambda: policy_catalog,
                )
            except Exception as exc:
                frames = traceback.extract_tb(exc.__traceback__)
                loc = f"{Path(frames[-1].filename).name}:{frames[-1].lineno}" if frames else "-"
                reason = getattr(exc, "code", type(exc).__name__)
                deps.log_warning(
                    "tier2",
                    "tier2.init_skipped",
                    f"Tier 2 知识库初始化跳过（reason={reason}）",
                    flow_stage="系统启动 → Tier 2 初始化跳过",
                    detail={"reason": reason, "loc": loc},
                    store=support_store,
                    also_stdlib=False,
                )
                deps._LOGGER.warning(
                    "Tier 2 knowledge initialization skipped: reason=%s loc=%s",
                    reason,
                    loc,
                    extra={"_runtime_log_recorded": True},
                )

        responder = deps.SupportResponder(
            store=support_store,
            preset_catalog=preset_catalog,
            decision_client=None,
            model_router=model_router,
            knowledge_responder=knowledge_responder,
            clarify_generator=knowledge_responder.generate_clarify_question if knowledge_responder is not None else None,
            preset_min_confidence=deps._SUPPORT_PRESET_MIN_CONFIDENCE,
            case_relation_min_confidence=deps._SUPPORT_CASE_RELATION_MIN_CONFIDENCE,
            route_direct_min_confidence=deps._SUPPORT_ROUTE_DIRECT_MIN_CONFIDENCE,
            route_feedback_min_confidence=deps._SUPPORT_ROUTE_FEEDBACK_MIN_CONFIDENCE,
            route_preset_min_confidence=deps._SUPPORT_ROUTE_PRESET_MIN_CONFIDENCE,
            route_clarify_min_confidence=deps._SUPPORT_ROUTE_CLARIFY_MIN_CONFIDENCE,
            route_emergency_min_confidence=deps._SUPPORT_ROUTE_EMERGENCY_MIN_CONFIDENCE,
            replied_continuity_window_seconds=deps._SUPPORT_REPLIED_CONTINUITY_WINDOW_SECONDS,
            closed_reopen_window_seconds=deps._SUPPORT_CLOSED_REOPEN_WINDOW_SECONDS,
            tier2_top_k=deps._SUPPORT_TIER2_TOP_K,
            tier2_min_score=deps._SUPPORT_TIER2_MIN_SCORE,
            tier2_long_threshold=deps._SUPPORT_LONG_ANSWER_CHARS,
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
            baseline_index_dir=baseline_index_dir if deps._SUPPORT_INDEX_DIR_RAW else None,
            tier2_enabled=deps._SUPPORT_TIER2_ENABLED,
            auto_learn_enabled=deps._SUPPORT_AUTO_LEARN_ENABLED,
            learn_auto_min_confidence=deps._SUPPORT_LEARN_AUTO_MIN_CONFIDENCE,
            learn_auto_min_readers=deps._SUPPORT_LEARN_AUTO_MIN_READERS,
            gray_enroll_keyword=deps._SUPPORT_GRAY_ENROLL_KEYWORD,
            rag_preset_scan_enabled=deps._SUPPORT_RAG_PRESET_SCAN_ENABLED,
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
                    deps._LOGGER.info("Relay event log compacted: purged_events=%d", purged_relay)
            except Exception as exc:
                deps._LOGGER.warning("Relay event log compaction failed: reason=%s", type(exc).__name__)

        pipeline = deps.SupportPipeline(
            support_store,
            **deps._build_support_pipeline_kwargs(
                triage_fn=responder.triage,
                on_purge=_compact_relay_log,
            ),
        )
        pipeline.commit_handler = lambda outcome, plan: responder.apply_committed_plan(
            outcome, plan, deliver_reply_fn=pipeline.deliver_reply
        )
        application.state.support_responder = responder
        application.state.support_pipeline = pipeline
        articles_dir = deps._resolve_articles_dir(db_path)
        application.state.article_store = deps.ArticleArchiveStore(
            articles_dir,
            policy_catalog_getter=responder.get_policy_catalog,
        )
        application.state.rag_promotion_manager = deps.RagPromotionManager(
            corpus_dir=corpus_dir,
            dynamic_corpus_dir=dynamic_corpus_dir,
            runtime_index_dir=runtime_index_dir,
            staged_dir=articles_dir,
            reload_index_fn=responder.reload_knowledge_index,
            db_path=db_path,
        )
        if deps._SUPPORT_TIER2_ENABLED:
            application.state.rag_promotion_manager.resume_pending_index_rebuild()
        application.state.eval_dir = eval_dir
        service_monitor = deps.ServiceMonitor(
            support_store,
            pipeline=pipeline,
            responder=responder,
            model_registry=model_registry,
            index_dir=index_dir,
            relay_log_path=deps._LOG_PATH,
            wechat_token_getter=(
                (lambda force_refresh=False: deps._DIRECT_CLIENT._get_access_token(force_refresh=force_refresh))
                if (deps._APP_ID and deps._APP_SECRET)
                else None
            ),
            interval_seconds=deps._SUPPORT_MONITOR_INTERVAL_SECONDS,
            retention_days=deps._SUPPORT_MONITOR_RETENTION_DAYS,
            enabled=deps._SUPPORT_MONITOR_ENABLED,
        )
        application.state.service_monitor = service_monitor
        await asyncio.to_thread(relay_store.recover_pending, pipeline)
        await pipeline.start(wait_for_recovery=False)
        await service_monitor.start()
        effective_allowlist_count = len(
            support_store.active_static_readers(pipeline.auto_reply_allowlist) | support_store.allowlist_reader_ids()
        )
        deps.log_info(
            "system",
            "system.ready",
            f"中继与客服后端服务就绪（presets={len(preset_catalog.presets)}，decision={responder.has_decision_router}，tier2={knowledge_responder is not None}）",
            flow_stage="系统启动 → 服务就绪",
            detail={
                "merge_enabled": deps._SUPPORT_MERGE_ENABLED,
                "max_preempts": deps._SUPPORT_IMMEDIATE_MAX_PREEMPTS,
                "presets": len(preset_catalog.presets),
                "decision_ready": responder.has_decision_router,
                "tier2_ready": knowledge_responder is not None,
                "has_direct_creds": bool(deps._APP_ID and deps._APP_SECRET),
                "auto_reply": deps._SUPPORT_AUTO_REPLY_ENABLED,
                "allowlist_count": effective_allowlist_count,
                "gray_enroll": bool(pipeline.gray_enroll_keyword),
                "monitor_enabled": deps._SUPPORT_MONITOR_ENABLED,
                "monitor_interval_s": deps._SUPPORT_MONITOR_INTERVAL_SECONDS,
                "cloud_header_checks": bool(deps._CLOUD_EXPECTED_SOURCE or deps._CLOUD_EXPECTED_ENV or deps._CLOUD_EXPECTED_APPID),
                "log_retention_days": deps._SUPPORT_LOG_RETENTION_DAYS,
                "log_debug_retention_days": deps._SUPPORT_LOG_DEBUG_RETENTION_DAYS,
                "log_max_rows": deps._SUPPORT_LOG_MAX_ROWS,
            },
            store=support_store,
            also_stdlib=False,
        )
        deps._LOGGER.info(
            "Relay receiver ready: log_path=%s db_path=%s articles_dir=%s merge_enabled=%s max_preempts=%s presets=%d decision_ready=%s tier2_ready=%s has_direct_creds=%s auto_reply=%s allowlist_count=%d gray_enroll=%s monitor_enabled=%s monitor_interval=%.0fs cloud_header_checks=%s direct_echo=%s cloud_echo=%s",
            deps._LOG_PATH,
            db_path,
            articles_dir,
            str(deps._SUPPORT_MERGE_ENABLED).lower(),
            deps._SUPPORT_IMMEDIATE_MAX_PREEMPTS,
            len(preset_catalog.presets),
            str(responder.has_decision_router).lower(),
            str(knowledge_responder is not None).lower(),
            str(bool(deps._APP_ID and deps._APP_SECRET)).lower(),
            str(deps._SUPPORT_AUTO_REPLY_ENABLED).lower(),
            effective_allowlist_count,
            str(bool(pipeline.gray_enroll_keyword)).lower(),
            str(deps._SUPPORT_MONITOR_ENABLED).lower(),
            deps._SUPPORT_MONITOR_INTERVAL_SECONDS,
            str(bool(deps._CLOUD_EXPECTED_SOURCE or deps._CLOUD_EXPECTED_ENV or deps._CLOUD_EXPECTED_APPID)).lower(),
            str(bool(deps._DIRECT_ECHO_TEXT)).lower(),
            str(bool(deps._CLOUD_ECHO_TEXT)).lower(),
            extra={"_runtime_log_recorded": True},
        )
        yield
    finally:
        async with AsyncExitStack() as cleanup:
            cleanup.callback(deps._clear_application_state, application)
            if support_store is not None:
                cleanup.callback(support_store.close)
                cleanup.callback(deps.detach_log_store, support_store)
                cleanup.callback(deps.uninstall_stdlib_log_handler)
            if pipeline is not None:
                cleanup.push_async_callback(pipeline.stop)
            if service_monitor is not None:
                cleanup.push_async_callback(service_monitor.stop)
            if support_store is not None:
                deps.log_info(
                    "system",
                    "system.shutdown",
                    "中继与客服后端服务正在停止",
                    flow_stage="系统关闭 → 优雅停机",
                    store=support_store,
                    also_stdlib=False,
                )
