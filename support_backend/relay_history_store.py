from __future__ import annotations

import codecs
import json
import os
import sqlite3
import stat
import time
from contextlib import AbstractContextManager, closing
from pathlib import Path
from typing import Any, Callable

from support_backend.monitor import MAX_BACKUP_RELAY_BYTES


class RelayEventHistoryMixin:
    """Transactional history restore and clear operations for relay event stores."""

    def history_guard(self) -> AbstractContextManager[Any]:
        """Acquire before any SQLite store lock; release in the same synchronous worker."""
        return self._lock

    def snapshot_bytes(self, *, max_bytes: int | None = None) -> bytes | None:
        """Return a thread-safe raw byte snapshot of the JSONL relay log, or None if absent."""
        with self._lock:
            try:
                with self.log_path.open("rb") as stream:
                    size = os.fstat(stream.fileno()).st_size
                    if max_bytes is not None and size > max_bytes:
                        raise ValueError("backup_too_large")
                    return stream.read(size)
            except FileNotFoundError:
                return None

    def _replace_log(self, index: sqlite3.Connection, text: str, *, discard_pending: bool) -> None:
        self._publish_log(
            index, lambda: self._atomic_write_text(self.log_path, text, mode=0o600, dir_mode=0o700),
            discard_pending=discard_pending,
        )

    def _publish_log(
        self, index: sqlite3.Connection, replace: Callable[[], Path], *, discard_pending: bool
    ) -> None:
        # Retain pending entries only when the replacement contains their log generation.
        with index:
            index.execute("UPDATE log_checkpoint SET discard_on_replace=?", (discard_pending,))
        try:
            replace()
        except OSError:
            if not discard_pending:
                with index:
                    index.execute("UPDATE log_checkpoint SET discard_on_replace=1")
            raise
        self._fsync_log_parent()
        self._refresh_index(index)

    def _history_restore_paths(self) -> tuple[Path, Path, Path]:
        stem = f".{self.log_path.name}.history-restore"
        return (
            self.log_path.with_name(f"{stem}.json"),
            self.log_path.with_name(f"{stem}.target"),
            self.log_path.with_name(f"{stem}.previous"),
        )

    def _normalized_restore_text(self, raw_bytes: bytes) -> tuple[str, int]:
        try:
            text = raw_bytes.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError("invalid_relay_log_encoding") from exc
        cutoff = time.time() - self._relay_log_retention_seconds()
        lines: list[str] = []
        for line in text.split("\n"):
            stripped = line.strip()
            if not stripped:
                continue
            try:
                item = json.loads(stripped)
            except ValueError as exc:
                raise ValueError("invalid_relay_log_json") from exc
            if not isinstance(item, dict):
                raise ValueError("invalid_relay_log_json")
            if not self._record_expired(item, cutoff):
                lines.append(stripped + "\n")
        return "".join(lines), len(lines)

    def _write_restore_manifest(self, path: Path, data: dict[str, Any]) -> None:
        self._atomic_write_text(path, json.dumps(data, separators=(",", ":")), mode=0o600, dir_mode=0o700)

    def _read_restore_manifest(self, path: Path) -> dict[str, Any] | None:
        if path.is_symlink():
            raise OSError("invalid_relay_history_restore_manifest")
        try:
            info = path.lstat()
        except FileNotFoundError:
            return None
        if not stat.S_ISREG(info.st_mode):
            raise OSError("invalid_relay_history_restore_manifest")
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, UnicodeDecodeError) as exc:
            raise OSError("invalid_relay_history_restore_manifest") from exc
        if (
            not isinstance(data, dict)
            or type(data.get("epoch")) is not int
            or data["epoch"] < 1
            or data.get("state") not in {"commit", "rollback", "done"}
            or type(data.get("previous_exists")) is not bool
            or type(data.get("rollback_epoch", 0)) is not int
            or type(data.get("replace_log", True)) is not bool
        ):
            raise OSError("invalid_relay_history_restore_manifest")
        return data

    def _stage_previous_log(self, previous: Path, max_bytes: int) -> bool:
        try:
            source_fd = os.open(self.log_path, os.O_RDONLY | os.O_NONBLOCK)
        except FileNotFoundError:
            return False
        with os.fdopen(source_fd, "rb") as source:
            info = os.fstat(source.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise OSError("invalid_relay_history_log")
            if info.st_size > max_bytes:
                raise ValueError("backup_too_large")
            fd = os.open(previous, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as snapshot:
                remaining = max_bytes
                decoder = codecs.getincrementaldecoder("utf-8")()
                try:
                    while chunk := source.read(min(64 * 1024, remaining + 1)):
                        remaining -= len(chunk)
                        if remaining < 0:
                            raise ValueError("backup_too_large")
                        decoder.decode(chunk)
                        snapshot.write(chunk)
                    decoder.decode(b"", final=True)
                except UnicodeDecodeError as exc:
                    raise ValueError("invalid_relay_log_encoding") from exc
                snapshot.flush()
                os.fsync(snapshot.fileno())
        return True

    def _replace_log_from_stage(
        self, index: sqlite3.Connection, stage: Path, *, discard_pending: bool,
    ) -> int:
        try:
            source_fd = os.open(stage, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError as exc:
            raise OSError("missing_relay_history_restore_stage") from exc
        except OSError as exc:
            raise OSError("invalid_relay_history_restore_stage") from exc
        publish = self._history_restore_paths()[0].with_suffix(".publish")
        with os.fdopen(source_fd, "rb") as source:
            if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
                raise OSError("invalid_relay_history_restore_stage")
            # Keep the durable stage intact until the manifest records completion.
            publish.unlink(missing_ok=True)
            fd = os.open(publish, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                count = 0
                with os.fdopen(fd, "wb") as replacement:
                    decoder = codecs.getincrementaldecoder("utf-8")()
                    while chunk := source.read(64 * 1024):
                        decoder.decode(chunk)
                        replacement.write(chunk)
                        count += chunk.count(b"\n")
                    decoder.decode(b"", final=True)
                    replacement.flush()
                    os.fsync(replacement.fileno())
                self._publish_log(index, lambda: publish.replace(self.log_path), discard_pending=discard_pending)
            except UnicodeDecodeError as exc:
                raise OSError("invalid_relay_history_restore_stage") from exc
            finally:
                publish.unlink(missing_ok=True)
        return count

    def _cleanup_history_restore(self, index: sqlite3.Connection, paths: tuple[Path, Path, Path]) -> None:
        with index:
            index.execute("DELETE FROM restore_pending_ingest")
        manifest, target, previous = paths
        for path in (target, previous, manifest.with_suffix(".publish"), manifest):
            if path.is_symlink():
                raise OSError("invalid_relay_history_restore_stage")
            try:
                info = path.lstat()
            except FileNotFoundError:
                continue
            if not stat.S_ISREG(info.st_mode):
                raise OSError("invalid_relay_history_restore_stage")
            path.unlink()
        self._fsync_log_parent()

    def stage_history_restore(
        self, epoch: int, raw_bytes: bytes | None, *, max_bytes: int = MAX_BACKUP_RELAY_BYTES,
    ) -> int:
        """Stage bounded rollback state before SQLite commits. None leaves the live JSONL in place."""
        if type(epoch) is not int or epoch < 1:
            raise ValueError("invalid_history_restore_epoch")
        target_text, count = (
            self._normalized_restore_text(raw_bytes) if raw_bytes is not None else (None, 0)
        )
        paths = self._history_restore_paths()
        manifest, target, previous = paths
        with self._lock, closing(self._open_index()) as index:
            if self._read_restore_manifest(manifest) is not None:
                raise FileExistsError("history_restore_stage_exists")
            self._cleanup_history_restore(index, paths)
            try:
                # Pending callbacks need their own rollback copy even when the restore keeps the live JSONL.
                pending_bytes = index.execute(
                    """
                    SELECT COALESCE(SUM(length(CAST(seq AS BLOB)) + length(CAST(payload AS BLOB))
                        + length(CAST(client_ip AS BLOB)) + length(CAST(relay_id AS BLOB)) + 16), 0)
                    FROM pending_ingest WHERE maintenance_epoch = ?
                    """,
                    (epoch - 1,),
                ).fetchone()[0]
                if pending_bytes > max_bytes:
                    raise ValueError("backup_too_large")
                previous_exists = False
                if target_text is not None:
                    previous_exists = self._stage_previous_log(previous, max_bytes - pending_bytes)
                    self._atomic_write_text(target, target_text, mode=0o600, dir_mode=0o700)
                self._refresh_index(index)
                # Publishing another log clears the live queue. Keep its committed callbacks for rollback.
                with index:
                    index.execute(
                        """
                        INSERT INTO restore_pending_ingest
                        SELECT seq, payload, client_ip, received_at_epoch, maintenance_epoch, relay_id
                        FROM pending_ingest
                        WHERE maintenance_epoch = ? AND EXISTS (
                            SELECT 1 FROM log_entries WHERE log_entries.seq = pending_ingest.seq
                        ) ORDER BY rowid
                        """,
                        (epoch - 1,),
                    )
                self._write_restore_manifest(manifest, {
                    "epoch": epoch, "state": "commit", "previous_exists": previous_exists,
                    "rollback_epoch": 0, "replace_log": target_text is not None,
                })
                self._fsync_log_parent()
            except BaseException:
                self._cleanup_history_restore(index, paths)
                raise
        return count

    def publish_history_restore(self, epoch: int) -> int:
        """Publish staged relay bytes while keeping the journal available for restart retries."""
        paths = self._history_restore_paths()
        with self._lock, closing(self._open_index()) as index:
            data = self._read_restore_manifest(paths[0])
            if data is None or data["epoch"] != epoch or data["state"] != "commit":
                raise RuntimeError("history_restore_stage_mismatch")
            if not data.get("replace_log", True):
                return 0
            return self._replace_log_from_stage(index, paths[1], discard_pending=True)

    def mark_history_restore_rollback(self, epoch: int, rollback_epoch: int) -> None:
        paths = self._history_restore_paths()
        with self._lock:
            data = self._read_restore_manifest(paths[0])
            if data is None or data["epoch"] != epoch:
                raise RuntimeError("history_restore_stage_mismatch")
            data.update(state="rollback", rollback_epoch=rollback_epoch)
            self._write_restore_manifest(paths[0], data)
            self._fsync_log_parent()

    def finish_history_restore(self, epoch: int) -> None:
        paths = self._history_restore_paths()
        with self._lock, closing(self._open_index()) as index:
            data = self._read_restore_manifest(paths[0])
            if data is None or data["epoch"] != epoch:
                raise RuntimeError("history_restore_stage_mismatch")
            data["state"] = "done"
            self._write_restore_manifest(paths[0], data)
            self._fsync_log_parent()
            try:
                self._cleanup_history_restore(index, paths)
            except (OSError, sqlite3.Error):
                # A completed generation is durable; startup can safely remove leftover staged state.
                pass

    def restore_history_restore(self, committed_epoch: int) -> None:
        """Resolve an interrupted staged restore against SQLite's committed history generation."""
        paths = self._history_restore_paths()
        with self._lock, closing(self._open_index()) as index:
            data = self._read_restore_manifest(paths[0])
            if data is not None and data["state"] != "done":
                epoch = data["epoch"]
                replace_log = data.get("replace_log", True)
                if data["state"] == "rollback" and committed_epoch == data.get("rollback_epoch", epoch + 1):
                    legacy = "replace_log" not in data
                    if replace_log:
                        if data["previous_exists"]:
                            self._replace_log_from_stage(index, paths[2], discard_pending=not legacy)
                        else:
                            self._replace_log(index, "", discard_pending=not legacy)
                    else:
                        self._refresh_index(index)
                    with index:
                        if legacy:
                            # Older journals have only the pending entries that survived publication.
                            index.execute(
                                "UPDATE pending_ingest SET maintenance_epoch = ? WHERE maintenance_epoch = ?",
                                (committed_epoch, epoch - 1),
                            )
                        else:
                            index.execute(
                                """
                                INSERT OR REPLACE INTO pending_ingest
                                SELECT seq, payload, client_ip, received_at_epoch, ?, relay_id
                                FROM restore_pending_ingest
                                WHERE maintenance_epoch = ? AND EXISTS (
                                    SELECT 1 FROM log_entries WHERE log_entries.seq = restore_pending_ingest.seq
                                ) ORDER BY rowid
                                """,
                                (committed_epoch, epoch - 1),
                            )
                elif committed_epoch == epoch and replace_log:
                    self._replace_log_from_stage(index, paths[1], discard_pending=True)
                data["state"] = "done"
                self._write_restore_manifest(paths[0], data)
                self._fsync_log_parent()
            self._cleanup_history_restore(index, paths)

    def _history_clear_path(self, epoch: int) -> Path:
        if type(epoch) is not int or epoch < 1:
            raise ValueError("invalid_history_clear_epoch")
        return self.log_path.with_name(f".history-clear-{epoch}-{self.log_path.name}")

    def stage_history_clear(self, epoch: int) -> int:
        """Isolate the old log and publish an empty one before the SQLite clear commits."""
        stage = self._history_clear_path(epoch)
        with self._lock, closing(self._open_index()) as index:
            self._refresh_index(index)
            if stage.exists() or stage.is_symlink():
                raise FileExistsError("history_clear_stage_exists")
            try:
                stat_result = self.log_path.lstat()
            except FileNotFoundError:
                return 0
            if not stat.S_ISREG(stat_result.st_mode) or stat_result.st_nlink != 1:
                raise OSError("invalid_relay_history_log")

            cleared = int(index.execute("SELECT COUNT(*) FROM log_entries").fetchone()[0])
            with index:
                index.execute("UPDATE log_checkpoint SET discard_on_replace=1")
            self.log_path.replace(stage)
            fd = -1
            try:
                fd = os.open(self.log_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                os.fchmod(fd, 0o600)
                os.fsync(fd)
                os.close(fd)
                fd = -1
                self._fsync_log_parent()
            except BaseException:
                if fd >= 0:
                    os.close(fd)
                self.log_path.unlink(missing_ok=True)
                stage.replace(self.log_path)
                with index:
                    index.execute("UPDATE log_checkpoint SET discard_on_replace=0")
                self._refresh_index(index)
                raise
            return cleared

    def has_staged_history_clear(self, epoch: int) -> bool:
        stage = self._history_clear_path(epoch)
        return stage.is_file() and not stage.is_symlink()

    def restore_history_clear(self, epoch: int) -> None:
        """Restore a staged relay log when another store fails before its database commit."""
        stage = self._history_clear_path(epoch)
        with self._lock, closing(self._open_index()) as index:
            if not stage.exists() and not stage.is_symlink():
                return
            if stage.is_symlink() or not stat.S_ISREG(stage.lstat().st_mode):
                raise OSError("invalid_relay_history_stage")
            try:
                live = self.log_path.lstat()
            except FileNotFoundError:
                pass
            else:
                if not stat.S_ISREG(live.st_mode) or live.st_size:
                    raise FileExistsError("history_clear_relay_target_exists")
            stage.replace(self.log_path)
            with index:
                index.execute("UPDATE log_checkpoint SET discard_on_replace=0")
            self._refresh_index(index)
            self._fsync_log_parent()

    def commit_history_clear(self, epoch: int) -> None:
        """Refresh index and recent events only after SQLite history has committed."""
        if not self.has_staged_history_clear(epoch):
            return
        with self._lock, closing(self._open_index()) as index:
            self._refresh_index(index)

    def cleanup_staged_history_clear(self, epoch: int) -> int:
        """Delete only the log isolated by this committed history-clear generation."""
        stage = self._history_clear_path(epoch)
        with self._lock:
            if not stage.exists() and not stage.is_symlink():
                return 0
            if stage.is_symlink() or not stat.S_ISREG(stage.lstat().st_mode):
                raise OSError("invalid_relay_history_stage")
            stage.unlink()
            self._fsync_log_parent()
            return 1

    def clear_all(self) -> int:
        """Atomically empty the JSONL relay log and pending imports while keeping seq monotonic."""
        with self._lock, closing(self._open_index()) as index:
            self._refresh_index(index)
            cleared = index.execute("SELECT COUNT(*) FROM log_entries").fetchone()[0]
            if self.log_path.exists():
                self._replace_log(index, "", discard_pending=True)
            return cleared

    def restore_bytes(self, raw_bytes: bytes) -> int:
        """Replace the relay log with archived history without queueing it for import."""
        text, count = self._normalized_restore_text(raw_bytes)
        with self._lock, closing(self._open_index()) as index:
            self._refresh_index(index)
            self._replace_log(index, text, discard_pending=True)
            return count
