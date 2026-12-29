from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest
from support_backend.db import SupportStore
from support_backend.schema import StaffCaseSnapshot

_UTC8 = timezone(timedelta(hours=8))

class FakeClock:
    def __init__(self, start: float = 1_800_000_000.0) -> None:
        self.now = float(start)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += float(seconds)
        return self.now

class _Step5StoreTestsSupport(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "support.db"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    @staticmethod
    def _epoch_utc8(year: int, month: int, day: int, hour: int, minute: int = 0) -> float:
        return datetime(year, month, day, hour, minute, tzinfo=_UTC8).timestamp()

    def _send_staff_case_reply(
        self, store: SupportStore, case: StaffCaseSnapshot, content: str, *, operator_username: str
    ) -> None:
        reply_id = store.record_outbound_reply(
            account_id=case.account_id,
            reader_id=case.reader_id,
            trigger_kind="staff_case_reply",
            trigger_ref_id=case.case_id,
            content=content,
            delivery_mode="direct_https",
            status="sending",
            operator_username=operator_username,
            outbox_case_id=case.case_id,
        )
        self.assertTrue(store.finish_outbound_reply(reply_id, status="sent"))
