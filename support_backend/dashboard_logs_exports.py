from __future__ import annotations

from collections.abc import (
    Mapping,
    Sequence,
)
import csv
from datetime import (
    datetime,
    timezone,
)
import io
import json
import math
import re
from typing import Any
from urllib.parse import urlencode
from .runtime_logs import (
    LOG_COMPONENT_LABELS,
    VALID_LOG_LEVELS,
    normalize_log_level,
)
from .shared import wechat_delivery_reason
from .dashboard_logs_common import (
    LOGS_BASE_PATH,
    UTC_PLUS_8,
    VALID_LOG_EXPORT_FORMATS,
    VALID_LOG_PAGE_SIZES,
    VALID_LOG_WINDOWS,
    _CSV_FORMULA_PREFIXES,
    _EXPORT_CSV_FIELDNAMES,
    _LEVEL_BADGE_TEXT,
    _LOG_EXPORT_MEDIA_TYPES,
    _SAFE_FILENAME_TOKEN_RE,
)

def _safe_int(value: object, default: int | None = None) -> int | None:
    if value is None or isinstance(value, bool):
        return default
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default
def _safe_float(value: object, default: float | None = None) -> float | None:
    if value is None or isinstance(value, bool):
        return default
    try:
        num = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        return default
    return num if math.isfinite(num) else default
def _format_utc8_ms(utc_str: object = None, epoch: object = None, *, full_date: bool = False) -> str:
    """Format timestamp in UTC+8 as `MM-DD HH:MM:SS.mmm` (or `YYYY-MM-DD HH:MM:SS.mmm` when full_date=True)."""
    dt: datetime | None = None
    ep = _safe_float(epoch, None)
    if ep is not None and ep > 0:
        try:
            dt = datetime.fromtimestamp(ep, tz=timezone.utc).astimezone(UTC_PLUS_8)
        except (OverflowError, OSError, ValueError):
            dt = None

    if dt is None and isinstance(utc_str, str) and utc_str.strip():
        text = utc_str.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            parsed = None
        if parsed is not None:
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            dt = parsed.astimezone(UTC_PLUS_8)

    if dt is None:
        return "—"
    fmt = "%Y-%m-%d %H:%M:%S" if full_date else "%m-%d %H:%M:%S"
    return f"{dt.strftime(fmt)}.{dt.microsecond // 1000:03d}"
def _extract_item_mapping(item: Any) -> Mapping[str, Any]:
    if isinstance(item, Mapping):
        return item
    to_dict = getattr(item, "to_dict", None)
    if callable(to_dict):
        data = to_dict()
        if isinstance(data, Mapping):
            return data
    return {}
def serialize_log_item(item: Any) -> dict[str, Any]:
    """Convert a SystemLogSnapshot or mapping into a JSON-safe dict for UI and feed API."""
    raw = _extract_item_mapping(item)
    level = normalize_log_level(raw.get("level"))
    component = str(raw.get("component") or "system").strip().lower() or "system"
    component_label = LOG_COMPONENT_LABELS.get(component, component)
    event = str(raw.get("event") or "").strip()
    flow_stage = str(raw.get("flow_stage") or "").strip()
    summary = str(raw.get("summary") or "").strip() or event

    detail_raw = raw.get("detail")
    detail: dict[str, Any] = dict(detail_raw) if isinstance(detail_raw, Mapping) else {}
    # Logs written before WeChat errors stopped carrying provider text.
    if event in {"outbound.rejected", "outbound.failed", "send_test.rejected"}:
        if "errmsg" in detail:
            old_reason = detail.pop("errmsg")
            code = detail.get("errcode")
            detail["reason"] = (
                "stale_reply_context"
                if code is None and old_reason == "stale_reply_context"
                else wechat_delivery_reason(ok=False, errcode=code if type(code) is int else None)
            )
        if event == "outbound.failed":
            detail.pop("error_msg", None)
            detail.pop("error_code", None)
    if event in {"stdlib.app", "stdlib.relay_receiver"} and summary.startswith((
        "WeChat delayed reply failed: mode=",
        "Relay direct echo finished:",
        "Relay send-test finished:",
    )):
        summary = summary.partition(" errmsg=")[0]
    if event in {"monitor.service_down", "monitor.service_degraded"} and detail.get("service_key") == "wechat_api":
        code = str(detail.get("error_code") or "")
        if code.startswith("wechat_errcode_") and not re.fullmatch(r"wechat_errcode_-?[0-9]+", code):
            summary = "微信公众平台 API 返回无效错误码"
            detail.update(error_code="invalid_errcode", summary=summary)
    detail_json = (
        json.dumps(detail, ensure_ascii=False, indent=2) if detail else ""
    )

    log_id = _safe_int(raw.get("log_id"), 0) or 0
    seq = _safe_int(raw.get("seq"), None)
    batch_id = _safe_int(raw.get("batch_id"), None)
    case_id = _safe_int(raw.get("case_id"), None)
    reply_id = _safe_int(raw.get("reply_id"), None)
    duration_ms = _safe_int(raw.get("duration_ms"), None)
    if duration_ms is not None and duration_ms < 0:
        duration_ms = None
    trace_id = str(raw.get("trace_id") or "").strip()
    created_at_epoch = _safe_float(raw.get("created_at_epoch"), 0.0) or 0.0
    created_at_utc = str(raw.get("created_at_utc") or "").strip()
    time_utc8 = _format_utc8_ms(created_at_utc, created_at_epoch)

    return {
        "log_id": log_id,
        "level": level,
        "level_badge": _LEVEL_BADGE_TEXT.get(level, level.upper()),
        "component": component,
        "component_label": component_label,
        "event": event,
        "flow_stage": flow_stage,
        "summary": summary,
        "detail": detail,
        "detail_json": detail_json,
        "detail_count": len(detail),
        "seq": seq,
        "batch_id": batch_id,
        "case_id": case_id,
        "reply_id": reply_id,
        "trace_id": trace_id,
        "duration_ms": duration_ms,
        "created_at_epoch": created_at_epoch,
        "created_at_utc": created_at_utc,
        "time_utc8": time_utc8,
    }
def _sanitize_csv_cell(value: object) -> str:
    """Neutralize spreadsheet formula injection prefixes in exported CSV cells."""
    if value is None:
        return ""
    text = str(value)
    if not text:
        return ""
    if text.startswith(_CSV_FORMULA_PREFIXES) or text.lstrip(" \t\r\n").startswith(_CSV_FORMULA_PREFIXES):
        return "'" + text
    return text
def _safe_filename_token(value: str, *, max_len: int = 24) -> str:
    cleaned = _SAFE_FILENAME_TOKEN_RE.sub("-", str(value or "").strip()).strip("-_").lower()
    return cleaned[:max_len]
def build_log_export_filename(
    *,
    fmt: str = "jsonl",
    now_epoch: float | None = None,
    level: str = "",
    component: str = "",
    seq: int | None = None,
    batch_id: int | None = None,
    case_id: int | None = None,
    reply_id: int | None = None,
    trace_id: str = "",
) -> str:
    """Build a strictly ASCII attachment filename safe for Content-Disposition headers."""
    ext = fmt if fmt in VALID_LOG_EXPORT_FORMATS else "jsonl"
    ep = _safe_float(now_epoch, None)
    try:
        dt = (
            datetime.fromtimestamp(ep, tz=timezone.utc).astimezone(UTC_PLUS_8)
            if ep is not None and ep > 0
            else datetime.now(UTC_PLUS_8)
        )
    except (OverflowError, OSError, ValueError):
        dt = datetime(1970, 1, 1, tzinfo=UTC_PLUS_8)
    ts = dt.strftime("%Y%m%d-%H%M%S")

    tags: list[str] = []
    if seq is not None:
        tags.append(f"seq{int(seq)}")
    elif batch_id is not None:
        tags.append(f"batch{int(batch_id)}")
    elif case_id is not None:
        tags.append(f"case{int(case_id)}")
    elif reply_id is not None:
        tags.append(f"reply{int(reply_id)}")
    elif trace_id:
        tok = _safe_filename_token(trace_id, max_len=24)
        if tok:
            tags.append(f"trace-{tok}")

    clean_level = str(level or "").strip().lower()
    if clean_level in VALID_LOG_LEVELS:
        tags.append(clean_level)
    clean_comp = _safe_filename_token(component, max_len=20)
    if clean_comp:
        tags.append(clean_comp)

    suffix = ("-" + "-".join(tags)) if tags else ""
    return f"system-logs-{ts}{suffix}.{ext}"
def _collapse_txt_field(value: object) -> str:
    return " ".join(str(value or "").splitlines()).strip()
def format_logs_export(
    items: Sequence[Any],
    *,
    fmt: str = "jsonl",
) -> tuple[str, str]:
    """Serialize matching system log items into `jsonl`, `csv`, or `txt` export text and media type."""
    clean_fmt = str(fmt or "jsonl").strip().lower()
    media_type = _LOG_EXPORT_MEDIA_TYPES.get(clean_fmt)
    if media_type is None:
        raise ValueError(f"unsupported log export format: {clean_fmt}")

    serialized: list[dict[str, Any]] = []
    for raw_item in items:
        s = serialize_log_item(raw_item)
        s["time_utc8_full"] = _format_utc8_ms(
            s["created_at_utc"],
            s["created_at_epoch"],
            full_date=True,
        )
        serialized.append(s)

    if clean_fmt == "jsonl":
        lines = [
            json.dumps(
                {
                    "log_id": s["log_id"],
                    "time_utc8": s["time_utc8_full"],
                    "created_at_utc": s["created_at_utc"],
                    "created_at_epoch": s["created_at_epoch"],
                    "level": s["level"],
                    "component": s["component"],
                    "component_label": s["component_label"],
                    "flow_stage": s["flow_stage"],
                    "event": s["event"],
                    "summary": s["summary"],
                    "duration_ms": s["duration_ms"],
                    "seq": s["seq"],
                    "batch_id": s["batch_id"],
                    "case_id": s["case_id"],
                    "reply_id": s["reply_id"],
                    "trace_id": s["trace_id"],
                    "detail": s["detail"],
                },
                ensure_ascii=False,
            )
            + "\n"
            for s in serialized
        ]
        return "".join(lines), media_type

    if clean_fmt == "csv":
        buf = io.StringIO()
        buf.write("\ufeff")
        writer = csv.DictWriter(
            buf,
            fieldnames=list(_EXPORT_CSV_FIELDNAMES),
            lineterminator="\n",
        )
        writer.writeheader()
        for s in serialized:
            compact_detail = (
                json.dumps(s["detail"], ensure_ascii=False, separators=(",", ":"))
                if s["detail"]
                else ""
            )
            writer.writerow(
                {
                    "log_id": s["log_id"],
                    "time_utc8": _sanitize_csv_cell(s["time_utc8_full"]),
                    "created_at_utc": _sanitize_csv_cell(s["created_at_utc"]),
                    "level": _sanitize_csv_cell(s["level"]),
                    "component": _sanitize_csv_cell(s["component"]),
                    "component_label": _sanitize_csv_cell(s["component_label"]),
                    "flow_stage": _sanitize_csv_cell(s["flow_stage"]),
                    "event": _sanitize_csv_cell(s["event"]),
                    "summary": _sanitize_csv_cell(s["summary"]),
                    "duration_ms": "" if s["duration_ms"] is None else s["duration_ms"],
                    "seq": "" if s["seq"] is None else s["seq"],
                    "batch_id": "" if s["batch_id"] is None else s["batch_id"],
                    "case_id": "" if s["case_id"] is None else s["case_id"],
                    "reply_id": "" if s["reply_id"] is None else s["reply_id"],
                    "trace_id": _sanitize_csv_cell(s["trace_id"]),
                    "detail_json": _sanitize_csv_cell(compact_detail),
                }
            )
        return buf.getvalue(), media_type

    # Plain-text single-line log format (`txt`)
    txt_lines: list[str] = []
    for s in serialized:
        parts = [
            f"[{_collapse_txt_field(s['time_utc8_full'])}]",
            f"[{s['level_badge']}]",
            f"[{_collapse_txt_field(s['component'])}]",
        ]
        if s["flow_stage"]:
            parts.append(f"[{_collapse_txt_field(s['flow_stage'])}]")
        if s["event"]:
            parts.append(_collapse_txt_field(s["event"]))
        if s["duration_ms"] is not None:
            parts.append(f"({s['duration_ms']}ms)")
        corr: list[str] = []
        if s["seq"] is not None:
            corr.append(f"seq={s['seq']}")
        if s["batch_id"] is not None:
            corr.append(f"batch={s['batch_id']}")
        if s["case_id"] is not None:
            corr.append(f"case={s['case_id']}")
        if s["reply_id"] is not None:
            corr.append(f"reply={s['reply_id']}")
        if s["trace_id"]:
            corr.append(f"trace={_collapse_txt_field(s['trace_id'])}")
        if corr:
            parts.append("[" + " ".join(corr) + "]")
        summary_txt = _collapse_txt_field(s["summary"])
        if summary_txt:
            parts.append(summary_txt)
        line = " ".join(parts)
        if s["detail"]:
            compact_detail = _collapse_txt_field(
                json.dumps(s["detail"], ensure_ascii=False, separators=(",", ":"))
            )
            line = f"{line} | detail={compact_detail}"
        txt_lines.append(line + "\n")
    return "".join(txt_lines), media_type
def _build_logs_url(
    base_path: str = LOGS_BASE_PATH,
    *,
    level: str = "",
    component: str = "",
    window: str = "all",
    q: str = "",
    seq: int | None = None,
    batch_id: int | None = None,
    case_id: int | None = None,
    reply_id: int | None = None,
    trace_id: str = "",
    order: str = "desc",
    page: int = 1,
    page_size: int = 50,
    include_paging: bool = True,
    extra_params: Sequence[tuple[str, str]] = (),
) -> str:
    params: list[tuple[str, str]] = []
    if level in VALID_LOG_LEVELS:
        params.append(("level", level))
    if component:
        params.append(("component", component))
    if window in VALID_LOG_WINDOWS and window != "all":
        params.append(("window", window))
    if q:
        params.append(("q", q))
    if seq is not None:
        params.append(("seq", str(seq)))
    if batch_id is not None:
        params.append(("batch_id", str(batch_id)))
    if case_id is not None:
        params.append(("case_id", str(case_id)))
    if reply_id is not None:
        params.append(("reply_id", str(reply_id)))
    if trace_id:
        params.append(("trace_id", trace_id))
    if order == "asc":
        params.append(("order", "asc"))
    if include_paging:
        if page_size in VALID_LOG_PAGE_SIZES and page_size != 50:
            params.append(("page_size", str(page_size)))
        if page > 1:
            params.append(("page", str(page)))
    for k, v in extra_params:
        if k and v:
            params.append((k, v))
    if not params:
        return base_path
    return f"{base_path}?{urlencode(params)}"
def _normalize_counts(raw: object) -> dict[str, int]:
    mapping = raw if isinstance(raw, Mapping) else {}
    out: dict[str, int] = {}
    for key in ("debug", "info", "warning", "error"):
        out[key] = max(0, _safe_int(mapping.get(key), 0) or 0)
    out["all"] = max(
        0,
        _safe_int(
            mapping.get("all"),
            out["debug"] + out["info"] + out["warning"] + out["error"],
        )
        or 0,
    )
    return out
