from __future__ import annotations

from fastapi import APIRouter
from .dashboard_page_support import (
    CLEAR_HISTORY_CONFIRM_PHRASE,
    PresetLlmFn,
    _MAX_REPLY_MULTIPART_BYTES,
    _MAX_STAFF_FEEDBACK_MULTIPART_BYTES,
    _find_stylesheet_path,
    _load_stylesheet,
    _font_candidates,
)
from .db import DEFAULT_FEEDBACK_EXPORT_LIMIT
from .media import MAX_IMAGE_BYTES
from .dashboard_scripts import (
    _ADMIN_ALLOWLIST_SCRIPT,
    _ADMIN_SCRIPT_SHA256,
    _EVAL_PROGRESS_SCRIPT,
    _EVAL_SCRIPT_SHA256,
    _SOFT_NAV_SCRIPT,
    _SOFT_NAV_SCRIPT_SHA256,
    _THEME_SWITCH_SCRIPT,
)
from .dashboard_admin_views import (
    _LIBRARIAN_RESULT_NOTICES,
    _admin_notice_from_params,
)
from .dashboard_librarian_script import (
    _LIBRARIAN_SCRIPT_SHA256,
    _LIBRARIAN_TABS_SCRIPT,
)
from .dashboard_security import (
    _LoginRateLimiter,
    _split_session_cookie,
)
from .dashboard_route_helpers import (
    _auto_scan_preset_draft_sync,
    _rag_notice_from_params,
)
from .dashboard_request_utils import (
    _eval_cases_path_from_request,
    _read_form,
)
from .dashboard_shell import _librarian_reply_mode
from .dashboard_uploads import (
    _parse_librarian_reply_submission,
    _parse_multipart_body,
    _read_multipart_uploads,
)
from .asset_restore import (
    restore_backup_asset_targets as _restore_backup_asset_targets,
    write_validated_backup_assets as _write_validated_backup_assets,
    stage_asset_restore,
)
from . import dashboard_backup
from .shared import env_bool
from .preset_workflow import generate_preset_proposal
import os
import time
from .dashboard_rag import save_edited_preset_markdown
from .eval_schema import validate_eval_cases
from .presets import write_dynamic_preset
from .dashboard_routes_auth import register_routes as _register_auth
from .dashboard_routes_auth_pages import register_routes as _register_auth_pages
from .dashboard_routes_librarian import register_routes as _register_librarian
from .dashboard_routes_triage import register_routes as _register_triage
from .dashboard_routes_replies import register_routes as _register_replies
from .dashboard_routes_case_actions import register_routes as _register_case_actions
from .dashboard_routes_inbox_actions import register_routes as _register_inbox_actions
from .dashboard_routes_admin import register_routes as _register_admin
from .dashboard_routes_flow import register_routes as _register_flow
from .dashboard_routes_rag_library import register_routes as _register_rag_library
from .dashboard_routes_rag_actions import register_routes as _register_rag_actions
from .dashboard_routes_rag_editors import register_routes as _register_rag_editors
from .dashboard_routes_rag_templates import register_routes as _register_rag_templates
from .dashboard_routes_rag_filters import register_routes as _register_rag_filters
from .dashboard_routes_rag_policies import register_routes as _register_rag_policies
from .dashboard_routes_monitor_learned import register_routes as _register_monitor_learned
from .dashboard_routes_logs import register_routes as _register_logs
from .dashboard_routes_announcements import register_routes as _register_announcements
from .dashboard_routes_staff_feedback import register_routes as _register_staff_feedback
from .dashboard_routes_users import register_routes as _register_users
from .dashboard_routes_presets import register_routes as _register_presets
from .dashboard_routes_eval import register_routes as _register_eval
from .dashboard_routes_models import register_routes as _register_models

__all__ = (
    "CLEAR_HISTORY_CONFIRM_PHRASE",
    "DEFAULT_FEEDBACK_EXPORT_LIMIT",
    "MAX_IMAGE_BYTES",
    "create_dashboard_router",
    "dashboard_backup",
    "generate_preset_proposal",
    "router",
    "save_edited_preset_markdown",
    "stage_asset_restore",
    "write_dynamic_preset",
)

def create_dashboard_router(
    *,
    admin_password: str = "",
    librarian_password: str = "",
    public_origin: str = "",
    sso_enabled: bool = False,
    preset_generator_llm_fn: PresetLlmFn | None = None,
    preset_auditor_llm_fn: PresetLlmFn | None = None,
) -> APIRouter:
    router = APIRouter()
    support = _register_auth(
        router,
        admin_password=admin_password,
        librarian_password=librarian_password,
        public_origin=public_origin,
        sso_enabled=sso_enabled,
    )
    _register_auth_pages(
        router,
        _auth=support._auth,
        _clear_sso=support._clear_sso,
        _login_success=support._login_success,
        password_change_rate_limiter=support.password_change_rate_limiter,
        settings=support.settings,
        sso_enabled=sso_enabled,
    )
    _register_librarian(
        router,
        _auth=support._auth,
        _auto_scan_authorized=support._auto_scan_authorized,
        preset_generator_llm_fn=preset_generator_llm_fn,
        settings=support.settings,
    )
    _request_history_epoch = _register_triage(
        router,
        _auth=support._auth,
        preset_generator_llm_fn=preset_generator_llm_fn,
        settings=support.settings,
    )
    _register_replies(
        router,
        _auth=support._auth,
        _auto_scan_authorized=support._auto_scan_authorized,
        preset_generator_llm_fn=preset_generator_llm_fn,
        settings=support.settings,
    )
    _reschedule_detached_batch = _register_case_actions(
        router,
        _auth=support._auth,
        _request_history_epoch=_request_history_epoch,
        settings=support.settings,
    )
    _register_inbox_actions(
        router,
        _auth=support._auth,
        _reschedule_detached_batch=_reschedule_detached_batch,
        settings=support.settings,
    )
    _register_admin(
        router,
        _auth=support._auth,
        filters_lock=support.filters_lock,
        policies_lock=support.policies_lock,
        preset_publish_lock=support.preset_publish_lock,
        prompts_lock=support.prompts_lock,
        settings=support.settings,
        templates_lock=support.templates_lock,
    )
    _register_flow(router, _auth=support._auth)
    _register_rag_library(
        router,
        _auth=support._auth,
        filters_lock=support.filters_lock,
        policies_lock=support.policies_lock,
        preset_publish_lock=support.preset_publish_lock,
        prompts_lock=support.prompts_lock,
        settings=support.settings,
        templates_lock=support.templates_lock,
    )
    _register_rag_actions(
        router,
        _auth=support._auth,
        preset_generator_llm_fn=preset_generator_llm_fn,
        settings=support.settings,
    )
    _register_rag_editors(router, _auth=support._auth, settings=support.settings)
    _register_rag_templates(
        router,
        _auth=support._auth,
        preset_publish_lock=support.preset_publish_lock,
        settings=support.settings,
        templates_lock=support.templates_lock,
    )
    _register_rag_filters(router, _auth=support._auth, filters_lock=support.filters_lock, settings=support.settings)
    _register_rag_policies(
        router,
        _auth=support._auth,
        policies_lock=support.policies_lock,
        prompts_lock=support.prompts_lock,
        settings=support.settings,
    )
    _register_monitor_learned(
        router,
        _auth=support._auth,
        preset_publish_lock=support.preset_publish_lock,
        settings=support.settings,
        templates_lock=support.templates_lock,
    )
    _register_logs(router, _auth=support._auth, settings=support.settings)
    _register_announcements(router, _auth=support._auth, settings=support.settings)
    _register_staff_feedback(
        router,
        _auth=support._auth,
        settings=support.settings,
        staff_feedback_rate_limiter=support.staff_feedback_rate_limiter,
        staff_feedback_read_key=support.staff_feedback_read_key,
    )
    _register_users(router, _auth=support._auth, settings=support.settings, sso_enabled=sso_enabled)
    _register_presets(
        router,
        _auth=support._auth,
        preset_auditor_llm_fn=preset_auditor_llm_fn,
        preset_publish_lock=support.preset_publish_lock,
        settings=support.settings,
    )
    _model_registry_and_router_from_request = _register_eval(router, _auth=support._auth, settings=support.settings)
    _register_models(
        router,
        _auth=support._auth,
        _model_registry_and_router_from_request=_model_registry_and_router_from_request,
        settings=support.settings,
    )
    return router


router = create_dashboard_router(
    admin_password=os.environ.get("SUPPORT_DASHBOARD_ADMIN_PASSWORD", ""),
    librarian_password=os.environ.get("SUPPORT_DASHBOARD_LIBRARIAN_PASSWORD", ""),
    public_origin=os.environ.get("SUPPORT_DASHBOARD_PUBLIC_ORIGIN", ""),
    sso_enabled=env_bool("SUPPORT_DASHBOARD_SSO_ENABLED"),
)
