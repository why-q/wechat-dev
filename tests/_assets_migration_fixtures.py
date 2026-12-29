from __future__ import annotations

import fcntl
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from support_backend import assets_migration
from support_backend.assets_migration import migrate_runtime_assets, read_seed_state

def _migrate_with_seed_state_barrier(options, ready, resume, result) -> None:
    read_seed_state = assets_migration.read_seed_state
    flock = fcntl.flock

    def pause_once() -> None:
        if ready.is_set():
            return
        ready.set()
        if not resume.wait(10):
            raise TimeoutError("first migration did not resume")

    def read_state(runtime_root):
        state = read_seed_state(runtime_root)
        pause_once()
        return state

    def acquire_lock(fd, operation):
        pause_once()
        return flock(fd, operation)

    # Pause before taking the lock or after reading the old state if there is no lock.
    with (
        result,
        patch.object(assets_migration, "read_seed_state", read_state),
        patch.object(fcntl, "flock", acquire_lock),
    ):
        result.send(migrate_runtime_assets(**options)["categories"]["corpus"])

class _AssetsMigrationTestsSupport(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmpdir.name)
        self.static_corpus = self.root / "static_corpus"
        self.seed_assets = self.root / "seed_assets"
        self.runtime_root = self.root / "runtime"
        self.static_corpus.mkdir(parents=True)

        # Static corpus: 0.*, 9.*, and 1.* files
        (self.static_corpus / "0. 常见问题.md").write_text(
            "---\ntitle: \"常见问题\"\nsource: \"https://www.lib.stu.edu.cn/faq\"\n---\n\n本科生最多可借 20 册。\n",
            encoding="utf-8",
        )
        (self.static_corpus / "0. 咨询台.md").write_text(
            "---\ntitle: \"咨询台\"\nsource: \"https://www.lib.stu.edu.cn/ref\"\n---\n\n咨询台电话 0754-86503247。\n",
            encoding="utf-8",
        )
        (self.static_corpus / "9. 本馆简介.md").write_text(
            "---\ntitle: \"本馆简介\"\n---\n\n汕头大学图书馆始建于 1983 年。\n",
            encoding="utf-8",
        )
        (self.static_corpus / "1. 图书续借.md").write_text(
            "---\n"
            "id: \"preset_book_renewal\"\n"
            "title: \"图书续借\"\n"
            "aliases:\n"
            "  - \"续借\"\n"
            "  - \"图书续借\"\n"
            "applicability: \"静态续借规则\"\n"
            "---\n"
            "静态版续借说明：续期 15 天。\n",
            encoding="utf-8",
        )
        (self.static_corpus / "1. 图书预约.md").write_text(
            "---\n"
            "id: \"preset_book_reservation\"\n"
            "title: \"图书预约\"\n"
            "aliases:\n"
            "  - \"预约\"\n"
            "applicability: \"常规预约\"\n"
            "---\n"
            "静态版预约说明。\n",
            encoding="utf-8",
        )
        (self.static_corpus / "1. 开馆时间.md").write_text(
            "---\n"
            "id: \"preset_opening_hours\"\n"
            "title: \"开馆时间\"\n"
            "aliases:\n"
            "  - \"几点开门\"\n"
            "applicability: \"常规开馆\"\n"
            "---\n"
            "静态版开馆时间 8:00-22:30。\n",
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def _create_seed_templates_and_filters(self) -> None:
        t_dir = self.seed_assets / "templates"
        f_dir = self.seed_assets / "filters"
        t_dir.mkdir(parents=True, exist_ok=True)
        f_dir.mkdir(parents=True, exist_ok=True)

        (t_dir / "greeting.md").write_text(
            "---\n"
            "# preserve comment\n"
            "id: \"greeting\"\n"
            "title: \"问候回复\"\n"
            "system_required: true\n"
            "---\n"
            "\n"
            "默认问候文案。\n",
            encoding="utf-8",
        )
        (t_dir / "fallback.md").write_text(
            "---\n"
            "id: \"fallback\"\n"
            "title: \"转人工兜底\"\n"
            "system_required: true\n"
            "---\n"
            "默认兜底文案。\n",
            encoding="utf-8",
        )
        (f_dir / "01-greetings.md").write_text(
            "---\n"
            "id: \"greetings\"\n"
            "enabled: true\n"
            "---\n"
            "- 你好\n- 您好\n",
            encoding="utf-8",
        )
        (f_dir / "02-emergency.md").write_text(
            "---\n"
            "id: \"emergency\"\n"
            "enabled: true\n"
            "---\n"
            "救命\n",
            encoding="utf-8",
        )
        p_dir = self.seed_assets / "prompts"
        pol_dir = self.seed_assets / "policies"
        e_dir = self.seed_assets / "eval"
        p_dir.mkdir(parents=True, exist_ok=True)
        pol_dir.mkdir(parents=True, exist_ok=True)
        e_dir.mkdir(parents=True, exist_ok=True)
        (p_dir / "clarify_question.md").write_text(
            "---\n"
            "id: \"clarify_question\"\n"
            "title: \"澄清提问\"\n"
            "slot: \"clarify_question\"\n"
            "required: true\n"
            "enabled: true\n"
            "---\n"
            "请简短追问读者细节。\n",
            encoding="utf-8",
        )
        (pol_dir / "site_branding.md").write_text(
            "---\n"
            "id: \"site_branding\"\n"
            "title: \"站点品牌\"\n"
            "slot: \"site_branding\"\n"
            "required: true\n"
            "enabled: true\n"
            "site_name: \"图书馆智能客服\"\n"
            "---\n"
            "站点品牌配置。\n",
            encoding="utf-8",
        )
        (e_dir / "cases.jsonl").write_text(
            json.dumps(
                {
                    "case_id": "seed_eval_001",
                    "split": "dev",
                    "category": "filter_guard",
                    "intent_group": "seed_emergency",
                    "question": "被困图书馆了",
                    "expected_action": "emergency",
                },
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )
