import sqlite3
import tempfile
import unittest
from pathlib import Path

from support_backend.db import IgnoreConfirmationRequired, StaleIgnoreConfirmation, SupportStore
from support_backend.filters import FilterDecision


class SessionControlsTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.now = 1_800_000_000.0
        self.store = self.enterContext(SupportStore(
            root / 'support.sqlite', clock=lambda: self.now, merge_enabled=True,
            defer_case_routing_to_triage=True,
        ))
        self.message_id = 0

    def receive(self, text='请问借阅规则？', *, reader='reader', account='library'):
        self.message_id += 1
        return self.store.ingest_event({
            'msg_type': 'text', 'msg_id': str(self.message_id), 'content': text,
            'from_user': reader, 'to_user': account,
        }, FilterDecision(category='question', reason='question', normalized_text=text))

    def case(self, event, *, kind='staff_todo'):
        return self.store.create_staff_case(
            account_id='library', reader_id='reader', summary='读者问题',
            case_kind=kind, source_event_seq=event.seq,
        )

    def session(self, event, **kwargs):
        return next(row for row in self.store.list_librarian_inbox(group_sessions=True, **kwargs)
                    if row['seq'] == event.seq)

    def action(self, row, *, ignored=True, confirmed=False, department=None):
        return self.store.set_inbox_session_ignored(
            row['seq'], session_version=row['session_version'], ignored=ignored,
            ignored_by='alice', confirmed=confirmed, expected_department=department,
        )

    def event_flags(self):
        return {row['seq']: row['ignored_at_epoch'] for row in self.store._conn.execute(
            'SELECT seq, ignored_at_epoch FROM inbound_events'
        )}

    def status(self, case):
        return self.store.get_staff_case_target(case.case_id)['status']

    def test_ignore_restore_multiple_cases_batches_and_owners(self):
        first = self.receive('需要紧急帮助')
        second = self.receive('补充问题')
        self.assertEqual(first.batch.batch_id, second.batch.batch_id)
        completed = self.store.flush_batch(second.batch.batch_id).batch
        run_id = self.store.record_triage_run(
            batch_id=completed.batch_id, account_id=completed.account_id, reader_id=completed.reader_id,
            generation=completed.generation, clarified_already=False, stage_path='tier1_preset',
            reply_preview='旧答案', outbound=('preset_exact', completed.batch_id, second.seq),
        )
        self.now += 60
        third = self.receive('另外一个问题')
        self.now += 1
        fourth = self.receive('已解决的问题')
        emergency = self.case(first, kind='emergency')
        self.store.mark_staff_case_replied(emergency.case_id, '请说明情况')
        todo = self.case(third)
        closed = self.case(fourth)
        self.store.close_staff_case(closed.case_id)
        self.now += 25 * 3600
        later = self.receive('隔天的消息')
        foreign = self.receive(reader='other')
        branch = self.receive(account='branch')

        row = self.session(fourth, department='circulation')
        self.assertTrue(row['session_confirm'])
        self.assertTrue(row['session_version'])
        self.assertEqual(row['session_message_count'], 4)
        before = self.event_flags()
        with self.assertRaises(IgnoreConfirmationRequired):
            self.action(row, department='circulation')
        self.assertEqual(self.event_flags(), before)
        self.assertEqual((self.status(emergency), self.status(todo)), ('replied', 'open'))

        result = self.action(row, confirmed=True, department='circulation')
        self.assertEqual({item['batch_id'] for item in result['batches']}, {third.batch.batch_id})
        self.assertEqual(self.event_flags(), {
            first.seq: self.now, second.seq: self.now, third.seq: self.now, fourth.seq: self.now,
            later.seq: None, foreign.seq: None, branch.seq: None,
        })
        self.assertEqual((self.status(emergency), self.status(todo), self.status(closed)),
                         ('ignored', 'ignored', 'closed'))
        finished = self.store.get_batch(third.batch.batch_id)
        self.assertEqual((finished.status, finished.route_stage, finished.message_count), ('flushed', 'ignored_only', 2))
        self.assertEqual(self.store.get_batch(later.batch.batch_id).status, 'open')
        self.assertEqual(self.store.claim_triage_reply(run_id, self.store.maintenance_epoch, recovering=False, shadow=False), 0)
        self.assertEqual([reply['status'] for reply in self.store.list_outbound_replies()], ['cancelled'])

        with self.assertRaises(StaleIgnoreConfirmation):
            self.action(row, ignored=False, department='circulation')
        restored = self.session(fourth, department='circulation')
        self.assertTrue(restored['session_ignored'])
        self.assertFalse(restored['session_confirm'])
        self.assertEqual(self.action(restored, ignored=False, department='circulation'), {'batches': []})
        self.assertEqual(self.event_flags(), before)
        self.assertEqual((self.status(emergency), self.status(todo), self.status(closed)), ('open', 'open', 'closed'))
        self.assertEqual(self.store.get_batch(third.batch.batch_id), finished)
        self.assertEqual(self.store.claim_triage_reply(run_id, self.store.maintenance_epoch, recovering=False, shadow=False), 0)

    def test_immediate_processing_and_queued_batches_are_finished_without_reviving(self):
        self.store = self.enterContext(SupportStore(
            self.store.db_path.with_name('immediate.sqlite'), clock=lambda: self.now,
            merge_enabled=False, max_preempts=0, defer_case_routing_to_triage=True,
        ))
        first = self.receive()
        latest = self.receive('补充')
        self.assertEqual((first.batch.status, latest.batch.status), ('processing', 'queued'))
        result = self.action(self.session(latest))
        self.assertEqual(result['batches'], [
            {'batch_id': batch.batch_id, 'status': 'flushed', 'generation': batch.generation + 1}
            for batch in (first.batch, latest.batch)
        ])
        self.action(self.session(latest), ignored=False)
        for batch in (first.batch, latest.batch):
            current = self.store.get_batch(batch.batch_id)
            self.assertEqual((current.status, current.route_stage, current.message_count), ('flushed', 'ignored_only', 1))
            self.assertIsNone(self.store.prepare_immediate_generation(batch.batch_id, batch.generation))
        self.assertEqual(self.store.recover_uncommitted_flushed_batches(), [])
        self.assertEqual(self.event_flags(), {first.seq: None, latest.seq: None})

    def test_restore_clears_legacy_ignored_members(self):
        first = self.receive()
        self.store.ignore_inbox_event(first.seq, ignored_by='bob')
        self.now += 60
        latest = self.receive('补充')
        row = self.session(latest)
        self.assertFalse(row['session_ignored'])
        self.action(row)
        self.assertEqual({r['seq']: r['ignored_by'] for r in self.store.list_librarian_inbox()},
                         {first.seq: 'bob', latest.seq: 'alice'})
        self.action(self.session(latest), ignored=False)
        self.assertEqual(self.event_flags(), {first.seq: None, latest.seq: None})

    def test_new_message_expiry_and_bounded_snapshot_reject_stale_write(self):
        first = self.receive()
        row = self.session(first)
        second = self.receive('补充一下')
        with self.assertRaises(StaleIgnoreConfirmation):
            self.action(row)
        self.assertIsNone(self.session(first, through_seq=first.seq)['session_version'])
        row = self.session(second)
        with self.store._conn:
            self.store._conn.execute('UPDATE inbound_events SET expires_at_epoch = ? WHERE seq = ?', (self.now, first.seq))
        with self.assertRaises(StaleIgnoreConfirmation):
            self.action(row)
        self.assertEqual(self.event_flags(), {first.seq: None, second.seq: None})
        self.action(self.session(second))
        self.assertEqual(self.event_flags(), {first.seq: None, second.seq: self.now})

    def test_delayed_reply_merges_sessions_and_invalidates_both_previous_versions(self):
        older = self.receive()
        self.now += 25 * 3600
        newer = self.receive('另一个问题')
        older_row = self.session(older)
        newer_row = self.session(newer)
        self.store.record_outbound_reply(
            account_id='library', reader_id='reader', trigger_kind='staff_dashboard_reply',
            trigger_ref_id=older.seq, content='您好', status='sent', delivery_mode='direct_https',
        )
        for row in (older_row, newer_row):
            with self.assertRaises(StaleIgnoreConfirmation):
                self.action(row)
        self.assertEqual(self.event_flags(), {older.seq: None, newer.seq: None})
        self.action(self.session(newer))
        self.assertEqual(self.event_flags(), {older.seq: self.now, newer.seq: self.now})

    def test_case_changes_invalidate_version_even_without_new_inbound(self):
        event = self.receive()
        case = self.case(event, kind='emergency')
        row = self.session(event)
        self.store.mark_staff_case_replied(case.case_id, '请确认')
        with self.assertRaises(StaleIgnoreConfirmation):
            self.action(row, confirmed=True)
        row = self.session(event)
        self.store.close_staff_case(case.case_id)
        with self.assertRaises(StaleIgnoreConfirmation):
            self.action(row, confirmed=True)
        self.assertEqual(self.event_flags(), {event.seq: None})
        current = self.session(event)
        self.assertFalse(current['session_confirm'])
        self.action(current)
        self.assertEqual(self.status(case), 'closed')

    def test_access_is_checked_for_every_member_and_conflicting_links_fail_closed(self):
        first = self.receive()
        emergency = self.case(first, kind='emergency')
        self.now += 60
        latest = self.receive('再问一下')
        admin = self.session(latest)
        self.store.transfer_staff_case(emergency.case_id, expected_department='circulation',
                                       target_department='technology', actor='alice')
        self.assertIsNone(self.session(latest, department='circulation')['session_version'])
        self.assertIsNone(self.session(latest, department='technology')['session_version'])
        self.assertIsNone(self.action(admin, confirmed=True, department='circulation'))
        with self.assertRaises(StaleIgnoreConfirmation):
            self.action(admin, confirmed=True)
        admin = self.session(latest)
        other = self.case(first)
        self.assertIsNone(self.session(latest)['session_version'])
        self.assertIsNone(self.action(admin, confirmed=True))
        self.assertEqual(self.event_flags(), {first.seq: None, latest.seq: None})
        self.assertEqual((self.status(emergency), self.status(other)), ('open', 'open'))

    def test_live_ticket_spanning_sessions_is_not_a_session_write_target(self):
        older = self.receive()
        case = self.case(older)
        prior = self.session(older)
        self.now += 25 * 3600
        newer = self.receive('第二天继续处理')
        self.store.append_followup_to_staff_case(case.case_id, merged_text='第二天继续处理', source_event_seq=newer.seq)
        self.assertIsNone(self.session(older)['session_version'])
        self.assertIsNone(self.session(newer)['session_version'])
        self.assertIsNone(self.action(prior))
        self.assertEqual(self.event_flags(), {older.seq: None, newer.seq: None})
        self.assertEqual(self.status(case), 'open')
        self.store.close_staff_case(case.case_id)
        self.action(self.session(older))
        self.assertEqual(self.event_flags(), {older.seq: self.now, newer.seq: None})
        self.assertEqual(self.status(case), 'closed')

    def test_foreign_batch_membership_rejects_session_without_mutation(self):
        event = self.receive()
        other = self.receive(reader='other')
        row = self.session(event)
        with self.store._conn:
            self.store._conn.execute('UPDATE batch_messages SET batch_id = ? WHERE event_seq = ?',
                                     (event.batch.batch_id, other.seq))
        self.assertIsNone(self.session(event)['session_version'])
        self.assertIsNone(self.action(row))
        self.assertEqual(self.event_flags(), {event.seq: None, other.seq: None})

    def test_case_update_failure_rolls_back_session(self):
        first = self.receive()
        second = self.receive('补充')
        case = self.case(first)
        row = self.session(second)
        original = self.store.get_batch(second.batch.batch_id)
        with self.store._conn:
            self.store._conn.execute('''CREATE TRIGGER abort_case BEFORE UPDATE ON staff_cases
                BEGIN SELECT RAISE(ABORT, 'case interrupted'); END''')
        with self.assertRaisesRegex(sqlite3.IntegrityError, 'case interrupted'):
            self.action(row)
        self.assertEqual(self.event_flags(), {first.seq: None, second.seq: None})
        self.assertEqual(self.status(case), 'open')
        self.assertEqual(self.store.get_batch(second.batch.batch_id), original)
        with self.store._conn:
            self.store._conn.execute('DROP TRIGGER abort_case')
        self.action(row)
        ignored = self.event_flags()
        fresh = self.session(second)
        with self.store._conn:
            self.store._conn.execute('''CREATE TRIGGER abort_case BEFORE UPDATE ON staff_cases
                BEGIN SELECT RAISE(ABORT, 'case interrupted'); END''')
        with self.assertRaisesRegex(sqlite3.IntegrityError, 'case interrupted'):
            self.action(fresh, ignored=False)
        self.assertEqual(self.event_flags(), ignored)
        self.assertEqual(self.status(case), 'ignored')
