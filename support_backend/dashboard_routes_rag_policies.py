"""Register dashboard routes for rag policies in declaration order."""

from __future__ import annotations

from fastapi import APIRouter

from .prompts import (
    BASE_CONTEXT_FILENAME,
    MAX_PROMPT_BODY_CHARS,
    PromptCatalog,
    REQUIRED_SYSTEM_PROMPT_IDS,
    delete_prompt_file,
    reset_system_prompt_to_default,
    save_prompt_markdown,
    validate_prompt_markdown,
)
from .dashboard_rag import (
    MarkdownEditConflictError,
    VALID_RAG_TABS,
    default_policy_starter_markdown,
    default_prompt_starter_markdown,
    markdown_edit_revision,
)
from frontend.dashboard_rag_styles import RAG_DOCS_EXTRA_CSS
from frontend.dashboard_rag_policy_editors import (
    render_policy_markdown_editor_page,
    render_prompt_markdown_editor_page,
)
from .policies import (
    PolicyCatalog,
    REQUIRED_SYSTEM_POLICY_IDS,
    delete_policy_file,
    reset_system_policy_to_default,
    save_policy_markdown,
    validate_policy_markdown,
)
from fastapi import Request
from fastapi.responses import Response
from .dashboard_request_utils import (
    _BaseContextValidationError,
    _base_context_for_edit,
    _csrf_valid,
    _prompt_policy_dirs_from_request,
    _redirect_rag,
    _site_branding_from_request,
)
from .dashboard_csp import _PAGE_SECURITY_HEADERS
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
from .shared import atomic_write_text
from .runtime_logs import log_info
from contextlib import nullcontext
from urllib.parse import quote

def register_routes(router: APIRouter, *, _auth, policies_lock, prompts_lock, settings):
    from . import dashboard as compat_dashboard


    @router.get("/dashboard/admin/rag/prompts/edit")
    async def admin_rag_edit_prompt_page(request: Request) -> Response:
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "administrator access required")
        mode = request.query_params.get("mode", "edit").strip().lower()
        prompt_id = request.query_params.get("prompt_id", "").strip()
        tab = request.query_params.get("tab", "prompts").strip().lower()
        safe_tab = tab if tab in VALID_RAG_TABS else "prompts"
        store = _store_from_request(request)
        prompts_dir, _ = _prompt_policy_dirs_from_request(request, store)
        branding = _site_branding_from_request(request, store)

        if mode == "create":
            main = _compact_page_head(title="新建自定义 LLM 提示词") + render_prompt_markdown_editor_page(
                prompt=None,
                markdown_content=default_prompt_starter_markdown(),
                return_tab=safe_tab,
                create_mode=True,
            )
            return _response(
                _page_frame(
                    principal=principal,
                    active="rag",
                    main=main,
                    footer="新建 LLM 提示词",
                    extra_css=RAG_DOCS_EXTRA_CSS,
                    theme=_theme_from_request(request),
                    current_path=_current_path_from_request(request, default="/dashboard/admin/rag"),
                    open_case_counts=_open_case_counts(store),
                    site_branding=branding,
                ),
                headers=_PAGE_SECURITY_HEADERS,
            )

        is_base = prompt_id == BASE_CONTEXT_FILENAME
        if is_base:
            doc = None
            try:
                content, revision = await asyncio.to_thread(_base_context_for_edit, prompts_dir / BASE_CONTEXT_FILENAME)
            except (OSError, UnicodeError):
                return _plain_error(500, "无法读取馆内常识（BASE.md）。")
        else:
            catalog = await asyncio.to_thread(PromptCatalog.from_dir, prompts_dir)
            doc = catalog.get(prompt_id)
            if doc is None:
                return _redirect_rag("not-found", tab=safe_tab)
            content = doc.raw_markdown
            revision = markdown_edit_revision(content, is_dynamic=doc.source_path is not None)
        page_title = "编辑馆内常识" if is_base else "编辑 LLM 提示词"
        main = _compact_page_head(title=page_title) + render_prompt_markdown_editor_page(
            prompt=doc,
            asset_id=prompt_id,
            markdown_content=content,
            return_tab=safe_tab,
            revision=revision,
        )
        return _response(
            _page_frame(
                principal=principal,
                active="rag",
                main=main,
                footer=page_title,
                extra_css=RAG_DOCS_EXTRA_CSS,
                theme=_theme_from_request(request),
                current_path=f"/dashboard/admin/rag/prompts/edit?prompt_id={quote(prompt_id, safe='')}&tab={safe_tab}",
                open_case_counts=_open_case_counts(store),
                site_branding=branding,
            ),
            headers=_PAGE_SECURITY_HEADERS,
        )

    @router.post("/dashboard/admin/rag/prompts/edit")
    async def admin_rag_edit_prompt_submit(request: Request) -> Response:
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
        prompt_id = form.get("prompt_id", "").strip()
        tab = form.get("tab", "prompts").strip().lower()
        safe_tab = tab if tab in VALID_RAG_TABS else "prompts"
        markdown_content = form.get("markdown_content", "")
        revision = form.get("revision", "")

        store = _store_from_request(request)
        prompts_dir, _ = _prompt_policy_dirs_from_request(request, store)
        responder = _responder_from_request(request)
        is_base = prompt_id == BASE_CONTEXT_FILENAME
        if is_base and (action != "save" or mode != "edit"):
            return _plain_error(400, "馆内常识只支持保存。")

        if action == "reset":
            clean_id = prompt_id.lower()
            if clean_id not in REQUIRED_SYSTEM_PROMPT_IDS:
                return _redirect_rag("not-found", tab=safe_tab)
            async with prompts_lock:
                await asyncio.to_thread(reset_system_prompt_to_default, prompts_dir, clean_id)
                if responder is not None and hasattr(responder, "reload_prompts"):
                    await asyncio.to_thread(responder.reload_prompts)
            log_info(
                "rag",
                "prompt.reset",
                f"管理员恢复系统必需提示词为默认配置：{clean_id}",
                flow_stage="知识与规则 → 恢复提示词默认",
                detail={"operator": principal.username, "prompt_id": clean_id},
                store=store,
            )
            return _redirect_rag("prompt-reset", tab=safe_tab)

        if action == "delete":
            async with prompts_lock:
                ok_del, reason = await asyncio.to_thread(
                    delete_prompt_file, prompts_dir, prompt_id
                )
                if not ok_del:
                    if reason == "system_prompt_protected":
                        return _redirect_rag("prompt-protected", tab=safe_tab)
                    return _redirect_rag("not-found", tab=safe_tab)
                if responder is not None and hasattr(responder, "reload_prompts"):
                    await asyncio.to_thread(responder.reload_prompts)
            log_info(
                "rag",
                "prompt.deleted",
                f"管理员移除自定义 LLM 提示词：{prompt_id}",
                flow_stage="知识与规则 → 移除自定义提示词",
                detail={"operator": principal.username, "prompt_id": prompt_id},
                store=store,
            )
            return _redirect_rag("prompt-deleted", tab=safe_tab)

        is_create = mode == "create" or action == "create"
        if not is_create and not prompt_id:
            return _redirect_rag("not-found", tab=safe_tab)
        attempted_save = action in {"save", "create"}
        validation = None
        existing_doc = None
        base_error = ""
        try:
            async with prompts_lock if attempted_save else nullcontext():
                if is_base:
                    path = prompts_dir / BASE_CONTEXT_FILENAME
                    _, current_revision = await asyncio.to_thread(_base_context_for_edit, path)
                    if revision != current_revision:
                        raise MarkdownEditConflictError
                    body = markdown_content.lstrip("\ufeff").strip()
                    if not body or len(body) > MAX_PROMPT_BODY_CHARS:
                        raise _BaseContextValidationError(f"馆内常识须为 1 至 {MAX_PROMPT_BODY_CHARS:,} 字。")
                    await asyncio.to_thread(atomic_write_text, path, body + "\n", mode=0o600, dir_mode=0o700)
                    if responder is not None and hasattr(responder, "reload_prompts"):
                        await asyncio.to_thread(responder.reload_prompts)
                    log_info(
                        "rag", "prompt.base_context_updated", "管理员更新馆内常识（BASE.md）",
                        flow_stage="知识与规则 → 保存馆内常识",
                        detail={"operator": principal.username}, store=store,
                    )
                    return _redirect_rag("base-context-saved", tab=safe_tab)
                catalog = await asyncio.to_thread(PromptCatalog.from_dir, prompts_dir)
                existing_doc = None if is_create else catalog.get(prompt_id)
                if not is_create and (
                    existing_doc is None
                    or (attempted_save and markdown_edit_revision(
                        existing_doc.raw_markdown, is_dynamic=existing_doc.source_path is not None
                    ) != revision)
                ):
                    raise MarkdownEditConflictError
                expected_id = existing_doc.prompt_id if existing_doc is not None else None
                if not attempted_save:
                    validation = await asyncio.to_thread(
                        validate_prompt_markdown,
                        markdown_content,
                        expected_prompt_id=expected_id,
                        existing_ids={d.prompt_id for d in catalog.prompts} if is_create else set(),
                        allow_overwrite=not is_create,
                    )
                    status_code = 200 if validation.ok else 422
                else:
                    ok_save, validation, _ = await asyncio.to_thread(
                        save_prompt_markdown,
                        prompts_dir,
                        markdown_content,
                        expected_prompt_id=expected_id,
                        allow_overwrite=not is_create,
                    )
                    status_code = 422
                if attempted_save and ok_save:
                    if responder is not None and hasattr(responder, "reload_prompts"):
                        await asyncio.to_thread(responder.reload_prompts)
                    event_name = "prompt.created" if is_create else "prompt.updated"
                    log_info(
                        "rag",
                        event_name,
                        f"管理员{'新建' if is_create else '更新'} LLM 提示词：{validation.prompt_id}（{validation.title}）",
                        flow_stage="知识与规则 → 保存 LLM 提示词",
                        detail={
                            "operator": principal.username,
                            "prompt_id": validation.prompt_id,
                            "is_create": is_create,
                        },
                        store=store,
                    )
                    return _redirect_rag(
                        "prompt-created" if is_create else "prompt-saved",
                        tab=safe_tab,
                    )
        except MarkdownEditConflictError:
            status_code = 409
        except _BaseContextValidationError as exc:
            base_error = str(exc)
            status_code = 422
        except (OSError, ValueError):
            status_code = 500

        page_title = "编辑馆内常识" if is_base else ("新建自定义 LLM 提示词" if is_create else "编辑 LLM 提示词")
        main = _compact_page_head(title=page_title) + render_prompt_markdown_editor_page(
            prompt=existing_doc,
            markdown_content=markdown_content,
            return_tab=safe_tab,
            validation=validation,
            attempted_save=attempted_save,
            create_mode=is_create,
            asset_id=prompt_id,
            revision=revision,
            edit_conflict=status_code == 409,
            save_error=status_code == 500,
            base_error=base_error,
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

    @router.get("/dashboard/admin/rag/policies/edit")
    async def admin_rag_edit_policy_page(request: Request) -> Response:
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "administrator access required")
        mode = request.query_params.get("mode", "edit").strip().lower()
        policy_id = request.query_params.get("policy_id", "").strip()
        tab = request.query_params.get("tab", "policies").strip().lower()
        safe_tab = tab if tab in VALID_RAG_TABS else "policies"
        store = _store_from_request(request)
        _, policies_dir = _prompt_policy_dirs_from_request(request, store)
        branding = _site_branding_from_request(request, store)

        if mode == "create":
            main = _compact_page_head(title="新建自定义策略规则") + render_policy_markdown_editor_page(
                policy=None,
                markdown_content=default_policy_starter_markdown(),
                return_tab=safe_tab,
                create_mode=True,
            )
            return _response(
                _page_frame(
                    principal=principal,
                    active="rag",
                    main=main,
                    footer="新建策略规则",
                    extra_css=RAG_DOCS_EXTRA_CSS,
                    theme=_theme_from_request(request),
                    current_path=_current_path_from_request(request, default="/dashboard/admin/rag"),
                    open_case_counts=_open_case_counts(store),
                    site_branding=branding,
                ),
                headers=_PAGE_SECURITY_HEADERS,
            )

        catalog = await asyncio.to_thread(PolicyCatalog.from_dir, policies_dir)
        doc = catalog.get(policy_id)
        if doc is None:
            return _redirect_rag("not-found", tab=safe_tab)
        main = _compact_page_head(title="编辑策略规则") + render_policy_markdown_editor_page(
            policy=doc,
            markdown_content=doc.raw_markdown,
            return_tab=safe_tab,
            revision=markdown_edit_revision(doc.raw_markdown, is_dynamic=doc.source_path is not None),
        )
        return _response(
            _page_frame(
                principal=principal,
                active="rag",
                main=main,
                footer="编辑策略规则",
                extra_css=RAG_DOCS_EXTRA_CSS,
                theme=_theme_from_request(request),
                current_path=f"/dashboard/admin/rag/policies/edit?policy_id={quote(doc.policy_id, safe='')}&tab={safe_tab}",
                open_case_counts=_open_case_counts(store),
                site_branding=branding,
            ),
            headers=_PAGE_SECURITY_HEADERS,
        )

    @router.post("/dashboard/admin/rag/policies/edit")
    async def admin_rag_edit_policy_submit(request: Request) -> Response:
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
        policy_id = form.get("policy_id", "").strip()
        tab = form.get("tab", "policies").strip().lower()
        safe_tab = tab if tab in VALID_RAG_TABS else "policies"
        markdown_content = form.get("markdown_content", "")
        revision = form.get("revision", "")

        store = _store_from_request(request)
        _, policies_dir = _prompt_policy_dirs_from_request(request, store)
        responder = _responder_from_request(request)

        if action == "reset":
            clean_id = policy_id.lower()
            if clean_id not in REQUIRED_SYSTEM_POLICY_IDS:
                return _redirect_rag("not-found", tab=safe_tab)
            async with policies_lock:
                await asyncio.to_thread(reset_system_policy_to_default, policies_dir, clean_id)
                if responder is not None and hasattr(responder, "reload_policies"):
                    await asyncio.to_thread(responder.reload_policies)
            log_info(
                "rag",
                "policy.reset",
                f"管理员恢复系统必需策略规则为默认配置：{clean_id}",
                flow_stage="知识与规则 → 恢复策略规则默认",
                detail={"operator": principal.username, "policy_id": clean_id},
                store=store,
            )
            return _redirect_rag("policy-reset", tab=safe_tab)

        if action == "delete":
            async with policies_lock:
                ok_del, reason = await asyncio.to_thread(
                    delete_policy_file, policies_dir, policy_id
                )
                if not ok_del:
                    if reason == "system_policy_protected":
                        return _redirect_rag("policy-protected", tab=safe_tab)
                    return _redirect_rag("not-found", tab=safe_tab)
                if responder is not None and hasattr(responder, "reload_policies"):
                    await asyncio.to_thread(responder.reload_policies)
            log_info(
                "rag",
                "policy.deleted",
                f"管理员移除自定义策略规则：{policy_id}",
                flow_stage="知识与规则 → 移除自定义策略",
                detail={"operator": principal.username, "policy_id": policy_id},
                store=store,
            )
            return _redirect_rag("policy-deleted", tab=safe_tab)

        is_create = mode == "create" or action == "create"
        if not is_create and not policy_id:
            return _redirect_rag("not-found", tab=safe_tab)
        attempted_save = action in {"save", "create"}
        validation = None
        existing_doc = None
        try:
            async with policies_lock if attempted_save else nullcontext():
                catalog = await asyncio.to_thread(PolicyCatalog.from_dir, policies_dir)
                existing_doc = None if is_create else catalog.get(policy_id)
                if not is_create and (
                    existing_doc is None
                    or (attempted_save and markdown_edit_revision(
                        existing_doc.raw_markdown, is_dynamic=existing_doc.source_path is not None
                    ) != revision)
                ):
                    raise MarkdownEditConflictError
                expected_id = existing_doc.policy_id if existing_doc is not None else None
                if not attempted_save:
                    validation = await asyncio.to_thread(
                        validate_policy_markdown,
                        markdown_content,
                        expected_policy_id=expected_id,
                        existing_ids={d.policy_id for d in catalog.policies} if is_create else set(),
                        allow_overwrite=not is_create,
                    )
                    status_code = 200 if validation.ok else 422
                else:
                    ok_save, validation, _ = await asyncio.to_thread(
                        save_policy_markdown,
                        policies_dir,
                        markdown_content,
                        expected_policy_id=expected_id,
                        allow_overwrite=not is_create,
                    )
                    status_code = 422
                if attempted_save and ok_save:
                    if responder is not None and hasattr(responder, "reload_policies"):
                        await asyncio.to_thread(responder.reload_policies)
                    event_name = "policy.created" if is_create else "policy.updated"
                    log_info(
                        "rag",
                        event_name,
                        f"管理员{'新建' if is_create else '更新'}策略规则：{validation.policy_id}（{validation.title}）",
                        flow_stage="知识与规则 → 保存策略规则",
                        detail={
                            "operator": principal.username,
                            "policy_id": validation.policy_id,
                            "is_create": is_create,
                        },
                        store=store,
                    )
                    return _redirect_rag(
                        "policy-created" if is_create else "policy-saved",
                        tab=safe_tab,
                    )
        except MarkdownEditConflictError:
            status_code = 409
        except (OSError, ValueError):
            status_code = 500

        page_title = "新建自定义策略规则" if is_create else "编辑策略规则"
        main = _compact_page_head(title=page_title) + render_policy_markdown_editor_page(
            policy=existing_doc,
            markdown_content=markdown_content,
            return_tab=safe_tab,
            validation=validation,
            attempted_save=attempted_save,
            create_mode=is_create,
            asset_id=policy_id,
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
