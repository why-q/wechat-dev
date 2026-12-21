import tempfile
import unittest
from pathlib import Path

from support_backend import SupportStore, classify_message
from support_backend.responder import TriagePlan


class InboxSessionTests(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.now = 1_800_000_000.0
        self.store = self.enterContext(SupportStore(Path(temp) / 'inbox.db', clock=lambda: self.now, merge_enabled=True))
        self.message_id = 0

    def receive(self, text, *, reader='reader', account='library'):
        self.message_id += 1
        return self.store.ingest_event({
            'msg_type': 'text', 'msg_id': str(self.message_id), 'content': text,
            'from_user': reader, 'to_user': account,
        }, classify_message('text', text))

    def reply(self, event, *, kind='staff_dashboard_reply', status='sent'):
        self.store.record_outbound_reply(
            account_id='library', reader_id='reader', trigger_kind=kind,
            trigger_ref_id=event.seq, content='您好！', status=status,
            delivery_mode='shadow' if status == 'shadow' else 'direct_https',
        )

    def commit_decision_greeting(self, event):
        outcome = self.store.flush_batch(event.batch.batch_id)
        plan = TriagePlan(
            stage_path='decision_greeting', clarified_already=False,
            combined_question=outcome.batch.merged_text, reply_text='模型问候',
            trigger_kind='greeting', decision_route='greeting',
        )
        return self.store.commit_triage_plan(
            outcome=outcome, plan=plan, expected_maintenance_epoch=event.maintenance_epoch,
            stage_path=plan.stage_path, reply_preview=plan.reply_text, closed_reopen_window_seconds=0,
            persist_outbound=True, shadow_reasons={},
        )['run_id']

    def sessions(self, **kwargs):
        return self.store.list_librarian_inbox(group_sessions=True, **kwargs)

    def test_session_ignore_route_rejects_stale_and_mixed_scope_before_changing_any_message(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from support_backend import SupportPipeline
        from support_backend.dashboard import create_dashboard_router

        origin = 'https://dashboard.example'
        app = FastAPI()
        app.include_router(create_dashboard_router(admin_password='admin-password', public_origin=origin))
        app.state.support_pipeline = SupportPipeline(self.store, auto_reply_enabled=False)
        client = self.enterContext(TestClient(app, base_url=origin, follow_redirects=False))

        def submit(seq, version, action='ignore', **fields):
            result = client.post(
                f'/dashboard/librarian/inbox/{seq}/{action}', auth=('admin', 'admin-password'),
                headers={'origin': origin}, data={'session_version': version, **fields},
            )
            self.assertEqual(result.status_code, 303)
            return result.headers['location']

        hello = self.receive('你好')
        old = self.sessions()[0]['session_version']
        self.now += 300
        other = self.receive('其他咨询', reader='other')
        question = self.receive('能在手机上看知网吗？')
        version = self.sessions()[0]['session_version']
        self.assertIn('ignore-stale', submit(hello.seq, old))
        for fields in ({'history_single': 'yes'}, {'batch_seqs': str(question.seq)}):
            self.assertIn('invalid', submit(question.seq, version, **fields))
        self.assertFalse(any(row['ignored'] for row in self.store.list_librarian_inbox()))
        self.assertIn('inbox-ignored', submit(question.seq, version))
        ignored = {row['seq'] for row in self.store.list_librarian_inbox() if row['ignored']}
        self.assertEqual(ignored, {hello.seq, question.seq})
        self.assertEqual([row['seq'] for row in self.sessions(inbox_filter='hide_replied')], [other.seq])
        self.assertIn('inbox-restored', submit(question.seq, self.sessions()[0]['session_version'], 'restore'))
        self.assertFalse(any(row['ignored'] for row in self.store.list_librarian_inbox()))

    def test_greeting_sent_after_question_never_answers_the_question_with_same_batch_id(self):
        greeting = self.receive('你好')
        self.now += 300
        question = self.receive('校外如何访问知网？')
        self.assertEqual(greeting.seq, question.batch.batch_id)
        self.now += 1
        self.reply(greeting, kind='greeting')
        for mode in ('unreplied', 'hide_replied'):
            [row] = self.sessions(inbox_filter=mode)
            self.assertEqual(row['seq'], question.seq)
            self.assertEqual(row['auto_replies'], [])
            self.assertFalse(row['session_handled'])
            self.assertTrue(row['previous_batches'][0]['auto_replied'])
        self.reply(question)
        self.assertEqual(self.sessions(inbox_filter='hide_replied'), [])
        self.now += 3600
        phone = self.receive('手机也可以吗？')
        [row] = self.sessions(inbox_filter='hide_replied')
        self.assertEqual((row['seq'], row['session_message_count']), (phone.seq, 3))
        self.assertFalse(row['session_handled'])
        self.assertEqual(self.store.count_librarian_inbox(group_sessions=True), 1)
        self.assertEqual(self.store.count_librarian_inbox(group_batches=True), 3)

    def test_legacy_decision_greeting_draft_stays_on_its_batch(self):
        hello = self.receive('你好')
        self.reply(hello, kind='greeting')
        question = self.receive('哈喽呀同学')
        self.assertEqual(hello.seq, question.batch.batch_id)
        draft = self.store.record_outbound_reply(
            account_id='library', reader_id='reader', trigger_kind='greeting',
            trigger_ref_id=question.batch.batch_id, content='问候草稿', status='shadow', delivery_mode='shadow',
        )
        [session] = self.sessions(inbox_filter='hide_replied')
        self.assertEqual([r['content'] for r in session['auto_replies']], ['问候草稿'])
        self.assertIsNone(self.store.get_inbox_shadow_reply_target(hello.seq, draft))
        self.assertEqual(self.store.get_inbox_shadow_reply_target(question.seq, draft)['event_seq'], question.seq)

        latest = self.receive('周六开馆吗？')
        members = (question.seq, latest.seq)
        self.assertIsNone(self.store.get_inbox_shadow_reply_target(latest.seq, draft))
        self.assertEqual(self.store.claim_shadow_reply(
            draft, expected_epoch=question.maintenance_epoch, event_seq=latest.seq, batch_seqs=members,
        ), (True, 'sending', None))
        self.assertTrue(self.store.mark_shadow_reply_sent(
            draft, delivery_mode='direct_https', expected_epoch=question.maintenance_epoch, batch_seqs=members,
        ))
        [row] = self.sessions(inbox_filter='hide_replied')
        self.assertEqual(row['seq'], latest.seq)
        self.assertEqual([(item['seq'], item['auto_replied']) for item in row['messages']], [
            (question.seq, True), (latest.seq, False),
        ])

    def test_decision_and_direct_greetings_only_mark_their_own_messages_on_id_collision(self):
        direct = self.receive('你好')
        model = self.receive('哈喽呀同学')
        self.assertEqual(model.filter_decision.category, 'question')
        self.assertEqual(model.batch.batch_id, direct.seq)

        run_id = self.commit_decision_greeting(model)
        reply_id = self.store.claim_triage_reply(run_id, model.maintenance_epoch, recovering=False, shadow=False)
        self.assertTrue(self.store.finish_outbound_reply(reply_id, status='sent'))
        [row] = self.sessions(inbox_filter='hide_replied')
        self.assertTrue(row['auto_replied'])
        self.assertFalse(row['session_handled'])
        [previous] = row['previous_batches']
        self.assertFalse(previous['auto_replied'])
        self.assertEqual(previous['auto_replies'], [])

        reply_id = self.store.record_outbound_reply(
            account_id='library', reader_id='reader', trigger_kind='greeting', trigger_ref_id=direct.seq,
            content='前置问候', status='sending', delivery_mode='direct_https', consume_inbound_event_seq=direct.seq,
        )
        self.assertTrue(self.store.finish_outbound_reply(reply_id, status='sent'))
        [row] = self.sessions()
        self.assertTrue(row['session_auto_handled'])
        self.assertTrue(row['session_handled'])
        self.assertEqual([r['content'] for r in row['auto_replies']], ['模型问候'])
        self.assertEqual([r['content'] for r in row['previous_batches'][0]['auto_replies']], ['前置问候'])
        for mode in ('unreplied', 'hide_replied'):
            self.assertEqual(self.sessions(inbox_filter=mode), [])
            self.assertEqual(self.store.count_librarian_inbox(group_sessions=True, inbox_filter=mode), 0)

    def test_decision_greeting_does_not_answer_earlier_or_inflight_questions(self):
        older = self.receive('借书卡异常怎么办？')
        self.store.flush_batch(older.batch.batch_id)
        self.now += 60
        earlier = self.receive('知网校外无法登录怎么办？')
        model = self.receive('哈喽呀同学')
        self.assertEqual(earlier.batch.batch_id, model.batch.batch_id)
        run_id = self.commit_decision_greeting(model)
        reply_id = self.store.claim_triage_reply(run_id, model.maintenance_epoch, recovering=False, shadow=False)
        latest = self.receive('周六开馆吗？')
        self.assertTrue(self.store.finish_outbound_reply(reply_id, status='sent'))

        for mode in ('unreplied', 'hide_replied'):
            [row] = self.sessions(inbox_filter=mode)
            self.assertEqual(row['seq'], latest.seq)
            self.assertFalse(row['auto_replied'])
            self.assertFalse(row['session_handled'])
            first, mixed = row['previous_batches']
            self.assertEqual((first['seq'], first['auto_replied']), (older.seq, False))
            self.assertEqual([(item['seq'], item['auto_replied']) for item in mixed['messages']], [
                (earlier.seq, False), (model.seq, True),
            ])
            self.assertEqual([r['seq'] for r in self.store.list_librarian_inbox(inbox_filter=mode)], [
                latest.seq, earlier.seq, older.seq,
            ])
            self.assertEqual([r['seq'] for r in self.store.list_librarian_inbox(group_batches=True, inbox_filter=mode)], [
                latest.seq, model.seq, older.seq,
            ])

    def test_non_sent_decision_greetings_stay_unreplied(self):
        expected = []
        for status in ('pending', 'shadow', 'sending', 'failed', 'unknown'):
            event = self.receive('哈喽呀同学', reader=status)
            run_id = self.commit_decision_greeting(event)
            if status != 'pending':
                reply_id = self.store.claim_triage_reply(
                    run_id, event.maintenance_epoch, recovering=False, shadow=status == 'shadow',
                )
                self.assertGreater(reply_id, 0)
                if status in ('failed', 'unknown'):
                    self.assertTrue(self.store.finish_outbound_reply(reply_id, status=status))
            expected.append((event.seq, status))

        for mode in ('unreplied', 'hide_replied'):
            self.assertCountEqual([
                (row['seq'], row['auto_replies'][0]['status']) for row in self.sessions(inbox_filter=mode)
            ], expected)

    def test_window_slides_at_exact_boundary_across_days_but_non_sent_replies_do_not_extend_it(self):
        first = self.receive('借书卡异常')
        self.now += 25 * 3600
        self.reply(first)
        self.now += 86400
        second = self.receive('还是不行')
        self.now += 86400
        third = self.receive('能否现场办理？')
        [session] = self.sessions()
        self.assertEqual([b['seq'] for b in session['previous_batches']], [first.seq, second.seq])
        self.now += 3600
        for status in ('shadow', 'failed', 'unknown', 'sending'):
            self.reply(third, status=status)
        self.now += 23 * 3600 + 1
        latest = self.receive('新的咨询')
        self.assertEqual([s['seq'] for s in self.sessions()], [latest.seq, third.seq])
        self.assertEqual(self.store.count_librarian_inbox(group_sessions=True), 2)

    def test_non_question_turn_extends_takeover_and_later_answer_covers_session(self):
        handoff = self.receive('人工')
        self.now += 20 * 3600
        punctuation = self.receive('。')
        self.assertEqual(punctuation.filter_decision.category, 'invalid')
        self.now += 6 * 3600
        self.assertFalse(self.receive('你好').pending_direct_reply)
        self.assertEqual(self.sessions()[0]['session_message_count'], 3)
        self.store.close_staff_case(handoff.staff_case_id)
        question = self.receive('借书要带什么？')
        self.store.flush_batch(question.batch.batch_id)
        self.store.record_outbound_reply(
            account_id='library', reader_id='reader', trigger_kind='tier2_short',
            trigger_ref_id=question.batch.batch_id, outbox_event_seq=question.seq,
            content='请带校园卡。', delivery_mode='direct_https', status='sent',
        )
        self.assertEqual(self.sessions(inbox_filter='hide_replied'), [])
        self.now += 24 * 3600 + 1
        self.assertTrue(self.receive('你好').pending_direct_reply)
        self.assertEqual(len(self.sessions()), 2)

    def test_reply_reorders_one_conversation_and_cursor_does_not_mix_owners(self):
        first = self.receive('请问几点开馆？')
        self.now += 1
        other = self.receive('另一位读者', reader='other')
        self.now += 1
        branch = self.receive('另一公众号', account='branch')
        self.now += 1
        self.reply(first)
        self.assertEqual([s['seq'] for s in self.sessions(limit=2)], [first.seq, branch.seq])
        self.assertEqual([s['seq'] for s in self.sessions(before=first.seq)], [branch.seq, other.seq])
        self.assertEqual([s['seq'] for s in self.sessions(offset=2)], [other.seq])
        self.assertEqual(self.store.count_librarian_inbox(group_sessions=True, inbox_filter='hide_replied'), 2)

    def test_reply_to_older_session_does_not_extend_a_newer_one(self):
        first = self.receive('旧的咨询')
        self.now += 25 * 3600
        second = self.receive('另一件事')
        self.now += 3600
        self.reply(first)
        self.assertEqual([s['seq'] for s in self.sessions()], [first.seq, second.seq])
        self.now += 24 * 3600
        third = self.receive('新的咨询')
        self.assertEqual([s['seq'] for s in self.sessions()], [third.seq, first.seq, second.seq])

    def test_substantive_reply_covers_seen_batches_but_not_inflight_followup(self):
        first = self.receive('借书卡异常怎么办？')
        self.store.flush_batch(first.batch.batch_id)
        self.now += 60
        seen = self.receive('我需要带什么证件？')
        draft = dict(
            account_id='library', reader_id='reader', trigger_kind='tier2_short',
            trigger_ref_id=seen.batch.batch_id, content='请带身份证前往总服务台。',
            outbox_event_seq=seen.seq, delivery_mode='direct_https',
        )
        for status in ('shadow', 'sending', 'unknown', 'failed'):
            self.store.record_outbound_reply(**draft, status=status)
        [row] = self.sessions(inbox_filter='unreplied')
        self.assertEqual(row['seq'], seen.seq)
        self.assertFalse(row['session_handled'])

        in_flight = self.store.record_outbound_reply(**draft, status='sending')
        newest = self.receive('周六也能办理吗？')
        self.assertTrue(self.store.finish_outbound_reply(in_flight, status='sent'))
        [row] = self.sessions(inbox_filter='unreplied')
        self.assertEqual(row['seq'], newest.seq)
        self.assertTrue(row['previous_batches'][0]['auto_replied'])
        self.assertEqual([(item['seq'], item['auto_replied']) for item in row['messages']], [
            (seen.seq, True), (newest.seq, False),
        ])
        self.assertEqual(self.store.count_librarian_inbox(group_sessions=True, inbox_filter='hide_replied'), 1)
        self.store.record_outbound_reply(**{**draft, 'outbox_event_seq': newest.seq}, status='sent')
        self.assertEqual(self.sessions(inbox_filter='unreplied'), [])
        self.assertEqual(self.store.count_librarian_inbox(group_sessions=True, inbox_filter='hide_replied'), 0)

    def test_acknowledgements_do_not_answer_consultations(self):
        question = self.receive('借书卡异常怎么办？')
        self.reply(question, kind='staff_feedback_receipt')
        self.store.record_outbound_reply(
            account_id='library', reader_id='reader', trigger_kind='fallback_staff',
            trigger_ref_id=question.batch.batch_id, outbox_event_seq=question.seq,
            content='已转交馆员。', status='sent', delivery_mode='direct_https',
        )
        [row] = self.sessions(inbox_filter='hide_replied')
        self.assertEqual(row['seq'], question.seq)
        self.assertFalse(row['session_handled'])
        self.assertTrue(row['staff_replies'])
        self.assertTrue(row['auto_replies'])

    def test_feedback_receipt_covers_its_record_only(self):
        question = self.receive('借书卡坏了怎么办？')
        self.store.flush_batch(question.batch.batch_id)
        first = self.receive('请问饮水机在哪里？')
        latest = self.receive('二楼有吗？')
        record = self.store.convert_inbound_event_to_feedback(latest.seq, batch_seqs=(first.seq, latest.seq))
        self.assertIsNotNone(record)
        self.reply(first, kind='staff_feedback_receipt')
        [row] = self.sessions(inbox_filter='hide_replied')
        self.assertFalse(row['session_handled'])
        self.assertFalse(row['previous_batches'][0]['staff_replied'])
        self.assertEqual([(item['seq'], item['staff_replied']) for item in row['messages']], [
            (first.seq, True), (latest.seq, True),
        ])

    def test_unanswered_earlier_question_keeps_session_visible_after_greeting(self):
        self.receive('借书卡异常怎么办？')
        self.now += 60
        hello = self.receive('你好')
        self.reply(hello, kind='greeting')
        [row] = self.sessions(inbox_filter='hide_replied')
        self.assertEqual(row['seq'], hello.seq)
        self.assertFalse(row['session_handled'])
        self.assertFalse(row['session_auto_handled'])
