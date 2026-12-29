from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from typing import Any
from support_backend.db import SupportStore
from support_backend.monitor import ServiceMonitor

if __package__:
    from tests._monitor_fixtures import (
        _ServiceMonitorProbesTestSupport,
        _write_sample_index,
    )
else:
    from _monitor_fixtures import (
        _ServiceMonitorProbesTestSupport,
        _write_sample_index,
    )

class ServiceMonitorProbesTestIndexDocstore(_ServiceMonitorProbesTestSupport):
    async def test_rag_index_docstore_reuses_counts_until_replaced_or_modified(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            index_dir = Path(tmpdir)
            path = index_dir / "docstore.json"
            vector_path = index_dir / "default__vector_store.json"
            vector_path.write_text("{}", encoding="utf-8")

            def write_docstore(target: Path, count: int) -> None:
                payload = {
                    "docstore/data": {str(i): {} for i in range(count)},
                    "docstore/ref_doc_info": {str(i): {} for i in range(count)},
                }
                target.write_text(json.dumps(payload).ljust(128), encoding="utf-8")

            write_docstore(path, 1)
            original = path.stat()
            store = SupportStore(index_dir / "support.db", merge_enabled=True)
            self.addCleanup(store.close)
            monitor = ServiceMonitor(store, env={}, index_dir=index_dir)

            with patch("support_backend.monitor.json", wraps=json) as parser:
                first = await monitor.probe_one("rag_index")
                repeat = await monitor.probe_one("rag_index")
                self.assertEqual((first["status"], repeat["status"]), ("ok", "ok"))
                self.assertEqual(repeat["detail"], first["detail"])
                parser.load.assert_called_once()

                vector_path.write_text("", encoding="utf-8")
                result = await monitor.probe_one("rag_index")
                self.assertEqual(result["error_code"], "vector_store_missing")
                parser.load.assert_called_once()
                vector_path.write_text("{}", encoding="utf-8")

                replacement = index_dir / "replacement.json"
                write_docstore(replacement, 2)
                os.utime(replacement, ns=(original.st_atime_ns, original.st_mtime_ns))
                replacement.replace(path)
                result = await monitor.probe_one("rag_index")
                self.assertEqual(result["status"], "ok")
                self.assertEqual((result["detail"]["doc_count"], result["detail"]["chunk_count"]), (2, 2))

                write_docstore(path, 3)
                os.utime(path, ns=(original.st_atime_ns, original.st_mtime_ns))
                result = await monitor.probe_one("rag_index")
                self.assertEqual(result["status"], "ok")
                self.assertEqual((result["detail"]["doc_count"], result["detail"]["chunk_count"]), (3, 3))
                self.assertEqual(parser.load.call_count, 3)

    async def test_rag_index_docstore_reports_errors_after_caching_counts(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            index_dir = Path(tmpdir)
            _write_sample_index(index_dir)
            path = index_dir / "docstore.json"
            store = SupportStore(index_dir / "support.db", merge_enabled=True)
            self.addCleanup(store.close)
            monitor = ServiceMonitor(store, env={}, index_dir=index_dir)

            async def assert_down(code: str, summary: str, *, exists: bool = True) -> None:
                result = await monitor.probe_one("rag_index")
                self.assertEqual((result["status"], result["error_code"], result["summary"]), ("down", code, summary))
                self.assertEqual(result["detail"]["docstore_exists"], exists)
                self.assertEqual((result["detail"]["doc_count"], result["detail"]["chunk_count"]), (0, 0))

            original_open = Path.open

            def deny_docstore_open(target: Path, *args: Any, **kwargs: Any) -> Any:
                if target == path:
                    raise PermissionError(target)
                return original_open(target, *args, **kwargs)

            parse_error = "docstore.json 解析失败或文件损坏"
            self.assertEqual((await monitor.probe_one("rag_index"))["status"], "ok")
            with patch.object(Path, "open", autospec=True, side_effect=deny_docstore_open):
                await assert_down("docstore_corrupt", parse_error)
            self.assertEqual((await monitor.probe_one("rag_index"))["status"], "ok")

            path.write_text("{", encoding="utf-8")
            await assert_down("docstore_corrupt", parse_error)
            path.write_text('{"docstore/data":[]}', encoding="utf-8")
            await assert_down("docstore_corrupt", "docstore.json 缺少有效的 docstore/data 结构")
            path.unlink()
            await assert_down("docstore_missing", "索引目录缺少 docstore.json", exists=False)

            _write_sample_index(index_dir)
            replacement = index_dir / "replacement.json"
            replacement.write_text('{"docstore/data":{"n1":{}}}', encoding="utf-8")

            def replace_during_read(docstore: Any) -> Any:
                payload = json.load(docstore)
                replacement.replace(path)
                return payload

            with patch("support_backend.monitor.json", wraps=json) as parser:
                parser.load.side_effect = replace_during_read
                await assert_down("docstore_corrupt", parse_error)
            result = await monitor.probe_one("rag_index")
            self.assertEqual(result["status"], "ok")
            self.assertEqual(result["detail"]["chunk_count"], 1)

if __name__ == "__main__":
    unittest.main()
