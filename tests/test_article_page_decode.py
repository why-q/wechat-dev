"""Regression tests for malformed WeChat article pages and sync retries."""

import json
import os
import unittest
from unittest.mock import patch

os.environ.setdefault("WECHAT_TOKEN", "test-only-token")

import app as wechat_app

try:
    from tests.test_app import _ASGIClient
except ImportError:
    from test_app import _ASGIClient


class ArticlePageDecodeTests(unittest.TestCase):
    def test_malformed_second_page_retries_from_its_start(self):
        bad_pages = {
            "missing-item": {},
            "null-item": {"item": None},
            "object-item": {"item": {}},
            "non-object-entry": {"item": [None]},
            "missing-content": {"item": [{}]},
            "non-object-content": {"item": [{"content": [], "news_item": [{"title": "顶层位置无效"}]}]},
            "missing-news": {"item": [{"content": {}}]},
            "null-news": {"item": [{"content": {"news_item": None}}]},
            "object-news": {"item": [{"content": {"news_item": {"title": "不是列表"}}}]},
            "empty-news": {"item": [{"content": {"news_item": []}}]},
            "non-object-news-entry": {"item": [{"content": {"news_item": [{"title": "可解码的文章"}, 42]}}]},
        }
        for source in ("freepublish", "material"):
            for dry_run in (False, True):
                for shape, bad_page in bad_pages.items():
                    with self.subTest(source=source, dry_run=dry_run, shape=shape):
                        self._assert_page_retry(source, dry_run, bad_page)

    def _assert_page_retry(self, source, dry_run, bad_page):
        id_field = "article_id" if source == "freepublish" else "media_id"
        entries = [
            {id_field: f"a-{offset}", "content": {"news_item": [{"title": str(offset), "content": "<p>正文</p>"}]}}
            for offset in range(40, 44)
        ]
        entries[-1]["content"]["news_item"].append({"title": "组内第二篇", "content": "<p>正文</p>"})
        malformed = {"total_count": 44, **bad_page}
        if isinstance(bad_page.get("item"), list):
            malformed["item"] = [entries[2], *bad_page["item"]]

        client = _ASGIClient(wechat_app.app)
        headers = {"authorization": "Bearer sync-token"}
        params = {
            "source": source, "page_size": 2, "forward_batch_size": 1, "use_open_api": True, "dry_run": dry_run,
        }
        with (
            patch.object(wechat_app, "_ARTICLE_SYNC_TOKEN", "sync-token"),
            patch.object(wechat_app, "_ARTICLE_INGEST_URL", "https://receiver.invalid/relay/articles/ingest"),
            patch.object(wechat_app, "_request_json", side_effect=[
                {"total_count": 44, "item": entries[:2]}, malformed, {"total_count": 44, "item": entries[2:]},
            ]) as fetch,
            patch.object(wechat_app, "_forward_article_batch", return_value={"ok": True, "created": 1}) as forward,
        ):
            failed = client.request(
                "POST", "/sync/articles", body=json.dumps(dict(params, start_offset=40)).encode(), headers=headers,
            )
            self.assertEqual(failed.status_code, 502, failed.text)
            detail = json.loads(failed.text)["detail"]
            self.assertEqual(detail["code"], "wechat_api_invalid_response")
            self.assertEqual(detail["next_offset"], 42)
            self.assertEqual([call.args[1]["items"][0] for call in forward.call_args_list], [] if dry_run else entries[:2])

            resumed = client.request(
                "POST", "/sync/articles",
                body=json.dumps(dict(params, start_offset=detail["next_offset"])).encode(), headers=headers,
            )

        self.assertEqual(resumed.status_code, 200, resumed.text)
        summary = json.loads(resumed.text)
        self.assertEqual(summary["next_offset"], 44)
        self.assertEqual(summary["articles_fetched"], 3)
        self.assertEqual([call.args[1]["offset"] for call in fetch.call_args_list], [40, 42, 42])
        self.assertEqual([call.args[1]["items"][0] for call in forward.call_args_list], [] if dry_run else entries)
