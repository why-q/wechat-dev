"""Server-rendered RBAC librarian, administrator, and preset-review dashboards."""

from __future__ import annotations

import asyncio
import base64
import binascii
from collections import OrderedDict
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import nullcontext
import csv
from dataclasses import dataclass, replace as dataclass_replace
from datetime import datetime, timedelta, timezone
from email.parser import BytesHeaderParser
from email.policy import default as email_default_policy
from functools import lru_cache
import hashlib
import hmac
import inspect
import io
import json
import logging
import math
import os
from pathlib import Path
import quopri
import re
import sqlite3
import stat
import tempfile
import threading
import time
from typing import Any
from urllib.parse import parse_qsl, quote, urlsplit

from fastapi import APIRouter, BackgroundTasks, Request
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
    Response,
)

from . import cas, dashboard_backup
from .articles import ArticleArchiveError
from .asset_restore import (
    acknowledge_corpus_index_rebuild,
    finish_asset_restore,
    request_corpus_index_rebuild,
    mark_asset_restore_rollback,
    restore_backup_asset_targets as _restore_backup_asset_targets,
    stage_asset_restore,
    write_validated_backup_assets as _write_validated_backup_assets,
)
from .assets_migration import (
    resolve_active_eval_cases_path,
    resolve_active_presets_dirs,
    resolve_runtime_root,
)
from .auth import (
    ALL_LIBRARIAN_PERMISSIONS,
    DEFAULT_LIBRARIAN_PERMISSIONS,
    DEPARTMENT_LABELS,
    PERM_CLOSE_CASE,
    PERM_DRAFT_PRESET,
    PERM_REPLY_READER,
    PERM_REVIEW_PRESET,
    PERM_VIEW_WORKBENCH,
    RESERVED_BOOTSTRAP_USERNAMES,
    DashboardPrincipal,
    SSOUsernameError,
    StaffRosterError,
    VerifiedDashboardCredentials,
    generate_session_token,
    hash_session_token,
    normalize_permissions,
    parse_staff_roster,
    valid_password,
    valid_username,
)
from .dashboard_announcements import (
    ANNOUNCEMENT_MODAL_SCRIPT,
    ANNOUNCEMENT_MODAL_SCRIPT_SHA256,
    ANNOUNCEMENT_RESULT_NOTICES,
    VALID_ANNOUNCEMENT_FILTERS,
    render_announcements_page,
    render_librarian_announcement_trigger,
)
from .dashboard_charts import render_admin_overview
from .dashboard_chat import CHAT_CSS, CHAT_DIALOG, CHAT_SCRIPT, CHAT_SCRIPT_SHA256
from .dashboard_controls import ACTION_DIALOG_SCRIPT, action_dialog
from .dashboard_eval import EVAL_EXTRA_CSS, render_eval_workbench
from .dashboard_flow import (
    FLOW_EXTRA_CSS,
    FLOW_FEED_PATH,
    FLOW_PAGE_PATH,
    FLOW_SCRIPT,
    FLOW_SCRIPT_SHA256,
    build_flow_feed_payload,
    render_flow_radar_panel,
)
from .dashboard_inbox import (
    PAGE_SIZE,
    format_inbox_history_payload,
    format_utc8_short,
    normalize_page_size,
    render_inbox,
)
from .dashboard_learned import (
    LEARNED_EXTRA_CSS as _LEARNED_EXTRA_CSS,
    LEARNED_RESULT_NOTICES as _LEARNED_RESULT_NOTICES,
    render_learned_rules_page,
)
from .dashboard_staff_feedback import (
    STAFF_FEEDBACK_RESULT_NOTICES,
    STAFF_FEEDBACK_SCRIPT,
    STAFF_FEEDBACK_SCRIPT_SHA256,
    VALID_STAFF_FEEDBACK_CATEGORIES,
    VALID_STAFF_FEEDBACK_CATEGORY_FILTERS,
    VALID_STAFF_FEEDBACK_STATUSES,
    VALID_STAFF_FEEDBACK_STATUS_FILTERS,
    render_staff_feedback_page,
)
from .learned_rules import (
    EDITABLE_BUILTIN_TEMPLATE_IDS,
    VALID_LEARNED_TARGET_KINDS,
    build_preset_alias_owner_map,
    build_target_template_registry,
    parse_target_key,
    validate_exact_candidate,
)
from .dashboard_librarian import (
    render_librarian_emergency_banners,
    render_librarian_queue_panel,
    render_librarian_workbench,
)
from .dashboard_logs import (
    DEFAULT_LOG_EXPORT_LIMIT,
    LOGS_EXTRA_CSS,
    LOGS_SCRIPT,
    LOG_WINDOW_SECONDS,
    VALID_LOG_EXPORT_FORMATS,
    VALID_LOG_PAGE_SIZES,
    build_log_export_filename,
    format_logs_export,
    render_admin_logs_page,
    serialize_log_item,
)
from .dashboard_models import CUSTOM_PROVIDER_SENTINEL, MODELS_EXTRA_CSS, render_models_config_page
from .dashboard_monitor import (
    MONITOR_EXTRA_CSS,
    MONITOR_SCRIPT,
    render_admin_monitor_page,
)
from .dashboard_pages import (
    render_account_password_page,
    render_admin_users_page,
    render_login_page,
    render_presets_review_page,
    render_staff_department_page,
)
from .dashboard_rag import (
    HIGH_RISK_FILTER_CATEGORIES,
    RAG_DOCS_EXTRA_CSS,
    RAG_DRAWER_SCRIPT,
    VALID_EXPORT_SCOPES,
    VALID_RAG_TABS,
    VALID_UPLOAD_LAYERS,
    FilterEvalUnavailable,
    MarkdownEditConflictError,
    build_assets_export_zip,
    classify_markdown_asset_layer,
    default_corpus_starter_markdown,
    default_filter_rule_starter_markdown,
    default_preset_starter_markdown,
    default_template_starter_markdown,
    delete_staged_markdown_file,
    delete_staged_markdown_files,
    ensure_filters_dir_initialized,
    load_rag_document_inventory,
    markdown_edit_revision,
    read_corpus_markdown_file,
    read_preset_markdown_by_id,
    read_staged_markdown_file,
    render_admin_rag_page,
    render_corpus_markdown_editor_page,
    render_filter_rule_editor_page,
    render_policy_markdown_editor_page,
    render_preset_markdown_editor_page,
    render_prompt_markdown_editor_page,
    render_staged_markdown_editor_page,
    render_template_markdown_editor_page,
    default_policy_starter_markdown,
    default_prompt_starter_markdown,
    run_filter_eval_regression,
    save_edited_preset_markdown,
    save_edited_staged_markdown_file,
    save_uploaded_markdown_files,
    unpack_asset_upload_entries,
    validate_corpus_markdown,
    validate_preset_for_create_or_import,
    validate_preset_markdown,
    validate_staged_markdown,
)
from .db import (
    HistoryClearCleanupPending,
    DEFAULT_FEEDBACK_EXPORT_LIMIT,
    DEFAULT_LOG_DEBUG_RETENTION_SECONDS,
    DEFAULT_LOG_MAX_ROWS,
    DEFAULT_LOG_RETENTION_SECONDS,
    INBOX_FILTER_ALL,
    IgnoreConfirmationRequired,
    LastActiveAdminError,
    StaleIgnoreConfirmation,
    SupportStore,
    normalize_inbox_filter,
)
from .eval_schema import (
    EvalCase,
    EvalFixture,
    EvidenceRef,
    validate_eval_cases,
)
from .eval_workspace import EvalWorkspace, eval_case_bank_lock, eval_seed_cases_path
from .filters import FEEDBACK_RECEIVED_REPLY
from .filter_rules import (
    REQUIRED_SYSTEM_FILTER_RULE_IDS,
    FilterRuleCatalog,
    delete_filter_rule_file,
    reset_filter_rule_to_default,
    save_filter_rule_markdown,
    test_filter_message,
    toggle_filter_rule_enabled,
    validate_filter_rule_markdown,
)
from .knowledge import _is_explicit_file_config_active
from .llm_client import UnifiedModelRouter
from .media import (
    ALLOWED_INBOUND_IMAGE_MIMES,
    MAX_IMAGE_BYTES,
    STAFF_FEEDBACK_MAX_ATTACHMENTS,
    STAFF_FEEDBACK_MAX_TOTAL_BYTES,
    STAFF_FEEDBACK_MAX_VIDEOS,
    MediaValidationError,
    StaffFeedbackMediaStore,
    detect_image_mime,
    detect_video_mime,
    finish_pending_uploads,
    is_safe_staff_feedback_storage_name,
    is_safe_storage_name,
    sanitize_attachment_display_name,
    validate_image_bytes,
)
from .model_config import CANONICAL_SLOTS, SLOT_PRESET_WORKFLOW, SLOT_RAG_EMBEDDING, ModelRegistry
from .monitor import (
    AI_DEEP_SERVICE_KEYS,
    BUILTIN_SERVICE_KEYS,
    SERVICE_SPECS_BY_KEY,
    ServiceMonitor,
)
from .notifications import (
    NOTICE_TOAST_SCRIPT,
    NOTICE_TOAST_SCRIPT_SHA256,
    NOTIFICATION_SCRIPT,
    NOTIFICATION_SCRIPT_SHA256,
    render_notification_sidebar_control,
    render_notification_toast_region,
)
from .policies import (
    REQUIRED_SYSTEM_POLICY_IDS,
    PolicyCatalog,
    SiteBrandingConfig,
    delete_policy_file,
    reset_system_policy_to_default,
    save_policy_markdown,
    validate_policy_markdown,
)
from .preset_workflow import (
    DETERMINISTIC_AUDIT_SUGGESTION,
    MAX_REVISION_NOTE_CHARS,
    audit_preset_for_publish,
    deterministic_preset_guardrails,
    generate_preset_proposal,
    make_preset_llm_fn,
    maybe_scan_preset_draft,
    preset_pii_and_oneoff_guardrails,
)
from .presets import (
    PresetCatalog,
    delete_dynamic_preset,
    restore_dynamic_preset_files,
    snapshot_dynamic_preset_files,
    write_dynamic_preset,
)
from .prompts import (
    BASE_CONTEXT_FILENAME,
    MAX_PROMPT_BODY_CHARS,
    REQUIRED_SYSTEM_PROMPT_IDS,
    PromptCatalog,
    delete_prompt_file,
    reset_system_prompt_to_default,
    save_prompt_markdown,
    validate_prompt_markdown,
)
from .rag_pipeline import RagPromotionManager, VALID_CORPUS_MOVE_TARGETS, VALID_PROMOTE_TARGETS, _lock_corpus_writes
from .responder import UNKNOWN_SCOPE_TEMPLATE_REPLY, VAGUE_COMPLAINT_REPLY
from .runtime_logs import VALID_LOG_LEVELS, log_info, log_warning, normalize_component
from .shared import atomic_write_text, env_bool, escape_html, render_notice_html
from .templates import (
    REQUIRED_SYSTEM_TEMPLATE_IDS,
    SYSTEM_TEMPLATE_MAP,
    TemplateCatalog,
    delete_template_file,
    reset_system_template_to_default,
    save_template_markdown,
    validate_template_markdown,
    write_template_file,
)

from .dashboard_scripts import (
    _ADMIN_ALLOWLIST_SCRIPT,
    _ADMIN_SCRIPT_SHA256,
    _ADMIN_USERS_SCRIPT,
    _EVAL_PROGRESS_SCRIPT,
    _EVAL_SCRIPT_SHA256,
    _SOFT_NAV_SCRIPT,
    _SOFT_NAV_SCRIPT_SHA256,
    _THEME_SCRIPT_SHA256,
    _THEME_SWITCH_SCRIPT,
    _USERS_SCRIPT_SHA256,
)

from .dashboard_librarian_script import (
    _LIBRARIAN_SCRIPT_SHA256,
    _LIBRARIAN_TABS_SCRIPT,
)

from .dashboard_csp import (
    _ADMIN_SECURITY_HEADERS,
    _EVAL_SECURITY_HEADERS,
    _FLOW_SECURITY_HEADERS,
    _LIBRARIAN_SECURITY_HEADERS,
    _LOGS_SCRIPT_SHA256,
    _LOGS_SECURITY_HEADERS,
    _MONITOR_SCRIPT_SHA256,
    _MONITOR_SECURITY_HEADERS,
    _PAGE_SECURITY_HEADERS,
    _RAG_SCRIPT_SHA256,
    _RAG_SECURITY_HEADERS,
    _SECURITY_HEADERS,
    _STAFF_FEEDBACK_SCRIPT_SHA256,
    _STAFF_FEEDBACK_SECURITY_HEADERS,
    _THEME_SECURITY_HEADERS,
    _USERS_SECURITY_HEADERS,
    _csp_headers,
)

from .dashboard_page_support import (
    CLEAR_HISTORY_CONFIRM_PHRASE,
    PresetLlmFn,
    VALID_FEEDBACK_EXPORT_FORMATS,
    _DASHBOARD_ASSET_FILES,
    _DASHBOARD_FONT_FILES,
    _DASHBOARD_FONT_URL,
    _DASHBOARD_SERIF_FONT,
    _DASHBOARD_STYLE_PARTS,
    _DASHBOARD_VERSIONED_SERIF_FONT,
    _DashboardSettings,
    _FAVICON_DATA_URI,
    _FEEDBACK_EXPORT_STATUS_LABELS,
    _FONT_HEADERS,
    _FONT_REVALIDATE_HEADERS,
    _LIBRARIAN_QUEUE_PAGE_KEYS,
    _LOGGER,
    _LOGIN_ANNOUNCE_COOKIE_NAME,
    _LOGIN_ANNOUNCE_TTL_SECONDS,
    _MAX_FORM_BYTES,
    _MAX_IDENTIFIER_LENGTH,
    _MAX_NOTE_LENGTH,
    _MAX_REPLY_IMAGES,
    _MAX_REPLY_MULTIPART_BYTES,
    _MAX_REPLY_UTF8_BYTES,
    _MAX_RICH_FORM_BYTES,
    _MAX_SQLITE_INTEGER,
    _MAX_STAFF_FEEDBACK_MULTIPART_BYTES,
    _MAX_UPLOAD_REQUEST_BYTES,
    _PAGE_SIZE_COOKIE_NAME,
    _SESSION_COOKIE_NAME,
    _SESSION_TTL_SECONDS,
    _SSO_CALLBACK,
    _SSO_COOKIE_NAME,
    _SSO_TTL_SECONDS,
    _STAFF_ACCESS_PATH,
    _STAFF_DEPARTMENT_PATH,
    _STAFF_FEEDBACK_RATE_LIMIT_MAX,
    _STAFF_FEEDBACK_RATE_LIMIT_WINDOW_SECONDS,
    _STU_LOGO_COLOR_URL,
    _STU_LOGO_WHITE_URL,
    _THEME_COOKIE_NAME,
    _THEME_TTL_SECONDS,
    _TRASH_ICON_SVG,
    _UTC8,
    _VALID_LIBRARIAN_VIEWS,
    _VALID_PRESET_TABS,
    _VALID_THEMES,
    _current_path_from_request,
    _find_asset_path,
    _find_font_path,
    _find_stylesheet_path,
    _font_candidates,
    _font_preload_tag,
    _inbox_batch_seqs,
    _inline_css_tag,
    _load_asset_cached,
    _load_font_cached,
    _load_stylesheet,
    _load_stylesheet_cached,
    _minify_css,
    _normalize_theme,
    _page_size_from_request,
    _parse_inbox_page,
    _parse_positive_page,
    _render_brand_logo,
    _reply_reader_event_snapshot,
    _safe_next_path,
    _theme_from_request,
    _theme_meta_tags,
)

from .dashboard_security import (
    _LoginAttempt,
    _LoginRateLimiter,
    _authenticate_principal,
    _awaiting_department,
    _awaiting_permissions,
    _clamp_destination_for_principal,
    _client_ip_from_request,
    _default_home_for_principal,
    _env_session_tag,
    _format_origin,
    _is_path_allowed_for_principal,
    _log_retention_policy_from_request,
    _normalize_https_origin,
    _origin_from_host,
    _plain_error,
    _principal_from_session,
    _responder_from_request,
    _secure_public_request,
    _split_session_cookie,
    _store_from_request,
    _verify_credentials,
    _wants_html_login_redirect,
)

from .dashboard_shell import (
    _NAV_ICONS,
    _SIDEBAR_CLOSE_ICON_SVG,
    _SIDEBAR_COLLAPSE_ICON_SVG,
    _SIDEBAR_EXPAND_ICON_SVG,
    _SIDEBAR_MENU_ICON_SVG,
    _THEME_ICONS,
    _clear_login_announce_cookie,
    _count,
    _dashboard_notification_scope,
    _librarian_announcement_state,
    _librarian_reply_mode,
    _open_case_counts,
    _open_case_counts_from_analytics,
    _page_frame,
    _render_theme_switcher,
    _reply_mode,
    _response,
    _shadow_level_note,
    _staff_feedback_badge_count,
)

from .dashboard_admin_views import (
    _ACCOUNT_PASSWORD_NOTICES,
    _ADMIN_ERROR_RESULTS,
    _ADMIN_RESULT_NOTICES,
    _ALLOWLIST_SOURCE_LABELS,
    _LEARN_BLOCK_REASON_MESSAGES,
    _LIBRARIAN_REPLY_JSON_STATUS_MAP,
    _LIBRARIAN_RESULT_NOTICES,
    _PRESET_RESULT_NOTICES,
    _USER_RESULT_NOTICES,
    _VALID_TRIAGE_FEEDBACK_ROUTES,
    _admin_allowlist_panel,
    _admin_dashboard,
    _admin_history_maintenance_panel,
    _admin_notice_from_params,
    _compact_page_head,
    _dynamic_allowlist_rows,
    _format_feedback_export,
    _librarian_dashboard,
    _sanitize_csv_cell,
)

from .dashboard_request_utils import (
    _BaseContextValidationError,
    _active_filter_rule_catalog,
    _active_policy_catalog,
    _active_preset_catalog,
    _active_prompt_catalog,
    _active_template_catalog,
    _announcement_filters,
    _base_context_for_edit,
    _csrf_valid,
    _dynamic_presets_dir,
    _eval_cases_path_from_request,
    _eval_dir_from_request,
    _extra_asset_paths_from_request,
    _filter_supported_kwargs,
    _inbox_quick_templates,
    _learned_target_options,
    _librarian_redirect_kwargs,
    _parse_non_negative_notice_int,
    _prompt_policy_dirs_from_request,
    _rag_paths_from_request,
    _rag_promotion_manager_from_request,
    _read_form,
    _read_form_multidict,
    _redirect_admin,
    _redirect_announcements,
    _redirect_librarian,
    _redirect_presets,
    _redirect_rag,
    _redirect_staff_feedback,
    _redirect_users,
    _resolve_preset_llm_fn,
    _safe_content_disposition,
    _site_branding_from_request,
    _staff_feedback_filters,
    _staff_feedback_read_tag,
    _staff_feedback_redirect_url,
    _templates_dir_active_for_presets,
    _valid_identifier,
    _valid_reply_text,
    _valid_resolution_note,
)

from .dashboard_uploads import (
    _MAX_MULTIPART_PARTS,
    _MAX_MULTIPART_PART_HEADER_BYTES,
    _decode_multipart_payload,
    _extract_multipart_boundary,
    _librarian_delivery_error,
    _librarian_reply_response,
    _librarian_reply_success_code,
    _match_multipart_delimiter_tail,
    _parse_librarian_reply_submission,
    _parse_multipart_body,
    _read_multipart_uploads,
)

from .dashboard_route_helpers import (
    _auto_scan_preset_draft_sync,
    _logs_notice_from_params,
    _monitor_from_request,
    _monitor_notice_from_params,
    _parse_logs_query_params,
    _parse_optional_log_int,
    _preset_draft_unchanged,
    _rag_notice_from_params,
    _redirect_logs,
    _redirect_monitor,
)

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

def create_dashboard_router(
    *,
    admin_password: str = "",
    librarian_password: str = "",
    public_origin: str = "",
    sso_enabled: bool = False,
    preset_generator_llm_fn: PresetLlmFn | None = None,
    preset_auditor_llm_fn: PresetLlmFn | None = None,
) -> APIRouter:
    """Create role- and permission-protected dashboard routes with Cookie + Basic auth."""
    dependencies = {
        "admin_password": admin_password,
        "librarian_password": librarian_password,
        "public_origin": public_origin,
        "sso_enabled": sso_enabled,
        "preset_generator_llm_fn": preset_generator_llm_fn,
        "preset_auditor_llm_fn": preset_auditor_llm_fn,
    }
    _register_auth(None, dependencies)
    router = dependencies["router"]
    _register_auth_pages(router, dependencies)
    _register_librarian(router, dependencies)
    _register_triage(router, dependencies)
    _register_replies(router, dependencies)
    _register_case_actions(router, dependencies)
    _register_inbox_actions(router, dependencies)
    _register_admin(router, dependencies)
    _register_flow(router, dependencies)
    _register_rag_library(router, dependencies)
    _register_rag_actions(router, dependencies)
    _register_rag_editors(router, dependencies)
    _register_rag_templates(router, dependencies)
    _register_rag_filters(router, dependencies)
    _register_rag_policies(router, dependencies)
    _register_monitor_learned(router, dependencies)
    _register_logs(router, dependencies)
    _register_announcements(router, dependencies)
    _register_staff_feedback(router, dependencies)
    _register_users(router, dependencies)
    _register_presets(router, dependencies)
    _register_eval(router, dependencies)
    _register_models(router, dependencies)
    return router


router = create_dashboard_router(
    admin_password=os.environ.get("SUPPORT_DASHBOARD_ADMIN_PASSWORD", ""),
    librarian_password=os.environ.get("SUPPORT_DASHBOARD_LIBRARIAN_PASSWORD", ""),
    public_origin=os.environ.get("SUPPORT_DASHBOARD_PUBLIC_ORIGIN", ""),
    sso_enabled=env_bool("SUPPORT_DASHBOARD_SSO_ENABLED"),
)
