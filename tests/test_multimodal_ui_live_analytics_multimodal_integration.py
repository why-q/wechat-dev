from __future__ import annotations

from pathlib import Path
import tempfile
import unittest
from support_backend.dashboard_inbox_history import format_inbox_history_payload
from frontend.dashboard_inbox import render_inbox
from frontend.dashboard_librarian import render_librarian_workbench
from support_backend.db import SupportStore
from support_backend.filters import classify_message

class LiveAnalyticsMultimodalIntegrationTests(unittest.TestCase):
    def test_live_workbench_case_history_includes_images_links_and_sticker_notif(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base_ts = 1_765_000_000.0
            now_ref = [base_ts + 10.0]
            store = SupportStore(Path(tmp) / "support.db", clock=lambda: now_ref[0])
            try:
                # 1) Create an open case (simulating a reader whose initial batch was already flushed to staff_todo).
                q_res = store.ingest_event(
                    {
                        "to_user": "gh_lib",
                        "from_user": "o_live_case",
                        "msg_type": "text",
                        "msg_id": "live-q-1",
                        "content": "借书报错帮我看下",
                    },
                    classify_message("text", "借书报错帮我看下"),
                    received_at_epoch=base_ts,
                )
                assert q_res.batch is not None
                store.commit_batch_generation(
                    q_res.batch.batch_id,
                    expected_generation=q_res.batch.generation,
                    route_stage="staff_todo",
                    now_epoch=base_ts + 0.5,
                )
                case = store.create_staff_case(
                    account_id="gh_lib",
                    reader_id="o_live_case",
                    summary="借书报错帮我看下",
                    latest_message="借书报错帮我看下",
                    source_batch_id=q_res.batch.batch_id,
                    source_event_seq=q_res.seq,
                    now_epoch=base_ts + 1.0,
                )
                img_xml = (
                    "<xml><MsgType>image</MsgType>"
                    "<MediaId>m_live_1</MediaId>"
                    "<PicUrl>https://mmbiz.qpic.cn/mmbiz_png/live/0</PicUrl></xml>"
                )
                img_res = store.ingest_event(
                    {
                        "to_user": "gh_lib",
                        "from_user": "o_live_case",
                        "msg_type": "image",
                        "msg_id": "live-img-1",
                        "raw_body": img_xml,
                    },
                    classify_message("image", ""),
                    received_at_epoch=base_ts + 2.0,
                )
                assert img_res.pending_media_attachment_id is not None
                store.update_media_attachment_fetched(
                    img_res.pending_media_attachment_id,
                    status="ready",
                    mime_type="image/png",
                    byte_size=64,
                    storage_name="a" * 32 + ".png",
                    sha256="b" * 64,
                )
                link_xml = (
                    "<xml><MsgType>link</MsgType>"
                    "<Title>图书馆续借规则</Title>"
                    "<Description>续借注意事项</Description>"
                    "<Url>https://mp.weixin.qq.com/s/live-rule</Url></xml>"
                )
                store.ingest_event(
                    {
                        "to_user": "gh_lib",
                        "from_user": "o_live_case",
                        "msg_type": "link",
                        "msg_id": "live-link-1",
                        "raw_body": link_xml,
                    },
                    classify_message("link", ""),
                    received_at_epoch=base_ts + 3.0,
                )

                analytics = store.dashboard_librarian_analytics(include_closed=True)
                inbox_html = render_inbox(store, can_reply=True)
                html = render_librarian_workbench(
                    analytics,
                    inbox_html=inbox_html,
                    can_reply=True,
                    can_close=True,
                    can_draft_preset=True,
                )
                row = analytics["open_todo"][0]
                self.assertIn(f'data-case-history="{row["history_seq"]}"', html)
                history = format_inbox_history_payload(store.get_inbox_message_history(row["history_seq"]))
                self.assertEqual(history["case"]["case_id"], case.case_id)
                images = [item["attachment"]["url"] for item in history["items"] if item["attachment"]]
                links = [item["link_meta"] for item in history["items"] if item["link_meta"]]
                self.assertEqual(images, [f'/dashboard/media/{img_res.pending_media_attachment_id}'])
                self.assertEqual(links[0]["url"], "https://mp.weixin.qq.com/s/live-rule")
                self.assertEqual(links[0]["title"], "图书馆续借规则")

                # 2) Sticker placeholder notification gets friendly reason_label & preview.
                store.ingest_event(
                    {
                        "to_user": "gh_lib",
                        "from_user": "o_live_sticker",
                        "msg_type": "text",
                        "msg_id": "live-stk-1",
                        "content": "[收到不支持的消息类型，暂无法显示]",
                    },
                    classify_message("text", "[收到不支持的消息类型，暂无法显示]"),
                    received_at_epoch=base_ts + 4.0,
                )
                polled = store.poll_inbound_message_notifications(after_seq=0, limit=20)
                stk_items = [it for it in polled["items"] if it["message_preview"] == "表情包或微信暂不支持的消息"]
                self.assertEqual(len(stk_items), 1)
                self.assertEqual(stk_items[0]["reason_label"], "表情包/暂不支持")
            finally:
                store.close()

if __name__ == "__main__":
    unittest.main()
