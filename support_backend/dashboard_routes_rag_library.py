"""Register dashboard routes for rag library in declaration order."""

from __future__ import annotations

from .articles import ArticleArchiveError
from .presets import (
    PresetCatalog,
    restore_dynamic_preset_files,
    snapshot_dynamic_preset_files,
)
from .dashboard_rag import (
    RAG_DOCS_EXTRA_CSS,
    RAG_DRAWER_SCRIPT,
    VALID_RAG_TABS,
    VALID_UPLOAD_LAYERS,
    classify_markdown_asset_layer,
    ensure_filters_dir_initialized,
    load_rag_document_inventory,
    render_admin_rag_page,
    save_uploaded_markdown_files,
    unpack_asset_upload_entries,
    validate_corpus_markdown,
    validate_preset_for_create_or_import,
    validate_preset_markdown,
)
from fastapi import Request
from fastapi.responses import Response
from .dashboard_csp import _RAG_SECURITY_HEADERS
from .dashboard_request_utils import (
    _active_policy_catalog,
    _csrf_valid,
    _extra_asset_paths_from_request,
    _prompt_policy_dirs_from_request,
    _rag_paths_from_request,
    _rag_promotion_manager_from_request,
    _redirect_rag,
    _site_branding_from_request,
)
from .dashboard_admin_views import _compact_page_head
from .dashboard_page_support import (
    _current_path_from_request,
    _theme_from_request,
)
from .dashboard_shell import (
    _open_case_counts,
    _page_frame,
    _response,
    _staff_feedback_badge_count,
)
from .dashboard_security import (
    _plain_error,
    _responder_from_request,
    _store_from_request,
)
from .dashboard_route_helpers import _rag_notice_from_params
from .dashboard_uploads import _read_multipart_uploads
import asyncio
import re
from .runtime_logs import log_info
from .assets_migration import resolve_active_presets_dirs
from .filter_rules import (
    save_filter_rule_markdown,
    validate_filter_rule_markdown,
)
from .policies import (
    save_policy_markdown,
    validate_policy_markdown,
)
from .prompts import (
    save_prompt_markdown,
    validate_prompt_markdown,
)
from .templates import (
    save_template_markdown,
    validate_template_markdown,
)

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

    @router.get("/dashboard/admin/rag")
    async def admin_rag_docs_page(request: Request) -> Response:
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "administrator access required")
        store = _store_from_request(request)
        corpus_dir, dynamic_corpus_dir, dynamic_presets_dir, active_index_dir, _, staged_dir = (
            _rag_paths_from_request(request, store)
        )
        templates_dir, filters_dir, seed_assets_dir = _extra_asset_paths_from_request(request, store)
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
        tab = request.query_params.get("tab", "all").strip().lower()
        if tab not in VALID_RAG_TABS:
            tab = "all"
        query = request.query_params.get("q", "").strip()[:120]
        notice, notice_kind = _rag_notice_from_params(request.query_params)
        main = (
            _compact_page_head(
                title="RAG 文档与知识卡片",
            )
            + render_admin_rag_page(
                inventory,
                active_tab=tab,
                query=query,
                notice=notice,
                notice_kind=notice_kind,
                rebuild_status=manager.get_rebuild_status(),
            )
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
                current_path=_current_path_from_request(request, default="/dashboard/admin/rag"),
                open_case_counts=_open_case_counts(store),
                staff_feedback_badge_count=_staff_feedback_badge_count(principal, store),
                site_branding=_site_branding_from_request(request, store),
            ),
            headers=_RAG_SECURITY_HEADERS,
        )

    @router.post("/dashboard/admin/rag/upload")
    async def admin_rag_upload_markdown(request: Request) -> Response:
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "administrator access required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        fields, uploads, status = await _read_multipart_uploads(request)
        if status == 413:
            return _redirect_rag("upload-too-large", tab="staged")
        if status != 200:
            return _plain_error(400, "invalid multipart form")

        store = _store_from_request(request)
        corpus_dir, dynamic_corpus_dir, dynamic_presets_dir, _, _, staged_dir = _rag_paths_from_request(
            request, store
        )
        templates_dir, filters_dir, seed_assets_dir = _extra_asset_paths_from_request(request, store)
        prompts_dir, policies_dir = _prompt_policy_dirs_from_request(request, store)
        live_policy_catalog = _active_policy_catalog(request, store)
        clean_obsidian = fields.get("clean_obsidian", "").lower() in {"1", "true", "on", "yes"}
        raw_layer = (fields.get("target_layer") or "staged").strip().lower() or "staged"
        target_layer = raw_layer if raw_layer in VALID_UPLOAD_LAYERS else "staged"
        req_tab = (fields.get("tab") or "staged").strip().lower()
        safe_req_tab = req_tab if req_tab in VALID_RAG_TABS else "all"

        if target_layer == "staged":
            try:
                outcome = await asyncio.to_thread(
                    save_uploaded_markdown_files,
                    staged_dir,
                    uploads,
                    clean_obsidian=clean_obsidian,
                    policy_catalog=live_policy_catalog,
                )
            except ArticleArchiveError:
                return _redirect_rag("manifest-corrupt", tab="staged")
            archive_full = bool(outcome.get("archive_full"))
            if not archive_full and outcome["saved"] <= 0:
                return _redirect_rag("upload-empty", tab="staged")
            return _redirect_rag(
                "upload-archive-full" if archive_full else "uploaded",
                tab="staged",
                saved=outcome["saved"],
                skipped=outcome["skipped"],
            )

        dest_tab = target_layer if target_layer in VALID_RAG_TABS else safe_req_tab
        entries, unpack_errors, unsafe_zip = await asyncio.to_thread(
            unpack_asset_upload_entries,
            uploads,
        )
        if unsafe_zip:
            return _redirect_rag("upload-unsafe-zip", tab=dest_tab)
        if not entries:
            return _redirect_rag("upload-empty", tab=dest_tab)

        skipped_count = len(unpack_errors)
        prepared_uploads: list[tuple[str, str, Path | None]] = []
        prepared_corpus_uploads: list[tuple[str, str, str]] = []
        seen_paths: set[Path] = set()
        seen_preset_ids: set[str] = set()
        staged_fallback_uploads: list[tuple[str, bytes]] = []

        for hint_dir, leaf_name, raw_bytes in entries:
            if not raw_bytes or b"\x00" in raw_bytes:
                skipped_count += 1
                continue
            try:
                decoded = raw_bytes.decode("utf-8-sig")
            except UnicodeDecodeError:
                skipped_count += 1
                continue
            if not decoded.strip():
                skipped_count += 1
                continue

            eff_layer = (
                classify_markdown_asset_layer(hint_dir, leaf_name, decoded)
                if target_layer == "auto"
                else target_layer
            )
            target_path: Path | None = None
            if eff_layer in {"tier2", "background"}:
                prefix = "0." if eff_layer == "tier2" else "9."
                candidate_name = (
                    leaf_name
                    if leaf_name.startswith(prefix) and leaf_name.lower().endswith(".md")
                    else ""
                )
                val_c = await asyncio.to_thread(
                    validate_corpus_markdown,
                    decoded,
                    filename=candidate_name,
                    prefix=prefix,
                )
                if not val_c.ok:
                    skipped_count += 1
                    continue
                if candidate_name:
                    target_name = candidate_name
                else:
                    clean_title = re.sub(r'[/\\:*?"<>|\x00-\x1f\x7f]+', " ", val_c.title).strip(" .")[:60]
                    target_name = f"{prefix} {clean_title or 'doc'}.md"
                root = dynamic_corpus_dir.resolve()
                candidate = root / target_name
                if candidate.parent == root:
                    target_path = candidate
                decoded = val_c.normalized_markdown
            elif eff_layer == "presets":
                if dynamic_presets_dir is None:
                    skipped_count += 1
                    continue
                val_p = await asyncio.to_thread(
                    validate_preset_markdown,
                    decoded,
                    expected_preset_id="",
                    policy_catalog=live_policy_catalog,
                )
                if not val_p.ok:
                    skipped_count += 1
                    continue
                # Preset writes retire older files with the same ID, even if the title changed.
                if val_p.preset_id in seen_preset_ids:
                    return _redirect_rag("upload-conflict", tab=dest_tab)
                seen_preset_ids.add(val_p.preset_id)
                prepared_uploads.append((eff_layer, decoded, None))
                continue
            elif eff_layer == "templates":
                val_t = await asyncio.to_thread(validate_template_markdown, decoded, allow_overwrite=True)
                if val_t.ok:
                    target_path = templates_dir.resolve() / f"{val_t.template_id}.md"
            elif eff_layer == "filters":
                val_f = await asyncio.to_thread(validate_filter_rule_markdown, decoded, allow_overwrite=True)
                if val_f.ok:
                    target_path = filters_dir.resolve() / f"{val_f.rule_id}.md"
            elif eff_layer == "prompts":
                val_pr = await asyncio.to_thread(validate_prompt_markdown, decoded, allow_overwrite=True)
                if val_pr.ok:
                    target_path = prompts_dir.resolve() / f"{val_pr.prompt_id}.md"
            elif eff_layer == "policies":
                val_po = await asyncio.to_thread(validate_policy_markdown, decoded, allow_overwrite=True)
                if val_po.ok:
                    target_path = policies_dir.resolve() / f"{val_po.policy_id}.md"
            else:
                staged_fallback_uploads.append((leaf_name, raw_bytes))
                continue

            if target_path is None:
                skipped_count += 1
                continue
            if target_path in seen_paths:
                return _redirect_rag("upload-conflict", tab=dest_tab)
            seen_paths.add(target_path)
            if eff_layer in {"tier2", "background"}:
                prepared_corpus_uploads.append((eff_layer, target_path.name, decoded))
            else:
                prepared_uploads.append((eff_layer, decoded, target_path))

        saved_count = 0
        touched_tier2 = False
        touched_presets = False
        touched_templates = False
        touched_filters = False
        touched_prompts = False
        touched_policies = False
        staged_res: dict[str, Any] | None = None
        if prepared_corpus_uploads:
            corpus_manager = _rag_promotion_manager_from_request(request, store)

            def save_staged_fallbacks() -> bool:
                nonlocal staged_res
                if not staged_fallback_uploads:
                    return True
                staged_res = save_uploaded_markdown_files(
                    staged_dir,
                    staged_fallback_uploads,
                    clean_obsidian=clean_obsidian,
                    policy_catalog=live_policy_catalog,
                    reject_duplicate_targets=True,
                )
                return not bool(staged_res.get("conflict"))

            try:
                corpus_paths = await asyncio.to_thread(
                    corpus_manager.import_corpus_documents,
                    [(filename, content) for _, filename, content in prepared_corpus_uploads],
                    before_create=save_staged_fallbacks,
                )
            except ArticleArchiveError:
                return _redirect_rag("manifest-corrupt", tab=dest_tab)
            except FileExistsError:
                return _redirect_rag("upload-conflict", tab=dest_tab)
            except OSError:
                skipped_count += len(prepared_corpus_uploads)
            else:
                if corpus_paths is None:
                    return _redirect_rag("upload-conflict", tab=dest_tab)
                saved_count += len(corpus_paths)
                touched_tier2 = any(layer == "tier2" for layer, _, _ in prepared_corpus_uploads)
            if staged_res is not None:
                saved_count += int(staged_res.get("saved", 0))
                skipped_count += int(staged_res.get("skipped", 0))

        if staged_fallback_uploads and not prepared_corpus_uploads:
            try:
                staged_res = await asyncio.to_thread(
                    save_uploaded_markdown_files,
                    staged_dir,
                    staged_fallback_uploads,
                    clean_obsidian=clean_obsidian,
                    policy_catalog=live_policy_catalog,
                    reject_duplicate_targets=True,
                )
            except ArticleArchiveError:
                return _redirect_rag("manifest-corrupt", tab=dest_tab)
            if staged_res.get("conflict"):
                return _redirect_rag("upload-conflict", tab=dest_tab)
            saved_count += int(staged_res.get("saved", 0))
            skipped_count += int(staged_res.get("skipped", 0))

        for eff_layer, decoded, target_path in prepared_uploads:
            if eff_layer == "presets":
                assert dynamic_presets_dir is not None
                async with preset_publish_lock:
                    eff_sp, eff_dp = resolve_active_presets_dirs(corpus_dir, dynamic_presets_dir)
                    try:
                        cur_catalog = await asyncio.to_thread(
                            PresetCatalog.from_corpus_dirs,
                            eff_sp,
                            eff_dp,
                        )
                    except Exception:
                        cur_catalog = PresetCatalog([])
                    val_p = await asyncio.to_thread(
                        validate_preset_for_create_or_import,
                        decoded,
                        catalog=cur_catalog,
                        allow_existing_id=True,
                        policy_catalog=live_policy_catalog,
                    )
                    if not val_p.ok:
                        skipped_count += 1
                        continue
                    snap = await asyncio.to_thread(
                        snapshot_dynamic_preset_files,
                        dynamic_presets_dir,
                        val_p.preset_id,
                    )
                    written_p: Path | None = None
                    try:
                        written_p = await asyncio.to_thread(
                            compat_dashboard.write_dynamic_preset,
                            dynamic_presets_dir,
                            preset_id=val_p.preset_id,
                            title=val_p.title,
                            aliases=val_p.aliases,
                            applicability=val_p.applicability,
                            body=val_p.body,
                        )
                        await asyncio.to_thread(PresetCatalog.from_corpus_dirs, eff_sp, eff_dp)
                    except (ValueError, OSError):
                        try:
                            await asyncio.to_thread(
                                restore_dynamic_preset_files,
                                dynamic_presets_dir,
                                val_p.preset_id,
                                snap,
                                written_p,
                            )
                        except OSError:
                            pass
                        skipped_count += 1
                        continue
                    saved_count += 1
                    touched_presets = True
            elif eff_layer == "templates":
                async with templates_lock:
                    ok_t, _, _ = await asyncio.to_thread(
                        save_template_markdown,
                        templates_dir,
                        decoded,
                        allow_overwrite=True,
                    )
                if not ok_t:
                    skipped_count += 1
                    continue
                saved_count += 1
                touched_templates = True
            elif eff_layer == "filters":
                async with filters_lock:
                    await asyncio.to_thread(
                        ensure_filters_dir_initialized,
                        filters_dir,
                        seed_assets_dir=seed_assets_dir,
                    )
                    ok_f, _, _ = await asyncio.to_thread(
                        save_filter_rule_markdown,
                        filters_dir,
                        decoded,
                        allow_overwrite=True,
                    )
                if not ok_f:
                    skipped_count += 1
                    continue
                saved_count += 1
                touched_filters = True
            elif eff_layer == "prompts":
                async with prompts_lock:
                    ok_pr, _, _ = await asyncio.to_thread(
                        save_prompt_markdown,
                        prompts_dir,
                        decoded,
                        allow_overwrite=True,
                    )
                if not ok_pr:
                    skipped_count += 1
                    continue
                saved_count += 1
                touched_prompts = True
            elif eff_layer == "policies":
                async with policies_lock:
                    ok_po, _, _ = await asyncio.to_thread(
                        save_policy_markdown,
                        policies_dir,
                        decoded,
                        allow_overwrite=True,
                    )
                if not ok_po:
                    skipped_count += 1
                    continue
                saved_count += 1
                touched_policies = True

        responder = _responder_from_request(request)
        if responder is not None:
            if touched_presets and hasattr(responder, "reload_presets"):
                await asyncio.to_thread(responder.reload_presets)
            if touched_templates and hasattr(responder, "reload_templates"):
                await asyncio.to_thread(responder.reload_templates)
            if touched_filters and hasattr(responder, "reload_filter_rules"):
                await asyncio.to_thread(responder.reload_filter_rules)
            if touched_prompts and hasattr(responder, "reload_prompts"):
                await asyncio.to_thread(responder.reload_prompts)
            if touched_policies and hasattr(responder, "reload_policies"):
                await asyncio.to_thread(responder.reload_policies)
        if touched_tier2:
            _rag_promotion_manager_from_request(request, store).trigger_index_rebuild(reason=f"import:{principal.username}")

        archive_full = bool(staged_res and staged_res.get("archive_full"))
        if saved_count <= 0:
            return _redirect_rag("upload-archive-full" if archive_full else "upload-empty", tab=dest_tab)

        log_info(
            "rag",
            "assets.imported",
            f"管理员批量导入 {saved_count} 个 Markdown 资产（target_layer={target_layer}，跳过 {skipped_count}）",
            flow_stage="知识与规则 → 批量导入资产",
            detail={
                "operator": principal.username,
                "target_layer": target_layer,
                "saved": saved_count,
                "skipped": skipped_count,
                "touched_tier2": touched_tier2,
                "touched_presets": touched_presets,
                "touched_templates": touched_templates,
                "touched_filters": touched_filters,
                "touched_prompts": touched_prompts,
                "touched_policies": touched_policies,
            },
            store=store,
        )
        result = "imported-rebuild" if touched_tier2 else "imported"
        return _redirect_rag(
            "upload-archive-full" if archive_full else result,
            tab=dest_tab,
            saved=saved_count,
            skipped=skipped_count,
        )
