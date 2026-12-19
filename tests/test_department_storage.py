import tempfile
import unittest
from pathlib import Path

from support_backend.db import SupportStore
from support_backend.filters import FilterDecision
from support_backend.notifications import should_notify_for_level


class DepartmentStorageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = SupportStore(Path(self.tmp.name) / "support.db", clock=lambda: 1800000000.0)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_emergency_kind_on_create_and_upgrade(self):
        case = self.store.create_staff_case(
            account_id="library", reader_id="reader", summary="求助", case_kind="\tEmergency　"
        )
        self.assertEqual(case.case_kind, "emergency")
        with self.store._conn as conn:
            conn.execute("DELETE FROM schema_meta WHERE key = 'case_kinds_normalized'")
            conn.execute("UPDATE staff_cases SET case_kind = ?", (" EMERGENCY\n",))
        path = self.store.db_path
        self.store.close()
        self.store = SupportStore(path)
        queue = self.store.dashboard_librarian_analytics()
        self.assertEqual([row["case_id"] for row in queue["open_emergency"]], [case.case_id])
        self.assertTrue(queue["open_emergency"][0]["ignore_version"])

    def test_explicit_department_and_account_session(self):
        user = self.store.create_dashboard_user(username="test_librarian", password="password123")
        self.assertIsNone(user["department"])
        self.assertIsNone(self.store.verify_dashboard_user("test_librarian", "password123").department)
        self.store.update_dashboard_user("test_librarian", department="technology")
        self.assertEqual(self.store.verify_dashboard_user("test_librarian", "password123").department, "technology")
        with self.assertRaises(ValueError):
            self.store.update_dashboard_user("test_librarian", department="unknown")
        self.store.update_dashboard_user("test_librarian", department="")
        self.assertIsNone(self.store.get_dashboard_user("test_librarian")["department"])

    def test_transfer_preserves_case_and_rejects_stale_or_lateral(self):
        case = self.store.create_staff_case(account_id="library", reader_id="reader", summary="问题")
        moved = self.store.transfer_staff_case(case.case_id, expected_department="circulation", target_department="technology", actor="alice")
        self.assertEqual(moved["to_department"], "technology")
        self.assertIsNone(self.store.transfer_staff_case(case.case_id, expected_department="circulation", target_department="office", actor="alice"))
        self.assertIsNone(self.store.transfer_staff_case(case.case_id, expected_department="technology", target_department="office", actor="bob"))
        self.assertIsNone(self.store.transfer_staff_case(case.case_id, expected_department="technology", target_department="circulation", actor="bob"))
        self.assertIsNotNone(self.store.transfer_staff_case(case.case_id, expected_department="technology", target_department="circulation", actor="bob", reason="需要进一步核实"))
        self.assertEqual(self.store.get_staff_case_with_messages(case.case_id)["status"], "open")
        self.assertEqual([msg["content"] for msg in self.store.get_staff_case_with_messages(case.case_id)["messages"]], ["问题"])
        self.assertEqual(self.store.get_latest_active_staff_case("library", "reader")["recent_messages_text"], "问题")
        records = self.store._conn.execute("SELECT from_department, to_department, actor, reason FROM staff_case_transfers ORDER BY transfer_id").fetchall()
        self.assertEqual([tuple(row) for row in records], [("circulation", "technology", "alice", ""), ("technology", "circulation", "bob", "需要进一步核实")])

    def test_transfer_version_rejects_replayed_form_after_round_trip(self):
        case = self.store.create_staff_case(account_id="library", reader_id="reader", summary="问题")
        self.assertIsNotNone(self.store.transfer_staff_case(
            case.case_id, expected_department="circulation", target_department="technology",
            expected_version=0, actor="alice",
        ))
        self.assertIsNotNone(self.store.transfer_staff_case(
            case.case_id, expected_department="technology", target_department="circulation",
            expected_version=1, actor="bob", reason="退回",
        ))
        self.assertIsNone(self.store.transfer_staff_case(
            case.case_id, expected_department="circulation", target_department="office",
            expected_version=0, actor="alice",
        ))
        self.assertEqual(self.store.get_staff_case_target(case.case_id)["transfer_version"], 2)

    def test_inflight_event_transfer_links_once_and_preempts_batch(self):
        event = self.store.ingest_event(
            {"to_user": "library", "from_user": "reader", "msg_type": "text", "msg_id": "12", "content": "需要帮助"},
            FilterDecision(category="question", reason="question", normalized_text="需要帮助"),
        )
        original_generation = event.batch.generation
        moved = self.store.transfer_inbox_event(event.seq, expected_department="circulation", target_department="technology", actor="alice")
        self.assertIsNotNone(moved)
        self.assertIsNone(self.store.transfer_inbox_event(event.seq, expected_department="circulation", target_department="office", actor="alice"))
        self.assertEqual(len(self.store.list_staff_cases()), 1)
        self.assertTrue(self.store.can_access_inbox_event(event.seq, ""))
        self.assertFalse(self.store.can_access_inbox_event(event.seq, "circulation", write=True))
        self.assertTrue(self.store.can_access_case(moved["case_id"], "technology"))
        self.assertIsNone(self.store.ignore_inbox_event(event.seq, expected_department="circulation"))
        self.assertIsNone(self.store.restore_ignored_inbox_event(event.seq, expected_department="circulation"))
        self.assertIsNone(self.store.escalate_inbound_event_to_staff_case(event.seq, expected_department="circulation"))
        self.assertFalse(self.store.mark_staff_case_replied(moved["case_id"], "回复", expected_department="circulation"))
        batch = self.store.get_batch(event.batch.batch_id)
        self.assertEqual(batch.staff_case_id, moved["case_id"])
        self.assertEqual(batch.route_stage, "staff_case_appended")
        self.assertNotEqual(batch.generation, original_generation)

    def test_inbox_case_links_reject_account_or_reader_mismatch(self):
        links = {
            "direct": "UPDATE inbound_events SET staff_case_id = :case WHERE seq = :event",
            "source": "UPDATE staff_cases SET source_event_seq = :event WHERE case_id = :case",
            "message": "UPDATE staff_case_messages SET event_seq = :event WHERE case_id = :case",
            "batch": "UPDATE merge_batches SET staff_case_id = :case WHERE batch_id = :batch",
        }
        for link, sql in links.items():
            for mismatch in ("account_id", "reader_id"):
                with self.subTest(link=link, mismatch=mismatch):
                    reader = f"{link}-{mismatch}"
                    event = self.store.ingest_event(
                        {"to_user": "library", "from_user": reader, "msg_type": "text",
                         "msg_id": reader, "content": "需要帮助"},
                        FilterDecision(category="question", reason="question", normalized_text="需要帮助"),
                    )
                    case = self.store.create_staff_case(account_id="library", reader_id=reader, summary="问题")
                    self.assertIsNotNone(self.store.transfer_staff_case(
                        case.case_id, expected_department="circulation", target_department="technology", actor="alice",
                    ))
                    with self.store._conn as conn:
                        conn.execute(sql, {"case": case.case_id, "event": event.seq, "batch": event.batch.batch_id})
                    self.assertTrue(self.store.can_access_inbox_event(event.seq, "technology", write=True))
                    self.assertTrue(self.store.can_access_inbox_event(event.seq, None, write=True))
                    self.assertFalse(self.store.can_access_inbox_event(event.seq, "circulation", write=True))
                    self.assertEqual(self.store.get_inbox_event_target(event.seq)["staff_case_id"], case.case_id)
                    self.assertIsNotNone(self.store.ignore_staff_case(case.case_id, expected_department="technology"))
                    with self.store._conn as conn:
                        conn.execute(f"UPDATE staff_cases SET {mismatch} = 'foreign' WHERE case_id = ?", (case.case_id,))
                    before = self.store.get_staff_case_target(case.case_id)
                    self.assertTrue(self.store.can_access_inbox_event(event.seq, "circulation"))
                    self.assertIsNone(self.store.get_inbox_event_target(event.seq))
                    for department in ("circulation", "technology", None):
                        self.assertFalse(self.store.can_access_inbox_event(event.seq, department, write=True))
                        self.assertIsNone(self.store.escalate_inbound_event_to_staff_case(
                            event.seq, expected_department=department,
                        ))
                    for department in ("technology", None):
                        self.assertIsNone(self.store.transfer_inbox_event(
                            event.seq, expected_department=department, target_department="circulation",
                            actor="alice", reason="退回", is_admin=department is None,
                        ))
                    self.assertEqual(self.store.get_staff_case_target(case.case_id), before)
                    self.assertEqual(self.store.list_staff_cases(status="open"), [])

    def test_inbox_foreign_batch_rejects_writes_even_with_valid_direct_case_link(self):
        for linked in (False, True):
            with self.subTest(linked=linked):
                reader = f"reader-{linked}"
                event = self.store.ingest_event(
                    {"to_user": "library", "from_user": reader, "msg_type": "text",
                     "msg_id": reader, "content": "需要帮助"},
                    FilterDecision(category="question", reason="question", normalized_text="需要帮助"),
                )
                case_id = None
                if linked:
                    case_id = self.store.create_staff_case(
                        account_id="library", reader_id=reader, summary="问题", source_event_seq=event.seq,
                    ).case_id
                with self.store._conn as conn:
                    conn.execute(
                        "UPDATE merge_batches SET reader_id = ?, staff_case_id = ? WHERE batch_id = ?",
                        (f"foreign-{linked}", case_id, event.batch.batch_id),
                    )
                self.assertFalse(self.store.can_access_inbox_event(event.seq, None, write=True))
                self.assertIsNone(self.store.get_inbox_event_target(event.seq))
                self.assertIsNone(self.store.convert_inbound_event_to_feedback(event.seq))
                self.assertIsNone(self.store.escalate_inbound_event_to_staff_case(event.seq))
                self.assertIsNone(self.store.transfer_inbox_event(
                    event.seq, expected_department=None, target_department="technology", actor="alice", is_admin=True,
                ))
                self.assertEqual(self.store.list_feedbacks(), [])
                self.assertEqual([case["case_id"] for case in self.store.list_staff_cases()],
                                 [case_id] if linked else [])
                if linked:
                    self.assertEqual(self.store.get_staff_case_target(case_id)["department"], "circulation")

    def test_staff_takeover_rejects_cross_owner_batch_members_and_attachments(self):
        for corrupt in ("batch", "inbound_only", "message_only", "foreign_message_batch", "attachment",
                        "attachment_event", "member_case", "member_source_case", "attachment_case"):
            for mismatch in ("account_id", "reader_id"):
                with self.subTest(corrupt=corrupt, mismatch=mismatch):
                    reader = f"{corrupt}-{mismatch}"
                    events = [self.store.ingest_event(
                        {"to_user": "library", "from_user": reader, "msg_type": "text",
                         "msg_id": f"{reader}-{index}", "content": "需要帮助"},
                        FilterDecision(category="question", reason="question", normalized_text="需要帮助"),
                    ) for index in range(2)]
                    first, member = events
                    batch_id = first.batch.batch_id
                    self.assertEqual(member.batch.batch_id, batch_id)
                    run_id = self.store.record_triage_run(
                        batch_id=batch_id, account_id="library", reader_id=reader,
                        generation=first.batch.generation, clarified_already=False, stage_path="tier2_short",
                    )
                    if corrupt == "foreign_message_batch":
                        foreign = self.store.ingest_event(
                            {"to_user": "foreign" if mismatch == "account_id" else "library",
                             "from_user": "foreign" if mismatch == "reader_id" else reader,
                             "msg_type": "text", "msg_id": f"{reader}-foreign", "content": "另一条消息"},
                            FilterDecision(category="question", reason="question", normalized_text="另一条消息"),
                        )
                    conn = self.store._conn
                    with conn:
                        conn.execute("UPDATE merge_batches SET merged_text = '需要帮助' WHERE batch_id = ?", (batch_id,))
                        if corrupt == "inbound_only":
                            conn.execute("DELETE FROM batch_messages WHERE event_seq = ?", (member.seq,))
                        if corrupt in ("message_only", "attachment_event"):
                            conn.execute("UPDATE inbound_events SET batch_id = NULL WHERE seq = ?", (member.seq,))
                        if corrupt == "attachment_event":
                            conn.execute("DELETE FROM batch_messages WHERE event_seq = ?", (member.seq,))
                        if corrupt.startswith("attachment"):
                            attachment_id = conn.execute(
                                """INSERT INTO media_attachments(direction, account_id, reader_id, batch_id, event_seq,
                                                                 created_at_epoch, created_at_utc)
                                   VALUES ('inbound', 'library', ?, ?, ?, 1800000000, '')""",
                                (reader, batch_id, member.seq),
                            ).lastrowid
                        if corrupt == "batch":
                            conn.execute(f"UPDATE merge_batches SET {mismatch} = 'foreign' WHERE batch_id = ?", (batch_id,))
                        elif corrupt in ("inbound_only", "message_only", "attachment_event"):
                            conn.execute(f"UPDATE inbound_events SET {mismatch} = 'foreign' WHERE seq = ?", (member.seq,))
                        elif corrupt == "foreign_message_batch":
                            conn.execute("UPDATE batch_messages SET batch_id = ? WHERE event_seq = ?",
                                         (foreign.batch.batch_id, member.seq))
                        elif corrupt == "attachment":
                            conn.execute(f"UPDATE media_attachments SET {mismatch} = 'foreign' WHERE attachment_id = ?",
                                         (attachment_id,))
                        else:
                            owner = {"account_id": "library", "reader_id": reader, mismatch: "foreign"}
                            case_id = self.store.create_staff_case(**owner, summary="外部工单").case_id
                            if corrupt == "member_case":
                                conn.execute("UPDATE inbound_events SET staff_case_id = ? WHERE seq = ?", (case_id, member.seq))
                            elif corrupt == "member_source_case":
                                conn.execute("UPDATE staff_cases SET source_event_seq = ? WHERE case_id = ?", (member.seq, case_id))
                            else:
                                conn.execute("UPDATE media_attachments SET case_id = ? WHERE attachment_id = ?", (case_id, attachment_id))

                    before_batch = self.store.get_batch(batch_id)
                    before_writes = conn.total_changes
                    self.assertIsNone(self.store.transfer_inbox_event(
                        first.seq, expected_department="circulation", target_department="technology", actor="alice",
                    ))
                    self.assertIsNone(self.store.escalate_inbound_event_to_staff_case(first.seq))
                    self.assertIsNone(self.store.escalate_triage_run_to_staff_case(run_id))
                    self.assertEqual(self.store.get_batch(batch_id), before_batch)
                    self.assertEqual(conn.total_changes, before_writes)

    def test_triage_takeover_rejects_wrong_run_owner_and_existing_case_owner(self):
        event = self.store.ingest_event(
            {"to_user": "library", "from_user": "reader", "msg_type": "text", "msg_id": "triage", "content": "需要帮助"},
            FilterDecision(category="question", reason="question", normalized_text="需要帮助"),
        )
        batch_id = event.batch.batch_id
        conn = self.store._conn
        with conn:
            conn.execute("UPDATE merge_batches SET merged_text = '需要帮助' WHERE batch_id = ?", (batch_id,))
        valid_case = self.store.create_staff_case(account_id="library", reader_id="reader", summary="同一读者")
        wrong_case = self.store.create_staff_case(account_id="other", reader_id="reader", summary="其他账号")
        run = dict(batch_id=batch_id, account_id="library", reader_id="reader", generation=event.batch.generation,
                   clarified_already=False, stage_path="tier2_short")
        wrong_owner_run = self.store.record_triage_run(**{**run, "reader_id": "foreign"})
        wrong_case_run = self.store.record_triage_run(**run, staff_case_id=wrong_case.case_id)
        valid_run = self.store.record_triage_run(**run, staff_case_id=valid_case.case_id)
        before_writes = conn.total_changes
        self.assertIsNone(self.store.escalate_triage_run_to_staff_case(wrong_owner_run))
        self.assertIsNone(self.store.escalate_triage_run_to_staff_case(wrong_case_run))
        self.assertEqual(conn.total_changes, before_writes)
        with conn:
            conn.execute("UPDATE merge_batches SET staff_case_id = ? WHERE batch_id = ?", (wrong_case.case_id, batch_id))
        before_writes = conn.total_changes
        self.assertIsNone(self.store.escalate_triage_run_to_staff_case(valid_run))
        self.assertEqual(conn.total_changes, before_writes)
        with conn:
            conn.execute("UPDATE merge_batches SET staff_case_id = NULL WHERE batch_id = ?", (batch_id,))
        self.assertEqual(self.store.escalate_triage_run_to_staff_case(valid_run)["case_id"], valid_case.case_id)
        self.assertEqual(self.store.get_batch(batch_id).staff_case_id, valid_case.case_id)
        self.assertEqual(self.store.get_triage_run(valid_run)["audit_feedback"]["expected_route"], "staff_action")

    def test_staff_takeover_rejects_reclaiming_attachment_from_foreign_batch(self):
        question = FilterDecision(category="question", reason="question", normalized_text="需要帮助")
        target, photo, foreign = [self.store.ingest_event(
            {"to_user": "library", "from_user": reader, "msg_type": "text", "msg_id": msg_id, "content": "需要帮助"},
            question,
        ) for msg_id, reader in (("target", "reader"), ("photo", "reader"), ("previous", "foreign"))]
        batch_id = target.batch.batch_id
        foreign_batch = foreign.batch.batch_id
        self.store.record_triage_run(
            batch_id=foreign_batch, account_id="library", reader_id="foreign", generation=foreign.batch.generation,
            clarified_already=False, stage_path="tier2_short",
        )
        conn = self.store._conn
        with conn:
            conn.execute("UPDATE merge_batches SET status = 'flushed' WHERE batch_id = ?", (foreign_batch,))
            conn.execute("DELETE FROM batch_messages WHERE event_seq = ?", (photo.seq,))
            conn.execute("UPDATE inbound_events SET batch_id = NULL, msg_type = 'image' WHERE seq = ?", (photo.seq,))
            attachment_id = conn.execute(
                """INSERT INTO media_attachments(direction, account_id, reader_id, event_seq, batch_id,
                                                 created_at_epoch, created_at_utc)
                   VALUES ('inbound', 'library', 'reader', ?, ?, 1800000000, '')""",
                (photo.seq, foreign_batch),
            ).lastrowid
        self.assertIsNone(self.store.escalate_inbound_event_to_staff_case(target.seq))
        self.assertEqual(self.store.list_staff_cases(), [])
        self.assertEqual(self.store.get_media_attachment(attachment_id)["batch_id"], foreign_batch)
        with conn:
            conn.execute("UPDATE media_attachments SET batch_id = NULL WHERE attachment_id = ?", (attachment_id,))
        case = self.store.escalate_inbound_event_to_staff_case(target.seq)
        self.assertIsNotNone(case)
        attachment = self.store.get_media_attachment(attachment_id)
        self.assertEqual(attachment["batch_id"], batch_id)
        self.assertEqual(attachment["case_id"], case["case_id"])

    def test_transfer_without_batch_rejects_foreign_event_attachment(self):
        event = self.store.ingest_event(
            {"to_user": "library", "from_user": "reader", "msg_type": "text", "msg_id": "single", "content": "需要帮助"},
            FilterDecision(category="question", reason="question", normalized_text="需要帮助"),
        )
        conn = self.store._conn
        with conn:
            conn.execute("DELETE FROM batch_messages WHERE event_seq = ?", (event.seq,))
            conn.execute("UPDATE inbound_events SET batch_id = NULL WHERE seq = ?", (event.seq,))
            conn.execute(
                """INSERT INTO media_attachments(direction, account_id, reader_id, event_seq, created_at_epoch, created_at_utc)
                   VALUES ('inbound', 'library', 'foreign', ?, 1800000000, '')""",
                (event.seq,),
            )
        self.assertIsNone(self.store.transfer_inbox_event(
            event.seq, expected_department="circulation", target_department="technology", actor="alice",
        ))
        self.assertEqual(self.store.list_staff_cases(), [])

    def test_scoped_queue_notifications_and_stale_mutations(self):
        private = self.store.create_staff_case(account_id="library", reader_id="reader1", summary="仅技术部可见")
        other = self.store.create_staff_case(account_id="library", reader_id="reader2", summary="仅流通部可见")
        cursor = self.store.poll_department_notifications("technology")["latest_id"]
        self.store.transfer_staff_case(private.case_id, expected_department="circulation", target_department="technology", actor="alice")
        payload = self.store.poll_department_notifications("technology", after_id=cursor)
        self.assertEqual([item["case_id"] for item in payload["items"]], [private.case_id])
        self.assertEqual(payload["items"][0]["reason_code"], "transferred")
        scoped = self.store.dashboard_librarian_analytics(include_closed=True, department="technology")
        self.assertEqual([case["case_id"] for case in scoped["open_todo"]], [private.case_id])
        self.assertNotIn("仅流通部可见", str(scoped))
        self.assertEqual(self.store.dashboard_librarian_analytics(department="")["open_counts"]["total"], 0)
        self.assertIsNone(self.store.close_staff_case(private.case_id, expected_department="circulation"))
        self.assertIsNone(self.store.ignore_staff_case(private.case_id, expected_department="circulation"))
        self.assertEqual(self.store.get_staff_case_target(private.case_id)["status"], "open")
        self.assertIsNotNone(self.store.ignore_staff_case(private.case_id, expected_department="technology"))
        self.assertIsNone(self.store.restore_ignored_staff_case(private.case_id, expected_department="circulation"))
        self.assertIsNotNone(self.store.restore_ignored_staff_case(private.case_id, expected_department="technology"))
        self.assertFalse(self.store.can_access_case(other.case_id, "technology"))

    def test_emergency_notifications_are_urgent_only_for_circulation(self):
        def alerts_at_l3(item):
            return should_notify_for_level(level=3, item_kind="manual_reply", reason_code=item["reason_code"])

        poll = self.store.poll_department_notifications
        cursor = poll("circulation")["latest_id"]
        self.store.create_staff_case(account_id="library", reader_id="other", summary="普通咨询")
        case = self.store.create_staff_case(
            account_id="library", reader_id="reader", summary="紧急求助", case_kind="emergency"
        )
        self.store.append_followup_to_staff_case(case.case_id, merged_text="还在等救援")
        ordinary, initial, followup = poll("circulation", after_id=cursor)["items"]
        self.assertFalse(alerts_at_l3(ordinary))
        self.assertTrue(alerts_at_l3(initial))
        self.assertTrue(alerts_at_l3(followup))
        self.assertIn("读者留言", followup["reason_label"])

        self.store.transfer_staff_case(
            case.case_id, expected_department="circulation", target_department="technology", actor="alice"
        )
        self.store.append_followup_to_staff_case(case.case_id, merged_text="补充地址")
        transfer, message = poll("technology", after_id=followup["notification_id"])["items"]
        self.assertEqual(transfer["reason_code"], "transferred")
        self.assertFalse(alerts_at_l3(transfer))
        self.assertFalse(alerts_at_l3(message))

        self.store.transfer_staff_case(
            case.case_id, expected_department="technology", target_department="circulation", actor="bob", reason="请现场处理"
        )
        cursor = message["notification_id"]
        returned, = poll("circulation", after_id=cursor)["items"]
        self.assertTrue(alerts_at_l3(returned))
        self.assertIn("工单转入", returned["reason_label"])
        self.store.close_staff_case(case.case_id)
        closed, = poll("circulation", after_id=cursor)["items"]
        self.assertFalse(alerts_at_l3(closed))

    def test_backup_restores_transfer_audit_and_owner(self):
        case = self.store.create_staff_case(account_id="library", reader_id="reader", summary="问题")
        self.store.transfer_staff_case(case.case_id, expected_department="circulation", target_department="office", actor="alice")
        backup = Path(self.tmp.name) / "backup.sqlite"
        self.store.export_sqlite_backup(backup)
        self.store.clear_operational_history()
        self.store.restore_from_sqlite(backup)
        self.assertEqual(self.store.get_staff_case_target(case.case_id)["department"], "office")
        audit = self.store._conn.execute("SELECT actor, to_department FROM staff_case_transfers").fetchone()
        self.assertEqual(tuple(audit), ("alice", "office"))

    def test_attachment_case_message_link_and_transfer_revoke(self):
        case = self.store.create_staff_case(account_id="library", reader_id="reader", summary="问题")
        self.store.transfer_staff_case(case.case_id, expected_department="circulation", target_department="technology", actor="alice")
        with self.store._conn:
            attachment = self.store._conn.execute(
                """INSERT INTO media_attachments(direction, account_id, reader_id, created_at_epoch, created_at_utc)
                   VALUES ('outbound', 'library', 'reader', 1800000000, '2027-01-15T08:00:00+00:00')"""
            ).lastrowid
            unrelated = self.store._conn.execute(
                """INSERT INTO media_attachments(direction, account_id, reader_id, created_at_epoch, created_at_utc)
                   VALUES ('outbound', 'library', 'reader', 1800000000, '2027-01-15T08:00:00+00:00')"""
            ).lastrowid
            self.store._conn.execute(
                """INSERT INTO staff_case_messages(case_id, sender_role, content, created_at_epoch, created_at_utc, attachment_id)
                   VALUES (?, 'staff', '[图片回复]', 1800000000, '2027-01-15T08:00:00+00:00', ?)""",
                (case.case_id, attachment),
            )
        self.assertTrue(self.store.can_access_attachment(attachment, "technology"))
        self.assertFalse(self.store.can_access_attachment(attachment, "circulation"))
        self.assertFalse(self.store.can_access_attachment(unrelated, "technology"))
        self.store.transfer_staff_case(case.case_id, expected_department="technology", target_department="circulation", actor="bob", reason="退回")
        self.assertFalse(self.store.can_access_attachment(attachment, "technology"))
        self.assertTrue(self.store.can_access_attachment(attachment, "circulation"))
