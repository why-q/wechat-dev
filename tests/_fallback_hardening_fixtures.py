from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from support_backend.presets import PresetCatalog

class _FallbackHardeningTestsSupport(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "support.db"
        self.catalog = PresetCatalog(())

    def tearDown(self) -> None:
        self._tmp.cleanup()
