"""Register dashboard routes for rag templates in declaration order."""

from __future__ import annotations

from fastapi import APIRouter

from .learned_rules import EDITABLE_BUILTIN_TEMPLATE_IDS
from .dashboard_rag import (
    MarkdownEditConflictError,
    VALID_RAG_TABS,
    default_preset_starter_markdown,
    default_template_starter_markdown,
    markdown_edit_revision,
    read_preset_markdown_by_id,
    validate_preset_for_create_or_import,
    validate_preset_markdown,
)
from frontend.dashboard_rag_styles import RAG_DOCS_EXTRA_CSS
from frontend.dashboard_rag_editors import render_preset_markdown_editor_page
from frontend.dashboard_rag_content_editors import render_template_markdown_editor_page
from .presets import (
    PresetCatalog,
    delete_dynamic_preset,
    restore_dynamic_preset_files,
    snapshot_dynamic_preset_files,
)
from .templates import (
    REQUIRED_SYSTEM_TEMPLATE_IDS,
    SYSTEM_TEMPLATE_MAP,
    TemplateCatalog,
    delete_template_file,
    reset_system_template_to_default,
    save_template_markdown,
    validate_template_markdown,
)
from fastapi import Request
from fastapi.responses import Response
from .dashboard_csp import _PAGE_SECURITY_HEADERS
from .dashboard_request_utils import (
    _active_policy_catalog,
    _csrf_valid,
    _extra_asset_paths_from_request,
    _rag_paths_from_request,
    _redirect_rag,
    _site_branding_from_request,
)
from frontend.dashboard_controls import _compact_page_head
from .dashboard_page_support import (
    _current_path_from_request,
    _theme_from_request,
)
from .dashboard_page_data import _open_case_counts, _staff_feedback_badge_count
from frontend.dashboard_shell import _page_frame
from .dashboard_csp import _response
from .dashboard_security import (
    _plain_error,
    _responder_from_request,
    _store_from_request,
)
import asyncio
from dataclasses import replace as dataclass_replace
from .runtime_logs import log_info
from contextlib import nullcontext
from urllib.parse import quote
from .assets_migration import resolve_active_presets_dirs

from pathlib import Path

def register_routes(router: APIRouter, *, _auth, preset_publish_lock, settings, templates_lock):
    from . import dashboard as compat_dashboard


    @router.get("/dashboard/admin/rag/presets/edit")
    async def admin_rag_edit_preset_page(request: Request) -> Response:
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "administrator access required")
        mode = request.query_params.get("mode", "edit").strip().lower()
        preset_id = request.query_params.get("preset_id", "").strip()
        tab = request.query_params.get("tab", "presets").strip().lower()
        safe_tab = tab if tab in VALID_RAG_TABS else "presets"
        store = _store_from_request(request)
        if mode == "create":
            main = _compact_page_head(title="新建标准答案卡片") + render_preset_markdown_editor_page(
                preset=None,
                markdown_content=default_preset_starter_markdown(),
                return_tab=safe_tab,
                create_mode=True,
            )
            return _response(
                _page_frame(
                    principal=principal,
                    active="rag",
                    main=main,
                    footer="新建固定答案卡片",
                    extra_css=RAG_DOCS_EXTRA_CSS,
                    theme=_theme_from_request(request),
                    current_path=_current_path_from_request(request, default="/dashboard/admin/rag"),
                    open_case_counts=_open_case_counts(store),
                    site_branding=_site_branding_from_request(request, store),
                ),
                headers=_PAGE_SECURITY_HEADERS,
            )
        corpus_dir, _, dynamic_presets_dir, _, _, _ = _rag_paths_from_request(request, store)
        loaded = await asyncio.to_thread(
            read_preset_markdown_by_id,
            corpus_dir,
            dynamic_presets_dir,
            preset_id,
        )
        if loaded is None:
            return _redirect_rag("not-found", tab=safe_tab)
        preset, content, _ = loaded
        main = (
            _compact_page_head(
                title="编辑标准答案卡片",
            )
            + render_preset_markdown_editor_page(
                preset=preset,
                markdown_content=content,
                return_tab=safe_tab,
                revision=markdown_edit_revision(content, is_dynamic=preset.is_dynamic),
            )
        )
        return _response(
            _page_frame(
                principal=principal,
                active="rag",
                main=main,
                footer="编辑固定答案卡片",
                extra_css=RAG_DOCS_EXTRA_CSS,
                theme=_theme_from_request(request),
                current_path=_current_path_from_request(request, default="/dashboard/admin/rag"),
                open_case_counts=_open_case_counts(store),
                staff_feedback_badge_count=_staff_feedback_badge_count(principal, store),
                site_branding=_site_branding_from_request(request, store),
            ),
            headers=_PAGE_SECURITY_HEADERS,
        )

    @router.post("/dashboard/admin/rag/presets/edit")
    async def admin_rag_edit_preset_submit(request: Request) -> Response:
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "administrator access required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await compat_dashboard._read_form(request, max_bytes=256 * 1024, max_fields=12)
        if form is None:
            return _plain_error(400, "invalid form")
        mode = form.get("mode", "edit").strip().lower()
        preset_id = form.get("preset_id", "").strip()
        tab = form.get("tab", "presets").strip().lower()
        safe_tab = tab if tab in VALID_RAG_TABS else "presets"
        action = form.get("action", "validate").strip().lower()
        is_create = mode == "create" or action == "create"
        markdown_content = form.get("markdown_content", "")
        revision = form.get("revision", "")

        store = _store_from_request(request)
        corpus_dir, _, dynamic_presets_dir, _, _, _ = _rag_paths_from_request(request, store)

        if is_create:
            eff_sp, eff_dp = resolve_active_presets_dirs(corpus_dir, dynamic_presets_dir)
            try:
                cur_catalog = await asyncio.to_thread(PresetCatalog.from_corpus_dirs, eff_sp, eff_dp)
            except Exception:
                cur_catalog = PresetCatalog([])
            attempted_save = action in {"create", "save"}
            if attempted_save:
                if dynamic_presets_dir is None:
                    return _redirect_rag("preset-no-dir", tab=safe_tab)
                async with preset_publish_lock:
                    try:
                        cur_catalog = await asyncio.to_thread(
                            PresetCatalog.from_corpus_dirs, eff_sp, eff_dp
                        )
                    except Exception:
                        cur_catalog = PresetCatalog([])
                    validation = await asyncio.to_thread(
                        validate_preset_for_create_or_import,
                        markdown_content,
                        catalog=cur_catalog,
                        allow_existing_id=False,
                        policy_catalog=_active_policy_catalog(request, store),
                    )
                    if validation.ok:
                        snapshot = await asyncio.to_thread(
                            snapshot_dynamic_preset_files,
                            dynamic_presets_dir,
                            validation.preset_id,
                        )
                        written_path: Path | None = None
                        try:
                            written_path = await asyncio.to_thread(
                                compat_dashboard.write_dynamic_preset,
                                dynamic_presets_dir,
                                preset_id=validation.preset_id,
                                title=validation.title,
                                aliases=validation.aliases,
                                applicability=validation.applicability,
                                body=validation.body,
                            )
                            await asyncio.to_thread(PresetCatalog.from_corpus_dirs, eff_sp, eff_dp)
                            responder = _responder_from_request(request)
                            if responder is not None and hasattr(responder, "reload_presets"):
                                await asyncio.to_thread(responder.reload_presets)
                        except (ValueError, OSError) as exc:
                            try:
                                await asyncio.to_thread(
                                    restore_dynamic_preset_files,
                                    dynamic_presets_dir,
                                    validation.preset_id,
                                    snapshot,
                                    written_path,
                                )
                            except OSError:
                                pass
                            err_msg = (
                                "新建后检测到预设卡片 ID 或触发别名冲突，已自动回滚，请修改后重试。"
                                if isinstance(exc, ValueError)
                                else "写入或重载动态预设目录时发生磁盘异常，已自动回滚。"
                            )
                            validation = dataclass_replace(
                                validation,
                                ok=False,
                                errors=validation.errors + (err_msg,),
                            )
                        else:
                            log_info(
                                "rag",
                                "preset.created",
                                f"管理员直接新建标准答案卡片：{validation.preset_id}（{validation.title}）",
                                flow_stage="知识与规则 → 新建标准卡片",
                                detail={
                                    "operator": principal.username,
                                    "preset_id": validation.preset_id,
                                    "title": validation.title,
                                },
                                store=store,
                            )
                            return _redirect_rag("preset-created", tab=safe_tab)
                status_code = 422
            else:
                validation = await asyncio.to_thread(
                    validate_preset_for_create_or_import,
                    markdown_content,
                    catalog=cur_catalog,
                    allow_existing_id=False,
                    policy_catalog=_active_policy_catalog(request, store),
                )
                status_code = 200 if validation.ok else 422

            main = _compact_page_head(title="新建标准答案卡片") + render_preset_markdown_editor_page(
                preset=None,
                markdown_content=markdown_content,
                return_tab=safe_tab,
                validation=validation,
                attempted_save=attempted_save,
                create_mode=True,
            )
            return _response(
                _page_frame(
                    principal=principal,
                    active="rag",
                    main=main,
                    footer="新建固定答案卡片",
                    extra_css=RAG_DOCS_EXTRA_CSS,
                    theme=_theme_from_request(request),
                    current_path=_current_path_from_request(request, default="/dashboard/admin/rag"),
                    open_case_counts=_open_case_counts(store),
                    site_branding=_site_branding_from_request(request, store),
                ),
                status_code=status_code,
                headers=_PAGE_SECURITY_HEADERS,
            )

        if not preset_id:
            return _redirect_rag("not-found", tab=safe_tab)
        attempted_save = action == "save"
        validation = None
        status_code = 200
        if attempted_save:
            if dynamic_presets_dir is None:
                return _redirect_rag("preset-no-dir", tab=safe_tab)
            reload_presets = getattr(_responder_from_request(request), "reload_presets", None)
            try:
                async with preset_publish_lock:
                    saved_ok, validation = await asyncio.to_thread(
                        compat_dashboard.save_edited_preset_markdown,
                        corpus_dir=corpus_dir,
                        dynamic_presets_dir=dynamic_presets_dir,
                        preset_id=preset_id,
                        raw_markdown=markdown_content,
                        expected_revision=revision,
                        policy_catalog=_active_policy_catalog(request, store),
                        reload_presets=reload_presets,
                    )
            except MarkdownEditConflictError:
                status_code = 409
            except OSError:
                status_code = 500
            else:
                if saved_ok:
                    return _redirect_rag("preset-saved", tab=safe_tab)
                status_code = 422

        loaded = await asyncio.to_thread(
            read_preset_markdown_by_id, corpus_dir, dynamic_presets_dir, preset_id
        )
        preset = loaded[0] if loaded is not None else None
        if not attempted_save:
            if loaded is None:
                status_code = 409
            else:
                validation = await asyncio.to_thread(
                    validate_preset_markdown,
                    markdown_content,
                    expected_preset_id=preset_id,
                    catalog=loaded[2],
                    policy_catalog=_active_policy_catalog(request, store),
                )
                status_code = 200 if validation.ok else 422

        main = (
            _compact_page_head(
                title="编辑标准答案卡片",
            )
            + render_preset_markdown_editor_page(
                preset=preset,
                markdown_content=markdown_content,
                return_tab=safe_tab,
                validation=validation,
                attempted_save=attempted_save,
                asset_id=preset_id,
                revision=revision,
                edit_conflict=status_code == 409,
                save_error=status_code == 500,
            )
        )
        return _response(
            _page_frame(
                principal=principal,
                active="rag",
                main=main,
                footer="编辑固定答案卡片",
                extra_css=RAG_DOCS_EXTRA_CSS,
                theme=_theme_from_request(request),
                current_path=f"/dashboard/admin/rag/presets/edit?preset_id={quote(preset_id, safe='')}&tab={safe_tab}",
                open_case_counts=_open_case_counts(store),
                site_branding=_site_branding_from_request(request, store),
            ),
            status_code=status_code,
            headers=_PAGE_SECURITY_HEADERS,
        )

    @router.post("/dashboard/admin/rag/presets/delete")
    async def admin_rag_delete_preset(request: Request) -> Response:
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "administrator access required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await compat_dashboard._read_form(request, max_bytes=4096)
        if form is None:
            return _plain_error(400, "invalid form")
        preset_id = form.get("preset_id", "").strip()
        tab = form.get("tab", "presets").strip().lower()
        safe_tab = tab if tab in VALID_RAG_TABS else "presets"
        store = _store_from_request(request)
        _, _, dynamic_presets_dir, _, _, _ = _rag_paths_from_request(request, store)
        if dynamic_presets_dir is None:
            return _redirect_rag("preset-no-dir", tab=safe_tab)
        if not preset_id:
            return _redirect_rag("not-found", tab=safe_tab)

        async with preset_publish_lock:
            snapshot = await asyncio.to_thread(
                snapshot_dynamic_preset_files,
                dynamic_presets_dir,
                preset_id,
            )
            deleted_paths = await asyncio.to_thread(
                delete_dynamic_preset,
                dynamic_presets_dir,
                preset_id,
            )
            if not deleted_paths:
                return _redirect_rag("not-found", tab=safe_tab)
            try:
                responder = _responder_from_request(request)
                if responder is not None and hasattr(responder, "reload_presets"):
                    await asyncio.to_thread(responder.reload_presets)
            except (ValueError, OSError):
                try:
                    await asyncio.to_thread(
                        restore_dynamic_preset_files,
                        dynamic_presets_dir,
                        preset_id,
                        snapshot,
                    )
                except OSError:
                    pass
                return _redirect_rag("preset-delete-failed", tab=safe_tab)
            log_info(
                "rag",
                "preset.deleted",
                f"管理员移除标准答案卡片：{preset_id}",
                flow_stage="知识与规则 → 移除标准卡片",
                detail={
                    "operator": principal.username,
                    "preset_id": preset_id,
                    "deleted_files": [p.name for p in deleted_paths],
                },
                store=store,
            )
        return _redirect_rag("preset-deleted", tab=safe_tab)

    @router.get("/dashboard/admin/rag/templates/edit")
    async def admin_rag_edit_template_page(request: Request) -> Response:
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "administrator access required")
        mode = request.query_params.get("mode", "edit").strip().lower()
        template_id = request.query_params.get("template_id", "").strip()
        tab = request.query_params.get("tab", "templates").strip().lower()
        safe_tab = tab if tab in VALID_RAG_TABS else "templates"
        store = _store_from_request(request)
        templates_dir, _, _ = _extra_asset_paths_from_request(request, store)

        if mode == "create":
            main = _compact_page_head(title="新建自定义固定模板") + render_template_markdown_editor_page(
                template=None,
                markdown_content=default_template_starter_markdown(),
                return_tab=safe_tab,
                create_mode=True,
            )
            return _response(
                _page_frame(
                    principal=principal,
                    active="rag",
                    main=main,
                    footer="新建固定回复模板",
                    extra_css=RAG_DOCS_EXTRA_CSS,
                    theme=_theme_from_request(request),
                    current_path=_current_path_from_request(request, default="/dashboard/admin/rag"),
                    open_case_counts=_open_case_counts(store),
                    site_branding=_site_branding_from_request(request, store),
                ),
                headers=_PAGE_SECURITY_HEADERS,
            )

        catalog = await asyncio.to_thread(TemplateCatalog.from_dir, templates_dir)
        doc = catalog.get(template_id)
        if doc is None:
            return _redirect_rag("not-found", tab=safe_tab)
        main = _compact_page_head(title="编辑固定回复模板") + render_template_markdown_editor_page(
            template=doc,
            markdown_content=doc.raw_markdown,
            return_tab=safe_tab,
            revision=markdown_edit_revision(doc.raw_markdown, is_dynamic=doc.source_path is not None),
        )
        return _response(
            _page_frame(
                principal=principal,
                active="rag",
                main=main,
                footer="编辑固定回复模板",
                extra_css=RAG_DOCS_EXTRA_CSS,
                theme=_theme_from_request(request),
                current_path=f"/dashboard/admin/rag/templates/edit?template_id={quote(doc.template_id, safe='')}&tab={safe_tab}",
                open_case_counts=_open_case_counts(store),
                site_branding=_site_branding_from_request(request, store),
            ),
            headers=_PAGE_SECURITY_HEADERS,
        )

    @router.post("/dashboard/admin/rag/templates/edit")
    async def admin_rag_edit_template_submit(request: Request) -> Response:
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "administrator access required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await compat_dashboard._read_form(request, max_bytes=256 * 1024, max_fields=12)
        if form is None:
            return _plain_error(400, "invalid form")
        action = form.get("action", "validate").strip().lower()
        mode = form.get("mode", "edit").strip().lower()
        template_id = form.get("template_id", "").strip()
        tab = form.get("tab", "templates").strip().lower()
        safe_tab = tab if tab in VALID_RAG_TABS else "templates"
        markdown_content = form.get("markdown_content", "")
        revision = form.get("revision", "")

        store = _store_from_request(request)
        templates_dir, _, _ = _extra_asset_paths_from_request(request, store)
        responder = _responder_from_request(request)

        if action == "reset":
            clean_id = template_id.lower()
            if clean_id not in REQUIRED_SYSTEM_TEMPLATE_IDS:
                return _redirect_rag("not-found", tab=safe_tab)
            async with templates_lock:
                await asyncio.to_thread(reset_system_template_to_default, templates_dir, clean_id)
                if responder is not None and hasattr(responder, "reload_templates"):
                    await asyncio.to_thread(responder.reload_templates)
                if clean_id in EDITABLE_BUILTIN_TEMPLATE_IDS and store is not None:
                    await asyncio.to_thread(store.reset_builtin_template_override, clean_id)
                    if responder is not None and hasattr(responder, "reload_builtin_templates"):
                        await asyncio.to_thread(responder.reload_builtin_templates)
            log_info(
                "rag",
                "template.reset",
                f"管理员恢复系统固定模板为默认文案：{clean_id}",
                flow_stage="知识与规则 → 恢复固定模板默认",
                detail={"operator": principal.username, "template_id": clean_id},
                store=store,
            )
            return _redirect_rag("template-reset", tab=safe_tab)

        if action == "delete":
            async with templates_lock:
                ok_del, reason = await asyncio.to_thread(
                    delete_template_file, templates_dir, template_id
                )
                if not ok_del:
                    if reason == "system_template_protected":
                        return _redirect_rag("template-protected", tab=safe_tab)
                    return _redirect_rag("not-found", tab=safe_tab)
                if responder is not None and hasattr(responder, "reload_templates"):
                    await asyncio.to_thread(responder.reload_templates)
            log_info(
                "rag",
                "template.deleted",
                f"管理员移除自定义固定模板：{template_id}",
                flow_stage="知识与规则 → 移除自定义模板",
                detail={"operator": principal.username, "template_id": template_id},
                store=store,
            )
            return _redirect_rag("template-deleted", tab=safe_tab)

        is_create = mode == "create" or action == "create"
        if not is_create and not template_id:
            return _redirect_rag("not-found", tab=safe_tab)
        attempted_save = action in {"save", "create"}
        validation = None
        existing_doc = None
        try:
            async with templates_lock if attempted_save else nullcontext():
                catalog = await asyncio.to_thread(TemplateCatalog.from_dir, templates_dir)
                existing_doc = None if is_create else catalog.get(template_id)
                if not is_create and (
                    existing_doc is None
                    or (attempted_save and markdown_edit_revision(
                        existing_doc.raw_markdown, is_dynamic=existing_doc.source_path is not None
                    ) != revision)
                ):
                    raise MarkdownEditConflictError
                expected_id = existing_doc.template_id if existing_doc is not None else None
                if not attempted_save:
                    validation = await asyncio.to_thread(
                        validate_template_markdown,
                        markdown_content,
                        expected_template_id=expected_id,
                        existing_ids={d.template_id for d in catalog.templates} if is_create else set(),
                        allow_overwrite=not is_create,
                    )
                    status_code = 200 if validation.ok else 422
                else:
                    ok_save, validation, _ = await asyncio.to_thread(
                        save_template_markdown,
                        templates_dir,
                        markdown_content,
                        expected_template_id=expected_id,
                        allow_overwrite=not is_create,
                    )
                    status_code = 422
                if attempted_save and ok_save:
                    if responder is not None and hasattr(responder, "reload_templates"):
                        await asyncio.to_thread(responder.reload_templates)
                    if validation.template_id in EDITABLE_BUILTIN_TEMPLATE_IDS and store is not None:
                        spec = SYSTEM_TEMPLATE_MAP.get(validation.template_id)
                        if spec is not None and validation.body == spec.default_body:
                            await asyncio.to_thread(
                                store.reset_builtin_template_override, validation.template_id
                            )
                        else:
                            await asyncio.to_thread(
                                store.set_builtin_template_override,
                                validation.template_id,
                                validation.body,
                                operator_username=principal.username,
                            )
                        if responder is not None and hasattr(responder, "reload_builtin_templates"):
                            await asyncio.to_thread(responder.reload_builtin_templates)
                    log_info(
                        "rag",
                        "template.updated",
                        f"管理员{'新建' if is_create else '更新'}固定回复模板：{validation.template_id}（{validation.title}）",
                        flow_stage="知识与规则 → 保存固定模板",
                        detail={
                            "operator": principal.username,
                            "template_id": validation.template_id,
                            "is_create": is_create,
                        },
                        store=store,
                    )
                    return _redirect_rag(
                        "template-created" if is_create else "template-saved",
                        tab=safe_tab,
                    )
        except MarkdownEditConflictError:
            status_code = 409
        except (OSError, ValueError):
            status_code = 500

        page_title = "新建自定义固定模板" if is_create else "编辑固定回复模板"
        main = _compact_page_head(title=page_title) + render_template_markdown_editor_page(
            template=existing_doc,
            markdown_content=markdown_content,
            return_tab=safe_tab,
            validation=validation,
            attempted_save=attempted_save,
            create_mode=is_create,
            asset_id=template_id,
            revision=revision,
            edit_conflict=status_code == 409,
            save_error=status_code == 500,
        )
        return _response(
            _page_frame(
                principal=principal,
                active="rag",
                main=main,
                footer=page_title,
                extra_css=RAG_DOCS_EXTRA_CSS,
                theme=_theme_from_request(request),
                current_path=_current_path_from_request(request, default="/dashboard/admin/rag"),
                open_case_counts=_open_case_counts(store),
                staff_feedback_badge_count=_staff_feedback_badge_count(principal, store),
                site_branding=_site_branding_from_request(request, store),
            ),
            status_code=status_code,
            headers=_PAGE_SECURITY_HEADERS,
        )
