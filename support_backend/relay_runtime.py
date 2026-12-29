from __future__ import annotations

import hmac
import inspect
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fastapi import HTTPException


@dataclass(frozen=True)
class RelayRuntimeDependencies:
    ArticleArchiveStore: Any
    RelayEventStore: Any
    SupportPipeline: Any
    SupportStore: Any
    _ADMIN_TOKEN: Any
    _AUTH_TOKEN: Any
    _DIRECT_CLIENT: Any
    _INGEST_TOKEN: Any
    _LOG_PATH: Any
    _SUPPORT_ARTICLES_DIR_RAW: Any
    _SUPPORT_AUTO_REPLY_ALLOWLIST: Any
    _SUPPORT_AUTO_REPLY_ENABLED: Any
    _SUPPORT_AUTO_REPLY_SHADOW_LEVEL: Any
    _SUPPORT_CONTEXT_MEDIA_WINDOW_SECONDS: Any
    _SUPPORT_DB_PATH_RAW: Any
    _SUPPORT_GRAY_ENROLL_KEYWORD: Any
    _SUPPORT_IMMEDIATE_MAX_PREEMPTS: Any
    _SUPPORT_LOG_DEBUG_RETENTION_DAYS: Any
    _SUPPORT_LOG_MAX_ROWS: Any
    _SUPPORT_LOG_RETENTION_DAYS: Any
    _SUPPORT_MAX_CONCURRENT_TRIAGE: Any
    _SUPPORT_MEDIA_DIR_RAW: Any
    _SUPPORT_MERGE_ENABLED: Any
    _SUPPORT_QUIET_SECONDS: Any
    _SUPPORT_STAFF_FEEDBACK_MEDIA_DIR_RAW: Any


def _effective_ingest_token(deps: RelayRuntimeDependencies):
    return deps._INGEST_TOKEN.strip() or deps._AUTH_TOKEN


def _effective_admin_token(deps: RelayRuntimeDependencies):
    return deps._ADMIN_TOKEN.strip() or deps._AUTH_TOKEN


def _verify_bearer_token(deps: RelayRuntimeDependencies, request, *, scope):
    expected = _effective_ingest_token(deps) if scope == "ingest" else _effective_admin_token(deps)
    if not expected:
        raise HTTPException(503, "relay authentication is not configured")
    scheme, separator, supplied = request.headers.get("authorization", "").partition(" ")
    if (
        scheme.lower() != "bearer"
        or not separator
        or not supplied
        or not hmac.compare_digest(supplied.encode("utf-8"), expected.encode("utf-8"))
    ):
        raise HTTPException(
            401,
            "invalid bearer token",
            headers={"WWW-Authenticate": "Bearer"},
        )


def _get_store(deps: RelayRuntimeDependencies, application):
    store = getattr(application.state, "relay_store", None)
    if store is None:
        store = deps.RelayEventStore(deps._LOG_PATH)
        application.state.relay_store = store
    return store


def _resolve_articles_dir(deps: RelayRuntimeDependencies, db_path):
    if deps._SUPPORT_ARTICLES_DIR_RAW:
        return Path(deps._SUPPORT_ARTICLES_DIR_RAW)
    if db_path is not None:
        return db_path.parent / "articles"
    if deps._SUPPORT_DB_PATH_RAW:
        return Path(deps._SUPPORT_DB_PATH_RAW).parent / "articles"
    return deps._LOG_PATH.parent / "articles"


def _resolve_media_dir(deps: RelayRuntimeDependencies, db_path):
    if deps._SUPPORT_MEDIA_DIR_RAW:
        return Path(deps._SUPPORT_MEDIA_DIR_RAW)
    if db_path is not None:
        return db_path.parent / "media"
    if deps._SUPPORT_DB_PATH_RAW:
        return Path(deps._SUPPORT_DB_PATH_RAW).parent / "media"
    return deps._LOG_PATH.parent / "media"


def _resolve_staff_feedback_media_dir(deps: RelayRuntimeDependencies, db_path):
    if deps._SUPPORT_STAFF_FEEDBACK_MEDIA_DIR_RAW:
        return Path(deps._SUPPORT_STAFF_FEEDBACK_MEDIA_DIR_RAW)
    if db_path is not None:
        return db_path.parent / "staff-feedback-media"
    if deps._SUPPORT_DB_PATH_RAW:
        return Path(deps._SUPPORT_DB_PATH_RAW).parent / "staff-feedback-media"
    return deps._LOG_PATH.parent / "staff-feedback-media"


def _accepted_init_params(deps: RelayRuntimeDependencies, cls):
    params = inspect.signature(cls.__init__).parameters
    has_var_kw = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())
    return frozenset(params.keys()), has_var_kw


def _build_support_store_kwargs(
    deps: RelayRuntimeDependencies,
    *,
    max_wait_seconds,
    media_store,
    staff_feedback_media_store,
    store_cls,
):
    target_cls = deps.SupportStore if store_cls is None else store_cls
    kwargs: dict[str, Any] = {
        "quiet_seconds": deps._SUPPORT_QUIET_SECONDS,
        "max_wait_seconds": max_wait_seconds,
        "merge_enabled": deps._SUPPORT_MERGE_ENABLED,
        "max_preempts": deps._SUPPORT_IMMEDIATE_MAX_PREEMPTS,
        "defer_case_routing_to_triage": True,
    }
    accepted, has_var_kw = _accepted_init_params(deps, target_cls)
    if has_var_kw or "context_media_window_seconds" in accepted:
        kwargs["context_media_window_seconds"] = deps._SUPPORT_CONTEXT_MEDIA_WINDOW_SECONDS
    if has_var_kw or "media_store" in accepted:
        kwargs["media_store"] = media_store
    if staff_feedback_media_store is not None and (
        has_var_kw or "staff_feedback_media_store" in accepted
    ):
        kwargs["staff_feedback_media_store"] = staff_feedback_media_store
    return kwargs


def _build_support_pipeline_kwargs(deps: RelayRuntimeDependencies, *, triage_fn, on_purge, pipeline_cls):
    target_cls = deps.SupportPipeline if pipeline_cls is None else pipeline_cls
    kwargs: dict[str, Any] = {
        "send_text_fn": deps._DIRECT_CLIENT.send_text,
        "auto_reply_enabled": deps._SUPPORT_AUTO_REPLY_ENABLED,
        "auto_reply_allowlist": deps._SUPPORT_AUTO_REPLY_ALLOWLIST,
        "gray_enroll_keyword": deps._SUPPORT_GRAY_ENROLL_KEYWORD,
        "triage_fn": triage_fn,
        "on_purge": on_purge,
        "max_concurrent_triage": deps._SUPPORT_MAX_CONCURRENT_TRIAGE,
        "log_retention_seconds": deps._SUPPORT_LOG_RETENTION_DAYS * 86400.0,
        "log_debug_retention_seconds": deps._SUPPORT_LOG_DEBUG_RETENTION_DAYS * 86400.0,
        "log_max_rows": deps._SUPPORT_LOG_MAX_ROWS,
    }
    accepted, has_var_kw = _accepted_init_params(deps, target_cls)
    if has_var_kw or "auto_reply_shadow_level" in accepted:
        kwargs["auto_reply_shadow_level"] = deps._SUPPORT_AUTO_REPLY_SHADOW_LEVEL
    if has_var_kw or "fetch_media_fn" in accepted:
        kwargs["fetch_media_fn"] = deps._DIRECT_CLIENT.download_media
    if has_var_kw or "send_image_fn" in accepted:
        kwargs["send_image_fn"] = deps._DIRECT_CLIENT.send_image
    return kwargs


def _get_article_store(deps: RelayRuntimeDependencies, application):
    store = getattr(application.state, "article_store", None)
    if isinstance(store, deps.ArticleArchiveStore):
        return store
    responder = getattr(application.state, "support_responder", None)
    policy_getter = getattr(responder, "get_policy_catalog", None) if responder is not None else None
    store = deps.ArticleArchiveStore(
        _resolve_articles_dir(deps, None),
        policy_catalog_getter=policy_getter if callable(policy_getter) else None,
    )
    application.state.article_store = store
    return store


def _get_support_pipeline(deps: RelayRuntimeDependencies, application):
    pipeline = getattr(application.state, "support_pipeline", None)
    return pipeline if isinstance(pipeline, deps.SupportPipeline) else None


def _require_support_pipeline(deps: RelayRuntimeDependencies, application):
    pipeline = _get_support_pipeline(deps, application)
    if pipeline is None:
        raise HTTPException(503, "support pipeline is not initialized")
    return pipeline


def _require_authed_pipeline(deps: RelayRuntimeDependencies, request):
    _verify_bearer_token(deps, request, scope="admin")
    return _require_support_pipeline(deps, request.app)
