from __future__ import annotations

import os
import sqlite3
import stat
import unittest
from pathlib import Path
from unittest.mock import patch
from support_backend import SupportPipeline, SupportStore, classify_message
from support_backend.db import SCHEMA_VERSION

if __package__:
    from tests._support_backend_fixtures import (
        FakeClock,
        _ExpiryPurgeAndDashboardAnalyticsTestsSupport,
    )
else:
    from _support_backend_fixtures import (
        FakeClock,
        _ExpiryPurgeAndDashboardAnalyticsTestsSupport,
    )

class ExpiryPurgeAndDashboardAnalyticsTestsIndexesAndPermissions(_ExpiryPurgeAndDashboardAnalyticsTestsSupport):
    def test_indexes_case_with_messages_schema_downgrade_recovery_and_inbox_retention(self):
        clock = FakeClock(1_800_000_000.0)
        with SupportStore(self.db_path, merge_enabled=True, retention_seconds=3600.0, clock=clock) as store:
            # 1. Verify all 12 new indexes exist
            indexes = {
                str(r["name"])
                for r in store._conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'").fetchall()
            }
            for expected_idx in (
                "idx_staff_case_messages_case_item",
                "idx_staff_case_messages_event_seq",
                "idx_staff_case_messages_sender_item",
                "idx_triage_runs_created",
                "idx_triage_runs_batch",
                "idx_triage_runs_case",
                "idx_staff_cases_status_updated",
                "idx_staff_cases_created",
                "idx_inbound_expires",
                "idx_inbound_received",
                "idx_inbound_batch",
                "idx_outbound_status_created",
            ):
                self.assertIn(expected_idx, indexes)

            # 2. get_staff_case_with_messages + list_staff_cases batch loading
            c1 = store.create_staff_case(account_id="gh_lib", reader_id="o_1", summary="s1", latest_message="m1")
            store.append_staff_case_reply(c1.case_id, "r1", operator_username="op1")
            fetched = store.get_staff_case_with_messages(c1.case_id)
            self.assertIsNotNone(fetched)
            assert fetched is not None
            self.assertEqual(len(fetched["messages"]), 2)
            self.assertEqual(fetched["messages"][1]["content"], "r1")
            self.assertIsNone(store.get_staff_case_with_messages(999999))

            # 3. msg_type normalized to lowercase on ingest
            ev_upper = store.ingest_event(
                {"to_user": "gh_lib", "from_user": "o_case", "msg_type": "TEXT", "msg_id": "up1", "content": "大写类型消息"},
                classify_message("text", "大写类型消息"),
            )
            self.assertEqual(store.list_events(limit=1)[0]["msg_type"], "text")
            self.assertEqual(store.count_librarian_inbox(), 1)

            # 4. Inbox honors custom retention_seconds (3600s) and omits cutoff when <= 0
            clock.advance(4000.0)
            self.assertEqual(store.count_librarian_inbox(), 0)
            self.assertEqual(store.list_librarian_inbox(), [])

            # 5. The startup recovery page keeps queued batches behind an open batch for the same reader.
            # Create open batch in debounce mode + manually insert a queued batch for same reader
            store.ingest_event(
                {"to_user": "gh_lib", "from_user": "o_rec", "msg_type": "text", "msg_id": "rec1", "content": "开放批次"},
                classify_message("text", "开放批次"),
            )
            with store._conn:
                store._conn.execute(
                    """
                    INSERT INTO merge_batches(
                        account_id, reader_id, status,
                        first_received_at_epoch, last_received_at_epoch,
                        quiet_deadline_epoch, max_deadline_epoch, flush_at_epoch,
                        message_count, merged_text, route_stage, generation, preempt_count, preempt_locked
                    ) VALUES ('gh_lib', 'o_rec', 'queued', ?, ?, ?, ?, ?, 1, '排队批次', 'pending', 1, 0, 0)
                    """,
                    (clock.now, clock.now, clock.now, clock.now + 10.0, clock.now),
                )
            recovered = SupportPipeline(store)._load_immediate_page(store.maintenance_epoch, 0, None, (), 4)
            self.assertEqual(recovered, [])
            queued_still = store.list_batches(status="queued")
            self.assertEqual(len(queued_still), 1)
            self.assertEqual(ev_upper.seq, 1)

        # 6. retention_seconds <= 0 omits received_at cutoff in inbox
        with SupportStore(Path(self.tmpdir.name) / "noret.db", retention_seconds=0.0, clock=clock) as store_noret:
            store_noret.ingest_event(
                {"to_user": "gh_lib", "from_user": "o_forever", "msg_type": "text", "msg_id": "nr1", "content": "永久保留消息"},
                classify_message("text", "永久保留消息"),
            )
            clock.advance(30 * 24 * 3600)
            self.assertEqual(store_noret.count_librarian_inbox(), 1)
            self.assertEqual(len(store_noret.list_librarian_inbox()), 1)

        # 7. Schema downgrade guard refuses opening a DB newer than SCHEMA_VERSION
        future_db = Path(self.tmpdir.name) / "future.db"
        conn = sqlite3.connect(future_db)
        conn.execute("CREATE TABLE schema_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        conn.execute("INSERT INTO schema_meta(key, value) VALUES('schema_version', ?)", (str(SCHEMA_VERSION + 1),))
        conn.commit()
        conn.close()
        with self.assertRaisesRegex(RuntimeError, "newer than supported version"):
            SupportStore(future_db)
        # Verify version was NOT overwritten!
        conn2 = sqlite3.connect(future_db)
        ver = conn2.execute("SELECT value FROM schema_meta WHERE key = 'schema_version'").fetchone()[0]
        conn2.close()
        self.assertEqual(int(ver), SCHEMA_VERSION + 1)

    def test_permissions_existing_parent_and_no_per_ingest_chmod_syscalls(self):
        existing_dir = Path(self.tmpdir.name) / "preexisting_dir"
        existing_dir.mkdir(mode=0o755)
        os.chmod(existing_dir, 0o755)
        self.assertEqual(stat.S_IMODE(existing_dir.stat().st_mode), 0o755)

        db_file = existing_dir / "support.db"
        clock = FakeClock()
        with SupportStore(db_file, clock=clock) as store:
            # Pre-existing parent directory permissions must NOT be altered; only DB files get 0600.
            self.assertEqual(stat.S_IMODE(existing_dir.stat().st_mode), 0o755)
            self.assertEqual(stat.S_IMODE(db_file.stat().st_mode), 0o600)

            # Trigger one write so WAL/SHM definitely exist and lazy check completes.
            store.ingest_event(
                {
                    "to_user": "gh_lib",
                    "from_user": "o_perm_1",
                    "msg_type": "text",
                    "msg_id": "perm-0",
                    "content": "首条消息触发WAL",
                },
                classify_message("text", "首条消息触发WAL"),
            )
            self.assertTrue(store._wal_perms_checked)

            # Subsequent inbound messages must NOT call os.chmod on every ingest_event().
            with patch("support_backend.db.os.chmod") as mock_chmod:
                for idx in range(1, 5):
                    store.ingest_event(
                        {
                            "to_user": "gh_lib",
                            "from_user": f"o_perm_{idx}",
                            "msg_type": "text",
                            "msg_id": f"perm-{idx}",
                            "content": f"测试消息{idx}",
                        },
                        classify_message("text", f"测试消息{idx}"),
                    )
                self.assertEqual(mock_chmod.call_count, 0)

        # Newly created parent directory DOES receive restrictive 0700 mode.
        new_dir = Path(self.tmpdir.name) / "brand_new_state_dir"
        self.assertFalse(new_dir.exists())
        with SupportStore(new_dir / "support.db", clock=clock):
            self.assertEqual(stat.S_IMODE(new_dir.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE((new_dir / "support.db").stat().st_mode), 0o600)

    def test_service_monitor_p50_latency_even_and_odd_counts(self):
        now = 1_764_500_000.0
        with SupportStore(Path(self.tmpdir.name) / "p50.db", clock=lambda: now) as store:
            # Even count [100, 5000] -> midpoint average 2550
            store.record_service_health_checks(
                [
                    {
                        "service_key": "wechat_api",
                        "status": "ok",
                        "latency_ms": 100,
                        "checked_at_epoch": now - 120,
                    },
                    {
                        "service_key": "wechat_api",
                        "status": "down",
                        "latency_ms": 5000,
                        "checked_at_epoch": now - 60,
                    },
                ]
            )
            snap_even2 = store.dashboard_service_monitor_snapshot(["wechat_api"], now_epoch=now)
            self.assertEqual(snap_even2["stats_24h_by_service"]["wechat_api"]["p50_latency_ms"], 2550)

            # Odd count [100, 300, 5000] -> exact middle 300
            store.record_service_health_checks(
                [
                    {
                        "service_key": "wechat_api",
                        "status": "ok",
                        "latency_ms": 300,
                        "checked_at_epoch": now - 30,
                    }
                ]
            )
            snap_odd3 = store.dashboard_service_monitor_snapshot(["wechat_api"], now_epoch=now)
            self.assertEqual(snap_odd3["stats_24h_by_service"]["wechat_api"]["p50_latency_ms"], 300)

            # Even count [100, 300, 400, 5000] -> midpoint average 350
            store.record_service_health_checks(
                [
                    {
                        "service_key": "wechat_api",
                        "status": "ok",
                        "latency_ms": 400,
                        "checked_at_epoch": now - 10,
                    }
                ]
            )
            snap_even4 = store.dashboard_service_monitor_snapshot(["wechat_api"], now_epoch=now)
            self.assertEqual(snap_even4["stats_24h_by_service"]["wechat_api"]["p50_latency_ms"], 350)

    def test_daily_inbound_stats_pre_upgrade_backfill_and_mixed_window_per_day_max(self):
        now_ep = self._epoch_utc8(2026, 11, 28, 14, 0)
        clock = FakeClock(now_ep)
        db_file = Path(self.tmpdir.name) / "backfill_mixed.db"

        # 1) Simulate a pre-upgrade DB: inbound_events exist across days, daily_inbound_stats empty, no backfill flag.
        with SupportStore(db_file, clock=clock) as store:
            for idx, (day, hour) in enumerate(((18, 9), (18, 15), (19, 10), (27, 11)), start=1):
                store.ingest_event(
                    {"to_user": "gh_lib", "from_user": f"o_bf_{idx}", "msg_type": "text", "msg_id": f"bf{idx}", "content": "历史消息"},
                    classify_message("text", "历史消息"),
                    received_at_epoch=self._epoch_utc8(2026, 11, day, hour, 0),
                )
            # Event row must NOT be counted during backfill
            store.ingest_event(
                {"to_user": "gh_lib", "from_user": "o_ev", "msg_type": "EVENT", "event": "CLICK", "content": ""},
                classify_message("event", "", event="CLICK"),
                received_at_epoch=self._epoch_utc8(2026, 11, 18, 16, 0),
            )
            with store._conn:
                store._conn.execute("DELETE FROM daily_inbound_stats")
                # Seed a higher historical count on 2026-11-19 to verify MAX() preservation on backfill
                store._conn.execute(
                    "INSERT INTO daily_inbound_stats(day_utc8, total_count) VALUES ('2026-11-19', 5)"
                )
                store._conn.execute("DELETE FROM schema_meta WHERE key = 'daily_inbound_stats_backfilled'")

        # Reopen -> one-time idempotent backfill runs automatically
        with SupportStore(db_file, clock=clock) as store2:
            flag = store2._conn.execute(
                "SELECT value FROM schema_meta WHERE key = 'daily_inbound_stats_backfilled'"
            ).fetchone()
            self.assertIsNotNone(flag)
            self.assertEqual(str(flag["value"]), "1")
            stats_rows = {
                str(r["day_utc8"]): int(r["total_count"])
                for r in store2._conn.execute("SELECT day_utc8, total_count FROM daily_inbound_stats").fetchall()
            }
            self.assertEqual(stats_rows["2026-11-18"], 2)
            self.assertEqual(stats_rows["2026-11-19"], 5)  # MAX(5, 1) preserved
            self.assertEqual(stats_rows["2026-11-27"], 1)

            # 2) Mixed-window per-day max:
            # Prior 7d window for 2026-11-28 is 2026-11-15..2026-11-21.
            # Set stats=10 on 11/16 (0 live) and remove stats on 11/20 while inserting 4 live events on 11/20.
            # Per-day max across prior 7d: 11/16=10, 11/18=2, 11/19=5, 11/20=4 -> 21 (NOT max(live_sum=7, stats_sum=17)=17!)
            with store2._conn:
                store2._conn.execute(
                    "INSERT OR REPLACE INTO daily_inbound_stats(day_utc8, total_count) VALUES ('2026-11-16', 10)"
                )
            for idx in range(4):
                store2.ingest_event(
                    {"to_user": "gh_lib", "from_user": f"o_mix_{idx}", "msg_type": "text", "msg_id": f"mix{idx}", "content": "混合窗口"},
                    classify_message("text", "混合窗口"),
                    received_at_epoch=self._epoch_utc8(2026, 11, 20, 10, idx),
                )
            with store2._conn:
                store2._conn.execute("DELETE FROM daily_inbound_stats WHERE day_utc8 = '2026-11-20'")

            analytics = store2.dashboard_admin_analytics(now_epoch=now_ep)
            # Current 7d (11/22..11/28): 11/27 has 1
            self.assertEqual(analytics["inbound_7d_total"], 1)
            # Prior 7d (11/15..11/21): 10 + 2 + 5 + 4 = 21
            # inbound_delta_pct = round((1 - 21) / 21 * 100.0, 1) = -95.2
            self.assertEqual(analytics["inbound_delta_pct"], round((1 - 21) / 21 * 100.0, 1))
            # All-time total = 21 + 1 = 22
            self.assertEqual(analytics["inbound_all_total"], 22)

if __name__ == "__main__":
    unittest.main()
