"""Register dashboard routes for presets in declaration order."""

from __future__ import annotations

from fastapi import APIRouter

from .preset_workflow import (
    DETERMINISTIC_AUDIT_SUGGESTION,
    MAX_REVISION_NOTE_CHARS,
    audit_preset_for_publish,
    deterministic_preset_guardrails,
)
from .learned_rules import (
    EDITABLE_BUILTIN_TEMPLATE_IDS,
    build_target_template_registry,
    parse_target_key,
)
from .filter_rules import FilterRuleCatalog
from .auth import (
    PERM_DRAFT_PRESET,
    PERM_REVIEW_PRESET,
)
from .presets import (
    PresetCatalog,
    restore_dynamic_preset_files,
    snapshot_dynamic_preset_files,
)
from fastapi import Request
from fastapi.responses import Response
from collections.abc import Sequence
from .templates import TemplateCatalog
from frontend.dashboard_learned import (
    LEARNED_EXTRA_CSS as _LEARNED_EXTRA_CSS,
    LEARNED_RESULT_NOTICES as _LEARNED_RESULT_NOTICES,
    render_learned_rules_page,
)
from .dashboard_page_support import (
    _MAX_RICH_FORM_BYTES,
    _MAX_SQLITE_INTEGER,
    _VALID_PRESET_TABS,
    _current_path_from_request,
    _theme_from_request,
)
from .dashboard_csp import _PAGE_SECURITY_HEADERS
from frontend.dashboard_admin_views import _PRESET_RESULT_NOTICES
from frontend.dashboard_controls import _compact_page_head
from .dashboard_request_utils import (
    _active_policy_catalog,
    _active_preset_catalog,
    _active_prompt_catalog,
    _csrf_valid,
    _dynamic_presets_dir,
    _extra_asset_paths_from_request,
    _filter_supported_kwargs,
    _rag_paths_from_request,
    _read_form_multidict,
    _redirect_admin,
    _redirect_presets,
    _resolve_preset_llm_fn,
    _site_branding_from_request,
    _templates_dir_active_for_presets,
    _valid_identifier,
)
from .dashboard_page_data import (
    _clear_login_announce_cookie,
    _librarian_announcement_state,
    _open_case_counts,
    _staff_feedback_badge_count,
)
from frontend.dashboard_shell import _page_frame
from .dashboard_csp import _response
from .dashboard_route_helpers import (
    _parse_optional_log_int,
    _preset_draft_unchanged,
)
from .dashboard_security import (
    _plain_error,
    _responder_from_request,
    _store_from_request,
)
import asyncio
import math
from .runtime_logs import log_info
from frontend.dashboard_pages import render_presets_review_page
from .assets_migration import resolve_active_presets_dirs

from typing import Any
from collections.abc import Mapping
from pathlib import Path

def register_routes(router: APIRouter, *, _auth, preset_auditor_llm_fn, preset_publish_lock, settings):
    from . import dashboard as compat_dashboard


    @router.get("/dashboard/presets")
    async def presets_review_page(request: Request) -> Response:
        principal, error = await _auth(
            request,
            any_permissions=(PERM_REVIEW_PRESET, PERM_DRAFT_PRESET),
        )
        if error is not None or principal is None:
            return error or _plain_error(403, "permission denied")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")

        can_review = principal.has_permission(PERM_REVIEW_PRESET)
        default_tab = "active" if can_review or (not principal.is_admin and principal.department != "circulation") else "draft"
        tab = request.query_params.get("tab", default_tab).strip().lower()
        valid_tabs = _VALID_PRESET_TABS | ({"learned"} if can_review else set())
        if tab not in valid_tabs:
            tab = default_tab
        can_view_drafts = principal.is_admin or principal.department == "circulation"
        if not can_view_drafts and tab in ("draft", "published", "rejected", "learned"):
            return _plain_error(403, "permission denied")
        drafts = (
            store.list_preset_drafts(status=tab, limit=100)
            if tab in ("draft", "published", "rejected")
            else []
        )
        raw_status_counts = store.count_preset_drafts_by_status() if can_view_drafts else {}
        status_counts = {
            s: max(0, int(raw_status_counts.get(s, 0)))
            for s in ("draft", "published", "rejected")
        }
        catalog = _active_preset_catalog(request)
        result_key = request.query_params.get("result", "").strip().lower()
        if tab in ("active", "learned") and result_key in _LEARNED_RESULT_NOTICES:
            notice, notice_kind = _LEARNED_RESULT_NOTICES[result_key]
        else:
            notice, notice_kind = _PRESET_RESULT_NOTICES.get(result_key, ("", "info"))
        notice_title = ""
        notice_details: list[str] = []
        if result_key == "published":
            notice_title = "AI 终审通过并已发布"
        elif result_key == "ai-rejected":
            notice_title = "AI 终审未通过"
            req_did = _parse_optional_log_int(request.query_params.get("draft_id"))
            target_draft: Mapping[str, Any] | None = None
            if req_did is not None:
                for d_item in drafts:
                    if int(d_item.get("draft_id") or 0) == req_did:
                        target_draft = d_item
                        break
            if target_draft is None:
                rejected_drafts = [
                    d_item
                    for d_item in drafts
                    if str(d_item.get("ai_review_status") or "").strip().lower() in ("rejected", "failed")
                ]
                if len(rejected_drafts) == 1:
                    target_draft = rejected_drafts[0]
            if target_draft is not None:
                raw_reasons = target_draft.get("ai_review_reasons")
                if isinstance(raw_reasons, Sequence) and not isinstance(raw_reasons, (str, bytes)):
                    for reason in raw_reasons:
                        clean_r = str(reason or "").strip()
                        if clean_r:
                            notice_details.append(clean_r)
                clean_sug = str(target_draft.get("ai_review_suggestion") or "").strip()
                if clean_sug:
                    notice_details.append(f"修改建议：{clean_sug}")

        learned_candidate_count: int | None = None
        templates_total_count: int | None = None
        active_override_html = ""
        learned_html = ""
        extra_css = ""
        if can_review and can_view_drafts:
            extra_css = _LEARNED_EXTRA_CSS
            summary = await asyncio.to_thread(store.learned_rules_summary)
            learned_candidate_count = int(summary.get("candidate", 0))
            builtin_overrides = dict(await asyncio.to_thread(store.get_builtin_template_overrides))
            templates_dir, filters_dir, _ = _extra_asset_paths_from_request(request, store)
            responder = _responder_from_request(request)
            get_tpl_cat_fn = getattr(responder, "get_template_catalog", None) if responder is not None else None
            tpl_cat = None
            if callable(get_tpl_cat_fn) or _templates_dir_active_for_presets(request, templates_dir):
                tpl_cat = (
                    await asyncio.to_thread(get_tpl_cat_fn)
                    if callable(get_tpl_cat_fn)
                    else await asyncio.to_thread(TemplateCatalog.from_dir, templates_dir)
                )
                if tpl_cat is not None:
                    for tid in EDITABLE_BUILTIN_TEMPLATE_IDS:
                        tdoc = tpl_cat.get(tid)
                        if tdoc is None:
                            continue
                        if tdoc.is_modified_from_default:
                            builtin_overrides[tid] = tdoc.body
                        elif templates_dir.is_dir():
                            builtin_overrides.pop(tid, None)
            get_filter_cat_fn = getattr(responder, "get_filter_rule_catalog", None) if responder is not None else None
            filter_cat = None
            if callable(get_filter_cat_fn):
                filter_cat = await asyncio.to_thread(get_filter_cat_fn)
            elif filters_dir.is_dir():
                filter_cat = await asyncio.to_thread(FilterRuleCatalog.from_dir, filters_dir)
            templates = build_target_template_registry(
                catalog,
                builtin_overrides=builtin_overrides,
                template_catalog=tpl_cat if templates_dir.is_dir() else None,
                filter_rule_catalog=filter_cat,
            )
            templates_total_count = len(templates)
            if tab in ("active", "learned"):
                default_status = "all" if tab == "active" else "candidate"
                raw_status = (request.query_params.get("status") or default_status).strip().lower()
                active_status = (
                    raw_status
                    if raw_status in {"candidate", "active", "revoked", "denylisted", "all"}
                    else default_status
                )
                raw_target = (request.query_params.get("target") or "").strip()
                target_kind_filter: str | None = None
                target_id_filter: str | None = None
                selected_target_key = ""
                if raw_target:
                    try:
                        tk, tid = parse_target_key(raw_target)
                        target_kind_filter = tk
                        target_id_filter = tid
                        selected_target_key = f"{tk}:{tid}"
                    except ValueError:
                        pass
                query_status = None if active_status == "all" else active_status
                rules = await asyncio.to_thread(
                    store.list_learned_rules,
                    status=query_status,
                    target_kind=target_kind_filter,
                    target_id=target_id_filter,
                    limit=400,
                )
                learned_notice = (notice, notice_kind) if notice else None
                rendered_lexicon = render_learned_rules_page(
                    rules=rules,
                    templates=templates,
                    summary=summary,
                    active_status=active_status,
                    active_view="by_template" if tab == "active" else "list",
                    selected_target_key=selected_target_key,
                    notice=learned_notice,
                    base_url="/dashboard/presets",
                    embedded_tab=tab,
                    show_markdown_edit_links=principal.is_admin,
                )
                if tab == "active":
                    active_override_html = rendered_lexicon
                else:
                    learned_html = rendered_lexicon

        main = (
            _compact_page_head(
                title="标准模板与词库",
            )
            + render_presets_review_page(
                drafts,
                catalog.presets,
                active_tab=tab,
                can_review=can_review,
                notice=notice,
                notice_kind=notice_kind,
                notice_title=notice_title,
                notice_details=notice_details,
                status_counts=status_counts,
                learned_candidate_count=learned_candidate_count,
                templates_total_count=templates_total_count,
                active_override_html=active_override_html,
                learned_html=learned_html,
            )
        )
        ann_status, auto_open_ann, clear_ann_cookie = _librarian_announcement_state(
            request, principal, store
        )
        resp = _response(
            _page_frame(
                principal=principal,
                active="presets",
                main=main,
                footer="标准模板与词库",
                extra_css=extra_css,
                theme=_theme_from_request(request),
                current_path=_current_path_from_request(request, default="/dashboard/presets"),
                open_case_counts=_open_case_counts(store, principal),
                staff_feedback_badge_count=_staff_feedback_badge_count(principal, store),
                announcement_status=ann_status,
                auto_open_announcements=auto_open_ann,
                site_branding=_site_branding_from_request(request, store),
            ),
            headers=_PAGE_SECURITY_HEADERS,
        )
        if clear_ann_cookie:
            _clear_login_announce_cookie(resp)
        return resp

    @router.post("/dashboard/presets/drafts/{draft_id}/save")
    async def mutate_preset_draft(request: Request, draft_id: int) -> Response:
        principal, error = await _auth(
            request,
            any_permissions=(PERM_REVIEW_PRESET, PERM_DRAFT_PRESET),
        )
        if error is not None or principal is None:
            return error or _plain_error(403, "permission denied")
        if not principal.is_admin and principal.department != "circulation":
            return _plain_error(403, "permission denied")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await compat_dashboard._read_form(request, max_bytes=_MAX_RICH_FORM_BYTES, max_fields=24)
        if form is None:
            return _plain_error(400, "invalid form")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")
        if draft_id < 1 or draft_id > _MAX_SQLITE_INTEGER:
            return _redirect_presets("invalid", tab="draft")

        intent = form.get("intent", "save").strip().lower()
        if intent not in ("save", "publish", "reject"):
            return _redirect_presets("invalid", tab="draft")
        if intent in ("publish", "reject") and not principal.has_permission(PERM_REVIEW_PRESET):
            return _plain_error(403, "preset review permission required")

        raw_version = form.get("expected_updated_at_epoch")
        expected_updated_at_epoch = None
        if raw_version is not None:
            try:
                expected_updated_at_epoch = float(raw_version)
            except ValueError:
                return _redirect_presets("invalid", tab="draft")
            if not math.isfinite(expected_updated_at_epoch):
                return _redirect_presets("invalid", tab="draft")
        write_failure = "conflict" if expected_updated_at_epoch is not None else "not-found"

        if intent == "reject":
            async with preset_publish_lock:
                rejected = store.reject_preset_draft(
                    draft_id,
                    reviewed_by=principal.username,
                    expected_updated_at_epoch=expected_updated_at_epoch,
                )
            if rejected is None:
                return _redirect_presets(write_failure, tab="draft")
            log_info(
                "preset",
                "preset.rejected",
                f"驳回标准模板草稿 #{draft_id}",
                flow_stage="标准模板 → 草稿驳回",
                detail={
                    "draft_id": draft_id,
                    "preset_id": str(rejected.get("preset_id") or ""),
                    "operator": principal.username,
                },
                store=store,
            )
            return _redirect_presets("rejected", tab="rejected")

        mode = form.get("mode", "create").strip().lower()
        if mode not in ("create", "merge"):
            mode = "create"
        target_preset_id = form.get("target_preset_id", "").strip()
        preset_id = form.get("preset_id", "").strip()
        if mode == "merge" and target_preset_id:
            preset_id = target_preset_id
        title = form.get("title", "").strip()
        raw_aliases = form.get("aliases", "")
        aliases = tuple(line.strip() for line in raw_aliases.splitlines() if line.strip())
        applicability = form.get("applicability", "").strip()
        body = form.get("body", "").strip()
        revision_note = (
            form.get("revision_note", "").replace("\r\n", "\n").replace("\r", "\n").strip()
        )
        if len(revision_note) > MAX_REVISION_NOTE_CHARS:
            return _redirect_presets("invalid", tab="draft")

        async with preset_publish_lock:
            updated = store.update_preset_draft(
                draft_id,
                mode=mode,
                target_preset_id=target_preset_id if mode == "merge" else "",
                preset_id=preset_id,
                title=title,
                aliases=aliases,
                applicability=applicability,
                body=body,
                revision_note=revision_note,
                expected_updated_at_epoch=expected_updated_at_epoch,
            )
        if updated is None:
            return _redirect_presets(write_failure, tab="draft")

        if intent == "save":
            return _redirect_presets("saved", tab="draft")

        catalog = _active_preset_catalog(request)
        effective_auditor_fn = _resolve_preset_llm_fn(request, preset_auditor_llm_fn)
        live_prompt_catalog = _active_prompt_catalog(request, store)
        live_policy_catalog = _active_policy_catalog(request, store)
        audit_extra = _filter_supported_kwargs(
            audit_preset_for_publish,
            {"prompt_catalog": live_prompt_catalog, "policy_catalog": live_policy_catalog},
        )
        audit = await asyncio.to_thread(
            audit_preset_for_publish,
            mode=mode,
            target_preset_id=target_preset_id if mode == "merge" else "",
            preset_id=preset_id,
            title=title,
            aliases=aliases,
            applicability=applicability,
            body=body,
            catalog=catalog,
            revision_note=revision_note,
            llm_fn=effective_auditor_fn,
            **audit_extra,
        )
        async with preset_publish_lock:
            current = store.get_preset_draft(draft_id)
            if current is None:
                return _redirect_presets("not-found", tab="draft")
            if not _preset_draft_unchanged(current, updated):
                return _redirect_presets("conflict", tab="draft")

            if not audit.passed:
                reviewed = store.set_preset_draft_review(
                    draft_id,
                    ai_review_status="rejected",
                    reasons=audit.reasons,
                    suggestion=audit.suggestion,
                    reviewed_by=principal.username,
                    expected_updated_at_epoch=float(updated["updated_at_epoch"]),
                )
                if reviewed is None:
                    return _redirect_presets("conflict", tab="draft")
                return _redirect_presets("ai-rejected", tab="draft", draft_id=draft_id)

            dynamic_dir = _dynamic_presets_dir(request, store)
            if dynamic_dir is None:
                reviewed = store.set_preset_draft_review(
                    draft_id,
                    ai_review_status="passed",
                    reasons=audit.reasons,
                    suggestion=audit.suggestion,
                    reviewed_by=principal.username,
                    expected_updated_at_epoch=float(updated["updated_at_epoch"]),
                )
                if reviewed is None:
                    return _redirect_presets("conflict", tab="draft")
                return _redirect_presets("no-dir", tab="draft")

            corpus_dir, _, _, _, _, _ = _rag_paths_from_request(request, store)
            eff_static, eff_dynamic = resolve_active_presets_dirs(corpus_dir, dynamic_dir)
            try:
                live_catalog = await asyncio.to_thread(
                    PresetCatalog.from_corpus_dirs,
                    eff_static,
                    eff_dynamic,
                )
            except (ValueError, OSError):
                return _redirect_presets("write-error", tab="draft")

            guardrail_extra = _filter_supported_kwargs(
                deterministic_preset_guardrails,
                {"policy_catalog": live_policy_catalog},
            )
            live_reasons = deterministic_preset_guardrails(
                mode=mode,
                target_preset_id=target_preset_id if mode == "merge" else "",
                preset_id=preset_id,
                title=title,
                aliases=aliases,
                applicability=applicability,
                body=body,
                catalog=live_catalog,
                **guardrail_extra,
            )
            if live_reasons:
                reviewed = store.set_preset_draft_review(
                    draft_id,
                    ai_review_status="rejected",
                    reasons=tuple(live_reasons),
                    suggestion=DETERMINISTIC_AUDIT_SUGGESTION,
                    reviewed_by=principal.username,
                    expected_updated_at_epoch=float(updated["updated_at_epoch"]),
                )
                if reviewed is None:
                    return _redirect_presets("conflict", tab="draft")
                return _redirect_presets("ai-rejected", tab="draft", draft_id=draft_id)

            reviewed = store.set_preset_draft_review(
                draft_id,
                ai_review_status="passed",
                reasons=audit.reasons,
                suggestion=audit.suggestion,
                reviewed_by=principal.username,
                expected_updated_at_epoch=float(updated["updated_at_epoch"]),
            )
            if reviewed is None:
                return _redirect_presets("conflict", tab="draft")

            latest = store.get_preset_draft(draft_id)
            if latest is None:
                return _redirect_presets("not-found", tab="draft")
            if not _preset_draft_unchanged(latest, reviewed):
                return _redirect_presets("conflict", tab="draft")

            snapshot = await asyncio.to_thread(snapshot_dynamic_preset_files, dynamic_dir, preset_id)
            written_path: Path | None = None
            try:
                written_path = await asyncio.to_thread(
                    compat_dashboard.write_dynamic_preset,
                    dynamic_dir,
                    preset_id=preset_id,
                    title=title,
                    aliases=aliases,
                    applicability=applicability,
                    body=body,
                )
            except (OSError, ValueError):
                try:
                    await asyncio.to_thread(
                        restore_dynamic_preset_files,
                        dynamic_dir,
                        preset_id,
                        snapshot,
                        written_path,
                    )
                except OSError:
                    pass
                return _redirect_presets("write-error", tab="draft")

            responder = _responder_from_request(request)
            try:
                await asyncio.to_thread(PresetCatalog.from_corpus_dirs, eff_static, eff_dynamic)
                if responder is not None and hasattr(responder, "reload_presets"):
                    await asyncio.to_thread(responder.reload_presets)
            except (ValueError, OSError) as exc:
                try:
                    await asyncio.to_thread(
                        restore_dynamic_preset_files,
                        dynamic_dir,
                        preset_id,
                        snapshot,
                        written_path,
                    )
                except OSError:
                    pass
                return _redirect_presets(
                    "conflict" if isinstance(exc, ValueError) else "write-error",
                    tab="draft",
                )

            published = store.mark_preset_draft_published(
                draft_id,
                reviewed_by=principal.username,
                expected_updated_at_epoch=float(reviewed["updated_at_epoch"]),
            )
            if published is None:
                try:
                    await asyncio.to_thread(
                        restore_dynamic_preset_files,
                        dynamic_dir,
                        preset_id,
                        snapshot,
                        written_path,
                    )
                except OSError:
                    pass
                if responder is not None and hasattr(responder, "reload_presets"):
                    try:
                        await asyncio.to_thread(responder.reload_presets)
                    except Exception:
                        pass
                return _redirect_presets("conflict", tab="draft")
        log_info(
            "preset",
            "preset.published",
            f"发布标准模板 {preset_id} 并热重载生效",
            flow_stage="标准模板 → 发布热重载",
            detail={
                "draft_id": draft_id,
                "preset_id": preset_id,
                "mode": mode,
                "has_revision_note": bool(revision_note),
                "operator": principal.username,
            },
            store=store,
        )
        return _redirect_presets("published", tab="published")

    async def mutate_allowlist(request: Request, *, operation: str) -> Response:
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "administrator access required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await compat_dashboard._read_form(request)
        if form is None:
            return _plain_error(400, "invalid form")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")

        account_id = form.get("account_id", "").strip()
        reader_id = form.get("reader_id", "").strip()
        if not _valid_identifier(account_id) or not _valid_identifier(reader_id):
            return _redirect_admin("invalid")
        if operation == "remove":
            if form.get("confirm") != "yes":
                return _redirect_admin("invalid")
            removed = store.remove_allowlist(reader_id, account_id=account_id)
            log_info(
                "dashboard",
                "allowlist.updated",
                f"管理员移除动态灰度名单读者（移除 {removed} 条）",
                flow_stage="灰度名单 → 管理员更新",
                detail={
                    "operation": "remove",
                    "account_id": account_id,
                    "reader_id": reader_id,
                    "removed": removed,
                    "operator": principal.username,
                },
                store=store,
            )
            return _redirect_admin("removed" if removed else "not-found")
        added = store.enroll_allowlist(
            account_id=account_id,
            reader_id=reader_id,
            source="admin",
        )
        log_info(
            "dashboard",
            "allowlist.updated",
            "管理员添加动态灰度名单读者" if added else "管理员刷新动态灰度名单读者",
            flow_stage="灰度名单 → 管理员更新",
            detail={
                "operation": "add",
                "account_id": account_id,
                "reader_id": reader_id,
                "added": bool(added),
                "operator": principal.username,
            },
            store=store,
        )
        return _redirect_admin("added" if added else "existing")

    @router.post("/dashboard/admin/allowlist/add")
    async def add_allowlist(request: Request) -> Response:
        return await mutate_allowlist(request, operation="add")

    @router.post("/dashboard/admin/allowlist/remove")
    async def remove_allowlist(request: Request) -> Response:
        return await mutate_allowlist(request, operation="remove")

    @router.post("/dashboard/admin/allowlist/remove-batch")
    async def remove_allowlist_batch(request: Request) -> Response:
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "administrator access required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await _read_form_multidict(request)
        if form is None:
            return _plain_error(400, "invalid form")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")

        confirms = form.get("confirm", [])
        if len(confirms) != 1 or confirms[0] != "yes":
            return _redirect_admin("invalid")
        raw_items = form.get("item", [])
        if not raw_items or len(raw_items) > 200:
            return _redirect_admin("invalid")

        targets: list[tuple[str, str]] = []
        for raw_item in raw_items:
            account_id, sep, reader_id = raw_item.partition("\t")
            account_id = account_id.strip()
            reader_id = reader_id.strip()
            if not sep or not _valid_identifier(account_id) or not _valid_identifier(reader_id):
                return _redirect_admin("invalid")
            targets.append((account_id, reader_id))

        removed_total = 0
        for account_id, reader_id in targets:
            removed_total += store.remove_allowlist(reader_id, account_id=account_id)
        log_info(
            "dashboard",
            "allowlist.updated",
            f"管理员批量移除动态灰度名单（移除 {removed_total} 条）",
            flow_stage="灰度名单 → 管理员更新",
            detail={
                "operation": "remove_batch",
                "requested": len(targets),
                "removed": removed_total,
                "operator": principal.username,
            },
            store=store,
        )
        return _redirect_admin("batch-removed" if removed_total > 0 else "not-found")
