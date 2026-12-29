"""Static data and helpers for runtime logs."""

from __future__ import annotations

import logging
import re

VALID_LOG_LEVELS: tuple[str, ...] = ("debug", "info", "warning", "error")

_VALID_LOG_LEVEL_SET: frozenset[str] = frozenset(VALID_LOG_LEVELS)

LOG_LEVEL_LABELS: dict[str, str] = {
    "debug": "DEBUG",
    "info": "INFO",
    "warning": "WARNING",
    "error": "ERROR",
}

LOG_COMPONENT_LABELS: dict[str, str] = {
    "relay": "微信入站",
    "filter": "Filter 分流",
    "pipeline": "合批管道",
    "responder": "智能分诊",
    "tier1": "Tier 1 路由",
    "tier2": "Tier 2 RAG",
    "llm": "模型路由",
    "outbound": "微信出站",
    "case": "工单流转",
    "rag": "RAG 知识库",
    "preset": "标准模板",
    "monitor": "服务监控",
    "models": "模型配置",
    "dashboard": "管理面板",
    "auth": "后台鉴权",
    "articles": "文章归档",
    "eval": "评测引擎",
    "system": "系统运行",
}

_MODULE_COMPONENT_MAP: dict[str, str] = {
    "relay_receiver": "relay",
    "filters": "filter",
    "pipeline": "pipeline",
    "responder": "responder",
    "presets": "preset",
    "preset_workflow": "preset",
    "decision_client": "tier1",
    "knowledge": "tier2",
    "llm_client": "llm",
    "model_config": "models",
    "rag_pipeline": "rag",
    "monitor": "monitor",
    "dashboard": "dashboard",
    "dashboard_logs": "dashboard",
    "dashboard_monitor": "monitor",
    "dashboard_models": "models",
    "dashboard_rag": "rag",
    "dashboard_eval": "eval",
    "dashboard_librarian": "dashboard",
    "dashboard_inbox": "dashboard",
    "dashboard_pages": "dashboard",
    "dashboard_charts": "dashboard",
    "auth": "auth",
    "articles": "articles",
    "obsidian_cleaner": "articles",
    "eval_runner": "eval",
    "eval_workspace": "eval",
    "eval_export": "eval",
    "db": "system",
    "app": "relay",
}

_SENSITIVE_KEY_TOKENS: tuple[str, ...] = (
    "secret",
    "password",
    "passwd",
    "api_key",
    "apikey",
    "access_token",
    "refresh_token",
    "session_token",
    "token",
    "authorization",
    "cookie",
    "credential",
    "private_key",
)

_READER_ID_KEY_NAMES: frozenset[str] = frozenset(
    {
        "reader_id",
        "from_user",
        "openid",
        "open_id",
        "to_user_openid",
        "target_user",
    }
)

_BEARER_RE = re.compile(r"\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{6,}", re.IGNORECASE)

_SK_KEY_RE = re.compile(r"\bsk-[A-Za-z0-9_-]{8,}")

_KV_SECRET_RE = re.compile(
    r"(?i)(?P<kq>['\"]?)\b(?P<key>access_token|api_key|apikey|appsecret|secret|password|passwd|token|authorization)\b(?P=kq)"
    r"(?P<sep>\s*[:=]\s*)"
    r"(?:(?P<dq>\")(?P<dval>(?:[^\"\\\r\n]|\\.)+)\"|(?P<sq>')(?P<sval>(?:[^'\\\r\n]|\\.)+)'|(?P<uval>[^\s,;\"'&}]+))"
)

_URL_RE = re.compile(r"https?://[^\s<>\"'()]+", re.IGNORECASE)

_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

_KV_INT_PATTERNS: dict[str, re.Pattern[str]] = {
    "seq": re.compile(r"\bseq=(\d+)\b"),
    "batch_id": re.compile(r"\bbatch_id=(\d+)\b"),
    "case_id": re.compile(r"\bcase_id=(\d+)\b"),
    "reply_id": re.compile(r"\breply_id=(\d+)\b"),
    "duration_ms": re.compile(r"\bduration_ms=(\d+)\b"),
}

_STDLIB_LEVEL_MAP: dict[str, int] = {
    "debug": logging.DEBUG,
    "info": logging.INFO,
    "warning": logging.WARNING,
    "error": logging.ERROR,
}

_MAX_SUMMARY_CHARS = 500

_MAX_FLOW_STAGE_CHARS = 120

_MAX_DETAIL_STRING_CHARS = 600

_MAX_DETAIL_DEPTH = 4

_MAX_DETAIL_ITEMS = 40

_MAX_RING_BUFFER = 500
