"""Promote staged articles into corpus, preset, or background destinations."""

from __future__ import annotations

import hashlib
import sqlite3
from pathlib import Path
from typing import Sequence

import yaml

from .articles import ArticleArchiveError, ArticleArchiveStore, _normalize_article_url
from .dashboard_rag import _has_real_staged_body, markdown_edit_revision, mark_staged_files_promoted
from .db import SupportStore
from .preset_workflow import generate_preset_proposal
from .presets import PresetCatalog, split_frontmatter
from .rag_pipeline_support import (
    PromotionOutcome,
    PresetLlmFn,
    VALID_PROMOTE_TARGETS,
    _LOGGER,
    _PRESET_BODY_MAX_CHARS,
    _append_audit_jsonl,
    _atomic_create_new_text,
    _lock_corpus_writes,
    _now_utc8_iso,
    _render_promoted_markdown,
    safe_promoted_filename,
)
from .runtime_logs import format_exception_detail, log_error, log_info


class _RagPromotionPromotionMixin:
    """Methods that validate and publish staged knowledge documents."""

    def _validate_staged_file(self, filename: str) -> Path | None:
        clean_name = str(filename or "").strip()
        if (
            not clean_name
            or "/" in clean_name
            or "\\" in clean_name
            or ".." in clean_name
            or clean_name.startswith(".")
            or not clean_name.lower().endswith(".md")
        ):
            return None
        root = self.staged_dir.resolve()
        target = (root / clean_name).resolve()
        if target.parent != root or not target.is_file():
            return None
        return target

    def promote_staged_files(
        self,
        filenames: Sequence[str],
        *,
        target: str,
        actor: str,
        store: SupportStore | None = None,
        preset_catalog: PresetCatalog | None = None,
        preset_llm_fn: PresetLlmFn | None = None,
        synchronous_rebuild: bool = False,
    ) -> PromotionOutcome:
        """Promote one or more staged `.md` files into `tier2`, `preset`, or `background`."""
        clean_target = str(target or "").strip().lower()
        if clean_target not in VALID_PROMOTE_TARGETS:
            return PromotionOutcome(
                ok=False,
                target=clean_target,
                promoted_count=0,
                skipped_count=len(filenames),
                target_files=(),
                draft_ids=(),
                rebuild_triggered=False,
                errors=("无效的分流目标，仅支持 tier2 / preset / background",),
            )
        if clean_target == "preset" and store is None:
            return PromotionOutcome(
                ok=False,
                target=clean_target,
                promoted_count=0,
                skipped_count=len(filenames),
                target_files=(),
                draft_ids=(),
                rebuild_triggered=False,
                errors=("数据库未就绪，无法创建 1. 固定答案草稿",),
            )

        archive_store = ArticleArchiveStore(self.staged_dir)
        manifest_path = self.staged_dir / "manifest.json"
        if manifest_path.is_file():
            try:
                archive_store.load_manifest()
            except ArticleArchiveError as exc:
                log_error(
                    "rag",
                    "rag.manifest_corrupt",
                    "暂存目录 manifest.json 损坏或无法读取，已中止分流",
                    flow_stage="知识库 → 清单文件损坏",
                    detail={**format_exception_detail(exc), "target": clean_target},
                    store=store,
                    also_stdlib=False,
                )
                _LOGGER.error(
                    "Staged manifest pre-flight check failed: %s",
                    exc,
                    extra={"_runtime_log_recorded": True},
                )
                return PromotionOutcome(
                    ok=False,
                    target=clean_target,
                    promoted_count=0,
                    skipped_count=len(filenames),
                    target_files=(),
                    draft_ids=(),
                    rebuild_triggered=False,
                    errors=("暂存目录 manifest.json 损坏或无法读取，已中止分流，请先修复 manifest.json",),
                )

        promoted_staged_names: list[str] = []
        promoted_snapshots: dict[str, str] = {}
        target_files: list[str] = []
        draft_ids: list[int] = []
        errors: list[str] = []
        seen: set[str] = set()
        audit_path = self.dynamic_corpus_dir / "promotion-log.jsonl"

        for raw_name in filenames:
            clean_name = str(raw_name or "").strip()
            if not clean_name or clean_name in seen:
                continue
            seen.add(clean_name)
            staged_file = self._validate_staged_file(clean_name)
            if staged_file is None:
                errors.append(f"文件不存在或路径非法：{clean_name}")
                continue
            try:
                raw_text = staged_file.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                errors.append(f"读取或解码失败：{clean_name}")
                continue

            try:
                fm, body = split_frontmatter(raw_text)
            except yaml.YAMLError:
                errors.append(f"Frontmatter YAML 解析失败：{clean_name}")
                continue

            title = str(fm.get("title") or staged_file.stem).strip() or staged_file.stem
            clean_body = body.strip()
            if not _has_real_staged_body(clean_body, title):
                errors.append(f"空正文/纯图文档无法分流：{clean_name}")
                continue
            source_url = _normalize_article_url(fm.get("source"))
            author = str(fm.get("author") or "").strip()
            published = str(fm.get("published") or fm.get("update_time") or "").strip()
            if len(published) > 10 and "T" in published:
                published = published[:10]

            if clean_target in {"tier2", "background"}:
                prefix = "0." if clean_target == "tier2" else "9."
                body_digest = hashlib.sha256(clean_body.encode("utf-8")).hexdigest()
                dest_name = safe_promoted_filename(prefix, title, seed=source_url or clean_name)
                dest_name = f"{dest_name[:-3]}-{body_digest}.md"
                dest_path = self.dynamic_corpus_dir / dest_name
                try:
                    rendered = _render_promoted_markdown(
                        title=title,
                        source_url=source_url,
                        body=clean_body,
                        author=author,
                        published=published,
                        actor=actor,
                        promoted_from=clean_name,
                    )
                    # Mixed uploads also lock the corpus before the staged archive.
                    with _lock_corpus_writes(
                        dest_path.parent.resolve(),
                        db_path=self.db_path,
                        index_mutation=clean_target == "tier2",
                    ), archive_store.locked():
                        current_file = self._validate_staged_file(clean_name)
                        if current_file is None or markdown_edit_revision(
                            current_file.read_text(encoding="utf-8")
                        ) != markdown_edit_revision(raw_text):
                            errors.append(f"暂存文件已更新，保留新版待分流：{clean_name}")
                            continue
                        _atomic_create_new_text(dest_path, rendered, mode=0o600, dir_mode=0o700)
                except (yaml.YAMLError, UnicodeDecodeError, OSError) as exc:
                    errors.append(f"写入目标目录失败：{clean_name}（{type(exc).__name__}）")
                    continue
                target_files.append(dest_name)
                promoted_staged_names.append(clean_name)
                promoted_snapshots[clean_name] = markdown_edit_revision(raw_text)
                try:
                    _append_audit_jsonl(
                        audit_path,
                        {
                            "ts": _now_utc8_iso(),
                            "action": "promote",
                            "target": clean_target,
                            "actor": actor,
                            "from_staged": clean_name,
                            "to_file": dest_name,
                            "title": title,
                        },
                    )
                except OSError as exc:
                    _LOGGER.warning("Promotion audit append failed: file=%s reason=%s", dest_name, type(exc).__name__)
            elif clean_target == "preset":
                assert store is not None
                catalog = preset_catalog if preset_catalog is not None else PresetCatalog([])
                excerpt = clean_body[:_PRESET_BODY_MAX_CHARS]
                try:
                    proposal = generate_preset_proposal(
                        question=title,
                        staff_reply=excerpt,
                        catalog=catalog,
                        llm_fn=preset_llm_fn,
                    )
                    created = store.create_preset_draft(
                        source_question=f"[文档分流] {title}",
                        staff_reply=excerpt,
                        mode=proposal.mode,
                        target_preset_id=proposal.target_preset_id,
                        preset_id=proposal.preset_id,
                        title=proposal.title or title,
                        aliases=proposal.aliases or (title,),
                        applicability=proposal.applicability,
                        body=proposal.body or excerpt,
                        ai_generation_note=proposal.note or f"由暂存文档 {clean_name} 自动分流生成",
                        created_by=actor,
                    )
                except (sqlite3.Error, ValueError, OSError, yaml.YAMLError, UnicodeDecodeError) as exc:
                    errors.append(f"生成模板草稿失败：{clean_name}（{type(exc).__name__}）")
                    continue
                draft_id = int(created.get("draft_id") or created.get("id") or 0)
                draft_ids.append(draft_id)
                promoted_staged_names.append(clean_name)
                promoted_snapshots[clean_name] = markdown_edit_revision(raw_text)
                try:
                    _append_audit_jsonl(
                        audit_path,
                        {
                            "ts": _now_utc8_iso(),
                            "action": "promote",
                            "target": "preset",
                            "actor": actor,
                            "from_staged": clean_name,
                            "draft_id": draft_id,
                            "title": title,
                        },
                    )
                except OSError as exc:
                    _LOGGER.warning("Promotion audit append failed: draft_id=%d reason=%s", draft_id, type(exc).__name__)

        if promoted_staged_names:
            unchanged_names: list[str] = []
            with archive_store.locked():
                for name in promoted_staged_names:
                    current_file = self._validate_staged_file(name)
                    if current_file is None:
                        errors.append(f"暂存文件已变化，保留现状：{name}")
                        continue
                    try:
                        current_text = current_file.read_text(encoding="utf-8")
                    except (OSError, UnicodeDecodeError):
                        errors.append(f"暂存文件无法复核，保留现状：{name}")
                        continue
                    if markdown_edit_revision(current_text) != promoted_snapshots[name]:
                        errors.append(f"暂存文件已更新，保留新版待分流：{name}")
                        continue
                    unchanged_names.append(name)
                if unchanged_names:
                    mark_staged_files_promoted(self.staged_dir, unchanged_names)

        rebuild_triggered = False
        if clean_target == "tier2" and promoted_staged_names:
            self.trigger_index_rebuild(
                reason=f"promote:{len(promoted_staged_names)}_docs",
                synchronous=synchronous_rebuild,
            )
            rebuild_triggered = True

        skipped = max(0, len(seen) - len(promoted_staged_names))
        if promoted_staged_names:
            log_info(
                "rag",
                "rag.promoted",
                f"暂存文档分流完成：target={clean_target}，成功 {len(promoted_staged_names)} 篇，跳过 {skipped} 篇",
                flow_stage="知识库 → 暂存文档分流",
                detail={
                    "target": clean_target,
                    "actor": actor,
                    "promoted_count": len(promoted_staged_names),
                    "skipped_count": skipped,
                    "target_files": target_files,
                    "draft_ids": draft_ids,
                    "rebuild_triggered": rebuild_triggered,
                },
                store=store,
            )
        return PromotionOutcome(
            ok=len(promoted_staged_names) > 0,
            target=clean_target,
            promoted_count=len(promoted_staged_names),
            skipped_count=skipped,
            target_files=tuple(target_files),
            draft_ids=tuple(draft_ids),
            rebuild_triggered=rebuild_triggered,
            errors=tuple(errors),
        )
