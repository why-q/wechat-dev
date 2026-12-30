"""Register dashboard routes for rag filters in declaration order."""

from __future__ import annotations

from fastapi import APIRouter

from .dashboard_rag import (
    FilterEvalUnavailable,
    HIGH_RISK_FILTER_CATEGORIES,
    MarkdownEditConflictError,
    VALID_RAG_TABS,
    default_filter_rule_starter_markdown,
    ensure_filters_dir_initialized,
    load_rag_document_inventory,
    markdown_edit_revision,
    run_filter_eval_regression,
)
from frontend.dashboard_rag_styles import RAG_DOCS_EXTRA_CSS
from frontend.dashboard_rag_scripts import RAG_DRAWER_SCRIPT
from frontend.dashboard_rag_admin_page import render_admin_rag_page
from frontend.dashboard_rag_policy_editors import render_filter_rule_editor_page
from .filter_rules import (
    FilterRuleCatalog,
    REQUIRED_SYSTEM_FILTER_RULE_IDS,
    delete_filter_rule_file,
    reset_filter_rule_to_default,
    save_filter_rule_markdown,
    test_filter_message,
    toggle_filter_rule_enabled,
    validate_filter_rule_markdown,
)
from fastapi.responses import (
    JSONResponse,
    Response,
)
from fastapi import Request
from .dashboard_csp import (
    _RAG_SECURITY_HEADERS,
    _SECURITY_HEADERS,
)
from frontend.dashboard_controls import _compact_page_head
from .dashboard_request_utils import (
    _csrf_valid,
    _eval_cases_path_from_request,
    _extra_asset_paths_from_request,
    _prompt_policy_dirs_from_request,
    _rag_paths_from_request,
    _rag_promotion_manager_from_request,
    _redirect_rag,
    _site_branding_from_request,
)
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
import json
from dataclasses import replace as dataclass_replace
from .runtime_logs import log_info
from contextlib import nullcontext
from urllib.parse import quote

from typing import Any
from pathlib import Path

def register_routes(router: APIRouter, *, _auth, filters_lock, settings):
    from . import dashboard as compat_dashboard


    @router.get("/dashboard/admin/rag/filters/edit")
    async def admin_rag_edit_filter_page(request: Request) -> Response:
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "administrator access required")
        mode = request.query_params.get("mode", "edit").strip().lower()
        rule_id = request.query_params.get("rule_id", "").strip()
        tab = request.query_params.get("tab", "filters").strip().lower()
        safe_tab = tab if tab in VALID_RAG_TABS else "filters"
        store = _store_from_request(request)
        _, filters_dir, seed_assets_dir = _extra_asset_paths_from_request(request, store)

        if mode == "create":
            main = _compact_page_head(title="新建消息过滤规则") + render_filter_rule_editor_page(
                rule=None,
                markdown_content=default_filter_rule_starter_markdown(),
                return_tab=safe_tab,
                create_mode=True,
            )
            return _response(
                _page_frame(
                    principal=principal,
                    active="rag",
                    main=main,
                    footer="新建过滤规则",
                    script=RAG_DRAWER_SCRIPT,
                    extra_css=RAG_DOCS_EXTRA_CSS,
                    theme=_theme_from_request(request),
                    current_path=_current_path_from_request(request, default="/dashboard/admin/rag"),
                    open_case_counts=_open_case_counts(store),
                    site_branding=_site_branding_from_request(request, store),
                ),
                headers=_RAG_SECURITY_HEADERS,
            )

        catalog = await asyncio.to_thread(FilterRuleCatalog.from_dir, filters_dir)
        rule_doc = catalog.get(rule_id)
        if rule_doc is None:
            return _redirect_rag("not-found", tab=safe_tab)
        seed_ids = (
            frozenset(
                d.rule_id for d in FilterRuleCatalog.from_dir(seed_assets_dir / "filters").rules
            )
            if seed_assets_dir is not None and (seed_assets_dir / "filters").is_dir()
            else REQUIRED_SYSTEM_FILTER_RULE_IDS
        )
        main = _compact_page_head(title="编辑消息过滤规则") + render_filter_rule_editor_page(
            rule=rule_doc,
            markdown_content=rule_doc.raw_markdown,
            return_tab=safe_tab,
            revision=markdown_edit_revision(rule_doc.raw_markdown, is_dynamic=rule_doc.source_path is not None),
            is_seed_rule=(rule_doc.rule_id in seed_ids),
        )
        return _response(
            _page_frame(
                principal=principal,
                active="rag",
                main=main,
                footer="编辑过滤规则",
                script=RAG_DRAWER_SCRIPT,
                extra_css=RAG_DOCS_EXTRA_CSS,
                theme=_theme_from_request(request),
                current_path=f"/dashboard/admin/rag/filters/edit?rule_id={quote(rule_doc.rule_id, safe='')}&tab={safe_tab}",
                open_case_counts=_open_case_counts(store),
                site_branding=_site_branding_from_request(request, store),
            ),
            headers=_RAG_SECURITY_HEADERS,
        )

    @router.post("/dashboard/admin/rag/filters/edit")
    async def admin_rag_edit_filter_submit(request: Request) -> Response:
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "administrator access required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await compat_dashboard._read_form(request, max_bytes=256 * 1024, max_fields=16)
        if form is None:
            return _plain_error(400, "invalid form")
        action = form.get("action", "validate").strip().lower()
        mode = form.get("mode", "edit").strip().lower()
        rule_id = form.get("rule_id", "").strip()
        tab = form.get("tab", "filters").strip().lower()
        safe_tab = tab if tab in VALID_RAG_TABS else "filters"
        markdown_content = form.get("markdown_content", "")
        revision = form.get("revision", "")
        skip_regression = form.get("skip_regression", "").strip().lower() in {"1", "true", "on", "yes"}

        store = _store_from_request(request)
        _, filters_dir, seed_assets_dir = _extra_asset_paths_from_request(request, store)
        eval_cases_path = _eval_cases_path_from_request(request)
        responder = _responder_from_request(request)

        def _regression_fn(preview_catalog: FilterRuleCatalog) -> list[dict[str, Any]]:
            return run_filter_eval_regression(preview_catalog, eval_cases_path=eval_cases_path)

        if action == "toggle":
            async with filters_lock:
                await asyncio.to_thread(
                    ensure_filters_dir_initialized,
                    filters_dir,
                    seed_assets_dir=seed_assets_dir,
                )
                cur_cat = await asyncio.to_thread(FilterRuleCatalog.from_dir, filters_dir)
                target_doc = cur_cat.get(rule_id)
                if target_doc is None:
                    return _redirect_rag("not-found", tab=safe_tab)
                use_reg = (not skip_regression) and (target_doc.category in HIGH_RISK_FILTER_CATEGORIES)
                try:
                    ok_tog, new_enabled, err_msg = await asyncio.to_thread(
                        toggle_filter_rule_enabled,
                        filters_dir,
                        rule_id,
                        regression_check_fn=(_regression_fn if use_reg else None),
                    )
                except FilterEvalUnavailable:
                    return _redirect_rag("filter-regression-unavailable", tab=safe_tab)
                if not ok_tog:
                    if "regression_failed" in err_msg:
                        return _redirect_rag("filter-regression-blocked", tab=safe_tab)
                    return _redirect_rag("not-found", tab=safe_tab)
                if responder is not None and hasattr(responder, "reload_filter_rules"):
                    await asyncio.to_thread(responder.reload_filter_rules)
            log_info(
                "rag",
                "filter_rule.toggled",
                f"管理员{'启用' if new_enabled else '停用'}过滤规则：{rule_id}",
                flow_stage="知识与规则 → 切换过滤规则状态",
                detail={"operator": principal.username, "rule_id": rule_id, "enabled": new_enabled},
                store=store,
            )
            return _redirect_rag(
                "filter-toggled-on" if new_enabled else "filter-toggled-off",
                tab=safe_tab,
            )

        if action == "reset":
            async with filters_lock:
                await asyncio.to_thread(
                    ensure_filters_dir_initialized,
                    filters_dir,
                    seed_assets_dir=seed_assets_dir,
                )
                written: Path | None = None
                if seed_assets_dir is not None and (seed_assets_dir / "filters").is_dir():
                    written = await asyncio.to_thread(
                        reset_filter_rule_to_default,
                        filters_dir,
                        seed_assets_dir / "filters",
                        rule_id,
                    )
                if written is None:
                    default_doc = FilterRuleCatalog.default().get(rule_id)
                    if default_doc is not None:
                        ok_r, _, written = await asyncio.to_thread(
                            save_filter_rule_markdown,
                            filters_dir,
                            default_doc.raw_markdown,
                            expected_rule_id=default_doc.rule_id,
                            allow_overwrite=True,
                        )
                        if not ok_r:
                            written = None
                if written is None:
                    return _redirect_rag("not-found", tab=safe_tab)
                if responder is not None and hasattr(responder, "reload_filter_rules"):
                    await asyncio.to_thread(responder.reload_filter_rules)
            log_info(
                "rag",
                "filter_rule.reset",
                f"管理员恢复过滤规则为默认配置：{rule_id}",
                flow_stage="知识与规则 → 恢复过滤规则默认",
                detail={"operator": principal.username, "rule_id": rule_id},
                store=store,
            )
            return _redirect_rag("filter-reset", tab=safe_tab)

        if action == "delete":
            if rule_id in REQUIRED_SYSTEM_FILTER_RULE_IDS:
                return _redirect_rag("filter-protected", tab=safe_tab)
            async with filters_lock:
                await asyncio.to_thread(
                    ensure_filters_dir_initialized,
                    filters_dir,
                    seed_assets_dir=seed_assets_dir,
                )
                deleted_ok = await asyncio.to_thread(delete_filter_rule_file, filters_dir, rule_id)
                if not deleted_ok:
                    return _redirect_rag("not-found", tab=safe_tab)
                if responder is not None and hasattr(responder, "reload_filter_rules"):
                    await asyncio.to_thread(responder.reload_filter_rules)
            log_info(
                "rag",
                "filter_rule.deleted",
                f"管理员移除过滤规则：{rule_id}",
                flow_stage="知识与规则 → 移除过滤规则",
                detail={"operator": principal.username, "rule_id": rule_id},
                store=store,
            )
            return _redirect_rag("filter-deleted", tab=safe_tab)

        is_create = mode == "create" or action == "create"
        if not is_create and not rule_id:
            return _redirect_rag("not-found", tab=safe_tab)
        attempted_save = action in {"save", "create"}
        regression_error = ""
        validation = None
        existing_rule = None
        try:
            async with filters_lock if attempted_save else nullcontext():
                cur_catalog = await asyncio.to_thread(FilterRuleCatalog.from_dir, filters_dir)
                existing_rule = None if is_create else cur_catalog.get(rule_id)
                if not is_create and (
                    existing_rule is None
                    or (attempted_save and markdown_edit_revision(
                        existing_rule.raw_markdown, is_dynamic=existing_rule.source_path is not None
                    ) != revision)
                ):
                    raise MarkdownEditConflictError
                expected_id = existing_rule.rule_id if existing_rule is not None else None
                existing_ids = {d.rule_id for d in cur_catalog.rules} if is_create else set()
                validation = await asyncio.to_thread(
                    validate_filter_rule_markdown,
                    markdown_content,
                    expected_rule_id=expected_id,
                    existing_ids=existing_ids,
                    allow_overwrite=not is_create,
                )
                should_gate = not skip_regression and (
                    validation.category in HIGH_RISK_FILTER_CATEGORIES
                    or (existing_rule is not None and existing_rule.category in HIGH_RISK_FILTER_CATEGORIES)
                )
                if attempted_save:
                    await asyncio.to_thread(
                        ensure_filters_dir_initialized, filters_dir, seed_assets_dir=seed_assets_dir
                    )
                    try:
                        ok_save, validation, _ = await asyncio.to_thread(
                            save_filter_rule_markdown,
                            filters_dir,
                            markdown_content,
                            expected_rule_id=expected_id,
                            allow_overwrite=not is_create,
                            regression_check_fn=_regression_fn if should_gate else None,
                        )
                    except FilterEvalUnavailable as exc:
                        ok_save, regression_error = False, str(exc)
                    if ok_save:
                        if responder is not None and hasattr(responder, "reload_filter_rules"):
                            await asyncio.to_thread(responder.reload_filter_rules)
                        log_info(
                            "rag",
                            "filter_rule.updated",
                            f"管理员{'新建' if is_create else '更新'}过滤规则：{validation.rule_id}（{validation.title}）",
                            flow_stage="知识与规则 → 保存过滤规则",
                            detail={
                                "operator": principal.username,
                                "rule_id": validation.rule_id,
                                "category": validation.category,
                                "is_create": is_create,
                                "skip_regression": skip_regression,
                            },
                            store=store,
                        )
                        return _redirect_rag(
                            "filter-created" if is_create else "filter-saved",
                            tab=safe_tab,
                        )
                    status_code = 422
                else:
                    if validation.ok and validation.document is not None and should_gate:
                        preview_cat = cur_catalog.with_draft_override(validation.document)
                        try:
                            reg_fails = await asyncio.to_thread(_regression_fn, preview_cat)
                        except FilterEvalUnavailable as exc:
                            regression_error = str(exc)
                        else:
                            if reg_fails:
                                validation = dataclass_replace(
                                    validation,
                                    ok=False,
                                    errors=validation.errors + tuple(
                                        f"regression_failed:{f.get('case_id')}:{f.get('reason')}"
                                        for f in reg_fails
                                    ),
                                    regression_failures=tuple(reg_fails),
                                )
                    status_code = 200 if validation.ok and not regression_error else 422
        except MarkdownEditConflictError:
            status_code = 409
        except (OSError, ValueError):
            status_code = 500

        seed_ids = (
            frozenset(
                d.rule_id for d in FilterRuleCatalog.from_dir(seed_assets_dir / "filters").rules
            )
            if seed_assets_dir is not None and (seed_assets_dir / "filters").is_dir()
            else REQUIRED_SYSTEM_FILTER_RULE_IDS
        )

        page_title = "新建消息过滤规则" if is_create else "编辑消息过滤规则"
        main = _compact_page_head(title=page_title) + render_filter_rule_editor_page(
            rule=existing_rule,
            markdown_content=markdown_content,
            return_tab=safe_tab,
            validation=validation,
            regression_error=regression_error,
            attempted_save=attempted_save,
            create_mode=is_create,
            is_seed_rule=(existing_rule is not None and existing_rule.rule_id in seed_ids),
            asset_id=rule_id,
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
                script=RAG_DRAWER_SCRIPT,
                extra_css=RAG_DOCS_EXTRA_CSS,
                theme=_theme_from_request(request),
                current_path=_current_path_from_request(request, default="/dashboard/admin/rag"),
                open_case_counts=_open_case_counts(store),
                staff_feedback_badge_count=_staff_feedback_badge_count(principal, store),
                site_branding=_site_branding_from_request(request, store),
            ),
            status_code=status_code,
            headers=_RAG_SECURITY_HEADERS,
        )

    @router.post("/dashboard/admin/rag/filters/test")
    async def admin_rag_test_filter_message(request: Request) -> Response:
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "administrator access required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")

        content_type = (request.headers.get("content-type") or "").strip().lower()
        sample_text = ""
        draft_markdown = ""
        msg_type = "text"
        event = ""
        tab = "filters"
        if content_type.startswith("application/json"):
            raw_chunks = bytearray()
            async for chunk in request.stream():
                if len(raw_chunks) + len(chunk) > 256 * 1024:
                    return _plain_error(413, "payload too large")
                raw_chunks.extend(chunk)
            try:
                parsed_json = json.loads(raw_chunks.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                return _plain_error(400, "invalid json payload")
            if not isinstance(parsed_json, dict):
                return _plain_error(400, "invalid json payload")
            sample_text = str(parsed_json.get("sample_text") or parsed_json.get("text") or "")
            draft_markdown = str(parsed_json.get("draft_markdown") or "")
            msg_type = str(parsed_json.get("msg_type") or "text").strip() or "text"
            event = str(parsed_json.get("event") or "").strip()
            tab = str(parsed_json.get("tab") or "filters").strip().lower()
        else:
            form = await compat_dashboard._read_form(request, max_bytes=256 * 1024, max_fields=12)
            if form is None:
                return _plain_error(400, "invalid form")
            sample_text = form.get("sample_text") or form.get("text") or ""
            draft_markdown = form.get("draft_markdown") or ""
            msg_type = form.get("msg_type", "text").strip() or "text"
            event = form.get("event", "").strip()
            tab = form.get("tab", "filters").strip().lower()

        safe_tab = tab if tab in VALID_RAG_TABS else "filters"
        store = _store_from_request(request)
        _, filters_dir, seed_assets_dir = _extra_asset_paths_from_request(request, store)
        responder = _responder_from_request(request)
        get_cat_fn = getattr(responder, "get_filter_rule_catalog", None) if responder is not None else None
        if callable(get_cat_fn):
            active_catalog = await asyncio.to_thread(get_cat_fn)
        else:
            active_catalog = await asyncio.to_thread(FilterRuleCatalog.from_dir, filters_dir)

        test_result = await asyncio.to_thread(
            test_filter_message,
            sample_text,
            catalog=active_catalog,
            draft_markdown=draft_markdown,
            msg_type=msg_type,
            event=event,
        )

        accept_hdr = (request.headers.get("accept") or "").lower()
        xrw_hdr = (request.headers.get("x-requested-with") or "").lower()
        if "application/json" in accept_hdr or xrw_hdr == "fetch" or content_type.startswith("application/json"):
            return JSONResponse(test_result, headers=_SECURITY_HEADERS)

        corpus_dir, dynamic_corpus_dir, dynamic_presets_dir, active_index_dir, _, staged_dir = (
            _rag_paths_from_request(request, store)
        )
        templates_dir, _, _ = _extra_asset_paths_from_request(request, store)
        prompts_dir, policies_dir = _prompt_policy_dirs_from_request(request, store)
        manager = _rag_promotion_manager_from_request(request, store)
        inventory = await asyncio.to_thread(
            load_rag_document_inventory,
            corpus_dir=corpus_dir,
            dynamic_corpus_dir=dynamic_corpus_dir,
            dynamic_presets_dir=dynamic_presets_dir,
            index_dir=active_index_dir,
            staged_dir=staged_dir,
            templates_dir=templates_dir,
            filters_dir=filters_dir,
            prompts_dir=prompts_dir,
            policies_dir=policies_dir,
            seed_assets_dir=seed_assets_dir,
        )
        main = _compact_page_head(title="RAG 文档与知识卡片") + render_admin_rag_page(
            inventory,
            active_tab=safe_tab,
            rebuild_status=manager.get_rebuild_status(),
            filter_test_result=test_result,
            filter_test_sample=sample_text,
        )
        return _response(
            _page_frame(
                principal=principal,
                active="rag",
                main=main,
                footer="RAG 文档库",
                script=RAG_DRAWER_SCRIPT,
                extra_css=RAG_DOCS_EXTRA_CSS,
                theme=_theme_from_request(request),
                current_path=f"/dashboard/admin/rag?tab={safe_tab}",
                open_case_counts=_open_case_counts(store),
                site_branding=_site_branding_from_request(request, store),
            ),
            headers=_RAG_SECURITY_HEADERS,
        )
