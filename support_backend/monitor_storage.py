from __future__ import annotations

from collections.abc import Mapping, Sequence
import os
from pathlib import Path
import time
from typing import Any

class MonitorStorageMixin:
    """MonitorStorage responsibilities for ServiceMonitor."""

    @staticmethod
    def _docstore_signature(
        path: Path, metadata: os.stat_result
    ) -> tuple[Path, int, int, int, int, int]:
        return (
            path,
            metadata.st_dev,
            metadata.st_ino,
            metadata.st_size,
            metadata.st_mtime_ns,
            metadata.st_ctime_ns,
        )

    def _probe_rag_index(self, mode: str) -> dict[str, Any]:
        started = time.monotonic()
        resolved_dir = self._resolve_index_dir()

        tier2_ready: bool | None = None
        preset_count: int | None = None
        asset_load_errors: list[dict[str, str]] = []
        template_count: int | None = None
        filter_rule_count: int | None = None
        prompt_count: int | None = None
        policy_count: int | None = None
        if self.responder is not None:
            tier2_ready = getattr(self.responder, "knowledge_responder", None) is not None
            catalog = getattr(self.responder, "preset_catalog", None)
            presets = getattr(catalog, "presets", None) if catalog is not None else None
            preset_count = len(presets) if presets is not None else 0
            get_errors = getattr(self.responder, "get_asset_load_errors", None)
            if callable(get_errors):
                try:
                    raw_errors = get_errors()
                    if isinstance(raw_errors, Sequence):
                        asset_load_errors = [
                            {
                                "category": str(item.get("category") or ""),
                                "filename": str(item.get("filename") or ""),
                                "error": str(item.get("error") or ""),
                            }
                            for item in raw_errors
                            if isinstance(item, Mapping)
                        ]
                except Exception:
                    asset_load_errors = []
            get_tpl_catalog = getattr(self.responder, "get_template_catalog", None)
            if callable(get_tpl_catalog):
                try:
                    tpl_catalog = get_tpl_catalog()
                    tpls = getattr(tpl_catalog, "templates", None)
                    if tpls is not None:
                        template_count = len(tpls)
                except Exception:
                    pass
            get_flt_catalog = getattr(self.responder, "get_filter_rule_catalog", None)
            if callable(get_flt_catalog):
                try:
                    flt_catalog = get_flt_catalog()
                    rules = getattr(flt_catalog, "rules", None)
                    if rules is not None:
                        filter_rule_count = len(rules)
                except Exception:
                    pass
            get_prompt_catalog = getattr(self.responder, "get_prompt_catalog", None)
            if callable(get_prompt_catalog):
                try:
                    prompt_catalog = get_prompt_catalog()
                    prompts = getattr(prompt_catalog, "prompts", None)
                    if prompts is not None:
                        prompt_count = len(prompts)
                except Exception:
                    pass
            get_policy_catalog = getattr(self.responder, "get_policy_catalog", None)
            if callable(get_policy_catalog):
                try:
                    policy_catalog = get_policy_catalog()
                    policies = getattr(policy_catalog, "policies", None)
                    if policies is not None:
                        policy_count = len(policies)
                except Exception:
                    pass

        if resolved_dir is None or not resolved_dir.is_dir():
            self._docstore_counts_cache = None
            return self._make_result(
                service_key="rag_index",
                probe_mode="light",
                status="down",
                latency_ms=round((time.monotonic() - started) * 1000),
                error_code="index_missing",
                summary="Tier 2 向量索引目录不存在",
                detail={
                    "index_dir_exists": False,
                    "docstore_exists": False,
                    "vector_store_exists": False,
                    "doc_count": 0,
                    "chunk_count": 0,
                    "tier2_ready": tier2_ready,
                    "preset_count": preset_count,
                },
            )

        docstore_path = resolved_dir / "docstore.json"
        vector_path = resolved_dir / "default__vector_store.json"
        vector_exists = vector_path.is_file()

        error_code = ""
        summary = ""
        doc_count = chunk_count = 0
        try:
            counts = self._read_docstore_counts(docstore_path)
        except (FileNotFoundError, IsADirectoryError, NotADirectoryError):
            error_code = "docstore_missing"
            summary = "索引目录缺少 docstore.json"
        except (OSError, ValueError):
            error_code = "docstore_corrupt"
            summary = "docstore.json 解析失败或文件损坏"
        else:
            if counts is None:
                error_code = "docstore_corrupt"
                summary = "docstore.json 缺少有效的 docstore/data 结构"
            else:
                doc_count, chunk_count = counts

        latency_ms = round((time.monotonic() - started) * 1000)
        if error_code:
            self._docstore_counts_cache = None
            return self._make_result(
                service_key="rag_index",
                probe_mode="light",
                status="down",
                latency_ms=latency_ms,
                error_code=error_code,
                summary=summary,
                detail={
                    "index_dir_exists": True,
                    "docstore_exists": error_code != "docstore_missing",
                    "vector_store_exists": vector_exists,
                    "doc_count": 0,
                    "chunk_count": 0,
                    "tier2_ready": tier2_ready,
                    "preset_count": preset_count,
                },
            )

        vector_size_bytes = vector_path.stat().st_size if vector_exists else 0
        detail: dict[str, Any] = {
            "index_dir_exists": True,
            "docstore_exists": True,
            "vector_store_exists": vector_exists,
            "vector_store_size_bytes": vector_size_bytes,
            "doc_count": doc_count,
            "chunk_count": chunk_count,
            "tier2_ready": tier2_ready,
            "preset_count": preset_count,
            "template_count": template_count,
            "filter_rule_count": filter_rule_count,
            "prompt_count": prompt_count,
            "policy_count": policy_count,
            "asset_load_error_count": len(asset_load_errors),
            "asset_load_errors": asset_load_errors[:10],
        }

        if chunk_count == 0:
            return self._make_result(
                service_key="rag_index",
                probe_mode="light",
                status="down",
                latency_ms=latency_ms,
                error_code="index_empty",
                summary="docstore.json 中文本块数量为 0",
                detail=detail,
            )

        if not vector_exists or vector_size_bytes == 0:
            return self._make_result(
                service_key="rag_index",
                probe_mode="light",
                status="down",
                latency_ms=latency_ms,
                error_code="vector_store_missing",
                summary=(
                    "索引目录缺少 default__vector_store.json"
                    if not vector_exists
                    else "default__vector_store.json 文件为空"
                ),
                detail=detail,
            )

        if self.responder is not None and not tier2_ready:
            return self._make_result(
                service_key="rag_index",
                probe_mode="light",
                status="degraded",
                latency_ms=latency_ms,
                error_code="tier2_not_loaded",
                summary=f"磁盘索引存在（{chunk_count} 块），但 Tier 2 响应器未就绪",
                detail=detail,
            )

        if asset_load_errors:
            bad_files = "、".join(
                (
                    f"{item['category']}/{item['filename']}"
                    if item.get("category")
                    else item.get("filename", "")
                )
                for item in asset_load_errors[:5]
                if item.get("filename")
            )
            extra_suffix = (
                f" 等 {len(asset_load_errors)} 个文件"
                if len(asset_load_errors) > 5
                else f"（共 {len(asset_load_errors)} 个）"
            )
            return self._make_result(
                service_key="rag_index",
                probe_mode="light",
                status="degraded",
                latency_ms=latency_ms,
                error_code="asset_load_errors",
                summary=f"索引就绪，但存在损坏的动态资产文件：{bad_files}{extra_suffix}",
                detail=detail,
            )

        preset_suffix = f"，已加载 {preset_count} 条预设" if preset_count is not None else ""
        return self._make_result(
            service_key="rag_index",
            probe_mode="light",
            status="ok",
            latency_ms=latency_ms,
            summary=f"索引就绪（{doc_count} 篇文档 / {chunk_count} 个文本块{preset_suffix}）",
            detail=detail,
        )
