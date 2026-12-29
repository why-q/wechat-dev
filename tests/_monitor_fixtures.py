from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import unittest

@dataclass
class _FakePresetCatalog:
    presets: list[str]

class _FakeResponder:
    def __init__(self, *, knowledge_responder: object | None, presets: list[str] | None = None) -> None:
        self.knowledge_responder = knowledge_responder
        self.preset_catalog = _FakePresetCatalog(presets=presets or [])

class _FakeTask:
    def __init__(self, *, done: bool) -> None:
        self._done = done

    def done(self) -> bool:
        return self._done

class _FakePipeline:
    def __init__(self, *, running: bool = True, auto_reply_enabled: bool = True) -> None:
        self._scheduler_task = _FakeTask(done=not running)
        self.auto_reply_enabled = auto_reply_enabled

def _write_sample_index(index_dir: Path, *, include_vector_store: bool = True) -> None:
    index_dir.mkdir(parents=True, exist_ok=True)
    docstore = {
        "docstore/data": {
            "n1": {
                "__data__": {
                    "id_": "n1",
                    "text": "桑浦山校区图书馆开放时间 8:00-22:30",
                    "metadata": {"file_name": "0.开馆时间.md", "doc_title": "开馆时间"},
                }
            },
            "n2": {
                "__data__": {
                    "id_": "n2",
                    "text": "东海岸校区图书馆开放时间 8:00-22:30",
                    "metadata": {"file_name": "0.开馆时间.md", "doc_title": "开馆时间"},
                }
            },
            "n3": {
                "__data__": {
                    "id_": "n3",
                    "text": "借阅规则说明",
                    "metadata": {"file_name": "0.借阅规则.md", "doc_title": "借阅规则"},
                }
            },
        }
    }
    (index_dir / "docstore.json").write_text(json.dumps(docstore, ensure_ascii=False), encoding="utf-8")
    if include_vector_store:
        (index_dir / "default__vector_store.json").write_text("{}", encoding="utf-8")

class _ServiceMonitorProbesTestSupport(unittest.IsolatedAsyncioTestCase):
    pass
