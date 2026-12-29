from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest
from support_backend.db import SupportStore

_UTC8 = timezone(timedelta(hours=8))

class _FakeClock:
    def __init__(self, start: float = 1_800_000_000.0) -> None:
        self.now = float(start)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += float(seconds)
        return self.now

class _AnnouncementsCoreStoreTestsSupport(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name)
        self.clock = _FakeClock(datetime(2026, 12, 5, 10, 30, tzinfo=_UTC8).timestamp())
        self.store = SupportStore(self.root / "support.sqlite", clock=self.clock)

    def tearDown(self) -> None:
        self.store.close()
        self.tempdir.cleanup()

class _AnnouncementNotificationHelperAndJsTestsSupport(unittest.TestCase):
    pass
