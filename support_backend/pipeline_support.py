from __future__ import annotations

import asyncio
from collections import deque
from concurrent.futures import Future
import contextlib
from functools import wraps
import logging
import sqlite3
import threading
from typing import (
    Any,
    Awaitable,
    Callable,
    TypeVar,
)
from .db import FlushOutcome
from .filters import (
    EMERGENCY_CONTACT_REPLY,
    FEEDBACK_RECEIVED_REPLY,
    GRAY_ENROLL_ADDED_REPLY,
    GRAY_ENROLL_REMOVED_REPLY,
    GREETING_REPLY,
)
from .shared import safe_token
from typing import TYPE_CHECKING
if TYPE_CHECKING:
    from .pipeline import SupportPipeline

SendTextFn = Callable[[str, str], dict[str, Any]]

FetchMediaFn = Callable[[str, str], bytes]

SendImageFn = Callable[[str, bytes, str, str], dict[str, Any]]

BatchFlushedHook = Callable[[FlushOutcome], Awaitable[Any] | Any]

CommitHandlerHook = Callable[[FlushOutcome, Any], Awaitable[None] | None]

OnPurgeHook = Callable[[], Awaitable[Any] | Any]

_T = TypeVar("_T")

_RecoveryWork = deque[tuple[tuple[str, str], tuple[list[sqlite3.Row], list[FlushOutcome]]]]

_LOGGER = logging.getLogger("uvicorn.error")

DEFAULT_MAX_CONCURRENT_TRIAGE = 4

_INBOUND_REPLY_TEMPLATES = {
    "emergency": EMERGENCY_CONTACT_REPLY,
    "feedback": FEEDBACK_RECEIVED_REPLY,
    "greeting": GREETING_REPLY,
    "gray_enroll_added": GRAY_ENROLL_ADDED_REPLY,
    "gray_enroll_removed": GRAY_ENROLL_REMOVED_REPLY,
}

class _ReaderReplyLockPool:
    """Event-loop-scoped per-reader async locks with refcount cleanup."""

    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._entries: dict[tuple[int, str, str], tuple[asyncio.Lock, int]] = {}
        self._owners: dict[tuple[int, str, str], asyncio.Task[Any] | None] = {}
        self._deferred: dict[tuple[int, str, str], Future[None]] = {}

    def defer_release(self, account_id: str, reader_id: str, completion: Future[None]) -> None:
        key = (id(asyncio.get_running_loop()), account_id, reader_id)
        with self._guard:
            if self._owners.get(key) is asyncio.current_task():
                self._deferred[key] = completion

    def _release_entry(self, key: tuple[int, str, str], lock: asyncio.Lock) -> None:
        with self._guard:
            current = self._entries.get(key)
            if current is not None and current[0] is lock:
                if current[1] <= 1:
                    self._entries.pop(key, None)
                else:
                    self._entries[key] = (lock, current[1] - 1)
            lock.release()

    @contextlib.asynccontextmanager
    async def acquire(self, account_id: str, reader_id: str):
        key = (id(asyncio.get_running_loop()), account_id, reader_id)
        task = asyncio.current_task()
        with self._guard:
            reentrant = self._owners.get(key) is task and key in self._owners
        if reentrant:
            yield
            return
        with self._guard:
            entry = self._entries.get(key)
            if entry is None:
                lock = asyncio.Lock()
                self._entries[key] = (lock, 1)
            else:
                lock, count = entry
                self._entries[key] = (lock, count + 1)
        acquired = False
        try:
            await lock.acquire()
            acquired = True
            with self._guard:
                self._owners[key] = task
            try:
                yield
            finally:
                with self._guard:
                    self._owners.pop(key, None)
                    deferred = self._deferred.pop(key, None)
                if deferred is not None:
                    deferred.add_done_callback(lambda _result: self._release_entry(key, lock))
                else:
                    self._release_entry(key, lock)
        finally:
            if not acquired:
                with self._guard:
                    current = self._entries.get(key)
                    if current is not None and current[0] is lock:
                        if current[1] <= 1:
                            self._entries.pop(key, None)
                        else:
                            self._entries[key] = (lock, current[1] - 1)

def _safe_token(value: str) -> str:
    return safe_token(value, allow_colon=True)

def _guard_staff_send(deliver):
    @wraps(deliver)
    async def guarded(
        self: SupportPipeline, *, account_id: str, reader_id: str,
        expected_maintenance_epoch: int | None = None, **kwargs: Any,
    ) -> dict[str, Any]:
        async with self.staff_reply_context(account_id, reader_id, expected_maintenance_epoch) as epoch:
            if epoch is None:
                return {
                    "ok": False, "status": "failed", "reply_id": None, "attachment_id": None,
                    "errcode": None, "errmsg": "stale_reply_context",
                }
            return await deliver(
                self, account_id=account_id, reader_id=reader_id,
                expected_maintenance_epoch=epoch, **kwargs,
            )

    return guarded
