"""Tests for Obsidian Web Clipper Markdown cleaner and CLI."""

from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml

from support_backend.obsidian_cleaner import (
    clean_obsidian_clipper_markdown,
    clean_obsidian_path,
    main as cli_main,
    safe_obsidian_output_filename,
)
from support_backend.policies import SYSTEM_POLICY_MAP, write_policy_file


def _split_fm(md: str) -> tuple[dict, str]:
    assert md.startswith("---\n")
    _, fm_raw, body = md.split("---\n", 2)
    return yaml.safe_load(fm_raw), body.lstrip("\n")


class ObsidianCleanerTests(unittest.TestCase):
    def test_backfills_author_and_published_from_byline_and_strips_prefixed_title(self):
        raw = """---
title: "图书馆开放24小时阅览区"
source: "http://mp.weixin.qq.com/s/sample123"
author:
published:
created: 2026-11-30
description: "期末考试复习期间开放24小时阅览区。"
tags:
  - "clippings"
---
## 通知 | 图书馆开放24小时阅览区

汕头大学图书馆 *Nov 12, 2026, 2:57 PM*

期末考试复习期间，图书馆将开放24小时阅览区。

![Image](https://mmecoa.qpic.cn/test.jpg#imgIndex=0)
"""
        res = clean_obsidian_clipper_markdown(raw)
        self.assertEqual(res.title, "图书馆开放24小时阅览区")
        self.assertEqual(res.author, "汕头大学图书馆")
        self.assertEqual(res.published, "2026-11-12")
        self.assertEqual(res.source, "https://mp.weixin.qq.com/s/sample123")
        self.assertEqual(res.removed_images, 1)
        self.assertFalse(res.empty_content)

        fm, body = _split_fm(res.markdown_text)
        self.assertEqual(fm["author"], "汕头大学图书馆")
        self.assertEqual(fm["published"], "2026-11-12")
        self.assertNotIn("通知 | 图书馆开放24小时阅览区", body)
        self.assertNotIn("Nov 12, 2026", body)
        self.assertNotIn("![Image]", body)
        self.assertTrue(body.startswith("# 图书馆开放24小时阅览区\n\n期末考试复习期间"))

    def test_publication_date_calendar(self):
        cases = (
            ("正文。\n2024年2月29日", "2024-02-29"),
            ("正文。\n2025年2月29日", ""),
            ("正文。\n2026年13月99日", ""),
            ("正文。\n2026年0月12日", ""),
            ("正文。\n2026年1月0日", ""),
            ("正文。\n2026年4月31日", ""),
            ("正文。\n2024年2月29日\n2025年2月29日", "2024-02-29"),
            ("作者 *Feb 29, 2024*\n\n正文。", "2024-02-29"),
            ("作者 *Feb 29, 2025*\n\n正文。", ""),
            ("作者 *2024/2/29*\n\n正文。", "2024-02-29"),
            ("作者 *2025/2/29*\n\n正文。", ""),
            ('---\npublished: "2024-02-29"\n---\n正文。\n2024年3月1日', "2024-02-29"),
            ('---\npublished: "2025-02-29"\n---\n正文。', ""),
            ("---\npublished: 2025-02-29\n---\n正文。\n2024年2月29日", "2024-02-29"),
            (
                '---\ncreated: "2024-02-29T13:00:00+08:00"\n---\n正文。',
                "2024-02-29T13:00:00+08:00",
            ),
            ("---\npublished: !!timestamp 2025-02\ncreated: 2024-02-29\n---\n正文。", "2024-02-29"),
            ('---\ncreated: "2025-02-29"\n---\n正文。', ""),
            ("---\ncreated: 2024-02-29\n---\n正文。\n2025年2月29日", "2024-02-29"),
            ("---\ncreated: 2025-02-29\n---\n正文。", ""),
        )
        for raw, expected in cases:
            with self.subTest(raw=raw):
                res = clean_obsidian_clipper_markdown(raw)
                fm, _ = _split_fm(res.markdown_text)
                prefix = safe_obsidian_output_filename(res).partition("_")[0]
                self.assertEqual((fm["published"], prefix), (expected, expected[:10] or "undated"))

    def test_cleans_step_headers_escaped_email_credits_and_read_more(self):
        raw = """---
title: "线上荐购图书 | 活动通知"
source: "https://mp.weixin.qq.com/s/sample456"
author:
published:
created: 2026-11-30
description: "荐购活动"
tags:
  - "clippings"
---
汕头大学图书馆 *Oct 23, 2026, 6:07 PM*

![Image](https://mmecoa.qpic.cn/a.jpg) ![Image](https://mmbiz.qpic.cn/b.png)

正文开场。

**活动 亮点**

- **海量书源任选** ：说明一。

**参与方式** （超简单！）

**01**

**平台登录**

电脑端：https://buy.example.com/

**02**

**图书荐购**

点击纸书荐购即可。

温馨提示

- 咨询邮箱：o\\_refslib@stu.edu.cn。

![Image](https://mmecoa.qpic.cn/footer.png)

汕头大学图书馆宗旨

文案| 学科部

排版| 某某

初审| 张三

终审| 李四

点击阅读原文，即刻开启选书之旅～

Read more
"""
        res = clean_obsidian_clipper_markdown(raw)
        self.assertEqual(res.published, "2026-10-23")
        self.assertEqual(res.removed_images, 3)
        self.assertIn("## 活动亮点", res.body_markdown)
        self.assertIn("- **海量书源任选**：说明一。", res.body_markdown)
        self.assertIn("## 参与方式", res.body_markdown)
        self.assertIn("### 01 平台登录", res.body_markdown)
        self.assertIn("### 02 图书荐购", res.body_markdown)
        self.assertIn("## 温馨提示", res.body_markdown)
        self.assertIn("o_refslib@stu.edu.cn", res.body_markdown)
        self.assertNotIn("o\\_refslib", res.body_markdown)
        self.assertNotIn("汕头大学图书馆宗旨", res.body_markdown)
        self.assertNotIn("文案|", res.body_markdown)
        self.assertNotIn("初审|", res.body_markdown)
        self.assertNotIn("点击阅读原文", res.body_markdown)
        self.assertNotIn("Read more", res.body_markdown)

    def test_directory_cli_writes_cleaned_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            in_dir = Path(tmp) / "in"
            out_dir = Path(tmp) / "out"
            in_dir.mkdir()
            (in_dir / "notice.md").write_text(
                "---\ntitle: \"测试通知\"\nsource: \"https://mp.weixin.qq.com/s/x\"\n---\n\n测试正文。\n\nRead more\n",
                encoding="utf-8",
            )
            results = clean_obsidian_path(in_dir, out_dir)
            self.assertEqual(len(results), 1)
            out_files = list(out_dir.glob("*.md"))
            self.assertEqual(len(out_files), 1)
            self.assertNotIn("Read more", out_files[0].read_text(encoding="utf-8"))

            rc = cli_main([str(in_dir), "--out", str(out_dir), "--dry-run"])
            self.assertEqual(rc, 0)

    def test_obsidian_cleaner_cli_uses_runtime_policy(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, clear=True), redirect_stdout(StringIO()):
            root = Path(tmp)
            source = root / "notice.md"
            source.write_text(
                "---\ntitle: 开放通知\n---\n\n正文段落内容。\n\nCUSTOM_CHROME_LINE\n\nRead more\n",
                encoding="utf-8",
            )
            policies = root / "policies"
            write_policy_file(
                policies,
                policy_id="article_cleaning_rules",
                title="定制清洗规则",
                config={
                    **SYSTEM_POLICY_MAP["article_cleaning_rules"].default_config,
                    "chrome_patterns": ["^CUSTOM_CHROME_LINE$"],
                },
            )
            env_file = root / "relay.env"
            env_file.write_text(f"SUPPORT_POLICIES_DIR={policies}\n", encoding="utf-8")
            db_env_file = root / "db.env"
            db_env_file.write_text(f"SUPPORT_DB_PATH={root / 'support.db'}\n", encoding="utf-8")
            output = root / "out"
            command = [str(source), "--out", str(output), "--keep-name"]

            self.assertEqual(cli_main(command), 0)
            _, legacy_body = _split_fm((output / source.name).read_text(encoding="utf-8"))
            self.assertIn("CUSTOM_CHROME_LINE", legacy_body)
            self.assertNotIn("Read more", legacy_body)

            policy_options = (
                ["--env-file", str(env_file)],
                ["--env-file", str(db_env_file)],
                ["--policies-dir", str(policies)],
            )
            for options in policy_options:
                with self.subTest(options=options):
                    self.assertEqual(cli_main([*command, *options]), 0)
                    _, body = _split_fm((output / source.name).read_text(encoding="utf-8"))
                    self.assertIn("正文段落内容。", body)
                    self.assertNotIn("CUSTOM_CHROME_LINE", body)

    def test_obsidian_cleaner_cli_rejects_missing_env_file_before_writing(self):
        with tempfile.TemporaryDirectory() as tmp, redirect_stderr(StringIO()) as stderr:
            root = Path(tmp)
            source = root / "notice.md"
            source.write_text("正文段落内容。\n", encoding="utf-8")
            output = root / "out"
            missing = root / "missing.env"
            with self.assertRaises(SystemExit) as caught:
                cli_main([str(source), "--out", str(output), "--env-file", str(missing)])
            self.assertEqual(caught.exception.code, 2)
            self.assertIn(f"Env file not found: {missing}", stderr.getvalue())
            self.assertFalse(output.exists())

    def test_directory_cli_preserves_distinct_clips_with_matching_title_and_date(self):
        with tempfile.TemporaryDirectory() as tmp:
            in_dir = Path(tmp) / "in"
            out_dir = Path(tmp) / "out"
            in_dir.mkdir()
            frontmatter = '---\ntitle: "开放通知"\npublished: "2026-10-23"\n---\n\n'
            bodies = ("桑浦山校区开放至晚上十点。", "东海岸校区开放至晚上九点。")
            for index, body in enumerate(bodies):
                (in_dir / f"clip-{index}.md").write_text(frontmatter + body, encoding="utf-8")

            clean_obsidian_path(in_dir, out_dir)
            for clip in in_dir.glob("*.md"):
                text = clip.read_text(encoding="utf-8")
                clip.write_text(text.replace("title:", "source: https://example.org/news\ntitle:"), encoding="utf-8")
            clean_obsidian_path(in_dir, out_dir)
            clean_obsidian_path(in_dir, out_dir)
            self.assertEqual(len(list(out_dir.glob("*.md"))), 4)

            archived_bodies = {
                _split_fm(path.read_text(encoding="utf-8"))[1].strip()
                for path in out_dir.glob("*.md")
            }
            self.assertEqual(archived_bodies, {f"# 开放通知\n\n{body}" for body in bodies})

    def test_preserves_parenthetical_library_rules_and_body_metadata_lines(self):
        raw = """---
title: "研习室预约与借阅规则"
source: "https://mp.weixin.qq.com/s/rules789"
author:
published:
created: 2026-11-30
---
汕头大学图书馆 *Nov 20, 2026, 9:00 AM*

**开放时间** （工作日 8:00-22:00）

- 主馆与东海岸馆同步开放。

**续借规则** （每人限续2次）

- 到期前 5 天内可自助续借。

**参与方式** （超简单！）

- 在线提交预约申请。

审核：图书馆将在 3 个工作日内完成审核并发送短信通知。

来源：本规则依据《汕头大学图书馆读者服务手册》制定。

请提前预约使用。

文案：学科服务部

排版：李某某

审核：王馆员

来源：汕头大学图书馆

Read more
"""
        res = clean_obsidian_clipper_markdown(raw)
        # Genuine parenthetical rules must NOT be dropped.
        self.assertIn("**开放时间** （工作日 8:00-22:00）", res.body_markdown)
        self.assertIn("**续借规则** （每人限续2次）", res.body_markdown)
        # Casual hype parenthetical still promotes cleanly.
        self.assertIn("## 参与方式", res.body_markdown)
        self.assertNotIn("超简单", res.body_markdown)
        # Body lines starting with 审核：/来源： outside footer must be preserved.
        self.assertIn("审核：图书馆将在 3 个工作日内完成审核并发送短信通知。", res.body_markdown)
        self.assertIn("来源：本规则依据《汕头大学图书馆读者服务手册》制定。", res.body_markdown)
        # Footer editorial credit block must still be stripped.
        self.assertNotIn("文案：学科服务部", res.body_markdown)
        self.assertNotIn("排版：李某某", res.body_markdown)
        self.assertNotIn("审核：王馆员", res.body_markdown)
        self.assertNotIn("来源：汕头大学图书馆", res.body_markdown)
        self.assertNotIn("Read more", res.body_markdown)

    def test_title_before_byline_strips_header_credits_and_preserves_trailing_two_line_colon_rules(self):
        raw = """---
title: "暑期开放服务须知"
source: "https://mp.weixin.qq.com/s/summer999"
author:
published:
created: 2026-11-30
---
# 暑期开放服务须知

汕头大学图书馆 *Jul 10, 2026, 10:00 AM*

文案 | 学科服务部

排版 | 张某某

暑期开放时间为每周二、四、六 9:00-17:00。

审核：3个工作日内完成

来源：读者服务手册
"""
        res = clean_obsidian_clipper_markdown(raw)
        self.assertEqual(res.author, "汕头大学图书馆")
        self.assertEqual(res.published, "2026-07-10")
        # Header credits immediately following byline MUST be stripped even when `# Title` appeared before byline.
        self.assertNotIn("文案 | 学科服务部", res.body_markdown)
        self.assertNotIn("排版 | 张某某", res.body_markdown)
        # Trailing 2-line colon rules with NO `|` separator and NO unambiguous credit role MUST be preserved.
        self.assertIn("审核：3个工作日内完成", res.body_markdown)
        self.assertIn("来源：读者服务手册", res.body_markdown)

    def test_empty_frontmatter_does_not_swallow_body_up_to_horizontal_rule(self):
        raw_lf = "---\n---\n第一段正文内容。\n\n---\n\n第二段正文内容。\n"
        res_lf = clean_obsidian_clipper_markdown(raw_lf, fallback_title="空白头部测试")
        self.assertEqual(res_lf.title, "空白头部测试")
        self.assertIn("第一段正文内容。", res_lf.body_markdown)
        self.assertIn("第二段正文内容。", res_lf.body_markdown)

        raw_crlf_spaces = "---   \r\n--- \t\r\n保留的首段正文。\r\n---\r\n保留的次段正文。\r\n"
        res_crlf = clean_obsidian_clipper_markdown(raw_crlf_spaces, fallback_title="空格分隔线")
        self.assertIn("保留的首段正文。", res_crlf.body_markdown)
        self.assertIn("保留的次段正文。", res_crlf.body_markdown)

    def test_yaml_aliases_rejected_and_stringify_cycle_depth_guarded(self):
        from support_backend.obsidian_cleaner import _split_obsidian_frontmatter, _stringify_yaml_scalar

        # Billion-laughs YAML alias expansion must be rejected cleanly without blowing up.
        alias_bomb = (
            "---\n"
            "a: &a [x, x, x, x, x]\n"
            "b: &b [*a, *a, *a, *a, *a]\n"
            "c: &c [*b, *b, *b, *b, *b]\n"
            "title: *c\n"
            "---\n"
            "正文安全保留。\n"
        )
        fm, body = _split_obsidian_frontmatter(alias_bomb)
        self.assertEqual(fm, {})
        self.assertEqual(body.strip(), "正文安全保留。")

        # Self-referential YAML alias must also be rejected cleanly.
        cyclic_yaml = "---\ntitle: &self [*self]\n---\n正文内容。\n"
        res = clean_obsidian_clipper_markdown(cyclic_yaml, fallback_title="安全标题")
        self.assertEqual(res.title, "安全标题")
        self.assertIn("正文内容。", res.body_markdown)

        # Direct cycle, exponential DAG, and deep nesting guards on _stringify_yaml_scalar.
        cyclic_list: list[object] = ["图书馆"]
        cyclic_list.append(cyclic_list)
        self.assertEqual(_stringify_yaml_scalar(cyclic_list), "图书馆")

        dag: list[object] = ["条目"]
        for _ in range(12):
            dag = [dag] * 10
        self.assertEqual(_stringify_yaml_scalar(dag), "条目")

        deep: object = "深层叶子"
        for _ in range(25):
            deep = [deep]
        self.assertEqual(_stringify_yaml_scalar(deep), "")

    def test_single_pass_image_strip_counts_and_removes_images(self):
        raw = (
            "---\n"
            'title: "多图文章"\n'
            "---\n"
            "第一段。\n\n"
            "![图1](https://example.com/1.jpg)\n"
            "![图2](https://example.com/2.jpg)\n"
            "中间文字 ![图3](https://example.com/3.jpg) 结束。\n"
        )
        res = clean_obsidian_clipper_markdown(raw)
        self.assertEqual(res.removed_images, 3)
        self.assertNotIn("![", res.body_markdown)
        self.assertIn("第一段。", res.body_markdown)
        self.assertIn("中间文字", res.body_markdown)


if __name__ == "__main__":
    unittest.main()
