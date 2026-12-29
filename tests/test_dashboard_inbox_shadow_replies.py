from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from support_backend.dashboard_inbox import render_inbox
from support_backend.db import SupportStore
from support_backend.filters import classify_message

if __package__:
    from tests._dashboard_inbox_fixtures import (
        _InboxProjectionTestsSupport,
        _row_li,
    )
else:
    from _dashboard_inbox_fixtures import (
        _InboxProjectionTestsSupport,
        _row_li,
    )

class InboxProjectionTestsShadowReplies(_InboxProjectionTestsSupport):
    def test_shadow_drafts_follow_their_own_message_in_a_shared_batch(self):
        now = [1_800_000_000.0]
        with tempfile.TemporaryDirectory() as temp:
            store = SupportStore(Path(temp) / 'drafts.db', merge_enabled=True, clock=lambda: now[0])
            self.addCleanup(store.close)
            events, drafts = [], []
            for index, text in enumerate(('哪里可以充电？', '自习区有插座吗？')):
                event = store.ingest_event(
                    {'msg_type': 'text', 'msg_id': str(index), 'from_user': 'reader',
                     'to_user': 'library', 'content': text, 'create_time': str(int(now[0]))},
                    classify_message(msg_type='text', content=text), client_ip='',
                )
                events.append(event)
                drafts.append(store.record_outbound_reply(
                    account_id='library', reader_id='reader', trigger_kind='tier2_short',
                    trigger_ref_id=event.batch.batch_id, content=f'草稿{index}',
                    delivery_mode='shadow', status='shadow',
                ))
                now[0] += 1
            self.assertEqual(events[0].batch.batch_id, events[1].batch.batch_id)
            for index, event in enumerate(events):
                row = store.list_librarian_inbox(limit=1, offset=1-index)[0]
                self.assertEqual(row['seq'], event.seq)
                self.assertEqual([r['reply_id'] for r in row['auto_replies']], [drafts[index]])
                self.assertIsNone(store.get_inbox_shadow_reply_target(event.seq, drafts[1-index]))
                self.assertIsNotNone(store.get_inbox_shadow_reply_target(event.seq, drafts[index]))

    def test_shadow_reply_controls_visibility_and_promoted_rendering(self):
        now = [1_800_000_000.0]
        with tempfile.TemporaryDirectory() as temp:
            store = SupportStore(Path(temp) / "shadow_controls.db", clock=lambda: now[0])
            try:
                # 1) Expired (>48h) reader with a shadow reply -> must NOT show send/fill controls
                old_ts = now[0] - (50 * 3600)
                live_ts = now[0]
                now[0] = old_ts
                res_old = store.ingest_event(
                    {
                        "transport": "cloud",
                        "msg_type": "text",
                        "event": "",
                        "msg_id": "sh-old",
                        "from_user": "o_secret_old_shadow",
                        "to_user": "library",
                        "content": "两天前的影子提问",
                        "create_time": str(int(old_ts)),
                    },
                    classify_message(msg_type="text", content="两天前的影子提问"),
                    client_ip="",
                )
                assert res_old.batch is not None
                old_reply_id = store.record_outbound_reply(
                    account_id="library",
                    reader_id="o_secret_old_shadow",
                    trigger_kind="preset_exact",
                    trigger_ref_id=res_old.batch.batch_id,
                    content="过期窗口内的影子拟回复。",
                    delivery_mode="shadow",
                    status="shadow",
                    now_epoch=old_ts + 2,
                )

                # 2) Active (within 48h) reader with a shadow reply -> MUST show send/fill controls when can_reply=True
                now[0] = live_ts
                res_live = store.ingest_event(
                    {
                        "transport": "cloud",
                        "msg_type": "text",
                        "event": "",
                        "msg_id": "sh-live",
                        "from_user": "o_secret_live_shadow",
                        "to_user": "library",
                        "content": "闭馆时间是几点？",
                        "create_time": str(int(now[0])),
                    },
                    classify_message(msg_type="text", content="闭馆时间是几点？"),
                    client_ip="",
                )
                assert res_live.batch is not None
                live_reply_id = store.record_outbound_reply(
                    account_id="library",
                    reader_id="o_secret_live_shadow",
                    trigger_kind="preset_exact",
                    trigger_ref_id=res_live.batch.batch_id,
                    content="闭馆时间为 22:00。",
                    delivery_mode="shadow",
                    status="shadow",
                    now_epoch=now[0] + 2,
                )

                # Read-only view never renders shadow action controls
                ro_html = render_inbox(store, can_reply=False, active_view="inbox")
                self.assertNotIn("采用并发送", ro_html)
                self.assertNotIn('data-fill-shadow="1"', ro_html)

                # Writable view renders shadow action controls ONLY for active-quota shadow reply
                rw_html = render_inbox(store, can_reply=True, active_view="inbox")
                expected_action = (
                    f'action="/dashboard/librarian/inbox/{res_live.seq}/shadow/{live_reply_id}/send"'
                )
                expired_action = (
                    f'action="/dashboard/librarian/inbox/{res_old.seq}/shadow/{old_reply_id}/send"'
                )
                self.assertIn(expected_action, rw_html)
                self.assertNotIn(expired_action, rw_html)
                self.assertIn('class="shadow-send-details"', rw_html)
                self.assertIn('<input type="hidden" name="confirm" value="yes">', rw_html)
                self.assertEqual(rw_html.count("采用并发送"), 1)
                self.assertEqual(rw_html.count("确认发送"), 1)
                self.assertEqual(rw_html.count('data-fill-shadow="1"'), 1)

                # Target lookup binds strictly to matching event_seq
                self.assertIsNone(store.get_inbox_shadow_reply_target(res_old.seq, live_reply_id))
                target = store.get_inbox_shadow_reply_target(res_live.seq, live_reply_id)
                assert target is not None
                self.assertEqual(target["status"], "shadow")
                self.assertEqual(target["content"], "闭馆时间为 22:00。")

                # Promoting shadow -> sent updates UI, operator audit tag, and hide_auto_replied filter
                self.assertTrue(
                    store.mark_shadow_reply_sent(
                        live_reply_id,
                        delivery_mode="direct_https",
                        errcode=0,
                        duration_ms=42,
                        operator_username="alice",
                        now_epoch=now[0] + 30,
                    )
                )
                # Second promote is a no-op
                self.assertFalse(
                    store.mark_shadow_reply_sent(
                        live_reply_id,
                        delivery_mode="direct_https",
                        errcode=0,
                        operator_username="bob",
                        now_epoch=now[0] + 35,
                    )
                )

                after_html = render_inbox(store, can_reply=True, active_view="inbox")
                self.assertIn("智能客服（alice 确认发送） · 常用模板", after_html)
                self.assertNotIn(expected_action, after_html)
                self.assertEqual(after_html.count("采用并发送"), 0)
                self.assertEqual(after_html.count('data-auto-replied="1"'), 1)

                filtered_html = render_inbox(
                    store,
                    can_reply=True,
                    active_view="inbox",
                    hide_auto_replied=True,
                )
                self.assertNotIn("闭馆时间是几点？", filtered_html)
                self.assertIn("两天前的影子提问", filtered_html)
            finally:
                store.close()

    def test_preset_learned_inbox_rendering_filter_and_shadow_release(self):
        now = [1_800_000_000.0]
        with tempfile.TemporaryDirectory() as temp:
            store = SupportStore(Path(temp) / "preset_learned.db", clock=lambda: now[0])
            try:
                # 1) Whitelisted reader: sent preset_learned reply (batch_id ref)
                res_sent = store.ingest_event(
                    {
                        "transport": "cloud",
                        "msg_type": "text",
                        "event": "",
                        "msg_id": "learned-sent",
                        "from_user": "o_secret_learned_sent",
                        "to_user": "library",
                        "content": "请问周末几点开门？",
                        "create_time": str(int(now[0])),
                    },
                    classify_message(msg_type="text", content="请问周末几点开门？"),
                    client_ip="",
                )
                assert res_sent.batch is not None
                store.record_outbound_reply(
                    account_id="library",
                    reader_id="o_secret_learned_sent",
                    trigger_kind="preset_learned",
                    trigger_ref_id=res_sent.batch.batch_id,
                    content="周末 8:00 准时开馆。",
                    delivery_mode="direct_https",
                    status="sent",
                    now_epoch=now[0] + 2,
                )

                # 2) Non-whitelisted reader: shadow preset_learned reply (batch_id ref)
                now[0] += 10
                res_shadow = store.ingest_event(
                    {
                        "transport": "cloud",
                        "msg_type": "text",
                        "event": "",
                        "msg_id": "learned-shadow",
                        "from_user": "o_secret_learned_shadow",
                        "to_user": "library",
                        "content": "自习室晚上几点关门？",
                        "create_time": str(int(now[0])),
                    },
                    classify_message(msg_type="text", content="自习室晚上几点关门？"),
                    client_ip="",
                )
                assert res_shadow.batch is not None
                shadow_reply_id = store.record_outbound_reply(
                    account_id="library",
                    reader_id="o_secret_learned_shadow",
                    trigger_kind="preset_learned",
                    trigger_ref_id=res_shadow.batch.batch_id,
                    content="自习室 22:00 闭馆。",
                    delivery_mode="shadow",
                    status="shadow",
                    now_epoch=now[0] + 2,
                )

                # All view renders both sent and shadow preset_learned replies with "快捷词库"
                all_html = render_inbox(store, can_reply=True, active_view="inbox")
                expected_action = (
                    f'action="/dashboard/librarian/inbox/{res_shadow.seq}/shadow/{shadow_reply_id}/send"'
                )
                self.assertIn("智能客服 · 快捷词库", all_html)
                self.assertIn("周末 8:00 准时开馆。", all_html)
                self.assertIn("智能客服（参考草稿 · 未发送） · 快捷词库", all_html)
                self.assertIn("自习室 22:00 闭馆。", all_html)
                self.assertIn(expected_action, all_html)
                self.assertEqual(all_html.count('data-auto-replied="1"'), 1)
                self.assertEqual(all_html.count('data-auto-replied="0"'), 1)
                self.assertEqual(all_html.count("采用并发送"), 1)
                self.assertEqual(all_html.count('data-fill-shadow="1"'), 1)

                # hide_auto_replied=True excludes sent preset_learned and keeps shadow preset_learned
                self.assertEqual(store.count_librarian_inbox(hide_auto_replied=True), 1)
                unreplied_rows = store.list_librarian_inbox(hide_auto_replied=True)
                self.assertEqual([row["seq"] for row in unreplied_rows], [res_shadow.seq])
                self.assertFalse(unreplied_rows[0]["auto_replied"])
                self.assertEqual(
                    [rep["reply_id"] for rep in unreplied_rows[0]["auto_replies"]],
                    [shadow_reply_id],
                )
                unreplied_html = render_inbox(
                    store,
                    can_reply=True,
                    active_view="inbox",
                    hide_auto_replied=True,
                )
                self.assertNotIn("请问周末几点开门？", unreplied_html)
                self.assertIn("自习室晚上几点关门？", unreplied_html)
                self.assertIn(expected_action, unreplied_html)

                # Shadow target lookup binds strictly to matching event_seq
                self.assertIsNone(store.get_inbox_shadow_reply_target(res_sent.seq, shadow_reply_id))
                target = store.get_inbox_shadow_reply_target(res_shadow.seq, shadow_reply_id)
                assert target is not None
                self.assertEqual(target["trigger_kind"], "preset_learned")
                self.assertEqual(target["status"], "shadow")
                self.assertEqual(target["batch_id"], res_shadow.batch.batch_id)
                self.assertEqual(target["content"], "自习室 22:00 闭馆。")

                # Promoting shadow -> sent updates label, removes controls, and hides under hide_auto_replied=True
                self.assertTrue(
                    store.mark_shadow_reply_sent(
                        shadow_reply_id,
                        delivery_mode="direct_https",
                        errcode=0,
                        duration_ms=25,
                        operator_username="alice",
                        now_epoch=now[0] + 20,
                    )
                )
                after_html = render_inbox(store, can_reply=True, active_view="inbox")
                self.assertIn("智能客服（alice 确认发送） · 快捷词库", after_html)
                self.assertNotIn(expected_action, after_html)
                self.assertEqual(after_html.count('data-auto-replied="1"'), 2)
                self.assertEqual(store.count_librarian_inbox(hide_auto_replied=True), 0)
                self.assertEqual(store.list_librarian_inbox(hide_auto_replied=True), [])
            finally:
                store.close()

    def test_shadow_reply_hides_by_default_for_all_message_states(self):
        now = [1_800_000_000.0]
        with tempfile.TemporaryDirectory() as temp:
            store = SupportStore(Path(temp) / "shadow_hide.db", merge_enabled=True, clock=lambda: now[0])
            try:
                # 1) Shadow draft remains available under the closed reply disclosure.
                ev_direct = store.ingest_event(
                    {
                        "transport": "cloud",
                        "msg_type": "text",
                        "event": "",
                        "msg_id": "sh-hide-direct",
                        "from_user": "o_reader_direct",
                        "to_user": "library",
                        "content": "请问借书证丢失怎么补办？",
                        "create_time": str(int(now[0])),
                    },
                    classify_message(msg_type="text", content="请问借书证丢失怎么补办？"),
                    client_ip="",
                )
                assert ev_direct.batch is not None
                store.record_outbound_reply(
                    account_id="library",
                    reader_id="o_reader_direct",
                    trigger_kind="preset_exact",
                    trigger_ref_id=ev_direct.batch.batch_id,
                    content="携带校园卡前往总服务台挂失补办。",
                    delivery_mode="shadow",
                    status="shadow",
                    now_epoch=now[0] + 1,
                )
                # A failed staff reply does not remove the shadow draft.
                store.record_outbound_reply(
                    account_id="library",
                    reader_id="o_reader_direct",
                    trigger_kind="staff_dashboard_reply",
                    trigger_ref_id=ev_direct.seq,
                    content="尝试回复失败",
                    delivery_mode="direct_https",
                    status="failed",
                    operator_username="alice",
                    now_epoch=now[0] + 2,
                )

                html_before = render_inbox(store, can_reply=True, can_ignore=True, active_view="inbox")
                li_before = _row_li(html_before, ev_direct.seq)
                self.assertIn("inbox-auto-reply--shadow", li_before)
                self.assertIn(f'<details class="inbox-auto-reply-details" data-inbox-toggle-key="auto-{ev_direct.seq}">', li_before)
                self.assertNotIn("inbox-shadow-collapsed", li_before)
                row_actions = li_before.split('<div class="inbox-row-actions">', 1)[1]
                triggers, menu = row_actions.split(f'<div class="inbox-operations-list" id="inbox-operations-{ev_direct.seq}" popover>', 1)
                menu, dialogs = menu.split("</div>", 1)
                reply_control = f'data-inbox-history-seq="{ev_direct.seq}" data-history-reply'
                self.assertLess(triggers.index(reply_control), triggers.index(f'popovertarget="inbox-operations-{ev_direct.seq}"'))
                self.assertNotIn(reply_control, menu)
                self.assertNotIn("<form", menu)
                self.assertNotIn('type="submit"', menu)
                positions = []
                for removed in ("to-feedback", "transfer"):
                    self.assertNotIn(f'inbox-operation-{ev_direct.seq}-{removed}', row_actions)
                for action in ("ignore", "to-staff"):
                    dialog_id = f"inbox-operation-{ev_direct.seq}-{action}"
                    positions.append(menu.index(f'aria-controls="{dialog_id}"'))
                    dialog = dialogs.split(f'id="{dialog_id}"', 1)[1].split("</dialog>", 1)[0]
                    self.assertIn(f'action="/dashboard/librarian/inbox/{ev_direct.seq}/{action}"', dialog)
                    self.assertIn('type="submit"', dialog)
                self.assertNotIn(f'id="inbox-operation-{ev_direct.seq}-reply"', dialogs)
                self.assertEqual(positions, sorted(positions))
                self.assertNotIn("影子", html_before)

                # A sent manual reply keeps the same closed disclosure.
                store.record_outbound_reply(
                    account_id="library",
                    reader_id="o_reader_direct",
                    trigger_kind="staff_dashboard_reply",
                    trigger_ref_id=ev_direct.seq,
                    content="请携带一卡通到二楼总台办理挂失。",
                    delivery_mode="direct_https",
                    status="sent",
                    operator_username="alice",
                    now_epoch=now[0] + 3,
                )
                html_replied = render_inbox(store, can_reply=True, can_ignore=True, active_view="inbox")
                li_replied = _row_li(html_replied, ev_direct.seq)
                self.assertIn(
                    f'<details class="inbox-auto-reply-details" data-inbox-toggle-key="auto-{ev_direct.seq}">',
                    li_replied,
                )
                self.assertNotIn("inbox-shadow-collapsed", li_replied)
                self.assertIn('<summary class="badge ochre case-state inbox-reply-toggle">智能客服参考草稿</summary>', li_replied)
                self.assertIn("携带校园卡前往总服务台挂失补办。", li_replied)
                self.assertNotIn("影子", html_replied)

                # 2) Ignoring and restoring keep the draft available behind one disclosure.
                now[0] += 20
                ev_ign = store.ingest_event(
                    {
                        "transport": "cloud",
                        "msg_type": "text",
                        "event": "",
                        "msg_id": "sh-hide-ign",
                        "from_user": "o_reader_ign",
                        "to_user": "library",
                        "content": "收藏文章转发测试",
                        "create_time": str(int(now[0])),
                    },
                    classify_message(msg_type="text", content="收藏文章转发测试"),
                    client_ip="",
                )
                assert ev_ign.batch is not None
                store.record_outbound_reply(
                    account_id="library",
                    reader_id="o_reader_ign",
                    trigger_kind="fallback_unknown",
                    trigger_ref_id=ev_ign.batch.batch_id,
                    content="如需馆藏帮助请直接说明问题。",
                    delivery_mode="shadow",
                    status="shadow",
                    now_epoch=now[0] + 1,
                )
                self.assertIsNotNone(store.ignore_inbox_event(ev_ign.seq, ignored_by="alice"))
                html_ign = render_inbox(store, can_reply=True, can_ignore=True, active_view="inbox")
                li_ign = _row_li(html_ign, ev_ign.seq)
                self.assertIn('data-ignored="1"', li_ign)
                self.assertIn(f'data-inbox-toggle-key="auto-{ev_ign.seq}"', li_ign)
                self.assertIn('inbox-reply-toggle">智能客服参考草稿</summary>', li_ign)
                self.assertIn('class="badge muted case-state">已忽略</span>', li_ign)
                self.assertIn(f'action="/dashboard/librarian/inbox/{ev_ign.seq}/restore"', li_ign)

                self.assertIsNotNone(store.restore_ignored_inbox_event(ev_ign.seq))
                html_restored = render_inbox(store, can_reply=True, can_ignore=True, active_view="inbox")
                li_restored = _row_li(html_restored, ev_ign.seq)
                self.assertIn('data-ignored="0"', li_restored)
                self.assertIn("inbox-auto-reply--shadow", li_restored)
                self.assertNotIn("inbox-shadow-collapsed", li_restored)

                # 3) Only the final message of a merged batch owns its draft.
                now[0] += 20
                ev_b1 = store.ingest_event(
                    {
                        "transport": "cloud",
                        "msg_type": "text",
                        "event": "",
                        "msg_id": "sh-hide-b1",
                        "from_user": "o_reader_batch",
                        "to_user": "library",
                        "content": "请问",
                        "create_time": str(int(now[0])),
                    },
                    classify_message(msg_type="text", content="请问"),
                    client_ip="",
                )
                now[0] += 1
                ev_b2 = store.ingest_event(
                    {
                        "transport": "cloud",
                        "msg_type": "text",
                        "event": "",
                        "msg_id": "sh-hide-b2",
                        "from_user": "o_reader_batch",
                        "to_user": "library",
                        "content": "论文查重怎么预约？",
                        "create_time": str(int(now[0])),
                    },
                    classify_message(msg_type="text", content="论文查重怎么预约？"),
                    client_ip="",
                )
                assert ev_b1.batch is not None and ev_b2.batch is not None
                self.assertEqual(ev_b1.batch.batch_id, ev_b2.batch.batch_id)
                store.record_outbound_reply(
                    account_id="library",
                    reader_id="o_reader_batch",
                    trigger_kind="tier2_short",
                    trigger_ref_id=ev_b1.batch.batch_id,
                    content="查重服务可通过学科服务预约。",
                    delivery_mode="shadow",
                    status="shadow",
                    now_epoch=now[0] + 2,
                )
                store.record_outbound_reply(
                    account_id="library",
                    reader_id="o_reader_batch",
                    trigger_kind="staff_dashboard_reply",
                    trigger_ref_id=ev_b2.seq,
                    content="请发邮件至查重邮箱预约。",
                    delivery_mode="direct_https",
                    status="sent",
                    operator_username="bob",
                    now_epoch=now[0] + 3,
                )
                html_batch = render_inbox(store, can_reply=True, active_view="inbox")
                self.assertNotIn(f'id="inbox-{ev_b1.seq}"', html_batch)
                grouped = _row_li(html_batch, ev_b2.seq)
                self.assertIn("请问", grouped)
                self.assertIn("论文查重怎么预约？", grouped)
                self.assertEqual(grouped.count(f'data-inbox-toggle-key="auto-{ev_b2.seq}"'), 1)

                # 4) Each draft stays with its own turn; only the newest draft has a list disclosure.
                now[0] += 30
                ev_c1 = store.ingest_event(
                    {
                        "transport": "cloud",
                        "msg_type": "text",
                        "event": "",
                        "msg_id": "sh-hide-c1",
                        "from_user": "o_reader_case",
                        "to_user": "library",
                        "content": "我的借阅记录有异常",
                        "create_time": str(int(now[0])),
                    },
                    classify_message(msg_type="text", content="我的借阅记录有异常"),
                    client_ip="",
                )
                assert ev_c1.batch is not None
                store.flush_batch(ev_c1.batch.batch_id)
                case = store.create_staff_case(
                    account_id="library",
                    reader_id="o_reader_case",
                    summary="借阅记录异常",
                    latest_message="我的借阅记录有异常",
                    source_batch_id=ev_c1.batch.batch_id,
                    source_event_seq=ev_c1.seq,
                    now_epoch=now[0] + 1,
                )
                store.record_outbound_reply(
                    account_id="library",
                    reader_id="o_reader_case",
                    trigger_kind="fallback_staff",
                    trigger_ref_id=case.case_id,
                    content="已转交馆员核查您的借阅记录。",
                    delivery_mode="shadow",
                    status="shadow",
                    now_epoch=now[0] + 2,
                )
                now[0] += 20
                ev_c2 = store.ingest_event(
                    {
                        "transport": "cloud",
                        "msg_type": "text",
                        "event": "",
                        "msg_id": "sh-hide-c2",
                        "from_user": "o_reader_case",
                        "to_user": "library",
                        "content": "补充一下学号是 2024001",
                        "create_time": str(int(now[0])),
                    },
                    classify_message(msg_type="text", content="补充一下学号是 2024001"),
                    client_ip="",
                )
                assert ev_c2.batch is not None
                store.flush_batch(ev_c2.batch.batch_id)
                store.append_followup_to_staff_case(
                    case.case_id,
                    merged_text="补充一下学号是 2024001",
                    source_batch_id=ev_c2.batch.batch_id,
                    source_event_seq=ev_c2.seq,
                    now_epoch=now[0] + 1,
                )
                store.record_outbound_reply(
                    account_id="library",
                    reader_id="o_reader_case",
                    trigger_kind="staff_case_reply",
                    trigger_ref_id=case.case_id,
                    content="已为您核查并消除异常记录。",
                    delivery_mode="direct_https",
                    status="sent",
                    operator_username="alice",
                    now_epoch=now[0] + 5,
                )
                # A new follow-up after the librarian reply keeps its shadow draft collapsed.
                now[0] += 30
                ev_c3 = store.ingest_event(
                    {
                        "transport": "cloud",
                        "msg_type": "text",
                        "event": "",
                        "msg_id": "sh-hide-c3",
                        "from_user": "o_reader_case",
                        "to_user": "library",
                        "content": "另外请问欠费怎么交？",
                        "create_time": str(int(now[0])),
                    },
                    classify_message(msg_type="text", content="另外请问欠费怎么交？"),
                    client_ip="",
                )
                assert ev_c3.batch is not None
                store.flush_batch(ev_c3.batch.batch_id)
                store.append_followup_to_staff_case(
                    case.case_id,
                    merged_text="另外请问欠费怎么交？",
                    source_batch_id=ev_c3.batch.batch_id,
                    source_event_seq=ev_c3.seq,
                    now_epoch=now[0] + 1,
                )
                store.record_outbound_reply(
                    account_id="library",
                    reader_id="o_reader_case",
                    trigger_kind="fallback_staff",
                    trigger_ref_id=case.case_id,
                    content="已补充转交馆员为您说明缴费流程。",
                    delivery_mode="shadow",
                    status="shadow",
                    now_epoch=now[0] + 2,
                )

                inbox_by_seq = {item["seq"]: item for item in store.list_librarian_inbox(limit=20)}
                self.assertTrue(inbox_by_seq[ev_c1.seq]["staff_replied"])
                self.assertTrue(inbox_by_seq[ev_c2.seq]["staff_replied"])
                self.assertFalse(inbox_by_seq[ev_c3.seq]["staff_replied"])
                self.assertEqual(
                    [(reply["status"], reply["content"]) for reply in inbox_by_seq[ev_c1.seq]["auto_replies"]],
                    [("shadow", "已转交馆员核查您的借阅记录。")],
                )
                self.assertEqual(inbox_by_seq[ev_c2.seq]["auto_replies"], [])

                html_case = render_inbox(store, can_reply=True, active_view="inbox")
                self.assertNotIn(f'data-inbox-seq="{ev_c1.seq}"', html_case)
                conversation = _row_li(html_case, ev_c3.seq)
                disclosure = f'<details class="inbox-auto-reply-details" data-inbox-toggle-key="auto-{ev_c3.seq}">'
                self.assertEqual(conversation.count(disclosure), 1)
                self.assertNotIn("已转交馆员核查您的借阅记录。", conversation)
                self.assertEqual(conversation.count("已补充转交馆员为您说明缴费流程。"), 1)
                self.assertNotIn("inbox-shadow-collapsed", conversation)
            finally:
                store.close()

if __name__ == "__main__":
    unittest.main()
