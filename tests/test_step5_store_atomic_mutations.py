from __future__ import annotations

import unittest
from unittest.mock import patch
from support_backend import SupportPipeline
from support_backend.auth import PERM_VIEW_WORKBENCH, verify_password
from support_backend.db import SupportStore
from support_backend.filters import classify_message

if __package__:
    from tests._step5_store_fixtures import (
        FakeClock,
        _Step5StoreTestsSupport,
    )
else:
    from _step5_store_fixtures import (
        FakeClock,
        _Step5StoreTestsSupport,
    )

class Step5StoreTestsAtomicMutations(_Step5StoreTestsSupport):
    def test_preset_drafts_same_tick_monotonic_updated_at_epoch_cas(self):
        # Frozen clock: never advances!
        clock = FakeClock(1_800_000_000.0)
        with SupportStore(self.db_path, clock=clock) as store:
            d0 = store.create_preset_draft(
                mode="create", preset_id="same_tick_1", title="同刻度测试", body="v0", created_by="lib_a"
            )
            d1 = store.update_preset_draft(
                d0["draft_id"], body="v1", expected_updated_at_epoch=d0["updated_at_epoch"]
            )
            assert d1 is not None
            self.assertGreater(d1["updated_at_epoch"], d0["updated_at_epoch"])
            # Stale d0 timestamp MUST fail CAS on the exact same clock tick!
            self.assertIsNone(
                store.update_preset_draft(
                    d0["draft_id"], body="stale_v1", expected_updated_at_epoch=d0["updated_at_epoch"]
                )
            )

            d2 = store.set_preset_draft_review(
                d0["draft_id"],
                ai_review_status="passed",
                reasons=[],
                suggestion="ok",
                expected_updated_at_epoch=d1["updated_at_epoch"],
            )
            assert d2 is not None
            self.assertGreater(d2["updated_at_epoch"], d1["updated_at_epoch"])
            self.assertIsNone(
                store.mark_preset_draft_published(
                    d0["draft_id"], expected_updated_at_epoch=d1["updated_at_epoch"]
                )
            )

            d3 = store.mark_preset_draft_published(
                d0["draft_id"], reviewed_by="admin_a", expected_updated_at_epoch=d2["updated_at_epoch"]
            )
            assert d3 is not None
            self.assertGreater(d3["updated_at_epoch"], d2["updated_at_epoch"])

            # Also verify reject_preset_draft advances updated_at_epoch on same clock tick
            r0 = store.create_preset_draft(
                mode="create", preset_id="same_tick_2", title="同刻度驳回", body="v0", created_by="lib_a"
            )
            r1 = store.reject_preset_draft(
                r0["draft_id"],
                reviewed_by="admin_a",
                reason="重复",
                expected_updated_at_epoch=r0["updated_at_epoch"],
            )
            assert r1 is not None
            self.assertGreater(r1["updated_at_epoch"], r0["updated_at_epoch"])

    def test_verify_dashboard_user_password_change_and_role_demotion_toctou(self):
        clock = FakeClock(1_800_000_000.0)
        with SupportStore(self.db_path, clock=clock) as store:
            u1 = store.create_dashboard_user(
                username="toctou_pw",
                password="OldPassword#123",
                role="admin",
                display_name="管理员甲",
            )
            u2 = store.create_dashboard_user(
                username="toctou_role",
                password="KeepPassword#123",
                role="admin",
                display_name="管理员乙",
            )

            # 1) Password changed mid-PBKDF2 -> verify_dashboard_user MUST return None and not touch last_login_utc
            def _verify_and_rotate_pw(raw_pw: str, stored_hash: str) -> bool:
                ok = verify_password(raw_pw, stored_hash)
                self.assertTrue(store.set_dashboard_user_password("toctou_pw", "NewPassword#999"))
                return ok

            with patch("support_backend.db.verify_password", side_effect=_verify_and_rotate_pw):
                res_pw = store.verify_dashboard_user("toctou_pw", "OldPassword#123")
            self.assertIsNone(res_pw)
            refreshed_u1 = store.get_dashboard_user("toctou_pw")
            assert refreshed_u1 is not None
            self.assertIsNone(refreshed_u1["last_login_utc"])

            # 2) Role demoted & display_name updated mid-PBKDF2 -> returned principal MUST reflect fresh role/permissions
            def _verify_and_demote_role(raw_pw: str, stored_hash: str) -> bool:
                ok = verify_password(raw_pw, stored_hash)
                updated = store.update_dashboard_user(
                    "toctou_role",
                    role="librarian",
                    display_name="降权馆员乙",
                    permissions=[PERM_VIEW_WORKBENCH],
                )
                self.assertIsNotNone(updated)
                return ok

            with patch("support_backend.db.verify_password", side_effect=_verify_and_demote_role):
                principal = store.verify_dashboard_user("toctou_role", "KeepPassword#123")
            self.assertIsNotNone(principal)
            assert principal is not None
            self.assertEqual(principal.role, "librarian")
            self.assertEqual(principal.display_name, "降权馆员乙")
            self.assertEqual(principal.permissions, frozenset({PERM_VIEW_WORKBENCH}))

    def test_commit_batch_generation_mode_switch_avoids_integrity_error(self):
        clock = FakeClock(1_800_000_000.0)
        with SupportStore(
            self.db_path,
            clock=clock,
            merge_enabled=False,
            max_preempts=0,
        ) as store:
            # 1) Immediate mode: msg1 creates processing batch B1; msg2 hits max_preempts=0,
            #    locks B1 (preempt_locked=1) and creates queued batch B2.
            ing1 = store.ingest_event(
                {
                    "to_user": "gh_lib",
                    "from_user": "o_switch_reader",
                    "msg_type": "text",
                    "msg_id": "m_sw_1",
                    "content": "请问图书馆几点开门？",
                },
                classify_message("text", "请问图书馆几点开门？"),
            )
            assert ing1.batch is not None
            b1_id = ing1.batch.batch_id
            self.assertEqual(ing1.batch.status, "processing")

            clock.advance(1.0)
            ing2 = store.ingest_event(
                {
                    "to_user": "gh_lib",
                    "from_user": "o_switch_reader",
                    "msg_type": "text",
                    "msg_id": "m_sw_2",
                    "content": "顺便问下周末开馆吗？",
                },
                classify_message("text", "顺便问下周末开馆吗？"),
            )
            assert ing2.batch is not None
            b2_id = ing2.batch.batch_id
            self.assertEqual(ing2.batch.status, "queued")

            # 2) Switch merge_enabled False -> True while B1 (processing, locked) and B2 (queued) exist.
            #    msg3 creates a new open debounce batch B3 for the same reader.
            store.merge_enabled = True
            clock.advance(1.0)
            ing3 = store.ingest_event(
                {
                    "to_user": "gh_lib",
                    "from_user": "o_switch_reader",
                    "msg_type": "text",
                    "msg_id": "m_sw_3",
                    "content": "还有自习室需要预约吗？",
                },
                classify_message("text", "还有自习室需要预约吗？"),
            )
            assert ing3.batch is not None
            b3_id = ing3.batch.batch_id
            self.assertEqual(ing3.batch.status, "open")

            # 3) Committing B1 must NOT raise sqlite3.IntegrityError on idx_merge_active_reader!
            clock.advance(1.0)
            outcome, promoted = store.commit_batch_generation(
                b1_id,
                expected_generation=1,
                route_stage="preset_exact",
            )
            self.assertIsNotNone(outcome)
            assert outcome is not None
            self.assertEqual(outcome.batch.batch_id, b1_id)
            self.assertEqual(outcome.batch.status, "flushed")
            self.assertIsNone(promoted)

            b2_after = store.get_batch(b2_id)
            b3_after = store.get_batch(b3_id)
            assert b2_after is not None and b3_after is not None
            self.assertEqual(b2_after.status, "queued")
            self.assertEqual(b3_after.status, "open")

            # 4) Once B3 flushes, the startup recovery page can safely promote B2.
            flushed_b3 = store.flush_batch(b3_id)
            self.assertIsNotNone(flushed_b3)
            recovered = SupportPipeline(store)._load_immediate_page(store.maintenance_epoch, 0, None, (), 4)
            self.assertEqual([b.batch_id for b in recovered], [b2_id])
            self.assertEqual(recovered[0].status, "processing")

            # 5) Normal immediate-mode promotion (no conflicting open batch) still promotes queued batch.
            store.merge_enabled = False
            clock.advance(1.0)
            ing4 = store.ingest_event(
                {
                    "to_user": "gh_lib",
                    "from_user": "o_switch_reader",
                    "msg_type": "text",
                    "msg_id": "m_sw_4",
                    "content": "借书证怎么补办？",
                },
                classify_message("text", "借书证怎么补办？"),
            )
            assert ing4.batch is not None
            b4_id = ing4.batch.batch_id
            self.assertEqual(ing4.batch.status, "queued")
            outcome2, promoted2 = store.commit_batch_generation(
                b2_id,
                expected_generation=1,
                route_stage="preset_exact",
            )
            self.assertIsNotNone(outcome2)
            self.assertIsNotNone(promoted2)
            assert promoted2 is not None
            self.assertEqual(promoted2.batch_id, b4_id)
            self.assertEqual(promoted2.status, "processing")

    def test_change_dashboard_user_password_atomic_and_toctou(self):
        clock = FakeClock(1_800_000_000.0)
        with SupportStore(self.db_path, clock=clock) as store:
            store.create_dashboard_user(
                username="self_pw_user",
                password="OldPassword#123",
                role="librarian",
                display_name="改密馆员",
            )
            store.create_dashboard_user(
                username="disabled_pw_user",
                password="OldPassword#123",
                role="librarian",
                is_active=False,
            )
            sess_a = store.create_dashboard_session("self_pw_user", "librarian", ttl_seconds=3600)
            sess_b = store.create_dashboard_session("self_pw_user", "librarian", ttl_seconds=3600)

            # Policy validation raises ValueError before mutating
            with self.assertRaises(ValueError):
                store.change_dashboard_user_password("self_pw_user", "OldPassword#123", "short")
            with self.assertRaises(ValueError):
                store.change_dashboard_user_password("self_pw_user", "OldPassword#123", "      ")
            with self.assertRaises(ValueError):
                store.change_dashboard_user_password("self_pw_user", "OldPassword#123", "x" * 257)

            # Missing / disabled / wrong / same password
            self.assertEqual(
                store.change_dashboard_user_password("missing_user", "OldPassword#123", "NewPassword#456"),
                "not_found",
            )
            self.assertEqual(
                store.change_dashboard_user_password("disabled_pw_user", "OldPassword#123", "NewPassword#456"),
                "not_found",
            )
            self.assertEqual(
                store.change_dashboard_user_password("self_pw_user", "WrongPassword#1", "NewPassword#456"),
                "wrong_current",
            )
            self.assertEqual(
                store.change_dashboard_user_password("self_pw_user", "OldPassword#123", "OldPassword#123"),
                "same_password",
            )
            # Failed attempts keep existing sessions intact
            self.assertIsNotNone(store.get_dashboard_session(sess_a))
            self.assertIsNotNone(store.get_dashboard_session(sess_b))

            # Concurrent admin reset mid-PBKDF2 -> CAS fails without overwriting admin's reset
            def _verify_and_admin_reset(raw_pw: str, stored_hash: str) -> bool:
                ok = verify_password(raw_pw, stored_hash)
                self.assertTrue(store.set_dashboard_user_password("self_pw_user", "AdminReset#999"))
                return ok

            with patch("support_backend.db.verify_password", side_effect=_verify_and_admin_reset):
                outcome = store.change_dashboard_user_password(
                    "self_pw_user", "OldPassword#123", "StaleSelf#456"
                )
            self.assertEqual(outcome, "wrong_current")
            self.assertIsNotNone(store.verify_dashboard_user("self_pw_user", "AdminReset#999"))
            self.assertIsNone(store.verify_dashboard_user("self_pw_user", "StaleSelf#456"))

            # Successful change updates hash, revokes all sessions, and does not mutate last_login_utc
            before = store.get_dashboard_user("self_pw_user")
            assert before is not None
            last_login_before = before["last_login_utc"]
            sess_c = store.create_dashboard_session("self_pw_user", "librarian", ttl_seconds=3600)
            clock.advance(60.0)
            self.assertEqual(
                store.change_dashboard_user_password("self_pw_user", "AdminReset#999", "FinalSelf#777"),
                "ok",
            )
            self.assertIsNone(store.get_dashboard_session(sess_c))
            after = store.get_dashboard_user("self_pw_user")
            assert after is not None
            self.assertEqual(after["last_login_utc"], last_login_before)
            self.assertIsNone(store.verify_dashboard_user("self_pw_user", "AdminReset#999"))
            self.assertIsNotNone(store.verify_dashboard_user("self_pw_user", "FinalSelf#777"))

if __name__ == "__main__":
    unittest.main()
