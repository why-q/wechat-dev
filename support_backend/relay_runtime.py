from __future__ import annotations

import hmac
import inspect
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request


def effective_ingest_token(ingest_token: str, auth_token: str) -> str:
    return ingest_token.strip() or auth_token


def effective_admin_token(admin_token: str, auth_token: str) -> str:
    return admin_token.strip() or auth_token


def verify_bearer_token(
    request: Request,
    *,
    scope: str,
    auth_token: str,
    ingest_token: str,
    admin_token: str,
) -> None:
    expected = (
        effective_ingest_token(ingest_token, auth_token)
        if scope == "ingest"
        else effective_admin_token(admin_token, auth_token)
    )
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


def get_store(application: FastAPI, *, store_cls: type[Any], log_path: Path) -> Any:
    store = getattr(application.state, "relay_store", None)
    if store is None:
        store = store_cls(log_path)
        application.state.relay_store = store
    return store


def resolve_articles_dir(
    *, configured_dir: str, db_path: Path | None, support_db_path: str, log_path: Path
) -> Path:
    if configured_dir:
        return Path(configured_dir)
    if db_path is not None:
        return db_path.parent / "articles"
    if support_db_path:
        return Path(support_db_path).parent / "articles"
    return log_path.parent / "articles"


def resolve_media_dir(
    *, configured_dir: str, db_path: Path | None, support_db_path: str, log_path: Path
) -> Path:
    if configured_dir:
        return Path(configured_dir)
    if db_path is not None:
        return db_path.parent / "media"
    if support_db_path:
        return Path(support_db_path).parent / "media"
    return log_path.parent / "media"


def resolve_staff_feedback_media_dir(
    *, configured_dir: str, db_path: Path | None, support_db_path: str, log_path: Path
) -> Path:
    if configured_dir:
        return Path(configured_dir)
    if db_path is not None:
        return db_path.parent / "staff-feedback-media"
    if support_db_path:
        return Path(support_db_path).parent / "staff-feedback-media"
    return log_path.parent / "staff-feedback-media"


def accepted_init_params(cls: type[Any]) -> tuple[frozenset[str], bool]:
    params = inspect.signature(cls.__init__).parameters
    has_var_kw = any(parameter.kind is inspect.Parameter.VAR_KEYWORD for parameter in params.values())
    return frozenset(params.keys()), has_var_kw


def build_support_store_kwargs(
    *,
    default_store_cls: type[Any],
    store_cls: type[Any] | None,
    quiet_seconds: float,
    max_wait_seconds: float,
    merge_enabled: bool,
    max_preempts: int | None,
    context_media_window_seconds: float,
    media_store: Any,
    staff_feedback_media_store: Any = None,
) -> dict[str, Any]:
    target_cls = default_store_cls if store_cls is None else store_cls
    kwargs: dict[str, Any] = {
        "quiet_seconds": quiet_seconds,
        "max_wait_seconds": max_wait_seconds,
        "merge_enabled": merge_enabled,
        "max_preempts": max_preempts,
        "defer_case_routing_to_triage": True,
    }
    accepted, has_var_kw = accepted_init_params(target_cls)
    if has_var_kw or "context_media_window_seconds" in accepted:
        kwargs["context_media_window_seconds"] = context_media_window_seconds
    if has_var_kw or "media_store" in accepted:
        kwargs["media_store"] = media_store
    if staff_feedback_media_store is not None and (
        has_var_kw or "staff_feedback_media_store" in accepted
    ):
        kwargs["staff_feedback_media_store"] = staff_feedback_media_store
    return kwargs


def build_support_pipeline_kwargs(
    *,
    default_pipeline_cls: type[Any],
    pipeline_cls: type[Any] | None,
    direct_client: Any,
    auto_reply_enabled: bool,
    auto_reply_allowlist: Any,
    gray_enroll_keyword: str,
    triage_fn: Any,
    on_purge: Any,
    max_concurrent_triage: int,
    log_retention_days: int,
    log_debug_retention_days: int,
    log_max_rows: int,
    auto_reply_shadow_level: str,
) -> dict[str, Any]:
    target_cls = default_pipeline_cls if pipeline_cls is None else pipeline_cls
    kwargs: dict[str, Any] = {
        "send_text_fn": direct_client.send_text,
        "auto_reply_enabled": auto_reply_enabled,
        "auto_reply_allowlist": auto_reply_allowlist,
        "gray_enroll_keyword": gray_enroll_keyword,
        "triage_fn": triage_fn,
        "on_purge": on_purge,
        "max_concurrent_triage": max_concurrent_triage,
        "log_retention_seconds": log_retention_days * 86400.0,
        "log_debug_retention_seconds": log_debug_retention_days * 86400.0,
        "log_max_rows": log_max_rows,
    }
    accepted, has_var_kw = accepted_init_params(target_cls)
    if has_var_kw or "auto_reply_shadow_level" in accepted:
        kwargs["auto_reply_shadow_level"] = auto_reply_shadow_level
    if has_var_kw or "fetch_media_fn" in accepted:
        kwargs["fetch_media_fn"] = direct_client.download_media
    if has_var_kw or "send_image_fn" in accepted:
        kwargs["send_image_fn"] = direct_client.send_image
    return kwargs


def get_article_store(
    application: FastAPI,
    *,
    store_cls: type[Any],
    articles_dir: Path,
    policy_catalog_getter: Any,
) -> Any:
    store = getattr(application.state, "article_store", None)
    if isinstance(store, store_cls):
        return store
    store = store_cls(articles_dir, policy_catalog_getter=policy_catalog_getter)
    application.state.article_store = store
    return store


def get_support_pipeline(application: FastAPI, *, pipeline_cls: type[Any]) -> Any | None:
    pipeline = getattr(application.state, "support_pipeline", None)
    return pipeline if isinstance(pipeline, pipeline_cls) else None


def require_support_pipeline(application: FastAPI, *, pipeline_cls: type[Any]) -> Any:
    pipeline = get_support_pipeline(application, pipeline_cls=pipeline_cls)
    if pipeline is None:
        raise HTTPException(503, "support pipeline is not initialized")
    return pipeline


def require_authed_pipeline(
    request: Request,
    *,
    pipeline_cls: type[Any],
    auth_token: str,
    ingest_token: str,
    admin_token: str,
) -> Any:
    verify_bearer_token(
        request,
        scope="admin",
        auth_token=auth_token,
        ingest_token=ingest_token,
        admin_token=admin_token,
    )
    return require_support_pipeline(request.app, pipeline_cls=pipeline_cls)
