"""Unit tests for Plan A dynamic preset catalog, hot reload, AI draft generation, and dual-review gate."""

from __future__ import annotations

from pathlib import Path
import stat
import tempfile
import unittest
from support_backend.presets import (
    PresetCatalog,
    export_dynamic_presets,
    render_preset_markdown,
    safe_preset_filename,
    split_frontmatter,
    write_dynamic_preset,
)

class DynamicPresetCatalogTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmpdir.name)
        self.static_dir = self.root / "static_corpus"
        self.dynamic_dir = self.root / "dynamic_presets"
        self.static_dir.mkdir(parents=True, exist_ok=True)

        (self.static_dir / "1. 图书续借.md").write_text(
            render_preset_markdown(
                preset_id="preset_book_renewal",
                title="图书续借",
                aliases=["续借", "图书续借"],
                applicability="仅适用于读者咨询常规图书续借流程与规则，不适用于续借报错排障。",
                body="每本书可续借一次，续期 15 天。",
            ),
            encoding="utf-8",
        )
        (self.static_dir / "1. 开馆时间.md").write_text(
            render_preset_markdown(
                preset_id="preset_opening_hours",
                title="开馆时间",
                aliases=["开馆时间", "闭馆时间"],
                applicability="仅适用于查询常规开闭馆时间，不适用于节假日临时通知之外的人工投诉。",
                body="日常每日 8:00 至 22:00 开放。",
            ),
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def test_from_corpus_dirs_static_plus_dynamic_override_and_collision_guard(self) -> None:
        # Static-only baseline keeps is_dynamic=False.
        base = PresetCatalog.from_corpus_dir(self.static_dir)
        self.assertEqual(len(base.presets), 2)
        self.assertFalse(base.get_by_id("preset_book_renewal").is_dynamic)

        # Write a dynamic override for preset_book_renewal + a brand-new dynamic preset.
        write_dynamic_preset(
            self.dynamic_dir,
            preset_id="preset_book_renewal",
            title="图书续借（新版）",
            aliases=["续借", "图书续借", "续借怎么操作"],
            applicability="仅适用于读者咨询常规图书续借流程、续借次数与续期规则。",
            body="网页或服务号均可办理续借，每本书限续借一次，续期 15 天。",
        )
        write_dynamic_preset(
            self.dynamic_dir,
            preset_id="preset_study_room",
            title="研讨室预约",
            aliases=["研讨室预约", "怎么约研讨室"],
            applicability="仅适用于读者咨询校内研讨室预约入口与基本规则，不适用于现场冲突处理。",
            body="请通过图书馆空间预约系统提前预约研讨室，按时签到使用。",
        )

        merged = PresetCatalog.from_corpus_dirs(self.static_dir, self.dynamic_dir)
        self.assertEqual(len(merged.presets), 3)

        overridden = merged.get_by_id("preset_book_renewal")
        self.assertIsNotNone(overridden)
        self.assertTrue(overridden.is_dynamic)
        self.assertEqual(overridden.title, "图书续借（新版）")
        self.assertIn("服务号", overridden.body)
        self.assertEqual(merged.match_exact("续借怎么操作？").preset_id, "preset_book_renewal")

        untouched = merged.get_by_id("preset_opening_hours")
        self.assertFalse(untouched.is_dynamic)

        added = merged.get_by_id("preset_study_room")
        self.assertTrue(added.is_dynamic)
        self.assertEqual(merged.match_exact("怎么约研讨室").preset_id, "preset_study_room")

        # Cross-preset alias collision across static + dynamic MUST still raise ValueError.
        write_dynamic_preset(
            self.dynamic_dir,
            preset_id="preset_bad_alias",
            title="重复别名测试",
            aliases=["开馆时间？"],
            applicability="仅用于测试别名冲突检测边界。",
            body="测试正文内容不少于八个字。",
        )
        with self.assertRaises(ValueError):
            PresetCatalog.from_corpus_dirs(self.static_dir, self.dynamic_dir)

    def test_duplicate_preset_id_within_same_layer_raises(self) -> None:
        (self.static_dir / "1. 图书续借副本.md").write_text(
            render_preset_markdown(
                preset_id="preset_book_renewal",
                title="图书续借副本",
                aliases=["续借副本"],
                applicability="用于测试同层 ID 冲突拦截。",
                body="重复 ID 正文内容。",
            ),
            encoding="utf-8",
        )
        with self.assertRaises(ValueError):
            PresetCatalog.from_corpus_dirs(self.static_dir, None)

    def test_render_write_rename_cleanup_and_export(self) -> None:
        rendered = render_preset_markdown(
            preset_id="preset_special_chars",
            title='标题含:冒号与"引号"',
            aliases=["  测试别名 ", "", "测试别名", "第二别名"],
            applicability="说明: 含\"引号\"与冒号\n多行兼容测试。",
            body="  正文第一行\n正文第二行  ",
        )
        meta, body = split_frontmatter(rendered)
        self.assertEqual(meta["id"], "preset_special_chars")
        self.assertEqual(meta["title"], '标题含:冒号与"引号"')
        self.assertEqual(meta["aliases"], ["测试别名", "第二别名"])
        self.assertEqual(body, "正文第一行\n正文第二行")

        # Safe filename sanitization & fallback.
        self.assertEqual(safe_preset_filename("../非法/标题\\测试:*?\"<>|\n", "preset_id_1"), "1. 非法 标题 测试.md")
        self.assertEqual(safe_preset_filename("///...:::", "preset_fallback_id"), "1. preset_fallback_id.md")
        long_name = safe_preset_filename("长" * 80, "preset_long")
        self.assertTrue(long_name.startswith("1. "))
        self.assertTrue(long_name.endswith(".md"))
        self.assertLessEqual(len(long_name), len("1. .md") + 60)

        # Write dynamic preset, check permissions, then rename title and verify old file removed.
        first_path = write_dynamic_preset(
            self.dynamic_dir,
            preset_id="preset_wifi",
            title="馆内无线网络",
            aliases=["馆内WiFi", "图书馆WiFi"],
            applicability="仅适用于咨询图书馆无线网络连接方式，不适用于个人设备故障排查。",
            body="请选择校园网 STU-WLAN 并使用校园统一身份认证登录。",
        )
        self.assertTrue(first_path.is_file())
        self.assertEqual(stat.S_IMODE(self.dynamic_dir.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(first_path.stat().st_mode), 0o600)

        renamed_path = write_dynamic_preset(
            self.dynamic_dir,
            preset_id="preset_wifi",
            title="图书馆无线网连接",
            aliases=["馆内WiFi", "连不上馆内无线网怎么连"],
            applicability="仅适用于咨询图书馆无线网络连接方式与账号登录入口。",
            body="连接 STU-WLAN 后打开浏览器输入校园统一身份认证账号密码。",
        )
        self.assertTrue(renamed_path.is_file())
        self.assertFalse(first_path.exists())
        self.assertEqual(len(list(self.dynamic_dir.glob("1.*.md"))), 1)

        # Export into target corpus dir (including cleaning stale filename with same preset_id).
        export_target = self.root / "export_corpus"
        export_target.mkdir(parents=True, exist_ok=True)
        stale_file = export_target / "1. 旧无线网标题.md"
        stale_file.write_text(
            render_preset_markdown(
                preset_id="preset_wifi",
                title="旧无线网标题",
                aliases=["旧别名"],
                applicability="旧版适用条件说明。",
                body="旧版正文内容。",
            ),
            encoding="utf-8",
        )

        exported = export_dynamic_presets(self.dynamic_dir, export_target)
        self.assertEqual(len(exported), 1)
        self.assertEqual(exported[0].name, renamed_path.name)
        self.assertFalse(stale_file.exists())
        self.assertTrue((export_target / renamed_path.name).is_file())

if __name__ == "__main__":
    from test_preset_workflow_guardrails_and_workflow import GuardrailsAndWorkflowTests as _GuardrailsAndWorkflowTests
    from test_preset_workflow_responder_hot_reload import ResponderHotReloadTests as _ResponderHotReloadTests
    unittest.main()
