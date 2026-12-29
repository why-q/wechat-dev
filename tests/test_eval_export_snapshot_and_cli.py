from __future__ import annotations

from contextlib import closing
import csv
import io
import json
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import sys
import unittest
from unittest import mock
from support_backend.db import SupportStore
from support_backend.eval_export import (
    CSV_FIELDNAMES,
    export_eval_candidates,
    main as eval_export_main,
)
from support_backend.schema import SCHEMA_SQL

if __package__:
    from tests._eval_export_fixtures import (
        _ExportEvalCandidatesTestsSupport,
    )
else:
    from _eval_export_fixtures import (
        _ExportEvalCandidatesTestsSupport,
    )

class ExportEvalCandidatesTestsSnapshotAndCli(_ExportEvalCandidatesTestsSupport):
    def test_export_uses_one_snapshot_across_sources(self) -> None:
        db_path = self._create_full_db()
        self._seed_sample_db(db_path)
        out_path = self.tmp_dir / "snapshot.jsonl"
        now = self.now_epoch
        before_summary = export_eval_candidates(db_path=db_path, out_path=out_path, now_epoch=now)
        before_output = out_path.read_text(encoding="utf-8")
        changed = False
        real_connect = sqlite3.connect

        class SnapshotConnection(sqlite3.Connection):
            def execute(self, sql: str, parameters: tuple = ()) -> sqlite3.Cursor:
                nonlocal changed
                cursor = super().execute(sql, parameters)
                if self.in_transaction and cursor.description and not changed:
                    with writer:
                        writer.execute("UPDATE merge_batches SET merged_text = '新问题' WHERE batch_id = 4")
                        writer.execute("UPDATE staff_cases SET status = 'ignored' WHERE case_id = 2")
                    changed = True
                return cursor

        with closing(real_connect(db_path)) as writer:
            writer.execute("PRAGMA journal_mode = WAL")
            with mock.patch(
                "support_backend.eval_export.sqlite3.connect",
                side_effect=lambda *args, **kwargs: real_connect(*args, **kwargs, factory=SnapshotConnection),
            ):
                summary = export_eval_candidates(db_path=db_path, out_path=out_path, now_epoch=now)
        self.assertEqual(summary, before_summary)
        self.assertEqual(out_path.read_text(encoding="utf-8"), before_output)

        after_summary = export_eval_candidates(db_path=db_path, out_path=out_path, now_epoch=now)
        after_output = out_path.read_text(encoding="utf-8")
        self.assertIn("新问题", after_output)
        self.assertNotIn("我的账户莫名被扣了逾期费", after_output)
        self.assertEqual(after_summary["exported_count"], before_summary["exported_count"] - 1)

    def test_read_only_uri_enforcement_and_file_not_found(self) -> None:
        missing_db = self.tmp_dir / "does-not-exist.db"
        with self.assertRaises(FileNotFoundError):
            export_eval_candidates(
                db_path=missing_db,
                out_path=self.tmp_dir / "out.jsonl",
                now_epoch=self.now_epoch,
            )

        db_path = self._create_full_db()
        self._seed_sample_db(db_path)
        # Switch DB to rollback journal & make file read-only (0444) to prove zero writes
        conn = sqlite3.connect(db_path)
        conn.execute("PRAGMA journal_mode=DELETE;")
        conn.close()
        for suffix in ("-wal", "-shm"):
            Path(f"{db_path}{suffix}").unlink(missing_ok=True)
        os.chmod(db_path, 0o444)
        before_bytes = db_path.read_bytes()

        observed_calls: list[tuple[tuple[object, ...], dict[str, object]]] = []
        real_connect = sqlite3.connect

        def spy_connect(*args: object, **kwargs: object) -> sqlite3.Connection:
            observed_calls.append((args, kwargs))
            return real_connect(*args, **kwargs)  # type: ignore[arg-type]

        try:
            with mock.patch("support_backend.eval_export.sqlite3.connect", side_effect=spy_connect):
                summary = export_eval_candidates(
                    db_path=db_path,
                    out_path=self.tmp_dir / "ro-out.jsonl",
                    now_epoch=self.now_epoch,
                )
        finally:
            os.chmod(db_path, 0o600)

        self.assertEqual(summary["exported_count"], 5)
        self.assertEqual(len(observed_calls), 1)
        call_args, call_kwargs = observed_calls[0]
        self.assertEqual(call_args[0], f"{db_path.resolve().as_uri()}?mode=ro")
        self.assertTrue(call_kwargs.get("uri"))
        self.assertEqual(db_path.read_bytes(), before_bytes)
        self.assertFalse(Path(f"{db_path}-wal").exists())

    def test_export_rejects_overwriting_source_database(self) -> None:
        db_path = self._create_full_db()
        original = db_path.read_bytes()
        with self.assertRaisesRegex(ValueError, "output path must differ"):
            export_eval_candidates(db_path=db_path, out_path=db_path, now_epoch=self.now_epoch)
        self.assertEqual(db_path.read_bytes(), original)

    def test_missing_table_resilience(self) -> None:
        # Case 1: legacy DB without preset_drafts table
        legacy_db = self.tmp_dir / "legacy.db"
        conn = sqlite3.connect(legacy_db)
        conn.executescript(SCHEMA_SQL)
        conn.execute("DROP TABLE preset_drafts;")
        conn.execute(
            """
            INSERT INTO staff_cases(
                account_id, reader_id, case_kind, status,
                summary, latest_message,
                created_at_epoch, created_at_utc, updated_at_epoch, updated_at_utc
            ) VALUES (
                'acct', 'oLegacyReaderOpenID1234567890', 'staff_todo', 'open',
                '研讨室怎么预约', '研讨室怎么预约',
                ?, '2026-11-30T01:00:00+00:00', ?, '2026-11-30T01:00:00+00:00'
            )
            """,
            (self.now_epoch - 600, self.now_epoch - 600),
        )
        conn.commit()
        conn.close()

        out_legacy = self.tmp_dir / "legacy.jsonl"
        summary = export_eval_candidates(
            db_path=legacy_db,
            out_path=out_legacy,
            now_epoch=self.now_epoch,
        )
        self.assertEqual(summary["exported_count"], 1)
        self.assertEqual(summary["source_breakdown"]["preset_drafts"], 0)
        self.assertEqual(summary["source_breakdown"]["staff_cases"], 1)

        # Case 2: completely empty SQLite database (no tables at all)
        empty_db = self.tmp_dir / "empty.db"
        sqlite3.connect(empty_db).close()
        out_empty_csv = self.tmp_dir / "empty.csv"
        empty_summary = export_eval_candidates(
            db_path=empty_db,
            out_path=out_empty_csv,
            now_epoch=self.now_epoch,
        )
        self.assertEqual(empty_summary["exported_count"], 0)
        self.assertEqual(empty_summary["format"], "csv")
        self.assertEqual(stat.S_IMODE(out_empty_csv.stat().st_mode), 0o600)
        self.assertEqual(
            out_empty_csv.read_text(encoding="utf-8").strip(),
            ",".join(CSV_FIELDNAMES),
        )

    def test_validation_errors_and_cli_smoke(self) -> None:
        db_path = self._create_full_db()
        with self.assertRaises(ValueError):
            export_eval_candidates(db_path=db_path, out_path=self.tmp_dir / "a.jsonl", days=0)
        with self.assertRaises(ValueError):
            export_eval_candidates(db_path=db_path, out_path=self.tmp_dir / "a.jsonl", limit=0)

        out_cli = self.tmp_dir / "cli.jsonl"
        buf = io.StringIO()
        with mock.patch("sys.stdout", buf):
            rc = eval_export_main(["--db", str(db_path), "--out", str(out_cli), "--days", "7"])
        self.assertEqual(rc, 0)
        parsed = json.loads(buf.getvalue())
        self.assertEqual(parsed["exported_count"], 0)
        self.assertEqual(stat.S_IMODE(out_cli.stat().st_mode), 0o600)

    def test_invalid_cli_leaves_output_unchanged(self) -> None:
        db_path = self._create_full_db()
        missing_db = self.tmp_dir / "missing.db"
        existing_out = self.tmp_dir / "existing.jsonl"
        missing_out = self.tmp_dir / "missing.jsonl"
        original = b'{"question":"keep this"}\n'
        existing_out.write_bytes(original)

        for entry in (("support_backend", "export-eval-candidates"), ("support_backend.eval_export",)):
            for db, options, diagnostic in (
                (db_path, ("--days", "0"), "days must be positive"),
                (db_path, ("--limit", "0"), "limit must be positive"),
                (missing_db, (), f"SQLite database not found: {missing_db}"),
            ):
                for out in (existing_out, missing_out):
                    with self.subTest(entry=entry, db=db, options=options, out=out):
                        result = subprocess.run(
                            [sys.executable, "-B", "-m", *entry, "--db", str(db), "--out", str(out), *options],
                            cwd=Path(__file__).resolve().parents[1],
                            capture_output=True,
                            text=True,
                            timeout=5,
                        )
                        self.assertEqual(existing_out.read_bytes(), original)
                        self.assertFalse(missing_out.exists())
                        self.assertEqual(result.returncode, 2, result.stderr)
                        self.assertIn(f"error: {diagnostic}", result.stderr)
                        self.assertNotIn("Traceback", result.stderr)
                        self.assertEqual(result.stdout, "")

    def test_min_confidence_range_validation(self) -> None:
        db_path = self._create_full_db()
        self._seed_sample_db(db_path)

        for threshold in (-0.01, 1.01, float("nan"), float("-inf"), float("inf")):
            with self.subTest(threshold=threshold), self.assertRaisesRegex(
                ValueError, "between 0 and 1"
            ):
                export_eval_candidates(
                    db_path=db_path,
                    out_path=self.tmp_dir / "invalid-threshold.jsonl",
                    min_confidence_threshold=threshold,
                    now_epoch=self.now_epoch,
                )

        exported_questions: dict[float, set[str]] = {}
        for threshold in (0.0, 1.0):
            out_path = self.tmp_dir / f"threshold-{threshold}.jsonl"
            export_eval_candidates(
                db_path=db_path,
                out_path=out_path,
                min_confidence_threshold=threshold,
                now_epoch=self.now_epoch,
            )
            exported_questions[threshold] = {
                json.loads(line)["question"]
                for line in out_path.read_text(encoding="utf-8").splitlines()
            }

        self.assertNotIn("开馆时间几点", exported_questions[0.0])
        self.assertIn("开馆时间几点", exported_questions[1.0])

    def test_all_six_candidate_stage_paths_and_suggested_actions(self) -> None:
        db_path = self._create_full_db()
        conn = sqlite3.connect(db_path)
        stage_cases = [
            ("tier2_fallback", "静音舱能预约吗", "abstain"),
            ("clarify_limit_fallback", "就是那个系统进不去", "staff"),
            ("tier2_error_fallback", "打印费怎么退", "staff"),
            ("decision_clarify", "读者证", "clarify"),
            ("tier2_clarify", "账号问题", "clarify"),
            ("reopened_closed_case_followup", "之前问的门禁还是刷不开", "staff"),
        ]
        with conn:
            for idx, (stage_path, text, _expected) in enumerate(stage_cases, start=1):
                ts = self.now_epoch - idx * 60
                conn.execute(
                    """
                    INSERT INTO merge_batches(
                        batch_id, account_id, reader_id, status,
                        first_received_at_epoch, last_received_at_epoch,
                        quiet_deadline_epoch, max_deadline_epoch, flush_at_epoch,
                        message_count, merged_text, flushed_at_epoch, route_stage
                    ) VALUES (?, 'acct', ?, 'flushed', ?, ?, ?, ?, ?, 1, ?, ?, ?)
                    """,
                    (idx, f"oUser{idx:024d}", ts, ts, ts, ts, ts, text, ts, stage_path),
                )
                conn.execute(
                    """
                    INSERT INTO triage_runs(
                        batch_id, account_id, reader_id, stage_path,
                        decision_route, decision_confidence, created_at_epoch, created_at_utc
                    ) VALUES (?, 'acct', ?, ?, 'tier2', 0.90, ?, '2026-11-30T01:00:00+00:00')
                    """,
                    (idx, f"oUser{idx:024d}", stage_path, ts),
                )
        conn.close()

        out_path = self.tmp_dir / "stages.jsonl"
        summary = export_eval_candidates(
            db_path=db_path,
            out_path=out_path,
            now_epoch=self.now_epoch,
        )
        self.assertEqual(summary["exported_count"], len(stage_cases))
        records = [json.loads(line) for line in out_path.read_text(encoding="utf-8").splitlines()]
        by_q = {r["question"]: r for r in records}
        for stage_path, text, expected_action in stage_cases:
            self.assertIn(text, by_q)
            self.assertEqual(by_q[text]["suggested_action"], expected_action)
            self.assertIn(stage_path, by_q[text]["candidate_reasons"])
            self.assertEqual(by_q[text]["review_status"], "draft")

    def test_csv_formula_injection_sanitized_and_special_db_path_uri(self) -> None:
        # DB filename containing '#' and spaces requires .as_uri() encoding
        db_path = self.tmp_dir / "prod #1 support.db"
        store = SupportStore(db_path)
        try:
            for idx, payload in enumerate(
                (
                    "=CMD|' /C calc'!A0",
                    "+SUM(1,2)",
                    "-2+3",
                    "@SUM(A1:A2)",
                    "  =HYPERLINK(\"https://evil.example\")",
                    "\n=CMD()",
                    " \r\n+SUM(9,9)",
                ),
                start=1,
            ):
                store.create_staff_case(
                    account_id="acct",
                    reader_id=f"oReaderFormula{idx:012d}",
                    summary=payload,
                    latest_message=payload,
                )
        finally:
            store.close()

        out_csv = self.tmp_dir / "formula.csv"
        summary = export_eval_candidates(
            db_path=db_path,
            out_path=out_csv,
            days=7,
            limit=20,
        )
        self.assertEqual(summary["exported_count"], 7)
        rows = list(csv.DictReader(io.StringIO(out_csv.read_text(encoding="utf-8"))))
        self.assertEqual(len(rows), 7)
        for row in rows:
            self.assertTrue(
                row["question"].startswith("'"),
                msg=f"formula cell was not neutralized: {row['question']!r}",
            )

if __name__ == "__main__":
    unittest.main()
