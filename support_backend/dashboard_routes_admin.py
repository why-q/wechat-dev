"""Register dashboard routes for admin in declaration order."""

from __future__ import annotations

from .dashboard_page_support import (
    CLEAR_HISTORY_CONFIRM_PHRASE,
    VALID_FEEDBACK_EXPORT_FORMATS,
    _UTC8,
    _current_path_from_request,
    _theme_from_request,
)
from .db import (
    DEFAULT_FEEDBACK_EXPORT_LIMIT,
    HistoryClearCleanupPending,
)
from .eval_workspace import (
    EvalWorkspace,
    eval_case_bank_lock,
)
from .auth import PERM_VIEW_WORKBENCH
from pathlib import Path
from fastapi import Request
from fastapi.responses import Response
from .dashboard_csp import (
    _ADMIN_SECURITY_HEADERS,
    _SECURITY_HEADERS,
)
from .dashboard_admin_views import (
    _admin_dashboard,
    _format_feedback_export,
)
from .dashboard_request_utils import (
    _csrf_valid,
    _eval_dir_from_request,
    _extra_asset_paths_from_request,
    _learned_target_options,
    _prompt_policy_dirs_from_request,
    _rag_paths_from_request,
    _rag_promotion_manager_from_request,
    _redirect_admin,
    _site_branding_from_request,
)
from .rag_pipeline import _lock_corpus_writes
from .dashboard_security import (
    _plain_error,
    _responder_from_request,
    _store_from_request,
)
from .dashboard_uploads import _read_multipart_uploads
from .dashboard_shell import _response
from .asset_restore import (
    acknowledge_corpus_index_rebuild,
    finish_asset_restore,
    mark_asset_restore_rollback,
    request_corpus_index_rebuild,
)
import asyncio
import tempfile
from . import dashboard_backup
from datetime import datetime
from .runtime_logs import (
    log_info,
    log_warning,
)
from contextlib import nullcontext
from urllib.parse import quote
from .assets_migration import resolve_runtime_root

def register_routes(router, dependencies):
    from . import dashboard as compat_dashboard

    _auth = dependencies['_auth']
    filters_lock = dependencies['filters_lock']
    policies_lock = dependencies['policies_lock']
    preset_publish_lock = dependencies['preset_publish_lock']
    prompts_lock = dependencies['prompts_lock']
    router = dependencies['router']
    settings = dependencies['settings']
    templates_lock = dependencies['templates_lock']

    @router.get("/dashboard/admin")
    async def admin_dashboard(request: Request) -> Response:
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "administrator access required")
        pipeline = getattr(request.app.state, "support_pipeline", None)
        store = _store_from_request(request)
        if pipeline is None or store is None:
            return _plain_error(503, "dashboard data unavailable")
        return _response(
            await asyncio.to_thread(
                _admin_dashboard,
                pipeline,
                store,
                principal=principal,
                result=request.query_params.get("result", ""),
                query_params=request.query_params,
                theme=_theme_from_request(request),
                current_path=_current_path_from_request(request, default="/dashboard/admin"),
                site_branding=_site_branding_from_request(request, store),
                learned_targets=_learned_target_options(request, store),
            ),
            headers=_ADMIN_SECURITY_HEADERS,
        )

    @router.post("/dashboard/admin/history/backup")
    async def admin_history_backup(request: Request) -> Response:
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "administrator access required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")
        form = await compat_dashboard._read_form(request, max_bytes=4096)
        include_media = bool(
            form and form.get("include_media", "").strip().lower() in {"1", "true", "on", "yes"}
        )
        include_assets = bool(
            form and form.get("include_assets", "").strip().lower() in {"1", "true", "on", "yes"}
        )
        asset_dirs: dict[str, Path | None] | None = None
        asset_stats: dict[str, int] = {}
        if include_assets:
            corpus_dir, dynamic_corpus_dir, dynamic_presets_dir, _, _, _ = _rag_paths_from_request(
                request, store
            )
            templates_dir, filters_dir, _ = _extra_asset_paths_from_request(request, store)
            prompts_dir, policies_dir = _prompt_policy_dirs_from_request(request, store)
            eval_dir = _eval_dir_from_request(request, store)
            workspace = getattr(request.app.state, "eval_workspace", None)
            asset_dirs = {
                "static_corpus": corpus_dir,
                "corpus": dynamic_corpus_dir,
                "static_presets": corpus_dir,
                "presets": dynamic_presets_dir,
                "templates": templates_dir,
                "filters": filters_dir,
                "prompts": prompts_dir,
                "policies": policies_dir,
                "eval": eval_dir,
                "static_eval": workspace.static_cases_path if isinstance(workspace, EvalWorkspace) else None,
                "runtime_root": resolve_runtime_root(
                    dynamic_corpus_dir=dynamic_corpus_dir,
                    dynamic_presets_dir=dynamic_presets_dir,
                    templates_dir=templates_dir,
                    filters_dir=filters_dir,
                    eval_dir=eval_dir,
                    db_path=store.db_path,
                ),
            }
        relay_store = getattr(request.app.state, "relay_store", None)
        now_epoch = store.now()
        try:
            async with preset_publish_lock, templates_lock, filters_lock, prompts_lock, policies_lock:
                zip_bytes, counts, includes_relay, media_count, media_omitted_count = await asyncio.to_thread(
                    dashboard_backup.build_history_backup_zip,
                    store,
                    relay_store=relay_store,
                    operator=principal.username,
                    now_epoch=now_epoch,
                    include_media=include_media,
                    include_assets=include_assets,
                    asset_dirs=asset_dirs,
                    asset_stats=asset_stats,
                )
        except dashboard_backup.InvalidBackupAsset as exc:
            return _plain_error(409, f"无法恢复「{exc.relative_path}」。请检查文件内容和标识冲突，修正后再备份。")
        except ValueError as exc:
            if str(exc) == "unsafe_backup_asset":
                return _plain_error(409, "资产中有隐藏文件、符号链接或不支持的文件名。请先整理资产或离线完整备份。")
            if str(exc) != "backup_too_large":
                raise
            return _plain_error(413, "数据超过在线恢复上限，请另行完整备份后再清空历史。")
        total_rows = sum(counts.values())
        asset_count = int(asset_stats.get("asset_file_count", 0))
        stamp = datetime.fromtimestamp(float(now_epoch), tz=_UTC8).strftime("%Y%m%d-%H%M%S")
        filename = f"wechat-support-backup-{stamp}.zip"
        extra_parts: list[str] = []
        if media_count > 0:
            extra_parts.append(f"图片 {media_count} 张")
        if media_omitted_count > 0:
            extra_parts.append(f"略过图片 {media_omitted_count} 张")
        if asset_count > 0:
            extra_parts.append(f"资产 {asset_count} 个")
        extra_summary = f"，{'，'.join(extra_parts)}" if extra_parts else ""
        log_info(
            "dashboard",
            "history.backed_up",
            f"管理员一键备份历史数据（业务表 {total_rows} 行{extra_summary}，ZIP {len(zip_bytes)} 字节）",
            flow_stage="服务总览 → 一键备份数据",
            detail={
                "history_total_rows": total_rows,
                "table_counts": counts,
                "includes_relay_log": includes_relay,
                "includes_media": bool(include_media and media_count > 0),
                "media_file_count": media_count,
                "media_truncated": media_omitted_count > 0,
                "media_omitted_count": media_omitted_count,
                "includes_assets": asset_stats.get("includes_assets", False),
                "asset_file_count": asset_count,
                "asset_omitted_count": 0,
                "zip_bytes": len(zip_bytes),
                "operator": principal.username,
            },
            store=store,
        )
        headers = {
            **_SECURITY_HEADERS,
            "Content-Disposition": f'attachment; filename="{filename}"',
            "X-Backup-Rows": str(total_rows),
            "X-Backup-Media-Truncated": str(media_omitted_count),
            "X-Backup-Assets": str(asset_count),
        }
        return Response(content=zip_bytes, media_type="application/zip", headers=headers)

    @router.post("/dashboard/admin/history/restore")
    async def admin_history_restore(request: Request) -> Response:
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "administrator access required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        fields, uploads, status = await _read_multipart_uploads(
            request, max_bytes=dashboard_backup.MAX_BACKUP_UPLOAD_BYTES
        )
        if status == 413:
            return _redirect_admin("history-restore-too-large")
        if status != 200:
            return _plain_error(400, "invalid multipart form")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")
        if fields.get("confirm", "").strip() != "yes" or not uploads or not uploads[0][1]:
            return _redirect_admin("history-restore-invalid")

        filename, payload = uploads[0]
        include_config = fields.get("include_config", "").strip().lower() in {"1", "true", "on", "yes"}
        restore_assets = fields.get("restore_assets", "").strip().lower() in {"1", "true", "on", "yes"}
        pipeline = getattr(request.app.state, "support_pipeline", None)
        relay_store = getattr(request.app.state, "relay_store", None)
        try:
            extracted_assets: dict[str, bytes] = {}
            empty_categories: set[str] = set()
            with tempfile.TemporaryDirectory(prefix="wechat-support-restore-") as tmpdir:
                tmp_root = Path(tmpdir)
                sqlite_path, relay_bytes, media_files = await asyncio.to_thread(
                    dashboard_backup.extract_backup_upload,
                    filename,
                    payload,
                    tmp_root,
                    extracted_assets=extracted_assets if restore_assets else None,
                    empty_categories=empty_categories,
                )
                validated_assets: tuple[dict[str, dict[str, str]], str | None] | None = None
                reload_config = getattr(pipeline, "_reload_restored_configuration", None)
                media_store = store.media_store
                media_stats: dict[str, int] = {}
                target_dirs: dict[str, Path | None] = {}
                if restore_assets and (extracted_assets or empty_categories):
                    _, corpus_dir, presets_dir, _, _, _ = _rag_paths_from_request(request, store)
                    templates_dir, filters_dir, _ = _extra_asset_paths_from_request(request, store)
                    prompts_dir, policies_dir = _prompt_policy_dirs_from_request(request, store)
                    target_dirs = {
                        "corpus": corpus_dir,
                        "presets": presets_dir,
                        "templates": templates_dir,
                        "filters": filters_dir,
                        "prompts": prompts_dir,
                        "policies": policies_dir,
                        "eval": _eval_dir_from_request(request, store),
                    }

                def _reload_responder_cats(
                    responder_obj: Any, cats: set[str], *, ignore_errors: bool = False
                ) -> None:
                    if responder_obj is None:
                        return
                    reload_map = (
                        ("presets", "reload_presets"),
                        ("templates", "reload_templates"),
                        ("filters", "reload_filter_rules"),
                        ("prompts", "reload_prompts"),
                        ("policies", "reload_policies"),
                    )
                    for cat, method_name in reload_map:
                        if cat in cats and hasattr(responder_obj, method_name):
                            try:
                                getattr(responder_obj, method_name)()
                            except Exception:
                                if not ignore_errors:
                                    raise

                def _restore_history() -> tuple[dict[str, int], int, int]:
                    eval_dir = target_dirs.get("eval")
                    eval_guard = eval_case_bank_lock(eval_dir) if eval_dir is not None else nullcontext()
                    corpus_dir = target_dirs.get("corpus")
                    corpus_guard = _lock_corpus_writes(corpus_dir) if corpus_dir is not None else nullcontext()
                    with dashboard_backup.relay_history_guard(relay_store), eval_guard, corpus_guard:
                        prev_sqlite_path = tmp_root / "pre-restore.sqlite"
                        sqlite_budget = dashboard_backup.MAX_BACKUP_SQLITE_BYTES
                        store.export_sqlite_backup(prev_sqlite_path, max_bytes=sqlite_budget)
                        if prev_sqlite_path.stat().st_size > sqlite_budget:
                            raise ValueError("backup_too_large")

                        restore_log = relay_bytes is not None and callable(getattr(relay_store, "restore_bytes", None))
                        restore_epoch = store.maintenance_epoch + 1
                        stage_restore = getattr(relay_store, "stage_history_restore", None)
                        publish_restore = getattr(relay_store, "publish_history_restore", None)
                        mark_rollback = getattr(relay_store, "mark_history_restore_rollback", None)
                        resolve_restore = getattr(relay_store, "restore_history_restore", None)
                        finish_restore = getattr(relay_store, "finish_history_restore", None)
                        restore_journal = all(callable(method) for method in (
                            stage_restore, mark_rollback, resolve_restore, finish_restore,
                        ))
                        if restore_log and (not restore_journal or not callable(publish_restore)):
                            raise RuntimeError("relay_history_restore_not_recoverable")

                        asset_stage = None
                        asset_write_started = assets_committed = assets_undone = False
                        rebuild_request_recorded = False
                        if validated_assets is not None:
                            by_category, seed_state_text = validated_assets
                            asset_stage, seed_targets = compat_dashboard.stage_asset_restore(
                                store.db_path, restore_epoch, by_category, seed_state_text, target_dirs,
                                max_bytes=dashboard_backup._MAX_BACKUP_ASSETS_TOTAL_BYTES,
                                max_files=dashboard_backup._MAX_BACKUP_ASSET_FILES,
                            )
                        try:
                            if restore_journal:
                                stage_restore(
                                    restore_epoch, relay_bytes if restore_log else None,
                                    max_bytes=dashboard_backup.MAX_BACKUP_RELAY_BYTES,
                                )
                            try:
                                restored = store.restore_from_sqlite(
                                    sqlite_path, include_config=include_config, media_files=media_files,
                                    sync_media=True, media_stats=media_stats, defer_media_cleanup=True,
                                )
                                if include_config and callable(reload_config):
                                    reload_config()
                                restored_log = int(publish_restore(restore_epoch) or 0) if restore_log else 0
                                assets_restored = 0
                                if asset_stage is not None:
                                    responder = _responder_from_request(request)
                                    asset_write_started = True
                                    assets_restored, restored_cats, has_tier2 = compat_dashboard._write_validated_backup_assets(
                                        by_category, seed_targets, target_dirs=target_dirs,
                                        runtime_root=store.db_path.parent,
                                    )
                                    assets_restored += int(seed_state_text is not None)
                                    _reload_responder_cats(responder, restored_cats)
                                    if has_tier2:
                                        request_corpus_index_rebuild(store.db_path, restore_epoch)
                                        rebuild_request_recorded = True
                                if restore_journal:
                                    finish_restore(restore_epoch)
                                store.cleanup_restored_media(retry_staged=False)
                                assets_committed = True
                            except Exception:
                                committed_epoch = store.maintenance_epoch
                                if committed_epoch < restore_epoch:
                                    acknowledge_corpus_index_rebuild(store.db_path, restore_epoch)
                                    if restore_journal:
                                        resolve_restore(committed_epoch)
                                    raise
                                if asset_write_started:
                                    asset_stage = mark_asset_restore_rollback(asset_stage)
                                try:
                                    if asset_write_started:
                                        compat_dashboard._restore_backup_asset_targets(asset_stage, target_dirs)
                                        _reload_responder_cats(responder, set(by_category), ignore_errors=True)
                                    assets_undone = True
                                finally:
                                    try:
                                        rollback_epoch = restore_epoch + (committed_epoch >= restore_epoch)
                                        if restore_journal:
                                            mark_rollback(restore_epoch, rollback_epoch)
                                    finally:
                                        try:
                                            store.restore_from_sqlite(
                                                prev_sqlite_path,
                                                include_config=include_config,
                                                preserve_pending_work=True,
                                                defer_media_cleanup=True,
                                            )
                                            store.cleanup_restored_media(retry_staged=True)
                                            if asset_write_started and "corpus" in by_category:
                                                rebuild_request_recorded = False
                                                request_corpus_index_rebuild(store.db_path, rollback_epoch)
                                                rebuild_request_recorded = True
                                        finally:
                                            if restore_journal:
                                                resolve_restore(store.maintenance_epoch)
                                            if include_config and callable(reload_config):
                                                reload_config()
                                if rebuild_request_recorded:
                                    _rag_promotion_manager_from_request(request, store).trigger_index_rebuild(
                                        reason=f"history_restore_rollback:{principal.username}"
                                    )
                                raise
                        finally:
                            if asset_stage is not None and (
                                assets_committed or store.maintenance_epoch < restore_epoch
                                or (assets_undone and store.maintenance_epoch > restore_epoch)
                            ) and (
                                not asset_write_started or "corpus" not in by_category or rebuild_request_recorded
                            ):
                                finish_asset_restore(asset_stage)
                    # The request may be cancelled even when this worker commits successfully.
                    if rebuild_request_recorded:
                        _rag_promotion_manager_from_request(request, store).trigger_index_rebuild(
                            reason=f"history_restore:{principal.username}"
                        )
                    return restored, restored_log, assets_restored

                run_maintenance = getattr(pipeline, "_run_history_maintenance", asyncio.to_thread)
                if target_dirs:
                    async with preset_publish_lock, templates_lock, filters_lock, prompts_lock, policies_lock:
                        validated_assets = await asyncio.to_thread(
                            dashboard_backup.validate_backup_assets, extracted_assets,
                            target_dirs=target_dirs, empty_categories=empty_categories,
                        )
                        restored_counts, relay_restored, assets_restored = await run_maintenance(_restore_history)
                else:
                    restored_counts, relay_restored, assets_restored = await run_maintenance(_restore_history)
                media_restored = int(media_stats.get("media_restored", 0))
                media_expired = int(media_stats.get("media_expired", 0))
                media_pending = int(media_stats.get("media_pending", 0))
            total_restored = sum(int(v) for v in restored_counts.values())
            restore_result = "history-restore-media-pending" if media_pending else "history-restored"
            media_summary = f"，本地图片已发布 {media_restored} 张" if media_restored > 0 else ""
            pending_summary = f"，另有 {media_pending} 张仍在暂存待重试" if media_pending else ""
            assets_summary = f"，Markdown 资产 {assets_restored} 个" if assets_restored > 0 else ""
            (log_warning if media_pending else log_info)(
                "dashboard",
                "history.restore_media_pending" if media_pending else "history.restored",
                f"管理员导入备份恢复历史数据（数据库 {total_restored} 行，中继日志 {relay_restored} 条{media_summary}{pending_summary}{assets_summary}）",
                flow_stage="服务总览 → 导入备份恢复",
                detail={
                    "restored_total": total_restored,
                    "restored_tables": restored_counts,
                    "relay_restored": relay_restored,
                    "media_restored": media_restored,
                    "media_expired": media_expired,
                    "media_pending": media_pending,
                    "assets_restored": assets_restored,
                    "restore_assets": restore_assets,
                    "include_config": include_config,
                    "operator": principal.username,
                },
                store=store,
            )
            return _redirect_admin(
                restore_result,
                restored=total_restored,
                relay=relay_restored,
                media=media_restored,
                media_pending=media_pending,
                assets=assets_restored,
            )
        except ValueError as exc:
            reason = str(exc)
            log_warning(
                "dashboard",
                "history.restore_rejected",
                f"管理员导入备份校验未通过：{reason}",
                flow_stage="服务总览 → 导入备份拒绝",
                detail={"reason": reason, "operator": principal.username},
                store=store,
            )
            if reason == "backup_too_large":
                return _redirect_admin("history-restore-too-large")
            return _redirect_admin("history-restore-corrupt")
        except Exception:
            log_warning(
                "dashboard",
                "history.restore_failed",
                "管理员导入备份恢复失败",
                flow_stage="服务总览 → 导入备份失败",
                detail={"operator": principal.username},
                store=store,
            )
            return _redirect_admin("history-restore-failed")

    @router.post("/dashboard/admin/history/clear")
    async def admin_history_clear(request: Request) -> Response:
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "administrator access required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await compat_dashboard._read_form(request, max_bytes=4096)
        if form is None:
            return _plain_error(400, "invalid form")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")
        pipeline = getattr(request.app.state, "support_pipeline", None)
        relay_store = getattr(request.app.state, "relay_store", None)
        cleanup_epoch_raw = form.get("cleanup_epoch", "").strip()
        run_maintenance = getattr(pipeline, "_run_history_maintenance", asyncio.to_thread)
        if cleanup_epoch_raw:
            try:
                if not cleanup_epoch_raw.isdecimal() or int(cleanup_epoch_raw) < 1:
                    raise ValueError
                cleanup_epoch = int(cleanup_epoch_raw)
            except ValueError:
                return _redirect_admin("history-clear-stale")
            # Cleanup owns only isolated files. Do not cancel current reader tasks.
            outcome = await asyncio.to_thread(store.retry_history_clear_cleanup, cleanup_epoch, relay_store)
            if outcome is None:
                return _redirect_admin("history-clear-stale")
            return _redirect_admin(
                "history-clear-cleanup-done" if outcome else "history-clear-cleanup-pending"
            )

        confirm = form.get("confirm", "").strip()
        confirm_phrase = form.get("confirm_phrase", "").strip()
        if confirm != "yes" or confirm_phrase != CLEAR_HISTORY_CONFIRM_PHRASE:
            return _redirect_admin("history-clear-invalid")
        try:
            pending_epoch = store.history_clear_cleanup_epoch()
            if pending_epoch is not None:
                return _redirect_admin("history-clear-cleanup-pending")

            run_clear = getattr(store, "clear_operational_history_with_relay", None)
            if relay_store is not None and not callable(run_clear):
                raise RuntimeError("relay_history_clear_not_recoverable")
            operation = (
                lambda: run_clear(relay_store)
                if callable(run_clear)
                else (store.clear_operational_history(), 0, None)
            )
            deleted_counts, relay_cleared, pending_epoch = await run_maintenance(operation)
            total_deleted = sum(int(v) for v in deleted_counts.values())
            log_info(
                "dashboard",
                "history.cleared",
                f"管理员清空全部历史记录（数据库 {total_deleted} 行，中继日志 {relay_cleared} 条）",
                flow_stage="服务总览 → 清空历史记录",
                detail={
                    "deleted_total": total_deleted,
                    "deleted_tables": deleted_counts,
                    "relay_cleared": relay_cleared,
                    "operator": principal.username,
                },
                store=store,
            )
            if pending_epoch is not None:
                log_warning(
                    "dashboard", "history.clear_cleanup_pending",
                    "业务历史已清空；部分旧文件仍隔离等待安全重试",
                    flow_stage="服务总览 → 清空历史清理重试",
                    detail={"epoch": pending_epoch, "operator": principal.username},
                    store=store,
                )
                return _redirect_admin("history-clear-cleanup-pending", deleted=total_deleted)
            return _redirect_admin("history-cleared", deleted=total_deleted, relay=relay_cleared)
        except HistoryClearCleanupPending:
            return _redirect_admin("history-clear-cleanup-pending")
        except Exception:
            log_warning(
                "dashboard",
                "history.clear_failed",
                "管理员清空历史记录失败",
                flow_stage="服务总览 → 清空历史失败",
                detail={"operator": principal.username},
                store=store,
            )
            return _redirect_admin("history-clear-failed")

    @router.get("/dashboard/feedback/export")
    async def export_feedback_document(request: Request) -> Response:
        principal, error = await _auth(request, any_permissions=(PERM_VIEW_WORKBENCH,))
        if error is not None or principal is None:
            return error or _plain_error(403, "permission denied")
        if (request.headers.get("sec-fetch-site") or "").strip().lower() == "cross-site":
            return _plain_error(403, "same-origin request required")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")
        fmt = (request.query_params.get("format") or "md").strip().lower() or "md"
        if fmt not in VALID_FEEDBACK_EXPORT_FORMATS:
            return _plain_error(400, "invalid export format")
        now_epoch = store.now()

        def _fetch_and_format() -> tuple[bytes, str, int, bool]:
            items, truncated = store.export_feedbacks(
                limit=DEFAULT_FEEDBACK_EXPORT_LIMIT,
                include_notes=principal.is_admin or principal.department == "circulation",
            )
            body, media = _format_feedback_export(
                items,
                fmt=fmt,
                now_epoch=now_epoch,
                operator=principal.username,
                truncated=truncated,
            )
            return body, media, len(items), truncated

        body_bytes, media_type, exported_count, truncated = await asyncio.to_thread(_fetch_and_format)
        stamp = datetime.fromtimestamp(float(now_epoch), tz=_UTC8).strftime("%Y%m%d-%H%M%S")
        ext = "csv" if fmt == "csv" else "md"
        filename = f"library-feedback-{stamp}.{ext}"
        disposition = f'attachment; filename="{filename}"'
        if ext == "csv" and truncated:
            fallback = f"library-feedback-{stamp}-truncated-latest-{exported_count}.csv"
            marked = quote(f"已截断-仅最新{exported_count}条-{filename}", safe="")
            disposition = f'attachment; filename="{fallback}"; filename*=UTF-8\'\'{marked}'
        log_info(
            "dashboard",
            "feedback.exported",
            f"导出读者意见反馈文档：{exported_count} 条（{ext.upper()}）",
            flow_stage="意见反馈 → 导出文档",
            detail={
                "format": ext,
                "count": exported_count,
                "truncated": truncated,
                "operator": principal.username,
            },
            store=store,
        )
        headers = {
            **_SECURITY_HEADERS,
            "Content-Disposition": disposition,
            "X-Export-Count": str(exported_count),
            "X-Export-Truncated": "true" if truncated else "false",
        }
        return Response(content=body_bytes, media_type=media_type, headers=headers)
