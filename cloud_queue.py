from __future__ import annotations

import asyncio
import hashlib
import heapq
import json
import sqlite3
import time
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from cloud_support import _ParsedCallback

_LOCAL_REPLY_RECEIPT_TTL_SECONDS = 24 * 60 * 60

_LOCAL_REPLY_MAX_RECEIPTS = 4096

_LOCAL_REPLY_RETRY_BASE_SECONDS = 1.0

_LOCAL_REPLY_RETRY_MAX_SECONDS = 60.0

@dataclass(frozen=True)
class _LocalReplyQueue:
    database: Path
    wakeup: asyncio.Event

@contextmanager
def _open_local_reply_db(path: Path):
    with closing(sqlite3.connect(path, timeout=0.25)) as db, db:
        db.execute("PRAGMA synchronous = EXTRA")
        db.execute("PRAGMA secure_delete = ON")
        yield db

def _expire_local_reply_receipts(db: sqlite3.Connection) -> None:
    db.execute(
        "DELETE FROM local_replies WHERE send_started_at <= ?",
        (int(time.time()) - _LOCAL_REPLY_RECEIPT_TTL_SECONDS,),
    )

def _initialize_local_reply_db(path: Path) -> None:
    with _open_local_reply_db(path) as db:
        db.execute("PRAGMA journal_mode = DELETE")
        db.execute("""
            CREATE TABLE IF NOT EXISTS local_replies (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                digest BLOB NOT NULL UNIQUE,
                question TEXT,
                recipient TEXT,
                send_started_at INTEGER
            )
        """)
        db.execute("CREATE INDEX IF NOT EXISTS local_replies_by_send ON local_replies(send_started_at)")
        _expire_local_reply_receipts(db)

def _enqueue_local_reply(path: Path, callback: _ParsedCallback, notify: Callable[[], object]) -> bool:
    message_id = (callback.message_id or "").strip()
    if message_id:
        identity = ("id", callback.to_user, message_id)
    else:
        identity = ("text", callback.to_user, callback.from_user, callback.create_time, callback.content)
    digest = hashlib.sha256(json.dumps(identity, ensure_ascii=False).encode("utf-8")).digest()
    with _open_local_reply_db(path) as db:
        _expire_local_reply_receipts(db)
        inserted = db.execute(
            "INSERT INTO local_replies(digest, question, recipient) VALUES (?, ?, ?) "
            "ON CONFLICT(digest) DO NOTHING",
            (digest, callback.content, callback.from_user),
        ).rowcount == 1
    if inserted:
        notify()
    return inserted

def _next_local_reply(path: Path, after_id: int) -> tuple[int, str, str] | None:
    with _open_local_reply_db(path) as db:
        return db.execute(
            "SELECT id, question, recipient FROM local_replies "
            "WHERE send_started_at IS NULL AND id > ? ORDER BY id LIMIT 1",
            (after_id,),
        ).fetchone()

def _local_reply_by_id(path: Path, reply_id: int) -> tuple[int, str, str] | None:
    with _open_local_reply_db(path) as db:
        return db.execute(
            "SELECT id, question, recipient FROM local_replies "
            "WHERE id = ? AND send_started_at IS NULL",
            (reply_id,),
        ).fetchone()

def _claim_local_reply_send(path: Path, reply_id: int) -> bool:
    # Once the POST can reach WeChat, a restart must not replay it.
    with _open_local_reply_db(path) as db:
        claimed = db.execute(
            "UPDATE local_replies SET question = NULL, recipient = NULL, send_started_at = ? "
            "WHERE id = ? AND send_started_at IS NULL",
            (int(time.time()), reply_id),
        ).rowcount == 1
        if claimed:
            _expire_local_reply_receipts(db)
            db.execute(
                "DELETE FROM local_replies WHERE id IN ("
                "SELECT id FROM local_replies WHERE send_started_at IS NOT NULL "
                "ORDER BY send_started_at DESC, id DESC LIMIT -1 OFFSET ?)",
                (_LOCAL_REPLY_MAX_RECEIPTS,),
            )
    return claimed

async def resume_local_replies(
    queue: _LocalReplyQueue, responder, *, store_message, answer_then_send, logger
) -> None:
    last_id = 0
    retry_deadlines: list[tuple[float, int]] = []
    retry_delays: dict[int, float] = {}
    loop = asyncio.get_running_loop()
    while True:
        queue.wakeup.clear()
        try:
            row = await asyncio.to_thread(_next_local_reply, queue.database, last_id)
            if row is None and retry_deadlines and retry_deadlines[0][0] <= loop.time():
                _, retry_id = retry_deadlines[0]
                row = await asyncio.to_thread(_local_reply_by_id, queue.database, retry_id)
                heapq.heappop(retry_deadlines)
                if row is None:
                    retry_delays.pop(retry_id, None)
        except sqlite3.OperationalError as exc:
            logger.warning("WeChat local reply queue read failed: error_type=%s", type(exc).__name__)
            await asyncio.sleep(1)
            continue
        if row is None:
            if retry_deadlines:
                delay = max(0.0, retry_deadlines[0][0] - loop.time())
                try:
                    await asyncio.wait_for(queue.wakeup.wait(), timeout=delay)
                except TimeoutError:
                    pass
            else:
                await queue.wakeup.wait()
            continue
        reply_id, question, recipient = row
        last_id = max(last_id, reply_id)
        record_id = store_message(question, None)
        assert record_id is not None
        logger.info("WeChat reply task scheduled: record_id=%d", record_id)
        claim_succeeded = False

        def claim_send() -> bool:
            nonlocal claim_succeeded
            claim_succeeded = _claim_local_reply_send(queue.database, reply_id)
            return claim_succeeded

        await answer_then_send(
            responder, question, recipient, record_id, before_send=claim_send,
        )
        if claim_succeeded:
            retry_delays.pop(reply_id, None)
            continue
        try:
            pending = await asyncio.to_thread(_local_reply_by_id, queue.database, reply_id)
        except sqlite3.OperationalError as exc:
            logger.warning("WeChat local reply retry check failed: error_type=%s", type(exc).__name__)
            pending = row
        if pending is None:
            retry_delays.pop(reply_id, None)
            continue
        delay = retry_delays.get(reply_id, _LOCAL_REPLY_RETRY_BASE_SECONDS)
        heapq.heappush(retry_deadlines, (loop.time() + delay, reply_id))
        retry_delays[reply_id] = min(delay * 2, _LOCAL_REPLY_RETRY_MAX_SECONDS)
