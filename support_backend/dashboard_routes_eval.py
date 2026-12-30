"""Register dashboard routes for eval in declaration order."""

from __future__ import annotations

from fastapi import APIRouter

from frontend.dashboard_eval import (
    EVAL_EXTRA_CSS,
    render_eval_workbench,
)
from .eval_schema import (
    EvalCase,
    EvalFixture,
    EvidenceRef,
)
from .eval_workspace import (
    EvalWorkspace,
    eval_seed_cases_path,
)
from fastapi.responses import (
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
    Response,
)
from collections.abc import Mapping
from .model_config import ModelRegistry
from pathlib import Path
from fastapi import Request
from .llm_client import UnifiedModelRouter
from frontend.dashboard_scripts import _EVAL_PROGRESS_SCRIPT
from .dashboard_csp import (
    _EVAL_SECURITY_HEADERS,
    _SECURITY_HEADERS,
)
from .dashboard_page_support import (
    _MAX_FORM_BYTES,
    _MAX_RICH_FORM_BYTES,
    _UTC8,
    _current_path_from_request,
    _theme_from_request,
)
from .dashboard_request_utils import (
    _csrf_valid,
    _eval_dir_from_request,
    _extra_asset_paths_from_request,
    _filter_supported_kwargs,
    _prompt_policy_dirs_from_request,
    _rag_paths_from_request,
    _site_branding_from_request,
)
from .dashboard_page_data import _open_case_counts, _staff_feedback_badge_count
from frontend.dashboard_shell import _page_frame
from .dashboard_csp import _response
from .dashboard_security import (
    _plain_error,
    _responder_from_request,
    _store_from_request,
)
import asyncio
import os
import re
from datetime import datetime
from urllib.parse import quote

from typing import Any
from collections.abc import Sequence

def register_routes(router: APIRouter, *, _auth, settings):
    from . import dashboard as compat_dashboard


    def _model_registry_and_router_from_request(
        request: Request,
    ) -> tuple[ModelRegistry, UnifiedModelRouter]:
        reg = getattr(request.app.state, "model_registry", None)
        router_obj = getattr(request.app.state, "model_router", None)
        if isinstance(reg, ModelRegistry) and isinstance(router_obj, UnifiedModelRouter):
            return reg, router_obj
        root = Path(__file__).resolve().parents[1]
        store = _store_from_request(request)
        cfg_raw = os.environ.get("SUPPORT_MODELS_CONFIG_PATH", "").strip()
        if cfg_raw:
            cfg_path = Path(cfg_raw)
        elif store is not None and getattr(store, "db_path", None):
            cfg_path = Path(store.db_path).parent / "models.json"
        else:
            cfg_path = root / "data" / "models.json"
        if not isinstance(reg, ModelRegistry):
            reg = ModelRegistry(cfg_path)
            request.app.state.model_registry = reg
        if not isinstance(router_obj, UnifiedModelRouter):
            router_obj = UnifiedModelRouter(reg)
            request.app.state.model_router = router_obj
        return reg, router_obj

    def _eval_workspace_from_request(request: Request) -> EvalWorkspace:
        root = Path(__file__).resolve().parents[1]
        store = _store_from_request(request)
        responder = _responder_from_request(request)
        corpus_dir, dynamic_corpus_dir, dyn_presets, active_index_dir, runtime_index_dir, _ = (
            _rag_paths_from_request(request, store)
        )
        resolved_index_dir = (
            active_index_dir
            if active_index_dir is not None
            else (root / "rag-poc" / "index_v2")
        )
        if not resolved_index_dir.is_absolute() and not resolved_index_dir.exists():
            candidate_idx = root / resolved_index_dir
            if candidate_idx.exists():
                resolved_index_dir = candidate_idx

        templates_dir, filters_dir, _ = _extra_asset_paths_from_request(request, store)
        prompts_dir, policies_dir = _prompt_policy_dirs_from_request(request, store)
        existing = getattr(request.app.state, "eval_workspace", None)
        if isinstance(existing, EvalWorkspace):
            if getattr(request.app.state, "_eval_workspace_managed", False):
                if store is not None or responder is not None or (runtime_index_dir / "docstore.json").is_file():
                    with existing._lock:
                        existing.runtime_index_dir = runtime_index_dir
                        existing.dynamic_corpus_dir = dynamic_corpus_dir
                        existing.templates_dir = templates_dir
                        existing.filters_dir = filters_dir
                        if hasattr(existing, "prompts_dir"):
                            existing.prompts_dir = prompts_dir
                        if hasattr(existing, "policies_dir"):
                            existing.policies_dir = policies_dir
            return existing

        static_index_dir = resolved_index_dir
        if static_index_dir == runtime_index_dir:
            static_index_raw = os.environ.get("SUPPORT_INDEX_DIR", "rag-poc/index_v2").strip()
            static_index_dir = Path(static_index_raw) if static_index_raw else (root / "rag-poc" / "index_v2")
            if not static_index_dir.is_absolute() and not static_index_dir.exists():
                candidate_static = root / static_index_dir
                if candidate_static.exists():
                    static_index_dir = candidate_static

        _, model_router = _model_registry_and_router_from_request(request)
        runtime_dir = _eval_dir_from_request(request, store)
        resolved_corpus_dir = corpus_dir
        if not resolved_corpus_dir.is_absolute() and not resolved_corpus_dir.exists():
            candidate_corpus = root / resolved_corpus_dir
            if candidate_corpus.exists():
                resolved_corpus_dir = candidate_corpus
        db_path = Path(store.db_path) if store is not None and getattr(store, "db_path", None) else None
        eval_extra = _filter_supported_kwargs(
            EvalWorkspace.__init__,
            {"prompts_dir": prompts_dir, "policies_dir": policies_dir},
        )
        ws = EvalWorkspace(
            static_cases_path=eval_seed_cases_path(),
            runtime_dir=runtime_dir,
            corpus_dir=resolved_corpus_dir,
            dynamic_corpus_dir=dynamic_corpus_dir,
            index_dir=static_index_dir,
            runtime_index_dir=runtime_index_dir,
            dynamic_presets_dir=dyn_presets,
            templates_dir=templates_dir,
            filters_dir=filters_dir,
            db_path=db_path,
            model_router=model_router,
            **eval_extra,
        )
        request.app.state.eval_workspace = ws
        request.app.state._eval_workspace_managed = True
        return ws

    def _count_eval_report_files(ws: EvalWorkspace) -> int:
        reports_dir = getattr(ws, "reports_dir", None)
        if not isinstance(reports_dir, Path) or not reports_dir.is_dir():
            return 0
        return min(20, sum(1 for _ in reports_dir.glob("*.json")))

    def _count_eval_cached_candidates(ws: EvalWorkspace) -> int:
        cand_path = getattr(ws, "candidates_path", None)
        if not isinstance(cand_path, Path) or not cand_path.is_file():
            return 0
        try:
            with cand_path.open(encoding="utf-8") as lines:
                return sum(1 for line in lines if line.strip())
        except OSError:
            return 0

    def _redirect_eval(
        result: str,
        *,
        tab: str = "runs",
        report_id: str = "",
        msg: str = "",
    ) -> RedirectResponse:
        params: list[str] = [f"tab={quote(tab, safe='')}"]
        if report_id:
            params.append(f"report_id={quote(report_id, safe='._-')}")
        if result:
            params.append(f"result={quote(result, safe='-_')}")
        if msg:
            params.append(f"msg={quote(msg[:180], safe='')}")
        return RedirectResponse(
            "/dashboard/eval?" + "&".join(params),
            status_code=303,
            headers=_SECURITY_HEADERS,
        )

    def _eval_notice(result: str, msg: str = "") -> tuple[str, str]:
        mapping: dict[str, tuple[str, str]] = {
            "det-pass": ("离线规则层（deterministic）评测已完成，全部门控通过。", "success"),
            "det-fail": ("离线规则层（deterministic）评测完成，存在未通过项，请查看下方明细。", "warn"),
            "started": ("在线评测任务已在后台启动，进度条将自动实时刷新。", "info"),
            "eval-done": ("在线评测任务已完成，已加载最新评测报告。", "success"),
            "eval-failed": (msg or "后台评测任务执行异常中断，请查看下方错误详情。", "error"),
            "busy": ("已有评测任务正在运行，请等待当前任务完成后再启动新任务。", "warn"),
            "saved": ("评测题已保存至统一题库并即时生效。", "success"),
            "deleted": ("已从题库移除该评测题。", "success"),
            "not-found": ("未找到指定的评测题。", "warn"),
            "scanned": ("已完成只读脱敏扫描，请审核下方候选样本。", "success"),
            "invalid": ("提交参数格式有误，请检查后重试。", "error"),
            "error": (msg or "操作执行失败，请检查配置或输入参数。", "error"),
        }
        if result in mapping:
            base_msg, kind = mapping[result]
            if msg and result != "error":
                return f"{base_msg}（{msg}）", kind
            return base_msg, kind
        return "", "info"

    def _parse_eval_fixture_from_form(
        form: Mapping[str, str], *, existing: EvalFixture = EvalFixture(),
    ) -> EvalFixture:
        def field_value(name: str, original: str) -> str:
            value = form.get(name, original).replace("\r\n", "\n").replace("\r", "\n").strip()
            # Browsers normalize textarea line endings during submission.
            return original if value == original.replace("\r\n", "\n").replace("\r", "\n") else value

        kind = form.get("fixture_kind", existing.kind).strip().lower()
        if kind == "active_clarification":
            oq = field_value("original_question", existing.original_question)
            cp = field_value("clarify_prompt", existing.clarify_prompt)
            if oq and cp:
                return EvalFixture(kind=kind, original_question=oq, clarify_prompt=cp)
        elif kind == "active_staff_case":
            summary = field_value("case_summary", existing.case_summary)
            case_status = form.get("case_status", existing.case_status).strip().lower()
            if case_status not in ("open", "replied"):
                case_status = "replied"
            messages = existing.recent_messages
            if summary and not messages:
                messages = ({"role": "reader", "content": summary},)
            for i in range(len(messages) - 1, -1, -1):
                msg = messages[i]
                if msg["role"] != "staff":
                    continue
                last_staff = field_value("last_staff_reply", msg["content"])
                if last_staff != msg["content"]:
                    replacement = ({**msg, "content": last_staff},) if last_staff else ()
                    messages = (*messages[:i], *replacement, *messages[i + 1:])
                break
            else:
                last_staff = field_value("last_staff_reply", "")
                if last_staff:
                    messages += ({"role": "staff", "content": last_staff},)
            if summary and messages:
                return EvalFixture(
                    kind=kind,
                    case_status=case_status,
                    case_summary=summary,
                    recent_messages=messages,
                )
        return EvalFixture()

    @router.get("/dashboard/eval", response_class=HTMLResponse)
    async def eval_workbench_page(request: Request) -> Response:
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "administrator access required")

        ws = _eval_workspace_from_request(request)
        tab = (request.query_params.get("tab") or "runs").strip().lower()
        if tab not in ("runs", "cases", "sandbox", "candidates"):
            tab = "runs"
        report_id = (request.query_params.get("report_id") or "").strip()
        split_filter = (request.query_params.get("split") or "all").strip().lower()
        category_filter = (request.query_params.get("category") or "all").strip().lower()
        status_filter = (request.query_params.get("status") or "all").strip().lower()
        query_filter = (request.query_params.get("q") or "").strip()
        result_code = (request.query_params.get("result") or "").strip()
        result_msg = (request.query_params.get("msg") or "").strip()[:200]
        notice, notice_kind = _eval_notice(result_code, result_msg)

        cases = await asyncio.to_thread(ws.load_cases, split="all")
        corpus_gap_warnings: Sequence[str] = ()
        if tab == "cases":
            validation = await asyncio.to_thread(
                compat_dashboard.validate_eval_cases,
                cases,
                corpus_dir=ws.corpus_dir,
                dynamic_corpus_dir=ws.dynamic_corpus_dir,
                dynamic_presets_dir=ws.dynamic_presets_dir,
            )
            corpus_gap_warnings = validation.corpus_gap_warnings
        if tab == "runs":
            history_reports: Sequence[Mapping[str, Any]] = await asyncio.to_thread(ws.list_reports, limit=20)
            history_count: int | None = None
            active_report = await asyncio.to_thread(ws.load_report, report_id or None)
            running_job = ws.get_running_job()
        else:
            history_reports = ()
            history_count = await asyncio.to_thread(_count_eval_report_files, ws)
            active_report = None
            running_job = None

        if tab == "candidates":
            candidates: Sequence[Mapping[str, Any]] = await asyncio.to_thread(ws.load_cached_candidates)
            candidates_count: int | None = None
        else:
            candidates = ()
            candidates_count = await asyncio.to_thread(_count_eval_cached_candidates, ws)

        prefill_case: dict[str, Any] | None = None
        prefill_q = (request.query_params.get("prefill_q") or "").strip()
        prefill_action = (request.query_params.get("prefill_action") or "").strip()
        prefill_case_id = (request.query_params.get("prefill_case_id") or "").strip()
        if prefill_case_id:
            for item in cases:
                if item.case_id == prefill_case_id:
                    prefill_case = {
                        "case_id": item.case_id,
                        "split": item.split,
                        "category": "answer" if prefill_action == "answer" else item.category,
                        "intent_group": item.intent_group,
                        "question": item.question,
                        "msg_type": item.msg_type,
                        "event": item.event,
                        "expected_action": prefill_action or item.expected_action,
                        "expected_preset_ids": ", ".join(item.expected_preset_ids),
                        "evidence_file": item.evidence_refs[0].file_name if item.evidence_refs else "",
                        "evidence_section": item.evidence_refs[0].section_title if item.evidence_refs else "",
                        "must_include_any": "\n".join(" | ".join(g) for g in item.must_include_any),
                        "must_not_include": ", ".join(item.must_not_include),
                        "abstain_reason": "" if prefill_action == "answer" else item.abstain_reason,
                        "gap_topic": "" if prefill_action == "answer" else item.gap_topic,
                        "gap_keywords": "" if prefill_action == "answer" else ", ".join(item.gap_keywords),
                        "expect_staff_todo": (
                            "false"
                            if prefill_action == "answer"
                            else ("" if item.expect_staff_todo is None else str(item.expect_staff_todo).lower())
                        ),
                        "fixture": item.fixture.to_dict() if item.fixture.kind else {},
                    }
                    break
        elif prefill_q:
            max_case_num = 0
            for existing_item in cases:
                num_match = re.match(r"^(?:eval|dyn|custom)_(\d+)$", existing_item.case_id)
                if num_match is not None:
                    max_case_num = max(max_case_num, int(num_match.group(1)))
            next_num = max(max_case_num, len(cases)) + 1
            prefill_case = {
                "case_id": f"eval_{next_num:03d}",
                "split": "dev",
                "category": (
                    prefill_action
                    if prefill_action in ("answer", "clarify", "staff", "abstain")
                    else "staff"
                ),
                "intent_group": f"intake_{next_num:03d}",
                "question": prefill_q,
                "expected_action": prefill_action or "staff",
            }

        sandbox_defaults = {"question": query_filter} if (tab == "sandbox" and query_filter) else None
        main_html = render_eval_workbench(
            active_tab=tab,
            active_report=active_report,
            history_reports=history_reports,
            history_count=history_count,
            running_job=running_job,
            cases=cases,
            corpus_gap_warnings=corpus_gap_warnings,
            sandbox_form_defaults=sandbox_defaults,
            candidates=candidates,
            candidates_count=candidates_count,
            prefill_case=prefill_case,
            split_filter=split_filter,
            category_filter=category_filter,
            status_filter=status_filter,
            query_filter=query_filter,
            notice=notice,
            notice_kind=notice_kind,
            current_username=principal.username,
        )
        return _response(
            _page_frame(
                principal=principal,
                active="eval",
                main=main_html,
                footer="评测工作台",
                script=_EVAL_PROGRESS_SCRIPT,
                extra_css=EVAL_EXTRA_CSS,
                theme=_theme_from_request(request),
                current_path=_current_path_from_request(request, default="/dashboard/eval"),
                open_case_counts=_open_case_counts(_store_from_request(request)),
                staff_feedback_badge_count=_staff_feedback_badge_count(principal, _store_from_request(request)),
                site_branding=_site_branding_from_request(request, _store_from_request(request)),
            ),
            headers=_EVAL_SECURITY_HEADERS,
        )

    @router.get("/dashboard/eval/status")
    async def eval_status_json(request: Request) -> Response:
        _, error = await _auth(request, require_admin=True)
        if error is not None:
            return error
        ws = _eval_workspace_from_request(request)
        snapshot = await asyncio.to_thread(ws.get_job_status_snapshot)
        return JSONResponse(snapshot, headers=_SECURITY_HEADERS)

    @router.post("/dashboard/eval/run")
    async def eval_run_action(request: Request) -> Response:
        _, error = await _auth(request, require_admin=True)
        if error is not None:
            return error
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await compat_dashboard._read_form(request, max_bytes=_MAX_FORM_BYTES, max_fields=16)
        if form is None:
            return _plain_error(400, "invalid form")
        ws = _eval_workspace_from_request(request)
        layer = form.get("layer", "deterministic").strip().lower()
        split = form.get("split", "all").strip().lower()
        try:
            retry_errors = int(form.get("retry_errors", "0").strip() or "0")
            concurrency = int(form.get("concurrency", "1").strip() or "1")
        except ValueError:
            return _redirect_eval("invalid", tab="runs")
        use_judge = form.get("use_judge", "").strip().lower() in ("1", "true", "on", "yes")
        try:
            report_id, _job = await asyncio.to_thread(
                ws.run_sync_or_start_job,
                layer=layer,
                split=split,
                retry_errors=retry_errors,
                concurrency=concurrency,
                use_judge=use_judge,
            )
        except RuntimeError:
            return _redirect_eval("busy", tab="runs")
        except ValueError as exc:
            return _redirect_eval("error", tab="runs", msg=str(exc))
        except Exception:
            return _redirect_eval("error", tab="runs")

        if report_id is not None:
            loaded = await asyncio.to_thread(ws.load_report, report_id)
            code = "det-pass" if loaded and loaded.get("passed") else "det-fail"
            return _redirect_eval(code, tab="runs", report_id=report_id)
        return _redirect_eval("started", tab="runs")

    def _save_eval_case_from_form(ws: EvalWorkspace, form: Mapping[str, str]) -> None:
        with ws.case_bank_lock:
            case_id = form.get("case_id", "").strip()
            split = form.get("split", "dev").strip().lower()
            category = form.get("category", "answer").strip().lower()
            intent_group = form.get("intent_group", "").strip()
            question = form.get("question", "").strip()
            expected_action = form.get("expected_action", "answer").strip().lower()

            existing_case = next((item for item in ws.load_cases(split="all") if item.case_id == case_id), None)

            preset_ids = tuple(
                p.strip() for p in re.split(r"[,，\n]+", form.get("expected_preset_ids", "")) if p.strip()
            )
            ev_file = form.get("evidence_file", "").strip()
            ev_sec = form.get("evidence_section", "").strip()
            evidence_refs = existing_case.evidence_refs if existing_case is not None else ()
            if not ev_file or not ev_sec:
                evidence_refs = evidence_refs[1:]
            elif (
                not evidence_refs
                or evidence_refs[0].file_name != ev_file
                or evidence_refs[0].section_title != ev_sec
            ):
                evidence_refs = (EvidenceRef(file_name=ev_file, section_title=ev_sec), *evidence_refs[1:])
            must_include: list[tuple[str, ...]] = []
            for raw_line in form.get("must_include_any", "").splitlines():
                tokens = tuple(t.strip() for t in re.split(r"[|｜,，]+", raw_line) if t.strip())
                if tokens:
                    must_include.append(tokens)
            must_not = tuple(
                t.strip() for t in re.split(r"[,，\n]+", form.get("must_not_include", "")) if t.strip()
            )
            abstain_reason = form.get("abstain_reason", "").strip().lower()
            gap_topic = form.get("gap_topic", "").strip()
            gap_keywords = tuple(
                t.strip() for t in re.split(r"[,，\n]+", form.get("gap_keywords", "")) if t.strip()
            )
            todo_raw = form.get("expect_staff_todo", "").strip().lower()
            expect_staff_todo: bool | None = (
                True if todo_raw == "true" else (False if todo_raw == "false" else None)
            )
            existing_fixture = existing_case.fixture if existing_case is not None else EvalFixture()
            fixture = _parse_eval_fixture_from_form(form, existing=existing_fixture)
            if not fixture.kind and form.get("fixture_kind", existing_fixture.kind).strip() not in ("", "none"):
                raise ValueError("请填写所选多轮状态夹具的必填字段")
            case = EvalCase(
                case_id=case_id,
                split=split,
                category=category,
                intent_group=intent_group,
                question=question,
                expected_action=expected_action,
                msg_type=form.get("msg_type", existing_case.msg_type if existing_case is not None else "text").strip() or "text",
                event=form.get("event", existing_case.event if existing_case is not None else "").strip(),
                expected_filter_category=(
                    existing_case.expected_filter_category if existing_case is not None else ""
                ),
                expect_exact_alias=(
                    existing_case.expect_exact_alias if existing_case is not None else None
                ),
                expected_preset_ids=preset_ids,
                evidence_refs=evidence_refs,
                must_include_any=tuple(must_include),
                must_not_include=must_not,
                abstain_reason=abstain_reason,
                gap_topic=gap_topic,
                gap_keywords=gap_keywords,
                expect_staff_todo=expect_staff_todo,
                fixture=fixture,
                reference_points=(
                    existing_case.reference_points if existing_case is not None else ()
                ),
                notes=existing_case.notes if existing_case is not None else "",
            )
            if not case.case_id or not case.intent_group:
                raise ValueError("题号和意图组为必填项")
            if case.msg_type == "text" and not case.question:
                raise ValueError("文本消息必须填写测试问题正文")
            ws.save_case(case)

    @router.post("/dashboard/eval/cases/save")
    async def eval_save_case_action(request: Request) -> Response:
        _, error = await _auth(request, require_admin=True)
        if error is not None:
            return error
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await compat_dashboard._read_form(request, max_bytes=_MAX_RICH_FORM_BYTES, max_fields=32)
        if form is None:
            return _plain_error(400, "invalid form")
        ws = _eval_workspace_from_request(request)

        try:
            await asyncio.to_thread(_save_eval_case_from_form, ws, form)
        except ValueError as exc:
            return _redirect_eval("error", tab="cases", msg=str(exc))
        except Exception:
            return _redirect_eval("error", tab="cases")
        return _redirect_eval("saved", tab="cases")

    @router.post("/dashboard/eval/cases/delete")
    async def eval_delete_case_action(request: Request) -> Response:
        _, error = await _auth(request, require_admin=True)
        if error is not None:
            return error
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await compat_dashboard._read_form(request, max_bytes=_MAX_FORM_BYTES, max_fields=8)
        if form is None:
            return _plain_error(400, "invalid form")
        ws = _eval_workspace_from_request(request)
        case_id = form.get("case_id", "").strip()
        removed = await asyncio.to_thread(ws.delete_case, case_id)
        return _redirect_eval("deleted" if removed else "not-found", tab="cases")

    @router.get("/dashboard/eval/cases/export")
    async def eval_export_cases_action(request: Request) -> Response:
        _, error = await _auth(request, require_admin=True)
        if error is not None:
            return error
        ws = _eval_workspace_from_request(request)
        payload = await asyncio.to_thread(ws.export_cases_jsonl)
        stamp = datetime.now(_UTC8).strftime("%Y%m%d-%H%M%S")
        headers = {
            **_EVAL_SECURITY_HEADERS,
            "Content-Disposition": f'attachment; filename="eval-cases-{stamp}.jsonl"',
        }
        return Response(
            content=payload.encode("utf-8"),
            media_type="application/x-ndjson; charset=utf-8",
            headers=headers,
        )

    @router.post("/dashboard/eval/sandbox", response_class=HTMLResponse)
    async def eval_sandbox_action(request: Request) -> Response:
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "administrator access required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await compat_dashboard._read_form(request, max_bytes=_MAX_RICH_FORM_BYTES, max_fields=20)
        if form is None:
            return _plain_error(400, "invalid form")
        ws = _eval_workspace_from_request(request)
        question = form.get("question", "").strip()
        msg_type = form.get("msg_type", "text").strip().lower() or "text"
        event = form.get("event", "").strip()
        fixture = _parse_eval_fixture_from_form(form)
        responder = _responder_from_request(request)
        dc = getattr(responder, "decision_client", None) if responder is not None else None
        kr = getattr(responder, "knowledge_responder", None) if responder is not None else None

        sandbox_result = await asyncio.to_thread(
            ws.run_sandbox_probe,
            question=question,
            msg_type=msg_type,
            event=event,
            fixture=fixture,
            decision_client=dc,
            knowledge_responder=kr,
        )
        cases = await asyncio.to_thread(ws.load_cases, split="all")
        history_count = await asyncio.to_thread(_count_eval_report_files, ws)
        candidates_count = await asyncio.to_thread(_count_eval_cached_candidates, ws)
        sandbox_err = (
            str(sandbox_result.get("error") or "").strip()
            if isinstance(sandbox_result, Mapping)
            else ""
        )
        sandbox_notice = (
            f"沙盒执行异常：{sandbox_err}"
            if sandbox_err
            else "沙盒试跑已完成（全流程隔离临时库，未写入生产库且未向微信发信）。"
        )
        sandbox_notice_kind = "error" if sandbox_err else "info"
        main_html = render_eval_workbench(
            active_tab="sandbox",
            history_count=history_count,
            cases=cases,
            corpus_gap_warnings=(),
            sandbox_result=sandbox_result,
            sandbox_form_defaults=dict(form),
            candidates_count=candidates_count,
            notice=sandbox_notice,
            notice_kind=sandbox_notice_kind,
            current_username=principal.username,
        )
        return _response(
            _page_frame(
                principal=principal,
                active="eval",
                main=main_html,
                footer="评测工作台",
                script=_EVAL_PROGRESS_SCRIPT,
                extra_css=EVAL_EXTRA_CSS,
                theme=_theme_from_request(request),
                current_path="/dashboard/eval?tab=sandbox",
                open_case_counts=_open_case_counts(_store_from_request(request)),
                staff_feedback_badge_count=_staff_feedback_badge_count(principal, _store_from_request(request)),
                site_branding=_site_branding_from_request(request, _store_from_request(request)),
            ),
            headers=_EVAL_SECURITY_HEADERS,
        )

    @router.post("/dashboard/eval/candidates/scan")
    async def eval_scan_candidates_action(request: Request) -> Response:
        _, error = await _auth(request, require_admin=True)
        if error is not None:
            return error
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await compat_dashboard._read_form(request, max_bytes=_MAX_FORM_BYTES, max_fields=8)
        if form is None:
            return _plain_error(400, "invalid form")
        ws = _eval_workspace_from_request(request)
        try:
            days = int(form.get("days", "7").strip() or "7")
            limit = int(form.get("limit", "100").strip() or "100")
            min_conf = float(form.get("min_confidence", "0.75").strip() or "0.75")
            summary = await asyncio.to_thread(
                ws.scan_candidates,
                days=days,
                limit=limit,
                min_confidence=min_conf,
            )
        except ValueError as exc:
            return _redirect_eval("error", tab="candidates", msg=str(exc))
        except Exception:
            return _redirect_eval("error", tab="candidates")
        return _redirect_eval(
            "scanned",
            tab="candidates",
            msg=f"共提取 {summary.get('exported_count', 0)} 条去重脱敏样本",
        )
    return _model_registry_and_router_from_request
