import contextlib
import io
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from rag_poc.cli import main

from _rag_cli_fixtures import (
    _offline_index_models,
)

class IndexRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.corpus = self.root / "corpus"
        self.corpus.mkdir()
        self.index = self.root / "index"
        self.enterContext(_offline_index_models())

    def _command(self, command, *args, target=None):
        output, errors = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            status = main([
                command, *args, "--corpus", str(self.corpus),
                "--index-dir", str(target if target is not None else self.index),
            ])
        return status, output.getvalue(), errors.getvalue()

    def _build(self, text, target=None):
        (self.corpus / "hours.txt").write_text(f"{text} [1].", encoding="utf-8")
        status, _, errors = self._command("index", target=target)
        self.assertEqual(status, 0, errors)

    def _answer(self):
        status, output, errors = self._command("query", "When is the library open?")
        self.assertEqual(status, 0, errors)
        return output

    def _crash_after_moving_index(self):
        self._build("The library opens on Fridays")
        self.index.chmod(0o750)
        (self.corpus / "hours.txt").write_text(
            "The library opens on Sundays [1].", encoding="utf-8"
        )
        test_file = Path(__file__).resolve()
        fixture_file = test_file.with_name("_rag_cli_fixtures.py")
        child = subprocess.run(
            [sys.executable, "-c", """
import os
import runpy
import sys
from pathlib import Path
from unittest.mock import patch
from rag_poc.cli import main

fixtures = runpy.run_path(sys.argv[1])
corpus, index_dir = sys.argv[2:]
replace = os.replace

def replace_and_exit(source, destination):
    replace(source, destination)
    if Path(source) == Path(index_dir):
        os._exit(73)

with fixtures["_offline_index_models"](), patch("rag_poc.cli.os.replace", replace_and_exit):
    raise SystemExit(main(["index", "--corpus", corpus, "--index-dir", index_dir]))
""", str(fixture_file), str(self.corpus), str(self.index)],
            cwd=test_file.parents[1], capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(child.returncode, 73, child.stderr)
        self.assertFalse(self.index.exists())
        backups = list(self.root.glob(".index-old-*"))
        self.assertEqual(len(backups), 1)
        self.assertTrue((backups[0] / "docstore.json").is_file())

    def test_query_recovers_index_after_process_exit(self):
        self._crash_after_moving_index()
        self.assertIn("The library opens on Fridays", self._answer())
        self.assertEqual(stat.S_IMODE(self.index.stat().st_mode), 0o750)

    def test_rebuild_recovers_index_after_process_exit(self):
        self._crash_after_moving_index()
        (self.corpus / "hours.txt").unlink()
        status, _, errors = self._command("index")
        self.assertEqual(status, 1)
        self.assertIn("语料目录为空", errors)
        self.assertTrue(self.index.is_dir())
        self.assertIn("The library opens on Fridays", self._answer())

        self._build("The library opens on Sundays")
        self.assertIn("The library opens on Sundays", self._answer())
        self.assertEqual(stat.S_IMODE(self.index.stat().st_mode), 0o750)

    def test_recovery_uses_latest_valid_index_backup(self):
        self._build("Older backup", self.root / ".index-old-a")
        self._build("Latest valid backup", self.root / ".index-old-b")
        corrupt = self.root / ".index-old-c"
        self._build("Broken backup", corrupt)
        (corrupt / "docstore.json").write_text("{}", encoding="utf-8")
        staged = self.root / ".index-stage-d"
        self._build("Unpublished stage", staged)
        (self.root / ".index-old-e").symlink_to(staged, target_is_directory=True)

        self.assertIn("Latest valid backup", self._answer())
        self._build("Newer candidate", self.root / ".index-old-f")
        self.assertIn("Latest valid backup", self._answer())

if __name__ == "__main__":
    unittest.main()
