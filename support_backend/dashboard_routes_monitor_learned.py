"""Register dashboard routes for monitor learned in declaration order."""

from __future__ import annotations

from .monitor import (
    AI_DEEP_SERVICE_KEYS,
    BUILTIN_SERVICE_KEYS,
    SERVICE_SPECS_BY_KEY,
)
from typing import Any
from .learned_rules import (
    EDITABLE_BUILTIN_TEMPLATE_IDS,
    build_preset_alias_owner_map,
    parse_target_key,
)
from fastapi.responses import (
    JSONResponse,
    RedirectResponse,
    Response,
)
from .dashboard_monitor import (
    MONITOR_EXTRA_CSS,
    MONITOR_SCRIPT,
    render_admin_monitor_page,
)
from .auth import (
    PERM_REVIEW_PRESET,
    PERM_VIEW_WORKBENCH,
)
from .presets import (
    PresetCatalog,
    restore_dynamic_preset_files,
    snapshot_dynamic_preset_files,
)
from fastapi import Request
from .templates import (
    SYSTEM_TEMPLATE_MAP,
    TemplateCatalog,
    reset_system_template_to_default,
    write_template_file,
)
from .db import SupportStore
from .dashboard_learned import LEARNED_RESULT_NOTICES as _LEARNED_RESULT_NOTICES
from .dashboard_page_support import (
    _MAX_SQLITE_INTEGER,
    _current_path_from_request,
    _theme_from_request,
)
from .dashboard_csp import (
    _MONITOR_SECURITY_HEADERS,
    _SECURITY_HEADERS,
)
from .dashboard_request_utils import (
    _active_filter_rule_catalog,
    _active_policy_catalog,
    _active_preset_catalog,
    _csrf_valid,
    _extra_asset_paths_from_request,
    _rag_paths_from_request,
    _site_branding_from_request,
    _templates_dir_active_for_presets,
)
from .dashboard_shell import (
    _clear_login_announce_cookie,
    _librarian_announcement_state,
    _open_case_counts,
    _page_frame,
    _response,
    _staff_feedback_badge_count,
)
from .dashboard_admin_views import _compact_page_head
from .dashboard_route_helpers import (
    _monitor_from_request,
    _monitor_notice_from_params,
    _redirect_monitor,
)
from .dashboard_security import (
    _plain_error,
    _responder_from_request,
    _store_from_request,
)
import asyncio
from .preset_workflow import preset_pii_and_oneoff_guardrails
from urllib.parse import quote
from .assets_migration import resolve_active_presets_dirs

def register_routes(router, dependencies):
    from . import dashboard as compat_dashboard

    _auth = dependencies['_auth']
    preset_publish_lock = dependencies['preset_publish_lock']
    router = dependencies['router']
    settings = dependencies['settings']
    templates_lock = dependencies['templates_lock']

    @router.get("/dashboard/admin/monitor")
    async def admin_monitor_page(request: Request) -> Response:
        principal, error = await _auth(request, any_permissions=(PERM_VIEW_WORKBENCH,))
        if error is not None or principal is None:
            return error or _plain_error(403, "permission denied")
        monitor = _monitor_from_request(request)
        if monitor is None:
            return _plain_error(503, "dashboard data unavailable")
        payload = await asyncio.to_thread(monitor.get_dashboard_payload)
        filter_mode = (
            "abnormal"
            if request.query_params.get("filter", "").strip().lower() == "abnormal"
            else "all"
        )
        notice, notice_kind = _monitor_notice_from_params(request.query_params)
        main = (
            _compact_page_head(
                title="API 与服务运行监控",
            )
            + render_admin_monitor_page(
                payload,
                notice=notice,
                notice_kind=notice_kind,
                filter_mode=filter_mode,
                can_probe=principal.is_admin,
            )
        )
        store_for_monitor = _store_from_request(request)
        ann_status, auto_open_ann, clear_ann_cookie = _librarian_announcement_state(
            request, principal, store_for_monitor
        )
        resp = _response(
            _page_frame(
                principal=principal,
                active="monitor",
                main=main,
                footer="服务监控",
                script=MONITOR_SCRIPT,
                extra_css=MONITOR_EXTRA_CSS,
                theme=_theme_from_request(request),
                current_path=_current_path_from_request(request, default="/dashboard/admin/monitor"),
                open_case_counts=_open_case_counts(store_for_monitor, principal),
                staff_feedback_badge_count=_staff_feedback_badge_count(principal, store_for_monitor),
                announcement_status=ann_status,
                auto_open_announcements=auto_open_ann,
                site_branding=_site_branding_from_request(request, store_for_monitor),
            ),
            headers=_MONITOR_SECURITY_HEADERS,
        )
        if clear_ann_cookie:
            _clear_login_announce_cookie(resp)
        return resp

    @router.post("/dashboard/admin/monitor/probe")
    async def admin_monitor_probe(request: Request) -> Response:
        _, error = await _auth(request, require_admin=True)
        if error is not None:
            return error
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await compat_dashboard._read_form(request, max_bytes=4096)
        if form is None:
            return _plain_error(400, "invalid form")
        monitor = _monitor_from_request(request)
        if monitor is None:
            return _plain_error(503, "dashboard data unavailable")

        service_key = form.get("service_key", "all").strip()
        mode = "deep" if form.get("mode", "light").strip().lower() == "deep" else "light"
        filter_mode = "abnormal" if form.get("filter", "").strip().lower() == "abnormal" else ""

        try:
            if service_key == "all":
                results = await monitor.probe_all(mode=mode)
                has_issue = any(item.get("status") in {"down", "degraded"} for item in results)
                return _redirect_monitor(
                    "probed-warn" if has_issue else "probed-all",
                    mode=mode,
                    filter_mode=filter_mode,
                )
            if service_key == "ai_all":
                results = await monitor.probe_all(mode="deep", service_keys=AI_DEEP_SERVICE_KEYS)
                has_issue = any(item.get("status") in {"down", "degraded"} for item in results)
                return _redirect_monitor(
                    "probed-warn" if has_issue else "probed-ai",
                    mode="deep",
                    filter_mode=filter_mode,
                )
            if service_key not in BUILTIN_SERVICE_KEYS:
                return _redirect_monitor("invalid-service", filter_mode=filter_mode)
            spec = SERVICE_SPECS_BY_KEY[service_key]
            effective_mode = mode if spec.supports_deep else "light"
            item = await monitor.probe_one(service_key, mode=effective_mode)
            has_issue = item.get("status") in {"down", "degraded"}
            return _redirect_monitor(
                "probed-warn" if has_issue else "probed-one",
                service_key=service_key,
                mode=effective_mode,
                filter_mode=filter_mode,
            )
        except Exception:
            return _redirect_monitor("probe-failed", service_key=service_key, mode=mode, filter_mode=filter_mode)

    @router.get("/dashboard/admin/monitor/status")
    async def admin_monitor_status(request: Request) -> Response:
        _, error = await _auth(request, any_permissions=(PERM_VIEW_WORKBENCH,))
        if error is not None:
            return error
        monitor = _monitor_from_request(request)
        if monitor is None:
            return _plain_error(503, "dashboard data unavailable")
        payload = await asyncio.to_thread(monitor.get_dashboard_payload)
        return JSONResponse(payload, headers=_SECURITY_HEADERS)

    def _redirect_learned(return_query: str, result: str) -> RedirectResponse:
        tab_val = "active"
        status_val = "all"
        target_val = ""
        has_status = False
        for part in (return_query or "").split("&"):
            if "=" not in part:
                continue
            k, v = part.split("=", 1)
            k = k.strip().lower()
            v = v.strip()
            if k == "tab" and v in {"active", "learned"}:
                tab_val = v
            elif k == "view" and v in {"by_template", "list"}:
                tab_val = "active" if v == "by_template" else "learned"
            elif k == "status" and v in {"candidate", "active", "revoked", "denylisted", "all"}:
                status_val = v
                has_status = True
            elif k == "target" and ":" in v and len(v) <= 80:
                try:
                    tk, tid = parse_target_key(v)
                    target_val = f"{tk}:{tid}"
                except ValueError:
                    pass
        if not has_status:
            status_val = "all" if tab_val == "active" else "candidate"
        params = [f"tab={tab_val}", f"status={status_val}"]
        if target_val:
            params.append(f"target={quote(target_val, safe=':')}")
        params.append(f"result={result}")
        return RedirectResponse(
            f"/dashboard/presets?{'&'.join(params)}",
            status_code=303,
            headers=_SECURITY_HEADERS,
        )

    @router.get("/dashboard/admin/learned-rules")
    async def admin_learned_rules_page(request: Request) -> Response:
        principal, error = await _auth(request, required_permission=PERM_REVIEW_PRESET)
        if error is not None or principal is None:
            return error or _plain_error(403, "review permission required")
        raw_view = (request.query_params.get("view") or "by_template").strip().lower()
        target_tab = "active" if raw_view == "by_template" else "learned"
        default_status = "all" if target_tab == "active" else "candidate"
        raw_status = (request.query_params.get("status") or default_status).strip().lower()
        status_val = (
            raw_status
            if raw_status in {"candidate", "active", "revoked", "denylisted", "all"}
            else default_status
        )
        params = [f"tab={target_tab}", f"status={status_val}"]
        raw_target = (request.query_params.get("target") or "").strip()
        if raw_target:
            try:
                tk, tid = parse_target_key(raw_target)
                params.append(f"target={quote(f'{tk}:{tid}', safe=':')}")
            except ValueError:
                pass
        raw_result = (request.query_params.get("result") or "").strip().lower()
        if raw_result in _LEARNED_RESULT_NOTICES:
            params.append(f"result={raw_result}")
        return RedirectResponse(
            f"/dashboard/presets?{'&'.join(params)}",
            status_code=303,
            headers=_SECURITY_HEADERS,
        )

    @router.post("/dashboard/admin/learned-rules/templates/edit")
    async def edit_learned_template_route(request: Request) -> Response:
        principal, error = await _auth(request, required_permission=PERM_REVIEW_PRESET)
        if error is not None or principal is None:
            return error or _plain_error(403, "review permission required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await compat_dashboard._read_form(request, max_bytes=32768)
        if form is None:
            return _plain_error(400, "invalid form")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")
        ret_query = form.get("return_query", "").strip()
        try:
            target_kind, target_id = parse_target_key(form.get("target_key", ""))
        except ValueError:
            return _redirect_learned(ret_query, "invalid")

        body = form.get("body", "").replace("\r\n", "\n").strip()
        if not body:
            return _redirect_learned(ret_query, "invalid")
        if len(body.encode("utf-8")) > 1800:
            return _redirect_learned(ret_query, "tpl-too-long")

        responder = _responder_from_request(request)
        if target_kind in EDITABLE_BUILTIN_TEMPLATE_IDS:
            templates_dir, _, _ = _extra_asset_paths_from_request(request, store)
            if _templates_dir_active_for_presets(request, templates_dir):
                async with templates_lock:
                    cur_tpl_cat = await asyncio.to_thread(TemplateCatalog.from_dir, templates_dir)
                    existing_tpl = cur_tpl_cat.get(target_kind)
                    spec = SYSTEM_TEMPLATE_MAP.get(target_kind)
                    title = (
                        existing_tpl.title
                        if existing_tpl is not None
                        else (spec.title if spec is not None else target_kind)
                    )
                    description = (
                        existing_tpl.description
                        if existing_tpl is not None
                        else (spec.description if spec is not None else "")
                    )
                    try:
                        await asyncio.to_thread(
                            write_template_file,
                            templates_dir,
                            template_id=target_kind,
                            title=title,
                            body=body,
                            slot=target_kind,
                            required=True,
                            enabled=True,
                            description=description,
                        )
                    except ValueError:
                        return _redirect_learned(ret_query, "invalid")
                    if responder is not None and hasattr(responder, "reload_templates"):
                        await asyncio.to_thread(responder.reload_templates)
            try:
                await asyncio.to_thread(
                    store.set_builtin_template_override,
                    target_kind,
                    body,
                    operator_username=principal.username,
                )
            except ValueError:
                return _redirect_learned(ret_query, "invalid")
            if responder is not None and hasattr(responder, "reload_builtin_templates"):
                await asyncio.to_thread(responder.reload_builtin_templates)
            return _redirect_learned(ret_query, "tpl-saved")

        if target_kind == "preset":
            async with preset_publish_lock:
                preset_catalog = getattr(responder, "preset_catalog", None) if responder is not None else None
                existing = preset_catalog.get_by_id(target_id) if preset_catalog is not None else None
                if existing is None:
                    return _redirect_learned(ret_query, "missing-preset")
                corpus_dir, _, dynamic_dir, _, _, _ = _rag_paths_from_request(request, store)
                if dynamic_dir is None:
                    return _redirect_learned(ret_query, "tpl-no-dir")
                title = form.get("title", "").strip() or existing.title
                applicability = form.get("applicability", "").strip()
                raw_aliases = form.get("aliases", "")
                aliases = [
                    line.strip()
                    for line in raw_aliases.replace("\r\n", "\n").split("\n")
                    if line.strip()
                ]
                guardrail_reasons = await asyncio.to_thread(
                    preset_pii_and_oneoff_guardrails,
                    title=title,
                    aliases=aliases,
                    applicability=applicability,
                    body=body,
                    policy_catalog=_active_policy_catalog(request, store),
                )
                if guardrail_reasons:
                    return _redirect_learned(ret_query, "tpl-guardrail")
                try:
                    snapshot = await asyncio.to_thread(
                        snapshot_dynamic_preset_files,
                        dynamic_dir,
                        existing.preset_id,
                    )
                except OSError:
                    return _redirect_learned(ret_query, "write-error")
                written_path: Path | None = None
                try:
                    written_path = await asyncio.to_thread(
                        compat_dashboard.write_dynamic_preset,
                        dynamic_dir,
                        preset_id=existing.preset_id,
                        title=title,
                        aliases=aliases,
                        applicability=applicability,
                        body=body,
                    )
                    eff_sp, eff_dp = resolve_active_presets_dirs(corpus_dir, dynamic_dir)
                    await asyncio.to_thread(PresetCatalog.from_corpus_dirs, eff_sp, eff_dp)
                    if responder is not None and hasattr(responder, "reload_presets"):
                        await asyncio.to_thread(responder.reload_presets)
                except (ValueError, OSError) as exc:
                    try:
                        await asyncio.to_thread(
                            restore_dynamic_preset_files,
                            dynamic_dir,
                            existing.preset_id,
                            snapshot,
                            written_path,
                        )
                    except OSError:
                        pass
                    return _redirect_learned(
                        ret_query,
                        "conflict" if isinstance(exc, ValueError) else "write-error",
                    )
                return _redirect_learned(ret_query, "tpl-saved")

        return _redirect_learned(ret_query, "invalid")

    @router.post("/dashboard/admin/learned-rules/templates/reset")
    async def reset_learned_template_route(request: Request) -> Response:
        principal, error = await _auth(request, required_permission=PERM_REVIEW_PRESET)
        if error is not None or principal is None:
            return error or _plain_error(403, "review permission required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await compat_dashboard._read_form(request, max_bytes=4096)
        if form is None:
            return _plain_error(400, "invalid form")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")
        ret_query = form.get("return_query", "").strip()
        try:
            target_kind, _ = parse_target_key(form.get("target_key", ""))
        except ValueError:
            return _redirect_learned(ret_query, "invalid")
        if target_kind not in EDITABLE_BUILTIN_TEMPLATE_IDS:
            return _redirect_learned(ret_query, "invalid")
        responder = _responder_from_request(request)
        templates_dir, _, _ = _extra_asset_paths_from_request(request, store)
        if _templates_dir_active_for_presets(request, templates_dir):
            async with templates_lock:
                await asyncio.to_thread(
                    reset_system_template_to_default,
                    templates_dir,
                    target_kind,
                )
                if responder is not None and hasattr(responder, "reload_templates"):
                    await asyncio.to_thread(responder.reload_templates)
        await asyncio.to_thread(store.reset_builtin_template_override, target_kind)
        if responder is not None and hasattr(responder, "reload_builtin_templates"):
            await asyncio.to_thread(responder.reload_builtin_templates)
        return _redirect_learned(ret_query, "tpl-reset")

    def _learned_rule_write_guard_kwargs(request: Request, store: SupportStore, target_kind: str) -> dict[str, Any]:
        kwargs: dict[str, Any] = {"policy_catalog": _active_policy_catalog(request, store)}
        if target_kind == "onsite":
            responder = _responder_from_request(request)
            pipeline = getattr(request.app.state, "support_pipeline", None)
            kwargs.update(
                existing_preset_aliases=build_preset_alias_owner_map(_active_preset_catalog(request)),
                gray_enroll_keyword=getattr(responder, "gray_enroll_keyword", "")
                or getattr(pipeline, "gray_enroll_keyword", ""),
                filter_rule_catalog=_active_filter_rule_catalog(request, store),
            )
        return kwargs

    @router.post("/dashboard/admin/learned-rules/create")
    async def create_learned_rule_route(request: Request) -> Response:
        principal, error = await _auth(request, required_permission=PERM_REVIEW_PRESET)
        if error is not None or principal is None:
            return error or _plain_error(403, "review permission required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await compat_dashboard._read_form(request, max_bytes=8192)
        if form is None:
            return _plain_error(400, "invalid form")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")
        ret_query = form.get("return_query", "").strip()
        try:
            target_kind, target_id = parse_target_key(form.get("target_key", ""))
        except ValueError:
            return _redirect_learned(ret_query, "invalid")
        responder = _responder_from_request(request)
        preset_catalog = getattr(responder, "preset_catalog", None) if responder is not None else None
        if target_kind == "preset" and preset_catalog is not None and preset_catalog.get_by_id(target_id) is None:
            return _redirect_learned(ret_query, "missing-preset")
        match_type = form.get("match_type", "exact").strip().lower()
        pattern = form.get("pattern", "").strip()
        try:
            await asyncio.to_thread(
                store.create_manual_learned_rule,
                target_kind=target_kind,
                target_id=target_id,
                match_type=match_type,
                pattern=pattern,
                operator_username=principal.username,
                **_learned_rule_write_guard_kwargs(request, store, target_kind),
            )
        except ValueError as exc:
            if str(exc) == "private_pattern":
                return _redirect_learned(ret_query, "private-pattern")
            if "duplicate_pattern" in str(exc):
                return _redirect_learned(ret_query, "conflict")
            return _redirect_learned(ret_query, "invalid")
        if responder is not None and hasattr(responder, "reload_learned_rules"):
            await asyncio.to_thread(responder.reload_learned_rules)
        return _redirect_learned(ret_query, "created")

    @router.post("/dashboard/admin/learned-rules/{rule_id}/approve")
    async def approve_learned_rule_route(request: Request, rule_id: int) -> Response:
        principal, error = await _auth(request, required_permission=PERM_REVIEW_PRESET)
        if error is not None or principal is None:
            return error or _plain_error(403, "review permission required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await compat_dashboard._read_form(request, max_bytes=8192)
        if form is None:
            return _plain_error(400, "invalid form")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")
        ret_query = form.get("return_query", "").strip() or f"status={form.get('return_status', 'candidate').strip()}"
        if rule_id < 1 or rule_id > _MAX_SQLITE_INTEGER:
            return _redirect_learned(ret_query, "invalid")
        raw_target_key = form.get("target_key", "").strip()
        new_target_kind: str | None = None
        new_target_id: str | None = None
        if raw_target_key:
            try:
                new_target_kind, new_target_id = parse_target_key(raw_target_key)
            except ValueError:
                return _redirect_learned(ret_query, "invalid")
        responder = _responder_from_request(request)
        preset_catalog = getattr(responder, "preset_catalog", None) if responder is not None else None
        existing = await asyncio.to_thread(store.get_learned_rule, rule_id)
        if existing is None:
            return _redirect_learned(ret_query, "not-found")
        eff_kind = new_target_kind or existing.target_kind
        eff_tid = new_target_id or existing.target_id
        if eff_kind == "preset" and preset_catalog is not None and preset_catalog.get_by_id(eff_tid) is None:
            return _redirect_learned(ret_query, "missing-preset")
        match_type = form.get("match_type", "").strip().lower() or None
        pattern = form.get("normalized_pattern", "").strip() or None
        try:
            updated = await asyncio.to_thread(
                store.approve_learned_rule,
                rule_id,
                operator_username=principal.username,
                match_type=match_type,
                normalized_pattern=pattern,
                target_kind=new_target_kind,
                target_id=new_target_id,
                **_learned_rule_write_guard_kwargs(request, store, eff_kind),
            )
        except ValueError as exc:
            if str(exc) == "private_pattern":
                return _redirect_learned(ret_query, "private-pattern")
            if "duplicate_pattern" in str(exc):
                return _redirect_learned(ret_query, "conflict")
            return _redirect_learned(ret_query, "invalid")
        if updated is None:
            return _redirect_learned(ret_query, "not-found")
        if responder is not None and hasattr(responder, "reload_learned_rules"):
            await asyncio.to_thread(responder.reload_learned_rules)
        return _redirect_learned(ret_query, "approved")

    @router.post("/dashboard/admin/learned-rules/{rule_id}/reject")
    async def reject_learned_rule_route(request: Request, rule_id: int) -> Response:
        principal, error = await _auth(request, required_permission=PERM_REVIEW_PRESET)
        if error is not None or principal is None:
            return error or _plain_error(403, "review permission required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await compat_dashboard._read_form(request, max_bytes=4096)
        if form is None:
            return _plain_error(400, "invalid form")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")
        ret_query = form.get("return_query", "").strip() or f"status={form.get('return_status', 'candidate').strip()}"
        if rule_id < 1 or rule_id > _MAX_SQLITE_INTEGER:
            return _redirect_learned(ret_query, "invalid")
        updated = await asyncio.to_thread(
            store.set_learned_rule_status,
            rule_id,
            status="denylisted",
            operator_username=principal.username,
            reason="manual_reject",
        )
        if updated is None:
            return _redirect_learned(ret_query, "not-found")
        responder = _responder_from_request(request)
        if responder is not None and hasattr(responder, "reload_learned_rules"):
            await asyncio.to_thread(responder.reload_learned_rules)
        return _redirect_learned(ret_query, "rejected")

    @router.post("/dashboard/admin/learned-rules/{rule_id}/revoke")
    async def revoke_learned_rule_route(request: Request, rule_id: int) -> Response:
        principal, error = await _auth(request, required_permission=PERM_REVIEW_PRESET)
        if error is not None or principal is None:
            return error or _plain_error(403, "review permission required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await compat_dashboard._read_form(request, max_bytes=4096)
        if form is None:
            return _plain_error(400, "invalid form")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")
        ret_query = form.get("return_query", "").strip() or f"status={form.get('return_status', 'active').strip()}"
        if rule_id < 1 or rule_id > _MAX_SQLITE_INTEGER:
            return _redirect_learned(ret_query, "invalid")
        updated = await asyncio.to_thread(
            store.set_learned_rule_status,
            rule_id,
            status="revoked",
            operator_username=principal.username,
            reason="manual_revoke",
        )
        if updated is None:
            return _redirect_learned(ret_query, "not-found")
        responder = _responder_from_request(request)
        if responder is not None and hasattr(responder, "reload_learned_rules"):
            await asyncio.to_thread(responder.reload_learned_rules)
        return _redirect_learned(ret_query, "revoked")
