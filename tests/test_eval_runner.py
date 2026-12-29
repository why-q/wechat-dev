"""Unit tests for Step 6 M2: retrieval & e2e evaluation runners, scorecard, and report writer."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from support_backend.eval_runner import load_env_map, write_eval_report

class TestLoadEnvAndReportIO(unittest.TestCase):
    def test_load_env_map_merges_dotenv_and_strips_quotes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env_path = Path(tmp) / "test.env"
            env_path.write_text(
                "\n".join(
                    [
                        "# comment line",
                        "",
                        "PLAIN_KEY=plain_value",
                        'DOUBLE_QUOTED="hello world"',
                        "SINGLE_QUOTED='secret=with=equals'",
                        "export EXPORTED_KEY=\"quoted_export\"",
                        "MALFORMED_LINE_WITHOUT_EQUALS",
                        "   # indented comment",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            with patch.dict("os.environ", {"BASE_ONLY": "from_os", "PLAIN_KEY": "old"}, clear=True):
                loaded = load_env_map(env_path)
            self.assertEqual(loaded["BASE_ONLY"], "from_os")
            self.assertEqual(loaded["PLAIN_KEY"], "plain_value")
            self.assertEqual(loaded["DOUBLE_QUOTED"], "hello world")
            self.assertEqual(loaded["SINGLE_QUOTED"], "secret=with=equals")
            self.assertEqual(loaded["EXPORTED_KEY"], "quoted_export")
            self.assertNotIn("MALFORMED_LINE_WITHOUT_EQUALS", loaded)

    def test_load_env_map_missing_file_raises(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(FileNotFoundError):
                load_env_map(Path(tmp) / "nonexistent.env")

    def test_write_eval_report_creates_parents_and_utf8_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_path = Path(tmp) / "nested" / "reports" / "run.json"
            payload = {"layer": "e2e", "passed": True, "note": "中文报告校验"}
            written = write_eval_report(payload, out_path)
            self.assertEqual(written, out_path)
            self.assertTrue(out_path.is_file())
            raw = out_path.read_text(encoding="utf-8")
            self.assertIn("中文报告校验", raw)
            self.assertEqual(json.loads(raw), payload)

if __name__ == "__main__":
    from test_eval_runner_retrieval_eval import TestRetrievalEval as _TestRetrievalEval
    from test_eval_runner_e2_e_eval import TestE2EEval as _TestE2EEval
    from test_eval_runner_scorecard_markdown import TestScorecardMarkdown as _TestScorecardMarkdown
    unittest.main()
