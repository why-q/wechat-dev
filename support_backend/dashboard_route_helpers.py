"""Dashboard route helpers helpers."""

from __future__ import annotations

from .dashboard_logs_common import (
    LOG_WINDOW_SECONDS,
    VALID_LOG_PAGE_SIZES,
)
from fastapi.responses import RedirectResponse
from .monitor import (
    SERVICE_SPECS_BY_KEY,
    ServiceMonitor,
)
from .runtime_logs import (
    VALID_LOG_LEVELS,
    normalize_component,
)
from .dashboard_page_support import (
    _MAX_SQLITE_INTEGER,
    _parse_positive_page,
)
from .dashboard_csp import _SECURITY_HEADERS
from .dashboard_request_utils import (
    _filter_supported_kwargs,
    _parse_non_negative_notice_int,
    _rag_paths_from_request,
)
from .dashboard_security import (
    _responder_from_request,
    _store_from_request,
)
from .preset_workflow import maybe_scan_preset_draft
from urllib.parse import quote

from typing import Any
from collections.abc import Mapping
from .policies import PolicyCatalog
from .presets import PresetCatalog
from .dashboard_page_support import PresetLlmFn
from .prompts import PromptCatalog
from fastapi import Request
from .db import SupportStore

def _rag_notice_from_params(params: Mapping[str, str]) -> tuple[str, str]:
    result = (params.get("result") or "").strip().lower()
    if not result:
        return "", "info"
    saved = _parse_non_negative_notice_int(params.get("saved"), default=0)
    skipped = _parse_non_negative_notice_int(params.get("skipped"), default=0)
    if result == "uploaded":
        if skipped > 0:
            return f"已成功导入 {saved} 篇 Markdown 文档到暂存区，跳过 {skipped} 个无效文件。", "warn"
        return f"已成功导入 {saved} 篇 Markdown 文档到暂存区（未自动改动线上向量索引）。", "success"
    if result == "upload-archive-full":
        capacity_notice = "暂存目录已达容量上限，请先分流或移除暂存文档。"
        if saved:
            return f"已导入 {saved} 个 Markdown 文件，跳过 {skipped} 个文件。{capacity_notice}", "warn"
        return capacity_notice, "error"
    if result == "upload-empty":
        return "没有可保存的有效 .md 文件（仅支持 UTF-8 编码、≤ 512 KiB 的 .md / .markdown 文件）。", "error"
    if result == "upload-too-large":
        return "上传总大小超过 4 MiB 上限，请分批上传。", "error"
    if result == "deleted":
        return "已从暂存区移除该文档。", "success"
    if result == "edited":
        return "格式校验通过，已保存暂存 Markdown 文档。", "success"
    if result == "preset-saved":
        return "固定答案卡片已通过 Markdown 校验并保存，已热重载生效。", "success"
    if result == "preset-created":
        return "新 1. 标准答案卡片已通过确定性校验并发布，已热重载生效。", "success"
    if result == "preset-deleted":
        return "已移除该 1. 标准答案卡片并热重载生效。", "success"
    if result == "preset-delete-failed":
        return "移除标准答案卡片后重载失败，已自动回滚原文件，请检查日志后重试。", "error"
    if result == "preset-no-dir":
        return "未配置动态预设目录，无法保存固定答案卡片。", "error"
    if result == "corpus-saved":
        return "文档已通过格式校验并保存至语料目录。", "success"
    if result == "corpus-saved-rebuild":
        return "0. 向量检索文档已保存，正在后台自动重建向量索引并热重载。", "success"
    if result == "corpus-created":
        return "新语料文档已创建并保存。", "success"
    if result == "corpus-created-rebuild":
        return "新 0. 向量检索文档已创建，正在后台自动重建向量索引并热重载。", "success"
    if result == "template-saved":
        return "固定回复模板已通过校验并保存。", "success"
    if result == "template-created":
        return "自定义固定回复模板已创建，不会自动发送。", "success"
    if result == "template-reset":
        return "系统必选固定模板已恢复为默认文案并立即生效。", "success"
    if result == "template-deleted":
        return "已移除该自定义固定模板。", "success"
    if result == "template-protected":
        return "系统必选固定模板受保护，禁止删除；如需还原请点击「恢复默认」。", "error"
    if result == "filter-saved":
        return "过滤规则已通过安全与回归校验并保存，已立即热重载生效。", "success"
    if result == "filter-created":
        return "新过滤规则已通过校验并创建，已立即热重载生效。", "success"
    if result == "filter-toggled-on":
        return "过滤规则已启用并立即热重载生效。", "success"
    if result == "filter-toggled-off":
        return "过滤规则已停用并立即热重载生效。", "success"
    if result == "filter-reset":
        return "过滤规则已恢复为默认配置并热重载生效。", "success"
    if result == "filter-deleted":
        return "已移除该过滤规则并热重载生效。", "success"
    if result == "filter-protected":
        return "内置过滤规则不能移除。可编辑、启停或恢复默认。", "error"
    if result == "filter-regression-blocked":
        return "该高风险过滤规则变更触发了评测题库回归拦截，操作已中止；请进入规则编辑页查看具体冲突用例。", "error"
    if result == "filter-regression-unavailable":
        return "评测题库不可用，无法校验高风险过滤规则，操作已中止。请修复题库后重试，或在规则编辑页确认跳过校验。", "error"
    if result == "base-context-saved":
        return "馆内常识（BASE.md）已保存并重新加载。", "success"
    if result == "prompt-saved":
        return "LLM 提示词已通过校验并保存。", "success"
    if result == "prompt-created":
        return "自定义 LLM 提示词已创建，不参与模型调用。", "success"
    if result == "prompt-reset":
        return "系统必需提示词已恢复为默认配置并立即生效。", "success"
    if result == "prompt-deleted":
        return "已移除该自定义 LLM 提示词。", "success"
    if result == "prompt-protected":
        return "系统必需提示词受保护，禁止删除；如需还原请点击「恢复默认」。", "error"
    if result == "policy-saved":
        return "策略规则已通过校验并保存。", "success"
    if result == "policy-created":
        return "自定义策略规则已创建，不会自动执行。", "success"
    if result == "policy-reset":
        return "系统必需策略规则已恢复为默认配置并立即生效。", "success"
    if result == "policy-deleted":
        return "已移除该自定义策略规则。", "success"
    if result == "policy-protected":
        return "系统必需策略规则受保护，禁止删除；如需还原请点击「恢复默认」。", "error"
    if result == "imported":
        if skipped > 0:
            return f"已成功导入 {saved} 个 Markdown 资产并热重载生效，跳过 {skipped} 个无效或未通过校验的文件。", "warn"
        return f"已成功导入 {saved} 个 Markdown 资产并热重载生效。", "success"
    if result == "imported-rebuild":
        if skipped > 0:
            return f"已导入 {saved} 个 Markdown 资产并触发后台向量索引重建，跳过 {skipped} 个无效或未通过校验的文件。", "warn"
        return f"已导入 {saved} 个 Markdown 资产，相关规则已热重载，正在后台重建向量索引。", "success"
    if result == "upload-unsafe-zip":
        return "导入中止：压缩包格式损坏、包含路径穿越/符号链接条目或超出安全解压上限。", "error"
    if result == "upload-conflict":
        return "导入中止：本批次有多个文件指向同一资产，未写入任何文件。请移除重复项后重试。", "error"
    if result == "batch-deleted":
        deleted_count = _parse_non_negative_notice_int(params.get("deleted"), default=0)
        return f"已从暂存区批量移除 {deleted_count} 篇文档。", "success"
    if result == "batch-empty":
        return "未勾选任何可删除的暂存文档。", "warn"
    if result == "promoted-tier2":
        count = _parse_non_negative_notice_int(params.get("promoted"), default=1)
        return f"已分流 {count} 篇文档至 0. 向量检索语料，正在后台自动重建向量索引并热重载。", "success"
    if result == "promoted-preset":
        count = _parse_non_negative_notice_int(params.get("promoted"), default=1)
        return f"已将 {count} 篇文档转为 1. 固定答案草稿，请前往「标准模板」页复核别名并发布热重载。", "success"
    if result == "promoted-background":
        count = _parse_non_negative_notice_int(params.get("promoted"), default=1)
        return f"已分流 {count} 篇文档至 9. 背景参考资料（不入向量库）。", "success"
    if result == "promote-empty":
        return "没有可分流的有效文档（空正文/纯图文档不支持分流，或未勾选文件）。", "warn"
    if result == "dynamic-deleted":
        return "已移除动态入库文档（若属 0. 向量库，已自动触发后台索引重建）。", "success"
    if result == "dynamic-batch-deleted":
        deleted_count = _parse_non_negative_notice_int(params.get("deleted"), default=0)
        return f"已批量移除 {deleted_count} 篇动态入库文档（若含 0. 向量库文档，已自动触发后台索引重建）。", "success"
    if result == "dynamic-batch-empty":
        return "未勾选任何可移除的动态入库文档。", "warn"
    if result == "corpus-moved-tier2":
        moved_count = _parse_non_negative_notice_int(params.get("moved"), default=1)
        if skipped > 0:
            return f"已转移 {moved_count} 篇文档至 0. 向量检索语料并启动后台索引重建，跳过 {skipped} 篇冲突或未通过校验的文件。", "warn"
        return f"已转移 {moved_count} 篇文档至 0. 向量检索语料，正在后台自动重建向量索引并热重载。", "success"
    if result == "corpus-moved-background":
        moved_count = _parse_non_negative_notice_int(params.get("moved"), default=1)
        if skipped > 0:
            return f"已转移 {moved_count} 篇文档至 9. 背景参考资料并启动后台索引重建，跳过 {skipped} 篇冲突或异常文件。", "warn"
        return f"已转移 {moved_count} 篇文档至 9. 背景参考资料，正在后台自动重建向量索引并热重载。", "success"
    if result == "corpus-move-conflict":
        return "转移失败：目标分类下已存在同名文档，请先重命名或移除目标文件后再试。", "error"
    if result == "corpus-move-invalid":
        return "转移失败：文档存在编码错误、Frontmatter 语法异常或正文为空，请先点击「编辑」修复后再转入向量检索。", "error"
    if result == "corpus-move-empty":
        return "未找到可转移的有效语料文档（请先勾选文档或确认文档位于可写目录）。", "warn"
    if result == "rebuild-started":
        return "已触发后台向量索引重建，完成后自动热重载线上检索器。", "info"
    if result == "manifest-corrupt":
        return "暂存区索引文件（manifest.json）损坏或无法读取，操作已中止，请管理员检查修复。", "error"
    if result == "not-found":
        return "未找到指定的文档或文件名不合法。", "error"
    return "", "info"

def _monitor_from_request(request: Request) -> ServiceMonitor | None:
    existing = getattr(request.app.state, "service_monitor", None)
    if isinstance(existing, ServiceMonitor):
        return existing
    store = _store_from_request(request)
    if store is None:
        return None
    pipeline = getattr(request.app.state, "support_pipeline", None)
    responder = _responder_from_request(request)
    _, _, _, index_dir, _, _ = _rag_paths_from_request(request, store)
    relay_store = getattr(request.app.state, "relay_store", None)
    relay_log_path = getattr(relay_store, "log_path", None)
    model_registry = getattr(request.app.state, "model_registry", None)
    monitor = ServiceMonitor(
        store,
        pipeline=pipeline,
        responder=responder,
        model_registry=model_registry,
        index_dir=index_dir,
        relay_log_path=relay_log_path,
        enabled=False,
    )
    request.app.state.service_monitor = monitor
    return monitor

def _redirect_monitor(
    result: str,
    *,
    service_key: str = "",
    mode: str = "",
    filter_mode: str = "",
) -> RedirectResponse:
    params = [f"result={quote(result, safe='-_')}"]
    if service_key:
        params.append(f"service={quote(service_key, safe='-_')}")
    if mode in {"light", "deep"}:
        params.append(f"mode={mode}")
    if filter_mode == "abnormal":
        params.append("filter=abnormal")
    return RedirectResponse(
        f"/dashboard/admin/monitor?{'&'.join(params)}",
        status_code=303,
        headers=_SECURITY_HEADERS,
    )

def _monitor_notice_from_params(params: Mapping[str, str]) -> tuple[str, str]:
    result = (params.get("result") or "").strip().lower()
    if not result:
        return "", "info"
    mode_label = "深度验证" if (params.get("mode") or "").strip().lower() == "deep" else "轻量探活"
    service_key = (params.get("service") or "").strip()
    spec = SERVICE_SPECS_BY_KEY.get(service_key)
    service_name = spec.name if spec is not None else service_key
    if result == "probed-all":
        return f"已完成全部内置服务的{mode_label}并写入历史记录。", "success"
    if result == "probed-ai":
        return "已完成全部 AI 模型 API 的深度验证（决策模型、RAG LLM、Embedding）。", "success"
    if result == "probed-one":
        return f"已完成「{service_name}」的{mode_label}。", "success"
    if result == "probed-warn":
        target_label = f"「{service_name}」" if service_name else "内置服务"
        return f"{target_label}{mode_label}已完成，但检测到异常或降级项，请查看下方诊断详情。", "warn"
    if result == "invalid-service":
        return "未识别的监控服务标识。", "error"
    if result == "probe-failed":
        return "探活执行失败，请稍后重试或检查服务日志。", "error"
    return "", "info"

def _parse_optional_log_int(raw: str | None, *, allow_zero: bool = False) -> int | None:
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        val = int(text)
    except ValueError:
        return None
    low = 0 if allow_zero else 1
    if val < low or val > _MAX_SQLITE_INTEGER:
        return None
    return val

def _parse_logs_query_params(
    params: Mapping[str, str],
    *,
    now_epoch: float,
) -> dict[str, Any]:
    raw_level = (params.get("level") or "").strip().lower()
    level = raw_level if raw_level in VALID_LOG_LEVELS else ""
    raw_component = (params.get("component") or "").strip().lower()
    component = "" if raw_component in ("", "all") else normalize_component(raw_component)
    raw_window = (params.get("window") or "all").strip().lower()
    window = raw_window if raw_window in LOG_WINDOW_SECONDS else "all"
    window_seconds = LOG_WINDOW_SECONDS[window]
    since_epoch = (float(now_epoch) - window_seconds) if window_seconds is not None else None
    q = (params.get("q") or "").strip()[:120]
    seq = _parse_optional_log_int(params.get("seq"))
    batch_id = _parse_optional_log_int(params.get("batch_id"))
    case_id = _parse_optional_log_int(params.get("case_id"))
    reply_id = _parse_optional_log_int(params.get("reply_id"))
    trace_id = (params.get("trace_id") or "").strip()[:64]
    order = "asc" if (params.get("order") or "").strip().lower() == "asc" else "desc"
    page = _parse_positive_page(params.get("page"))
    raw_page_size = _parse_optional_log_int(params.get("page_size"))
    page_size = raw_page_size if raw_page_size in VALID_LOG_PAGE_SIZES else 50
    return {
        "level": level,
        "component": component,
        "window": window,
        "since_epoch": since_epoch,
        "q": q,
        "seq": seq,
        "batch_id": batch_id,
        "case_id": case_id,
        "reply_id": reply_id,
        "trace_id": trace_id,
        "order": order,
        "page": page,
        "page_size": page_size,
    }

def _redirect_logs(result: str, *, deleted: int | None = None) -> RedirectResponse:
    params = [f"result={quote(result, safe='-_')}"]
    if deleted is not None:
        params.append(f"deleted={max(0, int(deleted))}")
    return RedirectResponse(
        f"/dashboard/admin/logs?{'&'.join(params)}",
        status_code=303,
        headers=_SECURITY_HEADERS,
    )

def _logs_notice_from_params(params: Mapping[str, str]) -> tuple[str, str]:
    result = (params.get("result") or "").strip().lower()
    if not result:
        return "", "info"
    deleted = _parse_optional_log_int(params.get("deleted"), allow_zero=True)
    deleted_val = deleted if deleted is not None else 0
    if result == "purged-expired":
        if deleted_val > 0:
            return f"已按留存策略清理 {deleted_val:,} 条过期或超限运行日志。", "success"
        return "当前没有需要清理的过期运行日志。", "info"
    if result == "purged-debug":
        if deleted_val > 0:
            return f"已清空 {deleted_val:,} 条 DEBUG 级别详情日志。", "success"
        return "当前没有 DEBUG 日志需要清理。", "info"
    if result == "invalid-action":
        return "不支持的日志清理操作。", "error"
    if result == "purge-failed":
        return "日志清理执行失败，请稍后重试。", "error"
    return "", "info"

def _preset_draft_unchanged(
    current: Mapping[str, Any] | None,
    expected: Mapping[str, Any],
) -> bool:
    if current is None or current.get("status") != "draft":
        return False
    if current.get("updated_at_epoch") != expected.get("updated_at_epoch"):
        return False
    return (
        current.get("mode"),
        current.get("target_preset_id"),
        current.get("preset_id"),
        current.get("title"),
        tuple(current.get("aliases") or ()),
        current.get("applicability"),
        current.get("body"),
        str(current.get("revision_note") or ""),
    ) == (
        expected.get("mode"),
        expected.get("target_preset_id"),
        expected.get("preset_id"),
        expected.get("title"),
        tuple(expected.get("aliases") or ()),
        expected.get("applicability"),
        expected.get("body"),
        str(expected.get("revision_note") or ""),
    )

def _auto_scan_preset_draft_sync(
    *,
    store: SupportStore,
    catalog: PresetCatalog,
    question: str,
    staff_reply: str,
    created_by: str,
    source_case_id: int | None = None,
    source_event_seq: int | None = None,
    llm_fn: PresetLlmFn | None = None,
    prompt_catalog: PromptCatalog | None = None,
    policy_catalog: PolicyCatalog | None = None,
) -> None:
    """Background scan evaluating whether a librarian reply should become a 1. preset draft."""
    extra_kwargs = _filter_supported_kwargs(
        maybe_scan_preset_draft,
        {"prompt_catalog": prompt_catalog, "policy_catalog": policy_catalog},
    )
    maybe_scan_preset_draft(
        store=store,
        catalog=catalog,
        question=question,
        staff_reply=staff_reply,
        created_by=created_by,
        source_case_id=source_case_id,
        source_event_seq=source_event_seq,
        llm_fn=llm_fn,
        **extra_kwargs,
    )
