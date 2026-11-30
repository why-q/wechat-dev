"""Tests for WeChat article HTML-to-Markdown cleaning and archive ingest endpoints."""

from __future__ import annotations

import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml

os.environ.setdefault("WECHAT_TOKEN", "test-only-token")

import relay_receiver
from support_backend.articles import (
    ArticleArchiveStore,
    clean_wechat_html_to_markdown,
    normalize_wechat_article_items,
    render_article_markdown,
    safe_article_filename,
)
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


if __name__ == "__main__":
    unittest.main()
