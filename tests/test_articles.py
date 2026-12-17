"""Tests for WeChat article HTML-to-Markdown cleaning and archive ingest endpoints."""

from __future__ import annotations

import errno
import io
import json
import os
import socket
import stat
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

import uvicorn
import yaml

os.environ.setdefault("WECHAT_TOKEN", "test-only-token")

import app as wechat_app
import relay_receiver
from support_backend.articles import (
    ArticleArchiveError,
    ArticleArchiveStore,
    _EMPTY_MD_LINK_RE,
    _MD_IMAGE_RE,
    _coerce_int,
    clean_wechat_html_to_markdown,
    get_article_archive_lock,
    normalize_wechat_article_items,
    render_article_markdown,
    safe_article_filename,
)
try:
    from tests.test_app import _ASGIClient
except ImportError:
    from test_app import _ASGIClient


def _parse_frontmatter(md_text: str) -> tuple[dict, str]:
    assert md_text.startswith("---\n"), "markdown must start with YAML frontmatter"
    _, fm_raw, body = md_text.split("---\n", 2)
    return yaml.safe_load(fm_raw), body.lstrip("\n")


class ArticleCleanerTests(unittest.TestCase):
    def test_strips_images_media_hidden_elements_and_preserves_text_and_tables(self):
        html = """
        <section>
            <h1>2026年寒假开馆安排</h1>
            <p style="display:none">隐藏文本不应出现</p>
            <p><img data-src="https://mmbiz.qpic.cn/poster.jpg" alt="海报" /></p>
            <mpvoice voice_encode_fileid="123">语音占位</mpvoice>
            <p>各位读者：\u200b寒假期间开放时间如下&nbsp;。</p>
            <h2>开放区域</h2>
            <ul>
                <li>二楼自习室：8:00-22:00</li>
                <li>三楼阅览区：9:00-18:00</li>
            </ul>
            <table>
                <thead><tr><th>日期</th><th>状态</th></tr></thead>
                <tbody><tr><td>1月20日</td><td>正常开馆</td></tr></tbody>
            </table>
            <p>预览时标签不可点</p>
            <a href="https://example.com/empty">   </a>
            <script>alert('xss')</script>
        </section>
        """
        cleaned = clean_wechat_html_to_markdown(html, title="2026年寒假开馆安排")
        self.assertNotIn("poster.jpg", cleaned)
        self.assertNotIn("![", cleaned)
        self.assertNotIn("隐藏文本", cleaned)
        self.assertNotIn("语音占位", cleaned)
        self.assertNotIn("预览时标签不可点", cleaned)
        self.assertNotIn("alert", cleaned)
        self.assertNotIn("\u200b", cleaned)
        # Duplicate leading H1 matching article title is stripped; inner H2 shifted to H3.
        self.assertNotIn("2026年寒假开馆安排", cleaned)
        self.assertIn("### 开放区域", cleaned)
        self.assertIn("各位读者：寒假期间开放时间如下", cleaned)
        self.assertIn("二楼自习室：8:00-22:00", cleaned)
        self.assertIn("| 日期", cleaned)
        self.assertIn("正常开馆", cleaned)

    def test_image_only_article_marks_empty_content(self):
        items = normalize_wechat_article_items(
            {
                "origin_source": "freepublish",
                "items": [
                    {
                        "article_id": "art-img-only",
                        "update_time": 1764460800,
                        "content": {
                            "news_item": [
                                {
                                    "title": "活动海报通知",
                                    "author": "汕头大学图书馆",
                                    "digest": "欢迎参加本周讲座",
                                    "content": "<p><img data-src='https://mmbiz.qpic.cn/1.png'/></p>",
                                    "url": "https://mp.weixin.qq.com/s/imgonly",
                                }
                            ]
                        },
                    }
                ],
            }
        )
        self.assertEqual(len(items), 1)
        cleaned = render_article_markdown(items[0])
        self.assertTrue(cleaned.empty_content)
        self.assertEqual(cleaned.body_markdown, "")
        fm, body = _parse_frontmatter(cleaned.markdown_text)
        self.assertEqual(fm["title"], "活动海报通知")
        self.assertEqual(fm["source"], "https://mp.weixin.qq.com/s/imgonly")
        self.assertTrue(fm["empty_content"])
        self.assertEqual(body.strip(), "# 活动海报通知")

    def test_safe_filename_blocks_traversal_and_special_chars(self):
        items = normalize_wechat_article_items(
            {
                "articles": [
                    {
                        "article_id": "../../etc/passwd",
                        "title": "../../重要通知: 开馆/闭馆?*",
                        "content": "<p>正文内容</p>",
                        "url": "https://mp.weixin.qq.com/s/safe",
                        "update_time": 1764460800,
                    }
                ]
            }
        )
        cleaned = render_article_markdown(items[0])
        filename = safe_article_filename(cleaned)
        self.assertNotIn("/", filename)
        self.assertNotIn("\\", filename)
        self.assertNotIn("..", filename)
        self.assertTrue(filename.endswith(".md"))
        self.assertTrue(filename.startswith("2025-11-30_"))

    def test_cleans_real_world_wechat_quirks_lists_bold_headings_chrome_and_https(self):
        html = """
        <section>
            <p><strong>一、预约方式</strong></p>
            <p>1. 线上预约：读者可通过<strong>图书馆主页（</strong><strong>https://www.lib.stu.edu.cn）或公众号</strong>预约。</p>
            <p>2. 现场预约：刷卡入馆扫码预约。</p>
            <p><strong>温馨提示</strong></p>
            <p>请勿占位。</p>
            <p><strong>扫码查看图书详情</strong></p>
            <p><strong>扫描二维码 访问移动端书展</strong></p>
            <p>END</p>
        </section>
        """
        cleaned = clean_wechat_html_to_markdown(html, title="自修室温馨提示")
        self.assertIn("## 一、预约方式", cleaned)
        self.assertIn("## 温馨提示", cleaned)
        self.assertIn("1. 线上预约：", cleaned)
        self.assertNotIn("1\\.", cleaned)
        self.assertNotIn("****", cleaned)
        self.assertIn("**图书馆主页（https://www.lib.stu.edu.cn）或公众号**", cleaned)
        self.assertNotIn("扫码查看图书详情", cleaned)
        self.assertNotIn("扫描二维码", cleaned)
        self.assertNotIn("END", cleaned)

    def test_promotes_bold_heading_only_when_followed_by_cleaned_content(self):
        html = """
        <p><strong>开放时间</strong></p>
        <p>周一至周五。</p>
        <p><strong>温馨提示</strong></p>
        <p>END</p>
        """
        self.assertEqual(
            clean_wechat_html_to_markdown(html),
            "## 开放时间\n\n周一至周五。\n\n**温馨提示**",
        )

    def test_unwraps_global_bold_template_and_drops_two_line_duplicate_title(self):
        html = """
        <section>
            <p><strong>先进模范人物主题书展</strong></p>
            <p><strong>「第三期」</strong></p>
            <p><strong>为进一步培育和践行社会主义核心价值观，广泛宣传模范先进事迹，弘扬模范精神，图书馆现推出先进模范人物系列主题书展，激励引导广大青年学生向先进典型学习。</strong></p>
            <p><strong>生命叙事与时代印记</strong></p>
            <p><strong>姚力等著</strong></p>
            <p><strong>本书采访了15位劳模并记录了他们的口述历史。</strong></p>
            <p><strong>一村之长</strong></p>
            <p><strong>王钢著</strong></p>
            <p><strong>本书生动记述了最美奋斗者的感人事迹。</strong></p>
        </section>
        """
        cleaned = clean_wechat_html_to_markdown(html, title="先进模范人物主题书展 「第三期」")
        self.assertFalse(cleaned.startswith("先进模范人物主题书展"))
        self.assertNotIn("「第三期」", cleaned)
        # Global template bold should be unwrapped to clean plain text.
        self.assertNotIn("**", cleaned)
        self.assertIn("为进一步培育和践行社会主义核心价值观", cleaned)
        self.assertIn("生命叙事与时代印记", cleaned)

    def test_upgrades_http_wechat_source_url_to_https(self):
        items = normalize_wechat_article_items(
            {
                "items": [
                    {
                        "article_id": "a-http",
                        "update_time": 1764460800,
                        "content": {
                            "news_item": [
                                {
                                    "title": "通知",
                                    "content": "<p>正文</p>",
                                    "url": "http://mp.weixin.qq.com/s?__biz=abc&mid=1",
                                }
                            ]
                        },
                    }
                ]
            }
        )
        self.assertEqual(items[0].url, "https://mp.weixin.qq.com/s?__biz=abc&mid=1")

    def test_xiumi_font_size_zero_container_preserves_positive_child_text_and_strips_leaf_zero(self):
        html = """
        <section style="font-size: 0px;">
            隐藏直接容器文本
            <span style="font-size: 0;">隐藏叶子文本</span>
            <div style="font-size: 0px;"><p>嵌套全零隐藏文本</p></div>
            <section style="font-size: 14px;">
                <p>Xiumi 正文可见内容：开放时间 8:00-22:00。</p>
                <span>继承自 14px 的子文本同样可见。</span>
                <span style="font-size: 0px;">内层再次隐藏的水印</span>
            </section>
            <p style="font-size: 1rem;">使用 rem 重置的正文内容。</p>
        </section>
        """
        cleaned = clean_wechat_html_to_markdown(html, title="秀米排版通知")
        self.assertIn("Xiumi 正文可见内容：开放时间 8:00-22:00。", cleaned)
        self.assertIn("继承自 14px 的子文本同样可见。", cleaned)
        self.assertIn("使用 rem 重置的正文内容。", cleaned)
        self.assertNotIn("隐藏直接容器文本", cleaned)
        self.assertNotIn("隐藏叶子文本", cleaned)
        self.assertNotIn("嵌套全零隐藏文本", cleaned)
        self.assertNotIn("内层再次隐藏的水印", cleaned)

    def test_font_size_zero_with_spaced_important_is_stripped_and_positive_important_preserved(self):
        html = """
        <section>
            <span style="font-size: 0px ! important;">带空格important隐藏文本</span>
            <span style="font-size: 0px ! important; font-size: 14px;">被important覆盖的隐藏文本</span>
            <span style="font-size: 14px ! important; font-size: 0px;">带空格important可见正文</span>
        </section>
        """
        cleaned = clean_wechat_html_to_markdown(html, title="样式重要度测试")
        self.assertNotIn("带空格important隐藏文本", cleaned)
        self.assertNotIn("被important覆盖的隐藏文本", cleaned)
        self.assertIn("带空格important可见正文", cleaned)

    def test_markdown_image_and_empty_link_regexes_linear_on_adversarial_input(self):
        # Normal image and empty link are still stripped cleanly.
        self.assertEqual(_MD_IMAGE_RE.sub("", "前文![海报](https://example.com/a.png)后文"), "前文后文")
        self.assertEqual(_EMPTY_MD_LINK_RE.sub("", "前文[   ](https://example.com/empty)后文"), "前文后文")

        # Adversarial unclosed brackets/parens must complete in linear time (no quadratic backtracking).
        adv_img = "![" * 25000 + "tail"
        adv_link = "[](" * 25000 + "tail"
        t0 = time.monotonic()
        self.assertEqual(_MD_IMAGE_RE.sub("", adv_img), adv_img)
        self.assertEqual(_EMPTY_MD_LINK_RE.sub("", adv_link), adv_link)
        self.assertLess(time.monotonic() - t0, 1.0)

    def test_coerce_int_rejects_unicode_digits_and_oversized_strings(self):
        self.assertEqual(_coerce_int(" 1764288000 "), 1764288000)
        self.assertEqual(_coerce_int("0", default=9), 0)
        self.assertEqual(_coerce_int(42, default=9), 42)
        self.assertEqual(_coerce_int(True, default=9), 9)
        # Unicode superscript/Arabic-Indic digits must not raise ValueError.
        self.assertEqual(_coerce_int("²", default=7), 7)
        self.assertEqual(_coerce_int("١٢٣", default=7), 7)
        # Oversized digit strings (>20 chars / >4300 int_max_str_digits limit) return default safely.
        self.assertEqual(_coerce_int("1" * 21, default=5), 5)
        self.assertEqual(_coerce_int("9" * 5000, default=5), 5)

        normalized = normalize_wechat_article_items(
            {
                "origin_source": "freepublish",
                "items": [
                    {
                        "article_id": "unicode-ts",
                        "update_time": "²",
                        "content": {
                            "news_item": [
                                {
                                    "title": "Unicode 数字时间戳",
                                    "content": "<p>正文</p>",
                                    "url": "https://mp.weixin.qq.com/s/u",
                                    "update_time": "9" * 5000,
                                }
                            ]
                        },
                    }
                ],
            }
        )
        self.assertEqual(len(normalized), 1)
        self.assertEqual(normalized[0].update_timestamp, 0)


class ArticleArchiveStoreAndEndpointTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.articles_dir = Path(self.tmpdir.name) / "articles"
        self.store = ArticleArchiveStore(self.articles_dir)
        self.client = _ASGIClient(relay_receiver.app)
        relay_receiver.app.state.article_store = self.store

    def tearDown(self):
        relay_receiver.app.state.article_store = None
        self.tmpdir.cleanup()

    def test_ingest_is_idempotent_handles_updates_and_skips_deleted(self):
        batch = {
            "origin_source": "freepublish",
            "sync_run_id": "run-001",
            "items": [
                {
                    "article_id": "pub-100",
                    "update_time": 1764460800,
                    "content": {
                        "news_item": [
                            {
                                "title": "静音舱预约指南",
                                "author": "图书馆",
                                "digest": "预约说明",
                                "content": "<h2>预约步骤</h2><p>登录小程序预约。</p><img data-src='https://mmbiz.qpic.cn/x.png'/>",
                                "url": "https://mp.weixin.qq.com/s/quiet-pod",
                                "is_deleted": False,
                            },
                            {
                                "title": "已删除文章",
                                "content": "<p>已删</p>",
                                "url": "https://mp.weixin.qq.com/s/deleted",
                                "is_deleted": True,
                            },
                        ]
                    },
                }
            ],
        }
        first = self.store.ingest_payload(batch)
        self.assertEqual((first.created, first.updated, first.unchanged, first.skipped), (1, 0, 0, 1))
        self.assertEqual(first.total_stored, 1)

        md_files = list(self.articles_dir.glob("*.md"))
        self.assertEqual(len(md_files), 1)
        self.assertEqual(stat.S_IMODE(md_files[0].stat().st_mode), 0o600)
        fm, body = _parse_frontmatter(md_files[0].read_text(encoding="utf-8"))
        self.assertEqual(fm["title"], "静音舱预约指南")
        self.assertEqual(fm["source"], "https://mp.weixin.qq.com/s/quiet-pod")
        self.assertIn("## 预约步骤", body)
        self.assertNotIn("mmbiz.qpic.cn", body)

        # Second ingest with identical content should be unchanged.
        second = self.store.ingest_payload(batch)
        self.assertEqual((second.created, second.updated, second.unchanged, second.skipped), (0, 0, 1, 1))

        # Updated title & body should rewrite file and remove old slug filename.
        old_file = md_files[0]
        batch["items"][0]["content"]["news_item"][0]["title"] = "静音舱预约指南（修订版）"
        batch["items"][0]["content"]["news_item"][0]["content"] = "<p>新增扫码签到说明。</p>"
        third = self.store.ingest_payload(batch)
        self.assertEqual((third.created, third.updated, third.unchanged, third.skipped), (0, 1, 0, 1))
        self.assertFalse(old_file.exists())
        new_files = list(self.articles_dir.glob("*.md"))
        self.assertEqual(len(new_files), 1)
        self.assertIn("新增扫码签到说明", new_files[0].read_text(encoding="utf-8"))

        # Audit log should have 3 lines.
        runs = (self.articles_dir / "sync-runs.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(runs), 3)

    def test_ingest_rotates_sync_run_log_without_changing_the_manifest(self):
        self.store.ingest_articles([], sync_run_id="run-1")
        log = self.articles_dir / "sync-runs.jsonl"
        before = log.read_bytes()
        manifest = self.store.manifest_path.read_bytes()
        with patch("support_backend.shared._OPERATION_LOG_LIMIT_BYTES", len(before)):
            self.store.ingest_articles([], sync_run_id="run-2")
        self.assertEqual(log.with_suffix(".jsonl.1").read_bytes(), before)
        self.assertEqual(json.loads(log.read_bytes())["sync_run_id"], "run-2")
        self.assertEqual(self.store.manifest_path.read_bytes(), manifest)

    def test_manifest_write_failure_preserves_same_filename_update(self):
        article = {"article_id": "same", "title": "入馆须知", "content": "<p>原正文</p>"}
        original = self.store.ingest_payload({"articles": [article]})
        filename = original.processed[0]["filename"]
        path = self.articles_dir / filename
        manifest_before = self.store.manifest_path.read_bytes()
        article_before = path.read_bytes()
        article["content"] = "<p>新版正文</p>"

        real_replace = os.replace

        def fail_manifest_replace(source, target):
            if target == self.store.manifest_path:
                raise OSError("manifest replace failed")
            return real_replace(source, target)

        with patch("support_backend.shared.os.replace", side_effect=fail_manifest_replace):
            with self.assertRaisesRegex(OSError, "manifest replace failed"):
                self.store.ingest_payload({"articles": [article]})

        self.assertEqual(self.store.manifest_path.read_bytes(), manifest_before)
        self.assertEqual(path.read_bytes(), article_before)
        self.assertEqual({p.name for p in self.articles_dir.iterdir()}, {filename, "manifest.json", "sync-runs.jsonl"})

    def test_manifest_write_failure_preserves_archive_without_hard_links(self):
        article = {"article_id": "same", "title": "入馆须知", "content": "<p>原正文</p>"}
        batch = {"articles": [article]}
        self.store.ingest_payload(batch)
        before = {p.name: p.read_bytes() for p in self.articles_dir.iterdir()}
        article["content"] = "<p>新版正文</p>"

        with patch("support_backend.articles.os.link", side_effect=OSError(errno.ENOTSUP, "hard links unsupported")):
            with patch.object(self.store, "_save_manifest_unlocked", side_effect=OSError("manifest write failed")):
                with self.assertRaisesRegex(OSError, "manifest write failed"):
                    self.store.ingest_payload(batch)

        self.assertEqual({p.name: p.read_bytes() for p in self.articles_dir.iterdir()}, before)

    def test_manifest_write_failure_rolls_back_renames_and_batch(self):
        same = {"article_id": "same", "title": "入馆须知", "content": "<p>旧须知</p>"}
        renamed = {"article_id": "renamed", "title": "借阅通知", "content": "<p>旧通知</p>"}
        original = self.store.ingest_payload({"articles": [same, renamed]})
        same_filename, old_filename = (row["filename"] for row in original.processed)
        before = {p.name: p.read_bytes() for p in self.articles_dir.iterdir()}
        same["content"] = "<p>新须知</p>"
        renamed.update(title="借阅须知", content="<p>新通知</p>")
        new_article = {"article_id": "new", "title": "开放时间", "content": "<p>新文章</p>"}
        duplicate = {**same, "title": "重复须知", "content": "<p>重复正文</p>"}
        batch = {"articles": [same, renamed, new_article, duplicate]}
        real_replace = os.replace

        def fail_batch_replace(source, target):
            if target == self.store.manifest_path:
                raise OSError("manifest replace failed")
            return real_replace(source, target)

        with patch("support_backend.shared.os.replace", side_effect=fail_batch_replace):
            with self.assertRaisesRegex(OSError, "manifest replace failed"):
                self.store.ingest_payload(batch)

        self.assertEqual({p.name: p.read_bytes() for p in self.articles_dir.iterdir()}, before)

        result = self.store.ingest_payload(batch)
        self.assertEqual((result.created, result.updated, result.skipped), (1, 2, 1))
        manifest = self.store.load_manifest()
        self.assertEqual(manifest["freepublish:same:0"]["filename"], same_filename)
        self.assertEqual(manifest["freepublish:renamed:0"]["title"], "借阅须知")
        self.assertFalse((self.articles_dir / old_filename).exists())
        for article_id, content in (("same", "新须知"), ("renamed", "新通知"), ("new", "新文章")):
            filename = manifest[f"freepublish:{article_id}:0"]["filename"]
            self.assertIn(content, (self.articles_dir / filename).read_text(encoding="utf-8"))
        self.assertEqual(
            {p.name for p in self.articles_dir.iterdir()},
            {"manifest.json", "sync-runs.jsonl"} | {entry["filename"] for entry in manifest.values()},
        )

    def test_article_write_failure_rolls_back_earlier_batch_updates(self):
        first = {"article_id": "first", "title": "入馆须知", "content": "<p>旧须知</p>"}
        second = {"article_id": "second", "title": "借阅通知", "content": "<p>旧通知</p>"}
        batch = {"articles": [first, second]}
        original = self.store.ingest_payload(batch)
        second_path = self.articles_dir / original.processed[1]["filename"]
        before = {p.name: p.read_bytes() for p in self.articles_dir.iterdir()}
        first["content"] = "<p>新须知</p>"
        second["content"] = "<p>新通知</p>"
        real_replace = os.replace

        def fail_article_replace(source, target):
            if target == second_path:
                raise OSError("second article replace failed")
            return real_replace(source, target)

        with patch("support_backend.shared.os.replace", side_effect=fail_article_replace):
            with self.assertRaisesRegex(OSError, "second article replace failed"):
                self.store.ingest_payload(batch)

        self.assertEqual({p.name: p.read_bytes() for p in self.articles_dir.iterdir()}, before)

    def test_relay_articles_endpoints_require_auth_and_ingest_and_list(self):
        payload = json.dumps(
            {
                "origin_source": "freepublish",
                "items": [
                    {
                        "article_id": "pub-200",
                        "update_time": 1764460800,
                        "content": {
                            "news_item": [
                                {
                                    "title": "入馆须知",
                                    "author": "汕大图书馆",
                                    "digest": "请刷校园卡入馆",
                                    "content": "<p>读者请刷<strong>校园卡</strong>入馆。</p>",
                                    "url": "https://mp.weixin.qq.com/s/entry-rules",
                                }
                            ]
                        },
                    }
                ],
            },
            ensure_ascii=False,
        ).encode("utf-8")

        with patch.object(relay_receiver, "_AUTH_TOKEN", "secret-token"):
            unauth = self.client.request("POST", "/relay/articles/ingest", body=payload)
            self.assertEqual(unauth.status_code, 401)

            auth = {"authorization": "Bearer secret-token"}
            bad = self.client.request(
                "POST",
                "/relay/articles/ingest",
                body=b'{"not_items": 123}',
                headers=auth,
            )
            self.assertEqual(bad.status_code, 422)

            ok = self.client.request("POST", "/relay/articles/ingest", body=payload, headers=auth)
            self.assertEqual(ok.status_code, 200)
            body = json.loads(ok.text)
            self.assertTrue(body["ok"])
            self.assertEqual(body["created"], 1)
            self.assertEqual(body["total_stored"], 1)

            listing = self.client.request(
                "GET", "/relay/articles", query="limit=10", headers=auth
            )
            self.assertEqual(listing.status_code, 200)
            listed = json.loads(listing.text)
            self.assertEqual(listed["total_count"], 1)
            self.assertEqual(listed["non_empty_count"], 1)
            self.assertEqual(listed["articles"][0]["title"], "入馆须知")

    def test_deleted_and_promoted_tombstones_prevent_resurrection_on_resync(self):
        batch = {
            "origin_source": "freepublish",
            "items": [
                {
                    "article_id": "pub-del",
                    "update_time": 1764460800,
                    "content": {
                        "news_item": [
                            {
                                "title": "将被删除的通知",
                                "content": "<p>正文一</p>",
                                "url": "https://mp.weixin.qq.com/s/del-1",
                            }
                        ]
                    },
                },
                {
                    "article_id": "pub-prom",
                    "update_time": 1764460800,
                    "content": {
                        "news_item": [
                            {
                                "title": "将被分流的通知",
                                "content": "<p>正文二</p>",
                                "url": "https://mp.weixin.qq.com/s/prom-1",
                            }
                        ]
                    },
                },
            ],
        }
        first = self.store.ingest_payload(batch)
        self.assertEqual((first.created, first.skipped, first.total_stored), (2, 0, 2))
        del_fname = first.processed[0]["filename"]
        prom_fname = first.processed[1]["filename"]

        # Simulate deleting one and promoting the other via locked store helpers.
        (self.articles_dir / del_fname).unlink()
        self.assertTrue(self.store.mark_file_deleted(del_fname))
        (self.articles_dir / prom_fname).unlink()
        self.assertTrue(self.store.mark_file_promoted(prom_fname))

        manifest = json.loads((self.articles_dir / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["count"], 0)
        self.assertEqual(manifest["articles"]["freepublish:pub-del:0"]["state"], "deleted")
        self.assertEqual(manifest["articles"]["freepublish:pub-prom:0"]["state"], "promoted")
        self.assertEqual(self.store.list_articles()["total_count"], 0)

        # Deleted articles stay suppressed; promoted articles accept changed upstream versions.
        batch["items"][0]["content"]["news_item"][0]["content"] = "<p>上游更新后的正文一</p>"
        batch["items"][1]["content"]["news_item"][0]["content"] = "<p>上游更新后的正文二</p>"
        resync = self.store.ingest_payload(batch)
        self.assertEqual((resync.created, resync.updated, resync.unchanged, resync.skipped), (0, 1, 0, 1))
        self.assertEqual(resync.total_stored, 1)
        self.assertEqual(len(list(self.articles_dir.glob("*.md"))), 1)
        self.assertIn("上游更新后的正文二", next(self.articles_dir.glob("*.md")).read_text(encoding="utf-8"))
        manifest = self.store.load_manifest()
        self.assertEqual(manifest["freepublish:pub-prom:0"]["state"], "staged")

    def test_edited_article_is_preserved_on_resync_even_when_upstream_changes(self):
        batch = {
            "origin_source": "freepublish",
            "items": [
                {
                    "article_id": "pub-edit",
                    "update_time": 1764460800,
                    "content": {
                        "news_item": [
                            {
                                "title": "原始通知标题",
                                "content": "<p>原始正文内容</p>",
                                "url": "https://mp.weixin.qq.com/s/edit-1",
                            }
                        ]
                    },
                }
            ],
        }
        first = self.store.ingest_payload(batch)
        fname = first.processed[0]["filename"]
        edited_text = "---\ntitle: \"馆员手工修订标题\"\nsource: \"https://mp.weixin.qq.com/s/edit-1\"\n---\n\n# 馆员手工修订标题\n\n馆员修订后的权威说明。\n"
        (self.articles_dir / fname).write_text(edited_text, encoding="utf-8")
        self.store.mark_file_edited(
            fname,
            title="馆员手工修订标题",
            source="https://mp.weixin.qq.com/s/edit-1",
            author="",
            published="",
            content_sha256="manual-sha",
            empty_content=False,
            char_count=20,
        )

        # Upstream changes both title and body; sync must NOT overwrite librarian's edit.
        batch["items"][0]["content"]["news_item"][0]["title"] = "上游改名后的通知"
        batch["items"][0]["content"]["news_item"][0]["content"] = "<p>上游覆盖正文</p>"
        second = self.store.ingest_payload(batch)
        self.assertEqual((second.created, second.updated, second.unchanged, second.skipped), (0, 0, 0, 1))
        self.assertEqual(second.processed[0]["status"], "skipped_edited")
        self.assertEqual(second.total_stored, 1)
        md_files = list(self.articles_dir.glob("*.md"))
        self.assertEqual([p.name for p in md_files], [fname])
        self.assertEqual((self.articles_dir / fname).read_text(encoding="utf-8"), edited_text)

    def test_corrupt_manifest_raises_and_is_not_wiped_and_lock_is_shared_per_root(self):
        second_store = ArticleArchiveStore(self.articles_dir)
        self.assertIs(self.store._lock, second_store._lock)
        self.assertIs(self.store._lock, get_article_archive_lock(self.articles_dir))

        corrupt_payload = '{"schema_version": 1, "articles": {BROKEN JSON'
        manifest_path = self.articles_dir / "manifest.json"
        manifest_path.write_text(corrupt_payload, encoding="utf-8")

        batch = {
            "origin_source": "freepublish",
            "items": [
                {
                    "article_id": "pub-corrupt",
                    "update_time": 1764460800,
                    "content": {
                        "news_item": [
                            {
                                "title": "新文章",
                                "content": "<p>正文</p>",
                                "url": "https://mp.weixin.qq.com/s/corrupt",
                            }
                        ]
                    },
                }
            ],
        }
        with self.assertLogs("support_backend.articles", level="ERROR") as logs:
            with self.assertRaises(ArticleArchiveError):
                self.store.ingest_payload(batch)
        self.assertTrue(any("Corrupt" in msg for msg in logs.output))
        # Corrupt manifest must remain intact on disk (never silently wiped to {}).
        self.assertEqual(manifest_path.read_text(encoding="utf-8"), corrupt_payload)
        self.assertEqual(list(self.articles_dir.glob("*.md")), [])


def _free_tcp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class CloudArticleSyncTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.articles_dir = Path(self.tmpdir.name) / "articles"
        self.cloud_client = _ASGIClient(wechat_app.app)

    def tearDown(self):
        self.tmpdir.cleanup()

    def test_sync_articles_auth_validation_and_dry_run(self):
        with (
            patch.object(wechat_app, "_ARTICLE_SYNC_TOKEN", ""),
            patch.object(wechat_app, "_FORWARD_TOKEN", ""),
        ):
            disabled = self.cloud_client.request("POST", "/sync/articles")
        self.assertEqual(disabled.status_code, 404)

        with (
            patch.object(wechat_app, "_ARTICLE_SYNC_TOKEN", "sync-secret-token"),
            patch.object(wechat_app, "_FORWARD_TOKEN", "shared-token"),
            patch.object(wechat_app, "_CLOUD_PUSH_ENABLED", True),
            patch.object(wechat_app, "_WECHAT_OPEN_API_ENABLED", True),
        ):
            unauth = self.cloud_client.request("POST", "/sync/articles")
            self.assertEqual(unauth.status_code, 401)

            wrong_tok = self.cloud_client.request(
                "POST", "/sync/articles", headers={"authorization": "Bearer shared-token"}
            )
            self.assertEqual(wrong_tok.status_code, 401)

            auth = {"authorization": "Bearer sync-secret-token"}
            bad_source = self.cloud_client.request(
                "POST",
                "/sync/articles",
                body=b'{"source":"unknown"}',
                headers=auth,
            )
            self.assertEqual(bad_source.status_code, 422)

            mock_page = {
                "total_count": 12,
                "item_count": 1,
                "item": [
                    {
                        "article_id": "a-1",
                        "update_time": 1764460800,
                        "content": {
                            "news_item": [
                                {
                                    "title": "测试通知",
                                    "content": "<p>正文</p>",
                                    "url": "https://mp.weixin.qq.com/s/test1",
                                }
                            ]
                        },
                    }
                ],
            }
            with patch.object(wechat_app, "_request_json", return_value=mock_page) as mock_req:
                res = self.cloud_client.request(
                    "POST",
                    "/sync/articles",
                    body=b'{"dry_run":true,"page_size":1,"max_pages":1}',
                    headers=auth,
                )
            self.assertEqual(res.status_code, 200)
            data = json.loads(res.text)
            self.assertTrue(data["ok"])
            self.assertTrue(data["dry_run"])
            self.assertEqual(data["mode"], "cloud_open_api")
            self.assertEqual(data["total_count"], 12)
            self.assertEqual(data["items_fetched"], 1)
            self.assertEqual(data["batches_forwarded"], 0)
            self.assertTrue(data["has_more"])
            called_url = mock_req.call_args[0][0]
            self.assertEqual(called_url, "http://api.weixin.qq.com/cgi-bin/freepublish/batchget")

    def test_sync_articles_surfaces_wechat_api_errcode(self):
        with (
            patch.object(wechat_app, "_ARTICLE_SYNC_TOKEN", "sync-secret-token"),
            patch.object(wechat_app, "_FORWARD_TOKEN", "shared-token"),
            patch.object(wechat_app, "_WECHAT_OPEN_API_ENABLED", True),
            patch.object(
                wechat_app,
                "_request_json",
                return_value={"errcode": 48001, "errmsg": "api unauthorized rid: article-request-123"},
            ),
        ):
            res = self.cloud_client.request(
                "POST",
                "/sync/articles",
                body=b'{"dry_run":true}',
                headers={"authorization": "Bearer sync-secret-token"},
            )
        self.assertEqual(res.status_code, 502)
        detail = json.loads(res.text)["detail"]
        self.assertEqual(detail["code"], "wechat_api_rejected")
        self.assertEqual(detail["errcode"], 48001)
        self.assertNotIn("article-request-123", res.text)

    def test_sync_rejects_invalid_article_page(self):
        with (
            patch.object(wechat_app, "_ARTICLE_SYNC_TOKEN", "sync-secret-token"),
            patch.object(wechat_app, "_ARTICLE_INGEST_URL", "https://receiver.invalid/relay/articles/ingest"),
            patch.object(wechat_app, "_request_json") as fetch,
            patch.object(wechat_app, "_forward_article_batch") as forward,
        ):
            for source in ("freepublish", "material"):
                for page in ({}, {"item": None}, {"item": {"article_id": "broken"}}):
                    with self.subTest(source=source, page=page):
                        fetch.return_value = page
                        res = self.cloud_client.request(
                            "POST",
                            "/sync/articles",
                            body=json.dumps({"source": source, "use_open_api": True}).encode(),
                            headers={"authorization": "Bearer sync-secret-token"},
                        )
                        self.assertEqual(res.status_code, 502)
                        self.assertEqual(json.loads(res.text)["detail"]["code"], "wechat_api_invalid_response")
            forward.assert_not_called()

    def test_sync_accepts_empty_article_page(self):
        with (
            patch.object(wechat_app, "_ARTICLE_SYNC_TOKEN", "sync-secret-token"),
            patch.object(wechat_app, "_ARTICLE_INGEST_URL", "https://receiver.invalid/relay/articles/ingest"),
            patch.object(wechat_app, "_request_json", return_value={"total_count": 0, "item_count": 0, "item": []}),
            patch.object(wechat_app, "_forward_article_batch") as forward,
        ):
            for source in ("freepublish", "material"):
                with self.subTest(source=source):
                    res = self.cloud_client.request(
                        "POST",
                        "/sync/articles",
                        body=json.dumps({"source": source, "use_open_api": True}).encode(),
                        headers={"authorization": "Bearer sync-secret-token"},
                    )
                    self.assertEqual(res.status_code, 200)
                    summary = json.loads(res.text)
                    self.assertTrue(summary["ok"])
                    self.assertFalse(summary["has_more"])
                    self.assertEqual(summary["items_fetched"], 0)
            forward.assert_not_called()

    def test_sync_splits_pages_by_encoded_body_size_and_dry_run_keeps_offsets(self):
        start_offset = 98
        items = [
            {
                "article_id": f"a-{offset}",
                "content": {"news_item": [{"title": "通知", "content": "文" * size + '"\\\n'}]},
            }
            for offset, size in enumerate((75, 1, 1, 75, 75), start_offset)
        ]
        headers = {"authorization": "Bearer sync-secret-token", "x-wx-env": "test-env"}
        byte_limit = len(json.dumps({
            "schema_version": 1,
            "origin_source": "freepublish",
            "sync_run_id": "sync-20000101T000000Z-00000",
            "page_offset": 102,
            "total_count": 103,
            "items": [items[-1]],
            "wx_headers": {"x-wx-env": "test-env"},
        }, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        fetch_offsets = []
        forwarded = []
        wire_sizes = []

        def fetch_page(url, body, *, timeout):
            offset = body["offset"]
            fetch_offsets.append(offset)
            index = offset - start_offset
            return {"total_count": 103, "item": items[index:index + body["count"]]}

        def archive(request, *, timeout):
            wire_sizes.append(len(request.data))
            if wire_sizes[-1] > byte_limit:
                raise HTTPError(request.full_url, 413, "too large", {}, None)
            payload = json.loads(request.data)
            forwarded.append((payload["page_offset"], payload["items"]))
            return io.BytesIO(json.dumps({"ok": True, "created": len(payload["items"])}).encode())

        params = {"start_offset": start_offset, "page_size": 4, "forward_batch_size": 20, "use_open_api": True}
        with (
            patch.object(wechat_app, "_ARTICLE_SYNC_TOKEN", "sync-secret-token"),
            patch.object(wechat_app, "_ARTICLE_INGEST_URL", "https://receiver.invalid/relay/articles/ingest"),
            patch.object(wechat_app, "_MAX_ARTICLE_INGEST_BODY_BYTES", byte_limit),
            patch.object(wechat_app, "_request_json", side_effect=fetch_page),
            patch.object(wechat_app, "_forward_urlopen", side_effect=archive) as send,
        ):
            dry = self.cloud_client.request(
                "POST", "/sync/articles", body=json.dumps(dict(params, dry_run=True)).encode(), headers=headers,
            )
            self.assertEqual(dry.status_code, 200, dry.text)
            dry_offsets = fetch_offsets.copy()
            send.assert_not_called()
            fetch_offsets.clear()
            live = self.cloud_client.request(
                "POST", "/sync/articles", body=json.dumps(params).encode(), headers=headers,
            )

        self.assertEqual(live.status_code, 200, live.text)
        self.assertEqual(fetch_offsets, [98, 102])
        self.assertEqual(dry_offsets, fetch_offsets)
        self.assertEqual(forwarded, [(98, items[:1]), (99, items[1:3]), (101, items[3:4]), (102, items[4:])])
        self.assertEqual(wire_sizes[-1], byte_limit)
        dry_summary, live_summary = json.loads(dry.text), json.loads(live.text)
        for key in ("next_offset", "has_more", "pages_fetched", "items_fetched", "articles_fetched"):
            self.assertEqual(dry_summary[key], live_summary[key])
        self.assertEqual(live_summary["next_offset"], 103)
        self.assertFalse(live_summary["has_more"])
        self.assertEqual(live_summary["created"], 5)
        self.assertEqual(live_summary["batches_forwarded"], 4)
        self.assertEqual(dry_summary["batches_forwarded"], 0)
        self.assertEqual(dry_summary["created"], 0)

    def test_sync_rejects_unsplittable_item_at_same_offset_in_dry_run(self):
        items = [
            {"article_id": article_id, "content": {"news_item": [{"content": content}]}}
            for article_id, content in (("first", "正文"), ("too-big", "文" * 256), ("last", "正文"))
        ]
        headers = {"authorization": "Bearer sync-secret-token"}
        params = {"start_offset": 9, "use_open_api": True}
        with (
            patch.object(wechat_app, "_ARTICLE_SYNC_TOKEN", "sync-secret-token"),
            patch.object(wechat_app, "_ARTICLE_INGEST_URL", "https://receiver.invalid/relay/articles/ingest"),
            patch.object(wechat_app, "_MAX_ARTICLE_INGEST_BODY_BYTES", 512),
            patch.object(wechat_app, "_request_json", return_value={"total_count": 12, "item": items}),
            patch.object(wechat_app, "_forward_urlopen", return_value=io.BytesIO(b'{"ok":true}')) as send,
        ):
            dry = self.cloud_client.request(
                "POST", "/sync/articles", body=json.dumps(dict(params, dry_run=True)).encode(), headers=headers,
            )
            send.assert_not_called()
            live = self.cloud_client.request(
                "POST", "/sync/articles", body=json.dumps(params).encode(), headers=headers,
            )

        self.assertEqual(dry.status_code, 502, dry.text)
        self.assertEqual(live.status_code, 502, live.text)
        detail = json.loads(live.text)["detail"]
        self.assertEqual(json.loads(dry.text)["detail"], detail)
        self.assertEqual(detail["code"], "article_item_too_large")
        self.assertEqual(detail["next_offset"], 10)
        self.assertRegex(detail["message"], r"offset 10 needs [89]\d\d bytes.*512 bytes")
        send.assert_called_once()
        self.assertEqual(json.loads(send.call_args.args[0].data)["items"], items[:1])

    def test_sync_reports_retry_offset_after_an_ingest_batch_fails(self):
        items = [
            {"article_id": article_id, "content": {"news_item": [{"content": "正文"}]}}
            for article_id in ("first", "second", "third")
        ]
        headers = {"authorization": "Bearer sync-secret-token"}
        archived = []

        def fetch_page(url, body, *, timeout):
            return {"total_count": 43, "item": items[body["offset"] - 40:]}

        def archive(request, *, timeout):
            payload = json.loads(request.data)
            if payload["page_offset"] == 41 and len(archived) == 1 and not retrying:
                raise HTTPError(request.full_url, 503, "unavailable", {}, None)
            archived.extend(payload["items"])
            return io.BytesIO(b'{"ok":true,"created":1}')

        retrying = False
        params = {"start_offset": 40, "forward_batch_size": 1, "use_open_api": True}
        with (
            patch.object(wechat_app, "_ARTICLE_SYNC_TOKEN", "sync-secret-token"),
            patch.object(wechat_app, "_ARTICLE_INGEST_URL", "https://receiver.invalid/relay/articles/ingest"),
            patch.object(wechat_app, "_request_json", side_effect=fetch_page),
            patch.object(wechat_app, "_forward_urlopen", side_effect=archive),
        ):
            failure = self.cloud_client.request(
                "POST", "/sync/articles", body=json.dumps(params).encode(), headers=headers,
            )
            self.assertEqual(failure.status_code, 502, failure.text)
            detail = json.loads(failure.text)["detail"]
            self.assertEqual(detail["code"], "backend_ingest_http_error")
            self.assertEqual(detail["next_offset"], 41)
            self.assertEqual(archived, items[:1])
            retrying = True
            resumed = self.cloud_client.request(
                "POST", "/sync/articles", body=json.dumps(dict(params, start_offset=detail["next_offset"])).encode(),
                headers=headers,
            )

        self.assertEqual(resumed.status_code, 200, resumed.text)
        self.assertEqual(json.loads(resumed.text)["next_offset"], 43)
        self.assertEqual(archived, items)

    def test_end_to_end_cloud_sync_paginates_and_writes_cleaned_markdown_on_backend(self):
        port = _free_tcp_port()
        log_path = Path(self.tmpdir.name) / "relay" / "events.jsonl"
        db_path = Path(self.tmpdir.name) / "relay" / "support.db"
        auth_token = "e2e-article-token"

        with (
            patch.object(relay_receiver, "_AUTH_TOKEN", auth_token),
            patch.object(relay_receiver, "_LOG_PATH", log_path),
            patch.object(relay_receiver, "_SUPPORT_DB_PATH_RAW", str(db_path)),
            patch.object(relay_receiver, "_SUPPORT_ARTICLES_DIR_RAW", str(self.articles_dir)),
            patch.object(relay_receiver, "_SUPPORT_TIER2_ENABLED", False),
            patch.object(relay_receiver, "_CLOUD_EXPECTED_SOURCE", ""),
            patch.object(relay_receiver, "_CLOUD_EXPECTED_ENV", ""),
            patch.object(relay_receiver, "_CLOUD_EXPECTED_APPID", ""),
        ):
            config = uvicorn.Config(
                relay_receiver.app,
                host="127.0.0.1",
                port=port,
                log_level="warning",
                access_log=False,
            )
            server = uvicorn.Server(config)
            thread = threading.Thread(target=server.run, daemon=True)
            thread.start()
            try:
                deadline = time.monotonic() + 5.0
                while not server.started and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertTrue(server.started, "relay receiver server failed to start")

                pages = {
                    0: {
                        "total_count": 3,
                        "item_count": 2,
                        "item": [
                            {
                                "article_id": "art-001",
                                "update_time": 1764460800,
                                "content": {
                                    "news_item": [
                                        {
                                            "title": "图书馆座位预约说明",
                                            "author": "汕大图书馆",
                                            "digest": "座位预约规则",
                                            "content": "<h2>预约流程</h2><p>通过公众号菜单进入预约。</p><img data-src='https://mmbiz.qpic.cn/seat.png'/>",
                                            "url": "https://mp.weixin.qq.com/s/seat-guide",
                                        }
                                    ]
                                },
                            },
                            {
                                "article_id": "art-002",
                                "update_time": 1764374400,
                                "content": {
                                    "news_item": [
                                        {
                                            "title": "电子资源校外访问",
                                            "author": "技术部",
                                            "digest": "CARSI 登录说明",
                                            "content": "<p>支持<strong>CARSI</strong>校外访问知网。</p>",
                                            "url": "https://mp.weixin.qq.com/s/carsi",
                                        }
                                    ]
                                },
                            },
                        ],
                    },
                    2: {
                        "total_count": 3,
                        "item_count": 1,
                        "item": [
                            {
                                "article_id": "art-003",
                                "update_time": 1764288000,
                                "content": {
                                    "news_item": [
                                        {
                                            "title": "纯海报推送",
                                            "author": "宣传部",
                                            "digest": "活动海报",
                                            "content": "<p><img data-src='https://mmbiz.qpic.cn/poster.jpg'/></p>",
                                            "url": "https://mp.weixin.qq.com/s/poster-only",
                                        }
                                    ]
                                },
                            }
                        ],
                    },
                }

                def fake_wechat_api(url: str, payload: dict | None = None, *, timeout: float = 5):
                    self.assertEqual(url, "http://api.weixin.qq.com/cgi-bin/freepublish/batchget")
                    assert payload is not None
                    return pages[payload["offset"]]

                forward_url = f"http://127.0.0.1:{port}/relay/wechat"
                with (
                    patch.object(wechat_app, "_FORWARD_URL", forward_url),
                    patch.object(wechat_app, "_FORWARD_TOKEN", auth_token),
                    patch.object(wechat_app, "_ARTICLE_SYNC_TOKEN", auth_token),
                    patch.object(wechat_app, "_ARTICLE_INGEST_URL", ""),
                    patch.object(wechat_app, "_WECHAT_OPEN_API_ENABLED", True),
                    patch.object(wechat_app, "_request_json", side_effect=fake_wechat_api),
                ):
                    first = self.cloud_client.request(
                        "POST",
                        "/sync/articles",
                        body=b'{"page_size":2,"forward_batch_size":1}',
                        headers={"authorization": f"Bearer {auth_token}"},
                    )
                    self.assertEqual(first.status_code, 200)
                    first_data = json.loads(first.text)
                    self.assertEqual(first_data["pages_fetched"], 2)
                    self.assertEqual(first_data["items_fetched"], 3)
                    self.assertEqual(first_data["batches_forwarded"], 3)
                    self.assertEqual(first_data["created"], 3)
                    self.assertEqual(first_data["total_stored"], 3)
                    self.assertFalse(first_data["has_more"])

                    # Re-syncing identical articles must be idempotent.
                    second = self.cloud_client.request(
                        "POST",
                        "/sync/articles",
                        body=b'{"page_size":2,"forward_batch_size":2}',
                        headers={"authorization": f"Bearer {auth_token}"},
                    )
                    self.assertEqual(second.status_code, 200)
                    second_data = json.loads(second.text)
                    self.assertEqual(second_data["created"], 0)
                    self.assertEqual(second_data["unchanged"], 3)

                md_files = sorted(self.articles_dir.glob("*.md"))
                self.assertEqual(len(md_files), 3)
                combined_text = "\n".join(p.read_text(encoding="utf-8") for p in md_files)
                self.assertIn("通过公众号菜单进入预约", combined_text)
                self.assertIn("**CARSI**", combined_text)
                self.assertNotIn("mmbiz.qpic.cn", combined_text)
                self.assertTrue((self.articles_dir / "manifest.json").is_file())
                self.assertTrue((self.articles_dir / "sync-runs.jsonl").is_file())
            finally:
                server.should_exit = True
                thread.join(timeout=5.0)


if __name__ == "__main__":
    unittest.main()
