"""Dashboard request utils helpers."""

from __future__ import annotations

from .eval_workspace import (
    EvalWorkspace,
    eval_seed_cases_path,
)
from .filters import FEEDBACK_RECEIVED_REPLY
from .filter_rules import FilterRuleCatalog
from .db import (
    INBOX_FILTER_ALL,
    normalize_inbox_filter,
)
from .dashboard_page_support import (
    PAGE_SIZE,
    normalize_page_size,
)
from pathlib import Path
from .policies import (
    PolicyCatalog,
    SiteBrandingConfig,
)
from .presets import PresetCatalog
from .prompts import PromptCatalog
from .rag_pipeline import RagPromotionManager
from fastapi.responses import RedirectResponse
from .model_config import SLOT_PRESET_WORKFLOW
from .templates import TemplateCatalog
from .responder import (
    UNKNOWN_SCOPE_TEMPLATE_REPLY,
    VAGUE_COMPLAINT_REPLY,
)
from .llm_client import UnifiedModelRouter
from frontend.dashboard_announcements import VALID_ANNOUNCEMENT_FILTERS
from .dashboard_rag import (
    VALID_RAG_TABS,
    markdown_edit_revision,
)
from frontend.dashboard_staff_feedback import (
    VALID_STAFF_FEEDBACK_CATEGORY_FILTERS,
    VALID_STAFF_FEEDBACK_STATUS_FILTERS,
)
from .dashboard_page_support import (
    _LIBRARIAN_QUEUE_PAGE_KEYS,
    _MAX_FORM_BYTES,
    _MAX_IDENTIFIER_LENGTH,
    _MAX_NOTE_LENGTH,
    _MAX_REPLY_UTF8_BYTES,
    _MAX_RICH_FORM_BYTES,
    _MAX_SQLITE_INTEGER,
    _VALID_LIBRARIAN_VIEWS,
    _VALID_PRESET_TABS,
    _parse_inbox_page,
    _parse_positive_page,
)
from .dashboard_csp import _SECURITY_HEADERS
from .knowledge_config import _is_explicit_file_config_active
from .dashboard_security import (
    _normalize_https_origin,
    _responder_from_request,
    _store_from_request,
)
from .learned_rules import build_target_template_registry
import hmac
import inspect
import json
import os
from .preset_workflow import make_preset_llm_fn
from urllib.parse import (
    parse_qsl,
    quote,
)
from .assets_migration import (
    resolve_active_eval_cases_path,
    resolve_active_presets_dirs,
)
from .media import sanitize_attachment_display_name

from typing import Any
from collections.abc import Mapping
from .dashboard_page_support import (
    PresetLlmFn,
    _DashboardSettings,
)
from fastapi import Request
from .db import SupportStore

def _valid_identifier(value: str) -> bool:
    return bool(value and len(value) <= _MAX_IDENTIFIER_LENGTH and all(character.isprintable() for character in value))

def _valid_resolution_note(value: str) -> bool:
    return len(value) <= _MAX_NOTE_LENGTH and all(
        character.isprintable() or character in "\t\n\r" for character in value
    )

def _valid_reply_text(value: str) -> bool:
    stripped = value.strip()
    if not stripped:
        return False
    return len(stripped.encode("utf-8")) <= _MAX_REPLY_UTF8_BYTES

async def _read_form(request: Request, *, max_bytes: int = _MAX_FORM_BYTES, max_fields: int = 12) -> dict[str, str] | None:
    content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if content_type != "application/x-www-form-urlencoded":
        return None
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > max_bytes:
            return None
        body.extend(chunk)
    try:
        raw = body.decode("utf-8")
        pairs = parse_qsl(raw, keep_blank_values=True, strict_parsing=True, max_num_fields=max_fields)
    except (UnicodeDecodeError, ValueError):
        return None
    values: dict[str, str] = {}
    for key, value in pairs:
        if key in values:
            return None
        values[key] = value
    return values

async def _read_form_multidict(
    request: Request,
    *,
    max_bytes: int = _MAX_RICH_FORM_BYTES,
    max_fields: int = 256,
) -> dict[str, list[str]] | None:
    content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if content_type != "application/x-www-form-urlencoded":
        return None
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > max_bytes:
            return None
        body.extend(chunk)
    try:
        raw = body.decode("utf-8")
        pairs = parse_qsl(raw, keep_blank_values=True, strict_parsing=True, max_num_fields=max_fields)
    except (UnicodeDecodeError, ValueError):
        return None
    values: dict[str, list[str]] = {}
    for key, value in pairs:
        values.setdefault(key, []).append(value)
    return values

def _csrf_valid(request: Request, settings: _DashboardSettings) -> bool:
    origin = _normalize_https_origin(request.headers.get("origin", ""))
    if origin != settings.public_origin:
        return False
    fetch_site = request.headers.get("sec-fetch-site")
    return fetch_site is None or fetch_site == "same-origin"

def _redirect_admin(
    result: str,
    *,
    deleted: int | None = None,
    restored: int | None = None,
    relay: int | None = None,
    media: int | None = None,
    media_pending: int | None = None,
    assets: int | None = None,
    reason: str = "",
) -> RedirectResponse:
    params = [f"result={quote(result, safe='-_')}"]
    if deleted is not None:
        params.append(f"deleted={max(0, int(deleted))}")
    if restored is not None:
        params.append(f"restored={max(0, int(restored))}")
    if relay is not None and int(relay) > 0:
        params.append(f"relay={int(relay)}")
    if media is not None and int(media) > 0:
        params.append(f"media={int(media)}")
    if media_pending is not None and int(media_pending) > 0:
        params.append(f"media_pending={int(media_pending)}")
    if assets is not None and int(assets) > 0:
        params.append(f"assets={int(assets)}")
    if reason:
        params.append(f"reason={quote(reason.strip(), safe='-_')}")
    return RedirectResponse(
        f"/dashboard/admin?{'&'.join(params)}",
        status_code=303,
        headers=_SECURITY_HEADERS,
    )

def _redirect_users(result: str) -> RedirectResponse:
    return RedirectResponse(
        f"/dashboard/admin/users?result={result}",
        status_code=303,
        headers=_SECURITY_HEADERS,
    )

def _announcement_filters(values: Mapping[str, str]) -> tuple[str, int]:
    active_filter = values.get("filter", "all").strip().lower()
    if active_filter not in VALID_ANNOUNCEMENT_FILTERS:
        active_filter = "all"
    page = _parse_positive_page(values.get("page"), maximum=_MAX_SQLITE_INTEGER)
    return active_filter, page

def _redirect_announcements(
    result: str,
    *,
    active_filter: str = "all",
    page: int = 1,
    anchor_id: int | None = None,
    edit_id: int = 0,
    compose: bool = False,
) -> RedirectResponse:
    params: list[str] = []
    if edit_id:
        params.append(f"edit={edit_id}")
    if compose:
        params.append("compose=1")
    if active_filter == "pinned":
        params.append("filter=pinned")
    if page > 1:
        params.append(f"page={page}")
    if result:
        params.append(f"result={quote(result, safe='-_')}")
    query = f"?{'&'.join(params)}" if params else ""
    anchor = f"#announcement-{int(anchor_id)}" if anchor_id and anchor_id > 0 else ""
    return RedirectResponse(
        f"/dashboard/announcements{query}{anchor}",
        status_code=303,
        headers=_SECURITY_HEADERS,
    )

def _staff_feedback_filters(
    values: Mapping[str, str], *, prefix: str = "",
) -> tuple[str, str, int]:
    status = values.get(f"{prefix}status", "all").strip().lower()
    category = values.get(f"{prefix}category", "all").strip().lower()
    try:
        page = max(1, int(values.get(f"{prefix}page", "1")))
    except ValueError:
        page = 1
    return (
        status if status in VALID_STAFF_FEEDBACK_STATUS_FILTERS else "all",
        category if category in VALID_STAFF_FEEDBACK_CATEGORY_FILTERS else "all",
        page,
    )

def _staff_feedback_read_tag(
    key: bytes, username: str, filters: tuple[str, str, int], snapshot: str,
) -> str:
    payload = json.dumps((username, filters, snapshot)).encode()
    return hmac.digest(key, payload, "sha256").hex()

def _staff_feedback_redirect_url(
    result: str,
    *,
    status: str = "all",
    category: str = "all",
    page: int = 1,
    anchor_id: int | None = None,
) -> str:
    params: list[str] = []
    if status in VALID_STAFF_FEEDBACK_STATUS_FILTERS and status != "all":
        params.append(f"status={quote(status, safe='')}")
    if category in VALID_STAFF_FEEDBACK_CATEGORY_FILTERS and category != "all":
        params.append(f"category={quote(category, safe='')}")
    if result:
        params.append(f"result={quote(result, safe='-_')}")
    anchor = ""
    if anchor_id and anchor_id > 0:
        params.append(f"focus={anchor_id}")
        anchor = f"#staff-feedback-{anchor_id}"
    elif page > 1:
        params.append(f"page={page}")
    query = f"?{'&'.join(params)}" if params else ""
    return f"/dashboard/staff-feedback{query}{anchor}"

def _redirect_staff_feedback(
    result: str,
    *,
    status: str = "all",
    category: str = "all",
    page: int = 1,
    anchor_id: int | None = None,
) -> RedirectResponse:
    return RedirectResponse(
        _staff_feedback_redirect_url(
            result,
            status=status,
            category=category,
            page=page,
            anchor_id=anchor_id,
        ),
        status_code=303,
        headers=_SECURITY_HEADERS,
    )

def _safe_content_disposition(disposition: str, filename: str, fallback_ext: str) -> str:
    clean_name = sanitize_attachment_display_name(filename, fallback_ext=fallback_ext)
    ascii_ext = fallback_ext if fallback_ext.startswith(".") else (f".{fallback_ext}" if fallback_ext else "")
    ascii_fallback = f"attachment{ascii_ext}"
    encoded_utf8 = quote(clean_name, safe="")
    return f'{disposition}; filename="{ascii_fallback}"; filename*=UTF-8\'\'{encoded_utf8}'

def _librarian_redirect_kwargs(
    form: Mapping[str, str],
    query_params: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    def _pick(key: str, default: str = "") -> str:
        raw = form.get(key)
        if raw is not None and raw.strip():
            return raw.strip()
        if query_params is not None:
            qraw = query_params.get(key)
            if qraw is not None and qraw.strip():
                return qraw.strip()
        return default

    view = _pick("view", "all").lower()
    if view not in _VALID_LIBRARIAN_VIEWS:
        view = "all"
    return {
        "view": view,
        "show_closed": _pick("show").lower() == "all",
        "inbox_filter": normalize_inbox_filter(_pick("inbox_filter")),
        "page_size": normalize_page_size(_pick("page_size"), default=PAGE_SIZE),
        **{
            key: _parse_positive_page(_pick(key), maximum=_MAX_SQLITE_INTEGER)
            for key in _LIBRARIAN_QUEUE_PAGE_KEYS
        },
        "inbox_page": _parse_inbox_page(_pick("inbox_page"))[0],
    }

def _redirect_librarian(
    result: str,
    *,
    view: str = "all",
    show_closed: bool = False,
    hide_auto_replied: bool = False,
    inbox_filter: str | None = None,
    page_size: int = PAGE_SIZE,
    cases_page: int = 1,
    emergency_page: int = 1,
    closed_page: int = 1,
    inbox_page: int = 1,
) -> RedirectResponse:
    resolved_filter = normalize_inbox_filter(inbox_filter, hide_auto_replied=hide_auto_replied)
    params: list[str] = []
    if view in ("cases", "inbox", "feedback"):
        params.append(f"view={view}")
    if show_closed:
        params.append("show=all")
    if resolved_filter != INBOX_FILTER_ALL:
        params.append(f"inbox_filter={resolved_filter}")
    if page_size != PAGE_SIZE:
        params.append(f"page_size={int(page_size)}")
    if cases_page > 1:
        params.append(f"cases_page={int(cases_page)}")
    if emergency_page > 1:
        params.append(f"emergency_page={int(emergency_page)}")
    if closed_page > 1:
        params.append(f"closed_page={int(closed_page)}")
    if inbox_page > 1:
        params.append(f"inbox_page={int(inbox_page)}")
    params.append(f"result={result}")
    return RedirectResponse(
        f"/dashboard/librarian?{'&'.join(params)}",
        status_code=303,
        headers=_SECURITY_HEADERS,
    )

def _redirect_presets(
    result: str,
    *,
    tab: str = "draft",
    draft_id: int | None = None,
) -> RedirectResponse:
    safe_tab = tab if tab in _VALID_PRESET_TABS else "draft"
    url = f"/dashboard/presets?tab={safe_tab}&result={result}"
    if draft_id is not None and draft_id > 0:
        url += f"&draft_id={draft_id}#preset-draft-{draft_id}"
    return RedirectResponse(
        url,
        status_code=303,
        headers=_SECURITY_HEADERS,
    )

def _redirect_rag(
    result: str,
    *,
    tab: str = "all",
    saved: int | None = None,
    skipped: int | None = None,
    deleted: int | None = None,
    promoted: int | None = None,
    moved: int | None = None,
) -> RedirectResponse:
    safe_tab = tab if tab in VALID_RAG_TABS else "all"
    params = [f"tab={safe_tab}", f"result={quote(result, safe='-_')}"]
    if saved is not None:
        params.append(f"saved={max(0, int(saved))}")
    if skipped is not None:
        params.append(f"skipped={max(0, int(skipped))}")
    if deleted is not None:
        params.append(f"deleted={max(0, int(deleted))}")
    if promoted is not None:
        params.append(f"promoted={max(0, int(promoted))}")
    if moved is not None:
        params.append(f"moved={max(0, int(moved))}")
    return RedirectResponse(
        f"/dashboard/admin/rag?{'&'.join(params)}",
        status_code=303,
        headers=_SECURITY_HEADERS,
    )

def _rag_paths_from_request(
    request: Request, store: SupportStore | None
) -> tuple[Path, Path, Path | None, Path | None, Path, Path]:
    """Return (corpus_dir, dynamic_corpus_dir, dynamic_presets_dir, active_index_dir, runtime_index_dir, staged_dir)."""
    responder = _responder_from_request(request)
    corpus_dir = getattr(responder, "corpus_dir", None)
    if not isinstance(corpus_dir, Path):
        corpus_dir = Path(os.environ.get("SUPPORT_CORPUS_DIR", "rag-poc/corpus"))

    dynamic_corpus_dir = getattr(responder, "dynamic_corpus_dir", None)
    if not isinstance(dynamic_corpus_dir, Path):
        dyn_corpus_raw = os.environ.get("SUPPORT_DYNAMIC_CORPUS_DIR", "").strip()
        if dyn_corpus_raw:
            dynamic_corpus_dir = Path(dyn_corpus_raw)
        elif store is not None:
            dynamic_corpus_dir = store.db_path.parent / "corpus"
        else:
            dynamic_corpus_dir = Path("data/dynamic-corpus")

    dynamic_presets_dir = _dynamic_presets_dir(request, store)

    runtime_index_dir = getattr(responder, "runtime_index_dir", None)
    if not isinstance(runtime_index_dir, Path):
        rt_idx_raw = os.environ.get("SUPPORT_RUNTIME_INDEX_DIR", "").strip()
        if rt_idx_raw:
            runtime_index_dir = Path(rt_idx_raw)
        elif store is not None:
            runtime_index_dir = store.db_path.parent / "index_v2"
        else:
            runtime_index_dir = Path("data/runtime-index")

    knowledge = getattr(responder, "knowledge_responder", None)
    active_index_dir = getattr(knowledge, "index_dir", None)
    if not isinstance(active_index_dir, Path):
        if (runtime_index_dir / "docstore.json").is_file():
            active_index_dir = runtime_index_dir
        else:
            baseline_index_dir = getattr(responder, "baseline_index_dir", None)
            if isinstance(baseline_index_dir, Path):
                active_index_dir = baseline_index_dir
            else:
                index_raw = os.environ.get("SUPPORT_INDEX_DIR", "rag-poc/index_v2").strip()
                active_index_dir = Path(index_raw) if index_raw else None
    elif (runtime_index_dir / "docstore.json").is_file() and active_index_dir != runtime_index_dir:
        active_index_dir = runtime_index_dir

    article_store = getattr(request.app.state, "article_store", None)
    staged_dir = getattr(article_store, "root_dir", None)
    if not isinstance(staged_dir, Path):
        articles_raw = os.environ.get("SUPPORT_ARTICLES_DIR", "").strip()
        if articles_raw:
            staged_dir = Path(articles_raw)
        elif store is not None:
            staged_dir = store.db_path.parent / "articles"
        else:
            staged_dir = Path("data/articles")
    return corpus_dir, dynamic_corpus_dir, dynamic_presets_dir, active_index_dir, runtime_index_dir, staged_dir

def _extra_asset_paths_from_request(
    request: Request, store: SupportStore | None
) -> tuple[Path, Path, Path | None]:
    """Return `(templates_dir, filters_dir, seed_assets_dir)` using defensive responder/env/store resolution."""
    responder = _responder_from_request(request)

    templates_dir = getattr(responder, "templates_dir", None)
    if not isinstance(templates_dir, Path):
        tpl_raw = os.environ.get("SUPPORT_TEMPLATES_DIR", "").strip()
        if tpl_raw:
            templates_dir = Path(tpl_raw)
        elif store is not None:
            templates_dir = store.db_path.parent / "templates"
        else:
            templates_dir = Path("data/templates")

    filters_dir = getattr(responder, "filters_dir", None)
    if not isinstance(filters_dir, Path):
        flt_raw = os.environ.get("SUPPORT_FILTERS_DIR", "").strip()
        if flt_raw:
            filters_dir = Path(flt_raw)
        elif store is not None:
            filters_dir = store.db_path.parent / "filters"
        else:
            filters_dir = Path("data/filters")

    seed_assets_dir = getattr(responder, "seed_assets_dir", None)
    if not isinstance(seed_assets_dir, Path):
        seed_raw = os.environ.get("SUPPORT_SEED_ASSETS_DIR", "").strip()
        if seed_raw:
            seed_assets_dir = Path(seed_raw)
        else:
            default_seed = Path(__file__).resolve().parents[1] / "data" / "seed-assets"
            seed_assets_dir = default_seed if default_seed.is_dir() else None

    return templates_dir, filters_dir, seed_assets_dir

def _templates_dir_active_for_presets(
    request: Request,
    templates_dir: Path | None,
) -> bool:
    if templates_dir is None:
        return False
    responder = _responder_from_request(request)
    return bool(
        templates_dir.is_dir()
        or isinstance(getattr(responder, "templates_dir", None), Path)
        or hasattr(responder, "reload_templates")
        or bool(os.environ.get("SUPPORT_TEMPLATES_DIR", "").strip())
    )

def _eval_dir_from_request(request: Request, store: SupportStore | None) -> Path:
    workspace = getattr(request.app.state, "eval_workspace", None)
    if isinstance(workspace, EvalWorkspace):
        return workspace.runtime_dir
    explicit_dir = getattr(request.app.state, "eval_dir", None)
    if isinstance(explicit_dir, Path):
        return explicit_dir
    runtime_raw = os.environ.get("SUPPORT_EVAL_DIR", "").strip()
    if runtime_raw:
        return Path(runtime_raw)
    if store is not None and getattr(store, "db_path", None):
        return Path(store.db_path).parent / "eval"
    return Path(__file__).resolve().parents[1] / "data" / "eval" / "runtime"

def _eval_cases_path_from_request(request: Request) -> Path:
    explicit = getattr(request.app.state, "eval_cases_path", None)
    if isinstance(explicit, Path):
        return explicit
    existing_ws = getattr(request.app.state, "eval_workspace", None)
    if isinstance(existing_ws, EvalWorkspace):
        return existing_ws.active_cases_path()
    store = _store_from_request(request)
    eval_dir = _eval_dir_from_request(request, store)
    return resolve_active_eval_cases_path(eval_seed_cases_path(), eval_dir)

class _BaseContextValidationError(ValueError):
    pass

def _base_context_for_edit(path: Path) -> tuple[str, str]:
    try:
        content = path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        content = PromptCatalog.from_dir(None).base_context
        return content, markdown_edit_revision(content, is_dynamic=False)
    return content, markdown_edit_revision(content, is_dynamic=True)

def _prompt_policy_dirs_from_request(
    request: Request, store: SupportStore | None
) -> tuple[Path, Path]:
    """Return `(prompts_dir, policies_dir)` using defensive responder/env/store resolution."""
    responder = _responder_from_request(request)

    prompts_dir = getattr(responder, "prompts_dir", None)
    if not isinstance(prompts_dir, Path):
        prm_raw = os.environ.get("SUPPORT_PROMPTS_DIR", "").strip()
        if prm_raw:
            prompts_dir = Path(prm_raw)
        elif store is not None:
            prompts_dir = store.db_path.parent / "prompts"
        else:
            prompts_dir = Path("data/prompts")

    policies_dir = getattr(responder, "policies_dir", None)
    if not isinstance(policies_dir, Path):
        pol_raw = os.environ.get("SUPPORT_POLICIES_DIR", "").strip()
        if pol_raw:
            policies_dir = Path(pol_raw)
        elif store is not None:
            policies_dir = store.db_path.parent / "policies"
        else:
            policies_dir = Path("data/policies")

    return prompts_dir, policies_dir

def _active_template_catalog(request: Request, store: SupportStore | None) -> TemplateCatalog | None:
    responder = _responder_from_request(request)
    get_fn = getattr(responder, "get_template_catalog", None) if responder is not None else None
    if callable(get_fn):
        cat = get_fn()
        if isinstance(cat, TemplateCatalog):
            return cat
    templates_dir, _, _ = _extra_asset_paths_from_request(request, store)
    if templates_dir.is_dir():
        return TemplateCatalog.from_dir(templates_dir)
    return None

def _active_filter_rule_catalog(request: Request, store: SupportStore | None) -> FilterRuleCatalog | None:
    responder = _responder_from_request(request)
    get_fn = getattr(responder, "get_filter_rule_catalog", None) if responder is not None else None
    if callable(get_fn):
        cat = get_fn()
        if isinstance(cat, FilterRuleCatalog):
            return cat
    _, filters_dir, _ = _extra_asset_paths_from_request(request, store)
    if filters_dir.is_dir():
        return FilterRuleCatalog.from_dir(filters_dir)
    return None

def _learned_target_options(request: Request, store: SupportStore) -> list[tuple[str, str]]:
    catalog = _active_preset_catalog(request)
    tpl_cat = _active_template_catalog(request, store)
    filter_cat = _active_filter_rule_catalog(request, store)
    builtin_overrides = dict(store.get_builtin_template_overrides())
    templates = build_target_template_registry(
        catalog,
        builtin_overrides=builtin_overrides,
        template_catalog=tpl_cat,
        filter_rule_catalog=filter_cat,
    )
    return [(t.target_key, f"{t.group_label} · {t.title}") for t in templates if t.target_kind != "onsite"]

def _inbox_quick_templates(request: Request, store: SupportStore) -> list[tuple[str, str]]:
    catalog = _active_preset_catalog(request)
    tpl_cat = _active_template_catalog(request, store)
    overrides = store.get_builtin_template_overrides()
    items: list[tuple[str, str]] = []
    for preset in sorted(catalog.presets, key=lambda p: (p.title, p.preset_id)):
        body = str(preset.body or "").strip()
        if body:
            items.append((f"1. {preset.title}", body))
    builtin_specs = (
        ("feedback", "意见反馈回执", FEEDBACK_RECEIVED_REPLY),
        ("vague_complaint", "模糊抱怨引导", VAGUE_COMPLAINT_REPLY),
        ("unknown", "超出服务范围引导", UNKNOWN_SCOPE_TEMPLATE_REPLY),
    )
    for tid, title, default_body in builtin_specs:
        body = ""
        if tpl_cat is not None:
            body = str(tpl_cat.get_reply(tid) or "").strip()
        if not body:
            body = str(overrides.get(tid) or "").strip() or default_body
        items.append((f"内置 · {title}", body))
    return items

def _active_prompt_catalog(request: Request, store: SupportStore | None = None) -> PromptCatalog:
    responder = _responder_from_request(request)
    get_fn = getattr(responder, "get_prompt_catalog", None) if responder is not None else None
    if callable(get_fn):
        cat = get_fn()
        if isinstance(cat, PromptCatalog):
            return cat
    direct = getattr(responder, "prompt_catalog", None) if responder is not None else None
    if isinstance(direct, PromptCatalog):
        return direct
    prompts_dir, _ = _prompt_policy_dirs_from_request(request, store)
    if prompts_dir.is_dir():
        return PromptCatalog.from_dir(prompts_dir)
    return PromptCatalog.from_dir(None)

def _active_policy_catalog(request: Request, store: SupportStore | None = None) -> PolicyCatalog:
    responder = _responder_from_request(request)
    get_fn = getattr(responder, "get_policy_catalog", None) if responder is not None else None
    if callable(get_fn):
        cat = get_fn()
        if isinstance(cat, PolicyCatalog):
            return cat
    direct = getattr(responder, "policy_catalog", None) if responder is not None else None
    if isinstance(direct, PolicyCatalog):
        return direct
    _, policies_dir = _prompt_policy_dirs_from_request(request, store)
    if policies_dir.is_dir():
        return PolicyCatalog.from_dir(policies_dir)
    return PolicyCatalog.default()

def _site_branding_from_request(
    request: Request, store: SupportStore | None = None
) -> SiteBrandingConfig:
    responder = _responder_from_request(request)
    get_fn = getattr(responder, "get_policy_catalog", None) if responder is not None else None
    if callable(get_fn):
        cat = get_fn()
        branding = getattr(cat, "site_branding", None)
        if isinstance(branding, SiteBrandingConfig):
            return branding
    catalog = _active_policy_catalog(request, store)
    branding = getattr(catalog, "site_branding", None)
    if isinstance(branding, SiteBrandingConfig):
        return branding
    return PolicyCatalog.default().site_branding

def _rag_promotion_manager_from_request(
    request: Request, store: SupportStore | None
) -> RagPromotionManager:
    existing = getattr(request.app.state, "rag_promotion_manager", None)
    if isinstance(existing, RagPromotionManager):
        if existing.db_path is None and store is not None:
            existing.db_path = store.db_path
        return existing
    corpus_dir, dynamic_corpus_dir, _, _, runtime_index_dir, staged_dir = _rag_paths_from_request(
        request, store
    )
    prompts_dir, policies_dir = _prompt_policy_dirs_from_request(request, store)
    responder = _responder_from_request(request)
    reload_fn = getattr(responder, "reload_knowledge_index", None) if responder is not None else None
    extra_mgr_kwargs = _filter_supported_kwargs(
        RagPromotionManager.__init__,
        {"prompts_dir": prompts_dir, "policies_dir": policies_dir},
    )
    manager = RagPromotionManager(
        corpus_dir=corpus_dir,
        dynamic_corpus_dir=dynamic_corpus_dir,
        runtime_index_dir=runtime_index_dir,
        staged_dir=staged_dir,
        reload_index_fn=reload_fn,
        db_path=store.db_path if store is not None else None,
        **extra_mgr_kwargs,
    )
    request.app.state.rag_promotion_manager = manager
    return manager

def _filter_supported_kwargs(fn: Any, candidates: Mapping[str, Any]) -> dict[str, Any]:
    """Return subset of `candidates` accepted by `fn` for cross-wave compatibility."""
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return {}
    params = sig.parameters
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return {k: v for k, v in candidates.items() if v is not None}
    return {k: v for k, v in candidates.items() if k in params and v is not None}

def _active_preset_catalog(request: Request) -> PresetCatalog:
    responder = _responder_from_request(request)
    catalog = getattr(responder, "preset_catalog", None)
    if isinstance(catalog, PresetCatalog):
        return catalog
    corpus_dir = Path(os.environ.get("SUPPORT_CORPUS_DIR", "rag-poc/corpus"))
    dyn_raw = os.environ.get("SUPPORT_DYNAMIC_PRESETS_DIR", "").strip()
    dynamic_dir = Path(dyn_raw) if dyn_raw else None
    eff_static, eff_dynamic = resolve_active_presets_dirs(corpus_dir, dynamic_dir)
    try:
        return PresetCatalog.from_corpus_dirs(eff_static, eff_dynamic)
    except Exception:
        return PresetCatalog([])

def _parse_non_negative_notice_int(raw: str | None, *, default: int = 0) -> int:
    text = str(raw or "").strip()
    if not text or len(text) > 12 or not (text.isascii() and text.isdigit()):
        return default
    return int(text)

def _dynamic_presets_dir(request: Request, store: SupportStore | None) -> Path | None:
    responder = _responder_from_request(request)
    dyn = getattr(responder, "dynamic_presets_dir", None)
    if isinstance(dyn, Path):
        return dyn
    dyn_raw = os.environ.get("SUPPORT_DYNAMIC_PRESETS_DIR", "").strip()
    if dyn_raw:
        return Path(dyn_raw)
    if store is not None:
        return store.db_path.parent / "presets"
    return None

def _resolve_preset_llm_fn(
    request: Request,
    explicit_fn: PresetLlmFn | None,
) -> PresetLlmFn | None:
    if explicit_fn is not None:
        return explicit_fn
    app_router = getattr(request.app.state, "model_router", None)
    if isinstance(app_router, UnifiedModelRouter):
        if app_router.is_slot_ready(SLOT_PRESET_WORKFLOW) or _is_explicit_file_config_active(app_router):
            return make_preset_llm_fn(app_router)
    return None
