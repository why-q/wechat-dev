from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import threading
import time
import uuid
from collections import deque
from contextlib import closing
from datetime import timezone
from pathlib import Path
from typing import Any

from support_backend import IngestResult, SupportPipeline


class RelayEventStoreCore:
    """Indexed callback log and pending-ingest store."""

    def __init__(
        self, log_path: Path, *, max_recent: int, recover_epoch: int | None = None,
        restore_epoch: int | None = None,
    ) -> None:
        self.log_path = log_path
        self._index_path = log_path.with_name(f".{log_path.name}.sqlite3")
        self._max_recent = max_recent
        self._lock = threading.RLock()
        self._next_seq = 0
        self._recent: deque[dict[str, Any]] = deque(maxlen=max_recent)
        self._ensure_secure_parent()
        fd = os.open(self._index_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            os.fchmod(fd, 0o600)
        finally:
            os.close(fd)
        with closing(self._open_index()) as index:
            index.executescript("""
                CREATE TABLE IF NOT EXISTS log_checkpoint (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    device INTEGER NOT NULL,
                    inode INTEGER NOT NULL,
                    size INTEGER NOT NULL,
                    high_seq TEXT NOT NULL,
                    discard_on_replace INTEGER NOT NULL
                );
                INSERT OR IGNORE INTO log_checkpoint VALUES (1, 0, 0, 0, '0', 1);
                CREATE TABLE IF NOT EXISTS log_entries (
                    offset INTEGER PRIMARY KEY,
                    seq TEXT,
                    msg_id BLOB
                );
                CREATE INDEX IF NOT EXISTS log_entries_msg_id ON log_entries(msg_id);
                CREATE INDEX IF NOT EXISTS log_entries_seq ON log_entries(seq);
                CREATE TABLE IF NOT EXISTS pending_ingest (
                    seq TEXT PRIMARY KEY,
                    payload TEXT NOT NULL,
                    client_ip TEXT NOT NULL,
                    received_at_epoch REAL NOT NULL,
                    maintenance_epoch INTEGER NOT NULL,
                    relay_id TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS restore_pending_ingest (
                    seq TEXT PRIMARY KEY,
                    payload TEXT NOT NULL,
                    client_ip TEXT NOT NULL,
                    received_at_epoch REAL NOT NULL,
                    maintenance_epoch INTEGER NOT NULL,
                    relay_id TEXT NOT NULL
                );
            """)
            # Refreshing against the temporary empty log would discard unimported callbacks.
            if recover_epoch is not None:
                self.restore_history_clear(recover_epoch)
            if restore_epoch is not None:
                self.restore_history_restore(restore_epoch)
            if not self._refresh_index(index):
                self._load_recent(index)

    def _open_index(self) -> sqlite3.Connection:
        index = sqlite3.connect(self._index_path)
        try:
            index.row_factory = sqlite3.Row
            index.execute("PRAGMA secure_delete = ON")
            return index
        except BaseException:
            index.close()
            raise

    @staticmethod
    def _parse_line(line: bytes) -> dict[str, Any] | None:
        try:
            item = json.loads(line.decode("utf-8").strip())
        except ValueError:
            return None
        return item if isinstance(item, dict) else None

    def _load_recent(self, index: sqlite3.Connection) -> None:
        offsets = index.execute(
            "SELECT offset FROM log_entries ORDER BY offset DESC LIMIT ?", (self._max_recent,)
        ).fetchall()
        self._recent.clear()
        if offsets:
            with self.log_path.open("rb") as handle:
                for (offset,) in reversed(offsets):
                    handle.seek(offset)
                    item = self._parse_line(handle.readline())
                    if item is not None:
                        self._recent.append(item)

    @staticmethod
    def _write_checkpoint(
        index: sqlite3.Connection, device: int, inode: int, size: int, high_seq: int
    ) -> None:
        index.execute(
            "UPDATE log_checkpoint SET device=?, inode=?, size=?, high_seq=?, discard_on_replace=1",
            (device, inode, size, str(high_seq)),
        )

    def _refresh_index(self, index: sqlite3.Connection) -> bool:
        old_dev, old_inode, old_size, stored_seq, discard = index.execute(
            "SELECT device, inode, size, high_seq, discard_on_replace FROM log_checkpoint"
        ).fetchone()
        high_seq = int(stored_seq)
        self._next_seq = max(self._next_seq, high_seq)
        try:
            stat = self.log_path.stat()
        except FileNotFoundError:
            device = inode = size = 0
        else:
            device, inode, size = stat.st_dev, stat.st_ino, stat.st_size
        if (device, inode, size) == (old_dev, old_inode, old_size):
            if not discard:
                # An interrupted compaction never replaced this file.
                with index:
                    self._write_checkpoint(index, device, inode, size, high_seq)
            return False

        replaced = (device, inode) != (old_dev, old_inode)
        truncated = not replaced and size < old_size
        start = 0 if replaced or truncated else old_size
        with index:
            if replaced or truncated:
                index.execute("DELETE FROM log_entries")
            if truncated or (replaced and discard):
                index.execute("DELETE FROM pending_ingest")
            if inode:
                with self.log_path.open("rb") as handle:
                    handle.seek(start)
                    while (offset := handle.tell()) < size:
                        line = handle.readline()
                        item = self._parse_line(line)
                        if item is None:
                            if not line.endswith(b"\n"):
                                # Drop a torn append so later callbacks and backups stay readable.
                                os.truncate(self.log_path, offset)
                                size = offset
                            continue
                        seq = item.get("seq")
                        msg_id = item.get("msg_id")
                        if type(seq) is int:
                            high_seq = max(high_seq, seq)
                            seq_text = str(seq)
                        else:
                            seq_text = None
                        msg_key = (
                            msg_id.encode("utf-8", "surrogatepass")
                            if seq_text is not None and isinstance(msg_id, str) and msg_id else None
                        )
                        index.execute("INSERT INTO log_entries VALUES (?, ?, ?)", (offset, seq_text, msg_key))
            self._write_checkpoint(index, device, inode, size, high_seq)
            index.execute(
                """
                DELETE FROM pending_ingest WHERE NOT EXISTS (
                    SELECT 1 FROM log_entries WHERE log_entries.seq = pending_ingest.seq
                )
                """
            )
        self._next_seq = max(self._next_seq, high_seq)
        self._load_recent(index)
        return True

    def _ensure_secure_parent(self) -> None:
        parent = self.log_path.parent
        if not parent.exists():
            parent.mkdir(parents=True, exist_ok=True)
            os.chmod(parent, 0o700)

    def _fsync_log_parent(self) -> None:
        fd = os.open(self.log_path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    def record_event(self, payload: dict[str, Any], *, client_ip: str) -> tuple[bool, int]:
        """Persist a forwarded callback once per non-empty MsgId and return (duplicate, seq)."""
        with self._lock, closing(self._open_index()) as index:
            return self._record_event(index, payload, client_ip, None)

    def _record_event(
        self, index: sqlite3.Connection, payload: dict[str, Any], client_ip: str, maintenance_epoch: int | None
    ) -> tuple[bool, int]:
        self._refresh_index(index)
        raw_msg_id = payload.get("msg_id")
        if isinstance(raw_msg_id, str):
            msg_id = raw_msg_id
        elif type(raw_msg_id) is int:
            msg_id = str(raw_msg_id)
        else:
            msg_id = ""
        msg_key = msg_id.encode("utf-8", "surrogatepass") if msg_id else None
        if msg_key:
            duplicate = index.execute(
                "SELECT seq FROM log_entries WHERE msg_id=? ORDER BY offset LIMIT 1", (msg_key,)
            ).fetchone()
            if duplicate is not None:
                return True, int(duplicate[0])

        seq = self._next_seq + 1
        seq_text = str(seq)
        received = self._datetime_module().now(timezone.utc)
        record = {
            "seq": seq,
            "relay_received_at_utc": received.isoformat(timespec="seconds"),
            "client_ip": client_ip,
            "schema_version": payload.get("schema_version"),
            "transport": payload.get("transport") if isinstance(payload.get("transport"), str) else "",
            "received_at_utc": (
                payload.get("received_at_utc") if isinstance(payload.get("received_at_utc"), str) else ""
            ),
            "content_type": (
                payload.get("content_type") if isinstance(payload.get("content_type"), str) else ""
            ),
            "msg_type": payload.get("msg_type") if isinstance(payload.get("msg_type"), str) else "",
            "msg_id": msg_id or None,
            "from_user": payload.get("from_user") if isinstance(payload.get("from_user"), str) else "",
            "to_user": payload.get("to_user") if isinstance(payload.get("to_user"), str) else "",
            "create_time": payload.get("create_time") if isinstance(payload.get("create_time"), str) else "",
            "content": payload.get("content") if isinstance(payload.get("content"), str) else "",
            "event": payload.get("event") if isinstance(payload.get("event"), str) else "",
            "wx_headers": payload.get("wx_headers") if isinstance(payload.get("wx_headers"), dict) else {},
            "raw_body": payload.get("raw_body") if isinstance(payload.get("raw_body"), str) else "",
        }
        line = (json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        fd = os.open(self.log_path, os.O_RDWR | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.fchmod(fd, 0o600)
            stat = os.fstat(fd)
            size = stat.st_size
            if maintenance_epoch is not None:
                # Persist the source identity and full callback before appending to the log.
                with index:
                    if not size:
                        self._write_checkpoint(index, stat.st_dev, stat.st_ino, size, self._next_seq)
                    index.execute(
                        "INSERT OR REPLACE INTO pending_ingest VALUES (?, ?, ?, ?, ?, ?)",
                        (
                            seq_text, json.dumps(payload, separators=(",", ":")), client_ip,
                            received.timestamp(), maintenance_epoch, uuid.uuid4().hex,
                        ),
                    )
            prefix = b"\n" if size and os.pread(fd, 1, size - 1) != b"\n" else b""
            try:
                if os.write(fd, prefix + line) != len(prefix) + len(line):
                    raise OSError("incomplete relay log write")
                os.fsync(fd)
                if not size:
                    self._fsync_log_parent()
            except OSError:
                os.ftruncate(fd, size)
                raise
        finally:
            os.close(fd)

        with index:
            offset = size + len(prefix)
            index.execute("INSERT INTO log_entries VALUES (?, ?, ?)", (offset, seq_text, msg_key))
            self._write_checkpoint(index, stat.st_dev, stat.st_ino, offset + len(line), seq)
            if maintenance_epoch is None:
                index.execute("DELETE FROM pending_ingest WHERE seq=?", (seq_text,))
        self._next_seq = seq
        self._recent.append(record)
        return False, seq

    def record_and_ingest(
        self, pipeline: SupportPipeline, payload: dict[str, Any], *, client_ip: str
    ) -> tuple[bool, int, IngestResult | None, dict[str, Any]]:
        with self._lock, closing(self._open_index()) as index:
            duplicate, seq = self._record_event(index, payload, client_ip, pipeline.store.maintenance_epoch)
            pending = index.execute("SELECT * FROM pending_ingest WHERE seq=?", (str(seq),)).fetchone()
            if pending is None:
                return duplicate, seq, None, payload
            original = json.loads(pending["payload"]) if duplicate else payload
            result = self._ingest_pending(index, pipeline, pending, original)
            return duplicate, seq, result, original

    @staticmethod
    def _ingest_pending(
        index: sqlite3.Connection, pipeline: SupportPipeline, pending: sqlite3.Row, payload: dict[str, Any]
    ) -> IngestResult | None:
        store = pipeline.store
        # Check the generation under the same lock as the business write.
        with store._lock:
            result = None
            if pending["maintenance_epoch"] == store.maintenance_epoch:
                result = pipeline.ingest_sync(
                    payload, client_ip=pending["client_ip"], received_at_epoch=pending["received_at_epoch"],
                    relay_id=pending["relay_id"],
                )
        with index:
            index.execute("DELETE FROM pending_ingest WHERE seq=?", (pending["seq"],))
        return result

    def recover_pending(self, pipeline: SupportPipeline) -> None:
        """Import only committed JSONL records from the current history generation."""
        with self._lock, closing(self._open_index()) as index:
            with index:
                index.execute(
                    """
                    DELETE FROM pending_ingest
                    WHERE maintenance_epoch != ? OR NOT EXISTS (
                        SELECT 1 FROM log_entries WHERE log_entries.seq = pending_ingest.seq
                    )
                    """,
                    (pipeline.store.maintenance_epoch,),
                )
            while pending := index.execute("SELECT * FROM pending_ingest ORDER BY rowid LIMIT 1").fetchone():
                self._ingest_pending(index, pipeline, pending, json.loads(pending["payload"]))

    def recent_events(self, *, limit: int = 20) -> list[dict[str, Any]]:
        """Return up to `limit` newest stored events."""
        bounded = max(1, min(limit, self._max_recent))
        with self._lock:
            items = list(self._recent)
        items.reverse()
        return items[:bounded]

    def get_event(self, seq: int) -> dict[str, Any] | None:
        """Read the record at its indexed offset under the same lock as clear and restore."""
        with self._lock, closing(self._open_index()) as index:
            self._refresh_index(index)
            row = index.execute(
                "SELECT offset FROM log_entries WHERE seq=? ORDER BY offset LIMIT 1", (str(seq),)
            ).fetchone()
            if row is None:
                return None
            with self.log_path.open("rb") as handle:
                handle.seek(row["offset"])
                return self._parse_line(handle.readline())

    def purge_expired(
        self, retention_seconds: float | None = None, *, now_epoch: float | None = None
    ) -> int:
        """Remove expired JSONL events atomically after their business import has finished."""
        if retention_seconds is None:
            retention_seconds = self._relay_log_retention_seconds()
        if retention_seconds <= 0:
            return 0
        cutoff = (time.time() if now_epoch is None else now_epoch) - retention_seconds
        with self._lock, closing(self._open_index()) as index:
            self._refresh_index(index)
            if not self.log_path.exists():
                return 0
            pending = {seq for (seq,) in index.execute("SELECT seq FROM pending_ingest")}

            def expired(line: bytes) -> bool:
                item = self._parse_line(line)
                return item is not None and self._record_expired(item, cutoff) and str(item.get("seq")) not in pending

            with self.log_path.open("rb") as source:
                for line in source:
                    if expired(line):
                        break
                else:
                    return 0
                offset = source.tell()
                prefix_size = offset - len(line)

                temp = tempfile.NamedTemporaryFile(
                    dir=self.log_path.parent, prefix=f".{self.log_path.name}.", suffix=".tmp", delete=False,
                )
                replacement = Path(temp.name)
                purged = 1
                try:
                    with temp:
                        # Copy the prefix only once we know the log needs a replacement.
                        source.seek(0)
                        while prefix_size:
                            chunk = source.read(min(prefix_size, 64 * 1024))
                            if not chunk:
                                raise OSError("relay log changed during compaction")
                            temp.write(chunk)
                            prefix_size -= len(chunk)
                        source.seek(offset)
                        for line in source:
                            if expired(line):
                                purged += 1
                            else:
                                temp.write(line)
                        temp.flush()
                        os.fsync(temp.fileno())
                    self._publish_log(index, lambda: replacement.replace(self.log_path), discard_pending=False)
                finally:
                    replacement.unlink(missing_ok=True)
            return purged
