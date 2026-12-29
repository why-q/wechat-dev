"""Register dashboard routes for models in declaration order."""

from __future__ import annotations

from .model_config import (
    CANONICAL_SLOTS,
    SLOT_RAG_EMBEDDING,
)
from .dashboard_models import (
    CUSTOM_PROVIDER_SENTINEL,
    MODELS_EXTRA_CSS,
    render_models_config_page,
)
from fastapi.responses import (
    HTMLResponse,
    RedirectResponse,
    Response,
)
from fastapi import Request
from .llm_client import UnifiedModelRouter
from .dashboard_page_support import (
    _LOGGER,
    _MAX_FORM_BYTES,
    _MAX_RICH_FORM_BYTES,
    _current_path_from_request,
    _theme_from_request,
)
from .dashboard_csp import (
    _PAGE_SECURITY_HEADERS,
    _SECURITY_HEADERS,
)
from .dashboard_request_utils import (
    _csrf_valid,
    _rag_paths_from_request,
    _read_form_multidict,
    _site_branding_from_request,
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
import asyncio
from .runtime_logs import log_info
from urllib.parse import quote

def register_routes(router, dependencies):
    from . import dashboard as compat_dashboard

    _auth = dependencies['_auth']
    _model_registry_and_router_from_request = dependencies['_model_registry_and_router_from_request']
    router = dependencies['router']
    settings = dependencies['settings']

    def _redirect_models(result: str, *, msg: str = "", editor: tuple[str, str] | None = None) -> RedirectResponse:
        params = [f"result={quote(result, safe='-_')}"]
        if editor:
            params.append(f"{editor[0]}={quote(editor[1][:64], safe='')}")
        if msg:
            params.append(f"msg={quote(msg[:200], safe='')}")
        return RedirectResponse(
            "/dashboard/admin/models?" + "&".join(params),
            status_code=303,
            headers=_SECURITY_HEADERS,
        )

    def _models_notice(result: str, msg: str = "") -> tuple[str, str]:
        mapping: dict[str, tuple[str, str]] = {
            "slots-saved": ("业务槽位主备组合已写入 models.json 并立即热生效。", "success"),
            "model-saved": ("模型配置已保存至 models.json 并立即热生效。", "success"),
            "model-provider-saved": ("自定义提供商与模型配置已同时保存至 models.json 并立即热生效。", "success"),
            "model-deleted": ("模型已删除，关联槽位已自动清理。", "success"),
            "provider-saved": ("提供商配置已保存（密钥以 0600 权限受限落盘，永不明文回显）。", "success"),
            "provider-deleted": ("提供商已删除。", "success"),
            "error": (msg or "保存失败，请检查表单字段与引用关系。", "error"),
        }
        if result in mapping:
            text, kind = mapping[result]
            if msg and result != "error":
                return f"{text}（{msg}）", kind
            return text, kind
        return "", "info"

    @router.get("/dashboard/admin/models", response_class=HTMLResponse)
    async def admin_models_page(request: Request) -> Response:
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "administrator access required")
        reg, _ = _model_registry_and_router_from_request(request)
        cfg = await asyncio.to_thread(reg.get_config)
        edit_provider = (request.query_params.get("edit_provider") or "").strip()
        edit_model = (request.query_params.get("edit_model") or "").strip()
        open_provider_editor = (request.query_params.get("new_provider") or "").strip().lower() in {"1", "true", "yes"}
        open_model_editor = (request.query_params.get("new_model") or "").strip().lower() in {"1", "true", "yes"}
        result_code = (request.query_params.get("result") or "").strip()
        result_msg = (request.query_params.get("msg") or "").strip()[:200]
        notice, notice_kind = _models_notice(result_code, result_msg)
        main_html = render_models_config_page(
            config=cfg,
            config_path=str(reg.config_path),
            edit_provider_id=edit_provider,
            edit_model_id=edit_model,
            open_provider_editor=open_provider_editor,
            open_model_editor=open_model_editor,
            edit_slot=request.query_params.get("edit_slot", ""),
            notice=notice,
            notice_kind=notice_kind,
            current_username=principal.username,
        )
        return _response(
            _page_frame(
                principal=principal,
                active="models",
                main=main_html,
                footer="模型配置",
                extra_css=MODELS_EXTRA_CSS,
                theme=_theme_from_request(request),
                current_path=_current_path_from_request(request, default="/dashboard/admin/models"),
                open_case_counts=_open_case_counts(_store_from_request(request)),
                staff_feedback_badge_count=_staff_feedback_badge_count(principal, _store_from_request(request)),
                site_branding=_site_branding_from_request(request, _store_from_request(request)),
            ),
            headers=_PAGE_SECURITY_HEADERS,
        )

    async def _maybe_activate_tier2_knowledge(
        request: Request, router_obj: UnifiedModelRouter
    ) -> None:
        responder = _responder_from_request(request)
        if responder is None or getattr(responder, "knowledge_responder", None) is not None:
            return
        if not getattr(responder, "tier2_enabled", True):
            return
        reload_fn = getattr(responder, "reload_knowledge_index", None)
        if not callable(reload_fn):
            return
        if not await asyncio.to_thread(router_obj.is_slot_ready, SLOT_RAG_EMBEDDING):
            return
        store = _store_from_request(request)
        _, _, _, active_index_dir, _, _ = _rag_paths_from_request(request, store)
        if active_index_dir is None or not (active_index_dir / "docstore.json").is_file():
            return
        try:
            await asyncio.to_thread(reload_fn, active_index_dir)
        except Exception as exc:
            _LOGGER.warning("Tier 2 knowledge hot-activation failed: reason=%s", type(exc).__name__)

    @router.post("/dashboard/admin/models/slots")
    async def admin_models_save_slots(request: Request) -> Response:
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "administrator access required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await compat_dashboard._read_form(request, max_bytes=_MAX_RICH_FORM_BYTES, max_fields=64)
        if form is None:
            return _plain_error(400, "invalid form")
        raw_slots: dict[str, dict[str, Any]] = {}
        for slot_name in CANONICAL_SLOTS:
            primary = form.get(f"slot_{slot_name}_primary")
            if primary is None:
                continue
            primary = primary.strip()
            fb1 = form.get(f"slot_{slot_name}_fallback1", "").strip()
            fb2 = form.get(f"slot_{slot_name}_fallback2", "").strip()
            fallbacks = [x for x in (fb1, fb2) if x and x != primary]
            raw_slots[slot_name] = {"primary": primary, "fallbacks": fallbacks}
        if not raw_slots:
            return _plain_error(400, "invalid form")
        reg, router_obj = _model_registry_and_router_from_request(request)
        current_slots = (await asyncio.to_thread(reg.get_config)).slots
        for slot_name, raw_slot in raw_slots.items():
            current_slot = current_slots.get(slot_name)
            if current_slot is not None:
                raw_slot["fallbacks"].extend(current_slot.fallbacks[2:])
        try:
            await asyncio.to_thread(reg.update_slots, raw_slots)
        except Exception as exc:
            editor = ("edit_slot", next(iter(raw_slots))) if len(raw_slots) == 1 else None
            return _redirect_models("error", msg=str(exc) if isinstance(exc, ValueError) else "", editor=editor)
        await _maybe_activate_tier2_knowledge(request, router_obj)
        log_info(
            "models",
            "models.updated",
            "管理员更新模型槽位路由配置并热生效",
            flow_stage="模型配置 → 热更新生效",
            detail={"target": "slots", "operator": principal.username},
            store=_store_from_request(request),
        )
        return _redirect_models("slots-saved")

    @router.post("/dashboard/admin/models/model/save")
    async def admin_models_save_model(request: Request) -> Response:
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "administrator access required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await _read_form_multidict(request, max_bytes=_MAX_RICH_FORM_BYTES, max_fields=48)
        if form is None:
            return _plain_error(400, "invalid form")
        reg, router_obj = _model_registry_and_router_from_request(request)

        def _first(key: str, default: str = "") -> str:
            vals = form.get(key)
            return vals[0].strip() if vals else default

        def _first_raw(key: str, default: str = "") -> str:
            vals = form.get(key)
            return vals[0] if vals else default

        edit_id = _first("edit_id")
        editor = ("edit_model", edit_id) if edit_id else ("new_model", "1")
        caps = [c.strip().lower() for c in form.get("cap", []) if c.strip()]
        enabled = _first("enabled", "") in ("1", "true", "on", "yes")
        provider_id = _first("provider_id")
        raw_model = {
            "id": _first("id"),
            "name": _first("name") or _first("id") or _first("model_name"),
            "provider_id": provider_id,
            "model_name": _first("model_name"),
            "capabilities": caps or ["chat"],
            "reasoning_effort": _first("reasoning_effort", "default") or "default",
            "reasoning_style": _first("reasoning_style", "openai_reasoning_effort") or "openai_reasoning_effort",
            "timeout_seconds": _first("timeout_seconds") or None,
            "temperature": _first("temperature") or None,
            "enabled": enabled,
        }

        cp_id = _first("custom_provider_id")
        cp_name = _first("custom_provider_name")
        cp_protocol = _first("custom_provider_protocol", "openai_chat").lower() or "openai_chat"
        cp_base_url = _first("custom_provider_base_url")
        cp_api_key_raw = _first_raw("custom_provider_api_key")
        cp_timeout = _first("custom_provider_timeout_seconds")
        cp_max_conc = _first("custom_provider_max_concurrency")
        has_custom_input = any(
            (cp_id, cp_name, cp_base_url, cp_api_key_raw.strip(), cp_timeout, cp_max_conc)
        )

        if provider_id == CUSTOM_PROVIDER_SENTINEL or (not provider_id and has_custom_input):
            provider_raw = {
                "id": cp_id,
                "name": cp_name,
                "protocol": cp_protocol,
                "base_url": cp_base_url,
                "api_key": cp_api_key_raw,
                "default_timeout_seconds": cp_timeout or None,
                "max_concurrency": cp_max_conc or None,
                "enabled": True,
            }
            try:
                saved_cfg = await asyncio.to_thread(
                    reg.upsert_model_with_custom_provider,
                    provider_raw=provider_raw,
                    model_raw=raw_model,
                )
            except ValueError as exc:
                return _redirect_models("error", msg=str(exc), editor=editor)
            except Exception:
                return _redirect_models("error", editor=editor)
            await _maybe_activate_tier2_knowledge(request, router_obj)
            saved_model = saved_cfg.models[-1] if saved_cfg.models else None
            saved_model_id = saved_model.id if saved_model else raw_model["id"]
            saved_provider_id = saved_model.provider_id if saved_model else cp_id
            log_info(
                "models",
                "models.updated",
                f"管理员保存自定义提供商 {saved_provider_id} 与模型 {saved_model_id} 并热生效",
                flow_stage="模型配置 → 热更新生效",
                detail={
                    "target": "model_with_provider",
                    "model_id": saved_model_id,
                    "provider_id": saved_provider_id,
                    "protocol": cp_protocol,
                    "operator": principal.username,
                },
                store=_store_from_request(request),
            )
            return _redirect_models("model-provider-saved")

        if has_custom_input:
            return _redirect_models(
                "error",
                msg="若要使用自定义提供商，请将「所属提供商」切换为「+ 自定义新提供商」，或清空下方自定义提供商字段。",
                editor=editor,
            )

        try:
            saved_cfg = await asyncio.to_thread(reg.upsert_model, raw_model)
        except ValueError as exc:
            return _redirect_models("error", msg=str(exc), editor=editor)
        except Exception:
            return _redirect_models("error", editor=editor)
        await _maybe_activate_tier2_knowledge(request, router_obj)
        saved_model_id = saved_cfg.models[-1].id if saved_cfg.models else raw_model["id"]
        log_info(
            "models",
            "models.updated",
            f"管理员保存模型配置 {saved_model_id} 并热生效",
            flow_stage="模型配置 → 热更新生效",
            detail={
                "target": "model",
                "model_id": saved_model_id,
                "provider_id": raw_model["provider_id"],
                "operator": principal.username,
            },
            store=_store_from_request(request),
        )
        return _redirect_models("model-saved")

    @router.post("/dashboard/admin/models/model/delete")
    async def admin_models_delete_model(request: Request) -> Response:
        _, error = await _auth(request, require_admin=True)
        if error is not None:
            return error
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await compat_dashboard._read_form(request, max_bytes=_MAX_FORM_BYTES, max_fields=8)
        if form is None:
            return _plain_error(400, "invalid form")
        reg, _ = _model_registry_and_router_from_request(request)
        try:
            await asyncio.to_thread(reg.delete_model, form.get("model_id", "").strip())
        except ValueError as exc:
            return _redirect_models("error", msg=str(exc))
        except Exception:
            return _redirect_models("error")
        return _redirect_models("model-deleted")

    @router.post("/dashboard/admin/models/provider/save")
    async def admin_models_save_provider(request: Request) -> Response:
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "administrator access required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await compat_dashboard._read_form(request, max_bytes=_MAX_RICH_FORM_BYTES, max_fields=16)
        if form is None:
            return _plain_error(400, "invalid form")
        reg, router_obj = _model_registry_and_router_from_request(request)
        provider_id_clean = form.get("id", "").strip()
        edit_id = form.get("edit_id", "").strip()
        editor = ("edit_provider", edit_id) if edit_id else ("new_provider", "1")
        protocol = form.get("protocol", "openai_chat").strip().lower()
        try:
            timeout_raw = form.get("default_timeout_seconds", "").strip()
            max_conc_raw = form.get("max_concurrency", "").strip()
            if timeout_raw:
                try:
                    default_timeout = float(timeout_raw)
                except ValueError:
                    raise ValueError("默认超时秒数无效") from None
            else:
                default_timeout = 3.0 if protocol == "systemone" else 20.0
            if max_conc_raw:
                try:
                    max_concurrency: int | None = int(max_conc_raw)
                except ValueError:
                    raise ValueError("最大并发数必须为整数") from None
            else:
                max_concurrency = None
            enabled = form.get("enabled", "").strip().lower() in ("1", "true", "on", "yes")
            saved_cfg = await asyncio.to_thread(
                reg.upsert_provider,
                provider_id=provider_id_clean,
                name=form.get("name", "").strip(),
                protocol=protocol,
                base_url=form.get("base_url", "").strip(),
                api_key=form.get("api_key", ""),
                default_timeout_seconds=default_timeout,
                max_concurrency=max_concurrency,
                enabled=enabled,
            )
        except ValueError as exc:
            err_msg = str(exc)
            if err_msg == "changing provider base_url or protocol requires re-entering api_key":
                err_msg = "修改提供商的 Base URL 域名/端口或接入协议时，请重新填写 API Key（安全保护：防止原密钥发往新地址）。"
            return _redirect_models("error", msg=err_msg, editor=editor)
        except Exception:
            return _redirect_models("error", editor=editor)
        await _maybe_activate_tier2_knowledge(request, router_obj)
        saved_provider_id = (
            provider_id_clean
            or (saved_cfg.providers[-1].id if saved_cfg.providers else "")
        )
        log_info(
            "models",
            "models.updated",
            f"管理员保存模型服务商 {saved_provider_id} 并热生效",
            flow_stage="模型配置 → 热更新生效",
            detail={
                "target": "provider",
                "provider_id": saved_provider_id,
                "protocol": protocol,
                "operator": principal.username,
            },
            store=_store_from_request(request),
        )
        return _redirect_models("provider-saved")

    @router.post("/dashboard/admin/models/provider/delete")
    async def admin_models_delete_provider(request: Request) -> Response:
        _, error = await _auth(request, require_admin=True)
        if error is not None:
            return error
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await compat_dashboard._read_form(request, max_bytes=_MAX_FORM_BYTES, max_fields=8)
        if form is None:
            return _plain_error(400, "invalid form")
        reg, _ = _model_registry_and_router_from_request(request)
        try:
            await asyncio.to_thread(reg.delete_provider, form.get("provider_id", "").strip())
        except ValueError as exc:
            return _redirect_models("error", msg=str(exc))
        except Exception:
            return _redirect_models("error")
        return _redirect_models("provider-deleted")

    @router.post("/dashboard/admin/models/probe", response_class=HTMLResponse)
    async def admin_models_probe(request: Request) -> Response:
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "administrator access required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await compat_dashboard._read_form(request, max_bytes=_MAX_FORM_BYTES, max_fields=8)
        if form is None:
            return _plain_error(400, "invalid form")
        reg, router_obj = _model_registry_and_router_from_request(request)
        model_id = form.get("model_id", "").strip()
        probe_res = await asyncio.to_thread(router_obj.probe_model, model_id)
        cfg = await asyncio.to_thread(reg.get_config)
        main_html = render_models_config_page(
            config=cfg,
            config_path=str(reg.config_path),
            probe_result=probe_res,
            current_username=principal.username,
        )
        return _response(
            _page_frame(
                principal=principal,
                active="models",
                main=main_html,
                footer="模型配置",
                extra_css=MODELS_EXTRA_CSS,
                theme=_theme_from_request(request),
                current_path="/dashboard/admin/models",
                open_case_counts=_open_case_counts(_store_from_request(request)),
                staff_feedback_badge_count=_staff_feedback_badge_count(principal, _store_from_request(request)),
                site_branding=_site_branding_from_request(request, _store_from_request(request)),
            ),
            headers=_PAGE_SECURITY_HEADERS,
        )
