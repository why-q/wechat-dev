"""Create, edit, move, delete, and export dynamic corpus files."""

from __future__ import annotations

from contextlib import ExitStack
import errno
import os
from pathlib import Path
import shutil
from typing import Callable, Sequence

from .assets_migration import resolve_active_corpus_dirs
from .dashboard_rag import MarkdownEditConflictError, markdown_edit_revision, read_corpus_markdown_file
from .db import SupportStore
from .knowledge_corpus import _open_corpus_directory, _open_corpus_file
from .rag_pipeline_support import (
    CorpusMoveOutcome,
    VALID_CORPUS_MOVE_TARGETS,
    _LOGGER,
    _append_audit_jsonl,
    _atomic_create_new_text,
    _build_created_corpus_filename,
    _lock_corpus_writes,
    _normalize_corpus_prefix,
    _now_utc8_iso,
    _validate_corpus_filename,
    _validate_corpus_markdown,
)
from .runtime_logs import log_info
from .shared import atomic_write_text


class _RagPromotionCorpusMixin:
    """Methods that mutate and export dynamic corpus files."""

    def import_corpus_documents(
        self,
        documents: Sequence[tuple[str, str]],
        *,
        before_create: Callable[[], bool] | None = None,
    ) -> tuple[Path, ...] | None:
        """Create new corpus documents after an optional pre-write callback, without replacing assets."""
        if not documents:
            return ()

        prepared: list[tuple[str, str]] = []
        seen: set[str] = set()
        for filename, raw_markdown in documents:
            clean_name = _validate_corpus_filename(filename)
            if clean_name in seen:
                raise FileExistsError(f"批量导入包含重复语料文件：{clean_name}")
            seen.add(clean_name)
            prepared.append((clean_name, _validate_corpus_markdown(raw_markdown)))

        root = self.dynamic_corpus_dir.resolve()
        targets = [(name, root / name, content) for name, content in prepared]
        with _lock_corpus_writes(
            root,
            db_path=self.db_path,
            index_mutation=any(name.startswith("0.") for name, _, _ in targets),
        ):
            _, overlay = resolve_active_corpus_dirs(self.corpus_dir, self.dynamic_corpus_dir)
            static_corpus_active = overlay is not None
            for name, target, _ in targets:
                if target.is_symlink() or target.exists():
                    raise FileExistsError(f"语料文档已存在：{name}")
                if target.resolve().parent != root:
                    raise ValueError(f"非法语料文件路径：{name}")
                static_target = self.corpus_dir / name
                if static_corpus_active and (static_target.is_symlink() or static_target.exists()):
                    raise FileExistsError(f"静态语料文档已存在：{name}")

            if before_create is not None and not before_create():
                return None

            created: list[Path] = []
            try:
                for _, target, content in targets:
                    _atomic_create_new_text(target, content, mode=0o600, dir_mode=0o700)
                    created.append(target)
            except BaseException:
                for target in created:
                    try:
                        target.unlink(missing_ok=True)
                    except OSError:
                        _LOGGER.exception("Corpus batch import rollback failed: file=%s", target.name)
                raise
        return tuple(created)

    def write_corpus_document(
        self,
        filename: str,
        raw_markdown: str,
        *,
        actor: str,
        synchronous_rebuild: bool = False,
        expected_revision: str | None = None,
    ) -> tuple[Path, bool]:
        """Atomically write a corpus document, checking the editor snapshot when provided."""
        clean_name = _validate_corpus_filename(filename)
        content = _validate_corpus_markdown(raw_markdown)

        root = self.dynamic_corpus_dir.resolve()
        target = root / clean_name
        with _lock_corpus_writes(root, db_path=self.db_path, index_mutation=clean_name.startswith("0.")):
            if target.is_symlink():
                raise ValueError(f"禁止写入符号链接文件：{clean_name}")
            if target.resolve().parent != root:
                raise ValueError(f"非法语料文件路径：{clean_name}")

            if expected_revision is not None:
                current = read_corpus_markdown_file(self.corpus_dir, self.dynamic_corpus_dir, clean_name)
                if current is None or markdown_edit_revision(current[1], is_dynamic=current[2]) != expected_revision:
                    raise MarkdownEditConflictError
                if not current[2]:
                    try:
                        _atomic_create_new_text(target, content, mode=0o600, dir_mode=0o700)
                    except FileExistsError as exc:
                        raise MarkdownEditConflictError from exc
                else:
                    atomic_write_text(target, content, mode=0o600, dir_mode=0o700)
            else:
                atomic_write_text(target, content, mode=0o600, dir_mode=0o700)
        try:
            _append_audit_jsonl(
                self.dynamic_corpus_dir / "promotion-log.jsonl",
                {
                    "ts": _now_utc8_iso(),
                    "action": "write_corpus_doc",
                    "actor": actor,
                    "file": clean_name,
                },
            )
        except OSError as exc:
            _LOGGER.warning(
                "Corpus write audit append failed: file=%s reason=%s",
                clean_name,
                type(exc).__name__,
            )

        rebuild_triggered = False
        if clean_name.startswith("0."):
            self.trigger_index_rebuild(
                reason=f"write:{clean_name}",
                synchronous=synchronous_rebuild,
            )
            rebuild_triggered = True
        return target, rebuild_triggered

    def create_corpus_document(
        self,
        *,
        prefix: str,
        title: str,
        raw_markdown: str,
        actor: str,
        filename: str | None = None,
        synchronous_rebuild: bool = False,
    ) -> tuple[Path, bool]:
        """Create a brand-new `0.*.md` or `9.*.md` file in `dynamic_corpus_dir` without overwriting."""
        clean_prefix = _normalize_corpus_prefix(prefix)
        clean_title = str(title or "").strip()
        if filename is not None and str(filename).strip():
            clean_name = _validate_corpus_filename(filename)
            if not clean_name.startswith(clean_prefix):
                raise ValueError(f"文件名 {clean_name!r} 与前缀 {clean_prefix!r} 不一致")
        else:
            if not clean_title:
                raise ValueError("创建语料文档时 title 或 filename 不能为空")
            clean_name = _build_created_corpus_filename(clean_prefix, clean_title)

        content = _validate_corpus_markdown(raw_markdown)

        root = self.dynamic_corpus_dir.resolve()
        target = root / clean_name
        with _lock_corpus_writes(root, db_path=self.db_path, index_mutation=clean_name.startswith("0.")):
            if target.is_symlink() or target.exists():
                raise FileExistsError(f"语料文档已存在：{clean_name}")
            if target.resolve().parent != root:
                raise ValueError(f"非法语料文件路径：{clean_name}")
            _atomic_create_new_text(target, content, mode=0o600, dir_mode=0o700)
        try:
            _append_audit_jsonl(
                self.dynamic_corpus_dir / "promotion-log.jsonl",
                {
                    "ts": _now_utc8_iso(),
                    "action": "create_corpus_doc",
                    "actor": actor,
                    "file": clean_name,
                    "prefix": clean_prefix,
                    "title": clean_title,
                },
            )
        except OSError as exc:
            _LOGGER.warning(
                "Corpus create audit append failed: file=%s reason=%s",
                clean_name,
                type(exc).__name__,
            )

        rebuild_triggered = False
        if clean_name.startswith("0."):
            self.trigger_index_rebuild(
                reason=f"create:{clean_name}",
                synchronous=synchronous_rebuild,
            )
            rebuild_triggered = True
        return target, rebuild_triggered

    def delete_dynamic_corpus_file(
        self,
        filename: str,
        *,
        actor: str,
        synchronous_rebuild: bool = False,
    ) -> tuple[bool, bool]:
        """Safely delete a runtime-promoted `0.*.md` or `9.*.md` from `dynamic_corpus_dir`."""
        deleted_count, rebuild_triggered = self.delete_dynamic_corpus_files(
            (filename,),
            actor=actor,
            synchronous_rebuild=synchronous_rebuild,
        )
        return deleted_count > 0, rebuild_triggered

    def delete_dynamic_corpus_files(
        self,
        filenames: Sequence[str],
        *,
        actor: str,
        synchronous_rebuild: bool = False,
    ) -> tuple[int, bool]:
        """Safely batch-delete runtime-promoted `0.*.md` / `9.*.md` files with coalesced rebuild."""
        if not self.dynamic_corpus_dir.is_dir():
            return 0, False
        root = self.dynamic_corpus_dir.resolve()
        deleted_files: list[str] = []
        deleted_tier2 = 0
        seen: set[str] = set()

        for raw_name in filenames:
            clean_name = str(raw_name or "").strip()
            if (
                not clean_name
                or clean_name in seen
                or "/" in clean_name
                or "\\" in clean_name
                or ".." in clean_name
                or clean_name.startswith(".")
                or not clean_name.lower().endswith(".md")
                or not (clean_name.startswith("0.") or clean_name.startswith("9."))
            ):
                continue
            seen.add(clean_name)
            raw_target = root / clean_name
            if raw_target.is_symlink():
                continue
            target = raw_target.resolve()
            if target.parent != root or not target.is_file():
                continue
            try:
                with _lock_corpus_writes(
                    root,
                    db_path=self.db_path,
                    index_mutation=clean_name.startswith("0."),
                ):
                    target.unlink()
            except OSError:
                continue
            deleted_files.append(clean_name)
            if clean_name.startswith("0."):
                deleted_tier2 += 1
            try:
                _append_audit_jsonl(
                    self.dynamic_corpus_dir / "promotion-log.jsonl",
                    {
                        "ts": _now_utc8_iso(),
                        "action": "delete_dynamic_corpus",
                        "actor": actor,
                        "file": clean_name,
                    },
                )
            except OSError as exc:
                _LOGGER.warning(
                    "Dynamic corpus delete audit append failed: file=%s reason=%s",
                    clean_name,
                    type(exc).__name__,
                )

        rebuild_triggered = False
        if deleted_tier2 > 0:
            reason = (
                f"delete:{deleted_files[0]}"
                if len(deleted_files) == 1
                else f"delete_batch:{deleted_tier2}_docs"
            )
            self.trigger_index_rebuild(
                reason=reason,
                synchronous=synchronous_rebuild,
            )
            rebuild_triggered = True
        return len(deleted_files), rebuild_triggered

    def move_corpus_file(
        self,
        filename: str,
        *,
        target: str,
        actor: str,
        store: SupportStore | None = None,
        synchronous_rebuild: bool = False,
    ) -> CorpusMoveOutcome:
        """Atomically move one `0.` or `9.` corpus file between `tier2` and `background`."""
        return self.move_corpus_files(
            (filename,),
            target=target,
            actor=actor,
            store=store,
            synchronous_rebuild=synchronous_rebuild,
        )

    def move_corpus_files(
        self,
        filenames: Sequence[str],
        *,
        target: str,
        actor: str,
        store: SupportStore | None = None,
        synchronous_rebuild: bool = False,
    ) -> CorpusMoveOutcome:
        """Atomically move one or more `0.` / `9.` corpus files between `tier2` and `background`."""
        clean_target = str(target or "").strip().lower()
        deduped: list[str] = []
        seen: set[str] = set()
        for raw_name in filenames:
            clean_name = str(raw_name or "").strip()
            if not clean_name or clean_name in seen:
                continue
            seen.add(clean_name)
            deduped.append(clean_name)

        if clean_target not in VALID_CORPUS_MOVE_TARGETS:
            return CorpusMoveOutcome(
                ok=False,
                target=clean_target,
                moved_count=0,
                skipped_count=len(deduped),
                conflict_count=0,
                invalid_count=len(deduped),
                moved_files=(),
                rebuild_triggered=False,
                errors=("无效的语料转移目标，仅支持 tier2 / background",),
            )

        if not self.dynamic_corpus_dir.is_dir():
            return CorpusMoveOutcome(
                ok=False,
                target=clean_target,
                moved_count=0,
                skipped_count=len(deduped),
                conflict_count=0,
                invalid_count=0,
                moved_files=(),
                rebuild_triggered=False,
                errors=("动态语料目录不存在，无法转移文档",),
            )

        dest_prefix = "0." if clean_target == "tier2" else "9."
        src_prefix = "9." if clean_target == "tier2" else "0."
        root = self.dynamic_corpus_dir.resolve()
        _, overlay = resolve_active_corpus_dirs(self.corpus_dir, self.dynamic_corpus_dir)
        corpus_seeded = overlay is None
        audit_path = self.dynamic_corpus_dir / "promotion-log.jsonl"

        moved_files: list[tuple[str, str]] = []
        errors: list[str] = []
        conflict_count = 0
        invalid_count = 0

        for clean_name in deduped:
            try:
                _validate_corpus_filename(clean_name)
            except ValueError as exc:
                invalid_count += 1
                errors.append(str(exc))
                continue

            if not clean_name.startswith(src_prefix):
                invalid_count += 1
                errors.append(f"文档前缀与目标方向不匹配：{clean_name}")
                continue

            raw_src = root / clean_name
            if raw_src.is_symlink():
                invalid_count += 1
                errors.append(f"禁止转移符号链接文件：{clean_name}")
                continue
            src_path = raw_src.resolve()
            if src_path.parent != root or not src_path.is_file():
                errors.append(f"语料文件不存在或路径非法：{clean_name}")
                continue

            try:
                dest_name = _validate_corpus_filename(f"{dest_prefix}{clean_name[2:]}")
            except ValueError as exc:
                invalid_count += 1
                errors.append(str(exc))
                continue

            raw_dest = root / dest_name
            if raw_dest.is_symlink() or raw_dest.exists():
                conflict_count += 1
                errors.append(f"目标文件已存在：{dest_name}")
                continue
            if raw_dest.resolve().parent != root:
                invalid_count += 1
                errors.append(f"非法目标路径：{dest_name}")
                continue

            if not corpus_seeded:
                static_dest = self.corpus_dir / dest_name
                if static_dest.is_symlink() or static_dest.exists():
                    conflict_count += 1
                    errors.append(f"静态基线目录已存在同名文件：{dest_name}")
                    continue

            if clean_target == "tier2":
                try:
                    raw_text = src_path.read_text(encoding="utf-8")
                    _validate_corpus_markdown(raw_text)
                except (OSError, UnicodeDecodeError, ValueError) as exc:
                    invalid_count += 1
                    errors.append(f"文档内容未通过校验，无法转入向量检索：{clean_name}（{exc}）")
                    continue

            with _lock_corpus_writes(
                root,
                db_path=self.db_path,
                index_mutation=src_prefix == "0." or dest_prefix == "0.",
            ):
                try:
                    os.link(src_path, raw_dest)
                except FileExistsError:
                    conflict_count += 1
                    errors.append(f"目标文件已存在：{dest_name}")
                    continue
                except OSError as exc:
                    if exc.errno in (errno.EXDEV, errno.EPERM, errno.ENOTSUP, errno.EOPNOTSUPP):
                        if raw_dest.is_symlink() or raw_dest.exists():
                            conflict_count += 1
                            errors.append(f"目标文件已存在：{dest_name}")
                            continue
                        try:
                            os.replace(src_path, raw_dest)
                        except OSError as rep_exc:
                            errors.append(f"转移失败：{clean_name}（{type(rep_exc).__name__}）")
                            continue
                    else:
                        errors.append(f"转移失败：{clean_name}（{type(exc).__name__}）")
                        continue
                else:
                    try:
                        src_path.unlink()
                    except OSError as exc:
                        raw_dest.unlink(missing_ok=True)
                        errors.append(f"移除源文件失败，已回滚：{clean_name}（{type(exc).__name__}）")
                        continue

            moved_files.append((clean_name, dest_name))
            try:
                _append_audit_jsonl(
                    audit_path,
                    {
                        "ts": _now_utc8_iso(),
                        "action": "move_corpus_layer",
                        "target": clean_target,
                        "actor": actor,
                        "from_file": clean_name,
                        "to_file": dest_name,
                    },
                )
            except OSError as exc:
                _LOGGER.warning(
                    "Corpus move audit append failed: from=%s to=%s reason=%s",
                    clean_name,
                    dest_name,
                    type(exc).__name__,
                )

        rebuild_triggered = False
        if moved_files:
            reason = (
                f"move:{moved_files[0][0]}->{moved_files[0][1]}"
                if len(moved_files) == 1
                else f"move_batch:{clean_target}:{len(moved_files)}_docs"
            )
            self.trigger_index_rebuild(
                reason=reason,
                synchronous=synchronous_rebuild,
            )
            rebuild_triggered = True
            log_info(
                "rag",
                "corpus.moved",
                f"语料分层转移完成：target={clean_target}，成功 {len(moved_files)} 篇，跳过 {max(0, len(deduped) - len(moved_files))} 篇",
                flow_stage="知识库 → 语料分层转移",
                detail={
                    "target": clean_target,
                    "actor": actor,
                    "moved_count": len(moved_files),
                    "skipped_count": max(0, len(deduped) - len(moved_files)),
                    "moved_files": [{"from": s, "to": d} for s, d in moved_files],
                    "rebuild_triggered": rebuild_triggered,
                },
                store=store,
            )

        return CorpusMoveOutcome(
            ok=len(moved_files) > 0,
            target=clean_target,
            moved_count=len(moved_files),
            skipped_count=max(0, len(deduped) - len(moved_files)),
            conflict_count=conflict_count,
            invalid_count=invalid_count,
            moved_files=tuple(moved_files),
            rebuild_triggered=rebuild_triggered,
            errors=tuple(errors),
        )


def export_dynamic_corpus(dynamic_corpus_dir: Path, target_corpus_dir: Path) -> list[Path]:
    """Copy runtime-promoted `0.*.md` and `9.*.md` documents into the Git corpus directory."""
    src_dir = Path(dynamic_corpus_dir)
    dst_dir = Path(target_corpus_dir)
    exported: list[Path] = []
    with ExitStack() as stack:
        try:
            src_dir_fd = stack.enter_context(_open_corpus_directory(src_dir))
        except (FileNotFoundError, NotADirectoryError):
            return []
        dst_dir_fd = stack.enter_context(_open_corpus_directory(dst_dir, create=True))
        with os.scandir(src_dir_fd) as entries:
            names = sorted(
                entry.name
                for entry in entries
                if entry.name.startswith(("0.", "9."))
                and entry.name.lower().endswith(".md")
                and entry.is_file(follow_symlinks=False)
            )
        for name in names:
            src_fd = _open_corpus_file(src_dir_fd, name)
            if src_fd is None:
                continue
            with os.fdopen(src_fd, "rb") as source:
                dst_fd = _open_corpus_file(dst_dir_fd, name, os.O_WRONLY | os.O_CREAT, 0o644)
                if dst_fd is None:
                    continue
                with os.fdopen(dst_fd, "wb") as target:
                    if os.path.samestat(os.fstat(src_fd), os.fstat(dst_fd)):
                        raise shutil.SameFileError(src_dir / name, dst_dir / name)
                    target.truncate(0)
                    shutil.copyfileobj(source, target)
            exported.append(dst_dir / name)
    return exported
