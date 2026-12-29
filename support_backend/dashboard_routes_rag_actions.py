"""Register dashboard routes for rag actions in declaration order."""

from __future__ import annotations

from .articles import ArticleArchiveError
from fastapi import Request
from fastapi.responses import Response
from .rag_pipeline import (
    VALID_CORPUS_MOVE_TARGETS,
    VALID_PROMOTE_TARGETS,
)
from .dashboard_rag import (
    VALID_EXPORT_SCOPES,
    VALID_RAG_TABS,
    build_assets_export_zip,
    delete_staged_markdown_file,
    delete_staged_markdown_files,
)
from .dashboard_csp import _SECURITY_HEADERS
from .dashboard_page_support import _UTC8
from .dashboard_request_utils import (
    _active_policy_catalog,
    _active_preset_catalog,
    _active_prompt_catalog,
    _csrf_valid,
    _extra_asset_paths_from_request,
    _filter_supported_kwargs,
    _prompt_policy_dirs_from_request,
    _rag_paths_from_request,
    _rag_promotion_manager_from_request,
    _read_form_multidict,
    _redirect_rag,
    _resolve_preset_llm_fn,
)
from .dashboard_security import (
    _plain_error,
    _store_from_request,
)
import asyncio
from datetime import datetime
from .runtime_logs import log_info

def register_routes(router, dependencies):
    from . import dashboard as compat_dashboard

    _auth = dependencies['_auth']
    preset_generator_llm_fn = dependencies['preset_generator_llm_fn']
    router = dependencies['router']
    settings = dependencies['settings']

    @router.get("/dashboard/admin/rag/export")
    async def admin_rag_export_assets(request: Request) -> Response:
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "administrator access required")
        if (request.headers.get("sec-fetch-site") or "").strip().lower() == "cross-site":
            return _plain_error(403, "same-origin request required")
        scope = (request.query_params.get("scope") or "all").strip().lower() or "all"
        if scope not in VALID_EXPORT_SCOPES:
            return _plain_error(400, "invalid export scope")
        store = _store_from_request(request)
        corpus_dir, dynamic_corpus_dir, dynamic_presets_dir, _, _, _ = _rag_paths_from_request(
            request, store
        )
        templates_dir, filters_dir, _ = _extra_asset_paths_from_request(request, store)
        prompts_dir, policies_dir = _prompt_policy_dirs_from_request(request, store)
        zip_bytes, counts = await asyncio.to_thread(
            build_assets_export_zip,
            scope=scope,
            corpus_dir=corpus_dir,
            dynamic_corpus_dir=dynamic_corpus_dir,
            dynamic_presets_dir=dynamic_presets_dir,
            templates_dir=templates_dir,
            filters_dir=filters_dir,
            prompts_dir=prompts_dir,
            policies_dir=policies_dir,
        )
        stamp = datetime.now(_UTC8).strftime("%Y%m%d-%H%M%S")
        filename = f"wechat-support-assets-{stamp}.zip"
        log_info(
            "rag",
            "assets.exported",
            f"管理员导出 Markdown 知识与规则资产包（scope={scope}，文件数 {sum(counts.values())}）",
            flow_stage="知识与规则 → 导出资产包",
            detail={"operator": principal.username, "scope": scope, "counts": counts},
            store=store,
        )
        headers = {
            **_SECURITY_HEADERS,
            "Content-Disposition": f'attachment; filename="{filename}"',
        }
        return Response(content=zip_bytes, media_type="application/zip", headers=headers)

    @router.post("/dashboard/admin/rag/staged/delete")
    async def admin_rag_delete_staged(request: Request) -> Response:
        _, error = await _auth(request, require_admin=True)
        if error is not None:
            return error
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await compat_dashboard._read_form(request, max_bytes=4096)
        if form is None:
            return _plain_error(400, "invalid form")
        filename = form.get("filename", "").strip()
        tab = form.get("tab", "staged").strip().lower()
        safe_tab = tab if tab in VALID_RAG_TABS else "staged"
        store = _store_from_request(request)
        _, _, _, _, _, staged_dir = _rag_paths_from_request(request, store)
        try:
            deleted = await asyncio.to_thread(delete_staged_markdown_file, staged_dir, filename)
        except ArticleArchiveError:
            return _redirect_rag("manifest-corrupt", tab=safe_tab)
        return _redirect_rag("deleted" if deleted else "not-found", tab=safe_tab)

    @router.post("/dashboard/admin/rag/staged/delete-batch")
    async def admin_rag_delete_staged_batch(request: Request) -> Response:
        _, error = await _auth(request, require_admin=True)
        if error is not None:
            return error
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await _read_form_multidict(request, max_bytes=131072, max_fields=256)
        if form is None:
            return _plain_error(400, "invalid form")
        filenames = [name.strip() for name in (form.get("filename") or []) if name.strip()]
        tab = (form.get("tab") or ["staged"])[0].strip().lower()
        safe_tab = tab if tab in VALID_RAG_TABS else "staged"
        if not filenames:
            return _redirect_rag("batch-empty", tab=safe_tab)
        store = _store_from_request(request)
        _, _, _, _, _, staged_dir = _rag_paths_from_request(request, store)
        try:
            deleted_count = await asyncio.to_thread(delete_staged_markdown_files, staged_dir, filenames)
        except ArticleArchiveError:
            return _redirect_rag("manifest-corrupt", tab=safe_tab)
        if deleted_count <= 0:
            return _redirect_rag("batch-empty", tab=safe_tab)
        return _redirect_rag("batch-deleted", tab=safe_tab, deleted=deleted_count)

    @router.post("/dashboard/admin/rag/staged/promote")
    async def admin_rag_promote_staged(request: Request) -> Response:
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "administrator access required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await compat_dashboard._read_form(request, max_bytes=4096)
        if form is None:
            return _plain_error(400, "invalid form")
        filename = form.get("filename", "").strip()
        target = form.get("target", "").strip().lower()
        tab = form.get("tab", "staged").strip().lower()
        safe_tab = tab if tab in VALID_RAG_TABS else "staged"
        if not filename or target not in VALID_PROMOTE_TARGETS:
            return _redirect_rag("promote-empty", tab=safe_tab)
        store = _store_from_request(request)
        manager = _rag_promotion_manager_from_request(request, store)
        catalog = _active_preset_catalog(request)
        promote_extra = _filter_supported_kwargs(
            manager.promote_staged_files,
            {
                "prompt_catalog": _active_prompt_catalog(request, store),
                "policy_catalog": _active_policy_catalog(request, store),
            },
        )
        try:
            outcome = await asyncio.to_thread(
                manager.promote_staged_files,
                (filename,),
                target=target,
                actor=principal.username,
                store=store,
                preset_catalog=catalog,
                preset_llm_fn=_resolve_preset_llm_fn(request, preset_generator_llm_fn),
                **promote_extra,
            )
        except ArticleArchiveError:
            return _redirect_rag("manifest-corrupt", tab=safe_tab)
        if not outcome.ok:
            if any("manifest.json" in str(err) for err in outcome.errors):
                return _redirect_rag("manifest-corrupt", tab=safe_tab)
            return _redirect_rag("promote-empty", tab=safe_tab)
        dest_tab = "tier2" if target == "tier2" else ("background" if target == "background" else safe_tab)
        return _redirect_rag(f"promoted-{target}", tab=dest_tab, promoted=outcome.promoted_count)

    @router.post("/dashboard/admin/rag/staged/promote-batch")
    async def admin_rag_promote_staged_batch(request: Request) -> Response:
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "administrator access required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await _read_form_multidict(request, max_bytes=131072, max_fields=256)
        if form is None:
            return _plain_error(400, "invalid form")
        filenames = [name.strip() for name in (form.get("filename") or []) if name.strip()]
        target = (form.get("target") or [""])[0].strip().lower()
        tab = (form.get("tab") or ["staged"])[0].strip().lower()
        safe_tab = tab if tab in VALID_RAG_TABS else "staged"
        if not filenames or target not in VALID_PROMOTE_TARGETS:
            return _redirect_rag("promote-empty", tab=safe_tab)
        store = _store_from_request(request)
        manager = _rag_promotion_manager_from_request(request, store)
        catalog = _active_preset_catalog(request)
        promote_extra = _filter_supported_kwargs(
            manager.promote_staged_files,
            {
                "prompt_catalog": _active_prompt_catalog(request, store),
                "policy_catalog": _active_policy_catalog(request, store),
            },
        )
        try:
            outcome = await asyncio.to_thread(
                manager.promote_staged_files,
                filenames,
                target=target,
                actor=principal.username,
                store=store,
                preset_catalog=catalog,
                preset_llm_fn=_resolve_preset_llm_fn(request, preset_generator_llm_fn),
                **promote_extra,
            )
        except ArticleArchiveError:
            return _redirect_rag("manifest-corrupt", tab=safe_tab)
        if not outcome.ok:
            if any("manifest.json" in str(err) for err in outcome.errors):
                return _redirect_rag("manifest-corrupt", tab=safe_tab)
            return _redirect_rag("promote-empty", tab=safe_tab)
        dest_tab = "tier2" if target == "tier2" else ("background" if target == "background" else safe_tab)
        return _redirect_rag(f"promoted-{target}", tab=dest_tab, promoted=outcome.promoted_count)

    @router.post("/dashboard/admin/rag/dynamic/delete")
    async def admin_rag_delete_dynamic(request: Request) -> Response:
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "administrator access required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await compat_dashboard._read_form(request, max_bytes=4096)
        if form is None:
            return _plain_error(400, "invalid form")
        filename = form.get("filename", "").strip()
        tab = form.get("tab", "all").strip().lower()
        safe_tab = tab if tab in VALID_RAG_TABS else "all"
        store = _store_from_request(request)
        manager = _rag_promotion_manager_from_request(request, store)
        deleted, _ = await asyncio.to_thread(
            manager.delete_dynamic_corpus_file,
            filename,
            actor=principal.username,
        )
        return _redirect_rag("dynamic-deleted" if deleted else "not-found", tab=safe_tab)

    @router.post("/dashboard/admin/rag/dynamic/delete-batch")
    async def admin_rag_delete_dynamic_batch(request: Request) -> Response:
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "administrator access required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await _read_form_multidict(request, max_bytes=131072, max_fields=256)
        if form is None:
            return _plain_error(400, "invalid form")
        filenames = [name.strip() for name in (form.get("filename") or []) if name.strip()]
        tab = (form.get("tab") or ["all"])[0].strip().lower()
        safe_tab = tab if tab in VALID_RAG_TABS else "all"
        if not filenames:
            return _redirect_rag("dynamic-batch-empty", tab=safe_tab)
        store = _store_from_request(request)
        manager = _rag_promotion_manager_from_request(request, store)
        deleted_count, _ = await asyncio.to_thread(
            manager.delete_dynamic_corpus_files,
            filenames,
            actor=principal.username,
        )
        if deleted_count <= 0:
            return _redirect_rag("dynamic-batch-empty", tab=safe_tab)
        return _redirect_rag("dynamic-batch-deleted", tab=safe_tab, deleted=deleted_count)

    @router.post("/dashboard/admin/rag/corpus/move")
    async def admin_rag_move_corpus(request: Request) -> Response:
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "administrator access required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await compat_dashboard._read_form(request, max_bytes=4096)
        if form is None:
            return _plain_error(400, "invalid form")
        filename = form.get("filename", "").strip()
        target = form.get("target", "").strip().lower()
        tab = form.get("tab", "all").strip().lower()
        safe_tab = tab if tab in VALID_RAG_TABS else "all"
        if not filename or target not in VALID_CORPUS_MOVE_TARGETS:
            return _redirect_rag("corpus-move-empty", tab=safe_tab)
        store = _store_from_request(request)
        manager = _rag_promotion_manager_from_request(request, store)
        outcome = await asyncio.to_thread(
            manager.move_corpus_file,
            filename,
            target=target,
            actor=principal.username,
            store=store,
        )
        if not outcome.ok:
            if outcome.conflict_count > 0:
                return _redirect_rag("corpus-move-conflict", tab=safe_tab)
            if outcome.invalid_count > 0:
                return _redirect_rag("corpus-move-invalid", tab=safe_tab)
            return _redirect_rag("not-found", tab=safe_tab)
        dest_tab = safe_tab if safe_tab == "all" else ("tier2" if target == "tier2" else "background")
        return _redirect_rag(f"corpus-moved-{target}", tab=dest_tab, moved=outcome.moved_count)

    @router.post("/dashboard/admin/rag/corpus/move-batch")
    async def admin_rag_move_corpus_batch(request: Request) -> Response:
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "administrator access required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await _read_form_multidict(request, max_bytes=131072, max_fields=256)
        if form is None:
            return _plain_error(400, "invalid form")
        filenames = [name.strip() for name in (form.get("filename") or []) if name.strip()]
        target = (form.get("target") or [""])[0].strip().lower()
        tab = (form.get("tab") or ["all"])[0].strip().lower()
        safe_tab = tab if tab in VALID_RAG_TABS else "all"
        if not filenames or target not in VALID_CORPUS_MOVE_TARGETS:
            return _redirect_rag("corpus-move-empty", tab=safe_tab)
        store = _store_from_request(request)
        manager = _rag_promotion_manager_from_request(request, store)
        outcome = await asyncio.to_thread(
            manager.move_corpus_files,
            filenames,
            target=target,
            actor=principal.username,
            store=store,
        )
        if not outcome.ok:
            if outcome.conflict_count > 0:
                return _redirect_rag("corpus-move-conflict", tab=safe_tab)
            if outcome.invalid_count > 0:
                return _redirect_rag("corpus-move-invalid", tab=safe_tab)
            return _redirect_rag("corpus-move-empty", tab=safe_tab)
        dest_tab = safe_tab if safe_tab == "all" else ("tier2" if target == "tier2" else "background")
        return _redirect_rag(
            f"corpus-moved-{target}",
            tab=dest_tab,
            moved=outcome.moved_count,
            skipped=(outcome.skipped_count if outcome.skipped_count > 0 else None),
        )

    @router.post("/dashboard/admin/rag/index/rebuild")
    async def admin_rag_rebuild_index(request: Request) -> Response:
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "administrator access required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await compat_dashboard._read_form(request, max_bytes=4096)
        tab = (form.get("tab", "tier2") if form is not None else "tier2").strip().lower()
        safe_tab = tab if tab in VALID_RAG_TABS else "tier2"
        store = _store_from_request(request)
        manager = _rag_promotion_manager_from_request(request, store)
        manager.trigger_index_rebuild(reason=f"manual:{principal.username}")
        return _redirect_rag("rebuild-started", tab=safe_tab)
