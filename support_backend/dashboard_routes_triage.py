"""Register dashboard routes for triage in declaration order."""

from __future__ import annotations

from fastapi import APIRouter

from collections.abc import Mapping
from fastapi import Request
from fastapi.responses import Response
from .learned_rules import (
    VALID_LEARNED_TARGET_KINDS,
    build_preset_alias_owner_map,
    parse_target_key,
    validate_exact_candidate,
)
from .dashboard_page_support import (
    _MAX_NOTE_LENGTH,
    _MAX_SQLITE_INTEGER,
)
from .dashboard_request_utils import (
    _active_filter_rule_catalog,
    _active_policy_catalog,
    _active_preset_catalog,
    _active_prompt_catalog,
    _csrf_valid,
    _filter_supported_kwargs,
    _redirect_admin,
    _redirect_presets,
    _resolve_preset_llm_fn,
)
from .dashboard_security import (
    _plain_error,
    _responder_from_request,
    _store_from_request,
)
import asyncio
from .preset_workflow import generate_preset_proposal

from typing import Any

_VALID_TRIAGE_FEEDBACK_ROUTES = frozenset(
    {
        "tier1_preset",
        "tier2_rag",
        "staff_action",
        "feedback",
        "vague_complaint",
        "greeting",
        "unknown",
        "corpus_gap",
        "false_alarm",
        "ok",
    }
)


def register_routes(router: APIRouter, *, _auth, preset_generator_llm_fn, settings):
    from . import dashboard as compat_dashboard


    def _request_history_epoch(request: Request) -> int | None:
        pipeline = getattr(request.app.state, "support_pipeline", None)
        return pipeline.staff_reply_epoch() if pipeline is not None else None

    @router.post("/dashboard/admin/triage/{run_id}/feedback")
    async def save_triage_feedback(request: Request, run_id: int) -> Response:
        epoch = _request_history_epoch(request)
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "admin access required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await compat_dashboard._read_form(request, max_bytes=8192)
        if form is None:
            return _plain_error(400, "invalid form")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")
        if run_id < 1 or run_id > _MAX_SQLITE_INTEGER:
            return _redirect_admin("invalid")

        expected_route = form.get("expected_route", "").strip()
        note = form.get("note", "").strip()
        if expected_route not in _VALID_TRIAGE_FEEDBACK_ROUTES or len(note) > _MAX_NOTE_LENGTH:
            return _redirect_admin("invalid")
        saved = store.apply_to_history(
            epoch, store.upsert_triage_feedback, run_id=run_id,
            expected_route=expected_route,
            note=note,
            operator_username=principal.username,
        )
        if saved is None:
            return _redirect_admin("not-found")
        if saved.get("revoked_rule_id") is not None:
            responder = _responder_from_request(request)
            if responder is not None and hasattr(responder, "reload_learned_rules"):
                await asyncio.to_thread(responder.reload_learned_rules)
        return _redirect_admin("triage-saved")

    @router.post("/dashboard/admin/triage/{run_id}/draft-preset")
    async def draft_preset_from_triage(request: Request, run_id: int) -> Response:
        epoch = _request_history_epoch(request)
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "admin access required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")
        if run_id < 1 or run_id > _MAX_SQLITE_INTEGER:
            return _redirect_admin("invalid")

        run = store.apply_to_history(epoch, store.get_triage_run, run_id)
        if run is None:
            return _redirect_admin("not-found")
        question = str(run.get("reader_text") or "").strip()
        if not question:
            return _redirect_admin("invalid")
        staff_reply = str(run.get("reply_preview") or "").strip() or "（请管理员补充标准回复正文）"
        catalog = _active_preset_catalog(request)
        proposal_extra = _filter_supported_kwargs(
            generate_preset_proposal,
            {
                "prompt_catalog": _active_prompt_catalog(request, store),
                "policy_catalog": _active_policy_catalog(request, store),
            },
        )
        proposal = await asyncio.to_thread(
            generate_preset_proposal,
            question=question,
            staff_reply=staff_reply,
            catalog=catalog,
            llm_fn=_resolve_preset_llm_fn(request, preset_generator_llm_fn),
            **proposal_extra,
        )
        draft = store.apply_to_history(
            epoch, store.create_preset_draft,
            source_case_id=run.get("staff_case_id"),
            source_question=question,
            staff_reply=staff_reply,
            mode=proposal.mode,
            target_preset_id=proposal.target_preset_id,
            preset_id=proposal.preset_id,
            title=proposal.title,
            aliases=proposal.aliases,
            applicability=proposal.applicability,
            body=proposal.body,
            ai_generation_note=proposal.note,
            created_by=principal.username,
        )
        if draft is None:
            return _redirect_admin("not-found")
        return _redirect_presets("saved", tab="draft")

    @router.post("/dashboard/admin/triage/{run_id}/to-feedback")
    async def convert_triage_to_feedback(request: Request, run_id: int) -> Response:
        epoch = _request_history_epoch(request)
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "admin access required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")
        if run_id < 1 or run_id > _MAX_SQLITE_INTEGER:
            return _redirect_admin("invalid")
        converted = await asyncio.to_thread(
            store.apply_to_history, epoch, store.convert_triage_run_to_feedback,
            run_id,
            operator_username=principal.username,
        )
        if converted is None:
            return _redirect_admin("not-found")
        if converted.get("revoked_rule_id") is not None:
            responder = _responder_from_request(request)
            if responder is not None and hasattr(responder, "reload_learned_rules"):
                await asyncio.to_thread(responder.reload_learned_rules)
        return _redirect_admin(
            "triage-already-feedback" if converted.get("already_existed") else "triage-to-feedback"
        )

    @router.post("/dashboard/admin/triage/{run_id}/to-staff")
    async def escalate_triage_to_staff(request: Request, run_id: int) -> Response:
        epoch = _request_history_epoch(request)
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "admin access required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")
        if run_id < 1 or run_id > _MAX_SQLITE_INTEGER:
            return _redirect_admin("invalid")
        escalated = await asyncio.to_thread(
            store.apply_to_history, epoch, store.escalate_triage_run_to_staff_case,
            run_id,
            operator_username=principal.username,
        )
        if escalated is None:
            return _redirect_admin("not-found")
        if escalated.get("revoked_rule_id") is not None:
            responder = _responder_from_request(request)
            if responder is not None and hasattr(responder, "reload_learned_rules"):
                await asyncio.to_thread(responder.reload_learned_rules)
        return _redirect_admin(
            "triage-already-staff" if escalated.get("already_existed") else "triage-to-staff"
        )

    @router.post("/dashboard/admin/triage/{run_id}/learn-rule")
    async def learn_rule_from_triage(request: Request, run_id: int) -> Response:
        epoch = _request_history_epoch(request)
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "admin access required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await compat_dashboard._read_form(request, max_bytes=8192)
        if form is None:
            return _plain_error(400, "invalid form")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")
        if run_id < 1 or run_id > _MAX_SQLITE_INTEGER:
            return _redirect_admin("invalid")
        run = await asyncio.to_thread(store.apply_to_history, epoch, store.get_triage_run, run_id)
        if run is None:
            return _redirect_admin("not-found")

        raw_target = form.get("target", "").strip()
        pattern = form.get("pattern", "").strip()
        if not raw_target or not pattern:
            return _redirect_admin("invalid")
        try:
            target_kind, target_id = parse_target_key(raw_target)
        except ValueError:
            return _redirect_admin("invalid")
        if target_kind not in VALID_LEARNED_TARGET_KINDS or target_kind == "onsite":
            return _redirect_admin("invalid")

        catalog = _active_preset_catalog(request)
        if target_kind == "preset" and catalog.get_by_id(target_id) is None:
            return _redirect_admin("invalid")

        responder = _responder_from_request(request)
        pipeline = getattr(request.app.state, "support_pipeline", None)
        gray_kw = str(
            getattr(responder, "gray_enroll_keyword", "")
            or getattr(pipeline, "gray_enroll_keyword", "")
            or ""
        ).strip()
        alias_owners = build_preset_alias_owner_map(catalog)
        extra_guard_kwargs = _filter_supported_kwargs(
            validate_exact_candidate,
            {"policy_catalog": _active_policy_catalog(request, store)},
        )
        ok, block_reason, _ = validate_exact_candidate(
            pattern,
            target_kind=target_kind,
            target_id=target_id,
            existing_preset_aliases=alias_owners,
            gray_enroll_keyword=gray_kw,
            filter_rule_catalog=_active_filter_rule_catalog(request, store),
            **extra_guard_kwargs,
        )
        if not ok:
            return _redirect_admin("triage-learn-blocked", reason=block_reason)

        route_map = {
            "preset": "tier1_preset",
            "greeting": "greeting",
            "vague_complaint": "vague_complaint",
            "unknown": "unknown",
            "invalid": "false_alarm",
        }
        mapped_route = route_map.get(target_kind, "ok")
        existing_fb = run.get("audit_feedback") if isinstance(run.get("audit_feedback"), Mapping) else None
        existing_note = str(existing_fb.get("note") or "").strip() if existing_fb else ""

        def learn() -> dict[str, Any] | None:
            store.create_manual_learned_rule(
                target_kind=target_kind, target_id=target_id, match_type="exact",
                pattern=pattern, operator_username=principal.username,
            )
            return store.upsert_triage_feedback(
                run_id=run_id, expected_route=mapped_route, note=existing_note,
                operator_username=principal.username,
            )

        try:
            if await asyncio.to_thread(store.apply_to_history, epoch, learn) is None:
                return _redirect_admin("not-found")
        except ValueError as exc:
            if "duplicate_pattern" in str(exc):
                return _redirect_admin("triage-rule-conflict")
            return _redirect_admin("invalid")
        if responder is not None and hasattr(responder, "reload_learned_rules"):
            await asyncio.to_thread(responder.reload_learned_rules)
        return _redirect_admin("triage-rule-learned")
    return _request_history_epoch
