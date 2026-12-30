"""Register dashboard routes for rag editors in declaration order."""

from __future__ import annotations

from fastapi import APIRouter

from .articles import ArticleArchiveError
from .dashboard_rag import (
    MarkdownEditConflictError,
    VALID_RAG_TABS,
    default_corpus_starter_markdown,
    markdown_edit_revision,
    read_corpus_markdown_file,
    read_staged_markdown_file,
    save_edited_staged_markdown_file,
    validate_corpus_markdown,
    validate_staged_markdown,
)
from frontend.dashboard_rag_styles import RAG_DOCS_EXTRA_CSS
from frontend.dashboard_rag_content_editors import render_corpus_markdown_editor_page
from frontend.dashboard_rag_editors import render_staged_markdown_editor_page
from fastapi import Request
from fastapi.responses import Response
from .dashboard_page_support import (
    _LOGGER,
    _current_path_from_request,
    _theme_from_request,
)
from .dashboard_csp import _PAGE_SECURITY_HEADERS
from frontend.dashboard_controls import _compact_page_head
from .dashboard_request_utils import (
    _csrf_valid,
    _rag_paths_from_request,
    _rag_promotion_manager_from_request,
    _redirect_rag,
    _site_branding_from_request,
)
from .dashboard_page_data import _open_case_counts, _staff_feedback_badge_count
from frontend.dashboard_shell import _page_frame
from .dashboard_csp import _response
from .dashboard_security import (
    _plain_error,
    _store_from_request,
)
import asyncio
from dataclasses import replace as dataclass_replace
from .runtime_logs import log_info
from urllib.parse import quote
from frontend.dashboard_controls import render_notice_html

def register_routes(router: APIRouter, *, _auth, settings):
    from . import dashboard as compat_dashboard


    @router.get("/dashboard/admin/rag/staged/edit")
    async def admin_rag_edit_staged_page(request: Request) -> Response:
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "administrator access required")
        filename = request.query_params.get("filename", "").strip()
        tab = request.query_params.get("tab", "staged").strip().lower()
        safe_tab = tab if tab in VALID_RAG_TABS else "staged"
        store = _store_from_request(request)
        _, _, _, _, _, staged_dir = _rag_paths_from_request(request, store)
        loaded = await asyncio.to_thread(read_staged_markdown_file, staged_dir, filename)
        if loaded is None:
            return _redirect_rag("not-found", tab=safe_tab)
        clean_name, content = loaded
        main = (
            _compact_page_head(
                title="编辑暂存文档",
            )
            + render_staged_markdown_editor_page(
                filename=clean_name,
                markdown_content=content,
                return_tab=safe_tab,
                revision=markdown_edit_revision(content),
            )
        )
        return _response(
            _page_frame(
                principal=principal,
                active="rag",
                main=main,
                footer="编辑暂存文档",
                extra_css=RAG_DOCS_EXTRA_CSS,
                theme=_theme_from_request(request),
                current_path=f"/dashboard/admin/rag/staged/edit?filename={quote(clean_name, safe='')}&tab={safe_tab}",
                open_case_counts=_open_case_counts(store),
                site_branding=_site_branding_from_request(request, store),
            ),
            headers=_PAGE_SECURITY_HEADERS,
        )

    @router.post("/dashboard/admin/rag/staged/edit")
    async def admin_rag_edit_staged_submit(request: Request) -> Response:
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "administrator access required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await compat_dashboard._read_form(request, max_bytes=2 * 1024 * 1024, max_fields=8)
        if form is None:
            return _plain_error(400, "invalid form")
        filename = form.get("filename", "").strip()
        tab = form.get("tab", "staged").strip().lower()
        safe_tab = tab if tab in VALID_RAG_TABS else "staged"
        action = form.get("action", "validate").strip().lower()
        markdown_content = form.get("markdown_content", "")
        revision = form.get("revision", "")

        store = _store_from_request(request)
        _, _, _, _, _, staged_dir = _rag_paths_from_request(request, store)
        clean_name = filename
        attempted_save = action == "save"
        edit_conflict = False
        save_error = ""
        if attempted_save:
            try:
                saved_ok, validation = await asyncio.to_thread(
                    save_edited_staged_markdown_file,
                    staged_dir,
                    filename,
                    markdown_content,
                    expected_revision=revision,
                )
            except MarkdownEditConflictError:
                edit_conflict = True
                validation = None
            except ArticleArchiveError:
                return _redirect_rag("manifest-corrupt", tab=safe_tab)
            except OSError:
                _LOGGER.exception("Failed to save staged Markdown")
                save_error = "保存失败，请稍后重试。"
                validation = None
            else:
                if saved_ok:
                    return _redirect_rag("edited", tab=safe_tab)
                if validation is None:
                    if not revision:
                        return _redirect_rag("not-found", tab=safe_tab)
                    edit_conflict = True
        else:
            loaded = await asyncio.to_thread(read_staged_markdown_file, staged_dir, filename)
            if loaded is None:
                return _redirect_rag("not-found", tab=safe_tab)
            clean_name = loaded[0]
            validation = await asyncio.to_thread(
                validate_staged_markdown,
                markdown_content,
                filename=clean_name,
            )

        main = (
            _compact_page_head(
                title="编辑暂存文档",
            )
            + render_notice_html(save_error, "error")
            + render_staged_markdown_editor_page(
                filename=clean_name,
                markdown_content=markdown_content,
                return_tab=safe_tab,
                validation=validation,
                attempted_save=attempted_save,
                revision=revision,
                edit_conflict=edit_conflict,
            )
        )
        return _response(
            _page_frame(
                principal=principal,
                active="rag",
                main=main,
                footer="编辑暂存文档",
                extra_css=RAG_DOCS_EXTRA_CSS,
                theme=_theme_from_request(request),
                current_path=f"/dashboard/admin/rag/staged/edit?filename={quote(clean_name, safe='')}&tab={safe_tab}",
                open_case_counts=_open_case_counts(store),
                site_branding=_site_branding_from_request(request, store),
            ),
            status_code=500 if save_error else (409 if edit_conflict else 200),
            headers=_PAGE_SECURITY_HEADERS,
        )

    @router.get("/dashboard/admin/rag/corpus/edit")
    async def admin_rag_edit_corpus_page(request: Request) -> Response:
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "administrator access required")
        mode = request.query_params.get("mode", "edit").strip().lower()
        prefix = "9" if request.query_params.get("prefix", "0").strip().startswith("9") else "0"
        filename = request.query_params.get("filename", "").strip()
        default_tab = "background" if (prefix == "9" or filename.startswith("9.")) else "tier2"
        tab = request.query_params.get("tab", default_tab).strip().lower()
        safe_tab = tab if tab in VALID_RAG_TABS else default_tab
        store = _store_from_request(request)
        corpus_dir, dynamic_corpus_dir, _, _, _, _ = _rag_paths_from_request(request, store)
        branding = _site_branding_from_request(request, store)

        if mode == "create":
            content = default_corpus_starter_markdown(
                prefix,
                default_source_url=branding.default_source_url,
            )
            page_title = "新建 9. 背景参考资料" if prefix == "9" else "新建 0. 向量检索文档"
            main = _compact_page_head(title=page_title) + render_corpus_markdown_editor_page(
                filename="",
                prefix=prefix,
                markdown_content=content,
                return_tab=safe_tab,
                create_mode=True,
                default_source_url=branding.default_source_url,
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
                    site_branding=branding,
                ),
                headers=_PAGE_SECURITY_HEADERS,
            )

        loaded = await asyncio.to_thread(
            read_corpus_markdown_file,
            corpus_dir,
            dynamic_corpus_dir,
            filename,
        )
        if loaded is None:
            return _redirect_rag("not-found", tab=safe_tab)
        clean_name, content, is_dynamic = loaded
        doc_prefix = "9" if clean_name.startswith("9.") else "0"
        main = _compact_page_head(title="编辑语料文档") + render_corpus_markdown_editor_page(
            filename=clean_name,
            prefix=doc_prefix,
            markdown_content=content,
            return_tab=safe_tab,
            create_mode=False,
            revision=markdown_edit_revision(content, is_dynamic=is_dynamic),
        )
        return _response(
            _page_frame(
                principal=principal,
                active="rag",
                main=main,
                footer="编辑语料文档",
                extra_css=RAG_DOCS_EXTRA_CSS,
                theme=_theme_from_request(request),
                current_path=f"/dashboard/admin/rag/corpus/edit?filename={quote(clean_name, safe='')}&tab={safe_tab}",
                open_case_counts=_open_case_counts(store),
                site_branding=branding,
            ),
            headers=_PAGE_SECURITY_HEADERS,
        )

    @router.post("/dashboard/admin/rag/corpus/edit")
    async def admin_rag_edit_corpus_submit(request: Request) -> Response:
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "administrator access required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await compat_dashboard._read_form(request, max_bytes=2 * 1024 * 1024, max_fields=12)
        if form is None:
            return _plain_error(400, "invalid form")
        mode = form.get("mode", "edit").strip().lower()
        action = form.get("action", "validate").strip().lower()
        is_create = mode == "create" or action == "create"
        filename = form.get("filename", "").strip()
        prefix = "9" if (form.get("prefix", "0").strip().startswith("9") or filename.startswith("9.")) else "0"
        default_tab = "background" if prefix == "9" else "tier2"
        tab = form.get("tab", default_tab).strip().lower()
        safe_tab = tab if tab in VALID_RAG_TABS else default_tab
        markdown_content = form.get("markdown_content", "")
        revision = form.get("revision", "")

        store = _store_from_request(request)
        corpus_dir, dynamic_corpus_dir, _, _, _, _ = _rag_paths_from_request(request, store)
        manager = _rag_promotion_manager_from_request(request, store)

        if not is_create and action != "save":
            loaded = await asyncio.to_thread(
                read_corpus_markdown_file,
                corpus_dir,
                dynamic_corpus_dir,
                filename,
            )
            if loaded is None:
                return _redirect_rag("not-found", tab=safe_tab)
            filename = loaded[0]
            prefix = "9" if filename.startswith("9.") else "0"

        validation = await asyncio.to_thread(
            validate_corpus_markdown,
            markdown_content,
            filename=filename,
            prefix=prefix,
        )
        attempted_save = action in {"save", "create"}
        status_code = 200 if validation.ok else 422
        edit_conflict = False

        if attempted_save and validation.ok:
            try:
                if is_create:
                    written_path, rebuild_triggered = await asyncio.to_thread(
                        manager.create_corpus_document,
                        prefix=prefix,
                        title=validation.title,
                        raw_markdown=validation.normalized_markdown,
                        actor=principal.username,
                        filename=filename or None,
                    )
                    log_info(
                        "rag",
                        "corpus.created",
                        f"管理员新建语料文档：{written_path.name}",
                        flow_stage="知识与规则 → 新建语料文档",
                        detail={
                            "operator": principal.username,
                            "filename": written_path.name,
                            "rebuild_triggered": rebuild_triggered,
                        },
                        store=store,
                    )
                    return _redirect_rag(
                        "corpus-created-rebuild" if rebuild_triggered else "corpus-created",
                        tab=safe_tab,
                    )
                written_path, rebuild_triggered = await asyncio.to_thread(
                    manager.write_corpus_document,
                    filename,
                    validation.normalized_markdown,
                    actor=principal.username,
                    expected_revision=revision,
                )
                log_info(
                    "rag",
                    "corpus.updated",
                    f"管理员编辑保存语料文档：{written_path.name}",
                    flow_stage="知识与规则 → 更新语料文档",
                    detail={
                        "operator": principal.username,
                        "filename": written_path.name,
                        "rebuild_triggered": rebuild_triggered,
                    },
                    store=store,
                )
                return _redirect_rag(
                    "corpus-saved-rebuild" if rebuild_triggered else "corpus-saved",
                    tab=safe_tab,
                )
            except MarkdownEditConflictError:
                edit_conflict = True
                status_code = 409
            except (FileExistsError, ValueError, OSError) as exc:
                validation = dataclass_replace(
                    validation,
                    ok=False,
                    errors=validation.errors + (str(exc),),
                )
                status_code = 422

        page_title = (
            ("新建 9. 背景参考资料" if prefix == "9" else "新建 0. 向量检索文档")
            if is_create
            else "编辑语料文档"
        )
        main = _compact_page_head(title=page_title) + render_corpus_markdown_editor_page(
            filename=filename,
            prefix=prefix,
            markdown_content=markdown_content,
            return_tab=safe_tab,
            validation=validation,
            attempted_save=attempted_save,
            create_mode=is_create,
            revision=revision,
            edit_conflict=edit_conflict,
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
