"""Self-hosted backend package for library WeChat support pipeline (PEP 562 lazy re-exports)."""

from __future__ import annotations

import importlib
from typing import Any

_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    # articles
    "ArticleArchiveStore": (".articles", "ArticleArchiveStore"),
    "ArticleIngestSummary": (".articles", "ArticleIngestSummary"),
    "CleanedArticle": (".articles", "CleanedArticle"),
    "RawWeChatArticle": (".articles", "RawWeChatArticle"),
    "clean_wechat_html_to_markdown": (".articles", "clean_wechat_html_to_markdown"),
    "normalize_wechat_article_items": (".articles", "normalize_wechat_article_items"),
    "render_article_markdown": (".articles", "render_article_markdown"),
    "safe_article_filename": (".articles", "safe_article_filename"),
    # auth
    "ALL_LIBRARIAN_PERMISSIONS": (".auth", "ALL_LIBRARIAN_PERMISSIONS"),
    "DEFAULT_LIBRARIAN_PERMISSIONS": (".auth", "DEFAULT_LIBRARIAN_PERMISSIONS"),
    "PERM_CLOSE_CASE": (".auth", "PERM_CLOSE_CASE"),
    "PERM_DRAFT_PRESET": (".auth", "PERM_DRAFT_PRESET"),
    "PERM_REPLY_READER": (".auth", "PERM_REPLY_READER"),
    "PERM_REVIEW_PRESET": (".auth", "PERM_REVIEW_PRESET"),
    "PERM_VIEW_WORKBENCH": (".auth", "PERM_VIEW_WORKBENCH"),
    "PERMISSION_LABELS": (".auth", "PERMISSION_LABELS"),
    "DashboardPrincipal": (".auth", "DashboardPrincipal"),
    "generate_session_token": (".auth", "generate_session_token"),
    "hash_password": (".auth", "hash_password"),
    "hash_session_token": (".auth", "hash_session_token"),
    "normalize_permissions": (".auth", "normalize_permissions"),
    "valid_username": (".auth", "valid_username"),
    "verify_password": (".auth", "verify_password"),
    # db
    "DEFAULT_AUTO_CLOSE_REPLIED_SECONDS": (".db", "DEFAULT_AUTO_CLOSE_REPLIED_SECONDS"),
    "DEFAULT_CLARIFICATION_TTL_SECONDS": (".db", "DEFAULT_CLARIFICATION_TTL_SECONDS"),
    "DEFAULT_MAX_PREEMPTS": (".db", "DEFAULT_MAX_PREEMPTS"),
    "DEFAULT_MAX_WAIT_SECONDS": (".db", "DEFAULT_MAX_WAIT_SECONDS"),
    "DEFAULT_MERGE_ENABLED": (".db", "DEFAULT_MERGE_ENABLED"),
    "DEFAULT_QUIET_SECONDS": (".db", "DEFAULT_QUIET_SECONDS"),
    "WECHAT_INTERACTION_QUOTA_LIMIT": (".db", "WECHAT_INTERACTION_QUOTA_LIMIT"),
    "WECHAT_INTERACTION_WINDOW_SECONDS": (".db", "WECHAT_INTERACTION_WINDOW_SECONDS"),
    "SupportStore": (".db", "SupportStore"),
    # schema
    "SCHEMA_VERSION": (".schema", "SCHEMA_VERSION"),
    "BatchSnapshot": (".schema", "BatchSnapshot"),
    "ClarificationSnapshot": (".schema", "ClarificationSnapshot"),
    "FlushOutcome": (".schema", "FlushOutcome"),
    "IngestResult": (".schema", "IngestResult"),
    "ServiceHealthCheckSnapshot": (".schema", "ServiceHealthCheckSnapshot"),
    "StaffCaseSnapshot": (".schema", "StaffCaseSnapshot"),
    "SystemLogSnapshot": (".schema", "SystemLogSnapshot"),
    # runtime_logs
    "LOG_COMPONENT_LABELS": (".runtime_logs", "LOG_COMPONENT_LABELS"),
    "LOG_LEVEL_LABELS": (".runtime_logs", "LOG_LEVEL_LABELS"),
    "RuntimeLogHandler": (".runtime_logs", "RuntimeLogHandler"),
    "RuntimeLogHub": (".runtime_logs", "RuntimeLogHub"),
    "VALID_LOG_LEVELS": (".runtime_logs", "VALID_LOG_LEVELS"),
    "attach_log_store": (".runtime_logs", "attach_log_store"),
    "detach_log_store": (".runtime_logs", "detach_log_store"),
    "emit_log": (".runtime_logs", "emit_log"),
    "format_exception_detail": (".runtime_logs", "format_exception_detail"),
    "get_log_hub": (".runtime_logs", "get_log_hub"),
    "install_stdlib_log_handler": (".runtime_logs", "install_stdlib_log_handler"),
    "log_debug": (".runtime_logs", "log_debug"),
    "log_error": (".runtime_logs", "log_error"),
    "log_info": (".runtime_logs", "log_info"),
    "log_warning": (".runtime_logs", "log_warning"),
    "mask_reader_id": (".runtime_logs", "mask_reader_id"),
    "sanitize_log_detail": (".runtime_logs", "sanitize_log_detail"),
    "sanitize_log_text": (".runtime_logs", "sanitize_log_text"),
    "uninstall_stdlib_log_handler": (".runtime_logs", "uninstall_stdlib_log_handler"),
    # monitor
    "AI_DEEP_SERVICE_KEYS": (".monitor", "AI_DEEP_SERVICE_KEYS"),
    "BUILTIN_SERVICE_KEYS": (".monitor", "BUILTIN_SERVICE_KEYS"),
    "DEFAULT_MONITOR_INTERVAL_SECONDS": (".monitor", "DEFAULT_MONITOR_INTERVAL_SECONDS"),
    "DEFAULT_MONITOR_RETENTION_DAYS": (".monitor", "DEFAULT_MONITOR_RETENTION_DAYS"),
    "SERVICE_SPECS_BY_KEY": (".monitor", "SERVICE_SPECS_BY_KEY"),
    "ServiceMonitor": (".monitor", "ServiceMonitor"),
    "ServiceSpec": (".monitor", "ServiceSpec"),
    "sanitize_endpoint_url": (".monitor", "sanitize_endpoint_url"),
    # decision_client
    "DEFAULT_DECISION_MODEL": (".decision_client", "DEFAULT_DECISION_MODEL"),
    "DEFAULT_DECISION_TIMEOUT_SECONDS": (".decision_client", "DEFAULT_DECISION_TIMEOUT_SECONDS"),
    "DecisionAnswer": (".decision_client", "DecisionAnswer"),
    "DecisionClientError": (".decision_client", "DecisionClientError"),
    "SystemOneClient": (".decision_client", "SystemOneClient"),
    "build_systemone_url": (".decision_client", "build_systemone_url"),
    # filters
    "DEFAULT_GRAY_ENROLL_KEYWORD": (".filters", "DEFAULT_GRAY_ENROLL_KEYWORD"),
    "EMERGENCY_CONTACT_REPLY": (".filters", "EMERGENCY_CONTACT_REPLY"),
    "FEEDBACK_RECEIVED_REPLY": (".filters", "FEEDBACK_RECEIVED_REPLY"),
    "GRAY_ENROLL_ADDED_REPLY": (".filters", "GRAY_ENROLL_ADDED_REPLY"),
    "GRAY_ENROLL_ALREADY_REPLY": (".filters", "GRAY_ENROLL_ALREADY_REPLY"),
    "FilterDecision": (".filters", "FilterDecision"),
    "classify_message": (".filters", "classify_message"),
    "default_same_case_matcher": (".filters", "default_same_case_matcher"),
    "is_reader_closing_ack": (".filters", "is_reader_closing_ack"),
    # knowledge
    "DEFAULT_LONG_ANSWER_CHARS": (".knowledge", "DEFAULT_LONG_ANSWER_CHARS"),
    "DEFAULT_MIN_SCORE": (".knowledge", "DEFAULT_MIN_SCORE"),
    "DEFAULT_TOP_K": (".knowledge", "DEFAULT_TOP_K"),
    "KnowledgeError": (".knowledge", "KnowledgeError"),
    "Tier2KnowledgeResponder": (".knowledge", "Tier2KnowledgeResponder"),
    "Tier2Result": (".knowledge", "Tier2Result"),
    "build_chunks_from_corpus": (".knowledge", "build_chunks_from_corpus"),
    "build_tier2_index": (".knowledge", "build_tier2_index"),
    "format_grounded_answer": (".knowledge", "format_grounded_answer"),
    # obsidian_cleaner
    "CleanedObsidianArticle": (".obsidian_cleaner", "CleanedObsidianArticle"),
    "clean_obsidian_clipper_markdown": (".obsidian_cleaner", "clean_obsidian_clipper_markdown"),
    "clean_obsidian_path": (".obsidian_cleaner", "clean_obsidian_path"),
    "safe_obsidian_output_filename": (".obsidian_cleaner", "safe_obsidian_output_filename"),
    # pipeline
    "SupportPipeline": (".pipeline", "SupportPipeline"),
    # preset_workflow
    "OpenAICompatiblePresetLLM": (".preset_workflow", "OpenAICompatiblePresetLLM"),
    "PresetAuditResult": (".preset_workflow", "PresetAuditResult"),
    "PresetDraftProposal": (".preset_workflow", "PresetDraftProposal"),
    "audit_preset_for_publish": (".preset_workflow", "audit_preset_for_publish"),
    "compute_preset_diff": (".preset_workflow", "compute_preset_diff"),
    "deterministic_preset_guardrails": (".preset_workflow", "deterministic_preset_guardrails"),
    "evaluate_and_generate_preset_proposal": (".preset_workflow", "evaluate_and_generate_preset_proposal"),
    "generate_preset_proposal": (".preset_workflow", "generate_preset_proposal"),
    # presets
    "PresetCatalog": (".presets", "PresetCatalog"),
    "PresetDocument": (".presets", "PresetDocument"),
    "export_dynamic_presets": (".presets", "export_dynamic_presets"),
    "normalize_alias_text": (".presets", "normalize_alias_text"),
    "render_preset_markdown": (".presets", "render_preset_markdown"),
    "safe_preset_filename": (".presets", "safe_preset_filename"),
    "split_frontmatter": (".presets", "split_frontmatter"),
    "write_dynamic_preset": (".presets", "write_dynamic_preset"),
    # responder
    "DEFAULT_CASE_RELATION_MIN_CONFIDENCE": (".responder", "DEFAULT_CASE_RELATION_MIN_CONFIDENCE"),
    "DEFAULT_CLARIFY_QUESTION": (".responder", "DEFAULT_CLARIFY_QUESTION"),
    "DEFAULT_PRESET_MIN_CONFIDENCE": (".responder", "DEFAULT_PRESET_MIN_CONFIDENCE"),
    "DEFAULT_REPLIED_CONTINUITY_WINDOW_SECONDS": (".responder", "DEFAULT_REPLIED_CONTINUITY_WINDOW_SECONDS"),
    "FALLBACK_TEMPLATE_REPLY": (".responder", "FALLBACK_TEMPLATE_REPLY"),
    "SupportResponder": (".responder", "SupportResponder"),
    "TriagePlan": (".responder", "TriagePlan"),
}

__all__ = sorted(_LAZY_EXPORTS)


def __getattr__(name: str) -> Any:
    spec = _LAZY_EXPORTS.get(name)
    if spec is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_name, attr_name = spec
    module = importlib.import_module(module_name, __name__)
    value = getattr(module, attr_name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
